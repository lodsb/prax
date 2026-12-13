"""A card role under the card's broker (plan item AY 3, ``prax.host.lease``):
with ``host.broker`` its server starts through ``gpu run``, waits while the
card has no room, says so, and its lease ends with it. The live test needs
gpulease's ``gpu`` on the host (github.com/lodsb/gpulease) and is skipped
without it; prax imports nothing of it."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from test_up import _read_status, child, runs_of, wait_for

from prax import config
from prax.host import lease, up


def _leases() -> list[dict[str, Any]]:
    gpu = lease.command()
    assert gpu is not None
    out = subprocess.run(
        [*gpu, "status", "--json"], capture_output=True, text=True, check=True
    ).stdout
    leases: list[dict[str, Any]] = json.loads(out)["leases"]
    return leases


@pytest.fixture()
def broker_host(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """host.broker on, a lease table of the test's own and a card whose
    memory the file ``card`` says (total, used)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / config.CONFIG_NAME).write_text(
        "host: {broker: true}\n", encoding="utf-8"
    )
    card = tmp_path / "card"
    card.write_text("24000, 0")
    smi = tmp_path / "smi.py"
    smi.write_text(f"print(open({str(card)!r}).read())")
    monkeypatch.setenv("GPULEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.setenv("GPULEASE_SMI", f"{sys.executable} {smi}")
    return card


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="gpu run: Linux")
@pytest.mark.skipif(not lease.available(), reason="no gpu command on this host")
def test_a_card_role_starts_under_a_lease_and_waits_for_room(
    broker_host: Path, data_dir: Path, tmp_path: Path
) -> None:
    broker_host.write_text("24000, 22000")  # something else holds the card
    mark, argv = child(tmp_path, "server", 60)
    role = up.Role(
        "llama-server",
        argv,
        health="http://127.0.0.1:9/health",  # never ready: it only has to wait
        group="card",
        needs_vram_mb=4000,
    )
    said: list[str] = []
    sup = up.Supervisor([role], data_dir=data_dir, say=said.append, tick=0.05)
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: _read_status(data_dir)["roles"]["llama-server"].get("waits"))
        assert runs_of(mark) == 0
        assert any("waits for the card" in line for line in said)
        [held] = _leases()
        assert held["name"] == "prax llama-server" and held["vram_mb"] == 4000
        assert held["preemptable"] and not held["held"]
        broker_host.write_text("24000, 0")  # the other job ended
        wait_for(lambda: runs_of(mark) == 1)
        wait_for(
            lambda: not _read_status(data_dir)["roles"]["llama-server"].get("waits")
        )
        assert [x["held"] for x in _leases()] == [True]
    finally:
        assert up.stop(data_dir, wait=20)
        thread.join(timeout=10)
    wait_for(lambda: not _leases())  # the lease ended with the server
    pid = int(mark.read_text().split()[0])
    wait_for(lambda: not Path(f"/proc/{pid}").exists())  # and the server too


def test_only_a_card_role_that_says_its_memory_takes_a_lease(
    broker_host: Path, data_dir: Path
) -> None:
    (data_dir / config.CONFIG_NAME).write_text(
        "host: {broker: true, broker_command: ~/bin/gpu --x}\n", encoding="utf-8"
    )
    plain = up.Role("door", ["serve"])
    assert lease.argv(plain) is None
    assert lease.argv(up.Role("marker", ["m"], group="card")) is None
    got = lease.argv(up.Role("ocr", ["o", "--x"], group="card", needs_vram_mb=900))
    assert got is not None
    assert got[:3] == [str(Path.home() / "bin" / "gpu"), "--x", "run"]
    assert got[-3:] == ["--", "o", "--x"]
    assert got[got.index("--priority") + 1] == "batch"
    assert got[got.index("--signal") + 1] == "TERM"


def test_without_gpulease_the_roles_start_as_before_and_it_is_said_once(
    broker_host: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lease, "available", lambda: False)
    said: list[str] = []
    sup = up.Supervisor([], data_dir=data_dir, say=said.append)
    role = up.Role("ocr", ["o"], group="card", needs_vram_mb=900)
    assert sup._leased_argv(role) is None
    assert sup._leased_argv(role) is None
    assert sum("no gpu command" in line for line in said) == 1


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="gpu run: Linux")
@pytest.mark.skipif(not lease.available(), reason="no gpu command on this host")
def test_a_long_wait_beside_memory_no_lease_holds_is_said(
    broker_host: Path,
    data_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Marker's orphans held 1.8 GB and Strata's lease waited 22 hours with
    one line said (2026-12-03): past BLOCKED_SECONDS the role says whose
    memory it waits on."""
    broker_host.write_text("24000, 22000")
    apps = tmp_path / "apps.py"
    apps.write_text("print('1, 22000')")  # init: no lease is above it
    monkeypatch.setenv("GPULEASE_SMI_APPS", f"{sys.executable} {apps}")
    monkeypatch.setattr(up, "BLOCKED_SECONDS", 0.0)
    monkeypatch.setattr(up, "LEASE_SECONDS", 0.1)
    _mark, argv = child(tmp_path, "server", 60)
    role = up.Role(
        "llama-server",
        argv,
        health="http://127.0.0.1:9/health",
        group="card",
        needs_vram_mb=4000,
    )
    said: list[str] = []
    sup = up.Supervisor([role], data_dir=data_dir, say=said.append, tick=0.05)
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: any("no lease holds: pid 1 (22000 MiB)" in x for x in said))
        waits = _read_status(data_dir)["roles"]["llama-server"]["waits"]
        assert waits == "the card, held without a lease by pid 1 (22000 MiB)"
    finally:
        assert up.stop(data_dir, wait=20)
        thread.join(timeout=10)


def test_a_lease_is_raised_while_an_ask_waits_on_its_server(
    broker_host: Path, data_dir: Path
) -> None:
    """``interactive`` while an ask waits on the server or holds it, the
    host's priority otherwise, and never lowered below it."""
    assert lease.priority_for(False) == "batch"
    assert lease.priority_for(True) == "interactive"
    (data_dir / config.CONFIG_NAME).write_text(
        "host: {broker: true, broker_priority: person}\n", encoding="utf-8"
    )
    assert lease.priority_for(True) == "person"


def test_the_door_names_the_roles_an_ask_waits_on_or_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from prax import work

    monkeypatch.setattr(work, "role_of_step", lambda step: f"server-{step}")
    monkeypatch.setattr(work, "_wanted", {})
    monkeypatch.setattr(work, "_asks", {})
    assert work.asking_roles() == []
    work.want("ask@big", [1])
    work.want("titles", [2])  # a step's wait is not an ask's
    assert work.asking_roles() == ["server-ask@big"]
    monkeypatch.setattr(work, "_wanted", {})
    with work.asking():
        assert work.asking_roles() == ["server-ask"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="gpu run: Linux")
@pytest.mark.skipif(not lease.available(), reason="no gpu command on this host")
def test_prax_up_raises_a_role_s_lease_while_an_ask_waits_on_it(
    broker_host: Path,
    data_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gpu = lease.command()
    assert gpu is not None
    has = subprocess.run([*gpu, "priority", "--help"], check=False, capture_output=True)
    if has.returncode != 0:
        pytest.skip("gpulease before 0.3: no gpu priority")
    monkeypatch.setattr(up, "LEASE_SECONDS", 0.1)
    _mark, argv = child(tmp_path, "server", 60)
    role = up.Role(
        "llama-server",
        argv,
        health="http://127.0.0.1:9/health",
        group="card",
        needs_vram_mb=4000,
    )
    said: list[str] = []
    sup = up.Supervisor([role], data_dir=data_dir, say=said.append, tick=0.05)
    sup._ask_demand = lambda: None  # type: ignore[method-assign]
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: [x["priority"] for x in _leases()] == ["batch"])
        sup.asking = {"llama-server"}
        wait_for(lambda: [x["priority"] for x in _leases()] == ["interactive"])
        assert any("lease at interactive" in line for line in said)
        sup.asking = set()
        wait_for(lambda: [x["priority"] for x in _leases()] == ["batch"])
        assert any("lease at batch (no ask)" in line for line in said)
    finally:
        assert up.stop(data_dir, wait=20)
        thread.join(timeout=10)


def test_a_recording_read_on_the_card_runs_under_a_lease(
    broker_host: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker's transcription child holds the card for minutes: under
    ``gpu run`` on the card, so no job elsewhere starts into its memory;
    plain on the CPU, and without the broker."""
    from prax.ml import speech

    ran: list[list[str]] = []

    def run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"[{}]", b"")

    monkeypatch.setattr(speech.subprocess, "run", run)
    monkeypatch.setattr(lease, "command", lambda: ["gpu"])
    speech.read_files([Path("a.wav")], "cuda")
    speech.read_files([Path("a.wav")], "cpu")
    (data_dir / config.CONFIG_NAME).write_text("host: {}\n", encoding="utf-8")
    speech.read_files([Path("a.wav")], "cuda")
    leased, cpu, plain = ran
    assert leased[:2] == ["gpu", "run"]
    assert leased[leased.index("--vram") + 1] == str(speech.NEED_MB)
    assert leased[leased.index("--timeout") + 1] == f"{speech.LEASE_WAIT_S}s"
    assert "--preemptable" not in leased
    assert leased[leased.index("--") + 1 :] == plain
    assert cpu[0] != "gpu" and plain[0] != "gpu"


def test_whether_a_lease_waits_is_read_from_gpu_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said: dict[str, Any] = {}
    monkeypatch.setattr(lease, "_status", lambda: said.get("status"))
    assert not lease.queued()  # gpu status does not answer
    said["status"] = {"leases": [{"pid": 1, "held": True}]}
    assert not lease.queued()
    said["status"] = {"leases": [{"pid": 1, "held": True}, {"pid": 2, "held": False}]}
    assert lease.queued()
    said["status"] = {"leases": "garbled"}
    assert not lease.queued()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="gpu run: Linux")
@pytest.mark.skipif(not lease.available(), reason="no gpu command on this host")
def test_a_card_that_does_not_answer_is_said_once_and_tried_slowly(
    broker_host: Path,
    data_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """nvidia-smi failing (a driver upgraded under the loaded module,
    2026-12-04): gpu run exits 75 at once, and the role said 182 restarts
    in 17 hours and never why."""
    smi = tmp_path / "broken.py"
    smi.write_text("import sys; sys.exit(18)")
    monkeypatch.setenv("GPULEASE_SMI", f"{sys.executable} {smi}")
    monkeypatch.setattr(up, "CARD_SECONDS", 1.0)
    mark, argv = child(tmp_path, "server", 60)
    role = up.Role(
        "llama-server",
        argv,
        health="http://127.0.0.1:9/health",
        group="card",
        needs_vram_mb=4000,
    )
    said: list[str] = []
    sup = up.Supervisor(
        [role], data_dir=data_dir, say=said.append, tick=0.05, backoff=(0,)
    )
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: sum("exited with 75" in x for x in said) >= 3)
        assert sum("the card does not answer" in x for x in said) == 1
        assert all("restart in 1 s" in x for x in said if "exited with 75" in x)
        waits = _read_status(data_dir)["roles"]["llama-server"].get("waits") or ""
        assert "nvidia-smi does not answer" in waits
        assert runs_of(mark) == 0
    finally:
        assert up.stop(data_dir, wait=20)
        thread.join(timeout=10)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="gpu run: Linux")
@pytest.mark.skipif(not lease.available(), reason="no gpu command on this host")
def test_a_role_that_answers_soon_after_its_grant_no_longer_waits(
    broker_host: Path,
    data_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wait is said from gpu status every LEASE_SECONDS; a server that
    answers between two looks is up, and its status says no wait (the
    review of 2026-12-05)."""
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Health(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args: Any) -> None:
            pass

    broker_host.write_text("24000, 22000")
    # looked at often until the wait is seen: gpu run may not have its
    # lease yet at the first look (it passed by luck while the real card
    # was full, 2026-12-05)
    monkeypatch.setattr(up, "LEASE_SECONDS", 0.2)
    srv = HTTPServer(("127.0.0.1", 0), Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    mark, argv = child(tmp_path, "server", 60)
    role = up.Role(
        "llama-server",
        argv,
        health=f"http://127.0.0.1:{srv.server_port}/health",
        group="card",
        needs_vram_mb=4000,
    )
    real = up.healthy
    monkeypatch.setattr(up, "healthy", lambda url: runs_of(mark) > 0 and real(url))
    sup = up.Supervisor([role], data_dir=data_dir, say=lambda _l: None, tick=0.05)
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    try:
        status = lambda: _read_status(data_dir)["roles"]["llama-server"]
        wait_for(lambda: status().get("waits"))
        # no look after the grant: the next is 30 s off once this one is due
        monkeypatch.setattr(up, "LEASE_SECONDS", 30.0)
        time.sleep(0.5)
        broker_host.write_text("24000, 0")
        wait_for(lambda: status()["state"] == "up", seconds=40)
        assert status().get("waits") is None
    finally:
        up.stop(data_dir, wait=20)
        thread.join(timeout=10)
        srv.shutdown()


def test_a_prax_yaml_broken_mid_run_leaves_a_leased_role_running(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prax.yaml that stops reading while a card role runs under its
    lease keeps the lease's last settings: the keeper reads its priority
    every few seconds, and a fault there ended a healthy server (the
    review of 2026-12-13)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    yaml_file = data_dir / config.CONFIG_NAME
    yaml_file.write_text("host: {broker_priority: batch}\n", encoding="utf-8")
    mark, argv = child(tmp_path, "server", 60)
    monkeypatch.setattr(up.Supervisor, "_leased_argv", lambda self, role: list(argv))
    monkeypatch.setattr(lease, "waiting", lambda pid: (False, []))
    asked: list[str] = []
    monkeypatch.setattr(lease, "set_priority", lambda pid, n: asked.append(n) or True)
    monkeypatch.setattr(up, "LEASE_SECONDS", 0.05)
    said: list[str] = []
    sup = up.Supervisor(
        [up.Role("llama-server", argv)], data_dir=data_dir, say=said.append, tick=0.05
    )
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: runs_of(mark) == 1)
        proc = sup.procs["llama-server"]
        for broken in ("music: {homr: x}\n", "host: {broker_priority: [\n"):
            yaml_file.write_text(broken, encoding="utf-8")
            sup.asking.add("llama-server")  # its priority is read again
            wait_for(lambda: "interactive" in asked)
            asked.clear()
            sup.asking.discard("llama-server")
            time.sleep(0.3)
            assert proc.poll() is None and runs_of(mark) == 1
        assert not [line for line in said if "keeper failed" in line]
    finally:
        assert up.stop(data_dir, wait=20)
        thread.join(timeout=10)
