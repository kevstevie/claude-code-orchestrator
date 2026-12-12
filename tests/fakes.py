"""Test doubles for the command runner."""

from __future__ import annotations

import json
from typing import Callable

from ccorch.proc import CommandResult


class FakeRunner:
    """Records calls and answers with a handler(args, cwd, input) -> CommandResult | (rc, stdout)."""

    def __init__(self, handler: Callable | None = None):
        self.calls: list[dict] = []
        self.handler = handler or (lambda args, cwd, input: (0, ""))

    def run(self, args, cwd=None, input=None, timeout=None, env=None):
        args = tuple(str(a) for a in args)
        self.calls.append({"args": args, "cwd": cwd, "input": input, "timeout": timeout})
        out = self.handler(args, cwd, input)
        if isinstance(out, CommandResult):
            return out
        rc, stdout = out[0], out[1]
        stderr = out[2] if len(out) > 2 else ""
        return CommandResult(args, rc, stdout, stderr)


def claude_json(result="done", is_error=False, session_id="sess-1", cost=0.01, turns=3, **extra):
    return json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": is_error,
            "result": result,
            "session_id": session_id,
            "total_cost_usd": cost,
            "num_turns": turns,
            **extra,
        }
    )


class FakeClaude:
    """Delegates every command to a real runner except the `claude` CLI, which it simulates.

    `behaviour(task_id, prompt, cwd, args) -> str | (bool, str)` may edit files in cwd and returns
    the agent's final text (or ok flag and text). The default writes <task-id>.txt.
    """

    def __init__(self, real_runner, behaviour=None, usage=None):
        self.real = real_runner
        self.behaviour = behaviour or default_behaviour
        self.usage = usage  # the `usage` object every fake result reports, if any
        self.claude_calls: list[dict] = []

    def run(self, args, cwd=None, input=None, timeout=None, env=None):
        args = tuple(str(a) for a in args)
        if args[0] != "claude":
            return self.real.run(args, cwd=cwd, input=input, timeout=timeout, env=env)
        prompt = input or ""
        task_id = None
        for line in prompt.splitlines():
            if line.startswith("Task ID: "):
                task_id = line.removeprefix("Task ID: ").strip()
        self.claude_calls.append({"args": args, "cwd": cwd, "prompt": prompt, "task_id": task_id, "timeout": timeout})
        out = self.behaviour(task_id, prompt, cwd, args)
        ok, text = out if isinstance(out, tuple) else (True, out)
        extra = {"usage": self.usage} if self.usage is not None else {}
        return CommandResult(args, 0 if ok else 1, claude_json(result=text, is_error=not ok, **extra), "")


def default_behaviour(task_id, prompt, cwd, args):
    from pathlib import Path

    Path(cwd, f"{task_id}.txt").write_text(f"work for {task_id}\n")
    return f"implemented {task_id}"


class FakeGh:
    """Wraps another runner and simulates the `gh` CLI, numbering issues and PRs like GitHub."""

    def __init__(self, inner):
        self.inner = inner
        self.next_number = 1
        self.issues: dict[int, dict] = {}
        self.prs: dict[int, dict] = {}
        self.comments: list[tuple[int, str]] = []
        self.labels: list[str] = []
        self.fail_next: dict[tuple[str, str], str] = {}

    def run(self, args, cwd=None, input=None, timeout=None, env=None):
        args = tuple(str(a) for a in args)
        if args[0] != "gh":
            return self.inner.run(args, cwd=cwd, input=input, timeout=timeout, env=env)
        kind, action = args[1], args[2]
        if (kind, action) in self.fail_next:
            return CommandResult(args, 1, "", self.fail_next.pop((kind, action)))
        if (kind, action) == ("label", "list"):
            return CommandResult(args, 0, json.dumps([{"name": n} for n in self.labels]), "")
        if (kind, action) == ("issue", "list"):
            items = [{"number": n, "url": f"https://github.com/o/r/issues/{n}", "body": i["body"]}
                     for n, i in self.issues.items()]
            return CommandResult(args, 0, json.dumps(items), "")
        if (kind, action) == ("pr", "list"):
            head = _opt(args, "--head")
            base = _opt(args, "--base") if "--base" in args else None
            items = [{"number": n, "url": f"https://github.com/o/r/pull/{n}"}
                     for n, pr in self.prs.items()
                     if pr["head"] == head and pr["open"] and (base is None or pr["base"] == base)]
            return CommandResult(args, 0, json.dumps(items), "")
        if (kind, action) == ("label", "create"):
            self.labels.append(args[3])
            return CommandResult(args, 0, "", "")
        if (kind, action) == ("issue", "create"):
            number = self._take()
            self.issues[number] = {"title": _opt(args, "--title"), "body": input}
            return CommandResult(args, 0, f"https://github.com/o/r/issues/{number}\n", "")
        if (kind, action) == ("pr", "create"):
            number = self._take()
            self.prs[number] = {
                "title": _opt(args, "--title"),
                "head": _opt(args, "--head"),
                "base": _opt(args, "--base"),
                "body": input,
                "draft": "--draft" in args,
                "open": True,
            }
            return CommandResult(args, 0, f"https://github.com/o/r/pull/{number}\n", "")
        if (kind, action) == ("pr", "ready"):
            self.prs[int(args[3])]["draft"] = False
            return CommandResult(args, 0, "", "")
        if (kind, action) == ("pr", "comment"):
            self.comments.append((int(args[3]), input))
            return CommandResult(args, 0, "", "")
        return CommandResult(args, 1, "", f"unsupported fake gh call: {args}")

    def _take(self) -> int:
        number = self.next_number
        self.next_number += 1
        return number


def _opt(args, name):
    return args[args.index(name) + 1]
