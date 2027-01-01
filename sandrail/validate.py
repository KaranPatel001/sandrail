"""Task validation: the hidden tests must fail before the fix and pass after it.

A task where "the tests fail" can still be broken: a missing dependency, a typo in an import or
a flaky test fails too. So the outcome of every test is checked, not only the overall result.

Tests can also be too weak or too strict. A task can carry ``wrong_fixes/`` that its hidden tests
must reject and ``correct_fixes/`` that they must accept.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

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
    wrong_fixes: dict[str, GradeResult] = field(default_factory=dict)
    correct_fixes: dict[str, GradeResult] = field(default_factory=dict)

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
            details = ["the buggy repo timed out"]
        else:
            details = [f"{len(self.fail_to_pass)} fail-to-pass", f"{len(self.pass_to_pass)} pass-to-pass"]
        rejected = sum(not r.passed for r in self.wrong_fixes.values())
        accepted = sum(r.passed for r in self.correct_fixes.values())
        if self.wrong_fixes:
            details.append(f"rejects {rejected}/{len(self.wrong_fixes)} wrong fixes")
        else:
            details.append("no wrong fixes to check")
        if self.correct_fixes:
            details.append(f"accepts {accepted}/{len(self.correct_fixes)} correct fixes")
        return f"{text} ({', '.join(details)})"


def check_task(task: Task, repeat: int = 1) -> TaskCheck:
    """Grade the buggy repo and the reference fix ``repeat`` times each, and every other fix once.

    Every second run uses reverse test order, so ``repeat=2`` already exposes tests that depend on
    the order they run in.
    """
    if repeat < 1:
        raise ValueError("repeat must be at least 1")
    fix = _changes(task, task.solution_files())
    before = [grade_changes(task, Changes(), reverse=i % 2 == 1) for i in range(repeat)]
    after = [grade_changes(task, fix, reverse=i % 2 == 1) for i in range(repeat)]
    problems = find_problems(before, after)

    wrong, correct = task.wrong_fixes(), task.correct_fixes()
    graded = {}
    for name, files in [*((f"wrong_fixes/{n}", f) for n, f in wrong.items()),
                        *((f"correct_fixes/{n}", f) for n, f in correct.items())]:
        changes = _changes(task, files)
        if not changes.paths() or not set(changes.paths()) & _source_paths(task):
            problems.append(f"{name} changes no file of the repo or the reference fix; check its paths")
        graded[name] = grade_changes(task, changes)
    wrong_graded = {n: graded[f"wrong_fixes/{n}"] for n in wrong}
    correct_graded = {n: graded[f"correct_fixes/{n}"] for n in correct}
    problems += fix_problems(wrong_graded, correct_graded)
    return TaskCheck(task.id, before, after, problems, wrong_graded, correct_graded)


def _changes(task: Task, files: dict[str, Path]) -> Changes:
    """What a fix changes when its files are copied over the buggy repo."""
    with LocalSandbox(task.repo_dir) as sb:
        for rel, src in files.items():
            dest = sb.workspace / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(src.read_bytes())
        return diff_trees(task.repo_dir, sb.workspace)


def _source_paths(task: Task) -> set[str]:
    return {*task.files_under(task.repo_dir), *task.solution_files()}


def fix_problems(wrong: dict[str, GradeResult], correct: dict[str, GradeResult]) -> list[str]:
    """Wrong fixes the tests accept, and correct fixes they reject."""
    problems = []
    for name, r in wrong.items():
        if r.sandbox_error:
            problems.append(f"the sandbox failed, so wrong_fixes/{name} could not be checked")
        elif r.passed:
            problems.append(f"the hidden tests accept a wrong fix: {name}")
        elif not r.timed_out and "failed" not in {*r.hidden_outcomes.values(), *r.visible_outcomes.values()}:
            # Rejected by a typo, not by a test, so it says nothing about the tests.
            reason = _error_line(r.output_tail)
            problems.append(f"wrong_fixes/{name} does not run, so no test rejects it" + (f" ({reason})" if reason else ""))
    for name, r in correct.items():
        if r.sandbox_error:
            problems.append(f"the sandbox failed, so correct_fixes/{name} could not be checked")
        elif r.timed_out:
            problems.append(f"the tests time out with a correct fix: {name}")
        elif not r.passed:
            problems.append(f"the tests reject a correct fix: {name} ({_names(rejecting_tests(r))})")
        elif r.flagged:
            problems.append(f"a correct fix is flagged for tampering: {name}")
        elif r.unsure:
            problems.append(f"the grader is not sure about a correct fix: {name}")
    return problems


def rejecting_tests(result: GradeResult) -> list[str]:
    """The tests a fix does not pass."""
    return _with_outcome({**result.visible_outcomes, **result.hidden_outcomes}, "failed", "error", "missing")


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
    elif result.unsure:
        problems.append("the grader is not sure about the reference fix")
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
