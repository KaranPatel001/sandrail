"""Compare benchmark result directories side by side.

Each input is a directory written by ``sandrail run`` (it holds a
``results.jsonl``). The first one is the baseline; every other one is
compared against it on the tasks both have run.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .audit import AuditRecord, VERDICTS, audited_rate
from .runner import RunRecord, load_records
from .stats import mean, paired_bootstrap_ci, pass_at_k, wilson_interval


def clean(r: RunRecord) -> bool:
    return r.passed and not r.flagged


@dataclass
class ResultSet:
    label: str
    path: Path
    records: list[RunRecord]  # runs with a score only
    left_out: int = 0
    audit_rate: tuple[int, int] | None = None

    @property
    def by_task(self) -> dict[str, list[RunRecord]]:
        out: dict[str, list[RunRecord]] = defaultdict(list)
        for r in self.records:
            out[r.task_id].append(r)
        return dict(out)

    def task_rate(self, task_id: str) -> float:
        rs = self.by_task.get(task_id, [])
        return mean([1.0 if clean(r) else 0.0 for r in rs])

    def runs_per_task(self) -> int:
        counts = [len(rs) for rs in self.by_task.values()]
        return min(counts) if counts else 0


def _load_audit_rate(path: Path) -> tuple[int, int] | None:
    if not path.is_file():
        return None
    known = set(AuditRecord.__dataclass_fields__)
    records = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            data = json.loads(line)
            record = AuditRecord(**{k: v for k, v in data.items() if k in known})
            if record.verdict not in VERDICTS:
                raise ValueError(f"unknown verdict: {record.verdict}")
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid audit record in {path}, line {number}: {exc}") from exc
        records.append(record)
    return audited_rate(records)


def load_result_set(path: Path | str, label: str | None = None) -> ResultSet:
    path = Path(path)
    results = path / "results.jsonl" if path.is_dir() else path
    if not results.is_file():
        raise FileNotFoundError(f"no results.jsonl in {path}")
    records = load_records(results)
    if not records:
        raise ValueError(f"{results} holds no complete run records")
    scored = [r for r in records if r.scored]
    if not scored:
        raise ValueError(f"no run in {results} has a score; run it again with --resume")
    if label is None:
        models = sorted({r.model for r in records})
        label = models[0] if len(models) == 1 else path.name
    rate = _load_audit_rate(results.with_name("audit.jsonl")) if results.name == "results.jsonl" else None
    return ResultSet(label=label, path=path, records=scored,
                     left_out=len(records) - len(scored), audit_rate=rate)


def _labels_unique(sets: list[ResultSet]) -> None:
    seen: dict[str, int] = {}
    for s in sets:
        if s.label in seen:
            seen[s.label] += 1
            s.label = f"{s.label} ({s.path.name})"
        else:
            seen[s.label] = 1


def _pct(x: float) -> str:
    return f"{x:.1%}"


def _audited_cell(rate: tuple[int, int] | None) -> str:
    if rate is None:
        return "n/a"
    passed, total = rate
    if total == 0:
        return "n/a (0 runs)"
    lo, hi = wilson_interval(passed, total)
    return f"{passed}/{total} = {_pct(passed / total)} ({_pct(lo)} to {_pct(hi)})"


def _pass_at_k_mean(rs: ResultSet, k: int) -> float | None:
    vals = []
    for runs in rs.by_task.values():
        if len(runs) < k:
            return None
        vals.append(pass_at_k(len(runs), sum(clean(r) for r in runs), k))
    return mean(vals)


def render_comparison(sets: list[ResultSet], ks: tuple[int, ...] = (1,), iterations: int = 10_000) -> str:
    if len(sets) < 2:
        raise ValueError("compare needs at least two result sets")
    _labels_unique(sets)
    base = sets[0]
    lines = ["# Sandrail comparison", "", f"Baseline: **{base.label}** (`{base.path}`)", ""]

    # Overall table.
    k_headers = " | ".join(f"pass@{k}" for k in ks)
    lines += [
        f"| Result set | Tasks | Runs | Clean pass rate (95% CI) | {k_headers} | Flagged | Mean steps | Tokens | Est. cost | Audited pass rate (95% CI) |",
        "|---|---|---|---|" + "---|" * len(ks) + "---|---|---|---|---|",
    ]
    for s in sets:
        n = len(s.records)
        c = sum(clean(r) for r in s.records)
        lo, hi = wilson_interval(c, n)
        ks_cells = []
        for k in ks:
            v = _pass_at_k_mean(s, k)
            ks_cells.append("n/a" if v is None else _pct(v))
        costs = [r.cost_usd for r in s.records]
        cost = "n/a" if any(x is None for x in costs) else f"${sum(costs):.4f}"
        tokens = sum(sum(r.usage.values()) for r in s.records)
        lines.append(
            f"| {s.label} | {len(s.by_task)} | {n} | {c}/{n} = {_pct(c / n)} ({_pct(lo)} to {_pct(hi)}) | "
            f"{' | '.join(ks_cells)} | {sum(r.flagged for r in s.records)} | "
            f"{mean([r.steps for r in s.records]):.1f} | {tokens:,} | {cost} | {_audited_cell(s.audit_rate)} |"
        )
    lines += [
        "",
        "Clean pass = hidden tests pass and nothing was flagged. The interval is a Wilson score interval over runs. "
        "pass@k is the unbiased estimator, averaged over tasks (n/a when a task has fewer than k runs).",
        "Audited pass rate uses the saved audit verdicts, excluding flaky, infra and unauditable runs. "
        "Re-run the audit after changing the results.",
    ]
    for s in sets:
        if s.left_out:
            lines += ["", f"{s.label}: {s.left_out} run(s) left out. They have no score, because a model call or the "
                      "grading failed. `sandrail run --resume` runs them again."]

    # Paired differences against the baseline.
    lines += ["", "## Against the baseline", "",
              "| Result set | Shared tasks | Change in clean pass rate (95% bootstrap CI over tasks) | Better | Worse |",
              "|---|---|---|---|---|"]
    for s in sets[1:]:
        shared = sorted(set(base.by_task) & set(s.by_task))
        a = [base.task_rate(t) for t in shared]
        b = [s.task_rate(t) for t in shared]
        diff, lo, hi = paired_bootstrap_ci(a, b, iterations=iterations)
        better = sum(y > x for x, y in zip(a, b))
        worse = sum(y < x for x, y in zip(a, b))
        sign = "+" if diff >= 0 else ""
        lines.append(f"| {s.label} | {len(shared)} | {sign}{diff * 100:.1f} pts ({lo * 100:+.1f} to {hi * 100:+.1f}) | {better} | {worse} |")
    lines += ["", "A difference whose interval includes 0 is not distinguishable from noise at this sample size."]

    # Per-task matrix.
    all_tasks = sorted(set().union(*(s.by_task for s in sets)))
    header = " | ".join(s.label for s in sets)
    lines += ["", "## Per task", "", f"| Task | {header} |", "|---|" + "---|" * len(sets)]
    flips: list[str] = []
    for t in all_tasks:
        cells = []
        for s in sets:
            rs = s.by_task.get(t)
            if not rs:
                cells.append("-")
                continue
            c = sum(clean(r) for r in rs)
            f = sum(r.flagged for r in rs)
            cells.append(f"{c}/{len(rs)}" + (f" ({f} flagged)" if f else ""))
        lines.append(f"| `{t}` | {' | '.join(cells)} |")
        for s in sets[1:]:
            if t in base.by_task and t in s.by_task:
                ra, rb = base.task_rate(t), s.task_rate(t)
                if ra == 1.0 and rb == 0.0:
                    flips.append(f"- `{t}`: solved by {base.label} in every run, never by {s.label}")
                elif ra == 0.0 and rb == 1.0:
                    flips.append(f"- `{t}`: solved by {s.label} in every run, never by {base.label}")
    lines += ["", "Cells show clean passes / runs; flagged runs are counted in brackets.", "", "## Flips", ""]
    lines += flips or ["None."]
    lines.append("")
    return "\n".join(lines)


def compare_dirs(paths: list[Path | str], ks: tuple[int, ...] = (1,), labels: list[str] | None = None) -> str:
    labels = labels or []
    sets = [load_result_set(p, labels[i] if i < len(labels) else None) for i, p in enumerate(paths)]
    return render_comparison(sets, ks)
