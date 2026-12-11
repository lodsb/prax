"""The card for a model while the bench asks it: its role held through the
running supervisor (``prax up --swap ROLE --hold``) and given back after
(``--unswap``), whatever happened in between.

A model's server answers only while its role holds the card, and the
supervisor gives the card back when nothing it knows of waits; a bench's
questions are no demand of its, so without the hold the card went back
mid-run (2026-12-07: 14 of 23 questions lost after 92 s). A model that is
not a role on this host (an external server) is asked as it is, once it
answers. A paid model is refused unless the caller says otherwise: the
bench sends the library's text.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from prax import catalog, config, models
from prax.host import process

READY_WAIT_S = 600.0  # a role swapped in loads in seconds; Strata in about 75
READY_STEP_S = 3.0


class CardError(RuntimeError):
    """The model cannot be asked: no supervisor to swap it in, no server
    that answers, or a paid model not allowed."""


def host_dir() -> Path:
    """The data directory of this host's supervisor: the one whose
    prax.yaml is in force (``PRAX_CONFIG``), so a bench on a store copy
    (``PRAX_DATA_DIR``) still swaps the live roles."""
    return config.config_path().parent


def ready(spec: models.ModelSpec) -> bool:
    return bool(models.ready(spec, fresh=0.0).get("ok"))


@contextlib.contextmanager
def hold(
    name: str,
    *,
    allow_paid: bool = False,
    say: Callable[[str], None] = print,
    wait_s: float = READY_WAIT_S,
) -> Iterator[models.ModelSpec]:
    """The model ``name`` answering for the length of the block."""
    spec = models.spec(name)
    if spec is None:
        raise CardError(f"no model {name!r} in prax.yaml")
    # what costs money (``spec.paid``, the worker's and the budget's test)
    # and somebody else's API (a key, no server prax starts): either takes
    # the library's text off the host
    if spec.paid or spec.server == "hosted":
        if not allow_paid:
            raise CardError(
                f"{name} is a paid or hosted model and the bench sends the"
                " library's text: --allow-paid says you mean it"
            )
        yield spec
        return
    if spec.kind != "openai":
        yield spec  # a stub or an in-process model: nothing to hold
        return
    role = catalog.current().role_of(name)
    where = host_dir()
    if role is None:
        if not ready(spec):
            raise CardError(f"{name} is no role of this host and does not answer")
        yield spec
        return
    if process.status(where) is None:
        if not ready(spec):
            raise CardError(
                f"{name} is served by {role}, and no prax up runs at {where}"
                " to give it the card"
            )
        say(f"{name}: no prax up at {where}; asking the server that answers")
        yield spec
        return
    if not process.swap(where, role, back_when="never"):
        raise CardError(f"prax up at {where} did not take the swap to {role}")
    say(f"{name}: the card held for {role}")
    try:
        deadline = time.monotonic() + wait_s
        while not ready(spec):
            if time.monotonic() >= deadline:
                raise CardError(f"{role} did not answer within {wait_s:.0f} s")
            time.sleep(READY_STEP_S)
        yield spec
    finally:
        process.unswap(where)
        say(f"{name}: the card given back")
