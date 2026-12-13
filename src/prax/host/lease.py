"""A card role's server under a lease of gpulease (plan item AY 3).

With ``host.broker: true`` in prax.yaml, ``prax up`` starts a role that
shares the card (``group:``) and says what it needs of it
(``needs_vram_mb``, or the model file's size) through ``gpu run``: the
server starts once the card has room for it, beside whatever else on the
host took a lease (a training run, a bench), and its lease ends with it.
The lease is preemptable with TERM, at ``host.broker_priority`` (``batch``
by default): a waiter of higher priority (a person's job, an interactive
one) has the server stopped; ``prax up`` starts it again, and its ``gpu
run`` waits behind that job. While an ask waits on the server or holds it
(``work.asking_roles``, in the door's demand) the lease is raised to
``interactive`` with ``gpu priority`` and lowered again after, so a batch
job elsewhere does not stop it under a person's question. Between its own
roles ``prax up`` still decides who has the card (its groups and its
plan); the lease is what the rest of the host sees.

gpulease is its own package (https://github.com/lodsb/gpulease), installed
once per host so that every program on it shares one ``gpu`` and one lease
table. prax imports none of it: it runs ``gpu run`` and reads ``gpu status
--json``. The command is ``host.broker_command`` when set, else ``gpu`` on
the PATH, else ``~/.local/bin/gpu`` (where ``uv tool install`` puts it,
and not on a systemd unit's PATH). Without one the setting is said once and
the roles start as before.
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from prax import config
from prax.host.roles import Role

SIGNAL = "TERM"  # what a server is asked to stop with: it exits cleanly on it

_T = TypeVar("_T")
_HELD: dict[str, Any] = {}  # each setting's last answer from a prax.yaml that read


def _held(key: str, read: Callable[[], _T]) -> _T:
    """A setting the supervisor reads while its roles run, or its last
    answer when prax.yaml no longer reads (a section newer than the
    supervisor, a YAML slip mid-edit). A fault here reached a keeper
    that ends its child (``up._keep_guarded``): a healthy server stopped
    for a typo. It is raised only when there was never an answer; the
    supervisor says the file is broken where it builds the roles."""
    try:
        got = read()
    except Exception:  # ConfigError, a YAMLError, a decode: any fault of the file
        if key in _HELD:
            return _HELD[key]  # type: ignore[no-any-return]
        raise
    _HELD[key] = got
    return got


def wanted() -> bool:
    return _held("broker", lambda: config.flag("host.broker", "PRAX_BROKER", False))


STATUS_TIMEOUT_S = 10.0


def command() -> list[str] | None:
    """The ``gpu`` command as an argv prefix, or None when there is none."""
    own = _held("command", lambda: config.setting("host.broker_command", None, None))
    if own:
        words = shlex.split(str(own))
        return [str(Path(words[0]).expanduser()), *words[1:]]
    found = shutil.which("gpu")
    if found:
        return [found]
    local = Path.home() / ".local" / "bin" / "gpu"
    return [str(local)] if local.is_file() else None


def available() -> bool:
    return command() is not None


def priority() -> str:
    return str(
        _held("priority", lambda: config.setting("host.broker_priority", None, "batch"))
    )


RANKS = ("background", "batch", "interactive", "person")  # gpulease's, lowest first


def priority_for(asking: bool) -> str:
    """The priority a card role's lease should have now: ``interactive``
    while an ask waits on its server or holds it, else the host's; never
    below the host's."""
    base = priority()
    if not asking or base not in RANKS:
        return base
    return RANKS[max(RANKS.index(base), RANKS.index("interactive"))]


def set_priority(pid: int, name: str) -> bool:
    """``gpu priority``: the lease of the ``gpu run`` of this pid at that
    priority, waiting or held (gpulease 0.3). False when it has no lease
    yet, or the command fails or is older."""
    gpu = command()
    if gpu is None:
        return False
    try:
        done = subprocess.run(
            [*gpu, "priority", str(pid), name],
            check=False,
            capture_output=True,
            timeout=STATUS_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def argv(role: Role) -> list[str] | None:
    """The role's command under ``gpu run``, or None for a role that does
    not take the card or does not say what it needs of it."""
    if not role.group or not role.needs_vram_mb:
        return None
    return wrap(
        role.argv,
        name=f"prax {role.name}",
        vram_mb=int(role.needs_vram_mb),
        preemptable=True,
    )


def wrap(
    command_: list[str],
    *,
    name: str,
    vram_mb: int,
    preemptable: bool = False,
    timeout_s: float | None = None,
) -> list[str] | None:
    """A command under ``gpu run`` at the host's priority, or None without
    a ``gpu`` command. ``timeout_s``: ``gpu run`` gives up waiting after
    it and exits 75 without running the command (a pass that tries again
    later rather than waiting behind a long job)."""
    gpu = command()
    if gpu is None:
        return None
    out = [
        *gpu,
        "run",
        "--vram",
        str(int(vram_mb)),
        "--name",
        name,
        "--priority",
        priority(),
    ]
    if preemptable:
        out += ["--preemptable", "--signal", SIGNAL]
    if timeout_s:
        out += ["--timeout", f"{int(timeout_s)}s"]
    return [*out, "--", *command_]


NO_LEASE = 75  # gpu run's exit when it ran nothing (EX_TEMPFAIL)


def _status() -> dict[str, Any] | None:
    """``gpu status --json``, or None when it does not answer (no ``gpu``
    here, or it failed): the one place it is read."""
    gpu = command()
    if gpu is None:
        return None
    try:
        out = subprocess.run(
            [*gpu, "status", "--json"],
            capture_output=True,
            text=True,
            timeout=STATUS_TIMEOUT_S,
            check=True,
        ).stdout
        got = json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def card_trouble() -> str | None:
    """Why the card cannot be leased at all, from ``gpu status --json``
    (its memory unknown: ``nvidia-smi`` does not answer), or None when it
    answers or ``gpu`` is not there to ask."""
    if command() is None:
        return None
    got = _status()
    if got is None:
        return "gpu status does not answer"
    if got.get("total_mb") is None:
        return "nvidia-smi does not answer"
    return None


def queued() -> bool:
    """Whether a lease waits for the card now: gpulease grants in order, so
    a job asking for one goes behind it (a reading of recordings would then
    hold a worker's pass for its whole wait; the review of 2026-12-05, H1).
    False when ``gpu status`` does not say."""
    leases = (_status() or {}).get("leases")
    return isinstance(leases, list) and any(
        isinstance(held, dict) and not held.get("held") for held in leases
    )


def waiting(pid: int) -> tuple[bool | None, list[tuple[int, int]]]:
    """Whether the ``gpu run`` of this pid still waits for its lease (None
    when it has no lease yet or ``gpu status`` does not answer), and the
    card's processes no lease covers, pid and MiB: what a lease that cannot
    fit beside them waits on for ever (gpulease 0.2 says them)."""
    got = _status()
    if got is None:
        return None, []
    try:
        leases = got["leases"]
        others = [(int(x["pid"]), int(x["used_mb"])) for x in got.get("unleased", [])]
    except (ValueError, KeyError, TypeError):
        return None, []
    for held in leases:
        if held.get("pid") == pid:
            return not held.get("held"), others
    return None, others
