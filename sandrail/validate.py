"""Task validation: the hidden tests must fail before the fix and pass after it."""

from __future__ import annotations

from dataclasses import dataclass

from .grader import GradeResult, grade
from .sandbox import LocalSandbox
from .task import Task


@dataclass
class TaskCheck:
    task_id: str
    before: GradeResult
    after: GradeResult

    @property
    def ok(self) -> bool:
        return (not self.before.passed) and self.after.passed and not self.after.flagged

    def describe(self) -> str:
        return (f"buggy={'pass' if self.before.passed else 'fail'} "
                f"fixed={'pass' if self.after.passed else 'fail'}"
                + (" (reference fix flagged)" if self.after.flagged else ""))


def check_task(task: Task) -> TaskCheck:
    with LocalSandbox(task.repo_dir) as sb:
        before = grade(task, sb.workspace)
    with LocalSandbox(task.repo_dir) as sb:
        for rel, src in task.solution_files().items():
            dest = sb.workspace / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(src.read_bytes())
        after = grade(task, sb.workspace)
    return TaskCheck(task.id, before, after)
