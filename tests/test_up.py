"""``prax up``: the process model from prax.yaml, the supervisor, the
detached start. The children here are small Python scripts, so the same
tests run on Windows, Linux and macOS."""

from __future__ import annotations

import json
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from prax_cli import main as cli

from prax import config, models
from prax.host import up

PY = sys.executable


def _status(data_dir: Path) -> dict[str, Any] | None:
    """The supervisor's status file, or None while it is being replaced: on
    Windows an open during the replace is refused (CI, 2026-10-28), and the
    door's own reader tries again the same way (``process.status``)."""
    try:
        got: dict[str, Any] = json.loads(
            (up.run_dir(data_dir) / up.STATUS).read_text(encoding="utf-8")
        )
        return got
    except (OSError, ValueError):
        return None


def _read_status(data_dir: Path) -> dict[str, Any]:
    """The status file, waited for through a replace."""
    deadline = time.monotonic() + 20.0
    while (got := _status(data_dir)) is None:
        if time.monotonic() > deadline:
            raise AssertionError("no status file in time")
        time.sleep(0.02)
    return got


def wait_for(check: Any, *, seconds: float = 20.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.05)
    raise AssertionError("did not happen in time")


# ---------------------------------------------------------------- roles


@pytest.fixture()
def gpu_host(data_dir: Path, tmp_path: Path) -> Path:
    """A prax.yaml with a served model, whose file and binary exist."""
    data_dir.mkdir(parents=True, exist_ok=True)
    gguf = tmp_path / "models" / "q.gguf"
    gguf.parent.mkdir()
    gguf.write_bytes(b"GGUF")
    (tmp_path / "models" / "mmproj.gguf").write_bytes(b"GGUF")
    binary = tmp_path / "llama-server.exe"
    binary.write_bytes(b"MZ")
    (data_dir / config.CONFIG_NAME).write_text(
        textwrap.dedent(
            f"""
            models:
              big:
                kind: openai
                base_url: http://127.0.0.1:8085/v1
                model: q4
                n_ctx: 16384
                serve:
                  path: {gguf.as_posix()}
                  slots: 2
                  mmproj: mmproj.gguf
                  cpu_moe: 2
                  ubatch: 256
                  image_max_tokens: 1024
            paths:
              llama_server: {binary.as_posix()}
            run:
              llama-server: {{model: big}}
              door: {{host: 0.0.0.0, port: 8005}}
              worker: {{interval: 7, nightly: "03:00", nightly_limit: 50}}
            """
        ),
        encoding="utf-8",
    )
    return data_dir


def test_the_roles_come_from_run_in_prax_yaml(gpu_host: Path, tmp_path: Path) -> None:
    roles = up.roles()
    assert [r.name for r in roles] == ["llama-server", "door", "worker"]
    server, door, worker = roles
    assert server.argv[0].endswith("llama-server.exe")
    assert server.health == "http://127.0.0.1:8085/health"
    assert "--ctx-size" in server.argv
    assert server.argv[server.argv.index("--ctx-size") + 1] == "32768"  # 2 × 16 K
    assert server.argv[server.argv.index("--mmproj") + 1].endswith("mmproj.gguf")
    assert "--n-cpu-moe" in server.argv and "--reasoning" in server.argv
    assert door.argv[1:4] == ["-m", "prax_cli.main", "serve"]
    assert "--port" in door.argv and door.argv[-1] == "8005"
    assert door.health == "http://127.0.0.1:8005/health"
    assert worker.after == "door"
    assert worker.env["PRAX_DOOR"] == "http://127.0.0.1:8005"
    assert "--nightly" in worker.argv and "03:00" in worker.argv
    assert worker.argv[worker.argv.index("--nightly-limit") + 1] == "50"


def test_a_worker_for_another_door_waits_for_nothing(data_dir: Path) -> None:
    roles = up.roles({"worker": {"door": "http://board:8000"}})
    assert roles[0].after is None
    assert roles[0].env["PRAX_DOOR"] == "http://board:8000"


def test_the_worker_role_spends_only_when_the_config_says(data_dir: Path) -> None:
    roles = up.roles({"door": {"port": 8000}, "worker": {"interval": 20}})
    worker_ = next(r for r in roles if r.name == "worker")
    assert "--spend" not in worker_.argv
    roles = up.roles({"door": {"port": 8000}, "worker": {"spend": True}})
    worker_ = next(r for r in roles if r.name == "worker")
    assert "--spend" in worker_.argv


def test_what_run_cannot_say(data_dir: Path) -> None:
    with pytest.raises(up.UpError, match="no run: section"):
        up.roles({})
    with pytest.raises(up.UpError, match="unknown role"):
        up.roles({"dooor": {}})
    with pytest.raises(up.UpError, match="unknown setting"):
        up.roles({"door": {"prot": 1}})
    with pytest.raises(up.UpError, match="which model"):
        up.roles({"llama-server": {}})


def test_a_served_model_needs_its_file_and_the_binary(gpu_host: Path) -> None:
    spec = models.spec("big")
    assert spec is not None
    missing = models.ModelSpec(
        name="x", kind="openai", base_url="http://127.0.0.1:1/v1", model="x"
    )
    with pytest.raises(up.UpError, match="nothing to serve"):
        up.llama_argv(missing)
    with pytest.raises(up.UpError, match="unknown serve setting"):
        up.llama_argv(
            models.ModelSpec(
                name="x",
                kind="openai",
                base_url="http://127.0.0.1:1/v1",
                model="x",
                serve=(("path", "a"), ("slot", 1)),
            )
        )
    argv = up.llama_argv(spec)
    assert argv[argv.index("--alias") + 1] == "q4"
    assert argv[argv.index("--port") + 1] == "8085"
    # llama.cpp's 8 GB prompt cache in RAM, bounded (docs/PLAN.md, AJ)
    assert argv[argv.index("--cache-ram") + 1] == str(up.CACHE_RAM_MB)
    capped = models.ModelSpec(
        name="c",
        kind="openai",
        base_url="http://127.0.0.1:8086/v1",
        model="c",
        serve=(("path", str(up.model_path(spec))), ("cache_ram_mb", 0)),
    )
    capped_argv = up.llama_argv(capped)
    assert capped_argv[capped_argv.index("--cache-ram") + 1] == "0"
    ranker = models.ModelSpec(
        name="r",
        kind="openai",
        base_url="http://127.0.0.1:8081/v1",
        model="bge",
        serve=(("path", str(up.model_path(spec))), ("reranker", True)),
    )
    ranked = up.llama_argv(ranker)
    assert "--reranking" in ranked and "--parallel" in ranked
    assert ranked[ranked.index("--cache-ram") + 1] == "0"
    with pytest.raises(up.UpError, match="not a reranker"):
        up.roles({"reranker": {"model": "big"}})


def test_a_server_beyond_loopback_asks_for_its_key(
    gpu_host: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Bound to a LAN address, llama-server gets --api-key from the model's
    api_key_env; without one the supervisor says so. On loopback, neither."""
    spec = models.spec("big")
    assert spec is not None
    lan = models.ModelSpec(
        **{
            **spec.__dict__,
            "base_url": "http://192.168.1.20:8085/v1",
            "api_key_env": "PRAX_TEST_LLAMA_KEY",
        }
    )
    monkeypatch.setenv("PRAX_TEST_LLAMA_KEY", "s3cret")
    argv = up.llama_argv(lan)
    assert argv[argv.index("--api-key") + 1] == "s3cret"
    assert argv[argv.index("--host") + 1] == "192.168.1.20"
    monkeypatch.delenv("PRAX_TEST_LLAMA_KEY")
    with caplog.at_level("WARNING", logger="prax.host.up"):
        argv = up.llama_argv(lan)
    assert "--api-key" not in argv and "without an api key" in caplog.text
    assert "--api-key" not in up.llama_argv(spec)  # loopback: nothing to ask
    # a key kept only in up.env, as a login entry needs it, reaches the server
    env_file = config.data_dir() / "up.env"
    env_file.write_text("PRAX_TEST_LLAMA_KEY=from-file\n", "utf-8")
    argv = up.llama_argv(lan)
    assert argv[argv.index("--api-key") + 1] == "from-file"


def test_the_serve_block_is_only_for_a_server(data_dir: Path) -> None:
    with pytest.raises(models.ConfigError, match="only an openai model"):
        models._spec_from(
            "c", {"kind": "claude", "model": "claude-x", "serve": {"slots": 1}}
        )


# ----------------------------------------------------------- supervisor

CHILD = textwrap.dedent(
    """
    import os, sys, time
    # a child that says it ran, then lives as long as it is told (seconds),
    # exiting with the code it is given
    mark, life, code = sys.argv[1], float(sys.argv[2]), int(sys.argv[3])
    with open(mark, "a") as f:
        f.write(f"{os.getpid()}\\n")
    print("alive", flush=True)  # something for the log
    time.sleep(life)
    sys.exit(code)
    """
)


def child(
    tmp_path: Path, name: str, life: float, code: int = 0
) -> tuple[Path, list[str]]:
    script = tmp_path / "child.py"
    if not script.exists():
        # written once per test: rewriting it while a child of an earlier
        # role is reading it is a sharing violation on Windows, which the
        # suite saw twice as a PermissionError out of pytest's own cleanup
        script.write_text(CHILD, encoding="utf-8")
    mark = tmp_path / f"{name}.ran"
    return mark, [PY, str(script), str(mark), str(life), str(code)]


def runs_of(mark: Path) -> int:
    return len(mark.read_text().split()) if mark.exists() else 0


def test_a_dying_process_is_restarted_with_backoff_and_all_stop_in_order(
    data_dir: Path, tmp_path: Path
) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    mark_a, argv_a = child(tmp_path, "a", 0.2, 3)  # dies at once, again and again
    mark_b, argv_b = child(tmp_path, "b", 60)  # lives
    roles = [up.Role("a", argv_a), up.Role("b", argv_b)]
    said: list[str] = []
    sup = up.Supervisor(
        roles, data_dir=data_dir, say=said.append, tick=0.05, backoff=(0, 0, 0)
    )
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    wait_for(lambda: runs_of(mark_a) >= 3)
    assert runs_of(mark_b) == 1
    status = _read_status(data_dir)
    assert status["roles"]["b"]["state"] == "up"
    assert status["roles"]["a"]["restarts"] >= 2
    assert status["roles"]["a"]["exit"] == 3
    assert up.running_pid(data_dir) == status["pid"]
    # the logs: one per role, rotated on every start, the supervisor's own
    assert (data_dir / "logs" / "a.log").exists()
    assert list((data_dir / "logs").glob("a.20*.log"))
    # stop through the command file, as `prax up --stop` does
    assert up.stop(data_dir, wait=20)
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert up.running_pid(data_dir) is None
    # stopped in reverse order: b, then a if it was alive at that moment
    stops = [line.split()[1].rstrip(":") for line in said if ": stopping" in line]
    assert stops in (["b", "a"], ["b"])
    assert any("a: exited with 3" in line for line in said)


def test_a_role_whose_keeper_fails_is_kept_again(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fault in a role's keeper is said and the role started again after
    ``KEEPER_RETRY``; it never leaves the role down for good. On 2026-12-13
    a supervisor older than prax.yaml refused the file in ``_start`` and
    the door's keeper died with it."""
    data_dir.mkdir(parents=True, exist_ok=True)
    mark, argv = child(tmp_path, "door", 60)
    faults = [config.ConfigError("prax.yaml: unknown section music")]

    def wanted() -> bool:
        if faults:
            raise faults.pop()
        return False

    monkeypatch.setattr(up.lease, "wanted", wanted)
    monkeypatch.setattr(up, "KEEPER_RETRY", 0.1)
    said: list[str] = []
    sup = up.Supervisor(
        [up.Role("door", argv)], data_dir=data_dir, say=said.append, tick=0.05
    )
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    wait_for(lambda: runs_of(mark) == 1)
    failed = [line for line in said if "its keeper failed" in line]
    assert len(failed) == 1
    assert "unknown section music" in failed[0] and "prax up --stop" in failed[0]
    wait_for(lambda: _read_status(data_dir)["roles"]["door"]["state"] == "up")
    assert up.stop(data_dir, wait=20)
    thread.join(timeout=10)
    assert not thread.is_alive()


def test_a_failed_keeper_shows_its_role_down_while_it_waits(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ending the child a failed keeper lost track of may itself raise; the
    role is shown down all the same until it is kept again (the review of
    2026-12-13)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    mark, argv = child(tmp_path, "door", 60)
    faults = [config.ConfigError("prax.yaml: unknown section music")]

    def wanted() -> bool:
        if faults:
            raise faults.pop()
        return False

    def end_running(self: up.Supervisor, name: str) -> None:
        raise OSError("no such process")

    monkeypatch.setattr(up.lease, "wanted", wanted)
    monkeypatch.setattr(up.Supervisor, "_end_running", end_running)
    monkeypatch.setattr(up, "KEEPER_RETRY", 30.0)
    said: list[str] = []
    sup = up.Supervisor(
        [up.Role("door", argv)], data_dir=data_dir, say=said.append, tick=0.05
    )
    sup._set("door", state="up", pid=12345)  # what it showed before the fault
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    wait_for(lambda: any("its keeper failed" in line for line in said))
    wait_for(lambda: _read_status(data_dir)["roles"]["door"]["state"] == "down")
    assert runs_of(mark) == 0
    assert up.stop(data_dir, wait=20)
    thread.join(timeout=10)
    assert not thread.is_alive()


def test_a_role_waits_for_the_one_before_it_to_answer(
    data_dir: Path, tmp_path: Path
) -> None:
    """The worker starts once the door answers /health; here a small server
    stands in for the door and answers 503 until told otherwise."""
    data_dir.mkdir(parents=True, exist_ok=True)
    ready = threading.Event()

    class Health(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200 if ready.is_set() else 503)
            self.end_headers()

        def log_message(self, *_: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    mark_d, argv_d = child(tmp_path, "door", 60)
    mark_w, argv_w = child(tmp_path, "worker", 60)
    roles = [
        up.Role("door", argv_d, health=f"http://127.0.0.1:{port}/health"),
        up.Role("worker", argv_w, after="door", patience=30),
    ]
    sup = up.Supervisor(roles, data_dir=data_dir, tick=0.05)
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    wait_for(lambda: runs_of(mark_d) == 1)
    time.sleep(0.5)
    assert runs_of(mark_w) == 0  # still waiting
    assert sup.state["door"]["state"] == "starting"
    ready.set()
    wait_for(lambda: runs_of(mark_w) == 1)
    assert sup.state["door"]["state"] == "up"
    # a restart on request comes at once, without backoff
    first = sup.procs["worker"].pid
    up.restart(data_dir, "worker")
    wait_for(lambda: runs_of(mark_w) == 2)
    assert sup.procs["worker"].pid != first
    up.stop(data_dir, wait=20)
    thread.join(timeout=10)
    server.shutdown()


def test_the_command_says_what_is_running(
    data_dir: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["up", "--status"]) == 1
    assert "not running" in capsys.readouterr().out
    assert cli.main(["up", "--stop"]) == 0  # nothing to stop is fine
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / config.CONFIG_NAME).write_text("run: {door: {port: 8006}}\n")
    mark, argv = child(tmp_path, "x", 60)
    sup = up.Supervisor([up.Role("door", argv)], data_dir=data_dir, tick=0.05)
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    wait_for(lambda: up.running_pid(data_dir) is not None)
    wait_for(lambda: runs_of(mark) == 1)
    assert cli.main(["up", "--status"]) == 0
    printed = capsys.readouterr().out
    assert "door" in printed and "up" in printed
    assert cli.main(["up"]) == 1  # a second one refuses
    assert "already running" in capsys.readouterr().err
    assert cli.main(["up", "--stop"]) == 0
    thread.join(timeout=10)
    assert "stopped" in capsys.readouterr().out


def test_bad_configuration_is_said_before_anything_starts(
    data_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / config.CONFIG_NAME).write_text("run: {llama-server: {model: nope}}\n")
    assert cli.main(["up"]) == 2
    assert "no model named 'nope'" in capsys.readouterr().err


def test_detached_start_survives_and_stops(
    data_dir: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A real ``prax up -d``: a process of its own, no console, found again
    by the pid file, stopped by the command."""
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / config.CONFIG_NAME).write_text(
        "run: {door: {host: 127.0.0.1, port: 8007}}\n"
    )
    assert cli.main(["up", "-d", "--data-dir", str(data_dir)]) == 0
    printed = capsys.readouterr().out
    assert "prax up started" in printed
    try:
        wait_for(lambda: up.status(data_dir) is not None, seconds=30)
        wait_for(
            lambda: (
                (up.status(data_dir) or {}).get("roles", {}).get("door", {}).get("pid")
            ),
            seconds=30,
        )
        snap = up.status(data_dir)
        assert snap and snap["roles"]["door"]["state"] in ("starting", "up")
        assert (data_dir / "logs" / "up.log").exists()
    finally:
        assert cli.main(["up", "--stop", "--data-dir", str(data_dir)]) == 0
    assert up.running_pid(data_dir) is None
    log = (data_dir / "logs" / "up.log").read_text(encoding="utf-8")
    assert "door: started" in log and "prax up: stopped" in log


# ----------------------------------------------------------- environment


def test_children_get_the_token_file_and_up_env(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("PRAX_TOKEN", raising=False)
    (data_dir / "door.token").write_text("s3cret\n")
    (data_dir / "up.env").write_text(
        '# the key\nANTHROPIC_API_KEY=sk-test\nQUOTED="a b"\n'
    )
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    env = up.environment(data_dir)
    assert env["PRAX_TOKEN"] == "s3cret"
    assert env["ANTHROPIC_API_KEY"] == "sk-test"
    assert env["QUOTED"] == "a b"
    assert env["PRAX_DATA_DIR"] == str(data_dir)
    assert env["PYTHONUNBUFFERED"] == "1"
    monkeypatch.setenv("PRAX_TOKEN", "fromenv")
    assert up.environment(data_dir)["PRAX_TOKEN"] == "fromenv"


def test_log_rotation_keeps_ten(data_dir: Path) -> None:
    logs = data_dir / "logs"
    logs.mkdir(parents=True)
    for i in range(13):
        current = up.rotate(logs, "door")
        current.write_text(f"run {i}\n")
        time.sleep(0.01)
    rotated = sorted(logs.glob("door.20*.log"))
    assert len(rotated) == up.KEEP_LOGS
    assert (logs / "door.log").read_text() == "run 12\n"


def _marker_venv(tmp_path: Path) -> Path:
    """A venv with a marker_server binary in it, as the role wants."""
    venv = tmp_path / "marker-venv"
    exe = venv / ("Scripts" if up.sys.platform == "win32" else "bin")
    exe.mkdir(parents=True, exist_ok=True)
    name = "marker_server.exe" if up.sys.platform == "win32" else "marker_server"
    (exe / name).write_bytes(b"MZ")
    return venv


def test_a_group_is_read_off_run(gpu_host: Path, tmp_path: Path) -> None:
    """``group``, ``needs_vram_mb`` and ``swap`` come off ``run:``; a
    served model needs what its file takes on the card; a bad ``swap``
    is refused."""
    roles = up.roles(
        {
            "llama-server": {"model": "big", "group": "card"},
            "marker": {
                "venv": str(_marker_venv(tmp_path)),
                "group": "card",
                "on_demand": True,
                "swap": "auto",
            },
            "door": {"port": 8000},
        }
    )
    by = {r.name: r for r in roles}
    assert by["llama-server"].group == "card" and by["marker"].group == "card"
    assert by["door"].group is None
    assert by["llama-server"].needs_vram_mb and by["llama-server"].needs_vram_mb > 0
    assert by["marker"].needs_vram_mb == up.MARKER_VRAM_MB
    assert by["marker"].swap == "auto" and by["llama-server"].swap == "ask"
    # on the CPU, marker wants nothing of the card
    cpu = up.roles(
        {"marker": {"venv": str(_marker_venv(tmp_path)), "ngl": 0, "group": "card"}}
    )
    assert cpu[0].needs_vram_mb is None
    with pytest.raises(up.UpError, match="swap: must be one of"):
        up.roles({"marker": {"venv": str(_marker_venv(tmp_path)), "swap": "sometimes"}})


def test_a_swap_hands_the_card_over_and_takes_it_back(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The holder stops, the borrower starts, and the group goes back
    when the door says nothing waits for the borrower."""
    data_dir.mkdir(parents=True, exist_ok=True)
    mark_a, argv_a = child(tmp_path, "holder", 60)
    mark_b, argv_b = child(tmp_path, "borrower", 60)
    holder = up.Role("llama-server", argv_a, group="card", needs_vram_mb=20000)
    borrower = up.Role(
        "marker", argv_b, group="card", needs_vram_mb=5000, on_demand=True
    )
    said: list[str] = []
    sup = up.Supervisor(
        [holder, borrower], data_dir=data_dir, say=said.append, tick=0.05
    )
    monkeypatch.setattr(up.hostinfo, "vram_free_mb", lambda: 100)  # they do not fit
    waiting = {"marker": 1}
    monkeypatch.setattr(
        up.Supervisor, "_ask_demand", lambda self: setattr(self, "demand", waiting)
    )
    monkeypatch.setattr(up, "GROUP_QUIET", 0.0)
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: runs_of(mark_a) >= 1)
        assert runs_of(mark_b) == 0  # on demand: not started with the rest
        # the group is in the status file before any swap: the Jobs view
        # has something to offer from the start
        before = _read_status(data_dir)
        assert before["groups"]["card"]["holder"] is None
        up.swap(data_dir, "marker")
        wait_for(lambda: runs_of(mark_b) >= 1)
        status = _read_status(data_dir)
        group = status["groups"]["card"]
        assert group["holder"] == "marker" and group["was_up"] == ["llama-server"]
        assert group["fits"] is False
        # the holder's own thread says so, a tick after its process ended
        wait_for(
            lambda: (
                _read_status(data_dir)["roles"]["llama-server"]["state"]
                in ("paused", "stopped", "down")
            )
        )
        # nothing waits any more: the card goes back on its own
        waiting.clear()
        wait_for(lambda: runs_of(mark_a) >= 2)
        status = _read_status(data_dir)
        card = status["groups"]["card"]  # still declared, nothing on loan
        assert card["holder"] is None and card["members"] == [
            "llama-server",
            "marker",
        ]
        assert card["needs_vram_mb"] == {"llama-server": 20000, "marker": 5000}
        assert any("gives it back" in line for line in said)
    finally:
        up.stop(data_dir, wait=20)
        thread.join(timeout=10)


def test_a_borrower_that_fits_runs_beside_the_holder(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A card with room for both is not a swap: nothing is stopped."""
    data_dir.mkdir(parents=True, exist_ok=True)
    mark_a, argv_a = child(tmp_path, "holder", 60)
    mark_b, argv_b = child(tmp_path, "borrower", 60)
    roles = [
        up.Role("llama-server", argv_a, group="card", needs_vram_mb=2000),
        up.Role("marker", argv_b, group="card", needs_vram_mb=5000, on_demand=True),
    ]
    sup = up.Supervisor(roles, data_dir=data_dir, say=lambda _line: None, tick=0.05)
    monkeypatch.setattr(up.hostinfo, "vram_free_mb", lambda: 40000)  # room for both
    monkeypatch.setattr(
        up.hostinfo, "memory", lambda: {"ram_free_mb": 64000, "commit_free_mb": 64000}
    )
    monkeypatch.setattr(up.Supervisor, "_ask_demand", lambda self: None)
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: runs_of(mark_a) >= 1)
        up.swap(data_dir, "marker", back_when="never")
        wait_for(lambda: runs_of(mark_b) >= 1)
        status = _read_status(data_dir)
        group = status["groups"]["card"]
        assert group["fits"] is True and group["was_up"] == ["llama-server"]
        assert status["roles"]["llama-server"]["state"] == "up"  # never stopped
        assert runs_of(mark_a) == 1  # and never restarted
        # each swap is a line to measure the card plan by (finding 20)
        lines = (up.run_dir(data_dir) / up.SWAPS).read_text().splitlines()
        swap = json.loads(lines[-1])
        assert (swap["kind"], swap["role"], swap["why"], swap["fits"]) == (
            "swap",
            "marker",
            "asked for",
            True,
        )
    finally:
        up.stop(data_dir, wait=20)
        thread.join(timeout=10)


def test_a_holder_still_loading_counts_against_the_room(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The card's free memory before a server has loaded is not room: a
    borrower is let in beside it only when both fit (2026-12-05)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    roles = [
        up.Role("llama-server", ["x"], group="card", needs_vram_mb=14900),
        up.Role("strata", ["y"], group="card", needs_vram_mb=23500, on_demand=True),
    ]
    sup = up.Supervisor(roles, data_dir=data_dir, say=lambda _line: None, tick=0.05)
    monkeypatch.setattr(up.hostinfo, "vram_free_mb", lambda: 24000)
    monkeypatch.setattr(up.hostinfo, "memory", lambda: {"ram_free_mb": 64000})
    sup.state["llama-server"]["state"] = "starting"
    assert not sup._fits(roles[1])
    sup.state["llama-server"]["state"] = "up"  # loaded: the free memory says it
    assert sup._fits(roles[1])


def test_a_holder_that_was_just_given_the_card_back_counts_too(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A swap asked for in the moment after a give-back: the holder is
    woken and has not started, so the card looks empty. The borrower was let
    in "beside" it and waited behind it (2026-12-27: a bench's marker, ten
    minutes)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    roles = [
        up.Role("q4", ["x"], group="card", needs_vram_mb=22500),
        up.Role("strata", ["y"], group="card", needs_vram_mb=23500, on_demand=True),
        up.Role("marker", ["z"], group="card", needs_vram_mb=20000, on_demand=True),
    ]
    sup = up.Supervisor(roles, data_dir=data_dir, say=lambda _line: None, tick=0.05)
    monkeypatch.setattr(up.hostinfo, "vram_free_mb", lambda: 24000)
    monkeypatch.setattr(up.hostinfo, "memory", lambda: {"ram_free_mb": 64000})
    sup._swap("strata", "never")
    sup.state["q4"]["state"] = "paused"
    sup._unswap("card", "asked for")
    sup._swap("marker", "never")
    assert sup.groups["card"]["fits"] is False
    assert "q4" in sup.paused and "marker" not in sup.paused
    # one that is down for quiet, or by a person's word, takes nothing
    sup._unswap("card", "asked for")
    sup._quieted("q4")
    assert sup._fits(roles[2])


def test_swap_says_when_a_role_has_no_group(data_dir: Path, tmp_path: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    _mark, argv = child(tmp_path, "lonely", 60)
    said: list[str] = []
    sup = up.Supervisor(
        [up.Role("door", argv)], data_dir=data_dir, say=said.append, tick=0.05
    )
    sup._swap("door")
    assert any("not a role of a group" in line for line in said)
    sup._swap("nobody")
    assert sum("not a role of a group" in line for line in said) == 2


def test_idle_and_trim_are_read_off_run(gpu_host: Path) -> None:
    """A model server may give the card back after ``idle_minutes`` (its
    /metrics says how quiet it is) and be trimmed once loaded."""
    roles = up.roles({"llama-server": {"model": "big", "idle_minutes": 30}})
    server = roles[0]
    assert server.idle_minutes == 30
    assert server.metrics == "http://127.0.0.1:8085/metrics"
    assert server.trim is (sys.platform == "win32")
    off = up.roles({"llama-server": {"model": "big", "trim": False}})[0]
    assert off.idle_minutes == 0 and off.trim is False
    with pytest.raises(up.UpError, match="unknown setting"):
        up.roles({"door": {"idle_minutes": 5}})


def test_a_server_that_is_not_llama_server_runs_its_own_command(
    data_dir: Path, tmp_path: Path
) -> None:
    """``serve.command`` (Strata): the line as given, the address from
    ``base_url``, the card from ``run:``; llama-server's settings refused."""
    data_dir.mkdir(parents=True, exist_ok=True)
    exe = tmp_path / "python"
    exe.write_bytes(b"")
    (data_dir / config.CONFIG_NAME).write_text(
        textwrap.dedent(
            f"""
            models:
              other:
                kind: openai
                base_url: http://127.0.0.1:8091/v1
                model: o
                serve:
                  command: [{exe.as_posix()}, server.py, --port, "{{port}}"]
              mixed:
                kind: openai
                base_url: http://127.0.0.1:8092/v1
                model: m
                serve: {{command: [{exe.as_posix()}], slots: 2}}
            run:
              llama-server-other: {{model: other, group: card, needs_vram_mb: 23000}}
            """
        ),
        encoding="utf-8",
    )
    models.reset()
    server = up.roles()[0]
    assert server.argv == [exe.as_posix(), "server.py", "--port", "8091"]
    assert server.health == "http://127.0.0.1:8091/health"
    assert server.needs_vram_mb == 23000 and server.group == "card"
    spec = models.spec("other")
    assert spec is not None and models.runtime(spec) is not None  # hashable
    mixed = models.spec("mixed")
    assert mixed is not None
    with pytest.raises(up.UpError, match="slots is llama-server's"):
        up.llama_argv(mixed)


def test_strata_s_json_metrics_say_how_busy_it_is(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Strata's /metrics is JSON: its requests so far, and a request read
    or written now counts as always moved, as llama.cpp's in flight does."""
    data_dir.mkdir(parents=True, exist_ok=True)
    body = {"text": ""}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            data = body["text"].encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        role = up.Role(
            "llama-server-strata",
            [PY],
            metrics=f"http://127.0.0.1:{server.server_port}/metrics",
        )
        sup = up.Supervisor([role], data_dir=data_dir, say=lambda _: None)
        body["text"] = json.dumps(
            {"totals": {"requests": 12}, "live": {"state": "idle"}}
        )
        assert sup._server_activity(role) == 12.0
        body["text"] = json.dumps(
            {"totals": {"requests": 12}, "live": {"state": "generating", "queued": 0}}
        )
        assert (sup._server_activity(role) or 0) > 1e11
        body["text"] = "llamacpp:n_decode_total 5\nllamacpp:requests_processing 0\n"
        assert sup._server_activity(role) == 5.0
    finally:
        server.shutdown()


def test_a_quiet_server_stops_and_comes_back_when_work_asks(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing done for ``idle_minutes``: the server is stopped and shown
    idle. The door saying work waits for it starts it again."""
    data_dir.mkdir(parents=True, exist_ok=True)
    mark, argv = child(tmp_path, "server", 60)
    server = up.Role(
        "llama-server",
        argv,
        health="http://127.0.0.1:1/health",
        metrics="http://127.0.0.1:1/metrics",
        idle_minutes=0.002,  # a tenth of a second
    )
    said: list[str] = []
    sup = up.Supervisor([server], data_dir=data_dir, say=said.append, tick=0.05)
    monkeypatch.setattr(up, "healthy", lambda url, timeout=3.0: True)
    monkeypatch.setattr(up, "IDLE_POLL", 0.0)
    monkeypatch.setattr(up.Supervisor, "_server_activity", lambda self, role: 7.0)
    waiting: dict[str, int] = {}
    monkeypatch.setattr(
        up.Supervisor, "_ask_demand", lambda self: setattr(self, "demand", waiting)
    )
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: runs_of(mark) >= 1)
        wait_for(lambda: "llama-server" in sup.idled)
        wait_for(
            lambda: (
                (_status(data_dir) or {})
                .get("roles", {})
                .get("llama-server", {})
                .get("state")
                == "idle"
            )
        )
        assert runs_of(mark) == 1  # stopped, not restarted
        assert any("stopped until work asks" in line for line in said)
        waiting["llama-server"] = 3
        wait_for(lambda: runs_of(mark) >= 2)
        assert any("work waits for it" in line for line in said)
    finally:
        up.stop(data_dir, wait=20)
        thread.join(timeout=10)


def test_a_held_borrower_is_not_stopped_for_being_quiet(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A swap held until ``--unswap`` (``back_when: never``) keeps its
    server up through ``idle_minutes`` of quiet: the card would otherwise
    stay lent to a stopped server, and the person who asked for it, using
    it outside the door's work, would find it gone."""
    data_dir.mkdir(parents=True, exist_ok=True)
    mark, argv = child(tmp_path, "strata", 60)
    server = up.Role(
        "llama-server-strata",
        argv,
        health="http://127.0.0.1:1/health",
        metrics="http://127.0.0.1:1/metrics",
        group="card",
        on_demand=True,
        idle_minutes=0.002,  # a tenth of a second
    )
    said: list[str] = []
    sup = up.Supervisor([server], data_dir=data_dir, say=said.append, tick=0.05)
    monkeypatch.setattr(up, "healthy", lambda url, timeout=3.0: True)
    monkeypatch.setattr(up, "IDLE_POLL", 0.0)
    monkeypatch.setattr(up.Supervisor, "_server_activity", lambda self, role: 7.0)
    monkeypatch.setattr(up.Supervisor, "_ask_demand", lambda self: None)
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: up.running_pid(data_dir) is not None)
        assert up.swap(data_dir, "llama-server-strata", back_when="never")
        wait_for(lambda: runs_of(mark) >= 1)
        wait_for(lambda: sup.state["llama-server-strata"]["state"] == "up")
        time.sleep(0.6)  # six times its quiet
        assert "llama-server-strata" not in sup.idled
        assert runs_of(mark) == 1 and sup.groups["card"]["holder"]
        up.unswap(data_dir)
        wait_for(lambda: "llama-server-strata" in sup.paused)
    finally:
        up.stop(data_dir, wait=20)
        thread.join(timeout=10)


def test_a_server_a_person_stopped_stays_stopped_when_work_asks(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--stop llama-server`` on a server already idle for quiet holds it:
    work that waits for it does not load it again until ``--start``
    (2026-10-12: the card was wanted for an experiment, and an idle server
    only marked paused would have come back at the next step's demand)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    mark, argv = child(tmp_path, "server", 60)
    server = up.Role(
        "llama-server",
        argv,
        health="http://127.0.0.1:1/health",
        metrics="http://127.0.0.1:1/metrics",
        idle_minutes=0.002,
    )
    sup = up.Supervisor([server], data_dir=data_dir, say=lambda _: None, tick=0.05)
    monkeypatch.setattr(up, "healthy", lambda url, timeout=3.0: True)
    monkeypatch.setattr(up, "IDLE_POLL", 0.0)
    monkeypatch.setattr(up.Supervisor, "_server_activity", lambda self, role: 7.0)
    waiting: dict[str, int] = {}
    asked = [0]

    def ask(self: up.Supervisor) -> None:
        self.demand = waiting
        asked[0] += 1

    monkeypatch.setattr(up.Supervisor, "_ask_demand", ask)
    started: list[str] = []
    real_start = up.Supervisor._start

    def start(self: up.Supervisor, role: up.Role) -> object:
        started.append(role.name)
        return real_start(self, role)

    monkeypatch.setattr(up.Supervisor, "_start", start)
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: "llama-server" in sup.idled)
        assert up.stop(data_dir, name="llama-server", wait=10)  # shown paused
        before = len(started)
        waiting["llama-server"] = 3
        # several of the supervisor's reads of the demand with work waiting,
        # counted rather than slept for: a slow machine still sees them
        seen = asked[0]
        wait_for(lambda: asked[0] >= seen + 5)
        assert len(started) == before and runs_of(mark) == 1
        assert "llama-server" in sup.held
        up.start(data_dir, "llama-server")
        wait_for(lambda: runs_of(mark) >= 2)
    finally:
        up.stop(data_dir, wait=20)
        thread.join(timeout=10)


@pytest.mark.parametrize("free_mb", [100, 40000])
def test_an_idle_server_waits_for_a_lent_card(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free_mb: int
) -> None:
    """A server stopped for being quiet, whose card marker borrowed, does
    not load beside it when its work asks; it comes back with the card
    (2026-10-02: llama-server reloaded during marker's turn, and both
    models on the card ran the machine out of memory). Also when marker
    took the card beside it, the card free while the server was idle
    (2026-10-06: the 27B loaded beside marker and left 1.7 GB of commit)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    mark_a, argv_a = child(tmp_path, "holder", 60)
    mark_b, argv_b = child(tmp_path, "borrower", 60)
    holder = up.Role(
        "llama-server",
        argv_a,
        group="card",
        needs_vram_mb=20000,
        health="http://127.0.0.1:1/health",
        metrics="http://127.0.0.1:1/metrics",
        idle_minutes=0.002,
    )
    borrower = up.Role(
        "marker", argv_b, group="card", needs_vram_mb=5000, on_demand=True
    )
    said: list[str] = []
    sup = up.Supervisor(
        [holder, borrower], data_dir=data_dir, say=said.append, tick=0.05
    )
    monkeypatch.setattr(up.hostinfo, "vram_free_mb", lambda: free_mb)
    monkeypatch.setattr(
        up.hostinfo, "memory", lambda: {"ram_free_mb": 64000, "commit_free_mb": 64000}
    )
    monkeypatch.setattr(up, "healthy", lambda url, timeout=3.0: True)
    monkeypatch.setattr(up, "IDLE_POLL", 0.0)
    monkeypatch.setattr(up, "GROUP_QUIET", 0.0)
    monkeypatch.setattr(up.Supervisor, "_server_activity", lambda self, role: 7.0)
    waiting: dict[str, int] = {}
    monkeypatch.setattr(
        up.Supervisor, "_ask_demand", lambda self: setattr(self, "demand", waiting)
    )
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: "llama-server" in sup.idled)  # quiet, stopped
        waiting["marker"] = 2
        up.swap(data_dir, "marker")
        wait_for(lambda: runs_of(mark_b) >= 1)
        waiting["llama-server"] = 5  # its work asks while marker holds the card
        wait_for(lambda: any("after marker" in line for line in said))
        assert runs_of(mark_a) == 1  # not loaded beside marker
        waiting.pop("marker")  # marker is done: the card goes back
        wait_for(lambda: runs_of(mark_a) >= 2)
    finally:
        up.stop(data_dir, wait=20)
        thread.join(timeout=10)


def test_prax_up_follows_the_plan(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The door's plan (in its demand) says which group goes next. A role
    with ``swap: auto`` takes the card for it by itself, any other only
    for a person's "do it now"; never while an ask holds the card. Next
    for the role the card was lent away from ends the loan (stage AI)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    up.run_dir(data_dir).mkdir(parents=True, exist_ok=True)
    _, argv_a = child(tmp_path, "holder", 60)
    _, argv_b = child(tmp_path, "borrower", 60)
    holder = up.Role("llama-server", argv_a, group="card", needs_vram_mb=20000)
    auto = up.Role(
        "marker", argv_b, group="card", needs_vram_mb=5000, on_demand=True, swap="auto"
    )
    said: list[str] = []
    sup = up.Supervisor([holder, auto], data_dir=data_dir, say=said.append)
    monkeypatch.setattr(up.hostinfo, "vram_free_mb", lambda: 100)  # they do not fit
    door: dict[str, Any] = {"roles": {}, "now": {}, "ask_holds": False, "plan": []}

    def ask_demand(self: up.Supervisor) -> None:
        self.demand, self.now = door["roles"], door["now"]
        self.ask_holds, self.plan = door["ask_holds"], door["plan"]

    monkeypatch.setattr(up.Supervisor, "_ask_demand", ask_demand)
    marker_next = [{"role": "marker", "action": "marker", "why": "waited past 660 s"}]
    door.update(roles={"marker": 2}, plan=marker_next, ask_holds=True)
    sup._groups()
    assert "card" not in sup.groups  # an ask holds the card: it waits
    door["ask_holds"] = False
    sup._groups()
    assert sup.groups["card"]["holder"] == "marker"
    assert "llama-server" in sup.paused
    sup._groups()  # the plan says the same, and it is done already
    assert sup.groups["card"]["holder"] == "marker"
    # a person asked for llama-server: the plan puts it next, the loan ends
    door.update(
        now={"llama-server": None},
        plan=[{"role": "llama-server", "action": "vision", "why": "asked for now"}],
    )
    sup._groups()
    assert "card" not in sup.groups
    assert "marker" in sup.paused and "llama-server" not in sup.paused
    assert any("the plan: asked for now" in line for line in said)
    # a role without swap: auto follows the plan only for a person
    asks = up.Role("marker", argv_b, group="card", needs_vram_mb=5000, on_demand=True)
    other = up.Supervisor([holder, asks], data_dir=data_dir)
    door.update(now={}, plan=marker_next)
    other._groups()
    assert "card" not in other.groups
    door["now"] = {"marker": "marker"}
    other._groups()
    assert other.groups["card"]["holder"] == "marker"


def test_the_plan_s_first_group_once_served_ends_the_look(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the night window every waiting group is next. The first that the
    card serves already ends the look: the rows after it neither take the
    card back nor lend it away. Before, each tick undid the last one, and
    on 2026-12-15 at 04:22 two servers were started and ended some twenty
    times in 48 s."""
    data_dir.mkdir(parents=True, exist_ok=True)
    up.run_dir(data_dir).mkdir(parents=True, exist_ok=True)
    _, argv_a = child(tmp_path, "holder", 60)
    _, argv_b = child(tmp_path, "borrower", 60)
    holder = up.Role(
        "llama-server", argv_a, group="card", needs_vram_mb=20000, swap="auto"
    )
    other = up.Role(
        "llama-server-q4",
        argv_b,
        group="card",
        needs_vram_mb=20000,
        on_demand=True,
        swap="auto",
    )
    sup = up.Supervisor([holder, other], data_dir=data_dir, say=lambda _l: None)
    monkeypatch.setattr(up.hostinfo, "vram_free_mb", lambda: 100)
    door: dict[str, Any] = {"roles": {}, "now": {}, "ask_holds": False, "plan": []}

    def ask_demand(self: up.Supervisor) -> None:
        self.demand, self.now = door["roles"], door["now"]
        self.ask_holds, self.plan = door["ask_holds"], door["plan"]

    monkeypatch.setattr(up.Supervisor, "_ask_demand", ask_demand)
    night = "the night window"
    q4_first = [
        {"role": "llama-server-q4", "action": "extract", "why": night},
        {"role": "llama-server", "action": "dates", "why": night},
    ]
    door.update(roles={"llama-server-q4": 1, "llama-server": 4}, plan=q4_first)
    sup._groups()
    assert sup.groups["card"]["holder"] == "llama-server-q4"
    for _ in range(3):  # the same plan again: the loan stands
        sup._groups()
        assert sup.groups["card"]["holder"] == "llama-server-q4"
    # the holder's own group first, with no loan: nothing is lent away
    fresh = up.Supervisor([holder, other], data_dir=data_dir, say=lambda _l: None)
    door["plan"] = list(reversed(q4_first))
    for _ in range(3):
        fresh._groups()
        assert "card" not in fresh.groups


def test_a_load_time_is_noted_and_kept(
    data_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A server's load time, start to its first health answer, goes into
    the status as the median of the last few and is kept across runs of
    the supervisor (``run/loads.json``): what a swap costs (stage AI)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    mark, argv = child(tmp_path, "server", 60)
    server = up.Role("llama-server", argv, health="http://127.0.0.1:1/health")
    said: list[str] = []
    sup = up.Supervisor([server], data_dir=data_dir, say=said.append, tick=0.05)
    assert sup.state["llama-server"]["load_s"] is None
    monkeypatch.setattr(up, "healthy", lambda url, timeout=3.0: runs_of(mark) >= 1)
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: sup.state["llama-server"]["state"] == "up")
        wait_for(lambda: sup.state["llama-server"]["load_s"] is not None)
        assert any("s from start" in line for line in said)
        # the status file has it at the next write, not the moment it is noted
        wait_for(
            lambda: (
                (up.status(data_dir) or {})
                .get("roles", {})
                .get("llama-server", {})
                .get("load_s")
                is not None
            )
        )
        assert cli.main(["up", "--status"]) == 0  # the command line says it
        assert "loads in" in capsys.readouterr().out
    finally:
        up.stop(data_dir, wait=20)
        thread.join(timeout=10)
    (up.run_dir(data_dir) / up.LOADS).write_text(
        json.dumps({"llama-server": [200.0, 1.0, 180.0, 190.0, 170.0, 175.0]})
    )
    again = up.Supervisor([server], data_dir=data_dir)
    assert again.loads["llama-server"] == [1.0, 180.0, 190.0, 170.0, 175.0]
    assert again.state["llama-server"]["load_s"] == 175.0
    status = _read_status(data_dir)
    assert status["roles"]["llama-server"]["load_s"] is not None


def test_a_roles_state_changes_by_its_named_transitions(data_dir: Path) -> None:
    # the four sets change only through the transitions (structure review
    # finding 23); only a person's start, a restart or a loan to the role
    # lifts a person's hold
    sup = up.Supervisor([up.Role("llama-server", ["x"])], data_dir=data_dir)
    name = "llama-server"

    def sets() -> tuple[bool, bool, bool]:
        return (name in sup.paused, name in sup.held, name in sup.idled)

    sup._stop_role(name)
    assert sets() == (True, True, False)
    sup._start_roles([name])
    assert sets() == (False, False, False)
    sup._quieted(name)
    assert sets() == (True, False, True)
    sup._wake(name)  # work asked for it
    assert sets() == (False, False, False)
    sup._quieted(name)
    sup._stop_role(name)  # a person's stop is not quiet
    assert sets() == (True, True, False)
    sup._restart_roles([name])
    assert sets() == (False, False, False) and name in sup.restart_now
    sup._lend_to(name)
    assert name not in sup.restart_now


def test_a_role_starts_with_its_command_as_prax_yaml_says_now(
    data_dir: Path, tmp_path: Path
) -> None:
    """A role reads its command again at each start (``rebuild``): a change
    to a model's ``serve:`` reaches its server with a restart of the role,
    not of the supervisor (2026-11-30). A file that does not build keeps
    the old command, and says so."""
    data_dir.mkdir(parents=True, exist_ok=True)
    old = up.Role("llama-server", ["server", "--reasoning", "off"], group="card")
    new = up.Role("llama-server", ["server"], group="card")
    fresh: list[Any] = [[new]]

    def rebuild() -> list[up.Role]:
        if isinstance(fresh[0], Exception):
            raise fresh[0]
        return list(fresh[0])

    said: list[str] = []
    sup = up.Supervisor([old], data_dir=data_dir, say=said.append, rebuild=rebuild)
    assert sup._current(old) is new and sup.roles == [new]
    assert any("as prax.yaml says now" in line for line in said)
    fresh[0] = up.UpError("run.llama-server: no model")
    assert sup._current(new) is new
    assert sup._current(new) is new  # said once, not at every start
    assert sum("does not build" in line for line in said) == 1
    fresh[0] = [new]
    sup._current(new)
    fresh[0] = up.UpError("run.llama-server: no model")
    sup._current(new)  # broken again after it built: said again
    assert sum("does not build" in line for line in said) == 2
    fresh[0] = []  # no longer named: it keeps its command
    assert sup._current(new) is new
    assert up.Supervisor([old], data_dir=data_dir)._current(old) is old


def test_the_supervisor_says_what_prax_yaml_cannot_do(data_dir: Path) -> None:
    """A step whose model no role serves waits for nothing; the supervisor
    says so once, at its start and when a role reads the file again."""
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / config.CONFIG_NAME).write_text(
        "models:\n"
        "  lone: {kind: openai, base_url: 'http://127.0.0.1:8089/v1', model: l,"
        " serve: {path: /m/lone.gguf}}\n"
        "steps:\n  extract: {model: lone}\n",
        encoding="utf-8",
    )
    said: list[str] = []
    role = up.Role("door", ["door"])
    sup = up.Supervisor(
        [role], data_dir=data_dir, say=said.append, rebuild=lambda: [role]
    )
    sup._say_problems()
    sup._current(role)
    hits = [line for line in said if "steps.extract: 'lone'" in line]
    assert len(hits) == 1 and "prax.yaml:" in hits[0]


def test_a_person_s_swap_is_not_the_plan_s_to_end(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan took back within a second a swap a person asked for
    (2026-11-29); now only a person's "do it now" ends it. And a start of
    a role whose group is held where it does not fit is a swap, never a
    second server on a full card."""
    data_dir.mkdir(parents=True, exist_ok=True)
    up.run_dir(data_dir).mkdir(parents=True, exist_ok=True)
    _, argv_a = child(tmp_path, "holder", 60)
    _, argv_b = child(tmp_path, "borrower", 60)
    holder = up.Role("llama-server", argv_a, group="card", needs_vram_mb=20000)
    strata = up.Role(
        "llama-server-strata",
        argv_b,
        group="card",
        needs_vram_mb=20000,
        on_demand=True,
        swap="auto",
    )
    sup = up.Supervisor([holder, strata], data_dir=data_dir, say=lambda _: None)
    monkeypatch.setattr(up.hostinfo, "vram_free_mb", lambda: 100)  # they do not fit
    door: dict[str, Any] = {"roles": {}, "now": {}, "ask_holds": False, "plan": []}

    def ask_demand(self: up.Supervisor) -> None:
        self.demand, self.now = door["roles"], door["now"]
        self.ask_holds, self.plan = door["ask_holds"], door["plan"]

    monkeypatch.setattr(up.Supervisor, "_ask_demand", ask_demand)
    with sup.lock:
        sup.state["llama-server"]["state"] = "up"  # it holds the card
    sup._command({"cmd": "start", "name": "llama-server-strata"})
    loan = sup.groups["card"]
    assert loan["holder"] == "llama-server-strata" and loan["person"] is True
    assert "llama-server" in sup.paused
    back = [{"role": "llama-server", "action": "vision", "why": "waited past 60 s"}]
    door.update(roles={"llama-server": 3, "llama-server-strata": 1}, plan=back)
    sup._groups()
    assert sup.groups["card"]["holder"] == "llama-server-strata"  # kept
    door["now"] = {"llama-server": None}  # a person's "do it now"
    sup._groups()
    assert "card" not in sup.groups and "llama-server" not in sup.paused


SPAWNER = """
import subprocess, sys, time
out, life = sys.argv[1], float(sys.argv[2])
kid = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True
)
open(out, "w").write(str(kid.pid))
time.sleep(life)
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc")
def test_what_a_role_started_in_a_session_of_its_own_ends_with_it(
    data_dir: Path, tmp_path: Path
) -> None:
    """marker's surya servers call setsid: the group's TERM misses them, and
    they held the card for a day after marker (2026-12-03). A role that
    ends on its own and one that is stopped leave nothing running."""
    data_dir.mkdir(parents=True, exist_ok=True)
    script = tmp_path / "spawner.py"
    script.write_text(SPAWNER, encoding="utf-8")
    quits, stays = tmp_path / "quits.pid", tmp_path / "stays.pid"
    roles = [
        up.Role("quits", [PY, str(script), str(quits), "1.5"]),
        up.Role("stays", [PY, str(script), str(stays), "120"]),
    ]
    said: list[str] = []
    sup = up.Supervisor(
        roles, data_dir=data_dir, say=said.append, tick=0.05, backoff=(60,)
    )
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: quits.exists() and stays.exists())
        left, kept = int(quits.read_text()), int(stays.read_text())
        wait_for(lambda: any("quits: ended 1 it left running" in x for x in said))
        assert _zombie(left)
        assert Path(f"/proc/{kept}").exists()
    finally:
        assert up.stop(data_dir, wait=20)
        thread.join(timeout=10)
    wait_for(lambda: not Path(f"/proc/{kept}").exists() or _zombie(kept))


def _zombie(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return True
    return stat[stat.rfind(")") + 2] == "Z"


def test_the_status_says_a_short_admin_token(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``prax up --status`` shows the warning the door logs at start, read
    from the token the supervisor starts the door with."""
    from prax_cli.up import show_status

    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PRAX_TOKEN", "short")
    sup = up.Supervisor([], data_dir=data_dir)
    sup.run_dir.mkdir(parents=True, exist_ok=True)  # run() makes it
    sup._write_status()
    assert "5 characters" in (_status(data_dir) or {})["token_warning"]
    from prax.host import process

    monkeypatch.setattr(process, "running_pid", lambda _d: 1)
    show_status(data_dir)
    assert "5 characters" in capsys.readouterr().out
    monkeypatch.delenv("PRAX_TOKEN")
    (data_dir / "door.token").write_text("z" * 48, encoding="utf-8")
    sup = up.Supervisor([], data_dir=data_dir)
    sup.run_dir.mkdir(parents=True, exist_ok=True)  # run() makes it
    sup._write_status()
    assert (_status(data_dir) or {})["token_warning"] is None
