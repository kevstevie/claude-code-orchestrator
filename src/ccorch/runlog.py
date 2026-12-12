"""Keep a record of every Claude Code run so failures can be inspected afterwards."""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SAFE_NAME_RE = re.compile(r"[^a-z0-9_-]+")


class RunRecorder:
    """Writes one JSON file per run to <root>/<task>/<NNN>-<kind>.json.

    Recording is best effort: a full disk or a permission problem is reported once on stderr
    and never fails the task whose run it was recording.
    """

    def __init__(self, root: Path):
        self.root = Path(root)
        self._lock = threading.Lock()
        self._warned = False

    def task_dir(self, task_id: str) -> Path:
        return self.root / _safe(task_id)

    def record(self, task_id: str, kind: str, data: dict[str, Any]) -> Path | None:
        entry = {"task": task_id, "kind": kind, "recorded_at": _now(), **data}
        directory = self.task_dir(task_id)
        try:
            with self._lock:
                directory.mkdir(parents=True, exist_ok=True)
                number = 1 + sum(1 for p in directory.iterdir() if p.suffix == ".json")
                path = directory / f"{number:03d}-{_safe(kind)}.json"
                tmp = path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(entry, indent=2, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, path)
            return path
        except OSError as exc:
            if not self._warned:
                self._warned = True
                print(f"warning: could not write run log under {self.root}: {exc}", file=_stderr())
            return None


def _safe(name: str) -> str:
    return SAFE_NAME_RE.sub("-", name.lower()).strip("-") or "run"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _stderr():
    import sys

    return sys.stderr
