"""Who gets the card next: a pure function of the leases, the card's
memory and the time. No I/O, so every rule here is tested without a GPU.

The rules:

- A lease asks with a priority (``PRIORITIES``). While it waits it ages: one
  level more for each ``AGE_S`` seconds, up to ``interactive``, so a batch
  job is not starved by a stream of interactive asks, and nothing but a
  person reaches ``person``.
- The waiters are served strictly in order (effective priority, then the
  time they asked). The first that does not fit stops the line: a small
  job behind a large one waits too, or the large one would never find the
  card empty.
- What is free is the card's total less what ``nvidia-smi`` says is used,
  less what a lease granted in the last ``SETTLE_S`` seconds declared (its
  process may not have allocated yet), less ``RESERVE_MB``.
- When the first waiter does not fit, holders that said they may be
  preempted and whose priority is below the waiter's are asked to yield,
  the lowest priority and the latest granted first, until what they
  declared covers the shortfall; when all of them together would not,
  none is asked. A holder that did not say so keeps the card until it
  ends.
"""

from __future__ import annotations

from dataclasses import dataclass, field

PRIORITIES = {"background": 0, "batch": 1, "interactive": 2, "person": 3}
AGE_S = 600.0  # a wait of this long raises a waiter one level
SETTLE_S = 60.0  # a granted lease's memory counts as declared this long
RESERVE_MB = 512  # never handed out: the driver's and the desktop's margin


@dataclass(frozen=True)
class Lease:
    id: int
    name: str
    pid: int
    priority: int
    vram_mb: int
    asked_at: float
    granted_at: float | None = None
    preemptable: bool = False
    yield_asked_at: float | None = None
    expected_s: float | None = None

    @property
    def held(self) -> bool:
        return self.granted_at is not None


@dataclass
class Decision:
    grant: list[int] = field(default_factory=list)
    ask_yield: list[int] = field(default_factory=list)


def priority_of(name: str) -> int:
    try:
        return PRIORITIES[name]
    except KeyError:
        raise ValueError(f"priority {name!r}: one of {', '.join(PRIORITIES)}") from None


def effective(lease: Lease, now: float) -> int:
    """A waiter's priority after aging; a holder's as it asked."""
    if lease.held:
        return lease.priority
    aged = lease.priority + int(max(0.0, now - lease.asked_at) // AGE_S)
    return min(aged, max(lease.priority, PRIORITIES["interactive"]))


def free_mb(total_mb: int, used_mb: int, leases: list[Lease], now: float) -> int:
    settling = sum(
        lease.vram_mb
        for lease in leases
        if lease.granted_at is not None and now - lease.granted_at < SETTLE_S
    )
    return total_mb - used_mb - settling - RESERVE_MB


def decide(leases: list[Lease], total_mb: int, used_mb: int, now: float) -> Decision:
    out = Decision()
    free = free_mb(total_mb, used_mb, leases, now)
    waiting = sorted(
        (lease for lease in leases if not lease.held),
        key=lambda lease: (-effective(lease, now), lease.asked_at, lease.id),
    )
    for w in waiting:
        if w.vram_mb <= free:
            out.grant.append(w.id)
            free -= w.vram_mb
            continue
        out.ask_yield = _to_yield(leases, w, w.vram_mb - free, now)
        break
    return out


def _to_yield(
    leases: list[Lease], waiter: Lease, short_mb: int, now: float
) -> list[int]:
    rank = effective(waiter, now)
    candidates = sorted(
        (h for h in leases if h.held and h.preemptable and h.priority < rank),
        key=lambda h: (h.priority, -(h.granted_at or 0.0)),
    )
    chosen: list[Lease] = []
    for h in candidates:
        if short_mb <= 0:
            break
        # what it frees: its use on the card, taken as what it declared, and
        # while it settles the same again, counted in free_mb on top
        settling = h.granted_at is not None and now - h.granted_at < SETTLE_S
        short_mb -= h.vram_mb * (2 if settling else 1)
        chosen.append(h)
    if short_mb > 0:
        return []  # yielding all of them would not make room: nobody is stopped
    return [h.id for h in chosen if h.yield_asked_at is None]
