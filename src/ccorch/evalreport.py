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


def load_results(paths: Iterable[str | Path], run_id: str | None = None,
                 warnings: list[str] | None = None) -> list[dict[str, Any]]:
    """Read result rows. A cut-off last line (an interrupted run) is skipped with a warning;
    any other bad line is an error."""
    rows = []
    for path in paths:
        path = Path(path)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            raise ResultsError(f"cannot read {path}: {exc}") from exc
        while lines and not lines[-1].strip():
            lines.pop()
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                if number == len(lines):
                    if warnings is not None:
                        warnings.append(f"{path}:{number}: skipped a cut-off last line")
                    continue
                raise ResultsError(f"{path}:{number}: not a JSON line ({exc})") from exc
            if not isinstance(row, dict) or not {"case", "condition", "trial"} <= row.keys():
                raise ResultsError(f"{path}:{number}: not a `ccorch eval run` result")
            if not (isinstance(row["case"], str) and isinstance(row["condition"], str)
                    and isinstance(row["trial"], int) and not isinstance(row["trial"], bool)):
                raise ResultsError(f"{path}:{number}: case and condition must be strings and trial a number")
            if run_id is None or row.get("run_id") == run_id:
                rows.append(row)
    return rows


def _num(row: dict[str, Any], key: str) -> float | None:
    value = row.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _key(row: dict[str, Any]) -> tuple:
    return (str(row.get("run_id") or ""), row["case"], row["trial"])


@dataclass
class Summary:
    n: int = 0
    broken: int = 0  # trials with infra_error, left out of every other figure
    unpaired: int = 0  # trials here that have no partner in the comparison with the baseline
    passed: int = 0
    passed_all_work: int = 0
    needs_human: int = 0  # trials where at least one task stopped for a human
    costs: list[float] = field(default_factory=list)
    seconds: list[float] = field(default_factory=list)
    claude_runs: list[float] = field(default_factory=list)
    input_tokens: float = 0.0  # every input token: uncached, cache writes and cache reads
    cache_read_tokens: float = 0.0

    def add(self, row: dict[str, Any]) -> None:
        self.n += 1
        self.passed += row.get("passed") is True
        self.passed_all_work += row.get("passed_all_work", row.get("passed")) is True
        self.needs_human += (_num(row, "tasks_needs_human") or 0) > 0
        for values, key in ((self.costs, "cost_usd"), (self.seconds, "wall_seconds"), (self.claude_runs, "claude_runs")):
            value = _num(row, key)
            if value is not None:
                values.append(value)
        self.input_tokens += sum(_num(row, k) or 0 for k in ("input_tokens", "cache_write_tokens", "cache_read_tokens"))
        self.cache_read_tokens += _num(row, "cache_read_tokens") or 0

    def to_dict(self) -> dict[str, Any]:
        rate = (lambda k: k / self.n) if self.n else (lambda k: None)
        complete_cost = len(self.costs) == self.n
        return {
            "n": self.n,
            "broken": self.broken,
            "unpaired": self.unpaired,
            "pass_rate": rate(self.passed),
            "pass_rate_all_work": rate(self.passed_all_work),
            "needs_human_rate": rate(self.needs_human),
            "mean_cost_usd": _mean(self.costs),
            "mean_seconds": _mean(self.seconds),
            "mean_claude_runs": _mean(self.claude_runs),
            "cache_hit_ratio": self.cache_read_tokens / self.input_tokens if self.input_tokens else None,
            # every trial's cost, failed ones included, over the passes (unknown if a cost is missing)
            "cost_per_pass_usd": sum(self.costs) / self.passed if self.passed and complete_cost else None,
            "missing_values": (self.n - len(self.costs)) + (self.n - len(self.seconds)),
        }


@dataclass
class Comparison:
    condition: str
    pairs: int
    cases: int
    diffs: dict[str, dict[str, float | None]] = field(default_factory=dict)  # metric -> mean, low, high


METRICS = {"pass_rate": "passed", "cost_usd": "cost_usd", "seconds": "wall_seconds"}


def _metric(row: dict[str, Any], key: str) -> float | None:
    return float(row.get(key) is True) if key == "passed" else _num(row, key)


def compare(rows: list[dict[str, Any]], baseline: str, condition: str, seed: int = SEED) -> Comparison:
    """Paired differences (condition minus baseline) with a case-then-trial bootstrap interval."""
    by_key: dict[tuple, dict[str, dict]] = {}
    for row in rows:  # rows are unique per (run, case, trial, condition): build_report removes duplicates
        by_key.setdefault(_key(row), {})[row["condition"]] = row
    per_case: dict[str, list[tuple[dict, dict]]] = {}
    for (_, case, _), conds in by_key.items():
        if baseline in conds and condition in conds:
            per_case.setdefault(case, []).append((conds[condition], conds[baseline]))
    pairs = [p for ps in per_case.values() for p in ps]
    result = Comparison(condition, len(pairs), len(per_case))
    rng = random.Random(seed)
    cases = sorted(per_case)
    for name, key in METRICS.items():
        diffs = {}
        for c in cases:
            values = [(_metric(a, key), _metric(b, key)) for a, b in per_case[c]]
            diffs[c] = [x - y for x, y in values if x is not None and y is not None]
        cases_with = [c for c in cases if diffs[c]]
        mean = _mean([d for c in cases_with for d in diffs[c]])
        low = high = None
        if cases_with:
            samples = []
            for _ in range(BOOTSTRAP_SAMPLES):
                drawn = []
                for case in rng.choices(cases_with, k=len(cases_with)):
                    drawn += rng.choices(diffs[case], k=len(diffs[case]))
                samples.append(sum(drawn) / len(drawn))
            samples.sort()
            low = samples[int(0.025 * (len(samples) - 1))]
            high = samples[int(math.ceil(0.975 * (len(samples) - 1)))]
        result.diffs[name] = {"mean": mean, "low": low, "high": high}
    return result


FEW_CASES = 5  # below this many cases, resampling cases says little about cases not in the benchmark


def build_report(rows: list[dict[str, Any]], baseline: str = "baseline",
                 warnings: list[str] | None = None) -> dict[str, Any]:
    warnings = list(warnings or [])
    unique: dict[tuple, dict[str, Any]] = {}
    for row in rows:
        unique.setdefault(_key(row) + (row["condition"],), row)
    if len(unique) < len(rows):
        warnings.append(f"{len(rows) - len(unique)} duplicate row(s) (same run, case, trial and condition) "
                        "were left out; was a file given twice?")
    rows = list(unique.values())
    broken = [r for r in rows if r.get("infra_error")]
    good = [r for r in rows if not r.get("infra_error")]
    conditions = list(dict.fromkeys(r["condition"] for r in rows))
    if baseline in conditions:  # the baseline first, then the rest in the order they ran
        conditions.remove(baseline)
        conditions.insert(0, baseline)
    overall = {c: Summary() for c in conditions}
    per_case: dict[str, dict[str, Summary]] = {}
    for row in broken:
        overall[row["condition"]].broken += 1
    for row in good:
        overall[row["condition"]].add(row)
        per_case.setdefault(row["case"], {}).setdefault(row["condition"], Summary()).add(row)

    has_baseline = any(r["condition"] == baseline for r in good)
    comparisons = []
    if has_baseline:
        present: dict[tuple, set[str]] = {}
        for row in good:
            present.setdefault(_key(row), set()).add(row["condition"])
        others = [c for c in conditions if c != baseline]
        for row in good:
            conds = present[_key(row)]
            if row["condition"] == baseline:
                lonely = any(c not in conds for c in others if overall[c].n)
            else:
                lonely = baseline not in conds
            overall[row["condition"]].unpaired += lonely
        comparisons = [compare(good, baseline, c) for c in others if overall[c].n]

    if broken:
        warnings.append(f"{len(broken)} trial(s) with infra_error are left out of every figure")
    if not has_baseline:
        warnings.append(f"no {baseline!r} trials, so there is nothing to compare with")
    for name, summary in overall.items():
        if summary.unpaired:
            warnings.append(f"{name}: {summary.unpaired} trial(s) have no partner, so the By condition "
                            "table and the comparison cover different trials")
        missing = summary.to_dict()["missing_values"]
        if missing:
            warnings.append(f"{name}: {missing} cost or time value(s) are missing and left out of the means")
    for comp in comparisons:
        if comp.pairs == 0:
            warnings.append(f"{comp.condition}: no paired trials, so no comparison")
        elif comp.pairs < FEW_PAIRS:
            warnings.append(f"{comp.condition}: only {comp.pairs} paired trial(s); the intervals are wide")
        if 0 < comp.cases < FEW_CASES:
            warnings.append(f"{comp.condition}: only {comp.cases} case(s); the intervals say little about "
                            "cases outside this benchmark")
    runs = sorted({str(r.get("run_id")) for r in rows if r.get("run_id")})
    if len(runs) > 1:
        warnings.append(f"the rows come from {len(runs)} runs; use --run-id to report one")
    models = sorted({str(r.get("model")) for r in good if r.get("model")})
    if len(models) > 1:
        warnings.append(f"the rows mix models: {', '.join(models)}")
    versions = sorted({str(r.get("ccorch_version")) for r in good if r.get("ccorch_version")})
    if len(versions) > 1:
        warnings.append(f"the rows mix ccorch versions: {', '.join(versions)}")
    order = {c: i for i, c in enumerate(conditions)}
    return {
        "trials": len(rows),
        "broken_trials": len(broken),
        "baseline": baseline,
        "runs": runs,
        "models": models,
        "conditions": {c: overall[c].to_dict() for c in conditions},
        "cases": {
            case: {c: s.to_dict() for c, s in sorted(conds.items(), key=lambda kv: order[kv[0]])}
            for case, conds in sorted(per_case.items())
        },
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


HEADER = ("| condition | n | broken | pass | pass (all work) | needs human | cost | time | claude runs "
          "| cache hit | cost per pass |")
RULE = "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"


def _cell(text: str) -> str:
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")


def _row(name: str, s: dict[str, Any]) -> str:
    return (f"| {_cell(name)} | {s['n']} | {s['broken']} | {_pct(s['pass_rate'])} | {_pct(s['pass_rate_all_work'])} "
            f"| {_pct(s['needs_human_rate'])} | {_usd(s['mean_cost_usd'])} | {_secs(s['mean_seconds'])} "
            f"| {_runs(s['mean_claude_runs'])} | {_pct(s['cache_hit_ratio'])} | {_usd(s['cost_per_pass_usd'])} |")


def render_markdown(report: dict[str, Any]) -> str:
    lines = ["# Evaluation report", ""]
    runs = ", ".join(report["runs"]) or "not recorded"
    lines.append(f"{report['trials']} trial(s); runs: {runs}; models: {', '.join(report['models']) or 'not recorded'}. "
                 "Cost, time and claude runs are means per trial; cache hit is cache reads over all input tokens.")
    lines += ["", "## By condition", "", HEADER, RULE]
    lines += [_row(name, s) for name, s in report["conditions"].items()]
    if report["comparisons"]:
        lines += ["", f"## Against {report['baseline']} (paired trials, 95% bootstrap interval)", "",
                  "| condition | pairs | cases | pass rate | cost | time |", "|---|---:|---:|---:|---:|---:|"]
        for comp in report["comparisons"]:
            d = comp["diffs"]
            lines.append(f"| {_cell(comp['condition'])} | {comp['pairs']} | {comp['cases']} "
                         f"| {_diff(d['pass_rate'], lambda v: f'{v * 100:.0f} pts')} "
                         f"| {_diff(d['cost_usd'], lambda v: f'${v:.2f}')} "
                         f"| {_diff(d['seconds'], lambda v: f'{v:.0f}s')} |")
    lines += ["", "## By case", ""]
    for case, conds in report["cases"].items():
        lines += [f"### {_cell(case)}", "", HEADER, RULE]
        lines += [_row(name, s) for name, s in conds.items()]
        lines.append("")
    if report["warnings"]:
        lines += ["## Warnings", ""] + [f"- {w}" for w in report["warnings"]]
    return "\n".join(lines).rstrip() + "\n"
