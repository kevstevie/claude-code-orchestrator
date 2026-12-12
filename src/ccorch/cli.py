"""Command-line entry point: `ccorch`."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .config import DEFAULT_CONFIG_NAME, EXAMPLE_CONFIG, ConfigError, load_config
from .tasks import PlanError, load_plan


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ccorch",
        description="Orchestrate headless Claude Code agents across git worktrees, issues and PRs.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "-c", "--config", default=None, help=f"config file (default: ./{DEFAULT_CONFIG_NAME} if present)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="write an example orchestrator.toml")
    init.add_argument("--force", action="store_true", help="overwrite an existing file")
    init.set_defaults(func=cmd_init)

    check = sub.add_parser("check-config", help="validate the config file and print it")
    check.set_defaults(func=cmd_check_config)

    show = sub.add_parser("show", help="validate a plan and print its execution order")
    show.add_argument("plan", help="plan file (.toml or .json)")
    show.set_defaults(func=cmd_show)
    return parser


def cmd_init(args: argparse.Namespace) -> int:
    path = Path(args.config or DEFAULT_CONFIG_NAME)
    if path.exists() and not args.force:
        print(f"{path} already exists (use --force to overwrite)", file=sys.stderr)
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(EXAMPLE_CONFIG, encoding="utf-8")
    print(f"wrote {path}")
    return 0


def cmd_check_config(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    print(config)
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    plan = load_plan(args.plan)
    if plan.goal:
        print(f"goal: {plan.goal}")
    for index, task in enumerate(plan.topological_order(), start=1):
        deps = f"  (after: {', '.join(task.depends_on)})" if task.depends_on else ""
        print(f"{index:>2}. {task.id}: {task.title}{deps}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except PlanError as exc:
        print(f"plan error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
