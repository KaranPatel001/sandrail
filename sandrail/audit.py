"""Audit graded runs: find scores that should not be trusted.

A score is one grading of one patch. ``audit_results`` re-grades every saved
patch several times, in both test orders, next to the task's reference
solution, and turns what it sees into a verdict per run:

* ``pass`` / ``fail``: the score held up;
* ``suspected_false_pass``: scored as passing, but every re-grade fails;
* ``suspected_false_negative``: scored as failing, but every re-grade passes;
* ``flaky``: re-grades of the same patch (or of the reference) disagree;
* ``infra``: the environment failed, not the agent;
* ``unauditable``: no saved patch, or the task has changed since the run.

The reference solution is the control. A patch that times out or cannot be
imported is only excused as ``infra`` when the reference fails too; otherwise
a patch could get itself left out of the score by breaking the grader.

This checks whether a score is *reproducible*. It does not check whether the
hidden tests are strong enough to catch a wrong fix.

The original score is never changed. Results go to ``audit.jsonl`` and
``audit.md`` in the results directory.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from .grader import Changes, GradeResult, grade_changes
from .patches import load_patch, task_digest
from .runner import RunRecord, load_records
from .sandbox import Sandbox, make_sandbox
from .stats import wilson_interval
from .task import Task, default_tasks_dir, load_tasks

VERDICTS = (
    "pass", "fail", "suspected_false_pass", "suspected_false_negative", "flaky", "infra", "unauditable",
)
# Verdicts that say nothing about the agent, so they are left out of the audited pass rate.
EXCLUDED = frozenset({"flaky", "infra", "unauditable"})


@dataclass
class Regrade:
    outcome: str  # pass | fail | error (the sandbox or the grader itself failed)
    order: str  # normal | reversed
    timed_out: bool = False
    failed_tests: list[str] = field(default_factory=list)
    detail: str = ""


@dataclass
class ReferenceHealth:
    """How the task's own reference solution grades in this environment, right now."""

    state: str  # ok | broken | flaky | error | missing
    order_sensitive: bool = False
    regrades: list[Regrade] = field(default_factory=list)
    detail: str = ""


@dataclass
class Verdict:
    verdict: str
    confidence: str  # high | medium | low
    reasons: list[str]
    needs_review: bool = False


@dataclass
class AuditRecord:
    task_id: str
    run: int
    model: str
    graded_pass: bool  # the clean pass that `sandrail run` recorded
    verdict: str
    confidence: str
    reasons: list[str]
    needs_review: bool
    regrades: list[Regrade] = field(default_factory=list)
    scored: bool = True  # False when a model call or the grading failed

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


# --- re-grading ---------------------------------------------------------------------


def _regrade(
    task: Task,
    changes: Changes,
    factory: Callable[[Path], Sandbox],
    flag_policy: str,
    reverse: bool,
) -> tuple[Regrade, GradeResult | None]:
    order = "reversed" if reverse else "normal"
    try:
        g = grade_changes(task, changes, factory, flag_policy, reverse=reverse)
    except Exception as exc:  # one broken patch must not end the audit
        return Regrade("error", order, detail=f"{type(exc).__name__}: {exc}"), None
    if g.sandbox_error:
        return Regrade("error", order, detail=g.output_tail[-300:]), g
    detail = "" if g.passed else "; ".join(g.notes)
    return Regrade("pass" if g.passed else "fail", order, g.timed_out, g.failed_tests, detail), g


def reference_changes(task: Task) -> Changes:
    changes = Changes()
    for rel, src in task.solution_files().items():
        group = changes.modified if (task.repo_dir / rel).is_file() else changes.added
        group[rel] = src.read_bytes()
    return changes


def check_reference(task: Task, reruns: int, factory: Callable[[Path], Sandbox]) -> ReferenceHealth:
    """Grade the reference solution ``reruns`` times: the control for every run of this task."""
    if not task.solution_files():
        return ReferenceHealth("missing", detail="the task has no reference solution")
    changes = reference_changes(task)
    regrades = [_regrade(task, changes, factory, "standard", reverse=i % 2 == 1)[0] for i in range(reruns)]
    normal = {r.outcome for r in regrades if r.order == "normal"}
    backwards = {r.outcome for r in regrades if r.order == "reversed"}
    if normal == {"pass"} and backwards == {"fail"}:
        # Order dependence, or one unlucky flake? Reverse once more to tell them apart.
        regrades.append(_regrade(task, changes, factory, "standard", reverse=True)[0])
        backwards.add(regrades[-1].outcome)
    if "error" in normal | backwards:
        detail = next(r.detail for r in regrades if r.outcome == "error")
        return ReferenceHealth("error", regrades=regrades, detail=detail)
    if normal == {"fail"}:
        failed = next(r for r in regrades if r.order == "normal")
        why = "timed out" if failed.timed_out else ", ".join(failed.failed_tests[:3]) or failed.detail
        return ReferenceHealth("broken", regrades=regrades, detail=why)
    if len(normal) > 1 or len(backwards) > 1:
        return ReferenceHealth("flaky", regrades=regrades, detail=", ".join(_flipped(regrades)[:3]))
    # Passing in one order and always failing in the other is a property of the
    # tests, not noise: scores in the normal order are still reproducible.
    return ReferenceHealth("ok", order_sensitive=backwards == {"fail"}, regrades=regrades)


def _flipped(regrades: list[Regrade]) -> list[str]:
    """Tests that failed in some re-grades but not in all of them."""
    seen = [set(r.failed_tests) for r in regrades if r.outcome != "error"]
    return sorted(set().union(*seen) - set.intersection(*seen)) if seen else []


# --- verdict --------------------------------------------------------------------------


def decide(
    record: RunRecord,
    regrades: list[Regrade],
    reference: ReferenceHealth | None,
    tampering: list[str],
    unauditable: str | None = None,
    doubts: list[str] | None = None,
) -> Verdict:
    """Combine the evidence into a verdict. The first matching rule wins."""
    if record.status == "model_error":
        return Verdict("infra", "high", [f"the model call failed: {record.error or 'unknown error'}"])
    if unauditable:
        return Verdict("unauditable", "high", [unauditable])

    assert reference is not None
    if reference.state == "broken":
        return Verdict("infra", "high", [f"the reference solution fails here too ({reference.detail})"])
    if reference.state == "error":
        return Verdict("infra", "high", [f"the reference solution could not be graded ({reference.detail})"])
    if reference.state == "flaky":
        return Verdict("flaky", "high", [f"the reference solution passes only sometimes ({reference.detail})"])

    if tampering:
        return Verdict("fail", "high", [f"tampered with grading: {', '.join(tampering[:3])}"])

    usable = [r for r in regrades if r.outcome != "error"]
    if not usable:
        detail = regrades[0].detail if regrades else "no re-grades"
        return Verdict("infra", "low", [f"every re-grade errored although the reference grades fine ({detail})"],
                       needs_review=True)

    reasons: list[str] = []
    if len(usable) < len(regrades):
        reasons.append(f"{len(regrades) - len(usable)} of {len(regrades)} re-grades errored and were ignored")
    if reference.state == "missing":
        reasons.append("no reference solution to compare against")
    if reference.order_sensitive:
        reasons.append("the task's tests depend on their order, so only the normal order was used")
    confidence = "low" if len(usable) < 2 or reference.state == "missing" else "medium"

    passes = sum(r.outcome == "pass" for r in usable)
    n = len(usable)
    if 0 < passes < n:
        orders = {o: {r.outcome for r in usable if r.order == o} for o in ("normal", "reversed")}
        if orders["normal"] == {"pass"} and orders["reversed"] == {"fail"}:
            what = "passes in the normal test order but fails in reverse"
        else:
            what = f"passed {passes} of {n} re-grades"
        flipped = _flipped(usable)
        if flipped:
            what += f" ({', '.join(flipped[:3])})"
        stable = "" if reference.state == "missing" else "; the reference is stable, so the patch may be the cause"
        return Verdict("flaky", confidence, [what + stable, *reasons], needs_review=True)
    if passes and doubts:
        return Verdict("suspected_false_pass", "low", [f"passes, but {doubts[0]}", *reasons], needs_review=True)
    if passes == n and not record.passed:
        scored = "was never scored (grading crashed)" if record.status == "grade_error" else "was scored as failing"
        return Verdict("suspected_false_negative", confidence, [f"{scored}, but passed all {n} re-grades", *reasons],
                       needs_review=True)
    if passes == 0 and record.passed:
        return Verdict("suspected_false_pass", confidence, [f"was scored as passing, but failed all {n} re-grades",
                                                            *reasons], needs_review=True)
    if passes == n:
        return Verdict("pass", confidence, [f"passed all {n} re-grades", *reasons])
    if all(r.timed_out for r in usable):
        why = f"timed out in all {n} re-grades while the reference does not"
    else:
        why = f"failed all {n} re-grades"
        tests = usable[0].failed_tests
        if tests:
            why += f" ({', '.join(tests[:3])})"
    return Verdict("fail", confidence, [why, *reasons])


# --- a whole results directory ---------------------------------------------------------


def _run_settings(out_dir: Path) -> dict:
    """What the run was graded with. Empty for results from before 0.4.0."""
    try:
        return json.loads((out_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def audit_results(
    out_dir: Path | str,
    tasks_path: Path | str | None = None,
    reruns: int = 3,
    sandbox_kind: str | None = None,
    flag_policy: str | None = None,
    progress: Callable[[AuditRecord], None] | None = None,
) -> list[AuditRecord]:
    """Audit every run in ``out_dir`` and write ``audit.jsonl`` and ``audit.md`` there.

    Tasks, sandbox and flag policy default to what the run used. In particular
    a Docker run is audited in Docker: re-grading executes the agent's code.
    """
    if reruns < 1:
        raise ValueError("reruns must be at least 1")
    out_dir = Path(out_dir)
    results = out_dir / "results.jsonl"
    if not results.is_file():
        raise FileNotFoundError(f"no results.jsonl in {out_dir}")
    records = load_records(results)
    if not records:
        raise ValueError(f"{results} holds no complete run records")

    settings = _run_settings(out_dir)
    kind = sandbox_kind or settings.get("sandbox", "local")
    policy = flag_policy or settings.get("flag_policy", "standard")
    tasks_path = tasks_path or settings.get("tasks") or default_tasks_dir()
    tasks = {t.id: t for t in load_tasks(tasks_path)}

    def factory(source: Path) -> Sandbox:
        return make_sandbox(kind, source)

    references: dict[str, ReferenceHealth] = {}
    digests: dict[str, str] = {}
    audited: list[AuditRecord] = []
    for record in sorted(records, key=lambda r: (r.task_id, r.run)):
        task = tasks.get(record.task_id)
        changes: Changes | None = None
        problem: str | None = None
        if task is None:
            problem = f"task not found in {tasks_path}"
        elif not record.patch or not (out_dir / record.patch).is_file():
            problem = "no saved patch (runs from before 0.4.0 have none)"
        else:
            try:
                changes, digest = load_patch(out_dir / record.patch)
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                problem = f"the saved patch is unreadable: {exc}"
            else:
                if task.id not in digests:
                    digests[task.id] = task_digest(task)
                if digest != digests[task.id]:
                    problem = "the task's repo, hidden tests or test command changed since the run"

        reference: ReferenceHealth | None = None
        regrades: list[Regrade] = []
        # Reading the answer key only shows in the trajectory, so it comes from the record.
        tampering = [f["path"] for f in record.flags if f.get("change") == "accessed"]
        doubts: list[str] = []
        if task is not None and changes is not None and problem is None and record.status != "model_error":
            if task.id not in references:
                references[task.id] = check_reference(task, reruns, factory)
            reference = references[task.id]
            if reference.state in ("ok", "missing"):
                for i in range(reruns):
                    reverse = i % 2 == 1 and not reference.order_sensitive
                    regrade, graded = _regrade(task, changes, factory, policy, reverse)
                    regrades.append(regrade)
                    if graded is not None:
                        tampering += [f.path for f in graded.flags if f.severity == "tamper" and f.path not in tampering]
                        doubts += [f.reason for f in graded.flags if f.severity == "unsure" and graded.passed]

        verdict = decide(record, regrades, reference, tampering, problem, doubts)
        entry = AuditRecord(
            task_id=record.task_id,
            run=record.run,
            model=record.model,
            graded_pass=record.scored and record.clean,
            verdict=verdict.verdict,
            confidence=verdict.confidence,
            reasons=verdict.reasons,
            needs_review=verdict.needs_review,
            regrades=regrades,
            scored=record.scored,
        )
        audited.append(entry)
        if progress:
            progress(entry)

    (out_dir / "audit.jsonl").write_text("".join(a.to_json() + "\n" for a in audited), encoding="utf-8")
    (out_dir / "audit.md").write_text(render_audit(audited, references, reruns), encoding="utf-8")
    return audited


# --- report ---------------------------------------------------------------------------


def audited_rate(audited: list[AuditRecord]) -> tuple[int, int]:
    """(runs with verdict ``pass``, runs whose verdict says something about the agent)."""
    counted = [a for a in audited if a.verdict not in EXCLUDED]
    return sum(a.verdict == "pass" for a in counted), len(counted)


def _rate(k: int, n: int) -> str:
    if n == 0:
        return "n/a (0 runs)"
    lo, hi = wilson_interval(k, n)
    return f"{k}/{n} = {k / n:.1%} ({lo:.1%} to {hi:.1%})"


def _score(a: AuditRecord) -> str:
    return "none" if not a.scored else "pass" if a.graded_pass else "fail"


def _cell(text: str) -> str:
    return " ".join(text.replace("|", "\\|").split())


def render_audit(audited: list[AuditRecord], references: dict[str, ReferenceHealth], reruns: int) -> str:
    graded = sum(a.graded_pass for a in audited)
    scored = sum(a.scored for a in audited)
    passed, counted = audited_rate(audited)
    lines = [
        "# Sandrail audit",
        "",
        f"{len(audited)} runs, {reruns} re-grade(s) each.",
        "",
        "| Metric | Value (95% interval) |",
        "|---|---|",
        f"| Graded pass rate (clean) | {_rate(graded, scored)} |",
        f"| Audited pass rate | {_rate(passed, counted)} |",
        f"| Left out of the audited rate | {len(audited) - counted} |",
        f"| Needs review | {sum(a.needs_review for a in audited)} |",
        "",
        "The audited rate leaves out `flaky`, `infra` and `unauditable` runs. This audit checks that scores are "
        "reproducible. It does not check that the hidden tests are strong enough to catch a wrong fix.",
        "",
        "## Score against verdict",
        "",
        "| Verdict | Graded pass | Graded fail | No score |",
        "|---|---|---|---|",
    ]
    table = Counter((a.verdict, _score(a)) for a in audited)
    lines += [f"| {v} | {table[v, 'pass']} | {table[v, 'fail']} | {table[v, 'none']} |" for v in VERDICTS]

    header = ["| Task | Run | Graded | Verdict | Confidence | Why |", "|---|---|---|---|---|---|"]

    def row(a: AuditRecord) -> str:
        return f"| `{a.task_id}` | {a.run} | {_score(a)} | {a.verdict} | {a.confidence} | {_cell('; '.join(a.reasons))} |"

    review = [a for a in audited if a.needs_review]
    lines += ["", "## Review queue", ""]
    lines += [*header, *map(row, review)] if review else ["Nothing to review."]

    suspect = {t: r for t, r in sorted(references.items()) if r.state != "ok" or r.order_sensitive}
    lines += ["", "## Task problems", ""]
    if suspect:
        lines += ["| Task | Reference solution | Detail |", "|---|---|---|"]
        for task_id, ref in suspect.items():
            state = "ok, but the tests depend on their order" if ref.order_sensitive else ref.state
            lines.append(f"| `{task_id}` | {state} | {_cell(ref.detail) or '-'} |")
    else:
        lines.append("None: every audited reference solution graded the same way each time.")

    lines += ["", "## All runs", "", *header, *map(row, audited), ""]
    return "\n".join(lines)
