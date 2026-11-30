"""Turn a merged GitHub bug-fix PR into a draft Sandrail task.

``sandrail import-pr owner/repo#123`` does the mechanical part of building a
real-world task:

* ``repo/``         the repository at the commit the PR was merged onto;
* ``hidden_tests/`` the test files the PR added or changed, as they were after the merge;
* ``solution/``     the non-test files the PR changed, as they were after the merge;
* ``task.yaml``     the PR title, the linked issue (or the PR body) as a draft
                     instruction, the source URL, commits and licence, and a
                     ``test_command`` that runs only the hidden test files.

The result is a *draft*: rewrite the instruction as an issue report (it must
not describe the fix), make sure the tests run offline, and then run
``sandrail validate`` on it. GitHub access goes through the ``gh`` CLI and
``git``; both are called through a replaceable runner so tests stay offline.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Callable

import yaml

from .grader import is_test_path, protected_reason

Runner = Callable[[list[str], Path | None], bytes]

_SPEC_SHORT = re.compile(r"^(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)#(?P<number>\d+)$")
_SPEC_URL = re.compile(r"^https?://github\.com/(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)/pull/(?P<number>\d+)(?:[/#?].*)?$")
_CLOSES = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)\b", re.IGNORECASE)


class ImportErrorWithHint(RuntimeError):
    pass


def run_cmd(args: list[str], cwd: Path | None = None) -> bytes:
    proc = subprocess.run(args, cwd=cwd, capture_output=True, check=False)
    if proc.returncode != 0:
        raise ImportErrorWithHint(
            f"`{' '.join(args)}` failed ({proc.returncode}): {proc.stderr.decode('utf-8', 'replace').strip()}"
        )
    return proc.stdout


def parse_pr_spec(spec: str) -> tuple[str, str, int]:
    for pattern in (_SPEC_SHORT, _SPEC_URL):
        m = pattern.match(spec.strip())
        if m:
            return m["owner"], m["repo"], int(m["number"])
    raise ValueError(f"expected owner/repo#123 or https://github.com/owner/repo/pull/123, got {spec!r}")


@dataclass
class PullRequest:
    owner: str
    repo: str
    number: int
    title: str
    body: str
    url: str
    merge_commit_sha: str
    commits: int
    issue_number: int | None = None
    issue_title: str | None = None
    issue_body: str | None = None
    license: str | None = None

    @property
    def clone_url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}.git"


def _gh_json(run: Runner, path: str) -> dict:
    return json.loads(run(["gh", "api", path], None).decode("utf-8"))


def fetch_pr(spec: str, run: Runner = run_cmd) -> PullRequest:
    owner, repo, number = parse_pr_spec(spec)
    data = _gh_json(run, f"repos/{owner}/{repo}/pulls/{number}")
    if not data.get("merged") or not data.get("merge_commit_sha"):
        raise ImportErrorWithHint(f"{owner}/{repo}#{number} is not merged; only merged PRs can become tasks")
    pr = PullRequest(
        owner=owner,
        repo=repo,
        number=number,
        title=data.get("title") or f"PR #{number}",
        body=data.get("body") or "",
        url=data.get("html_url") or f"https://github.com/{owner}/{repo}/pull/{number}",
        merge_commit_sha=data["merge_commit_sha"],
        commits=int(data.get("commits") or 1),
    )
    m = _CLOSES.search(pr.body)
    if m:
        pr.issue_number = int(m.group(1))
        try:
            issue = _gh_json(run, f"repos/{owner}/{repo}/issues/{pr.issue_number}")
            pr.issue_title = issue.get("title")
            pr.issue_body = issue.get("body") or ""
        except ImportErrorWithHint:
            pass
    try:
        lic = _gh_json(run, f"repos/{owner}/{repo}/license")
        pr.license = (lic.get("license") or {}).get("spdx_id")
    except ImportErrorWithHint:
        pr.license = None
    return pr


def _git(run: Runner, repo: Path, *args: str) -> str:
    return run(["git", *args], repo).decode("utf-8", "replace")


def resolve_base(run: Runner, repo: Path, merge_sha: str, commits: int) -> str:
    """The commit the PR's changes were applied on top of.

    A merge commit has two parents and the first is the base branch. A squash
    merge, or a rebase merge of ``commits`` commits, is a straight line, so the
    base is that many commits back.
    """
    parents = _git(run, repo, "rev-list", "--parents", "-n", "1", merge_sha).split()[1:]
    if len(parents) >= 2:
        return parents[0]
    return _git(run, repo, "rev-parse", f"{merge_sha}~{max(commits, 1)}").strip()


def _export_tree(run: Runner, repo: Path, commit: str, dest: Path) -> None:
    data = run(["git", "archive", "--format=tar", commit], repo)
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=BytesIO(data)) as tar:
        tar.extractall(dest, filter="data")


def _changed_files(run: Runner, repo: Path, base: str, head: str) -> list[tuple[str, str]]:
    out = _git(run, repo, "diff", "--name-status", "--no-renames", base, head)
    changes = []
    for line in out.splitlines():
        if not line.strip():
            continue
        status, path = line.split("\t", 1)
        changes.append((status[0], path))
    return changes


def _show(run: Runner, repo: Path, commit: str, path: str) -> bytes:
    return run(["git", "show", f"{commit}:{path}"], repo)


@dataclass
class ImportResult:
    task_dir: Path
    base: str
    hidden_tests: list[str]
    solution: list[str]
    skipped: list[str]
    warnings: list[str]


def build_task(
    repo: Path,
    base: str,
    head: str,
    out_dir: Path,
    task_id: str,
    title: str,
    instruction: str,
    source: dict,
    run: Runner = run_cmd,
    force: bool = False,
) -> ImportResult:
    """Write a task directory from the change ``base..head`` of a local git clone."""
    task_dir = out_dir / task_id
    if task_dir.exists():
        if not force:
            raise ImportErrorWithHint(f"{task_dir} already exists (use --force to replace it)")
        shutil.rmtree(task_dir)

    hidden: list[str] = []
    solution: list[str] = []
    skipped: list[str] = []
    warnings: list[str] = []
    changes = _changed_files(run, repo, base, head)
    if not changes:
        raise ImportErrorWithHint(f"no file changes between {base[:12]} and {head[:12]}")

    _export_tree(run, repo, base, task_dir / "repo")
    for status, path in changes:
        if is_test_path(path):
            if status == "D":
                warnings.append(f"the PR deletes test file {path}; it stays in repo/")
                continue
            dest = task_dir / "hidden_tests" / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(_show(run, repo, head, path))
            hidden.append(path)
        elif protected_reason(path, None, b"x"):
            # conftest.py, pytest config, start-up hooks: changing these is not part of a fix the agent can make.
            skipped.append(path)
            warnings.append(f"{path} is protected test infrastructure; the post-merge version is not included")
        elif status == "D":
            warnings.append(f"the PR deletes {path}; solution/ cannot express deletions, so the reference fix keeps it")
        else:
            dest = task_dir / "solution" / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(_show(run, repo, head, path))
            solution.append(path)

    if not hidden:
        warnings.append("the PR changes no test files; write hidden tests by hand in hidden_tests/")
    if not solution:
        warnings.append("the PR changes no source files; this is probably not a bug fix")
    (task_dir / "hidden_tests").mkdir(parents=True, exist_ok=True)

    test_targets = " ".join(p for p in hidden if p.endswith(".py"))
    spec = {
        "id": task_id,
        "title": title,
        "difficulty": "unrated",
        "tags": ["imported", "draft"],
        "instruction": instruction,
        "test_command": f"python -m pytest -q -p no:cacheprovider {test_targets}".rstrip(),
        "source": source,
    }
    (task_dir / "task.yaml").write_text(
        "# Draft imported by `sandrail import-pr`. Before using it:\n"
        "#  - rewrite `instruction` as an issue report (symptom, reproduction, expected behaviour) without the fix;\n"
        "#  - check the tests run offline and quickly, then run `sandrail validate --tasks <dir> --task <id>`.\n"
        + yaml.safe_dump(spec, sort_keys=False, allow_unicode=True, width=100),
        encoding="utf-8",
    )
    return ImportResult(task_dir, base, sorted(hidden), sorted(solution), sorted(skipped), warnings)


def draft_instruction(pr: PullRequest) -> str:
    if pr.issue_body is not None:
        heading = pr.issue_title or f"Issue #{pr.issue_number}"
        return f"{heading}\n\n{pr.issue_body.strip()}\n"
    return (
        "TODO: rewrite as an issue report. The PR description below may describe the fix; remove that.\n\n"
        f"{pr.body.strip()}\n"
    )


def default_task_id(pr: PullRequest) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", f"{pr.repo}-{pr.number}".lower()).strip("-")


def import_pr(
    spec: str,
    out_dir: Path,
    task_id: str | None = None,
    run: Runner = run_cmd,
    clone_url: str | None = None,
    force: bool = False,
) -> ImportResult:
    pr = fetch_pr(spec, run)
    task_id = task_id or default_task_id(pr)
    with tempfile.TemporaryDirectory(prefix="sandrail-import-") as tmp:
        clone = Path(tmp) / "clone"
        run(["git", "clone", "--quiet", "--filter=blob:none", "--no-checkout", clone_url or pr.clone_url, str(clone)], None)
        base = resolve_base(run, clone, pr.merge_commit_sha, pr.commits)
        source = {
            "pr": pr.url,
            "repository": f"https://github.com/{pr.owner}/{pr.repo}",
            "base_commit": base,
            "merge_commit": pr.merge_commit_sha,
            "license": pr.license or "UNKNOWN - check before redistributing",
        }
        if pr.issue_number:
            source["issue"] = f"https://github.com/{pr.owner}/{pr.repo}/issues/{pr.issue_number}"
        return build_task(
            clone, base, pr.merge_commit_sha, Path(out_dir), task_id,
            title=pr.issue_title or pr.title,
            instruction=draft_instruction(pr),
            source=source,
            run=run,
            force=force,
        )
