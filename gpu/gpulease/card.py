"""The card's memory as the driver reports it, and whether a process lives.

``nvidia-smi`` is the truth about memory, not what a job declared: a
PyTorch process keeps what its allocator freed, and a process that took no
lease (a server started by hand) uses memory too. ``GPULEASE_SMI`` names
another command printing ``total, used`` in MiB, for a machine without
``nvidia-smi`` or a test.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys

SMI_TIMEOUT_S = 10.0


class CardUnknown(RuntimeError):
    """The card's memory could not be read."""


def index() -> int:
    """The card leases are for (``GPULEASE_CARD``, default 0)."""
    return int(os.environ.get("GPULEASE_CARD", "0"))


def memory() -> tuple[int, int]:
    """The card's total and used memory, in MiB."""
    own = os.environ.get("GPULEASE_SMI")
    argv = (
        shlex.split(own)
        if own
        else [
            "nvidia-smi",
            "--query-gpu=memory.total,memory.used",
            "--format=csv,noheader,nounits",
            "-i",
            str(index()),
        ]
    )
    try:
        out = subprocess.run(
            argv, capture_output=True, text=True, timeout=SMI_TIMEOUT_S, check=True
        ).stdout
        total, used = (int(float(x)) for x in out.strip().splitlines()[0].split(","))
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
        raise CardUnknown(f"{argv[0]}: {exc}") from exc
    return total, used


def started(pid: int) -> str:
    """When a process started, as the kernel counts it (``/proc``), so a
    pid used again by a later process is not taken for the lease's; empty
    where there is no ``/proc``."""
    if not sys.platform.startswith("linux"):
        return ""
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as f:
            stat = f.read()
    except OSError:
        return ""
    # the name in parentheses may hold spaces: count from its end
    return stat.rsplit(")", 1)[-1].split()[19]


def alive(pid: int, start: str) -> bool:
    if start:
        return started(pid) == start
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
