"""A card role's server under a lease of gpulease (plan item AY 3).

With ``host.broker: true`` in prax.yaml, ``prax up`` starts a role that
shares the card (``group:``) and says what it needs of it
(``needs_vram_mb``, or the model file's size) through ``gpu run``: the
server starts once the card has room for it, beside whatever else on the
host took a lease (a training run, a bench), and its lease ends with it.
The lease is preemptable with TERM, at ``host.broker_priority`` (``batch``
by default): a waiter of higher priority (a person's job, an interactive
one) has the server stopped; ``prax up`` starts it again, and its ``gpu
run`` waits behind that job. Between its own roles ``prax up`` still
decides who has the card (its groups and its plan); the lease is what the
rest of the host sees.

gpulease is a package beside prax (``gpu/``, ``pip install -e gpu``) and
an optional one: without it the setting is said once and the roles start
as before.
"""

from __future__ import annotations

import contextlib
import importlib.util
import sqlite3
import sys

from prax import config
from prax.host.roles import Role

SIGNAL = "TERM"  # what a server is asked to stop with: it exits cleanly on it


def wanted() -> bool:
    return config.flag("host.broker", "PRAX_BROKER", False)


def available() -> bool:
    return importlib.util.find_spec("gpulease") is not None


def priority() -> str:
    return str(config.setting("host.broker_priority", None, "batch"))


def argv(role: Role) -> list[str] | None:
    """The role's command under ``gpu run``, or None for a role that does
    not take the card or does not say what it needs of it."""
    if not role.group or not role.needs_vram_mb:
        return None
    return [
        sys.executable,
        "-m",
        "gpulease",
        "run",
        "--vram",
        str(int(role.needs_vram_mb)),
        "--name",
        f"prax {role.name}",
        "--priority",
        priority(),
        "--preemptable",
        "--signal",
        SIGNAL,
        "--",
        *role.argv,
    ]


def waiting(pid: int) -> bool | None:
    """Whether the ``gpu run`` of this pid still waits for its lease; None
    when it has no lease (yet) or the table cannot be read."""
    from gpulease.broker import Broker  # optional: only with host.broker

    with contextlib.suppress(OSError, sqlite3.Error):
        for held in Broker().leases():
            if held.pid == pid:
                return not held.held
    return None
