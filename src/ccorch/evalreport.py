"""Summarize `ccorch eval run` results (`ccorch eval report`).

Rows whose trial broke for reasons outside the agents (`infra_error`) are left out of every
figure and counted apart. Each condition is compared with the baseline on paired trials: the same
run, case and trial number. The 95% intervals come from a bootstrap that resamples cases, then
trials within each case, so one easy or hard case cannot pass for a general effect.
"""

from __future__ import annotations

import json
import math
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

BOOTSTRAP_SAMPLES = 2000
SEED = 20240611
FEW_PAIRS = 10  # below this many paired trials, a difference is too noisy to read much into


class ResultsError(ValueError):
    pass


def load_results(paths: Iterable[str | Path], run_id: str | None = None) -> list[dict[str, Any]]:
    rows = []
    for path in paths:
        path = Path(path)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise ResultsError(f"cannot read {path}: {exc}") from exc
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise ResultsError(f"{path}:{number}: not a JSON line ({exc})") from exc
            if not isinstance(row, dict) or not {"case", "condition", "trial"} <= row.keys():
                raise ResultsError(f"{path}:{number}: not an `ccorch eval run` result")
            if run_id is None or row.get("run_id") == run_id:
                rows.append(row)
    return rows


def _num(row: dict[str, Any], key: str) -> float:
    value = row.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return 0.0
    return float(value)


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


@dataclass
class Summary:
    n: int = 0
    passed: int = 0
    passed_all_work: int = 0
    needs_human: int = 0  # trials where at least one task stopped for a human
    cost: float = 0.0
    seconds: float = 0.0
    claude_runs: float = 0.0
    input_tokens: float = 0.0  # every input token: uncached, cache writes and cache reads
    cache_read_tokens: float = 0.0

    def add(self, row: dict[str, Any]) -> None:
        self.n += 1
        self.passed += bool(row.get("passed"))
        self.passed_all_work += bool(row.get("passed_all_work", row.get("passed")))
        self.needs_human += _num(row, "tasks_needs_human") > 0
        self.cost += _num(row, "cost_usd")
        self.seconds += _num(row, "wall_seconds")
        self.claude_runs += _num(row, "claude_runs")
        self.input_tokens += sum(_num(row, k) for k in ("input_tokens", "cache_write_tokens", "cache_read_tokens"))
        self.cache_read_tokens += _num(row, "cache_read_tokens")

    def to_dict(self) -> dict[str, Any]:
        n = self.n or 1
        return {
            "n": self.n,
            "pass_rate": self.passed / n if self.n else None,
            "pass_rate_all_work": self.passed_all_work / n if self.n else None,
            "needs_human_rate": self.needs_human / n if self.n else None,
            "mean_cost_usd": self.cost / n if self.n else None,
            "mean_seconds": self.seconds / n if self.n else None,
            "mean_claude_runs": self.claude_runs / n if self.n else None,
            "cache_hit_ratio": self.cache_read_tokens / self.input_tokens if self.input_tokens else None,
            "cost_per_pass_usd": self.cost / self.passed if self.passed else None,
        }


@dataclass
class Comparison:
    condition: str
    pairs: int
    cases: int
    diffs: dict[str, dict[str, float | None]] = field(default_factory=dict)  # metric -> mean, low, high


METRICS = {"pass_rate": "passed", "cost_usd": "cost_usd", "seconds": "wall_seconds"}


def _metric(row: dict[str, Any], key: str) -> float:
    return float(bool(row.get(key))) if key == "passed" else _num(row, key)


def compare(rows: list[dict[str, Any]], baseline: str, condition: str, seed: int = SEED) -> Comparison:
    """Paired differences (condition minus baseline) with a case-then-trial bootstrap interval."""
    by_key: dict[tuple, dict[str, dict]] = {}
    for row in rows:
        key = (row.get("run_id", ""), row["case"], row["trial"])
        by_key.setdefault(key, {})[row["condition"]] = row
    per_case: dict[str, list[tuple[dict, dict]]] = {}
    for (_, case, _), conds in by_key.items():
        if baseline in conds and condition in conds:
            per_case.setdefault(case, []).append((conds[condition], conds[baseline]))
    pairs = [p for ps in per_case.values() for p in ps]
    result = Comparison(condition, len(pairs), len(per_case))
    rng = random.Random(seed)
    cases = sorted(per_case)
    for name, key in METRICS.items():
        diffs = {c: [_metric(a, key) - _metric(b, key) for a, b in per_case[c]] for c in cases}
        mean = _mean([d for c in cases for d in diffs[c]])
        low = high = None
        if pairs:
            samples = []
            for _ in range(BOOTSTRAP_SAMPLES):
                drawn = []
                for case in rng.choices(cases, k=len(cases)):
                    drawn += rng.choices(diffs[case], k=len(diffs[case]))
                samples.append(sum(drawn) / len(drawn))
            samples.sort()
            low = samples[int(0.025 * (len(samples) - 1))]
            high = samples[int(math.ceil(0.975 * (len(samples) - 1)))]
        result.diffs[name] = {"mean": mean, "low": low, "high": high}
    return result


def build_report(rows: list[dict[str, Any]], baseline: str = "baseline") -> dict[str, Any]:
    broken = [r for r in rows if r.get("infra_error")]
    good = [r for r in rows if not r.get("infra_error")]
    conditions = list(dict.fromkeys(r["condition"] for r in good))
    if baseline in conditions:  # the baseline first, then the rest in the order they ran
        conditions.remove(baseline)
        conditions.insert(0, baseline)
    overall = {c: Summary() for c in conditions}
    per_case: dict[str, dict[str, Summary]] = {}
    for row in good:
        overall[row["condition"]].add(row)
        per_case.setdefault(row["case"], {}).setdefault(row["condition"], Summary()).add(row)
    comparisons = []
    if baseline in conditions:
        comparisons = [compare(good, baseline, c) for c in conditions if c != baseline]
    warnings = []
    if broken:
        warnings.append(f"{len(broken)} trial(s) with infra_error are left out of every figure")
    if baseline not in conditions:
        warnings.append(f"no {baseline!r} trials, so there is nothing to compare with")
    for comp in comparisons:
        if comp.pairs < FEW_PAIRS:
            warnings.append(f"{comp.condition}: only {comp.pairs} paired trial(s); the intervals are wide")
    models = sorted({str(r.get("model")) for r in good if r.get("model")})
    if len(models) > 1:
        warnings.append(f"the rows mix models: {', '.join(models)}")
    versions = sorted({str(r.get("ccorch_version")) for r in good if r.get("ccorch_version")})
    if len(versions) > 1:
        warnings.append(f"the rows mix ccorch versions: {', '.join(versions)}")
    return {
        "trials": len(rows),
        "broken_trials": len(broken),
        "baseline": baseline,
        "runs": sorted({str(r.get("run_id")) for r in rows if r.get("run_id")}),
        "models": models,
        "conditions": {c: overall[c].to_dict() for c in conditions},
        "cases": {case: {c: s.to_dict() for c, s in conds.items()} for case, conds in sorted(per_case.items())},
        "comparisons": [
            {"condition": c.condition, "pairs": c.pairs, "cases": c.cases, "diffs": c.diffs} for c in comparisons
        ],
        "warnings": warnings,
    }


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:.0f}%"


def _usd(value: float | None) -> str:
    return "-" if value is None else f"${value:.2f}"


def _secs(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f}s"


def _runs(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}"


def _signed(value: float | None, fmt) -> str:
    if value is None:
        return "-"
    text = fmt(abs(value))
    return ("-" if value < 0 else "+") + text


def _diff(d: dict[str, float | None], fmt) -> str:
    if d["mean"] is None:
        return "-"
    if d["low"] is None:
        return _signed(d["mean"], fmt)
    return f"{_signed(d['mean'], fmt)} ({_signed(d['low'], fmt)} to {_signed(d['high'], fmt)})"


HEADER = "| condition | n | pass | pass (all work) | needs human | cost | time | claude runs | cache hit | cost per pass |"
RULE = "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"


def _row(name: str, s: dict[str, Any]) -> str:
    return (f"| {name} | {s['n']} | {_pct(s['pass_rate'])} | {_pct(s['pass_rate_all_work'])} "
            f"| {_pct(s['needs_human_rate'])} | {_usd(s['mean_cost_usd'])} | {_secs(s['mean_seconds'])} "
            f"| {_runs(s['mean_claude_runs'])} | {_pct(s['cache_hit_ratio'])} | {_usd(s['cost_per_pass_usd'])} |")


def render_markdown(report: dict[str, Any]) -> str:
    lines = ["# Evaluation report", ""]
    lines.append(f"{report['trials']} trial(s); models: {', '.join(report['models']) or 'not recorded'}. "
                 "Cost, time and claude runs are means per trial; cache hit is cache reads over all input tokens.")
    lines += ["", "## By condition", "", HEADER, RULE]
    lines += [_row(name, s) for name, s in report["conditions"].items()]
    if report["comparisons"]:
        lines += ["", f"## Against {report['baseline']} (paired trials, 95% bootstrap interval)", "",
                  "| condition | pairs | cases | pass rate | cost | time |", "|---|---:|---:|---:|---:|---:|"]
        for comp in report["comparisons"]:
            d = comp["diffs"]
            lines.append(f"| {comp['condition']} | {comp['pairs']} | {comp['cases']} "
                         f"| {_diff(d['pass_rate'], lambda v: f'{v * 100:.0f} pts')} "
                         f"| {_diff(d['cost_usd'], lambda v: f'${v:.2f}')} "
                         f"| {_diff(d['seconds'], lambda v: f'{v:.0f}s')} |")
    lines += ["", "## By case", ""]
    for case, conds in report["cases"].items():
        lines += [f"### {case}", "", HEADER, RULE]
        lines += [_row(name, s) for name, s in conds.items()]
        lines.append("")
    if report["warnings"]:
        lines += ["## Warnings", ""] + [f"- {w}" for w in report["warnings"]]
    return "\n".join(lines).rstrip() + "\n"
