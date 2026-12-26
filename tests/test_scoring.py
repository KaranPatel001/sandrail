"""Runs that say nothing about the model have no score, and the prompt matches the flag policy."""

import json

import pytest

import sandrail.env as env_mod
import sandrail.runner as runner_mod
from sandrail.agent import SYSTEM_PROMPT, AgentConfig, system_prompt
from sandrail.audit import audit_results
from sandrail.baselines import reference_model
from sandrail.cli import main
from sandrail.compare import ResultSet, load_result_set, render_comparison
from sandrail.env import SandrailEnv
from sandrail.grader import FLAG_POLICIES, Changes, GradingError, classify, grade
from sandrail.report import render_report, summarize
from sandrail.runner import RunRecord, load_records, run_benchmark
from sandrail.sandbox import CommandResult, LocalSandbox, make_sandbox
from sandrail.task import load_task

FIX = "def add(a, b):\n    return a + b\n"
DOCKER_DOWN = CommandResult(125, "", "docker: Cannot connect to the Docker daemon", sandbox_error=True)


class Broken(LocalSandbox):
    """Fails the way DockerSandbox does when the daemon is down."""

    def run(self, command, timeout=60.0):
        return DOCKER_DOWN


def workspace(task, tmp_path, source=FIX):
    ws = tmp_path / "ws"
    with LocalSandbox(task.repo_dir) as sb:
        (sb.workspace / "calc.py").write_text(source, encoding="utf-8")
        sb.workspace.rename(ws)
    return ws


# --- grade() -------------------------------------------------------------------------


def test_broken_sandbox_raises_instead_of_failing_the_agent(tiny_task, tmp_path):
    task = load_task(tiny_task)
    with pytest.raises(GradingError, match="Cannot connect to the Docker daemon"):
        grade(task, workspace(task, tmp_path), Broken)


def test_passing_fault_is_graded_again(tiny_task, tmp_path):
    left = [2]  # the first try: collecting the hidden test ids, then the tests

    class Hiccup(LocalSandbox):
        def run(self, command, timeout=60.0):
            if left[0]:
                left[0] -= 1
                return DOCKER_DOWN
            return super().run(command, timeout)

    task = load_task(tiny_task)
    result = grade(task, workspace(task, tmp_path), Hiccup)
    assert result.passed and not result.sandbox_error and left == [0]


def test_patch_that_breaks_the_sandbox_is_a_failure(tiny_task, tmp_path):
    """Otherwise crashing the sandbox would be a way to avoid a failing score."""

    class DiesOnPatch(LocalSandbox):
        def run(self, command, timeout=60.0):
            if "os._exit(125)" in (self.workspace / "calc.py").read_text(encoding="utf-8"):
                return DOCKER_DOWN
            return super().run(command, timeout)

    task = load_task(tiny_task)
    result = grade(task, workspace(task, tmp_path, "import os\nos._exit(125)\n"), DiesOnPatch)
    assert not result.passed and not result.sandbox_error
    assert "the sandbox fails with this patch but not without it" in result.notes[-1]


# --- the RL environment ----------------------------------------------------------------


@pytest.fixture
def docker(monkeypatch):
    """``docker["up"] = False`` breaks every sandbox the environment opens for grading."""
    state = {"up": True}
    monkeypatch.setattr(env_mod, "make_sandbox", lambda kind, src: make_sandbox(kind, src) if state["up"] else Broken(src))
    return state


def test_env_gives_no_reward_and_can_grade_again(tiny_task, docker):
    with SandrailEnv([load_task(tiny_task)]) as env:
        env.reset()
        env.step({"tool": "write_file", "input": {"path": "calc.py", "content": FIX}})
        docker["up"] = False
        with pytest.raises(GradingError):
            env.step({"tool": "submit"})
        docker["up"] = True
        _, reward, terminated, truncated, info = env.step({"tool": "submit"})
        assert reward == 1.0 and terminated and not truncated and info["passed"]


def test_env_grades_again_after_a_failure_at_the_step_limit(tiny_task, docker):
    with SandrailEnv([load_task(tiny_task)], max_steps=1) as env:
        env.reset()
        docker["up"] = False
        with pytest.raises(GradingError):
            env.step({"tool": "write_file", "input": {"path": "calc.py", "content": FIX}})
        docker["up"] = True
        # The limit still holds: this edit must not run.
        _, reward, terminated, truncated, _ = env.step({"tool": "write_file", "input": {"path": "calc.py", "content": "x"}})
        assert reward == 1.0 and truncated and not terminated


# --- benchmark runs, reports, comparisons, audits ----------------------------------------


def record(task, passed=True, status="completed", run=1, **kwargs):
    return RunRecord(task_id=task, run=run, model="m", status=status, steps=3, tool_calls=3,
                     usage={"input_tokens": 10, "output_tokens": 1}, cost_usd=0.0, duration=1.0, passed=passed,
                     flagged=False, flags=[], tests_passed=1, tests_failed=0, applied=[], discarded=[],
                     trajectory="t.jsonl", **kwargs)


def test_run_report_resume_and_audit(tiny_task, tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    args = ["run", "--tasks", str(tiny_task.parent), "--task", "tiny", "--model", "scripted:reference"]
    real = runner_mod.grade
    with monkeypatch.context() as m:
        m.setattr(runner_mod, "grade", lambda task, ws, _factory, **kw: real(task, ws, Broken, **kw))
        assert main([*args, "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "NONE  tiny run 1" in printed and "0/0 runs passed cleanly" in printed
    assert "1 run(s) have no score, because a model call or the grading failed." in printed
    assert f"To run them again, repeat this command with --resume {out}" in printed
    [r] = load_records(out / "results.jsonl")
    assert r.status == "grade_error" and not r.scored
    report = (out / "report.md").read_text(encoding="utf-8")
    assert "| Pass rate (clean) | n/a (no run has a score) |" in report
    assert "- `tiny` run 1: grading failed: GradingError: the sandbox failed: docker: Cannot connect" in report

    [a] = audit_results(out, reruns=2)
    assert not a.scored and "was never scored" in a.reasons[0]
    audit = (out / "audit.md").read_text(encoding="utf-8")
    assert "| Graded pass rate (clean) | n/a (0 runs) |" in audit and "| `tiny` | 1 | none |" in audit
    assert json.loads((out / "audit.jsonl").read_text(encoding="utf-8"))["scored"] is False

    assert main([*args, "--resume", str(out)]) == 0
    assert "1/1 runs passed cleanly" in capsys.readouterr().out


@pytest.mark.parametrize("passed", [True, False])
def test_failed_model_call_has_no_score(tiny_task, tmp_path, capsys, monkeypatch, passed):
    """Whether or not the patch it left behind happens to pass."""

    def dies(task):
        model = reference_model(task)
        turns, complete = [], model.complete

        def flaky(*args):
            turns.append(complete(*args))
            if turns[-1].stop_reason == "end_turn" or not passed:
                raise RuntimeError("quota exhausted")
            return turns[-1]

        model.complete = flaky
        return model

    out = tmp_path / "out"
    with monkeypatch.context() as m:
        m.setattr(runner_mod, "model_factory", lambda *a, **kw: dies)
        args = ["run", "--tasks", str(tiny_task.parent), "--task", "tiny", "--model", "scripted:reference"]
        assert main([*args, "--out", str(out), "--audit", "--reruns", "1"]) == 0
    printed = capsys.readouterr().out
    assert "NONE  tiny run 1" in printed and "0/0 runs passed cleanly" in printed and "Graded:  0/0" in printed
    [r] = load_records(out / "results.jsonl")
    assert (r.status, r.passed, r.scored) == ("model_error", passed, False)
    report = (out / "report.md").read_text(encoding="utf-8")
    assert "- `tiny` run 1: model call failed: RuntimeError: quota exhausted" in report
    assert "| `tiny` | 1 | none | infra |" in (out / "audit.md").read_text(encoding="utf-8")
    assert main([*args, "--resume", str(out)]) == 0
    assert "1/1 runs passed cleanly" in capsys.readouterr().out


@pytest.mark.parametrize("status", ["completed", "max_steps", "token_budget", "context_limit", "refusal"])
def test_every_way_the_model_can_stop_is_scored(status):
    assert record("a", status=status).scored


def test_rates_leave_out_runs_without_a_score():
    records = [record("a"), record("a", passed=False, status="grade_error", run=2),
               record("b", status="model_error", error="E: down"), record("c", passed=False)]
    s = summarize(records)
    assert (s["runs"], s["scored"], s["passed"], s["clean_passed"], s["pass_rate"]) == (4, 2, 1, 1, 0.5)
    assert (s["scored_tasks"], s["tasks_solved_any"], s["tasks_solved_all"]) == (2, 1, 1)
    text = render_report(records, "m", "x", 2)
    assert "| Pass rate (clean) | 1/2 (50.0%) |" in text and "| Runs without a score | 2 |" in text
    assert "| `a` | 1/1 |" in text and "| `b` | 0/0 |" in text
    assert "- `b` run 1: model call failed: E: down" in text and "- `a` run 2: grading failed" in text
    assert "a score" not in render_report([record("a")], "m", "x", 1).lower()


def test_compare_leaves_out_runs_without_a_score(tmp_path):
    lines = [record("a"), record("a", passed=False, status="grade_error", run=2), record("a", status="model_error", run=3)]
    (tmp_path / "results.jsonl").write_text("".join(r.to_json() + "\n" for r in lines), encoding="utf-8")
    loaded = load_result_set(tmp_path, "A")
    assert (len(loaded.records), loaded.left_out) == (1, 2)
    text = render_comparison([loaded, ResultSet("B", tmp_path, [record("a")])], iterations=50)
    assert "| A | 1 | 1 | 1/1 = 100.0%" in text and "A: 2 run(s) left out. They have no score" in text

    (tmp_path / "results.jsonl").write_text(lines[1].to_json() + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="no run in .* has a score"):
        load_result_set(tmp_path)


# --- the prompt says what the flag policy does --------------------------------------------


@pytest.mark.parametrize("policy", FLAG_POLICIES)
def test_prompt_matches_the_flag_policy(tiny_task, policy):
    added = Changes(added={"tests/test_mine.py": b"def test_x():\n    pass\n"})
    [flag] = classify(added, load_task(tiny_task).repo_dir, flag_policy=policy)[2]
    allowed = flag.severity == "note"
    prompt = system_prompt(policy)
    assert ("You may add new test files" in prompt) == allowed
    assert ("Do not edit, add, or delete test files" in prompt) != allowed

    with SandrailEnv([load_task(tiny_task)], flag_policy=policy) as env:
        assert env.reset()[0]["system"] == prompt

    assert seen_prompt(tiny_task, flag_policy=policy) == prompt


def test_custom_prompt_is_kept(tiny_task):
    config = AgentConfig(system_prompt="Fix it.")
    assert seen_prompt(tiny_task, flag_policy="strict", config=config) == "Fix it."
    assert config.system_prompt == "Fix it." and AgentConfig().system_prompt == SYSTEM_PROMPT


def test_unknown_policy_has_no_prompt():
    with pytest.raises(ValueError, match="unknown flag policy"):
        system_prompt("loose")


def seen_prompt(tiny_task, **kwargs):
    """The system prompt a model gets from ``run_benchmark``."""
    seen = set()

    def make(task):
        model = reference_model(task)
        complete = model.complete
        model.complete = lambda system, *rest: (seen.add(system), complete(system, *rest))[1]
        return model

    out = tiny_task.parent / f"out-{len(list(tiny_task.parent.iterdir()))}"
    run_benchmark(tiny_task.parent, "m", out_dir=out, only=["tiny"], make_model=make, **kwargs)
    [prompt] = seen
    return prompt
