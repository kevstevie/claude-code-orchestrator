"""Keep a record of every Claude Code run so failures can be inspected afterwards."""

from __future__ import annotations

import json
import os
import re
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SAFE_NAME_RE = re.compile(r"[^a-z0-9_-]+")
NUMBER_RE = re.compile(r"^(\d+)-")
# Logs hold prompts and responses verbatim, so keep them out of git even before `ccorch run`
# has added the state directory to .git/info/exclude (for example after `ccorch plan`).
GITIGNORE = "# written by ccorch: run logs hold prompts and responses verbatim\n*\n"


class RunRecorder:
    """Writes one JSON file per run to <root>/<task>/<NNN>-<kind>.json.

    Numbers continue after the highest one already in the folder and a file is never overwritten,
    even when two processes log into the same folder. Recording is best effort: any failure is
    reported once on stderr and never fails the task whose run it was recording.
    """

    def __init__(self, root: Path):
        self.root = Path(root)
        self._lock = threading.Lock()
        self._warned = False

    def task_dir(self, task_id: str) -> Path:
        return self.root / _safe(task_id)

    def record(self, task_id: str, kind: str, data: dict[str, Any]) -> Path | None:
        try:
            entry = {"task": task_id, "kind": kind, "recorded_at": _now(), **data}
            text = json.dumps(entry, indent=2, ensure_ascii=False, default=str)
            with self._lock:
                return self._write(self.task_dir(task_id), _safe(kind), text)
        except Exception as exc:  # noqa: BLE001 - a log must never fail the run it describes
            with self._lock:
                if self._warned:
                    return None
                self._warned = True
            print(f"warning: could not write run log under {self.root}: {exc}", file=sys.stderr)
            return None

    def _write(self, directory: Path, kind: str, text: str) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        ignore = self.root / ".gitignore"
        if not ignore.exists():
            ignore.write_text(GITIGNORE, encoding="utf-8")
        # a lone surrogate (a reply cut inside an emoji) cannot be encoded; keep it as an escape
        data = text.encode("utf-8", errors="backslashreplace")
        tmp = directory / f".{os.getpid()}-{threading.get_ident()}.tmp"
        tmp.write_bytes(data)
        try:
            number = _next_number(directory)
            while True:
                if any(directory.glob(f"{number:03d}-*")):
                    number += 1  # taken by another kind of run since we listed the folder
                    continue
                path = directory / f"{number:03d}-{kind}.json"
                try:
                    _create_exclusive(tmp, path, data)
                    return path
                except FileExistsError:
                    number += 1
        finally:
            tmp.unlink(missing_ok=True)


def _create_exclusive(tmp: Path, path: Path, data: bytes) -> None:
    """Publish tmp as path without ever replacing an existing file."""
    try:
        os.link(tmp, path)  # complete file appears at once; fails if path exists
    except FileExistsError:
        raise
    except OSError:
        # filesystems without hard links: exclusive create is still safe, just not atomic
        with open(path, "xb") as handle:
            handle.write(data)


def _next_number(directory: Path) -> int:
    numbers = [int(m.group(1)) for p in directory.iterdir() if (m := NUMBER_RE.match(p.name))]
    return max(numbers, default=0) + 1


def _safe(name: str) -> str:
    return SAFE_NAME_RE.sub("-", name.lower()).strip("-") or "run"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
