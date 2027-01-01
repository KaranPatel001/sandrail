"""Running several tasks at once must not change any result."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from sandrail import grader, parallel
from sandrail import sandbox as sandbox_mod
from sandrail.baselines import reference_model
from sandrail.cli import main
from sandrail.models.scripted import ScriptedModel
from sandrail.parallel import SandboxPool, allowed_jobs, run_parallel
from sandrail.runner import load_records, run_benchmark
from sandrail.sandbox import DockerSandbox, LocalSandbox, Stopped
from tests.conftest import _write

FIX = "def add(a, b):\n    return a + b\n"
CHECK = "    assert add(2, 3) == 5\n"
# Hidden tests that only pass when no other test run is using the same thing.
SHARED_FILE = """\
import time
import uuid
from pathlib import Path

from calc import add

SHARED = Path({path!r})


def test_add():
    mine = uuid.uuid4().hex
    SHARED.write_text(mine)
    time.sleep(0.2)
    assert SHARED.read_text() == mine
""" + CHECK
SHARED_PORT = """\
import socket
import time

from calc import add


def test_add():
    with socket.socket() as s:
        s.bind(("127.0.0.1", {port}))
        s.listen()
        time.sleep(0.2)
""" + CHECK


@pytest.fixture(autouse=True)
def eight_cores(monkeypatch):
    monkeypatch.setattr(parallel, "cpu_cores", lambda: 8)


def free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_tasks(root: Path, n: int, hidden: str | None = None, fix: str = FIX) -> Path:
    for i in range(n):
        t = root / f"t{i}"
        _write(t / "task.yaml", f"id: t{i}\ntitle: add is broken\ninstruction: add(2, 3) returns -1.\n")
        _write(t / "repo" / "calc.py", "def add(a, b):\n    return a - b\n")
        _write(t / "repo" / "tests" / "test_calc.py", "from calc import add\n\n\ndef test_zero():\n    assert add(0, 0) == 0\n")
        _write(t / "hidden_tests" / "tests" / "test_hidden.py",
               hidden or "from calc import add\n\n\ndef test_add():\n" + CHECK)
        _write(t / "solution" / "calc.py", fix)
    return root


def outcome(r):
    return (r.task_id, r.run, r.passed, r.flagged, r.status, r.steps, r.tests_passed, r.tests_failed, r.hidden_passed)


@pytest.mark.parametrize("model", ["scripted:reference", "scripted:cheat"])
def test_results_are_the_same_as_one_by_one(tmp_path, model):
    tasks = make_tasks(tmp_path / "tasks", 3)
    one, _ = run_benchmark(tasks, model, runs=2, out_dir=tmp_path / "one")
    many, out = run_benchmark(tasks, model, runs=2, out_dir=tmp_path / "many", jobs=4)
    assert [outcome(r) for r in many] == [outcome(r) for r in one]
    assert len(load_records(out / "results.jsonl")) == 6
    assert json.loads((out / "run.json").read_text())["jobs"] == 4
    assert json.loads((tmp_path / "one" / "run.json").read_text())["jobs"] == 1


def test_honest_fixes_pass_when_tests_share_a_file_or_a_port(tmp_path):
    for name, hidden in (("file", SHARED_FILE.format(path=str(tmp_path / "shared.txt"))),
                         ("port", SHARED_PORT.format(port=free_port()))):
        records, _ = run_benchmark(make_tasks(tmp_path / name, 4, hidden), "scripted:reference",
                                   out_dir=tmp_path / f"out-{name}", jobs=4)
        assert [(r.passed, r.flagged) for r in records] == [(True, False)] * 4


def test_the_model_is_waited_for_in_parallel(tmp_path):
    together = threading.Barrier(3, timeout=30)  # breaks unless three models are asked at the same time

    def make(task):
        model = reference_model(task)
        answer, first = model.complete, [True]

        def complete(*args):
            if first.pop() if first else False:
                together.wait()
            return answer(*args)

        model.complete = complete
        return model

    records, _ = run_benchmark(make_tasks(tmp_path / "tasks", 3), "m", out_dir=tmp_path / "out", jobs=3, make_model=make)
    assert all(r.passed and r.status == "completed" for r in records)


def test_waiting_for_a_turn_is_not_part_of_the_time_limit(tmp_path):
    repo, results = make_tasks(tmp_path, 1) / "t0" / "repo", []
    pool = SandboxPool(LocalSandbox)

    def work(_):
        with pool(repo) as sb:
            return sb.run("python -c pass", timeout=5), sb.waited

    pool._turn.acquire()  # another task's command, which takes longer than the time limit
    threading.Timer(6, pool._turn.release).start()
    run_parallel([1], work, results.append, 1, pool)
    ((result, waited),) = results
    assert waited > 5 and not result.timed_out and result.exit_code == 0
    assert result.duration < 5


def test_waiting_for_a_turn_is_not_counted_as_run_time(tmp_path):
    slow = [[{"tool": "run_command", "input": {"command": 'python -c "import time; time.sleep(1)"'}}]]
    records, _ = run_benchmark(make_tasks(tmp_path / "tasks", 3), "m", out_dir=tmp_path / "out", jobs=3,
                               make_model=lambda task: ScriptedModel(slow))
    started = [json.loads((tmp_path / "out" / r.trajectory).read_text(encoding="utf-8").splitlines()[-1])["duration"]
               for r in records]
    assert min(r.duration for r in records) >= 1
    assert max(started) - max(r.duration for r in records) > 0.5


# --- leftover programs and temp files ------------------------------------------------------


def serve(tmp_path: Path, port: int) -> str:
    """A command that leaves a server running, and returns once the server is ready."""
    script = tmp_path / "leave_server.py"
    script.write_text(
        "import socket, subprocess, sys, time\n"
        f"code = \"import socket, time; s = socket.socket(); s.bind(('127.0.0.1', {port})); s.listen(); time.sleep(60)\"\n"
        "subprocess.Popen([sys.executable, '-c', code])\n"
        "for _ in range(100):\n"
        "    try:\n"
        f"        socket.create_connection(('127.0.0.1', {port}), 1).close()\n"
        "        break\n"
        "    except OSError:\n"
        "        time.sleep(0.1)\n"
        "else:\n"
        "    sys.exit(1)\n"
    )
    return f'python "{script}"'


def listening(port: int) -> bool:
    import socket

    try:
        socket.create_connection(("127.0.0.1", port), 1).close()
    except OSError:
        return False
    return True


def test_a_program_left_running_lives_until_its_task_closes(tmp_path):
    port, repo = free_port(), make_tasks(tmp_path / "tasks", 1) / "t0" / "repo"
    with LocalSandbox(repo) as sb:
        assert sb.run(serve(tmp_path, port)).exit_code == 0
        assert sb.run("python -c pass").exit_code == 0
        assert listening(port)  # an agent may start a server in one command and use it in the next
    assert not listening(port)


def test_a_program_left_running_does_not_fail_the_agents_own_fix(tmp_path):
    port = free_port()
    tasks = make_tasks(tmp_path / "tasks", 1, SHARED_PORT.format(port=port))
    steps = [[{"tool": "run_command", "input": {"command": serve(tmp_path, port)}}],
             [{"tool": "write_file", "input": {"path": "calc.py", "content": FIX}}]]
    (record,), _ = run_benchmark(tasks, "m", out_dir=tmp_path / "out", make_model=lambda task: ScriptedModel(steps))
    assert record.passed and not record.flagged


@pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX only")
def test_a_reused_process_number_is_left_alone(tmp_path):
    # The group died and its number went to an unrelated program.
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        sb = LocalSandbox(make_tasks(tmp_path, 1) / "t0" / "repo")
        sb._programs._left.add(other.pid)
        sb.close()
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


def test_each_sandbox_has_its_own_temp_folder(tmp_path):
    repo = make_tasks(tmp_path, 1) / "t0" / "repo"
    path = "import os, tempfile; p = os.path.join(tempfile.gettempdir(), 'note.txt'); "
    with LocalSandbox(repo) as a, LocalSandbox(repo) as b:
        a.run(f'python -c "{path}open(p, \'w\').write(\'A\')"')
        b.run(f'python -c "{path}open(p, \'w\').write(\'B\')"')
        assert a.run(f'python -c "{path}print(open(p).read())"').stdout.strip() == "A"
        temp = a._temp
    assert not temp.exists()


# --- stopping and failing ------------------------------------------------------------------


def test_ctrl_c_keeps_finished_runs_and_stops_the_rest(tmp_path):
    port = free_port()
    tasks = make_tasks(tmp_path / "tasks", 4)
    waiting, answer = threading.Event(), threading.Event()

    def never_answers(messages):
        waiting.set()
        answer.wait(60)
        return "Done."

    def make(task):
        if task.id == "t0":
            waiting.wait(60)
            return reference_model(task)
        return ScriptedModel([[{"tool": "run_command", "input": {"command": serve(tmp_path, port)}}], never_answers])

    def interrupt(record):
        if record.task_id == "t0":
            raise KeyboardInterrupt

    started = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        run_benchmark(tasks, "m", out_dir=tmp_path / "out", jobs=2, make_model=make, progress=interrupt)
    assert time.monotonic() - started < 40
    assert "t0" in {r.task_id for r in load_records(tmp_path / "out" / "results.jsonl")}
    assert not listening(port)
    answer.set()
    # --resume picks up what is missing.
    records, _ = run_benchmark(tasks, "m", out_dir=tmp_path / "out", jobs=2, resume=True,
                               make_model=reference_model)
    assert {r.task_id for r in records} == {"t0", "t1", "t2", "t3"}


def test_stop_ends_a_running_command_and_every_later_one(tmp_path):
    repo = make_tasks(tmp_path, 1) / "t0" / "repo"
    pool = SandboxPool(LocalSandbox)
    sb = pool(repo)
    threading.Timer(1, pool.stop).start()
    started = time.monotonic()
    with pytest.raises(Stopped):
        sb.run('python -c "import time; time.sleep(60)"', timeout=60)
    assert time.monotonic() - started < 20
    with pytest.raises(Stopped):
        sb.run("python -c pass")
    with pytest.raises(Stopped):
        pool(repo)
    pool.close()
    assert sb.closed and not Path(sb._tmp).exists()


def test_an_error_in_one_run_stops_the_others_and_is_raised(tmp_path):
    def make(task):
        if task.id == "t0":
            raise RuntimeError("no API key")
        return reference_model(task)

    with pytest.raises(RuntimeError, match="no API key"):
        run_benchmark(make_tasks(tmp_path / "tasks", 3), "m", out_dir=tmp_path / "out", jobs=2, make_model=make)


def test_results_are_saved_from_one_thread(tmp_path):
    threads = set()
    run_benchmark(make_tasks(tmp_path / "tasks", 3), "scripted:noop", out_dir=tmp_path / "out", jobs=3,
                  progress=lambda r: threads.add(threading.current_thread()))
    assert threads == {threading.current_thread()}


def test_hidden_tests_are_collected_once(tmp_path, monkeypatch):
    calls, real = [], grader._expected_hidden_ids

    def count(task, factory):
        if task.root.resolve() not in grader._EXPECTED_CACHE:
            calls.append(task.id)
        return real(task, factory)

    monkeypatch.setattr(grader, "_expected_hidden_ids", count)
    records, _ = run_benchmark(make_tasks(tmp_path / "tasks", 1), "scripted:reference", runs=3,
                               out_dir=tmp_path / "out", jobs=3)
    assert all(r.passed for r in records) and calls == ["t0"]


@pytest.mark.skipif(sys.platform == "win32", reason="sends a POSIX signal")
@pytest.mark.parametrize("jobs", ["1", "2"])
def test_ctrl_c_on_the_command_line_leaves_nothing_running(tmp_path, jobs):
    marker = tmp_path / "started"
    hidden = ("import time\nfrom pathlib import Path\n\n\ndef test_add():\n"
              f"    Path({str(marker)!r}).write_text(str(__import__('os').getpid()))\n    time.sleep(60)\n")
    tasks = make_tasks(tmp_path / "tasks", 2, hidden)
    proc = subprocess.Popen(
        [sys.executable, "-m", "sandrail", "run", "--model", "scripted:reference", "--tasks", str(tasks),
         "--jobs", jobs, "--out", str(tmp_path / "out")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=Path(__file__).resolve().parent.parent)
    try:
        deadline = time.monotonic() + 60
        while not (marker.exists() and marker.read_text()) and time.monotonic() < deadline:
            time.sleep(0.1)
        pid = int(marker.read_text())
        proc.send_signal(signal.SIGINT)
        assert proc.wait(timeout=20) != 0
    finally:
        proc.kill()
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        if Path(f"/proc/{pid}/stat").is_file() and Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z":
            return
        time.sleep(0.1)
    pytest.fail("the test run is still going")


# --- how many at once ----------------------------------------------------------------------


def test_jobs_are_capped(monkeypatch):
    assert allowed_jobs(1, "local") == (1, "")
    assert allowed_jobs(8, "local") == (8, "")
    assert allowed_jobs(9, "local") == (8, "this computer has 8 processor core(s)")
    monkeypatch.setattr(parallel, "_docker_limits", lambda: (4, 7))
    assert allowed_jobs(9, "docker") == (4, "Docker has 4 processor core(s)")
    assert allowed_jobs(9, "local")[0] == 8
    monkeypatch.setattr(parallel, "_docker_limits", lambda: (4, 1))
    assert allowed_jobs(3, "docker") == (1, "Docker has memory for 1 container(s) of 1 GB")
    monkeypatch.setattr(parallel, "_docker_limits", lambda: None)  # Docker isn't running
    assert allowed_jobs(9, "docker")[0] == 8


def test_docker_limits(monkeypatch):
    def answer(text):
        monkeypatch.setattr(parallel.subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(args, 0, stdout=text))
        return parallel._docker_limits()

    assert answer(f"6 {5 * 2**30 + 7}\n") == (6, 5)
    assert answer("") is None


def test_cli_says_when_it_uses_fewer_jobs(tmp_path, capsys):
    tasks = make_tasks(tmp_path / "tasks", 1)
    assert main(["run", "--model", "scripted:noop", "--tasks", str(tasks), "--out", str(tmp_path / "out"),
                 "--jobs", "99"]) == 0
    out = capsys.readouterr().out
    assert "Using --jobs 8, not 99: this computer has 8 processor core(s)" in out
    assert "commands on this computer take turns" in out
    assert main(["run", "--tasks", str(tasks), "--jobs", "0"]) == 2


def test_docker_containers_are_killed_when_stopped(tmp_path, monkeypatch):
    calls, started = [], threading.Event()
    killed = threading.Event()

    def fake_run(args, **kwargs):
        calls.append(args)
        if args[1] == "run":
            started.set()
            killed.wait(20)
        else:
            killed.set()
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sandbox_mod.subprocess, "run", fake_run)
    sb = DockerSandbox(make_tasks(tmp_path, 1) / "t0" / "repo")
    threading.Thread(target=lambda: (started.wait(20), sb.stop())).start()
    with pytest.raises(Stopped):
        sb.run("sleep 100")
    name = calls[0][calls[0].index("--name") + 1]
    assert ["docker", "kill", name] in calls
    sb.close()


def test_ctrl_c_kills_the_docker_container(tmp_path, monkeypatch):
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        if args[1] == "run":
            raise KeyboardInterrupt
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sandbox_mod.subprocess, "run", fake_run)
    with pytest.raises(KeyboardInterrupt), DockerSandbox(make_tasks(tmp_path, 1) / "t0" / "repo") as sb:
        sb.run("sleep 100")
    assert calls[1][:2] == ["docker", "kill"]


def test_an_interrupt_while_waiting_for_results_still_cleans_up(tmp_path):
    # On Windows, Ctrl-C can't cut the wait short: it is raised just after it, between two waits.
    import _thread

    repo = make_tasks(tmp_path, 1) / "t0" / "repo"
    pool, finish = SandboxPool(LocalSandbox), threading.Event()

    def work(_):
        with pool(repo):
            threading.Timer(0.5, _thread.interrupt_main).start()
            finish.wait(10)

    try:
        with pytest.raises(KeyboardInterrupt):
            run_parallel([1], work, lambda result: None, 1, pool)
        assert pool._stopped and not pool._open
    finally:
        finish.set()


@pytest.mark.parametrize("fails", [False, True], ids=["answers", "fails"])
def test_model_that_answers_after_ctrl_c_writes_nothing(tmp_path, fails):
    """Its run was given up, and a resumed run may be writing the same files by now."""
    waiting, answer = threading.Event(), threading.Event()
    threads = []

    def late(messages):
        threads.append(threading.current_thread())
        waiting.set()
        answer.wait(60)
        if fails:
            raise ConnectionError("gone")
        return "Done."

    def make(task):
        if task.id == "t0":
            waiting.wait(60)
            return reference_model(task)
        return ScriptedModel([late])

    def interrupt(record):
        raise KeyboardInterrupt

    out = tmp_path / "out"
    with pytest.raises(KeyboardInterrupt):
        run_benchmark(make_tasks(tmp_path / "tasks", 2), "m", out_dir=out, jobs=2, make_model=make, progress=interrupt)
    before = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    answer.set()
    threads[0].join(30)
    assert not threads[0].is_alive()
    assert {p: p.read_bytes() for p in out.rglob("*") if p.is_file()} == before
