"""Starting commands on the host, and stopping everything a sandbox started.

A command can leave a program running after it returns, such as a test server started with ``&``. That
is allowed while its task is open, but afterwards the program could hold a port or a file that the
next task needs. ``ProcessTracker`` remembers what one sandbox started, so it can all be stopped.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

# How long to wait for stopped programs to be gone, so that their ports and files are free again.
_STOP_GRACE = 1.0


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _CREATE_SUSPENDED = 0x4
    _KILL_ON_JOB_CLOSE = 0x2000
    _BASIC_ACCOUNTING, _EXTENDED_LIMITS = 1, 9

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("Basic", _BasicLimits), ("IoCounters", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _Accounting(ctypes.Structure):
        _fields_ = [
            ("Times", ctypes.c_int64 * 4), ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD), ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _k32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _ntdll = ctypes.WinDLL("ntdll")
    _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
    _ntdll.NtResumeProcess.restype = ctypes.c_long

    class ProcessTracker:
        """Puts every command in one Windows job object, which its child programs can't leave."""

        def __init__(self) -> None:
            self._job: int | None = None

        def _open_job(self) -> int | None:
            if self._job is None:
                job = _k32.CreateJobObjectW(None, None)
                if job:
                    limits = _ExtendedLimits()
                    limits.Basic.LimitFlags = _KILL_ON_JOB_CLOSE
                    _k32.SetInformationJobObject(job, _EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits))
                    self._job = job
            return self._job

        def start(self, command: str, **kwargs) -> subprocess.Popen:
            job = self._open_job()
            if job is None:  # still run the command; only the clean-up is lost
                return subprocess.Popen(command, shell=True, **kwargs)
            # Suspended until it is in the job, so it can't start a program outside it first.
            proc = subprocess.Popen(command, shell=True, creationflags=_CREATE_SUSPENDED, **kwargs)
            handle = int(proc._handle)  # type: ignore[attr-defined]
            _k32.AssignProcessToJobObject(job, handle)
            if _ntdll.NtResumeProcess(handle) < 0:
                proc.kill()
                raise OSError("could not start the command")
            return proc

        def finished(self, proc: subprocess.Popen) -> None:
            """Nothing to note: the job already holds whatever the command left running."""

        def stop_all(self) -> None:
            job, self._job = self._job, None
            if job is None:
                return
            _k32.TerminateJobObject(job, 1)
            info, deadline = _Accounting(), time.monotonic() + _STOP_GRACE
            while time.monotonic() < deadline:
                ok = _k32.QueryInformationJobObject(
                    job, _BASIC_ACCOUNTING, ctypes.byref(info), ctypes.sizeof(info), None)
                if not ok or info.ActiveProcesses == 0:
                    break
                time.sleep(0.02)
            _k32.CloseHandle(job)

else:

    def _exists(send, number: int) -> bool:
        try:
            send(number, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        return True

    class ProcessTracker:
        """Starts every command in its own process group and remembers the groups that outlive it."""

        def __init__(self) -> None:
            self._left: set[int] = set()

        def start(self, command: str, **kwargs) -> subprocess.Popen:
            return subprocess.Popen(command, shell=True, start_new_session=True, **kwargs)

        def finished(self, proc: subprocess.Popen) -> None:
            """Call when a command has returned, to note whether it left programs running."""
            if _exists(os.killpg, proc.pid):
                self._left.add(proc.pid)

        def stop_all(self) -> None:
            groups, self._left = self._left, set()
            # The shell that led the group is gone. If its number is a process again, the group died
            # and the number was given to an unrelated program, which must not be touched.
            groups = {g for g in groups if not _exists(os.kill, g)}
            for group in groups:
                try:
                    os.killpg(group, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            deadline = time.monotonic() + _STOP_GRACE
            while any(_exists(os.killpg, g) for g in groups) and time.monotonic() < deadline:
                time.sleep(0.02)
