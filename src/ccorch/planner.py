"""Planner: ask a read-only Claude Code run to split a goal into a task plan."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .agent import ClaudeAgent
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

FENCED_RE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL)


def planner_prompt(goal: str, max_tasks: int) -> str:
    return (
        f"Goal: {goal}\n\n"
        f"Inspect the repository, then produce a plan of at most {max_tasks} tasks. "
        "Each task prompt must stand on its own, because each task runs in a separate agent with "
        "no memory of the others. Finish with exactly one JSON object in a ```json fenced block "
        f"matching this shape:\n\n{PLAN_SCHEMA_HINT}"
    )


def parse_plan(text: str, goal: str, max_tasks: int) -> Plan:
    data = _extract(text)
    if data is None:
        raise PlanError("the planner did not return a JSON plan")
    data.setdefault("goal", goal)
    if not data.get("goal"):
        data["goal"] = goal
    plan = Plan.from_dict(data)
    if len(plan.tasks) > max_tasks:
        raise PlanError(f"the planner returned {len(plan.tasks)} tasks (limit {max_tasks})")
    return plan


def _extract(text: str) -> dict[str, Any] | None:
    candidates = [m.group(1) for m in FENCED_RE.finditer(text)]
    start = text.find("{")
    if start != -1:
        candidates.append(text[start : text.rfind("}") + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and "tasks" in value:
            return value
    return None


class Planner:
    def __init__(self, agent: ClaudeAgent, allowed_tools: list[str] | None = None):
        self.agent = agent
        self.allowed_tools = allowed_tools or ["Read", "Glob", "Grep"]

    def plan(self, goal: str, cwd: Path, max_tasks: int = 8) -> tuple[Plan, float]:
        result = self.agent.run(
            planner_prompt(goal, max_tasks),
            cwd=cwd,
            allowed_tools=self.allowed_tools,
            permission_mode="plan",
            append_system_prompt=PLANNER_SYSTEM_PROMPT,
        )
        if not result.ok:
            raise PlanError(f"the planner run failed: {result.error}")
        return parse_plan(result.text, goal, max_tasks), result.cost_usd
