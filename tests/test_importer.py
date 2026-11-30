"""import-pr against a real local git repo; the GitHub API (gh) is faked."""

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from sandrail.importer import (
    ImportErrorWithHint,
    default_task_id,
    fetch_pr,
    import_pr,
    parse_pr_spec,
    resolve_base,
    run_cmd,
)
from sandrail.task import load_task
from sandrail.validate import check_task


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=false", *args],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())


@pytest.fixture
def upstream(tmp_path):
    """A repo with a bug, then a fix commit that also adds a test and touches conftest/docs."""
    repo = tmp_path / "upstream"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    write(repo / "mathx.py", "def double(x):\n    return x + x + 1\n")
    write(repo / "tests" / "test_old.py", "from mathx import double\n\n\ndef test_type():\n    assert isinstance(double(1), int)\n")
    write(repo / "OLD_NOTES.md", "obsolete\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "initial")
    base = git(repo, "rev-parse", "HEAD")
    write(repo / "mathx.py", "def double(x):\n    return x + x\n")
    write(repo / "tests" / "test_double.py", "from mathx import double\n\n\ndef test_double():\n    assert double(2) == 4\n")
    write(repo / "conftest.py", "# fixture tweaks\n")
    (repo / "OLD_NOTES.md").unlink()
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "Fix double (#7)")
    head = git(repo, "rev-parse", "HEAD")
    return repo, base, head


def fake_gh(head: str, merged=True, body="Fixes #3 by removing the +1", commits=1):
    responses = {
        "repos/acme/mathx/pulls/7": {"merged": merged, "merge_commit_sha": head if merged else None,
                                     "title": "Fix double", "body": body, "commits": commits,
                                     "html_url": "https://github.com/acme/mathx/pull/7"},
        "repos/acme/mathx/issues/3": {"title": "double(2) returns 5", "body": "Expected 4."},
        "repos/acme/mathx/license": {"license": {"spdx_id": "MIT"}},
    }

    def run(args, cwd):
        if args[:2] == ["gh", "api"]:
            if args[2] not in responses:
                raise ImportErrorWithHint(f"404 {args[2]}")
            return json.dumps(responses[args[2]]).encode()
        return run_cmd(args, cwd)

    return run


def test_parse_pr_spec():
    assert parse_pr_spec("acme/mathx#7") == ("acme", "mathx", 7)
    assert parse_pr_spec("https://github.com/acme/mathx/pull/12") == ("acme", "mathx", 12)
    assert parse_pr_spec("https://github.com/acme/math.x/pull/12/files") == ("acme", "math.x", 12)
    assert parse_pr_spec("https://github.com/acme/mathx/pull/12#issuecomment-1") == ("acme", "mathx", 12)
    for bad in ("acme/mathx 7", "https://github.com/acme/mathx/pull/12x", "https://github.com/acme/mathx/issues/12"):
        with pytest.raises(ValueError):
            parse_pr_spec(bad)


def test_fetch_pr_reads_linked_issue_and_license(upstream):
    _, _, head = upstream
    pr = fetch_pr("acme/mathx#7", fake_gh(head))
    assert pr.issue_number == 3 and pr.issue_title == "double(2) returns 5"
    assert pr.license == "MIT"
    assert default_task_id(pr) == "mathx-7"


def test_fetch_pr_rejects_unmerged(upstream):
    with pytest.raises(ImportErrorWithHint, match="not merged"):
        fetch_pr("acme/mathx#7", fake_gh("x", merged=False))


def test_import_builds_a_valid_task(upstream, tmp_path):
    repo, base, head = upstream
    out = tmp_path / "oss"
    result = import_pr("acme/mathx#7", out, run=fake_gh(head), clone_url=str(repo))

    assert result.base == base
    assert result.hidden_tests == ["tests/test_double.py"]
    assert result.solution == ["mathx.py"]
    assert result.skipped == ["conftest.py"]
    assert any("deletes OLD_NOTES.md" in w for w in result.warnings)

    task_dir = out / "mathx-7"
    assert (task_dir / "repo" / "mathx.py").read_text() == "def double(x):\n    return x + x + 1\n"
    assert not (task_dir / "repo" / "tests" / "test_double.py").exists()
    assert (task_dir / "solution" / "mathx.py").read_text() == "def double(x):\n    return x + x\n"

    spec = yaml.safe_load((task_dir / "task.yaml").read_text(encoding="utf-8"))
    assert spec["title"] == "double(2) returns 5"
    assert spec["instruction"].startswith("double(2) returns 5")
    assert spec["test_command"].endswith("tests/test_double.py")
    assert spec["source"]["base_commit"] == base and spec["source"]["license"] == "MIT"

    check = check_task(load_task(task_dir))
    assert check.ok, check.describe()

    with pytest.raises(ImportErrorWithHint, match="already exists"):
        import_pr("acme/mathx#7", out, run=fake_gh(head), clone_url=str(repo))
    import_pr("acme/mathx#7", out, run=fake_gh(head), clone_url=str(repo), force=True)


def test_instruction_falls_back_to_pr_body(upstream, tmp_path):
    repo, _, head = upstream
    result = import_pr("acme/mathx#7", tmp_path, task_id="custom", run=fake_gh(head, body="Remove the +1."),
                       clone_url=str(repo))
    spec = yaml.safe_load((result.task_dir / "task.yaml").read_text(encoding="utf-8"))
    assert spec["id"] == "custom"
    assert spec["instruction"].startswith("TODO: rewrite as an issue report")
    assert "issue" not in spec["source"]


def test_resolve_base_for_merge_and_rebase(upstream):
    repo, base, head = upstream
    assert resolve_base(run_cmd, repo, head, 1) == base
    # A merge commit: the base is its first parent, whatever the PR's commit count.
    git(repo, "checkout", "-q", "-b", "feature", base)
    write(repo / "extra.py", "X = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "feature")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge", "feature")
    merge = git(repo, "rev-parse", "HEAD")
    assert resolve_base(run_cmd, repo, merge, 5) == head


def test_cli_import_pr_error(capsys, monkeypatch):
    from sandrail.cli import main

    assert main(["import-pr", "not a spec"]) == 2
    assert "expected owner/repo#123" in capsys.readouterr().err
