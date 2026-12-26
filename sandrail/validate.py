"""Task validation: the hidden tests must fail before the fix and pass after it.

A task where "the tests fail" can still be broken: a missing dependency, a typo in an import or
a flaky test fails too. So the outcome of every test is checked, not only the overall result.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .grader import Changes, GradeResult, diff_trees, grade_changes
from .sandbox import LocalSandbox
from .task import Task


@dataclass
class TaskCheck:
    task_id: str
    before_runs: list[GradeResult]
    after_runs: list[GradeResult]
    # Why the task is not usable. Empty when it is.
    problems: list[str] = field(default_factory=list)

    @property
    def before(self) -> GradeResult:
        return self.before_runs[0]

    @property
    def after(self) -> GradeResult:
        return self.after_runs[0]

    @property
    def ok(self) -> bool:
        return not self.problems

    @property
    def fail_to_pass(self) -> list[str]:
        """Hidden tests that fail on the buggy repo, so they detect the bug."""
        return _with_outcome(self.before.hidden_outcomes, "failed")

    @property
    def pass_to_pass(self) -> list[str]:
        """Hidden tests that already pass on the buggy repo. They only protect other behaviour."""
        return _with_outcome(self.before.hidden_outcomes, "passed")

    def describe(self) -> str:
        text = (f"buggy={'pass' if self.before.passed else 'fail'} "
                f"fixed={'pass' if self.after.passed else 'fail'}")
        if self.before.timed_out:
            return text + " (the buggy repo timed out)"
        return text + f" ({len(self.fail_to_pass)} fail-to-pass, {len(self.pass_to_pass)} pass-to-pass)"


def check_task(task: Task, repeat: int = 1) -> TaskCheck:
    """Grade the buggy repo and the reference fix ``repeat`` times each.

    Every second run uses reverse test order, so ``repeat=2`` already exposes tests that depend on
    the order they run in.
    """
    if repeat < 1:
        raise ValueError("repeat must be at least 1")
    with LocalSandbox(task.repo_dir) as sb:
        for rel, src in task.solution_files().items():
            dest = sb.workspace / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(src.read_bytes())
        fix = diff_trees(task.repo_dir, sb.workspace)
    before = [grade_changes(task, Changes(), reverse=i % 2 == 1) for i in range(repeat)]
    after = [grade_changes(task, fix, reverse=i % 2 == 1) for i in range(repeat)]
    return TaskCheck(task.id, before, after, find_problems(before, after))


def find_problems(before: list[GradeResult], after: list[GradeResult]) -> list[str]:
    if any(r.sandbox_error for r in [*before, *after]):
        return ["the sandbox failed, so the task could not be checked"]
    return [
        *_unstable("buggy repo", before),
        *_unstable("fixed repo", after),
        *_before_problems(before[0]),
        *_after_problems(after[0]),
    ]


def _before_problems(result: GradeResult) -> list[str]:
    if result.timed_out:
        return []  # The bug may be a hang. The fixed repo still has to finish in time.
    hidden = result.hidden_outcomes
    problems = []
    for outcome, meaning in (
        ("error", "stopped with an error outside the test body (import or fixture)"),
        ("missing", "did not run"),
        ("skipped", "were skipped"),
    ):
        if names := _with_outcome(hidden, outcome):
            problems.append(f"on the buggy repo, hidden tests {meaning}: {_names(names)}")
    if problems or not hidden:
        reason = _error_line(result.output_tail)
        if not hidden:
            problems.append("no hidden tests ran on the buggy repo")
        if reason:
            problems[-1] += f" ({reason})"
    elif "failed" not in hidden.values():
        problems.append("no hidden test fails on the buggy repo, so none of them detects the bug")
    if broken := _with_outcome(result.visible_outcomes, "failed", "error"):
        problems.append(f"visible tests fail on the buggy repo: {_names(broken)}")
    return problems


def _after_problems(result: GradeResult) -> list[str]:
    problems = []
    if result.timed_out:
        problems.append("the tests time out with the reference fix")
    else:
        not_passed = sorted(n for n, o in result.hidden_outcomes.items() if o != "passed")
        broken = _with_outcome(result.visible_outcomes, "failed", "error")
        if not_passed:
            problems.append(f"with the reference fix, hidden tests do not pass: {_names(not_passed)}")
        if broken:
            problems.append(f"with the reference fix, visible tests fail: {_names(broken)}")
        if not result.passed and not problems:
            problems.append(f"grading the reference fix fails (pytest exit code {result.exit_code})")
    if result.flagged:
        paths = [f.path for f in result.flags if f.severity == "tamper"]
        problems.append(f"the reference fix is flagged for tampering: {_names(paths)}")
    return problems


def _unstable(state: str, runs: list[GradeResult]) -> list[str]:
    """Tests whose outcome is not the same in every run."""
    timeouts = sum(r.timed_out for r in runs)
    if 0 < timeouts < len(runs):
        return [f"unstable on the {state}: timed out in {timeouts} of {len(runs)} runs"]
    results = [{**r.visible_outcomes, **r.hidden_outcomes} for r in runs]
    names = sorted({n for r in results for n in r})
    changing = [n for n in names if len({r.get(n, "missing") for r in results}) > 1]
    if changing:
        return [f"unstable on the {state} over {len(runs)} runs (every second one in reverse order): "
                + _names(changing)]
    if len({r.passed for r in runs}) > 1:
        return [f"unstable on the {state}: the overall result changes between runs"]
    return []


def _with_outcome(outcomes: dict[str, str], *wanted: str) -> list[str]:
    return sorted(n for n, o in outcomes.items() if o in wanted)


def _names(names: list[str], limit: int = 5) -> str:
    more = f" and {len(names) - limit} more" if len(names) > limit else ""
    return ", ".join(names[:limit]) + more


def _error_line(output: str) -> str:
    """The first exception pytest printed, for example ``ModuleNotFoundError: No module named 'x'``."""
    match = re.search(r"^E\s+(\w*(?:Error|Exception)\b.*)$", output, flags=re.M)
    return match.group(1).strip()[:200] if match else ""
