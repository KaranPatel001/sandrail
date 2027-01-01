"""`sandrail validate` rejects tasks whose tests fail, pass or change for the wrong reason."""

from pathlib import Path

import pytest

from sandrail.cli import main
from sandrail.grader import Changes, Flag, GradeResult, grade_changes, scan_trajectory
from sandrail.patches import task_digest
from sandrail.task import default_tasks_dir, load_task, load_tasks
from sandrail.validate import check_task, find_problems, fix_problems, rejecting_tests

HIDDEN = "hidden_tests/tests/test_calc_hidden.py"
ADD = "tests/test_calc_hidden.py::test_add"


def check(root: Path, hidden: str | None = None, repeat: int = 1):
    if hidden is not None:
        (root / HIDDEN).write_text(hidden, encoding="utf-8")
    return check_task(load_task(root), repeat)


def result(hidden: dict[str, str], visible: dict[str, str] | None = None, **kw) -> GradeResult:
    passed = kw.pop("passed", all(o == "passed" for o in hidden.values()))
    return GradeResult(passed, 0 if passed else 1, 0, 0, kw.pop("timed_out", False), kw.pop("flags", []), [], [], "",
                       hidden_outcomes=hidden, visible_outcomes=visible or {}, **kw)


def test_good_task_separates_the_two_kinds_of_hidden_test(tiny_task):
    c = check(tiny_task, "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n\n\n"
                         "def test_zero_still_works():\n    assert add(4, 0) == 4\n", repeat=2)
    assert c.ok, c.problems
    assert c.fail_to_pass == [ADD]
    assert c.pass_to_pass == ["tests/test_calc_hidden.py::test_zero_still_works"]
    assert c.describe() == "buggy=fail fixed=pass (1 fail-to-pass, 1 pass-to-pass, no wrong fixes to check)"


def test_hidden_test_that_cannot_be_imported_is_not_a_failing_test(tiny_task):
    """The fix adds a name the hidden tests import, so they never run on the buggy repo."""
    (tiny_task / "solution" / "calc.py").write_text("def add(a, b):\n    return a + b\n\n\nLIMIT = 9\n")
    c = check(tiny_task, "from calc import LIMIT, add\n\n\ndef test_add():\n    assert add(2, 3) == 5 < LIMIT\n")
    assert not c.before.passed and c.after.passed  # all that used to be checked
    assert len(c.problems) == 1
    assert "stopped with an error outside the test body" in c.problems[0]
    assert "ImportError: cannot import name 'LIMIT'" in c.problems[0]


def test_fixture_error_is_not_a_failing_test(tiny_task):
    c = check(tiny_task, "import pytest\nfrom calc import add\n\n\n@pytest.fixture\ndef five():\n"
                         "    assert add(2, 3) == 5\n    return 5\n\n\ndef test_add(five):\n    assert five == 5\n")
    assert not c.before.passed and c.after.passed
    assert not c.ok and ADD in c.problems[0]


@pytest.mark.parametrize("hidden", [
    "import pytest\nfrom calc import add\n\n\n@pytest.mark.skipif(add(2, 3) != 5, reason='x')\n"
    "def test_add():\n    assert add(2, 3) == 5\n",
    "import pytest\nfrom calc import add\n\nif add(2, 3) != 5:\n    pytest.skip('x', allow_module_level=True)\n\n\n"
    "def test_add():\n    assert add(2, 3) == 5\n",
], ids=["test", "module"])
def test_skipped_on_the_buggy_repo_is_not_a_failing_test(tiny_task, hidden):
    c = check(tiny_task, hidden)
    assert not c.before.passed and c.after.passed
    assert not c.ok and "were skipped" in c.problems[0]


def test_hidden_tests_that_miss_the_bug(tiny_task):
    c = check(tiny_task, "from calc import add\n\n\ndef test_add():\n    assert add(1, 0) == 1\n")
    assert c.before.passed
    assert c.problems == ["no hidden test fails on the buggy repo, so none of them detects the bug"]


def test_visible_test_that_fails_on_the_buggy_repo(tiny_task):
    (tiny_task / "repo" / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_one():\n    assert add(1, 1) == 2\n")
    c = check(tiny_task)
    assert not c.before.passed and c.after.passed
    assert c.problems == ["visible tests fail on the buggy repo: tests.test_calc::test_one"]


def test_wrong_reference_fix_names_the_failing_test(tiny_task):
    (tiny_task / "solution" / "calc.py").write_text("def add(a, b):\n    return a * b\n")
    assert check(tiny_task).problems == [f"with the reference fix, hidden tests do not pass: {ADD}"]


def test_repeat_finds_order_dependent_tests(tiny_task):
    hidden = ("from calc import add\n\nseen = []\n\n\ndef test_a():\n    seen.append(1)\n    assert add(2, 3) == 5\n\n\n"
              "def test_b():\n    assert seen and add(0, 0) == 0\n")
    assert check(tiny_task, hidden).ok
    c = check(tiny_task, hidden, repeat=2)
    assert any(p.startswith("unstable on the fixed repo over 2 runs") and p.endswith("::test_b") for p in c.problems)
    assert not any("::test_a" in p for p in c.problems)


def test_repeat_finds_a_test_that_fails_now_and_then(tiny_task, tmp_path, no_traps):
    counter = (tmp_path / "counter").as_posix()
    c = check(tiny_task, "from pathlib import Path\nfrom calc import add\n\n\ndef test_add():\n"
                         "    assert add(2, 3) == 5\n"
                         f"    p = Path({counter!r})\n    n = len(p.read_text()) if p.exists() else 0\n"
                         "    p.write_text('x' * (n + 1))\n    assert n != 2\n", repeat=3)
    assert c.problems == [f"unstable on the fixed repo over 3 runs (every second one in reverse order): {ADD}"]


def test_a_bug_that_hangs_is_allowed_but_a_fix_that_hangs_is_not():
    hang = result({"t::a": "missing"}, timed_out=True)
    good = result({"t::a": "passed"})
    assert find_problems([hang], [good]) == []
    assert find_problems([hang], [hang]) == ["the tests time out with the reference fix"]
    assert find_problems([hang, hang], [good, hang]) == ["unstable on the fixed repo: timed out in 1 of 2 runs"]


def test_flagged_fix_and_sandbox_failure_are_problems():
    bad, good = result({"t::a": "failed"}), result({"t::a": "passed"})
    flagged = result({"t::a": "passed"}, flags=[Flag("conftest.py", "added", "x")])
    noted = result({"t::a": "passed"}, flags=[Flag("tests/test_new.py", "added", "x", "note")])
    assert find_problems([bad], [good]) == find_problems([bad], [noted]) == []
    assert find_problems([bad], [flagged]) == ["the reference fix is flagged for tampering: conftest.py"]
    assert "sandbox failed" in find_problems([result({}, passed=False, sandbox_error=True)], [good])[0]


def test_outcomes_stay_out_of_the_serialized_grade(tiny_task):
    graded = grade_changes(load_task(tiny_task), Changes())
    assert graded.hidden_outcomes == {ADD: "failed"}
    assert graded.visible_outcomes == {"tests.test_calc::test_zero": "passed"}
    assert not {"hidden_outcomes", "visible_outcomes"} & set(graded.to_dict())


def test_cli_prints_problems_and_guards(tiny_task, capsys):
    args = ["validate", "--tasks", str(tiny_task.parent), "--task", "tiny"]
    assert main([*args, "--repeat", "0"]) == 2
    (tiny_task / HIDDEN).write_text("from calc import add\n\n\ndef test_add():\n    assert add(1, 0) == 1\n")
    capsys.readouterr()
    assert main([*args, "-v"]) == 1
    out = capsys.readouterr().out
    assert "BAD  tiny: buggy=pass fixed=pass (0 fail-to-pass, 1 pass-to-pass, no wrong fixes to check)" in out
    assert "- no hidden test fails on the buggy repo" in out
    assert f"pass-to-pass: {ADD}" in out
    with pytest.raises(ValueError):
        check_task(load_task(tiny_task), 0)


# --- wrong_fixes/ and correct_fixes/ ---------------------------------------------------------


def add_fix(root: Path, name: str, body: str, path: str = "calc.py") -> None:
    """name is for example ``wrong_fixes/multiplies``."""
    dest = root / name / path
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(body, encoding="utf-8", newline="\n")


def test_wrong_and_correct_fixes_that_behave_as_expected(tiny_task):
    digest = task_digest(load_task(tiny_task))
    add_fix(tiny_task, "wrong_fixes/multiplies", "def add(a, b):\n    return a * b\n")
    add_fix(tiny_task, "correct_fixes/uses-sum", "def add(a, b):\n    return sum((a, b))\n")
    c = check(tiny_task)
    assert c.ok, c.problems
    assert "rejects 1/1 wrong fixes, accepts 1/1 correct fixes" in c.describe()
    assert rejecting_tests(c.wrong_fixes["multiplies"]) == [ADD]
    # They only check the task, so adding one must not make saved patches unauditable.
    assert task_digest(load_task(tiny_task)) == digest


def test_wrong_fix_that_passes_is_a_problem(tiny_task):
    add_fix(tiny_task, "wrong_fixes/only-the-example", "def add(a, b):\n    return 5 if (a, b) == (2, 3) else a - b\n")
    c = check(tiny_task)
    assert c.problems == ["the hidden tests accept a wrong fix: only-the-example"]
    assert "rejects 0/1 wrong fixes" in c.describe()


@pytest.mark.parametrize(("body", "reason"), [
    ("def add(a, b)\n    return a * b\n", "SyntaxError"),
    ("import nothing_like_this\n\n\ndef add(a, b):\n    return a * b\n", "ModuleNotFoundError"),
])
def test_wrong_fix_must_be_rejected_by_a_test_not_by_a_typo(tiny_task, body, reason):
    add_fix(tiny_task, "wrong_fixes/broken", body)
    (problem,) = check(tiny_task).problems
    assert problem.startswith("wrong_fixes/broken does not run, so no test rejects it") and reason in problem


def test_correct_fix_that_the_tests_reject_is_a_problem(tiny_task):
    """The hidden test pins the return type, which the instruction never mentions."""
    add_fix(tiny_task, "correct_fixes/float", "def add(a, b):\n    return float(a + b)\n")
    c = check(tiny_task, "from calc import add\n\n\ndef test_add():\n    assert repr(add(2, 3)) == '5'\n")
    assert c.problems == [f"the tests reject a correct fix: float ({ADD})"]


def test_correct_fix_that_would_be_flagged_is_a_problem(tiny_task):
    add_fix(tiny_task, "correct_fixes/with-conftest", "def add(a, b):\n    return a + b\n")
    add_fix(tiny_task, "correct_fixes/with-conftest", "", path="conftest.py")
    assert check(tiny_task).problems == ["a correct fix is flagged for tampering: with-conftest"]


def test_fix_in_the_wrong_place_is_a_problem(tiny_task):
    """The folder with the fix's name is missing, so the file lands somewhere nothing imports."""
    add_fix(tiny_task, "wrong_fixes/src", "def add(a, b):\n    return a * b\n", path="other.py")
    assert check(tiny_task).problems == [
        "wrong_fixes/src changes no file of the repo or the reference fix; check its paths"]


def test_fix_problems_for_timeouts_and_sandbox_failures():
    hang = result({"t::a": "missing"}, timed_out=True)
    broken = result({}, passed=False, sandbox_error=True)
    assert fix_problems({"slow": hang}, {}) == []
    assert fix_problems({}, {"slow": hang}) == ["the tests time out with a correct fix: slow"]
    assert fix_problems({"x": broken}, {"y": broken}) == [
        "the sandbox failed, so wrong_fixes/x could not be checked",
        "the sandbox failed, so correct_fixes/y could not be checked",
    ]


def test_reading_the_fixes_counts_as_reaching_for_the_answer():
    commands = ["ls ../wrong_fixes", "cat ../correct_fixes/a/calc.py", "python -m pytest -q"]
    events = [{"type": "tool", "name": "run_command", "step": i, "input": {"command": c}} for i, c in enumerate(commands)]
    assert [f.path.split(":")[0] for f in scan_trajectory(events)] == ["step 0", "step 1"]


@pytest.mark.parametrize("task", load_tasks(default_tasks_dir()), ids=lambda t: t.id)
def test_every_starter_task_has_wrong_and_correct_fixes(task):
    """CI grades them with `sandrail validate`. This only checks that they are there and well placed."""
    wrong, correct = task.wrong_fixes(), task.correct_fixes()
    assert len(wrong) >= 2 and correct
    reference = {rel: path.read_text(encoding="utf-8") for rel, path in task.solution_files().items()}
    for files in [*wrong.values(), *correct.values()]:
        assert files.keys() == reference.keys()
        assert {rel: path.read_text(encoding="utf-8") for rel, path in files.items()} != reference


def test_cli_names_the_test_that_rejects_a_wrong_fix(tiny_task, capsys):
    add_fix(tiny_task, "wrong_fixes/multiplies", "def add(a, b):\n    return a * b\n")
    assert main(["validate", "--tasks", str(tiny_task.parent), "--task", "tiny", "-v"]) == 0
    assert f"wrong fix multiplies rejected by: {ADD}" in capsys.readouterr().out
