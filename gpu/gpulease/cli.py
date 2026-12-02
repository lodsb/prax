"""``gpu``: run a command when the card has room for it, and see who has it.

    gpu run --vram 14G [--priority batch] [--expected 2h] [--name N]
            [--preemptable [--signal USR1] [--requeue]] [--timeout 30m] -- CMD...
    gpu status

``run`` waits for a lease, starts the command with ``CUDA_VISIBLE_DEVICES``
set to the card, and ends the lease when the command ends; its exit code
is the command's. With ``--preemptable`` the command is sent ``--signal``
once when a waiter of higher priority needs the card (it saves and exits:
Slurm's pattern), and with ``--requeue`` it is queued and started again
after it exits so. The command runs in a process group of its own; a
signal to ``gpu run`` (Ctrl-C, TERM, HUP) is passed on to it, and the
lease ends when it has exited.
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
from collections.abc import Sequence

from gpulease import card, client, policy
from gpulease.broker import Broker

_SIZE = re.compile(r"^(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?$", re.IGNORECASE)
_SPAN = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhd]?)$", re.IGNORECASE)


def size_mb(text: str) -> int:
    """``14G``, ``800M``, ``14GiB``; a bare number is MiB."""
    m = _SIZE.match(text.strip())
    if not m:
        raise argparse.ArgumentTypeError(f"not a size: {text!r} (14G, 800M)")
    scale = {"": 1, "k": 1 / 1024, "m": 1, "g": 1024, "t": 1024 * 1024}
    return round(float(m.group(1)) * scale[m.group(2).lower()])


def span_s(text: str) -> float:
    """``90s``, ``30m``, ``2h``, ``1d``; a bare number is seconds."""
    m = _SPAN.match(text.strip())
    if not m:
        raise argparse.ArgumentTypeError(f"not a length of time: {text!r} (30m, 2h)")
    scale = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
    return float(m.group(1)) * scale[m.group(2).lower()]


def _signal(name: str) -> signal.Signals:
    try:
        return signal.Signals[name if name.startswith("SIG") else f"SIG{name}"]
    except KeyError:
        raise argparse.ArgumentTypeError(f"no signal {name!r}") from None


def run(a: argparse.Namespace, broker: Broker) -> int:
    if not a.command:
        print("gpu run: no command after --", file=sys.stderr)
        return 2
    name = a.name or os.path.basename(a.command[0])
    env = {**os.environ, "CUDA_VISIBLE_DEVICES": str(card.index())}
    while True:
        lease_id = broker.ask(
            name,
            a.vram,
            a.priority,
            expected_s=a.expected,
            preemptable=a.preemptable,
        )
        try:
            client.wait(broker, lease_id, a.timeout, a.poll)
            rc, yielded = _hold(broker, lease_id, a, env)
        finally:
            broker.release(lease_id)
        if not (yielded and a.requeue):
            return rc
        print(f"gpu run: {name} yielded the card; queued again", file=sys.stderr)


def _die_with_parent() -> None:
    """In the child, before it runs the command: on Linux, the kernel sends
    it TERM when ``gpu run`` dies, so a ``gpu run`` killed outright (KILL,
    which it cannot pass on) leaves no server holding the card without a
    lease."""
    if not sys.platform.startswith("linux"):
        return
    import ctypes

    pr_set_pdeathsig = 1
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl(pr_set_pdeathsig, signal.SIGTERM)


def _hold(
    broker: Broker, lease_id: int, a: argparse.Namespace, env: dict[str, str]
) -> tuple[int, bool]:
    """Run the command under the lease: its exit code, and whether it was
    asked to yield."""
    # its own process group: a signal at the terminal reaches it once,
    # forwarded, and never twice (once from the terminal, once from here)
    child = subprocess.Popen(
        a.command,
        env=env,
        process_group=0,
        preexec_fn=_die_with_parent,  # noqa: PLW1509 - gpu run starts no threads
    )

    def forward(signum: int, _frame: object) -> None:
        child.send_signal(signum)

    old = {
        s: signal.signal(s, forward)
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    }
    asked = False
    try:
        while True:
            try:
                return child.wait(timeout=a.poll), asked
            except subprocess.TimeoutExpired:
                pass
            if (
                a.preemptable
                and not asked
                and client.Held(broker, lease_id).should_yield()
            ):
                asked = True
                child.send_signal(a.signal)
    finally:
        for s, h in old.items():
            signal.signal(s, h)


def status(broker: Broker) -> int:
    try:
        total, used = broker.memory()
        print(f"card {card.index()}: {used} of {total} MiB used")
    except card.CardUnknown as exc:
        print(f"card {card.index()}: unknown ({exc})")
    leases = broker.leases()
    if not leases:
        print("no leases")
        return 0
    names = {v: k for k, v in policy.PRIORITIES.items()}
    now = broker.clock()
    for lease in leases:
        since = lease.granted_at if lease.held else lease.asked_at
        state = "holds" if lease.held else "waits"
        extra = []
        if lease.preemptable:
            extra.append("preemptable")
        if lease.yield_asked_at is not None:
            extra.append("asked to yield")
        if lease.expected_s:
            extra.append(f"expects {lease.expected_s / 60:.0f} min")
        print(
            f"  {lease.id:>4} {state} {lease.name} (pid {lease.pid},"
            f" {names.get(lease.priority, lease.priority)}, {lease.vram_mb} MiB)"
            f" for {(now - (since or now)) / 60:.0f} min"
            + (f"; {', '.join(extra)}" if extra else "")
        )
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gpu", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run a command when the card has room for it")
    r.add_argument("--vram", type=size_mb, required=True, help="memory it needs: 14G")
    r.add_argument("--priority", choices=list(policy.PRIORITIES), default="batch")
    r.add_argument("--expected", type=span_s, help="how long it runs: 2h (shown only)")
    r.add_argument("--name", help="its name in gpu status (default: the command)")
    r.add_argument(
        "--preemptable",
        action="store_true",
        help="it may be asked to give the card back (with --signal)",
    )
    r.add_argument(
        "--signal",
        type=_signal,
        default=signal.SIGUSR1,
        help="what asks it to: USR1 (the default), TERM, INT",
    )
    r.add_argument(
        "--requeue",
        action="store_true",
        help="queue it again after it gave the card back",
    )
    r.add_argument("--timeout", type=span_s, help="give up waiting after this")
    r.add_argument("--poll", type=span_s, default=client.POLL_S, help=argparse.SUPPRESS)
    r.add_argument("command", nargs=argparse.REMAINDER)
    sub.add_parser("status", help="the card's memory and the leases")
    return p


def main(argv: Sequence[str] | None = None, broker: Broker | None = None) -> int:
    a = parser().parse_args(argv)
    b = broker or Broker()
    if a.cmd == "status":
        return status(b)
    if a.command and a.command[0] == "--":
        a.command = a.command[1:]
    try:
        return run(a, b)
    except (TimeoutError, ValueError, card.CardUnknown) as exc:
        print(f"gpu run: {exc}", file=sys.stderr)
        return 75  # EX_TEMPFAIL


if __name__ == "__main__":
    sys.exit(main())
