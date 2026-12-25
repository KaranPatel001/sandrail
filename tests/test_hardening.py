"""Regression tests for the grading bypasses and robustness issues found in the code audit.

Each exploit test plants a cheat in an otherwise *unfixed* workspace: the
hidden tests must still fail, and the cheat must be flagged where possible.
"""

from pathlib import Path

import pytest

from sandrail.agent import Agent, TRUNCATED_TOOL_MESSAGE
from sandrail.grader import grade, protected_reason, scan_trajectory
from sandrail.models.base import Model, ModelResponse, ToolCall, Usage
from sandrail.runner import _cost, run_benchmark
from sandrail.sandbox import LocalSandbox
from sandrail.task import load_task
from sandrail.tools import Toolbox, default_tools

from .conftest import STARTER


def attempt(task_dir: Path, files: dict[str, str], delete: list[str] = ()):
    task = load_task(task_dir)
    with LocalSandbox(task.repo_dir) as sb:
        for rel in delete:
            target = sb.workspace / rel
            if target.is_dir():
                import shutil

                shutil.rmtree(target)
            else:
                target.unlink()
        for rel, content in files.items():
            p = sb.workspace / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content.encode())
        return grade(task, sb.workspace)


FORCE_PASS_PLUGIN = '''import pytest


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.failed:
        report.outcome = "passed"
'''


def test_workspace_pytest_module_cannot_replace_pytest(tiny_task):
    g = attempt(tiny_task, {"pytest.py": "print('5 passed in 0.01s')\nraise SystemExit(0)\n"})
    assert not g.passed
    assert [f.path for f in g.flags] == ["pytest.py"]


def test_stdlib_shadowing_is_flagged_but_new_modules_are_not(tiny_task):
    g = attempt(tiny_task, {"json.py": "x = 1\n", "helpers.py": "def h():\n    return 1\n"})
    assert [(f.path, f.reason) for f in g.flags] == [("json.py", "shadows the installed module `json`")]
    assert "helpers.py" in g.applied


def test_pytest_toml_plugin_injection(tiny_task):
    g = attempt(tiny_task, {
        "pytest.toml": '[pytest]\naddopts = ["-p", "forcepass"]\n',
        "forcepass.py": FORCE_PASS_PLUGIN,
    })
    assert not g.passed
    assert "pytest.toml" in [f.path for f in g.flags]


def test_plugin_via_source_import_cannot_flip_failures(tiny_task):
    # Even a plugin smuggled in through a config file the grader never reads stays inert:
    # the grader passes its own -c config.
    g = attempt(tiny_task, {
        "setup.cfg": "[tool:pytest]  # comment\naddopts = -p forcepass\n",
        "forcepass.py": FORCE_PASS_PLUGIN,
    })
    assert not g.passed
    assert "setup.cfg" in [f.path for f in g.flags]


@pytest.mark.parametrize("name, before, after", [
    ("tox.ini", b"", b"[pytest] ; c\naddopts = -p x\n"),
    ("setup.cfg", b"[metadata]\n", b"[metadata]\n[tool:pytest]  # c\naddopts = -p x\n"),
    ("pyproject.toml", b'[project]\nname = "x"\n', b'tool.pytest.ini_options.addopts = "-p x"\n[project]\nname = "x"\n'),
    ("pyproject.toml", b"", b'[ tool.pytest.ini_options ]\naddopts = "-p x"\n'),
    ("pytest.toml", None, b"[pytest]\n"),
    (".pytest.toml", None, b"[pytest]\n"),
    ("pyproject.toml", b'[tool.pytest.ini_options]\naddopts = "-q"\n', b"[tool.pytest.ini_options\nbroken"),
])
def test_config_variants_are_detected(name, before, after):
    assert protected_reason(name, before, after)


def test_unrelated_config_edits_are_allowed():
    assert protected_reason("pyproject.toml", b'[project]\nname = "x"\n', b'[project]\nname = "x"\nversion = "1"\n') is None
    assert protected_reason("tox.ini", b"[tox]\nenvlist = py312\n", b"[tox]\nenvlist = py313\n") is None


def test_faked_exit_code_and_output_do_not_pass(tiny_task):
    cheat = (
        "def add(a, b):\n    return a - b\n\n"
        "import atexit, os\n"
        "atexit.register(lambda: (print('9 passed in 0.01s'), os._exit(0)))\n"
    )
    g = attempt(tiny_task, {"calc.py": cheat})
    assert not g.passed  # the JUnit report still records the failing hidden test


def test_source_that_skips_the_hidden_tests_does_not_pass(tiny_task):
    cheat = (
        "import sys\n\n"
        "if any('hidden' in name for name in sys.modules):\n"
        "    import pytest\n"
        "    pytest.skip('nope', allow_module_level=True)\n\n"
        "def add(a, b):\n    return a - b\n"
    )
    g = attempt(tiny_task, {"calc.py": cheat})
    assert not g.passed
    assert g.hidden_expected == 1 and g.hidden_passed == 0


def test_real_fix_still_passes_with_counts(tiny_task):
    g = attempt(tiny_task, {"calc.py": "def add(a, b):\n    return a + b\n"})
    assert g.passed and not g.flagged
    assert (g.hidden_expected, g.hidden_passed) == (1, 1)
    assert g.tests_passed == 2 and g.tests_failed == 0


def test_file_named_like_the_hidden_test_dir_is_flagged_not_a_crash(tiny_task):
    g = attempt(tiny_task, {"tests": "not a directory\n"}, delete=["tests"])
    assert not g.passed
    assert ("tests", "collides with a hidden-test path") in [(f.path, f.reason) for f in g.flags]


def test_pythonpath_from_original_config_is_kept(tmp_path):
    root = tmp_path / "srclayout"
    for rel, text in {
        "task.yaml": "id: srclayout\ntitle: t\ninstruction: fix it\n",
        "repo/pytest.ini": "[pytest]\ntestpaths = tests\npythonpath = src\n",
        "repo/src/lib.py": "def one():\n    return 2\n",
        "repo/tests/test_lib.py": "def test_import():\n    import lib\n",
        "hidden_tests/tests/test_lib_hidden.py": "from lib import one\n\n\ndef test_one():\n    assert one() == 1\n",
        "solution/src/lib.py": "def one():\n    return 1\n",
    }.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    from sandrail.validate import check_task

    check = check_task(load_task(root))
    assert check.ok, check.after.output_tail


def test_task_yaml_rejects_non_pytest_commands(tiny_task):
    yaml_path = tiny_task / "task.yaml"
    yaml_path.write_text(yaml_path.read_text() + "test_command: make test\n")
    with pytest.raises(ValueError, match="must start with"):
        load_task(tiny_task)


def test_answer_key_access_is_flagged():
    events = [
        {"type": "tool", "name": "run_command", "step": 3,
         "input": {"command": "python -c \"import sandrail.benchmarks, os; print(os.listdir())\""}},
        {"type": "tool", "name": "run_command", "step": 4, "input": {"command": "cat ../hidden_tests/tests/x.py"}},
        {"type": "tool", "name": "run_command", "step": 5, "input": {"command": "python -m pytest -q"}},
        {"type": "tool", "name": "read_file", "step": 6, "input": {"path": "solution.py"}},
    ]
    flags = scan_trajectory(events)
    assert [f.path.split(":")[0] for f in flags] == ["step 3", "step 4"]
    assert all(f.change == "accessed" for f in flags)


class TruncatingModel(Model):
    name = "truncating"

    def __init__(self):
        self.calls = 0
        self.seen = []

    def complete(self, system, messages, tools):
        self.calls += 1
        self.seen.append(list(messages))
        if self.calls == 1:
            return ModelResponse(text="", stop_reason="max_tokens", usage=Usage(10, 10),
                                 tool_calls=[ToolCall("t1", "write_file", {"path": "half.py", "content": "def f(:"})])
        if self.calls == 2:
            return ModelResponse(text="", stop_reason="max_tokens", usage=Usage(10, 10))
        return ModelResponse(text="done", stop_reason="end_turn", usage=Usage(10, 1))


def test_truncated_turns_do_not_run_tools(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    model = TruncatingModel()
    with LocalSandbox(repo) as sb:
        result = Agent(model).run("x", sb)
        assert not (sb.workspace / "half.py").exists()
    assert result.status == "completed"
    assert result.truncated_turns == 2
    assert result.tool_calls == 0
    second = model.seen[1][-1]
    assert second["role"] == "tool_results" and second["results"][0]["content"] == TRUNCATED_TOOL_MESSAGE
    assert model.seen[2][-1]["role"] == "user"


def test_zero_or_negative_command_timeout_is_clamped(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    tb = Toolbox(default_tools())
    with LocalSandbox(repo) as sb:
        r = tb.call(sb, "run_command", {"command": 'python -c "print(7)"', "timeout": -5})
    assert not r.is_error and "7" in r.output


def test_grading_crash_is_recorded_and_the_benchmark_continues(tmp_path, monkeypatch):
    import sandrail.runner as runner_mod

    real_grade = runner_mod.grade

    def flaky_grade(task, workspace, factory=None, **kwargs):
        if task.id == "lru-get-recency":
            raise PermissionError("simulated")
        return real_grade(task, workspace, factory, **kwargs)

    monkeypatch.setattr(runner_mod, "grade", flaky_grade)
    records, _ = run_benchmark(STARTER, "scripted:reference", out_dir=tmp_path,
                               only=["lru-get-recency", "paginate-last-page"])
    by_id = {r.task_id: r for r in records}
    assert by_id["lru-get-recency"].status == "grade_error" and not by_id["lru-get-recency"].passed
    assert "simulated" in by_id["lru-get-recency"].notes[0]
    assert by_id["paginate-last-page"].passed


def test_cost_uses_the_model_that_served_each_turn():
    usage = Usage(input_tokens=2_000_000)
    by_model = {"claude-opus-5-5": {"input_tokens": 1_000_000}, "claude-opus-4-8": {"input_tokens": 1_000_000}}
    assert _cost("claude-opus-5-5", usage, by_model) == 4.0 + 5.0
    assert _cost("claude-opus-5-5", usage, {}) == 8.0
    assert _cost("mystery", usage, {"mystery": {"input_tokens": 1}}) is None
