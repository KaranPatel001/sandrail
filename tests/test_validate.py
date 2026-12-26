"""`sandrail validate` rejects tasks whose tests fail, pass or change for the wrong reason."""

from pathlib import Path

import pytest

from sandrail.cli import main
from sandrail.grader import Changes, Flag, GradeResult, grade_changes
from sandrail.task import load_task
from sandrail.validate import check_task, find_problems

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
    assert c.describe() == "buggy=fail fixed=pass (1 fail-to-pass, 1 pass-to-pass)"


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


def test_repeat_finds_a_test_that_fails_now_and_then(tiny_task, tmp_path):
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
    assert "BAD  tiny: buggy=pass fixed=pass (0 fail-to-pass, 1 pass-to-pass)" in out
    assert "- no hidden test fails on the buggy repo" in out
    assert f"pass-to-pass: {ADD}" in out
    with pytest.raises(ValueError):
        check_task(load_task(tiny_task), 0)
