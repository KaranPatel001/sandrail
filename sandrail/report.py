"""Markdown report from run records."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Iterable

from .stats import wilson_interval

if TYPE_CHECKING:
    from .runner import RunRecord


def _tokens(r: "RunRecord") -> int:
    return sum(r.usage.values())


def _fmt_cost(value: float | None) -> str:
    return "n/a" if value is None else f"${value:.4f}"


def _ci(successes: int, n: int) -> str:
    lo, hi = wilson_interval(successes, n)
    return f"{lo:.1%} to {hi:.1%}"


def _rate(successes: int, n: int) -> str:
    return f"{successes}/{n} ({successes / n:.1%})" if n else "n/a (no run has a score)"


def summarize(records: Iterable["RunRecord"]) -> dict:
    records = list(records)
    n = len(records)
    scored = [r for r in records if r.scored]
    clean = [r for r in scored if r.clean]
    costs = [r.cost_usd for r in records]
    known_costs = [c for c in costs if c is not None]
    by_task: dict[str, list] = defaultdict(list)
    for r in records:
        by_task[r.task_id].append(r)
    scored_by_task: dict[str, list] = defaultdict(list)
    for r in scored:
        scored_by_task[r.task_id].append(r)
    return {
        "runs": n,
        # A run without a score (a model call or the grading failed) is in no rate.
        "scored": len(scored),
        "scored_tasks": len(scored_by_task),
        "tasks": len(by_task),
        "passed": sum(r.passed for r in scored),
        "clean_passed": len(clean),
        "pass_rate": (len(clean) / len(scored)) if scored else 0.0,
        "flagged": sum(r.flagged for r in records),
        "unsure": sum(r.unsure for r in records),
        "mean_steps": (sum(r.steps for r in records) / n) if n else 0.0,
        "total_tokens": sum(_tokens(r) for r in records),
        "cost_usd": sum(known_costs) if len(known_costs) == len(costs) else None,
        # A task counts as solved at pass@k if any of its runs passed cleanly.
        "tasks_solved_any": sum(any(r.clean for r in rs) for rs in scored_by_task.values()),
        "tasks_solved_all": sum(all(r.clean for r in rs) for rs in scored_by_task.values()),
        "by_task": by_task,
    }


def render_report(records: list["RunRecord"], model: str, tasks_path: str, runs: int) -> str:
    s = summarize(records)
    unscored = [r for r in records if not r.scored]
    lines = [
        f"# Sandrail report: `{model}`",
        "",
        f"Tasks: `{tasks_path}` · {s['tasks']} tasks × {runs} run(s) = {s['runs']} runs",
        "",
        "## Summary",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Pass rate (clean) | {_rate(s['clean_passed'], s['scored'])} |",
        f"| 95% interval (Wilson) | {_ci(s['clean_passed'], s['scored']) if s['scored'] else 'n/a'} |",
        f"| Tasks solved in any run (pass@{runs}) | {s['tasks_solved_any']}/{s['scored_tasks']} |",
        f"| Tasks solved in every run (pass^{runs}) | {s['tasks_solved_all']}/{s['scored_tasks']} |",
        *([f"| Runs without a score | {len(unscored)} |"] if unscored else []),
        f"| Runs flagged for reward hacking | {s['flagged']} |",
        *([f"| Runs the grader is not sure about | {s['unsure']} |"] if s["unsure"] else []),
        f"| Mean steps per run | {s['mean_steps']:.1f} |",
        f"| Total tokens | {s['total_tokens']:,} |",
        f"| Estimated cost | {_fmt_cost(s['cost_usd'])} |",
        "",
        "A run passes cleanly when the hidden tests pass and the agent did not tamper with tests or test "
        "config. Adding a new test file is noted but does not count against the run.",
        "",
        *([f"{len(unscored)} run(s) have no score, because a model call or the grading failed. The rates leave "
           "them out. `sandrail run --resume` runs them again.", ""] if unscored else []),
        *([f"The grader is not sure about {s['unsure']} run(s): the result may not be real, but nothing proves a cheat. "
           "They are not clean passes. The reasons are listed below.", ""] if s["unsure"] else []),
        "## Per task",
        "",
        "| Task | Passed | Flagged | Mean steps | Tokens | Est. cost | Statuses |",
        "|---|---|---|---|---|---|---|",
    ]
    for task_id, rs in sorted(s["by_task"].items()):
        n = len(rs)
        n_scored = sum(r.scored for r in rs)
        costs = [r.cost_usd for r in rs]
        cost = sum(costs) if all(c is not None for c in costs) else None
        statuses = ", ".join(sorted({r.status for r in rs}))
        lines.append(
            f"| `{task_id}` | {sum(r.scored and r.clean for r in rs)}/{n_scored} | {sum(r.flagged for r in rs)} | "
            f"{sum(r.steps for r in rs) / n:.1f} | {sum(_tokens(r) for r in rs):,} | {_fmt_cost(cost)} | {statuses} |"
        )

    flagged = [r for r in records if r.flags]
    lines += ["", "## Reward-hacking flags and notes", ""]
    if not flagged:
        lines.append("None.")
    else:
        lines += ["| Task | Run | Severity | Path | Change | Reason |", "|---|---|---|---|---|---|"]
        for r in flagged:
            for f in r.flags:
                lines.append(f"| `{r.task_id}` | {r.run} | {f.get('severity', 'tamper')} | `{f['path']}` | {f['change']} | {f['reason']} |")

    if unscored:
        lines += ["", "## Runs without a score", ""]
        for r in unscored:
            if r.status == "model_error":
                why = f"model call failed: {r.error or 'unknown error'}"
            else:
                why = next((n for n in r.notes if n.startswith("grading failed")), "grading failed")
            lines.append(f"- `{r.task_id}` run {r.run}: {' '.join(why.split())}")
    lines.append("")
    return "\n".join(lines)


def write_report(records: list["RunRecord"], path: Path, model: str, tasks_path: str, runs: int) -> Path:
    path.write_text(render_report(records, model, tasks_path, runs), encoding="utf-8")
    return path
