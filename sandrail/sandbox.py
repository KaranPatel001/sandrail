"""Sandboxes: isolated copies of a task repo where agent commands run.

``LocalSandbox`` copies the repo to a temp dir and runs commands with
``subprocess`` under a timeout. ``DockerSandbox`` does the same copy but runs
each command in a throwaway container with ``--network none`` and the
workspace bind-mounted, which is the setting to use for untrusted models.

Every sandbox also has an *outbox*: a directory outside the workspace that
grading uses for its own files (the pinned pytest config and the JUnit
report). Agent code is never run with the outbox as its working directory,
and the agent is never told where it is.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from .processes import ProcessTracker

# Directories never copied into (or diffed out of) a workspace.
IGNORED_DIRS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".venv", ".ruff_cache"}
IGNORED_SUFFIXES = {".pyc", ".pyo"}

# Only these host environment variables reach sandboxed commands (an
# allowlist: anything else, including API keys, tokens, SSH agent sockets and
# database URLs, stays on the host).
ENV_ALLOWLIST = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES",
    "USERNAME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TERM", "TZ", "SHELL",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "VIRTUAL_ENV",
    "PYTHONIOENCODING", "PYTHONUTF8",
})

# How long to wait for output pipes after a timed-out command was killed.
_KILL_GRACE = 5.0
# Docker reserves exit codes 125-127 for its own failures (bad flags, missing image, ...).
DOCKER_ERROR_CODES = frozenset({125, 126, 127})


class Stopped(BaseException):
    """The run was stopped. Not an ``Exception``, so nothing scores it as a failure and carries on."""


@dataclass
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    duration: float = 0.0
    # The sandbox itself failed (e.g. Docker could not start the container).
    sandbox_error: bool = False

    @property
    def output(self) -> str:
        """stdout and stderr combined, the way a terminal shows them."""
        parts = [self.stdout]
        if self.stderr:
            parts.append(self.stderr)
        text = "\n".join(p for p in parts if p)
        if self.timed_out:
            text += "\n[command timed out]"
        return text


def _ignore(_dir: str, names: list[str]) -> set[str]:
    return {n for n in names if n in IGNORED_DIRS or Path(n).suffix in IGNORED_SUFFIXES}


def copy_repo(source: Path, dest: Path) -> None:
    shutil.copytree(source, dest, ignore=_ignore, dirs_exist_ok=True)


def scrubbed_env(temp_dir: Path | str | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in ENV_ALLOWLIST or k.upper().startswith("LC_")
    }
    # Make `python` resolve to the interpreter running Sandrail, so tasks get
    # the same pytest install without depending on the host PATH order.
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONHASHSEED"] = "0"
    if temp_dir is not None:
        env.update(dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(temp_dir)))
    return env


class Sandbox(ABC):
    """A workspace directory plus a way to run shell commands inside it."""

    def __init__(self, source: Path | str):
        self.source = Path(source)
        self._tmp = tempfile.mkdtemp(prefix="sandrail-")
        self.workspace = Path(self._tmp) / "workspace"
        self.outbox = Path(self._tmp) / f"outbox-{uuid.uuid4().hex[:12]}"
        self.outbox.mkdir()
        self.closed = False
        self._stopped = False
        copy_repo(self.source, self.workspace)

    @property
    def outbox_in_command(self) -> str:
        """The outbox path as commands run by this sandbox see it."""
        return str(self.outbox)

    @property
    def workspace_in_command(self) -> str:
        """The workspace path as commands run by this sandbox see it."""
        return str(self.workspace)

    @abstractmethod
    def run(self, command: str, timeout: float = 60.0) -> CommandResult:
        """Run a shell command with the workspace as the working directory."""

    def stop_programs(self) -> None:
        """Stop programs that earlier commands left running. The workspace stays."""

    def stop(self) -> None:
        """End the running command from another thread. It and any later command raise ``Stopped``."""
        self._stopped = True

    def raise_if_stopped(self) -> None:
        """For work that waited for something else than a command: once stopped, it must not write results."""
        if self._stopped:
            raise Stopped

    def close(self) -> None:
        self.stop_programs()
        shutil.rmtree(self._tmp, ignore_errors=True)
        self.closed = True

    def __enter__(self) -> "Sandbox":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _kill_tree(proc: subprocess.Popen) -> None:
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
        )
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


class LocalSandbox(Sandbox):
    """Runs commands directly on the host, in a temp copy of the repo.

    This isolates the filesystem view (the agent edits a copy) but not the
    process: commands still have host network and can read outside the
    workspace, including Sandrail's own install. Use ``DockerSandbox`` when
    that matters.

    Output goes to files rather than pipes, so a background process that
    inherits the command's stdout cannot hold the call open past its timeout.

    Each sandbox has its own temp folder, and closing it stops the programs its commands left running.
    """

    def __init__(self, source: Path | str):
        super().__init__(source)
        self._temp = Path(self._tmp) / "tmp"
        self._temp.mkdir()
        self._programs = ProcessTracker()
        self._running: subprocess.Popen | None = None
        self._state = threading.Lock()
        # Shared by sandboxes whose commands must not overlap (see parallel.py).
        self.turn: threading.Lock | None = None
        self.waited = 0.0

    def run(self, command: str, timeout: float = 60.0) -> CommandResult:
        if self.turn is None:
            return self._run(command, timeout)
        asked = time.monotonic()
        with self.turn:
            self.waited += time.monotonic() - asked
            return self._run(command, timeout)

    def stop_programs(self) -> None:
        self._programs.stop_all()

    def stop(self) -> None:
        with self._state:
            super().stop()
            if self._running is not None:
                _kill_tree(self._running)

    def _run(self, command: str, timeout: float) -> CommandResult:
        start = time.monotonic()
        log_dir = Path(self._tmp)
        tag = uuid.uuid4().hex[:8]
        out_path, err_path = log_dir / f"stdout-{tag}", log_dir / f"stderr-{tag}"
        with out_path.open("wb") as out, err_path.open("wb") as err:
            with self._state:
                if self._stopped:
                    raise Stopped
                proc = self._running = self._programs.start(
                    command,
                    cwd=self.workspace,
                    env=scrubbed_env(self._temp),
                    stdout=out,
                    stderr=err,
                    stdin=subprocess.DEVNULL,
                )
            timed_out = False
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_tree(proc)
                try:
                    proc.wait(timeout=_KILL_GRACE)
                except subprocess.TimeoutExpired:
                    pass
            except BaseException:  # Ctrl-C: the command is in its own group, so it didn't get the signal
                _kill_tree(proc)
                proc.wait()
                raise
            finally:
                with self._state:
                    self._running = None
                self._programs.finished(proc)
        if self._stopped:
            raise Stopped
        stdout = _read_text(out_path)
        stderr = _read_text(err_path)
        for p in (out_path, err_path):
            try:
                p.unlink()
            except OSError:
                pass  # still held open by an orphaned process on Windows; removed with the sandbox
        return CommandResult(
            exit_code=-1 if timed_out else proc.returncode,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            duration=time.monotonic() - start,
        )


def _read_text(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return ""


class DockerSandbox(Sandbox):
    """Runs each command in a fresh container with no network access.

    The workspace is bind-mounted at ``/workspace`` and the outbox at
    ``/sandrail-out``. Containers run without capabilities, cannot gain
    privileges, run as the host user on POSIX (so files they create stay
    removable), and are named so a timed-out one can be killed: killing the
    ``docker`` client alone leaves the container running. The image must
    already contain Python and pytest (see ``docker/Dockerfile``).
    """

    OUTBOX_MOUNT = "/sandrail-out"

    def __init__(
        self,
        source: Path | str,
        image: str = "sandrail-python:3.12",
        memory: str = "1g",
        cpus: str = "1",
        docker: str = "docker",
    ):
        super().__init__(source)
        self.image = image
        self.memory = memory
        self.cpus = cpus
        self.docker = docker
        self._containers: set[str] = set()

    @property
    def outbox_in_command(self) -> str:
        return self.OUTBOX_MOUNT

    @property
    def workspace_in_command(self) -> str:
        return "/workspace"

    @staticmethod
    def available(docker: str = "docker") -> bool:
        return shutil.which(docker) is not None

    def docker_args(self, command: str, name: str | None = None) -> list[str]:
        args = [
            self.docker,
            "run",
            "--rm",
            "--init",
            "--name",
            name or f"sandrail-{uuid.uuid4().hex[:12]}",
            "--network",
            "none",
            "--memory",
            self.memory,
            "--cpus",
            self.cpus,
            "--pids-limit",
            "256",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
        ]
        if hasattr(os, "getuid"):
            args += ["--user", f"{os.getuid()}:{os.getgid()}"]
        args += [
            "-v",
            f"{self.workspace.resolve()}:/workspace",
            "-v",
            f"{self.outbox.resolve()}:{self.OUTBOX_MOUNT}",
            "-w",
            "/workspace",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-e",
            "HOME=/tmp",
            self.image,
            "sh",
            "-c",
            command,
        ]
        return args

    def _kill(self, name: str) -> bool:
        return subprocess.run([self.docker, "kill", name], capture_output=True, check=False).returncode == 0

    def stop(self) -> None:
        super().stop()
        for _ in range(10):  # a container that is still starting can't be killed yet
            if all([self._kill(name) for name in list(self._containers)]):
                break
            time.sleep(0.2)

    def run(self, command: str, timeout: float = 60.0) -> CommandResult:
        start = time.monotonic()
        name = f"sandrail-{uuid.uuid4().hex[:12]}"
        self._containers.add(name)
        if self._stopped:
            raise Stopped
        try:
            proc = subprocess.run(
                self.docker_args(command, name),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            self._kill(name)
            return CommandResult(
                exit_code=-1,
                stdout=_as_text(exc.stdout),
                stderr=_as_text(exc.stderr),
                timed_out=True,
                duration=time.monotonic() - start,
            )
        except BaseException:  # Ctrl-C: ending the docker client doesn't end the container
            self._kill(name)
            raise
        finally:
            self._containers.discard(name)
        if self._stopped:
            raise Stopped
        stderr = proc.stderr or ""
        sandbox_error = False
        if proc.returncode in DOCKER_ERROR_CODES and "docker" in stderr.lower():
            stderr += "\n[sandrail: docker itself failed to run this command; is the image built?]"
            sandbox_error = True
        return CommandResult(
            exit_code=proc.returncode,
            stdout=proc.stdout or "",
            stderr=stderr,
            duration=time.monotonic() - start,
            sandbox_error=sandbox_error,
        )

    def close(self) -> None:
        for name in list(self._containers):
            self._kill(name)
        super().close()


def _as_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def make_sandbox(kind: str, source: Path | str) -> Sandbox:
    if kind == "local":
        return LocalSandbox(source)
    if kind == "docker":
        return DockerSandbox(source)
    raise ValueError(f"unknown sandbox kind: {kind!r} (expected 'local' or 'docker')")
