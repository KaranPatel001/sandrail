"""Which tasks could teach a model something, judged from runs it has already done.

Group-based RL methods such as GRPO score each attempt against the average of its group. When every
attempt at a task fails, or every one passes, there is nothing to compare and the group gives no
gradient. So a task is worth training on when a group of attempts is likely to hold both a pass and
a fail. That depends on the model: a task can be useless for a weak one and useful for a strong one.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from .compare import clean, load_result_set
from .runner import RunRecord
from .stats import mixed_group_range, mixed_group_rate, wilson_interval

LABELS = ("useful", "too hard", "too easy")
LIMITS = frozenset({"max_steps", "token_budget"})


@dataclass
class TaskSignal:
    task_id: str
    label: str  # useful | too hard | too easy
    sure: bool  # the whole 95% interval of the solve rate gives the same label
    runs: int
    passed: int
    solve_rate: float
    solve_rate_range: tuple[float, float]
    useful_groups: float
    useful_groups_range: tuple[float, float]
    failed_at_limit: int  # failed runs that ran out of steps or tokens


@dataclass
class SignalReport:
    label: str
    group: int
    min_useful: float
    left_out: int  # runs without a score, or cut short by a failed model call
    tasks: list[TaskSignal]

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=1)


def _label(rate: float, group: int, min_useful: float) -> str:
    if mixed_group_rate(rate, group) >= min_useful:
        return "useful"
    return "too hard" if rate < 0.5 else "too easy"


def judge(task_id: str, runs: list[RunRecord], group: int, min_useful: float) -> TaskSignal:
    passed, n = sum(clean(r) for r in runs), len(runs)
    rate = passed / n
    interval = wilson_interval(passed, n)
    useful = mixed_group_range(*interval, group)
    label = _label(rate, group, min_useful)
    if label == "useful":
        sure = useful[0] >= min_useful
    else:
        sure = all(_label(end, group, min_useful) == label for end in interval)
    return TaskSignal(
        task_id=task_id,
        label=label,
        sure=sure,
        runs=n,
        passed=passed,
        solve_rate=rate,
        solve_rate_range=interval,
        useful_groups=mixed_group_rate(rate, group),
        useful_groups_range=useful,
        failed_at_limit=sum(r.status in LIMITS and not clean(r) for r in runs),
    )


def runs_to_be_sure(group: int, min_useful: float) -> int:
    """How many runs, all failing, it takes to be sure that a task is too hard."""
    n = 1
    while _label(wilson_interval(0, n)[1], group, min_useful) != "too hard":
        n += 1
    return n


def learning_signal(path: Path | str, group: int = 8, min_useful: float = 0.5) -> SignalReport:
    """Judge every task in a results directory written by ``sandrail run``."""
    if group < 2:
        raise ValueError("--group must be at least 2")
    best = mixed_group_rate(0.5, group)
    if not 0 < min_useful < best:
        raise ValueError(f"--min-useful must be above 0 and below {best:.4g}, the most a group of {group} can reach")
    results = load_result_set(path)
    by_task: dict[str, list[RunRecord]] = {}
    for r in results.records:
        if r.status != "model_error":  # the provider failed, so the run says nothing about the model
            by_task.setdefault(r.task_id, []).append(r)
    if not by_task:
        raise ValueError(f"every run in {path} ended in a failed model call; run it again with --resume")
    tasks = [judge(task_id, runs, group, min_useful) for task_id, runs in by_task.items()]
    tasks.sort(key=lambda t: (LABELS.index(t.label), t.task_id))
    kept = sum(t.runs for t in tasks)
    return SignalReport(results.label, group, min_useful, len(results.records) + results.ungraded - kept, tasks)


def _pct(x: float) -> str:
    return f"{x:.0%}"


def _range(bounds: tuple[float, float]) -> str:
    return f"{_pct(bounds[0])} to {_pct(bounds[1])}"


def render_signal(report: SignalReport) -> str:
    lines = [
        f"# Learning signal: `{report.label}`",
        "",
        f"A group of {report.group} attempts teaches the model something only if it holds both a pass and a fail. "
        f"A task is `useful` when at least {_pct(report.min_useful)} of its groups should.",
        "",
        "| Label | Tasks | Sure |",
        "|---|---|---|",
    ]
    for label in LABELS:
        found = [t for t in report.tasks if t.label == label]
        lines.append(f"| {label} | {len(found)} | {sum(t.sure for t in found)} |")
    lines += [
        "",
        "## Per task",
        "",
        "| Task | Label | Passed | Solve rate (95% interval) | Useful groups (range) | Failed at a limit |",
        "|---|---|---|---|---|---|",
    ]
    for t in report.tasks:
        lines.append(
            f"| `{t.task_id}` | {t.label}{'' if t.sure else '?'} | {t.passed}/{t.runs} | "
            f"{_pct(t.solve_rate)} ({_range(t.solve_rate_range)}) | "
            f"{_pct(t.useful_groups)} ({_range(t.useful_groups_range)}) | {t.failed_at_limit or '-'} |"
        )
    lines.append("")
    if not all(t.sure for t in report.tasks):
        lines += [
            "`?` marks a best guess: the runs so far also fit another label. More runs settle it. It takes "
            f"{runs_to_be_sure(report.group, report.min_useful)} runs that all fail to be sure a task is too hard, "
            "and as many that all pass to be sure it is too easy.",
            "",
        ]
    if any(t.failed_at_limit for t in report.tasks):
        lines += [
            "Failed at a limit: the run failed after running out of steps or tokens. Try a higher `--max-steps` "
            "or `--token-budget` before calling such a task too hard.",
            "",
        ]
    if report.left_out:
        lines += [f"{report.left_out} run(s) left out: they have no score, or a model call failed.", ""]
    return "\n".join(lines)
