"""Planner: ask a read-only Claude Code run to split a goal into a task plan."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .agent import WRITE_TOOLS, ClaudeAgent, read_only_tools
from .jsonextract import extract_last_json
from .tasks import Plan, PlanError

PLANNER_SYSTEM_PROMPT = (
    "You are the planner of an automated multi-agent coding harness. Read the repository to "
    "understand it, but do not modify anything. Split the goal into small, independently reviewable "
    "tasks that each fit in one pull request. Prefer few dependencies so tasks can run in parallel."
)

PLAN_SCHEMA_HINT = """{
  "goal": "the goal, restated in one sentence",
  "tasks": [
    {
      "id": "short-kebab-case-id",
      "title": "Imperative title, under 70 characters",
      "prompt": "Self-contained instructions for a coding agent that has not seen this plan",
      "depends_on": ["ids of tasks that must be merged first"],
      "acceptance": ["checkable criteria, e.g. a test that must pass"]
    }
  ]
}"""

TASK_KEYS = ("id", "title", "prompt", "depends_on", "acceptance")
MAX_ID_LENGTH = 48


class PlannerOutputError(PlanError):
    """The planner ran but its answer was not a usable plan. `raw` keeps the answer for inspection."""

    def __init__(self, message: str, raw: str):
        super().__init__(message)
        self.raw = raw


def planner_prompt(goal: str, max_tasks: int) -> str:
    return (
        f"Goal: {goal}\n\n"
        f"Inspect the repository, then produce a plan of at most {max_tasks} tasks. "
        "Each task prompt must stand on its own, because each task runs in a separate agent with "
        "no memory of the others. Finish with exactly one JSON object in a ```json fenced block "
        f"matching this shape:\n\n{PLAN_SCHEMA_HINT}"
    )


def slugify(value: Any) -> str:
    """Turn whatever id the model wrote ("Add CLI", "task_1") into a valid task id."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(value).lower()).strip("-")
    return slug[:MAX_ID_LENGTH].rstrip("-")


def normalize_plan_data(data: dict[str, Any], goal: str) -> dict[str, Any]:
    """Be lenient with what the model wrote: keep known task fields only and normalize ids.

    Hand-written plans stay strict (Plan.from_dict); this only smooths over model output.
    """
    tasks = data.get("tasks")
    if not isinstance(tasks, list):
        raise PlanError("the planner's plan has no task list")
    normalized = []
    for raw in tasks:
        if not isinstance(raw, dict):
            raise PlanError("the planner's plan contains a task that is not an object")
        task = {k: raw[k] for k in TASK_KEYS if k in raw}
        task["id"] = slugify(task.get("id", ""))
        deps = task.get("depends_on")
        if isinstance(deps, list):
            task["depends_on"] = list(dict.fromkeys(slugify(d) for d in deps))
        normalized.append(task)
    plan_goal = data.get("goal")
    return {"goal": plan_goal if isinstance(plan_goal, str) and plan_goal.strip() else goal, "tasks": normalized}


def parse_plan(text: str, goal: str, max_tasks: int) -> Plan:
    data = extract_last_json(text, "tasks")
    if data is None:
        raise PlannerOutputError("the planner did not return a JSON plan", text)
    try:
        plan = Plan.from_dict(normalize_plan_data(data, goal))
    except PlanError as exc:
        raise PlannerOutputError(str(exc), text) from exc
    if len(plan.tasks) > max_tasks:
        raise PlannerOutputError(f"the planner returned {len(plan.tasks)} tasks (limit {max_tasks})", text)
    return plan


# Task ids never start with "_", so planner logs cannot collide with a task's logs.
PLAN_LOG_ID = "_plan"


class Planner:
    def __init__(self, agent: ClaudeAgent, allowed_tools=("Read", "Glob", "Grep")):
        self.agent = agent
        self.allowed_tools = read_only_tools(allowed_tools)

    def plan(self, goal: str, cwd: Path, max_tasks: int = 8) -> tuple[Plan, float]:
        result = self.agent.run(
            planner_prompt(goal, max_tasks),
            cwd=cwd,
            label=(PLAN_LOG_ID, "plan"),
            allowed_tools=self.allowed_tools,
            disallowed_tools=WRITE_TOOLS,
            permission_mode="plan",
            append_system_prompt=PLANNER_SYSTEM_PROMPT,
            include_extra_args=False,
        )
        if not result.ok:
            raise PlanError(f"the planner run failed: {result.error}")
        return parse_plan(result.text, goal, max_tasks), result.cost_usd
