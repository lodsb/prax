"""A lease from Python: ``with lease("train", vram_mb=14_000) as held:``.

The block starts once the card has room for it, and the lease ends with
the block, or with the process. A job that said it may be preempted sees
``held.should_yield()`` turn true when a waiter of higher priority needs
the card; it saves what it must and leaves the block (a training loop
between two steps). Nothing stops it from outside.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from gpulease import policy
from gpulease.broker import Broker

POLL_S = 2.0


class LeaseLost(RuntimeError):
    """The lease's row went away while it was held or waited for."""


@dataclass
class Held:
    broker: Broker
    id: int

    def should_yield(self) -> bool:
        """Whether a waiter of higher priority asked for the card. The
        holder's look also moves the queue on."""
        self.broker.step()
        lease = self.broker.get(self.id)
        if lease is None:
            raise LeaseLost(f"lease {self.id}")
        return lease.yield_asked_at is not None


def wait(
    broker: Broker, lease_id: int, timeout_s: float | None, poll_s: float
) -> policy.Lease:
    """Wait until a lease is granted; ``TimeoutError`` after ``timeout_s``."""
    start = time.monotonic()
    while True:
        broker.step()
        lease = broker.get(lease_id)
        if lease is None:
            raise LeaseLost(f"lease {lease_id}")
        if lease.held:
            return lease
        if timeout_s is not None and time.monotonic() - start > timeout_s:
            raise TimeoutError(
                f"lease {lease_id}: no room on the card in {timeout_s:.0f} s"
            )
        time.sleep(poll_s)


@contextmanager
def lease(
    name: str,
    vram_mb: int,
    priority: str = "batch",
    *,
    expected_s: float | None = None,
    preemptable: bool = False,
    timeout_s: float | None = None,
    poll_s: float = POLL_S,
    broker: Broker | None = None,
) -> Iterator[Held]:
    b = broker or Broker()
    lease_id = b.ask(
        name, vram_mb, priority, expected_s=expected_s, preemptable=preemptable
    )
    try:
        wait(b, lease_id, timeout_s, poll_s)
        yield Held(b, lease_id)
    finally:
        b.release(lease_id)
