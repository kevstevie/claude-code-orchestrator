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
