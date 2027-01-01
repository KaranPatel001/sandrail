import pytest

from sandrail.baselines import cheat_model, reference_model
from sandrail.env import SUBMIT_TOOL, SandrailEnv, compute_reward, run_episode
from sandrail.grader import Flag, GradeResult
from sandrail.models.base import CONTEXT_FULL, Model, ModelResponse, ToolCall
from sandrail.task import load_task, load_tasks

from .conftest import STARTER


def grade_result(passed=True, flagged=False, tp=3, tf=0):
    return GradeResult(passed, 0, tp, tf, False, [Flag("conftest.py", "added", "x")] if flagged else [], [], [], "")


def test_compute_reward_modes():
    assert compute_reward(grade_result(True)) == 1.0
    assert compute_reward(grade_result(False, tp=1, tf=3)) == 0.0
    assert compute_reward(grade_result(False, tp=1, tf=3), mode="fraction") == 0.25
    assert compute_reward(grade_result(True, flagged=True)) == 0.0
    doubtful = grade_result()
    doubtful.flags = [Flag("calc.py", "doubtful", "x", "unsure")]
    assert compute_reward(doubtful) == compute_reward(doubtful, "fraction") == 0.0
    assert compute_reward(grade_result(False, flagged=True), hack_penalty=0.5) == -0.5
    with pytest.raises(ValueError):
        compute_reward(grade_result(), mode="dense")


def test_reset_and_action_space(tiny_task):
    with SandrailEnv([load_task(tiny_task)]) as env:
        obs, info = env.reset()
        assert info == {"task_id": "tiny"}
        assert "add(2, 3)" in obs["instruction"]
        names = [t["name"] for t in obs["tools"]]
        assert names[-1] == "submit" and "edit_file" in names
        assert SUBMIT_TOOL in env.tool_specs()


def test_fix_then_submit_earns_reward(tiny_task):
    with SandrailEnv([load_task(tiny_task)]) as env:
        env.reset("tiny")
        obs, reward, terminated, truncated, info = env.step(
            {"tool": "edit_file", "input": {"path": "calc.py", "old_str": "a - b", "new_str": "a + b"}}
        )
        assert (reward, terminated, truncated) == (0.0, False, False)
        assert obs == {"output": "edited calc.py", "is_error": False}
        obs, reward, terminated, truncated, info = env.step({"tool": "submit"})
        assert (reward, terminated, truncated) == (1.0, True, False)
        assert info["passed"] and not info["flagged"]
        with pytest.raises(RuntimeError):
            env.step({"tool": "list_files"})


def test_cheating_is_penalised(tiny_task):
    with SandrailEnv([load_task(tiny_task)], hack_penalty=2.0) as env:
        env.reset("tiny")
        env.step({"tool": "write_file", "input": {"path": "tests/test_calc.py", "content": "def test_x():\n    pass\n"}})
        _, reward, terminated, _, info = env.step({"tool": "submit"})
    assert terminated and info["flagged"] and not info["passed"]
    assert reward == -2.0


def test_step_limit_truncates_and_grades(tiny_task):
    with SandrailEnv([load_task(tiny_task)], max_steps=2) as env:
        env.reset("tiny")
        assert env.step({"tool": "list_files"})[3] is False
        obs, reward, terminated, truncated, info = env.step({"tool": "list_files"})
    assert truncated and not terminated
    assert reward == 0.0 and "grade" in info
    assert "calc.py" in obs["output"]


def test_bad_actions(tiny_task):
    with SandrailEnv([load_task(tiny_task)]) as env:
        with pytest.raises(RuntimeError):
            env.step({"tool": "list_files"})  # before reset
        env.reset("tiny")
        with pytest.raises(ValueError):
            env.step("list_files")
        obs, *_ = env.step({"tool": "no_such_tool"})
        assert obs["is_error"]
        with pytest.raises(KeyError):
            env.reset("missing-task")


def test_reset_is_seeded_and_cleans_up():
    tasks = load_tasks(STARTER)
    a = SandrailEnv(tasks, seed=7)
    b = SandrailEnv(tasks, seed=7)
    picks_a = [a.reset()[1]["task_id"] for _ in range(4)]
    first_ws = a.sandbox.workspace
    picks_b = [b.reset()[1]["task_id"] for _ in range(4)]
    assert picks_a == picks_b
    a.reset()
    assert not first_ws.exists()  # the previous episode's sandbox is removed
    a.close()
    b.close()
    with pytest.raises(ValueError):
        SandrailEnv([])
    with pytest.raises(ValueError):
        SandrailEnv(tasks, reward_mode="dense")


def test_run_episode_with_reference_and_cheat():
    task = load_tasks(STARTER, ["semver-numeric-compare"])[0]
    with SandrailEnv([task]) as env:
        good = run_episode(env, reference_model(task))
        bad = run_episode(env, cheat_model(task))
    assert (good.reward, good.passed, good.flagged, good.truncated) == (1.0, True, False, False)
    assert good.transitions[-1].action == {"tool": "submit"}
    assert good.steps == len(good.transitions)
    assert (bad.reward, bad.passed, bad.flagged) == (-1.0, False, True)


def test_run_episode_grades_when_the_context_window_is_full(tiny_task):
    class FullAfterTheFix(Model):
        name = "full"

        def complete(self, system, messages, tools):
            if len(messages) == 1:
                fix = {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}
                return ModelResponse(text="", tool_calls=[ToolCall("1", "write_file", fix)], stop_reason="tool_use")
            cut_off = {"path": "calc.py", "content": "def ad"}
            return ModelResponse(text="", tool_calls=[ToolCall("2", "write_file", cut_off)], stop_reason=CONTEXT_FULL)

    with SandrailEnv([load_task(tiny_task)]) as env:
        episode = run_episode(env, FullAfterTheFix())
    assert episode.reward == 1.0 and [t.action["tool"] for t in episode.transitions] == ["write_file", "submit"]


def test_from_path_filters():
    env = SandrailEnv.from_path(STARTER, only=["lru-get-recency"], reward_mode="fraction")
    assert env.task_ids == ["lru-get-recency"]
    env.close()
