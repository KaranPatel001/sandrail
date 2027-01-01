"""Running several tasks at once without letting them change each other's results.

On the host, tasks share one computer: two test runs at the same time can fight over a port, a file or
the processor, and an honest fix then fails. So only waiting for the model overlaps. Commands take
turns, and a command's time limit starts when its turn comes. Docker containers have their own files
and network, so with ``--sandbox docker`` whole tasks run side by side.
"""

from __future__ import annotations

import os
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from .sandbox import LocalSandbox, Sandbox, Stopped

# How long to let stopped work clean up after itself.
_STOP_GRACE = 3.0


def cpu_cores() -> int:
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:  # Windows and macOS
        return os.cpu_count() or 1


def _docker_limits(docker: str = "docker") -> tuple[int, int] | None:
    """The cores and 1 GB containers Docker has room for. Docker Desktop often gets only part of the computer."""
    try:
        out = subprocess.run([docker, "info", "--format", "{{.NCPU}} {{.MemTotal}}"],
                             capture_output=True, text=True, timeout=30, check=False).stdout
        cores, memory = out.split()
        return int(cores), int(memory) // 2**30
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def allowed_jobs(jobs: int, sandbox_kind: str) -> tuple[int, str]:
    """How many of ``jobs`` may run at once, and why it is fewer. More would make honest fixes time out."""
    if jobs <= 1:
        return 1, ""
    limits = [(cpu_cores(), "this computer has {} processor core(s)")]
    if sandbox_kind == "docker" and (docker := _docker_limits()):
        limits.append((docker[0], "Docker has {} processor core(s)"))
        limits.append((docker[1], "Docker has memory for {} container(s) of 1 GB"))
    most, reason = min(limits, key=lambda x: x[0])
    most = max(most, 1)
    return (jobs, "") if jobs <= most else (most, reason.format(most))


class SandboxPool:
    """Makes sandboxes for parallel tasks, and can stop all of them at once."""

    def __init__(self, make: Callable[[Path], Sandbox]):
        self._make = make
        self._turn = threading.Lock()
        self._lock = threading.Lock()
        self._open: list[Sandbox] = []
        self._stopped = False

    def __call__(self, source: Path) -> Sandbox:
        if self._stopped:
            raise Stopped
        sandbox = self._make(source)
        if isinstance(sandbox, LocalSandbox):
            sandbox.turn = self._turn
        with self._lock:
            self._open = [s for s in self._open if not s.closed]
            self._open.append(sandbox)
            stopped = self._stopped
        if stopped:
            sandbox.close()
            raise Stopped
        return sandbox

    def stop(self) -> None:
        """Stop every running command. The work that needed it ends with ``Stopped``."""
        with self._lock:
            self._stopped = True
            sandboxes = list(self._open)
        for sandbox in sandboxes:
            sandbox.stop()

    def close(self) -> None:
        with self._lock:
            sandboxes, self._open = self._open, []
        for sandbox in sandboxes:
            sandbox.close()


def _next_result(done: queue.SimpleQueue) -> Any:
    # A function of its own: Python 3.12 skips the caller's clean-up when Ctrl-C arrives at a
    # ``continue`` inside its ``try``. A wait without a limit would block Ctrl-C on Windows.
    while True:
        try:
            return done.get(timeout=0.2)
        except queue.Empty:
            pass


def run_parallel(
    items: Iterable[Any],
    work: Callable[[Any], Any],
    save: Callable[[Any], None],
    jobs: int,
    pool: SandboxPool,
) -> None:
    """Call ``work`` on every item, ``jobs`` at a time, and ``save`` each result as it finishes.

    ``save`` only ever runs in the calling thread, so it can write files and print. When something
    fails, or on Ctrl-C, results that are already finished are saved and the rest is stopped.
    """
    todo: queue.SimpleQueue = queue.SimpleQueue()
    done: queue.SimpleQueue = queue.SimpleQueue()
    count = 0
    for item in items:
        todo.put(item)
        count += 1
    stopping = threading.Event()

    def worker() -> None:
        while not stopping.is_set():
            try:
                item = todo.get_nowait()
            except queue.Empty:
                return
            try:
                done.put((work(item), None))
            except BaseException as exc:
                done.put((None, exc))
                return

    # Daemon threads: one that waits for a model's answer must not keep the program from ending.
    threads = [threading.Thread(target=worker, daemon=True) for _ in range(min(jobs, count))]
    for thread in threads:
        thread.start()
    try:
        while count:
            result, error = _next_result(done)
            count -= 1
            if error is not None:
                raise error
            save(result)
    except BaseException:
        stopping.set()
        pool.stop()
        deadline = time.monotonic() + _STOP_GRACE
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        while not done.empty():
            result, error = done.get()
            if error is None:
                save(result)
        raise
    finally:
        pool.close()


