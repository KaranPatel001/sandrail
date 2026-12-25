"""Save the changes an agent left behind, so a run can be re-graded later.

``sandrail run`` writes two files per run: a JSON patch holding every added,
modified and deleted file byte for byte (what ``sandrail audit`` re-grades),
and a unified diff of the same changes for people to read.
"""

from __future__ import annotations

import base64
import difflib
import hashlib
import json
from pathlib import Path, PurePosixPath, PureWindowsPath

from .grader import Changes, _snapshot
from .task import Task

PATCH_VERSION = 1


def task_digest(task: Task) -> str:
    """Fingerprint of what a grade depends on: the repo, the hidden tests and the test command."""
    h = hashlib.sha256()
    h.update(task.test_command.encode("utf-8"))
    for label, root in (("repo", task.repo_dir), ("hidden", task.hidden_tests_dir)):
        for path, data in sorted(_snapshot(root).items()):
            h.update(f"\0{label}\0{path}\0{len(data)}\0".encode("utf-8"))
            h.update(data)
    return h.hexdigest()


def _b64(files: dict[str, bytes]) -> dict[str, str]:
    return {path: base64.b64encode(data).decode("ascii") for path, data in sorted(files.items())}


def _text_lines(data: bytes) -> list[str] | None:
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return None


def unified_diff(original: Path, changes: Changes) -> str:
    """The changes as a unified diff. For reading; the JSON patch is the exact record."""
    out: list[str] = []
    for path in changes.paths():
        new = changes.added.get(path, changes.modified.get(path))
        old = None if path in changes.added else (original / path).read_bytes()
        old_lines = _text_lines(old) if old is not None else []
        new_lines = _text_lines(new) if new is not None else []
        if old_lines is None or new_lines is None:
            out.append(f"Binary file {path} differs")
            continue
        out += difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{path}" if old is not None else "/dev/null",
            tofile=f"b/{path}" if new is not None else "/dev/null",
            lineterm="",
        )
    return "\n".join(out) + ("\n" if out else "")


def save_patch(task: Task, run: int, changes: Changes, path: Path) -> None:
    """Write ``path`` (JSON) and its ``.diff`` sibling."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": PATCH_VERSION,
        "task_id": task.id,
        "run": run,
        "task_digest": task_digest(task),
        "added": _b64(changes.added),
        "modified": _b64(changes.modified),
        "deleted": sorted(changes.deleted),
    }
    path.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    path.with_suffix(".diff").write_bytes(unified_diff(task.repo_dir, changes).encode("utf-8"))


def _check_path(path: str) -> None:
    # A patch is applied by writing files, so a path must not lead out of the workspace.
    p = PurePosixPath(path)
    if not path or "\\" in path or p.is_absolute() or PureWindowsPath(path).drive or ".." in p.parts:
        raise ValueError(f"unsafe path in patch: {path!r}")


def load_patch(path: Path) -> tuple[Changes, str]:
    """Read a saved patch. Returns the changes and the digest of the task they were made on."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("version") != PATCH_VERSION:
        raise ValueError(f"unsupported patch version {data.get('version')!r}")
    changes = Changes(
        added={p: base64.b64decode(d) for p, d in data["added"].items()},
        modified={p: base64.b64decode(d) for p, d in data["modified"].items()},
        deleted=list(data["deleted"]),
    )
    for file in changes.paths():
        _check_path(file)
    return changes, data["task_digest"]
