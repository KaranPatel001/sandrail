import json
import math

import pytest

from sandrail.audit import AuditRecord
from sandrail.cli import main
from sandrail.compare import compare_dirs, load_result_set, render_comparison
from sandrail.runner import RunRecord, run_benchmark
from sandrail.stats import paired_bootstrap_ci, pass_at_k, wilson_interval

from .conftest import STARTER


def test_wilson_interval():
    lo, hi = wilson_interval(0, 10)
    assert lo == 0.0 and 0.25 < hi < 0.35
    lo, hi = wilson_interval(10, 10)
    assert hi == 1.0 and 0.65 < lo < 0.75
    lo, hi = wilson_interval(5, 10)
    assert math.isclose(lo + hi, 1.0)
    assert wilson_interval(0, 0) == (0.0, 1.0)
    with pytest.raises(ValueError):
        wilson_interval(3, 2)


def test_pass_at_k():
    assert pass_at_k(5, 0, 1) == 0.0
    assert pass_at_k(5, 5, 3) == 1.0
    assert math.isclose(pass_at_k(4, 1, 1), 0.25)
    assert math.isclose(pass_at_k(4, 1, 2), 0.5)  # 1 - C(3,2)/C(4,2)
    assert pass_at_k(4, 2, 3) == 1.0
    with pytest.raises(ValueError):
        pass_at_k(3, 1, 4)


def test_paired_bootstrap():
    diff, lo, hi = paired_bootstrap_ci([0, 0, 0, 0], [1, 1, 1, 1], iterations=200)
    assert (diff, lo, hi) == (1.0, 1.0, 1.0)
    diff, lo, hi = paired_bootstrap_ci([0, 1, 0, 1], [1, 0, 1, 0], iterations=500, seed=1)
    assert diff == 0.0 and lo < 0 < hi
    assert paired_bootstrap_ci([0, 1], [1, 1], seed=3) == paired_bootstrap_ci([0, 1], [1, 1], seed=3)
    with pytest.raises(ValueError):
        paired_bootstrap_ci([1], [1, 0])


def record(task, run, passed, flagged=False, model="m"):
    return RunRecord(task_id=task, run=run, model=model, status="completed", steps=3, tool_calls=3,
                     usage={"input_tokens": 10, "output_tokens": 1}, cost_usd=0.0, duration=1.0,
                     passed=passed, flagged=flagged, flags=[], tests_passed=1, tests_failed=0,
                     applied=[], discarded=[], trajectory="t.jsonl")


def test_render_comparison_flags_flips_and_pass_at_k(tmp_path):
    from sandrail.compare import ResultSet

    a = ResultSet("A", tmp_path / "a", [record("t1", 1, True), record("t1", 2, True),
                                        record("t2", 1, False), record("t2", 2, False)])
    b = ResultSet("B", tmp_path / "b", [record("t1", 1, False), record("t1", 2, False),
                                        record("t2", 1, True), record("t2", 2, True, flagged=True)])
    text = render_comparison([a, b], ks=(1, 2), iterations=200)
    assert "| A | 2 | 4 | 2/4 = 50.0%" in text
    assert "| B | 2 | 4 | 1/4 = 25.0%" in text
    assert "`t1`: solved by A in every run, never by B" in text
    assert "| `t2` | 0/2 | 1/2 (1 flagged) |" in text
    assert "| B | 2 | -25.0 pts" in text
    with pytest.raises(ValueError):
        render_comparison([a])


def test_compare_real_runs_and_cli(tmp_path, capsys):
    only = ["slugify-separators", "paginate-last-page"]
    run_benchmark(STARTER, "scripted:reference", runs=2, out_dir=tmp_path / "ref", only=only)
    run_benchmark(STARTER, "scripted:noop", runs=2, out_dir=tmp_path / "noop", only=only)

    assert load_result_set(tmp_path / "ref").label == "scripted:reference"
    text = compare_dirs([tmp_path / "ref", tmp_path / "noop"], ks=(1, 2))
    assert "4/4 = 100.0%" in text and "0/4 = 0.0%" in text
    assert "-100.0 pts (-100.0 to -100.0)" in text

    out = tmp_path / "cmp.md"
    assert main(["compare", str(tmp_path / "ref"), str(tmp_path / "noop"), "--k", "2", "--out", str(out)]) == 0
    assert "pass@2" in out.read_text(encoding="utf-8")
    assert main(["compare", str(tmp_path / "ref"), str(tmp_path / "nope")]) == 2
    assert "no results.jsonl" in capsys.readouterr().err


def test_same_model_labels_are_disambiguated(tmp_path):
    only = ["slugify-separators"]
    run_benchmark(STARTER, "scripted:reference", out_dir=tmp_path / "r1", only=only)
    run_benchmark(STARTER, "scripted:reference", out_dir=tmp_path / "r2", only=only)
    text = compare_dirs([tmp_path / "r1", tmp_path / "r2"])
    assert "scripted:reference (r2)" in text


def test_compare_audited_rate(tmp_path):
    dirs = [tmp_path / name for name in ("audited", "missing", "excluded")]
    verdicts = ("pass", "fail", "suspected_false_pass", "suspected_false_negative",
                "flaky", "infra", "unauditable")
    for path in dirs:
        path.mkdir()
        runs = [record("t1", i, True) for i in range(1, len(verdicts) + 1)]
        (path / "results.jsonl").write_text(
            "".join(r.to_json() + "\n" for r in runs), encoding="utf-8")

    def write_audit(path, verdicts):
        entries = [AuditRecord("t1", i, "m", True, verdict, "high", [], False)
                   for i, verdict in enumerate(verdicts, 1)]
        (path / "audit.jsonl").write_text(
            "".join(a.to_json() + "\n" for a in entries), encoding="utf-8")

    write_audit(dirs[0], verdicts)
    write_audit(dirs[2], ["flaky", "infra", "unauditable"])
    assert load_result_set(dirs[0]).audit_rate == (1, 4)
    assert load_result_set(dirs[0] / "results.jsonl").audit_rate == (1, 4)
    assert load_result_set(dirs[1]).audit_rate is None
    assert load_result_set(dirs[2]).audit_rate == (0, 0)
    text = compare_dirs(dirs, labels=["A", "B", "C"])
    rows = {line.split("|")[1].strip(): line for line in text.splitlines()
            if line.startswith(("| A |", "| B |", "| C |")) and "pts" not in line}
    lo, hi = wilson_interval(1, 4)
    assert rows["A"].endswith(f"| 1/4 = 25.0% ({lo:.1%} to {hi:.1%}) |")
    assert rows["B"].endswith("| n/a |")
    assert rows["C"].endswith("| n/a (0 runs) |")
    assert "7/7 = 100.0%" in rows["A"]


def test_compare_ignores_unknown_audit_fields(tmp_path):
    entry = AuditRecord("t1", 1, "m", True, "pass", "high", [], False)
    (tmp_path / "results.jsonl").write_text(record("t1", 1, True).to_json(), encoding="utf-8")
    (tmp_path / "audit.jsonl").write_text(
        json.dumps({**json.loads(entry.to_json()), "from_a_later_version": 1}) + "\n", encoding="utf-8")
    assert load_result_set(tmp_path).audit_rate == (1, 1)


@pytest.mark.parametrize("line", ['{"verdict": "pass"}', '{"task_id":', "[1]"])
def test_compare_malformed_audit(tmp_path, line):
    (tmp_path / "results.jsonl").write_text(record("t1", 1, True).to_json(), encoding="utf-8")
    (tmp_path / "audit.jsonl").write_text(line + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid audit record.*line 1"):
        load_result_set(tmp_path)
