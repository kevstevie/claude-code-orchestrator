"""Automated review: a separate, read-only Claude Code run judges each task's diff."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from .agent import WRITE_TOOLS, AgentResult, ClaudeAgent, Usage, read_only_tools
from .config import ReviewConfig
from .jsonextract import extract_last_json
from .tasks import Task

MAX_DIFF_CHARS = 60_000

REVIEW_SYSTEM_PROMPT = (
    "You are a strict but fair code reviewer in an automated harness. You can read files but must "
    "not modify anything. Judge correctness, tests and whether the acceptance criteria are met. "
    "Ignore pure style nits. Your final message must end with a JSON object in a ```json fenced block."
)



@dataclass(frozen=True)
class ReviewVerdict:
    approved: bool
    summary: str
    comments: tuple[str, ...] = field(default_factory=tuple)
    cost_usd: float = 0.0
    # True when no real verdict exists (the run failed or its answer could not be parsed).
    # Such a verdict is never an approval and must not be sent to the worker as review comments.
    error: bool = False
    usage: Usage = field(default_factory=Usage)


def review_prompt(task: Task, diff: str, goal: str = "", verification: str = "") -> str:
    truncated = len(diff) > MAX_DIFF_CHARS
    shown = diff[:MAX_DIFF_CHARS]
    lines = [f"You are reviewing the changes made for task {task.id}: {task.title}."]
    if goal:
        lines.append(f"Project goal: {goal}")
    lines += ["", "Task description:", task.prompt]
    if task.acceptance:
        lines += ["", "Acceptance criteria:"] + [f"- {a}" for a in task.acceptance]
    if verification:
        lines += ["", f"Automated verification: {verification} You cannot run commands; judge the code."]
    lines += [
        "",
        "The diff against the base branch is below"
        + (" (truncated; read the files for the rest)" if truncated else "")
        + ". The working directory contains the full branch, so read files when you need context.",
        "",
        "```diff",
        shown,
        "```",
        "",
        "Respond with your reasoning, then finish with exactly one JSON object:",
        "```json",
        '{"approved": true or false, "summary": "one or two sentences", '
        '"comments": ["each concrete change that is required before merging"]}',
        "```",
        "Approve only if the change is correct, tested and meets the acceptance criteria. "
        "Leave comments empty when approving.",
    ]
    return "\n".join(lines)


def parse_verdict(text: str) -> ReviewVerdict:
    data = extract_last_json(text, "approved")
    if data is None:
        return ReviewVerdict(
            approved=False,
            summary="The reviewer's answer did not end with a valid JSON verdict.",
            error=True,
        )
    approved = data.get("approved") is True
    comments = data.get("comments") or []
    if not isinstance(comments, list):
        comments = [str(comments)]
    return ReviewVerdict(
        approved=approved,
        summary=str(data.get("summary") or "").strip(),
        comments=tuple(str(c).strip() for c in comments if str(c).strip()),
    )


class Reviewer:
    def __init__(self, config: ReviewConfig, agent: ClaudeAgent):
        self.config = config
        self.agent = agent

    def review(self, task: Task, diff: str, cwd: Path, goal: str = "", verification: str = "") -> ReviewVerdict:
        result: AgentResult = self.agent.run(
            review_prompt(task, diff, goal, verification),
            cwd=cwd,
            label=(task.id, "review"),
            allowed_tools=read_only_tools(self.config.allowed_tools),
            disallowed_tools=WRITE_TOOLS,
            permission_mode="plan",
            append_system_prompt=REVIEW_SYSTEM_PROMPT,
            include_extra_args=False,
        )
        if not result.ok:
            return ReviewVerdict(
                approved=False,
                summary=f"The review run failed: {result.error}",
                cost_usd=result.cost_usd,
                error=True,
                usage=result.usage,
            )
        verdict = parse_verdict(result.text)
        return ReviewVerdict(
            verdict.approved, verdict.summary, verdict.comments, result.cost_usd, verdict.error, result.usage
        )


def format_review_comment(verdict: ReviewVerdict, round_number: int, max_rounds: int) -> str:
    if verdict.error:
        icon = "⚠️ Review could not be completed"
    else:
        icon = "✅ Approved" if verdict.approved else "🔁 Changes requested"
    lines = [f"### Automated review (round {round_number}): {icon}", "", verdict.summary or "_No summary._"]
    if verdict.comments:
        lines += [""] + [f"- {c}" for c in verdict.comments]
    if verdict.error:
        lines += ["", "_No verdict, so nothing is sent back to the agent; this PR needs a human._"]
    elif not verdict.approved:
        if round_number <= max_rounds:
            lines += ["", "_The agent will address these comments and push an update._"]
        else:
            lines += ["", "_Fix rounds are used up; this PR needs a human decision._"]
    lines += ["", "_Posted by claude-code-orchestrator._"]
    return "\n".join(lines)
