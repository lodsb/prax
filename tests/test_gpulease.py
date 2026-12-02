"""The card's broker (plan item AY 3): a package beside prax that imports
none of it. The policy is pure and tested as such; the lease table and
``gpu run`` against a card whose memory a test sets."""

from __future__ import annotations

import ast
import dataclasses
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from gpulease import cli, client, policy
from gpulease.broker import Broker

PKG = Path(__file__).parents[1] / "gpu" / "gpulease"
L = policy.Lease
BATCH, INTER, PERSON = (
    policy.PRIORITIES[k] for k in ("batch", "interactive", "person")
)
TOTAL = 24_000 + policy.RESERVE_MB  # 24,000 MiB to lend


def test_it_imports_nothing_of_prax() -> None:
    for path in PKG.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            assert not any(n == "prax" or n.startswith("prax.") for n in names), path


# the policy


def test_waiters_go_by_priority_then_by_when_they_asked() -> None:
    leases = [
        L(1, "a", 1, BATCH, 8_000, asked_at=0),
        L(2, "b", 2, INTER, 8_000, asked_at=5),
        L(3, "c", 3, BATCH, 8_000, asked_at=1),
        L(4, "d", 4, BATCH, 8_000, asked_at=2),
    ]
    assert policy.decide(leases, TOTAL, 0, now=10).grant == [2, 1, 3]


def test_the_first_waiter_that_does_not_fit_stops_the_line() -> None:
    leases = [
        L(1, "big", 1, INTER, 20_000, asked_at=0),
        L(2, "small", 2, BATCH, 1_000, asked_at=1),
    ]
    # 10,000 used by a process with no lease: the big one waits, so does the small
    assert policy.decide(leases, TOTAL, 10_000, now=5).grant == []
    assert policy.decide(leases, TOTAL, 0, now=5).grant == [1, 2]


def test_a_waiter_ages_up_to_interactive_and_never_to_person() -> None:
    w = L(1, "a", 1, BATCH, 1, asked_at=0)
    assert policy.effective(w, policy.AGE_S - 1) == BATCH
    assert policy.effective(w, policy.AGE_S) == INTER
    assert policy.effective(w, 10 * policy.AGE_S) == INTER
    assert policy.effective(L(2, "p", 2, PERSON, 1, asked_at=0), 0) == PERSON


def test_a_lease_just_granted_counts_what_it_declared_until_it_settles() -> None:
    held = L(1, "a", 1, BATCH, 16_000, asked_at=0, granted_at=100)
    waiter = L(2, "b", 2, BATCH, 16_000, asked_at=1)
    # nvidia-smi says nothing is used yet: the first has not allocated
    assert policy.decide([held, waiter], TOTAL, 0, now=110).grant == []
    # after it settled, the card's own count is the truth
    assert policy.decide(
        [held, waiter], TOTAL, 4_000, now=100 + policy.SETTLE_S
    ).grant == [2]


def test_only_a_preemptable_holder_of_lower_priority_is_asked_to_yield() -> None:
    old = 1_000.0
    leases = [
        L(1, "train", 1, BATCH, 12_000, asked_at=0, granted_at=0, preemptable=True),
        L(2, "server", 2, BATCH, 10_000, asked_at=0, granted_at=0),
        L(3, "ask", 3, INTER, 12_000, asked_at=old),
    ]
    d = policy.decide(leases, TOTAL, 22_000, now=old + 1)
    assert d.grant == [] and d.ask_yield == [1]
    # asked once only
    asked = [dataclasses.replace(leases[0], yield_asked_at=old), *leases[1:]]
    assert policy.decide(asked, TOTAL, 22_000, now=old + 2).ask_yield == []
    # a waiter of the holder's own priority asks nobody
    same = [*leases[:2], L(3, "batch", 3, BATCH, 12_000, asked_at=old)]
    assert policy.decide(same, TOTAL, 22_000, now=old + 1).ask_yield == []


def test_a_holder_still_settling_frees_what_it_is_counted_twice_for() -> None:
    leases = [
        L(1, "train", 1, BATCH, 16_000, asked_at=0, granted_at=10, preemptable=True),
        L(2, "ask", 2, PERSON, 16_000, asked_at=20),
    ]
    # the card shows its 16,000 and the settling counts them again
    assert policy.decide(leases, TOTAL, 16_000, now=30).ask_yield == [1]


def test_nobody_is_asked_to_yield_when_it_would_not_make_room() -> None:
    leases = [
        L(1, "train", 1, BATCH, 4_000, asked_at=0, granted_at=0, preemptable=True),
        L(2, "ask", 2, PERSON, 20_000, asked_at=10),
    ]
    # 18,000 used, 4,000 of it the trainer's: stopping it leaves 10,000 short
    assert policy.decide(leases, TOTAL, 18_000, now=11).ask_yield == []


def test_an_unknown_priority_is_refused() -> None:
    with pytest.raises(ValueError, match="one of background"):
        policy.priority_of("urgent")


# the table


class Card:
    def __init__(self, used: int = 0) -> None:
        self.used = used

    def __call__(self) -> tuple[int, int]:
        return TOTAL, self.used


def test_a_lease_is_granted_released_and_swept_with_its_process(tmp_path: Path) -> None:
    b = Broker(tmp_path, Card())
    first = b.ask("one", 16_000)
    second = b.ask("two", 16_000)
    b.step()
    got = {lease.id: lease.held for lease in b.leases()}
    assert got == {first: True, second: False}
    b.release(first)
    b.step()
    assert [lease.id for lease in b.leases() if lease.held] == [second]
    # a lease whose process is gone is swept by the next look
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    b.ask("ghost", 100, pid=gone.pid)
    b.step()
    assert [lease.name for lease in b.leases()] == ["two"]


def test_a_lease_that_could_never_fit_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="to lend"):
        Broker(tmp_path, Card()).ask("huge", TOTAL)


def test_a_with_block_waits_for_room_and_gives_it_back(tmp_path: Path) -> None:
    card = Card(used=20_000)
    b = Broker(tmp_path, card)
    with (
        pytest.raises(TimeoutError),
        client.lease("x", 8_000, broker=b, timeout_s=0.2, poll_s=0.05),
    ):
        pass
    assert b.leases() == []
    card.used = 0
    with client.lease("x", 8_000, broker=b, poll_s=0.05) as held:
        assert [lease.held for lease in b.leases()] == [True]
        assert not held.should_yield()
    assert b.leases() == []


# the command


def test_gpu_run_runs_the_command_on_the_card_and_returns_its_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GPULEASE_CARD", "1")
    b = Broker(tmp_path, Card())
    out = tmp_path / "env"
    code = (
        "import os, sys; open(sys.argv[1], 'w').write("
        "os.environ['CUDA_VISIBLE_DEVICES']); sys.exit(3)"
    )
    rc = cli.main(
        ["run", "--vram", "2G", "--", sys.executable, "-c", code, str(out)], b
    )
    assert rc == 3 and out.read_text() == "1"
    assert b.leases() == []
    assert cli.main(["status"], b) == 0
    assert "no leases" in capsys.readouterr().out


def test_sizes_and_spans() -> None:
    assert cli.size_mb("14G") == 14_336 and cli.size_mb("800M") == 800
    assert cli.size_mb("2GiB") == 2_048 and cli.size_mb("512") == 512
    assert cli.span_s("2h") == 7_200 and cli.span_s("90") == 90


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="signals, /proc")
def test_a_preemptable_job_is_signalled_and_queued_again(tmp_path: Path) -> None:
    """A trainer holds the card with --preemptable --requeue; a person's
    lease needs it; the trainer gets USR1, saves, exits, waits for the
    person and runs again."""
    env = {
        **os.environ,
        "GPULEASE_DIR": str(tmp_path),
        "GPULEASE_SMI": f"{sys.executable} {tmp_path / 'smi.py'}",
        "PYTHONPATH": str(PKG.parent),
    }
    # the card's use: what the leases granted, as a stand-in for the driver
    (tmp_path / "smi.py").write_text(
        textwrap.dedent(f"""
            import sqlite3
            con = sqlite3.connect({str(tmp_path / "leases.db")!r})
            try:
                used = con.execute(
                    "SELECT coalesce(sum(vram_mb), 0) FROM leases"
                    " WHERE granted_at IS NOT NULL"
                ).fetchone()[0]
            except sqlite3.OperationalError:  # no lease asked yet
                used = 0
            print(f"{TOTAL}, {{used}}")
        """)
    )
    runs = tmp_path / "runs"
    trainer = textwrap.dedent(f"""
        import signal, sys, time
        open({str(runs)!r}, "a").write("start\\n")
        def save(*_):
            open({str(runs)!r}, "a").write("saved\\n")
            sys.exit(0)
        signal.signal(signal.SIGUSR1, save)
        if open({str(runs)!r}).read().count("start") > 1:
            sys.exit(0)
        time.sleep(60)
    """)
    job = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "gpulease",
            "run",
            "--vram",
            "16G",
            "--poll",
            "0.1",
            "--preemptable",
            "--requeue",
            "--name",
            "train",
            "--",
            sys.executable,
            "-c",
            trainer,
        ],
        env=env,
    )
    try:
        deadline = time.monotonic() + 30
        while "start" not in (runs.read_text() if runs.exists() else ""):
            assert time.monotonic() < deadline and job.poll() is None
            time.sleep(0.05)
        b = Broker(tmp_path, lambda: _smi(env))
        with client.lease("ask", 16_000, "person", broker=b, poll_s=0.1, timeout_s=30):
            assert runs.read_text().splitlines() == ["start", "saved"]
        assert job.wait(timeout=30) == 0
        assert runs.read_text().splitlines() == ["start", "saved", "start"]
    finally:
        if job.poll() is None:
            job.kill()


def _smi(env: dict[str, str]) -> tuple[int, int]:
    out = subprocess.run(
        env["GPULEASE_SMI"].split(), capture_output=True, text=True, check=True
    ).stdout
    total, used = out.split(",")
    return int(total), int(used)
