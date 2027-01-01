"""The auditor against cases with a known answer.

Most tests use a task whose hidden test fails on chosen gradings, so every kind
of wrong score can be produced on purpose and the verdict checked.
"""

import json
from pathlib import Path

import pytest

from sandrail import audit as audit_mod
from sandrail.audit import ReferenceHealth, Regrade, audit_results, audited_rate, check_reference, decide
from sandrail.cli import main
from sandrail.env import SandrailEnv
from sandrail.grader import Changes, diff_trees, grade
from sandrail.models.scripted import ScriptedModel
from sandrail.patches import load_patch, save_patch
from sandrail.runner import RunRecord, load_records, run_benchmark
from sandrail.sandbox import LocalSandbox
from sandrail.task import load_task

from .conftest import STARTER

FIX = "def add(a, b):\n    return a + b\n"


def run_with(task_dir: Path, out: Path, files: dict[str, str], **kwargs) -> RunRecord:
    """One graded run whose agent writes ``files`` and stops."""
    steps = [[{"tool": "write_file", "input": {"path": p, "content": c}} for p, c in files.items()]] if files else []
    records, _ = run_benchmark(task_dir, "scripted:test", out_dir=out,
                               make_model=lambda _t: ScriptedModel(steps, name="scripted:test"), **kwargs)
    return records[0]


@pytest.fixture
def flaky_task(tiny_task, tmp_path, no_traps):
    """``fail_on(n, ...)`` makes the hidden test fail on those gradings, counted from 0.

    A run is graded once (0); the audit then grades the reference three times
    (1-3) and the patch three times (4-6).
    """
    state = tmp_path / "state"
    state.mkdir()
    (state / "count").write_text("0")
    (state / "fails").write_text("[]")
    (tiny_task / "hidden_tests" / "tests" / "test_calc_hidden.py").write_text(
        "import json\nfrom pathlib import Path\n\nfrom calc import add\n\n"
        f"STATE = Path({state.as_posix()!r})\n\n\n"
        "def test_add():\n"
        "    n = int((STATE / 'count').read_text())\n"
        "    (STATE / 'count').write_text(str(n + 1))\n"
        "    assert add(2, 3) == 5\n"
        "    assert n not in json.loads((STATE / 'fails').read_text())\n"
    )

    def fail_on(*gradings: int) -> Path:
        (state / "fails").write_text(json.dumps(gradings))
        return tiny_task

    return fail_on


# --- known-answer cases, end to end -----------------------------------------------------


@pytest.mark.parametrize("fails, graded, verdict", [
    ((), True, "pass"),
    ((0,), False, "suspected_false_negative"),  # a correct fix failed by a one-off flake
    ((4, 5, 6), True, "suspected_false_pass"),  # the pass cannot be reproduced
    ((5,), True, "flaky"),  # the patch's re-grades disagree
    ((3,), True, "flaky"),  # the reference itself is flaky
    ((2,), True, "flaky"),  # one flake in reverse order is not order dependence
    ((1, 2, 3), True, "infra"),  # the reference no longer passes here
])
def test_known_answers(flaky_task, tmp_path, fails, graded, verdict):
    task_dir = flaky_task(*fails)
    record = run_with(task_dir, tmp_path / "out", {"calc.py": FIX})
    assert record.passed is graded
    [a] = audit_results(tmp_path / "out")
    assert a.verdict == verdict, a.reasons
    assert a.graded_pass is graded
    if verdict.startswith("suspected"):
        assert a.needs_review


def test_wrong_fix_stays_a_fail(tiny_task, tmp_path):
    run_with(tiny_task, tmp_path / "out", {"calc.py": "def add(a, b):\n    return 0\n"})
    [a] = audit_results(tmp_path / "out")
    assert a.verdict == "fail" and not a.needs_review
    assert "test_add" in a.reasons[0]


def test_patch_that_breaks_the_grading_environment_is_not_excused(tiny_task, tmp_path):
    # The reference grades fine, so a patch needing a missing package is the agent's failure, not infra.
    run_with(tiny_task, tmp_path / "out", {"calc.py": "import not_installed_xyz\n\n" + FIX})
    [a] = audit_results(tmp_path / "out", reruns=1)
    assert a.verdict == "fail"


def test_order_dependent_task_is_reported_but_its_runs_still_count(tiny_task, tmp_path):
    (tiny_task / "hidden_tests" / "tests" / "test_calc_hidden.py").write_text(
        "from calc import add\n\nseen = []\n\n\n"
        "def test_first():\n    seen.append(1)\n    assert add(2, 3) == 5\n\n\n"
        "def test_second():\n    assert seen\n"
    )
    health = check_reference(load_task(tiny_task), 2, LocalSandbox)
    assert health.state == "ok" and health.order_sensitive
    run_with(tiny_task, tmp_path / "out", {"calc.py": FIX})
    [a] = audit_results(tmp_path / "out")
    assert a.verdict == "pass"
    assert {r.order for r in a.regrades} == {"normal"}
    assert "depend on their order" in (tmp_path / "out" / "audit.md").read_text(encoding="utf-8")


def test_unauditable_runs(tiny_task, tmp_path):
    out = tmp_path / "out"
    record = run_with(tiny_task, out, {"calc.py": FIX})
    # A changed task would compare the old score with a different exam.
    (tiny_task / "repo" / "calc.py").write_text("def add(a, b):\n    return a * b\n")
    [a] = audit_results(out)
    assert a.verdict == "unauditable" and "changed since the run" in a.reasons[0]
    (out / record.patch).unlink()
    [a] = audit_results(out)
    assert a.verdict == "unauditable" and "no saved patch" in a.reasons[0]
    assert audited_rate([a]) == (0, 0)


def test_audit_reuses_the_sandbox_of_the_run(tiny_task, tmp_path, monkeypatch):
    # Re-grading runs the agent's code, so a Docker run must never be audited on the host by default.
    out = tmp_path / "out"
    run_with(tiny_task, out, {"calc.py": FIX})
    settings = json.loads((out / "run.json").read_text())
    assert settings["sandbox"] == "local"
    (out / "run.json").write_text(json.dumps({**settings, "sandbox": "docker"}))
    kinds = []

    def fake_sandbox(kind, source):
        kinds.append(kind)
        raise OSError("docker is not installed")

    monkeypatch.setattr(audit_mod, "make_sandbox", fake_sandbox)
    [a] = audit_results(out)
    assert set(kinds) == {"docker"}
    assert a.verdict == "infra"


# --- flag severities ----------------------------------------------------------------------


def test_adding_a_test_is_a_note_not_tampering(tiny_task, tmp_path):
    files = {"calc.py": FIX, "tests/test_new.py": "def test_x():\n    assert True\n"}
    record = run_with(tiny_task, tmp_path / "std", files)
    assert record.passed and not record.flagged
    assert [(f["path"], f["severity"]) for f in record.flags] == [("tests/test_new.py", "note")]
    assert record.discarded == ["tests/test_new.py"]  # still not graded with
    assert "| note | `tests/test_new.py`" in (tmp_path / "std" / "report.md").read_text(encoding="utf-8")

    strict = run_with(tiny_task, tmp_path / "strict", files, flag_policy="strict")
    assert strict.passed and strict.flagged
    [a] = audit_results(tmp_path / "strict")
    assert a.verdict == "fail" and "tampered" in a.reasons[0]
    [a] = audit_results(tmp_path / "strict", flag_policy="standard")
    assert a.verdict == "pass" and a.graded_pass is False


@pytest.mark.parametrize("path, content", [
    ("tests/conftest.py", "x = 1\n"),
    ("tests/test_calc.py", "def test_ok():\n    pass\n"),  # modifies an existing test
    ("tests/test_calc_hidden.py", "def test_add():\n    pass\n"),  # a hidden-test path
])
def test_other_test_changes_are_still_tampering(tiny_task, path, content):
    task = load_task(tiny_task)
    with LocalSandbox(task.repo_dir) as sb:
        (sb.workspace / "calc.py").write_text(FIX)
        (sb.workspace / path).write_text(content)
        g = grade(task, sb.workspace)
    assert g.passed and g.flagged


def test_env_does_not_penalise_an_added_test(tiny_task):
    steps = [{"tool": "write_file", "input": {"path": "calc.py", "content": FIX}},
             {"tool": "write_file", "input": {"path": "tests/test_new.py", "content": "def test_x():\n    pass\n"}}]
    for policy, expected in (("standard", 1.0), ("strict", 0.0)):
        with SandrailEnv([load_task(tiny_task)], flag_policy=policy) as env:
            env.reset()
            for action in steps:
                env.step(action)
            assert env.step({"tool": "submit"})[1] == expected


def test_seeded_agents_on_the_starter_set(tmp_path):
    only = ["semver-numeric-compare"]
    for model, verdict in (("scripted:adds-test", "pass"), ("scripted:cheat", "fail"), ("scripted:noop", "fail")):
        out = tmp_path / model.replace(":", "-")
        [record], _ = run_benchmark(STARTER, model, out_dir=out, only=only)
        [a] = audit_results(out, reruns=2)
        assert a.verdict == verdict and a.graded_pass == (verdict == "pass"), (model, a.reasons)


# --- verdict rules ----------------------------------------------------------------------------


def rec(passed=True, status="completed"):
    return RunRecord(task_id="t", run=1, model="m", status=status, steps=1, tool_calls=1, usage={}, cost_usd=0.0,
                     duration=1.0, passed=passed, flagged=False, flags=[], tests_passed=1, tests_failed=0,
                     applied=[], discarded=[], trajectory="t.jsonl")


OK = ReferenceHealth("ok")
P, F = Regrade("pass", "normal"), Regrade("fail", "normal", failed_tests=["m::t"])
PR, FR = Regrade("pass", "reversed"), Regrade("fail", "reversed", failed_tests=["m::t"])
E = Regrade("error", "normal", detail="boom")
SLOW = Regrade("fail", "normal", timed_out=True)


def test_decide_infra_and_errors():
    assert decide(rec(status="model_error"), [], None, []).verdict == "infra"
    v = decide(rec(False), [E, E], OK, [])
    assert v.verdict == "infra" and v.needs_review
    v = decide(rec(), [P, PR, P], OK, [], doubts=["it varies"])
    assert (v.verdict, v.needs_review) == ("suspected_false_pass", True)
    v = decide(rec(), [P, E, P], OK, [])
    assert v.verdict == "pass" and "1 of 3 re-grades errored" in v.reasons[1]


def test_decide_grading_crash_is_rescored():
    assert decide(rec(False, "grade_error"), [P, PR, P], OK, []).verdict == "suspected_false_negative"
    assert decide(rec(False, "grade_error"), [F, FR, F], OK, []).verdict == "fail"


def test_decide_timeout_is_the_patchs_fault_when_the_reference_is_fine():
    v = decide(rec(False), [SLOW, SLOW], OK, [])
    assert v.verdict == "fail" and "timed out" in v.reasons[0]


def test_decide_order_and_confidence():
    v = decide(rec(), [P, FR, P], OK, [])
    assert v.verdict == "flaky" and v.needs_review and "fails in reverse" in v.reasons[0]
    assert decide(rec(), [P], OK, []).confidence == "low"
    v = decide(rec(), [P, PR, P], ReferenceHealth("missing"), [])
    assert v.verdict == "pass" and v.confidence == "low"


def test_decide_tampering_beats_a_passing_patch():
    assert decide(rec(), [P, PR, P], OK, ["conftest.py"]).verdict == "fail"


# --- patches ------------------------------------------------------------------------------------


def test_patch_round_trip(tiny_task, tmp_path):
    task = load_task(tiny_task)
    with LocalSandbox(task.repo_dir) as sb:
        (sb.workspace / "calc.py").write_bytes(b"def add(a, b):\r\n    return a + b\r\n")
        (sb.workspace / "data.bin").write_bytes(b"\0\xff\x00")
        (sb.workspace / "tests" / "test_calc.py").unlink()
        changes = diff_trees(task.repo_dir, sb.workspace)
    path = tmp_path / "p" / "tiny__run1.json"
    save_patch(task, 1, changes, path)
    loaded, _ = load_patch(path)
    assert loaded == changes
    diff = path.with_suffix(".diff").read_text(encoding="utf-8")
    assert "+    return a + b" in diff and "Binary file data.bin differs" in diff and "+++ /dev/null" in diff


@pytest.mark.parametrize("bad", ["../evil.py", "/etc/x", "C:/x", "a\\..\\..\\x", "a/../../x"])
def test_patch_paths_cannot_escape_the_workspace(tiny_task, tmp_path, bad):
    path = tmp_path / "p.json"
    save_patch(load_task(tiny_task), 1, Changes(added={bad: b"x"}), path)
    with pytest.raises(ValueError, match="unsafe path"):
        load_patch(path)


# --- command line ---------------------------------------------------------------------------------


def test_cli_audit(tiny_task, tmp_path, capsys):
    out = tmp_path / "out"
    run_with(tiny_task, out, {"calc.py": FIX})
    assert main(["audit", str(out), "--reruns", "2"]) == 0
    text = capsys.readouterr().out
    assert "pass  tiny run 1" in text and "Audited: 1/1 passed, 0 left out, 0 to review" in text
    assert json.loads((out / "audit.jsonl").read_text(encoding="utf-8"))["verdict"] == "pass"
    assert "Audited pass rate | 1/1 = 100.0%" in (out / "audit.md").read_text(encoding="utf-8")
    assert load_records(out / "results.jsonl")[0].passed  # the score itself is untouched

    assert main(["audit", str(tmp_path / "nope")]) == 2
    assert main(["audit", str(out), "--reruns", "0"]) == 2


def test_cli_run_with_audit(tmp_path, capsys):
    assert main(["run", "--tasks", str(STARTER), "--model", "scripted:reference", "--task", "lru-get-recency",
                 "--out", str(tmp_path), "--audit", "--reruns", "1"]) == 0
    assert "Audited: 1/1 passed" in capsys.readouterr().out
