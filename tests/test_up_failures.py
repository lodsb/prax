"""``prax up`` when things go wrong: the supervisor ended by the operating
system, a command that cannot start, backoff and its reset, a role that
waits in vain, a stale pid file, a child that will not stop."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest
from test_up import CHILD, PY, child, runs_of, wait_for

from prax.host import up


def pids_of(mark: Path) -> list[int]:
    return [int(x) for x in mark.read_text().split()] if mark.exists() else []


def test_the_supervisor_ended_by_the_os_takes_its_children_with_it(
    data_dir: Path, tmp_path: Path
) -> None:
    """Windows: a hard TerminateProcess on the supervisor closes its job
    object, which ends the children. Elsewhere: SIGTERM, and the
    supervisor stops them in order before it goes."""
    data_dir.mkdir(parents=True, exist_ok=True)
    mark, argv = child(tmp_path, "kid", 120)
    script = tmp_path / "sup.py"
    script.write_text(
        textwrap.dedent(
            f"""
            from pathlib import Path
            from prax.host import up
            up.Supervisor(
                [up.Role("kid", {argv!r})], data_dir=Path({str(data_dir)!r}), tick=0.05
            ).run()
            """
        ),
        encoding="utf-8",
    )
    env = dict(os.environ, PRAX_DATA_DIR=str(data_dir))
    sup = subprocess.Popen([PY, str(script)], env=env, **up._spawn_kwargs())
    try:
        wait_for(lambda: runs_of(mark) == 1)
        kid = pids_of(mark)[0]
        assert up._alive(kid)
        if sys.platform == "win32":
            sup.kill()  # no signal, no handler: the job object is what is left
        else:
            sup.send_signal(signal.SIGTERM)
        sup.wait(timeout=20)
        wait_for(lambda: not up._alive(kid), seconds=15)
    finally:
        if sup.poll() is None:
            sup.kill()
        for pid in pids_of(mark):
            if up._alive(pid):
                subprocess.run(
                    ["taskkill", "/F", "/PID", str(pid)]
                    if sys.platform == "win32"
                    else ["kill", "-9", str(pid)],
                    check=False,
                    capture_output=True,
                )
    if sys.platform != "win32":  # an orderly stop leaves nothing behind
        assert not (up.run_dir(data_dir) / up.PIDFILE).exists()


def test_backoff_grows_resets_after_a_stable_run_and_never_blocks_stop(
    data_dir: Path, tmp_path: Path
) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    mark_q, argv_q = child(tmp_path, "quick", 0.05, 1)  # dies at once, every time
    mark_s, argv_s = child(tmp_path, "steady", 0.6, 1)  # lives past `stable`
    said: list[str] = []
    sup = up.Supervisor(
        [up.Role("quick", argv_q), up.Role("steady", argv_s)],
        data_dir=data_dir,
        say=said.append,
        tick=0.05,
        backoff=(0.2, 0.5, 30),
        stable=0.4,
    )
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    wait_for(lambda: runs_of(mark_q) == 3 and runs_of(mark_s) >= 2, seconds=30)

    def delays(name: str) -> list[str]:
        return [
            line.rsplit("restart in ", 1)[1].split(" s")[0]
            for line in said
            if f" {name}: " in line and "restart in" in line
        ]

    wait_for(lambda: len(delays("quick")) >= 3)
    assert delays("quick")[:3] == ["0.2", "0.5", "30"]  # one failure after another
    assert set(delays("steady")) == {
        "0.2"
    }  # each death after a stable run: the first step
    # quick is now waiting 30 s; stop must not wait with it
    began = time.monotonic()
    assert up.stop(data_dir, wait=20)
    thread.join(timeout=10)
    assert time.monotonic() - began < 5
    assert runs_of(mark_q) == 3


def test_a_command_that_cannot_start_does_not_take_the_supervisor_down(
    data_dir: Path, tmp_path: Path
) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    mark, argv = child(tmp_path, "fine", 60)
    said: list[str] = []
    sup = up.Supervisor(
        [up.Role("ghost", [str(tmp_path / "nope.exe")]), up.Role("fine", argv)],
        data_dir=data_dir,
        say=said.append,
        tick=0.05,
        backoff=(0.2, 0.2),
    )
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    wait_for(lambda: runs_of(mark) == 1)
    wait_for(lambda: any("ghost: cannot start" in line for line in said))
    wait_for(lambda: any("ghost: did not start; restart in" in line for line in said))
    assert sup.state["ghost"]["state"] == "down"
    assert sup.state["fine"]["state"] == "up"
    assert up.stop(data_dir, wait=20)
    thread.join(timeout=10)


def test_a_role_whose_patience_runs_out_starts_anyway(
    data_dir: Path, tmp_path: Path
) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    _, argv_l = child(tmp_path, "late", 60)
    mark_a, argv_a = child(tmp_path, "after", 60)
    said: list[str] = []
    sup = up.Supervisor(
        [
            up.Role("late", argv_l, health="http://127.0.0.1:9/health"),  # never
            up.Role("after", argv_a, after="late", patience=0.4),
        ],
        data_dir=data_dir,
        say=said.append,
        tick=0.05,
    )
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    wait_for(lambda: runs_of(mark_a) == 1)
    assert any("after: waiting for late" in line for line in said)
    assert any(
        "after: starting without waiting longer for late" in line for line in said
    )
    assert sup.state["late"]["state"] == "starting"
    assert up.stop(data_dir, wait=20)
    thread.join(timeout=10)


def test_a_stale_pid_file_is_cleared(data_dir: Path) -> None:
    """A supervisor that was killed leaves its pid file; the next `prax up`
    must not believe it."""
    run = up.run_dir(data_dir)
    run.mkdir(parents=True)
    dead = subprocess.Popen([PY, "-c", "pass"])
    dead.wait()
    (run / up.PIDFILE).write_text(f"{dead.pid} 2026-09-16T00:00:00\n")
    assert up.running_pid(data_dir) is None
    assert not (run / up.PIDFILE).exists()
    (run / up.PIDFILE).write_text("not a pid\n")
    assert up.running_pid(data_dir) is None
    assert up.status(data_dir) is None
    assert up.stop(data_dir) is True  # nothing to stop
    assert up.restart(data_dir, "door") is False


def test_no_command_is_lost_however_close_together_they_come(
    data_dir: Path, tmp_path: Path
) -> None:
    """The commands are a queue of files, each renamed into place whole:
    a burst of them against a supervisor ticking as fast as it can all
    arrive, in order. (One file appended to lost commands on the CI
    runners: a line appended between the supervisor's read and its
    unlink, or the file created empty an instant before a tick read
    it — `--restart b` right after `--restart a` never happened, and a
    `--stop` sat unanswered for the whole wait.)"""
    data_dir.mkdir(parents=True, exist_ok=True)
    mark, argv = child(tmp_path, "a", 60)
    said: list[str] = []
    sup = up.Supervisor(
        [up.Role("a", argv)], data_dir=data_dir, say=said.append, tick=0.001
    )
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    wait_for(lambda: runs_of(mark) == 1)
    n = 200
    for i in range(n):
        up.command(data_dir, {"cmd": "start", "name": f"nope-{i:03d}"})
    wait_for(lambda: sum("no role named nope-" in line for line in said) == n)
    heard = [line.split("nope-")[1] for line in said if "no role named nope-" in line]
    assert heard == [f"{i:03d}" for i in range(n)]  # every one, in order
    assert up.stop(data_dir, wait=20)
    thread.join(timeout=10)
    assert not any((up.run_dir(data_dir) / up.COMMANDS).iterdir())


def test_restart_all_and_an_unknown_name(data_dir: Path, tmp_path: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    mark_a, argv_a = child(tmp_path, "a", 60)
    mark_b, argv_b = child(tmp_path, "b", 60)
    said: list[str] = []
    sup = up.Supervisor(
        [up.Role("a", argv_a), up.Role("b", argv_b)],
        data_dir=data_dir,
        say=said.append,
        tick=0.05,
    )
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    wait_for(lambda: runs_of(mark_a) == 1 and runs_of(mark_b) == 1)
    # two commands within one tick both arrive: the file is a queue
    assert up.restart(data_dir, "a") and up.restart(data_dir, "b")
    wait_for(lambda: runs_of(mark_a) == 2 and runs_of(mark_b) == 2)
    assert up.restart(data_dir, "all")
    wait_for(lambda: runs_of(mark_a) == 3 and runs_of(mark_b) == 3)
    assert all(
        "asked to restart; restart in 0 s" in line
        for line in said
        if "restart in" in line
    )
    assert up.restart(data_dir, "nope")
    wait_for(lambda: any("no role named nope" in line for line in said))
    assert runs_of(mark_a) == 3  # nothing else was touched
    assert up.stop(data_dir, wait=20)
    thread.join(timeout=10)


@pytest.mark.skipif(sys.platform == "win32", reason="terminate is already kill there")
def test_a_child_that_ignores_sigterm_is_killed_after_the_grace(
    data_dir: Path, tmp_path: Path
) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    script = tmp_path / "stubborn.py"
    script.write_text(
        "import signal\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n" + CHILD,
        encoding="utf-8",
    )
    mark = tmp_path / "stubborn.ran"
    said: list[str] = []
    sup = up.Supervisor(
        [up.Role("stubborn", [PY, str(script), str(mark), "60", "0"])],
        data_dir=data_dir,
        say=said.append,
        tick=0.05,
        grace=0.5,
    )
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    wait_for(lambda: runs_of(mark) == 1)
    pid = pids_of(mark)[0]
    assert up.stop(data_dir, wait=20)
    thread.join(timeout=10)
    assert any("stubborn: still running after 0.5 s, killed" in line for line in said)
    assert not up._alive(pid)


def test_one_role_can_be_stopped_and_started_while_the_rest_run(
    data_dir: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`prax up --stop llama-server` frees the card without touching the
    door; `--start` brings it back; a stopped role in its backoff wait
    stays stopped; a restart of a stopped role starts it."""
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "prax.yaml").write_text("run: {door: {port: 8009}}\n")
    mark_s, argv_s = child(tmp_path, "server", 60)
    mark_d, argv_d = child(tmp_path, "door", 60)
    mark_f, argv_f = child(tmp_path, "flaky", 0.05, 1)
    said: list[str] = []
    sup = up.Supervisor(
        [up.Role("server", argv_s), up.Role("door", argv_d), up.Role("flaky", argv_f)],
        data_dir=data_dir,
        say=said.append,
        tick=0.05,
        backoff=(0.3, 0.3),
    )
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    wait_for(lambda: runs_of(mark_s) == 1 and runs_of(mark_d) == 1)
    server = pids_of(mark_s)[0]
    from prax_cli import main as cli

    assert cli.main(["up", "--stop", "server"]) == 0
    assert "server stopped" in capsys.readouterr().out
    assert sup.state["server"]["state"] == "paused"
    assert not up._alive(server)
    assert sup.state["door"]["state"] == "up" and runs_of(mark_d) == 1
    time.sleep(0.5)
    assert runs_of(mark_s) == 1  # not restarted while paused
    # a role that keeps dying can be stopped in its backoff wait
    assert up.stop(data_dir, name="flaky", wait=10)
    before = runs_of(mark_f)
    time.sleep(0.8)
    assert runs_of(mark_f) == before
    # and started again
    assert cli.main(["up", "--start", "server"]) == 0
    assert "server started" in capsys.readouterr().out
    wait_for(lambda: runs_of(mark_s) == 2)
    assert pids_of(mark_s)[1] != server
    # a restart of a stopped role starts it
    assert up.restart(data_dir, "flaky")
    wait_for(lambda: runs_of(mark_f) > before)
    # unknown names are refused, not obeyed
    assert cli.main(["up", "--stop", "nope"]) == 1
    assert cli.main(["up", "--start", "nope"]) == 1
    assert up.stop(data_dir, wait=20)
    thread.join(timeout=10)


def test_stopping_a_role_ends_what_it_started_too(
    data_dir: Path, tmp_path: Path
) -> None:
    """marker's server starts a llama-server of its own and cannot stop it
    on Windows; ending the role must end the whole tree — the job object
    there, the session elsewhere."""
    data_dir.mkdir(parents=True, exist_ok=True)
    script = tmp_path / "parent.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import subprocess, sys, time
            nap = "import time; time.sleep(120)"
            kid = subprocess.Popen([sys.executable, "-c", nap])
            open({str(tmp_path / "tree.ran")!r}, "a").write(f"{{kid.pid}}\\n")
            time.sleep(120)
            """
        ),
        encoding="utf-8",
    )
    mark = tmp_path / "tree.ran"
    sup = up.Supervisor(
        [up.Role("tree", [PY, str(script)])], data_dir=data_dir, tick=0.05
    )
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    wait_for(lambda: mark.exists() and mark.read_text().strip())
    grandchild = int(mark.read_text().split()[0])
    parent = sup.procs["tree"].pid
    assert up._alive(parent) and up._alive(grandchild)
    assert up.stop(data_dir, name="tree", wait=20)
    wait_for(lambda: not up._alive(parent) and not up._alive(grandchild), seconds=15)
    assert up.stop(data_dir, wait=20)
    thread.join(timeout=10)


def test_a_held_swap_stays_until_unswap(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--swap ROLE --hold`` asks for the card until ``--unswap``
    (``back_when: never``): a person who swaps a model on to use it outside
    the door (a bench, a chat with the server) saw it given back ninety
    seconds later, the door knowing of no work for it (2026-12-02)."""
    from prax_cli import main as cli

    from prax.host import up

    asked: list[tuple[str, str]] = []

    def swap(data_dir: Path, to: str, *, back_when: str = "idle") -> bool:
        asked.append((to, back_when))
        return True

    monkeypatch.setattr(up, "swap", swap)
    assert cli.main(["up", "--swap", "marker"]) == 0
    assert "goes back when nothing waits" in capsys.readouterr().out
    assert cli.main(["up", "--swap", "marker", "--hold"]) == 0
    assert "until prax up --unswap" in capsys.readouterr().out
    assert asked == [("marker", "idle"), ("marker", "never")]


@pytest.mark.skipif(sys.platform == "win32", reason="/proc")
def test_role_threads_share_one_scan_of_proc(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each running role took its process tree with a scan of all of /proc
    of its own (review of 2026-12-05, H5): one scan a supervisor tick does."""
    from prax.host import process

    scans: list[str] = []
    real = os.listdir

    def counted(path: str) -> list[str]:
        if path == "/proc":
            scans.append(path)
        return real(path)

    monkeypatch.setattr(process, "_table", None)
    monkeypatch.setattr(process.os, "listdir", counted)
    child = subprocess.Popen(["sleep", "5"])
    try:
        for _ in range(3):  # three roles' threads in one tick
            tree = process.descendants(os.getpid(), max_age=5.0)
        assert child.pid in tree
        assert len(scans) == 1
        process.descendants(os.getpid())  # max_age 0: a fresh scan
        assert len(scans) == 2
    finally:
        child.kill()
        child.wait()


def test_a_role_stopped_while_it_waits_for_another_does_not_start(
    data_dir: Path, tmp_path: Path
) -> None:
    """A swap stopped marker while it waited for its OCR server; when its
    patience ended it started all the same, down in the supervisor's books
    and up on the card, and no later swap ended it (2026-12-26: its helpers
    kept Strata off the card for an hour the next morning)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    _, argv_a = child(tmp_path, "first", 60)
    mark_b, argv_b = child(tmp_path, "second", 60)
    first = up.Role("first", argv_a, on_demand=True)  # never up
    second = up.Role("second", argv_b, after="first", patience=0.6)
    said: list[str] = []
    sup = up.Supervisor([first, second], data_dir=data_dir, say=said.append, tick=0.05)
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: any("second: waiting for first" in line for line in said))
        sup._pause("second")
        wait_for(lambda: sup.state["second"]["state"] == "paused")
        time.sleep(0.8)  # past its patience
        assert runs_of(mark_b) == 0 and sup.state["second"]["state"] == "paused"
        sup._wake("second")  # and it starts when it is let
        wait_for(lambda: runs_of(mark_b) >= 1)
    finally:
        up.stop(data_dir, wait=20)
        thread.join(timeout=10)
