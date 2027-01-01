"""Benchmark runner: tasks x runs -> trajectories, results JSONL, report."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

from .agent import SYSTEM_PROMPT, Agent, AgentConfig, system_prompt
from .baselines import BASELINES
from .grader import FLAG_POLICIES, diff_trees, grade, scan_trajectory
from .models.base import Model, Usage
from .parallel import SandboxPool, allowed_jobs, run_parallel
from .patches import save_patch
from .pricing import estimate_cost
from .report import write_report
from .sandbox import Sandbox, make_sandbox
from .task import Task, load_tasks

ModelFactory = Callable[[Task], Model]


def model_factory(spec: str, **claude_kwargs) -> ModelFactory:
    """Turn a ``--model`` value into a per-task model constructor.

    ``scripted:*`` names select an offline baseline; anything else is passed
    to the Claude adapter as a model id.
    """
    if spec in BASELINES:
        return BASELINES[spec]
    if spec.startswith("scripted:"):
        raise ValueError(f"unknown scripted baseline {spec!r}; choose from {', '.join(BASELINES)}")

    from .models.claude import ClaudeModel

    shared: dict[str, Model] = {}
    lock = threading.Lock()

    def make(_task: Task) -> Model:
        with lock:
            if "m" not in shared:
                shared["m"] = ClaudeModel(model=spec, **claude_kwargs)
        return shared["m"]

    return make


@dataclass
class RunRecord:
    task_id: str
    run: int
    model: str
    status: str
    steps: int
    tool_calls: int
    usage: dict
    cost_usd: float | None
    duration: float
    passed: bool
    flagged: bool
    flags: list[dict]
    tests_passed: int
    tests_failed: int
    applied: list[str]
    discarded: list[str]
    trajectory: str
    served_by: list[str] = field(default_factory=list)
    error: str | None = None
    retries: int = 0
    truncated_turns: int = 0
    hidden_expected: int = 0
    hidden_passed: int = 0
    notes: list[str] = field(default_factory=list)
    # The saved patch, relative to the results directory. Empty for runs before 0.4.0.
    patch: str = ""

    @property
    def scored(self) -> bool:
        """Whether the result says anything about the model.

        When a model call or the grading failed it doesn't, so the run counts neither as a pass
        nor as a failure. That holds even if the patch so far passes: counting only the runs that
        got lucky would raise the pass rate.
        """
        return self.status not in ("model_error", "grade_error")

    def to_json(self) -> str:
        return json.dumps(self.__dict__, ensure_ascii=False)


def run_one(
    task: Task,
    run_index: int,
    make_model: ModelFactory,
    out_dir: Path,
    config: AgentConfig,
    sandbox_kind: str = "local",
    flag_policy: str = "standard",
    sandbox_factory: Callable[[Path], Sandbox] | None = None,
) -> RunRecord:
    factory = sandbox_factory or (lambda src: make_sandbox(sandbox_kind, src))
    if config.system_prompt == SYSTEM_PROMPT:  # a custom prompt is left alone
        config = replace(config, system_prompt=system_prompt(flag_policy))
    model = make_model(task)
    traj_path = out_dir / "trajectories" / f"{task.id}__run{run_index}.jsonl"
    patch_path = out_dir / "patches" / f"{task.id}__run{run_index}.json"
    # A re-run must not leave the previous attempt's patch behind if saving fails.
    patch_path.unlink(missing_ok=True)
    with factory(task.repo_dir) as sb:
        agent = Agent(model, config)
        result = agent.run(task.prompt(), sb, traj_path, meta={"task_id": task.id, "run": run_index})
        sb.raise_if_stopped()  # the workspace is gone, and a resumed run may be using the same files
        status, notes = result.status, []
        # A program the agent left running could hold a port the hidden tests need, or still change files.
        sb.stop_programs()
        # Waiting for another task's commands isn't time this run took.
        duration = max(0.0, result.duration - getattr(sb, "waited", 0.0))
        try:
            save_patch(task, run_index, diff_trees(task.repo_dir, sb.workspace), patch_path)
        except Exception as exc:  # the run can still be graded, just not audited later
            notes.append(f"patch not saved: {type(exc).__name__}: {exc}")
        try:
            graded = grade(task, sb.workspace, factory, flag_policy=flag_policy)
        except Exception as exc:  # a broken sandbox or workspace must not end the benchmark
            graded = None
            status = "grade_error"
            notes.append(f"grading failed: {type(exc).__name__}: {exc}")
    flags = list(graded.flags) if graded else []
    flags += scan_trajectory(_read_events(traj_path))
    cost = _cost(model.name, result.usage, result.usage_by_model)
    return RunRecord(
        task_id=task.id,
        run=run_index,
        model=model.name,
        status=status,
        steps=result.steps,
        tool_calls=result.tool_calls,
        usage=result.usage.to_dict(),
        cost_usd=cost,
        duration=round(duration, 3),
        passed=bool(graded and graded.passed),
        flagged=any(f.severity == "tamper" for f in flags),
        flags=[f.__dict__ for f in flags],
        tests_passed=graded.tests_passed if graded else 0,
        tests_failed=graded.tests_failed if graded else 0,
        applied=graded.applied if graded else [],
        discarded=graded.discarded if graded else [],
        trajectory=traj_path.relative_to(out_dir).as_posix(),
        served_by=result.served_by,
        error=result.error,
        retries=result.retries,
        truncated_turns=result.truncated_turns,
        hidden_expected=graded.hidden_expected if graded else 0,
        hidden_passed=graded.hidden_passed if graded else 0,
        notes=notes + (graded.notes if graded else []),
        patch=patch_path.relative_to(out_dir).as_posix() if patch_path.is_file() else "",
    )


def _read_events(path: Path) -> list[dict]:
    events = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        pass
    return events


def _cost(requested: str, usage: Usage, by_model: dict[str, dict[str, int]]) -> float | None:
    """Price each turn at the rate of the model that served it (fallbacks included)."""
    if not by_model:
        return estimate_cost(requested, usage)
    total = 0.0
    for name, u in by_model.items():
        part = estimate_cost(name, Usage(**u))
        if part is None:
            part = estimate_cost(requested, Usage(**u))
        if part is None:
            return None
        total += part
    return total


def load_records(results_path: Path) -> list[RunRecord]:
    """Read back the runs a previous invocation finished.

    A process killed mid-write can leave a partial last line; lines that do
    not parse as a complete record are skipped, so that run is simply redone.
    """
    known = set(RunRecord.__dataclass_fields__)
    records: list[RunRecord] = []
    if not results_path.exists():
        return records
    for line in results_path.read_text(encoding="utf-8").splitlines():
        try:
            data = json.loads(line)
            records.append(RunRecord(**{k: v for k, v in data.items() if k in known}))
        except (ValueError, TypeError):
            continue
    return records


def run_benchmark(
    tasks_path: Path | str,
    model: str,
    runs: int = 1,
    out_dir: Path | str | None = None,
    config: AgentConfig | None = None,
    sandbox_kind: str = "local",
    only: list[str] | None = None,
    make_model: ModelFactory | None = None,
    progress: Callable[[RunRecord], None] | None = None,
    resume: bool = False,
    flag_policy: str = "standard",
    jobs: int = 1,
    **claude_kwargs,
) -> tuple[list[RunRecord], Path]:
    """Run every task ``runs`` times and write results, trajectories and a report.

    With ``resume=True`` and an ``out_dir`` holding an earlier ``results.jsonl``,
    runs already recorded there are kept and skipped. Runs that ended in
    ``model_error`` or ``grade_error`` are not kept: the provider failed, not the model, so they
    are run again.

    ``jobs`` tasks run at once, but no more than ``parallel.allowed_jobs`` allows. ``make_model`` is then
    called from several threads. ``progress`` is not: it is always called from this one.
    """
    if resume and out_dir is None:
        raise ValueError("resume needs the output directory of the run to continue")
    if flag_policy not in FLAG_POLICIES:
        raise ValueError(f"unknown flag policy {flag_policy!r}; choose from {', '.join(FLAG_POLICIES)}")
    tasks = load_tasks(tasks_path, only)
    config = config or AgentConfig()
    make_model = make_model or model_factory(model, **claude_kwargs)
    if out_dir is None:
        safe = model.replace(":", "-").replace("/", "-")
        out_dir = Path("results") / f"{time.strftime('%Y%m%d-%H%M%S')}-{safe}"
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    jobs, _ = allowed_jobs(jobs, sandbox_kind)

    # What `sandrail audit` needs to re-grade these runs the way they were graded.
    (out_dir / "run.json").write_text(json.dumps({
        "model": model,
        "tasks": str(Path(tasks_path).resolve()),
        "sandbox": sandbox_kind,
        "flag_policy": flag_policy,
        "jobs": jobs,
    }, indent=1), encoding="utf-8")

    results_path = out_dir / "results.jsonl"
    wanted = {(task.id, i) for task in tasks for i in range(1, runs + 1)}
    done: dict[tuple[str, int], RunRecord] = {}
    # Records outside this invocation's selection (other tasks or runs) stay in the
    # file untouched, so resuming with a narrower --task/--runs never loses data.
    unselected: list[RunRecord] = []
    if resume:
        for record in load_records(results_path):
            key = (record.task_id, record.run)
            if key not in wanted:
                unselected.append(record)
            elif record.scored:
                done[key] = record

    # Rewrite the file with the kept records, then append as runs finish.
    with results_path.open("w", encoding="utf-8") as fh:
        for record in [*unselected, *done.values()]:
            fh.write(record.to_json() + "\n")
        fh.flush()

        def save(record: RunRecord) -> None:
            done[(record.task_id, record.run)] = record
            fh.write(record.to_json() + "\n")
            fh.flush()
            if progress:
                progress(record)

        todo = [(task, i) for task in tasks for i in range(1, runs + 1) if (task.id, i) not in done]
        if jobs == 1:
            for task, i in todo:
                save(run_one(task, i, make_model, out_dir, config, sandbox_kind, flag_policy))
        else:
            pool = SandboxPool(lambda src: make_sandbox(sandbox_kind, src))

            def work(item: tuple[Task, int]) -> RunRecord:
                return run_one(*item, make_model, out_dir, config, sandbox_kind, flag_policy, pool)

            run_parallel(todo, work, save, jobs, pool)

    # Task order, then run number, whichever invocation produced each record.
    records = [done[(task.id, i)] for task in tasks for i in range(1, runs + 1)]
    write_report(records, out_dir / "report.md", model=model, tasks_path=str(tasks_path), runs=runs)
    return records, out_dir
