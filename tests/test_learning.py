"""`sandrail signal`: which tasks could teach a model something."""

import itertools
import json

import pytest

from sandrail.baselines import BASELINES
from sandrail.cli import main
from sandrail.learning import judge, learning_signal, render_signal, runs_to_be_sure
from sandrail.runner import RunRecord, run_benchmark
from sandrail.stats import mixed_group_range, mixed_group_rate


def record(task="t", passed=True, status="completed", run=1, flagged=False):
    return RunRecord(task_id=task, run=run, model="m", status=status, steps=3, tool_calls=3,
                     usage={"input_tokens": 10, "output_tokens": 1}, cost_usd=0.0, duration=1.0, passed=passed,
                     flagged=flagged, flags=[], tests_passed=1, tests_failed=0, applied=[], discarded=[],
                     trajectory="t.jsonl")


def runs(passed, n, task="t"):
    return [record(task, passed=i < passed, run=i + 1) for i in range(n)]


def save(path, records):
    path.mkdir(exist_ok=True)
    (path / "results.jsonl").write_text("".join(r.to_json() + "\n" for r in records), encoding="utf-8")
    return path


@pytest.mark.parametrize("k", [1, 2, 4])
@pytest.mark.parametrize("p", [0.0, 0.1, 0.5, 0.8, 1.0])
def test_mixed_group_rate_matches_counting_every_outcome(p, k):
    expected = sum(
        p ** sum(group) * (1 - p) ** (k - sum(group))
        for group in itertools.product((0, 1), repeat=k) if 0 < sum(group) < k
    )
    assert mixed_group_rate(p, k) == pytest.approx(expected)


def test_mixed_group_range_covers_the_peak():
    assert mixed_group_range(0.2, 0.3, 4) == (mixed_group_rate(0.2, 4), mixed_group_rate(0.3, 4))
    assert mixed_group_range(0.7, 0.9, 4) == (mixed_group_rate(0.9, 4), mixed_group_rate(0.7, 4))
    assert mixed_group_range(0.4, 0.9, 4) == (mixed_group_rate(0.9, 4), 0.875)
    for bad in ((1.1, 4), (-0.1, 4), (0.5, 0)):
        with pytest.raises(ValueError):
            mixed_group_rate(*bad)


@pytest.mark.parametrize(("passed", "n", "label", "sure"), [
    (0, 3, "too hard", False),
    (0, 42, "too hard", False),
    (0, 43, "too hard", True),
    (1, 8, "useful", False),  # also fits a solve rate of 3%
    (4, 8, "useful", True),
    (7, 8, "useful", False),
    (3, 3, "too easy", False),
    (43, 43, "too easy", True),
])
def test_labels(passed, n, label, sure):
    t = judge("t", runs(passed, n), group=8, min_useful=0.5)
    assert (t.label, t.sure, t.passed, t.runs) == (label, sure, passed, n)


def test_runs_to_be_sure_is_the_first_number_that_is():
    n = runs_to_be_sure(8, 0.5)
    assert judge("t", runs(0, n), 8, 0.5).sure and not judge("t", runs(0, n - 1), 8, 0.5).sure


def test_flagged_passes_count_as_failures():
    t = judge("t", [record(flagged=True), record(run=2)], group=8, min_useful=0.5)
    assert (t.passed, t.runs) == (1, 2)


def test_report_leaves_out_runs_that_say_nothing_about_the_model(tmp_path):
    out = save(tmp_path / "r", [
        *runs(2, 4, "mixed"),
        record("mixed", passed=False, status="grade_error", run=5),
        record("mixed", passed=False, status="model_error", run=6),
        record("limits", passed=False, status="max_steps"),
        record("limits", passed=False, status="token_budget", run=2),
        *runs(3, 3, "easy"),
    ])
    report = learning_signal(out)
    assert [(t.task_id, t.label, t.sure, t.failed_at_limit) for t in report.tasks] == [
        ("mixed", "useful", True, 0), ("limits", "too hard", False, 2), ("easy", "too easy", False, 0)]
    assert report.left_out == 2
    text = render_signal(report)
    assert "| `mixed` | useful | 2/4 | 50% (15% to 85%) | 99% (73% to 99%) | - |" in text
    assert "| `limits` | too hard? | 0/2 |" in text and "Try a higher `--max-steps`" in text
    assert "It takes 43 runs that all fail" in text and "2 run(s) left out" in text


def test_notes_only_appear_when_they_apply(tmp_path):
    text = render_signal(learning_signal(save(tmp_path / "r", runs(4, 8))))
    assert "best guess" not in text and "at a limit:" not in text and "left out" not in text


def test_group_size_changes_the_label(tmp_path):
    out = save(tmp_path / "r", runs(1, 10))
    assert learning_signal(out, group=8).tasks[0].label == "useful"
    assert learning_signal(out, group=4).tasks[0].label == "too hard"


def test_bad_input_is_an_error_message(tmp_path, capsys):
    out = save(tmp_path / "r", [record(status="model_error", passed=False)])
    assert main(["signal", str(out)]) == 2
    assert "has a score; run it again with --resume" in capsys.readouterr().err
    save(out, runs(1, 2))
    for args, message in ((["--group", "1"], "--group must be at least 2"),
                          (["--group", "2"], "below 0.5, the most a group of 2 can reach"),
                          (["--min-useful", "0"], "--min-useful must be above 0")):
        assert main(["signal", str(out), *args]) == 2
        assert message in capsys.readouterr().err
    assert main(["signal", str(tmp_path / "nothing")]) == 2


def test_signal_from_a_real_benchmark_run(tiny_task, tmp_path, capsys):
    turn = itertools.count()

    def every_other_run_passes(task):
        return BASELINES["scripted:reference" if next(turn) % 2 else "scripted:noop"](task)

    out = tmp_path / "out"
    run_benchmark(tiny_task.parent, "m", runs=4, out_dir=out, only=["tiny"], make_model=every_other_run_passes)
    assert main(["signal", str(out), "--json"]) == 0
    [task] = json.loads(capsys.readouterr().out)["tasks"]
    assert (task["task_id"], task["label"], task["sure"], task["passed"], task["runs"]) == ("tiny", "useful", True, 2, 4)
    assert main(["signal", str(out), "--out", str(tmp_path / "s.md")]) == 0
    assert "| useful | 1 | 1 |" in (tmp_path / "s.md").read_text(encoding="utf-8")
