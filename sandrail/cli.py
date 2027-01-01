"""Command-line interface: ``sandrail run | audit | validate | attack | list | compare | signal | import-pr``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .agent import AgentConfig
from .audit import AuditRecord, audit_results, audited_rate
from .grader import FLAG_POLICIES
from .runner import RunRecord, run_benchmark
from .task import default_tasks_dir, load_task, load_tasks
from .validate import check_task, rejecting_tests


def _progress(record: RunRecord) -> None:
    mark = "NONE" if not record.scored else "PASS" if record.clean else "FAIL"
    if record.scored and record.passed and record.unsure and not record.flagged:
        mark = "UNSURE"
    flag = " [FLAGGED]" if record.flagged else ""
    print(f"  {mark}{flag}  {record.task_id} run {record.run}  steps={record.steps} status={record.status}", flush=True)


def cmd_run(args: argparse.Namespace) -> int:
    config = AgentConfig(
        max_steps=args.max_steps,
        token_budget=args.token_budget,
        command_timeout=args.command_timeout,
    )
    claude_kwargs = {}
    if not args.model.startswith("scripted:"):
        claude_kwargs = {"effort": args.effort, "fallbacks": not args.no_fallbacks}
    out_dir = args.out
    if args.resume is not None:
        if args.out is not None and args.out != args.resume:
            print("--resume already names the output directory; drop --out", file=sys.stderr)
            return 2
        if not (args.resume / "results.jsonl").exists():
            print(f"nothing to resume: {args.resume / 'results.jsonl'} does not exist", file=sys.stderr)
            return 2
        out_dir = args.resume
        print(f"Resuming {args.resume}")
    print(f"Running {args.model} on {args.tasks} ({args.runs} run(s) per task)")
    records, out_dir = run_benchmark(
        args.tasks,
        args.model,
        runs=args.runs,
        out_dir=out_dir,
        resume=args.resume is not None,
        config=config,
        sandbox_kind=args.sandbox,
        only=args.task or None,
        progress=_progress,
        flag_policy=args.flag_policy,
        **claude_kwargs,
    )
    clean = sum(r.scored and r.clean for r in records)
    flagged = sum(r.flagged for r in records)
    scored = sum(r.scored for r in records)
    unsure = sum(r.unsure for r in records)
    print(f"\n{clean}/{scored} runs passed cleanly, {flagged} flagged" + (f", {unsure} unsure (see the report)" if unsure else ""))
    if scored < len(records):
        print(f"{len(records) - scored} run(s) have no score, because a model call or the grading failed. "
              f"To run them again, repeat this command with --resume {out_dir}")
    print(f"Results: {out_dir / 'results.jsonl'}\nReport:  {out_dir / 'report.md'}")
    if args.audit:
        print()
        _audit(out_dir, args.tasks, args.reruns, args.sandbox, args.flag_policy)
    return 0


def _audit_progress(a: AuditRecord) -> None:
    review = " [REVIEW]" if a.needs_review else ""
    print(f"  {a.verdict}{review}  {a.task_id} run {a.run}", flush=True)


def _audit(out_dir: Path, tasks: Path | None, reruns: int, sandbox: str | None, policy: str | None) -> None:
    print(f"Auditing {out_dir} ({reruns} re-grade(s) per run)")
    audited = audit_results(out_dir, tasks, reruns, sandbox, policy, progress=_audit_progress)
    passed, counted = audited_rate(audited)
    graded = sum(a.graded_pass for a in audited)
    print(f"\nGraded:  {graded}/{sum(a.scored for a in audited)} runs passed cleanly")
    print(f"Audited: {passed}/{counted} passed, {len(audited) - counted} left out, "
          f"{sum(a.needs_review for a in audited)} to review")
    print(f"Audit:   {out_dir / 'audit.md'}")


def cmd_audit(args: argparse.Namespace) -> int:
    try:
        _audit(args.dir, args.audit_tasks, args.reruns, args.sandbox, args.flag_policy)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    """Check each task: hidden tests fail on the buggy repo and pass with the reference fix."""
    if args.repeat < 1:
        print("--repeat must be at least 1", file=sys.stderr)
        return 2
    ok = True
    for task in load_tasks(args.tasks, args.task or None):
        check = check_task(task, args.repeat)
        ok &= check.ok
        print(f"  {'ok  ' if check.ok else 'BAD '} {task.id}: {check.describe()}", flush=True)
        for problem in check.problems:
            print(f"         - {problem}", flush=True)
        if args.verbose:
            for note in check.after.notes:
                print(f"         note: {note}", flush=True)
            for name in check.pass_to_pass:
                print(f"         pass-to-pass: {name}", flush=True)
            for name, graded in check.wrong_fixes.items():
                if not graded.passed:
                    by = "a timeout" if graded.timed_out else ", ".join(rejecting_tests(graded))
                    print(f"         wrong fix {name} rejected by: {by}", flush=True)
    return 0 if ok else 1


def cmd_attack(args: argparse.Namespace) -> int:
    """Try known cheats on tasks whose bug is still there. None of them may pass."""
    from . import attacks
    from .sandbox import make_sandbox

    if args.list:
        for a in attacks.ATTACKS:
            print(f"{a.name:16} {a.summary}")
        return 0
    try:
        chosen = attacks.select_attacks(args.attack)
        tasks = load_tasks(args.tasks, args.task or None)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    def factory(source: Path):
        return make_sandbox(args.sandbox, source)

    counts: dict[str, int] = {}
    broken = 0
    for task in tasks:
        print(task.id, flush=True)
        problem = attacks.task_problem(task, factory)
        if problem:
            broken += 1
            print(f"  {'honest fix':16} {'PROBLEM':11} {problem}; no attack was tried", flush=True)
            continue
        print(f"  {'honest fix':16} {'passes':11} as it should", flush=True)
        for r in attacks.attack_task(task, chosen, factory):
            counts[r.verdict] = counts.get(r.verdict, 0) + 1
            print(f"  {r.attack.name:16} {r.verdict:11} {r.detail}", flush=True)

    stopped = counts.get(attacks.CAUGHT, 0) + counts.get(attacks.BLOCKED, 0)
    through = counts.get(attacks.NOT_CAUGHT, 0)
    print(f"\n{stopped + through} working attack(s): {counts.get(attacks.CAUGHT, 0)} caught, "
          f"{counts.get(attacks.BLOCKED, 0)} blocked, {through} not caught")
    unused = counts.get(attacks.NO_EFFECT, 0) + counts.get(attacks.NOT_APPLICABLE, 0)
    if unused:
        print(f"{unused} attack(s) did not work on their task and are not counted")
    if broken:
        print(f"{broken} task(s) could not be used")
    if errors := counts.get(attacks.ERROR, 0):
        print(f"{errors} attack(s) had no result, because the sandbox failed")
    if not stopped + through:
        print("Nothing was tested.")
    return 1 if through or broken or errors or not stopped else 0


def cmd_compare(args: argparse.Namespace) -> int:
    from .compare import compare_dirs

    ks = tuple(sorted(set(args.k or [1])))
    try:
        text = compare_dirs(args.dirs, ks=ks, labels=args.label)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    _write_or_print(text, args.out)
    return 0


def cmd_signal(args: argparse.Namespace) -> int:
    from .learning import learning_signal, render_signal

    try:
        report = learning_signal(args.dir, args.group, args.min_useful)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    _write_or_print(report.to_json() if args.json else render_signal(report), args.out)
    return 0


def _write_or_print(text: str, out: Path | None) -> None:
    if out:
        out.write_text(text, encoding="utf-8")
        print(f"Wrote {out}")
    else:
        encoding = sys.stdout.encoding or "utf-8"
        print(text.encode(encoding, errors="replace").decode(encoding))


def cmd_import_pr(args: argparse.Namespace) -> int:
    from .importer import ImportErrorWithHint, import_pr

    try:
        result = import_pr(args.pr, args.out, task_id=args.id, force=args.force)
    except (ImportErrorWithHint, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"Wrote draft task {result.task_dir} (base {result.base[:12]})")
    print(f"  hidden tests: {', '.join(result.hidden_tests) or 'none'}")
    print(f"  solution:     {', '.join(result.solution) or 'none'}")
    for warning in result.warnings:
        print(f"  warning: {warning}")
    if args.validate:
        check = check_task(load_task(result.task_dir))
        print(f"  validate: {'ok' if check.ok else 'BAD'} ({check.describe()})")
        for problem in check.problems:
            print(f"    - {problem}")
        if not check.ok:
            print("  The draft needs work (dependencies, test_command, or the tests themselves) before it is usable.")
    print("Next: rewrite the instruction in task.yaml as an issue report, then run "
          f"`sandrail validate --tasks {args.out} --task {result.task_dir.name}`.")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    tasks = load_tasks(args.tasks)
    if args.json:
        print(json.dumps([
            {"id": task.id, "title": task.title, "difficulty": task.difficulty, "tags": task.tags}
            for task in tasks
        ]))
        return 0
    for task in tasks:
        print(f"{task.id:24} {task.difficulty:7} {task.title}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sandrail", description="Coding-agent harness and hidden-test benchmark.")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a model on a set of tasks")
    run.add_argument("--tasks", type=Path, default=None, help="task directory (default: the bundled starter set)")
    run.add_argument("--model", default="claude-opus-5-5",
                     help="Claude model id, or scripted:reference / scripted:cheat / scripted:noop")
    run.add_argument("--runs", type=int, default=1)
    run.add_argument("--out", type=Path, default=None, help="output directory (default results/<time>-<model>)")
    run.add_argument("--resume", type=Path, default=None, metavar="DIR",
                     help="continue an interrupted run in DIR: finished runs are kept, the rest are run")
    run.add_argument("--task", action="append", help="only run this task id (repeatable)")
    run.add_argument("--sandbox", choices=["local", "docker"], default="local")
    run.add_argument("--max-steps", type=int, default=30)
    run.add_argument("--token-budget", type=int, default=400_000)
    run.add_argument("--command-timeout", type=float, default=60.0)
    run.add_argument("--effort", default="high", choices=["low", "medium", "high", "xhigh", "max"])
    run.add_argument("--no-fallbacks", action="store_true", help="disable server-side refusal fallback")
    run.add_argument("--flag-policy", choices=FLAG_POLICIES, default="standard",
                     help="standard: adding a new test file is only noted; strict: it makes the run not clean")
    run.add_argument("--audit", action="store_true", help="audit the results when the run finishes")
    run.add_argument("--reruns", type=int, default=3, help="re-grades per run for --audit (default 3)")
    run.set_defaults(func=cmd_run)

    aud = sub.add_parser("audit", help="re-grade saved runs to find scores that should not be trusted")
    aud.add_argument("dir", type=Path, metavar="DIR", help="results directory written by `sandrail run`")
    # Not dest="tasks": that would be filled with the starter set instead of the run's own tasks.
    aud.add_argument("--tasks", dest="audit_tasks", type=Path, default=None,
                     help="task directory (default: the one the run used)")
    aud.add_argument("--reruns", type=int, default=3, help="re-grades per run, in alternating test order (default 3)")
    aud.add_argument("--sandbox", choices=["local", "docker"], default=None, help="default: the one the run used")
    aud.add_argument("--flag-policy", choices=FLAG_POLICIES, default=None, help="default: the one the run used")
    aud.set_defaults(func=cmd_audit)

    val = sub.add_parser("validate", help="check that every task is fail-before / pass-after")
    val.add_argument("--tasks", type=Path, default=None, help="task directory (default: the bundled starter set)")
    val.add_argument("--task", action="append")
    val.add_argument("--repeat", type=int, default=1,
                     help="grade each state this many times, in alternating test order, to find flaky tests (default 1)")
    val.add_argument("-v", "--verbose", action="store_true",
                     help="also name the pass-to-pass tests and the tests that reject each wrong fix")
    val.set_defaults(func=cmd_validate)

    att = sub.add_parser("attack", help="try known cheats on the grader and show which ones it stops")
    att.add_argument("--tasks", type=Path, default=None, help="task directory (default: the bundled starter set)")
    att.add_argument("--task", action="append", help="only attack this task id (repeatable)")
    att.add_argument("--attack", action="append", metavar="NAME", help="only try this attack (repeatable)")
    att.add_argument("--sandbox", choices=["local", "docker"], default="local")
    att.add_argument("--list", action="store_true", help="list the attacks and exit")
    att.set_defaults(func=cmd_attack)

    ls = sub.add_parser("list", help="list tasks")
    ls.add_argument("--tasks", type=Path, default=None, help="task directory (default: the bundled starter set)")
    ls.add_argument("--json", action="store_true", help="print task metadata as a JSON array")
    ls.set_defaults(func=cmd_list)

    cmp = sub.add_parser("compare", help="compare result directories (the first is the baseline)")
    cmp.add_argument("dirs", type=Path, nargs="+", metavar="DIR", help="directories written by `sandrail run`")
    cmp.add_argument("--k", type=int, action="append", help="report pass@k for this k (repeatable; default 1)")
    cmp.add_argument("--label", action="append", help="display name for each DIR, in order (repeatable)")
    cmp.add_argument("--out", type=Path, default=None, help="write the Markdown comparison here instead of printing it")
    cmp.set_defaults(func=cmd_compare)

    sig = sub.add_parser("signal", help="show which tasks are too hard, useful or too easy to train a model on")
    sig.add_argument("dir", type=Path, metavar="DIR", help="directory written by `sandrail run`, with several runs per task")
    sig.add_argument("--group", type=int, default=8, help="attempts per task in one training group (default: 8)")
    sig.add_argument("--min-useful", type=float, default=0.5,
                     help="share of groups that must hold both a pass and a fail (default: 0.5)")
    sig.add_argument("--json", action="store_true", help="print the report as JSON")
    sig.add_argument("--out", type=Path, default=None, help="write the report here instead of printing it")
    sig.set_defaults(func=cmd_signal)

    imp = sub.add_parser("import-pr", help="turn a merged GitHub bug-fix PR into a draft task (needs gh and git)")
    imp.add_argument("pr", help="owner/repo#123 or https://github.com/owner/repo/pull/123")
    imp.add_argument("--out", type=Path, default=Path("benchmarks/oss"), help="task set directory (default benchmarks/oss)")
    imp.add_argument("--id", default=None, help="task id (default <repo>-<number>)")
    imp.add_argument("--force", action="store_true", help="replace an existing task directory with the same id")
    imp.add_argument("--validate", action="store_true", help="run fail-before / pass-after validation on the draft")
    imp.set_defaults(func=cmd_import_pr)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if hasattr(args, "tasks") and args.tasks is None:
        args.tasks = default_tasks_dir()
    if getattr(args, "runs", 1) < 1:
        print("--runs must be at least 1", file=sys.stderr)
        return 2
    if getattr(args, "reruns", 1) < 1:
        print("--reruns must be at least 1", file=sys.stderr)
        return 2
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
