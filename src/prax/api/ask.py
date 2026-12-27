"""Ask: the config, the question (one shot or a surf, streamed), keeping
an answer on a page."""

from __future__ import annotations

import contextvars
import json
import queue
import threading
import time
from collections.abc import AsyncIterator
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import (
    StreamingResponse,
)
from pydantic import BaseModel

from prax import config, models, store, work
from prax.answering import ask as ask_mod
from prax.ml import budget

from ._base import AtMost, _con

router = APIRouter()

# how long an ask waits for its model's server to come up (a swap back on
# the card, a load after an idle stop) before it says so and gives up
ASK_WAIT_SECONDS = 300.0
ASK_WAIT_STEP = 5.0


# ------------------------------------------------------------------- ask


class AskReq(BaseModel):
    question: str
    limit: Annotated[int, AtMost(20)] = ask_mod.PASSAGES
    doctype: str | None = None
    backend: str | None = None  # local | claude | none; None: the host default
    history: list[dict[str, Any]] | None = None  # earlier turns: question, answer
    steps: int | None = None  # surfing steps before the answer; 0: one shot
    tokens: int | None = None  # the reading budget of the steps
    stream: bool = False  # the trail as it happens, one JSON line per event
    regions: bool = False  # the region the passages come from, with its summary
    mode: str = "grounded"  # or open: the model's own knowledge beside the passages
    tools: bool = True  # the packs' tools in the surf (False: without them)
    think: bool = False  # the answer thinks, the steps not (ask.THINK_LEVEL)
    choose: bool | None = None  # the model picks what it reads first; None: the host's


class SaveReq(BaseModel):
    slug: str
    result: dict[str, Any]
    heading: str | None = None
    create: str | None = None  # a page kind: create the page when the slug is new


@router.get("/ask/config")
def ask_config() -> dict[str, Any]:
    """The backend this host answers with, for the UI's choice."""
    return ask_mod.describe()


@router.post("/ask")
def ask(req: AskReq, request: Request) -> Any:
    """Passages and graph facts for a question, and an answer citing them
    when a backend is configured. With ``steps`` the model surfs first
    (``prax.answering.surf``): the budgets default to the host's and are clamped
    to what the model holds; the result carries the trail. ``stream``
    answers with one JSON object per line as it goes — ``step`` events,
    ``answering``, then ``answer`` with the result (or ``error``) — for a
    client that shows the trail while the model works. Generation runs
    outside the store lock; a local model answers in tens of seconds, a
    surf in a minute or two. ``mode: open`` answers past the library too
    (``ask.OPEN_SYSTEM``): the passages cited where used, the rest the
    model's own, said so. ``think`` lets the answer think (the steps
    still do not), on a model that can (``ModelSpec.can_think``; 400
    otherwise): about three times as long on Strata. ``choose`` lets a
    local model pick what it reads first out of the first 50 hits
    (``prax.answering.choice``); no other answerer does, whatever it says."""
    if req.mode not in ask_mod.MODES:
        raise HTTPException(400, f"mode is {' or '.join(ask_mod.MODES)}")
    answerer = (
        ask_mod.answerer_named(req.backend, think=req.think)
        if req.backend
        else ask_mod.current(think=req.think)
    )
    con = _con(request)
    if answerer is not None and _reader_may_not_pay(req.backend):
        # a reader's token never spends the host's money: named, the paid
        # model is refused; by default, the caller's own model answers
        if req.backend:
            raise HTTPException(
                403, "a reader's token asks no paid model: the local one or none"
            )
        answerer = None
    if answerer is not None:
        # a paid backend answers only while the host's budget has room;
        # without one the bundle still comes back and the caller's own
        # model answers, which is what a Pi-class host does anyway
        may, why = budget.allows(con, "ask")
        if not may and (req.backend or "") not in ("none", ""):
            raise HTTPException(402, why)
        if not may:
            answerer = None
    steps = req.steps
    if steps is None and answerer is not None:
        steps = ask_mod.default_steps()
    kw: dict[str, Any] = {
        "limit": req.limit,
        "doctype": req.doctype,
        "answerer": answerer,
        "history": req.history,
        "steps": max(0, steps or 0),
        "tokens": req.tokens,
        "regions": req.regions,
        "mode": req.mode,
        "tools": req.tools,
        "choose": req.choose,
    }
    model = req.backend if answerer is not None and req.backend else None
    if not req.stream:
        try:
            if answerer is not None and not _wait_for_server(model):
                raise models.ServerNotReady(f"waited {ASK_WAIT_SECONDS:.0f} s")
            with work.asking(model):
                out = ask_mod.ask(con, req.question, **kw)
            _note_ask(con, out)
            return out
        except models.ServerNotReady as exc:
            raise HTTPException(503, _asked_for_server(exc, model)) from exc
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc
    return _ask_stream(req.question, kw, model)


def _wait_for_server(
    model: str | None,
    say: Any = None,
    stop: threading.Event | None = None,
) -> bool:
    """Whether the server of the ask's model (``model``, or the ask step's)
    answers, waiting up to ``ASK_WAIT_SECONDS`` for it: while it waits the
    ask counts as demand for its role (``work.want``), which is what brings
    a server back that was swapped off the card or stopped for quiet.
    ``say`` hears what it waits for. A model that is not a server of this
    host's (Claude) does not wait."""
    try:
        spec = models.spec(model) if model else models.resolve("ask")
    except (config.ConfigError, ValueError):
        return True  # the ask itself says what is wrong
    if spec is None or spec.kind != "openai":
        return True
    deadline = time.monotonic() + ASK_WAIT_SECONDS
    stop = stop or threading.Event()  # nobody to stop it: the wait's clock
    said = False
    while True:
        if models.ready(spec, fresh=0.0).get("ok"):
            return True
        work.want(f"ask@{spec.name}")
        if time.monotonic() >= deadline:
            return False
        if say is not None and not said:
            say(
                f"{spec.name} is not loaded; it has been asked for"
                " (a load takes minutes)"
            )
            said = True
        if stop.wait(ASK_WAIT_STEP):
            return False


def _reader_may_not_pay(backend: str | None) -> bool:
    """Whether this request is a reader's token's and the model it would
    answer with costs money (migration 58, ``auth.READER_ROUTES``)."""
    viewer = store.VIEWER.get()
    if viewer is None or viewer.role != "reader":
        return False
    try:
        spec = models.spec(backend) if backend else models.resolve("ask")
    except (config.ConfigError, ValueError):  # unreadable: assume it pays
        return True
    return spec is None or bool(spec.paid)


def _asked_for_server(exc: Exception, model: str | None = None) -> str:
    """The model server was not there (loading, or unloaded after an idle
    while): say so, and count the question as work waiting for it, which
    is what brings an unloaded server back (``work.want``)."""
    work.want(f"ask@{model}" if model else "ask")
    return (
        f"the model is not loaded yet ({exc}); it has been asked for, and a"
        " load takes a few minutes: ask again then"
    )


def _note_ask(con: Any, out: dict[str, Any]) -> None:
    """What an answer cost, into the ledger (``prax.ml.budget``): the ask
    step's own model, the usage the answerer reported."""
    import contextlib

    if not out.get("usage"):
        return
    with contextlib.suppress(Exception):  # a ledger row is never worth an error
        budget.note(con, "ask", out["usage"])


def _ask_stream(
    question: str, kw: dict[str, Any], model: str | None = None
) -> StreamingResponse:
    """The surf on its own thread with its own connection, each event
    handed to the response as a line. A client that goes away stops the
    surf at its next step (the response's ``finally`` sets ``stop``; the
    model is not asked again for nobody)."""
    events: queue.Queue[dict[str, Any] | None] = queue.Queue()
    stop = threading.Event()

    def run() -> None:
        con = store.connect()
        try:
            if kw.get("answerer") is not None and not _wait_for_server(
                model,
                lambda text: events.put({"event": "waiting", "detail": text}),
                stop,
            ):
                raise models.ServerNotReady(f"waited {ASK_WAIT_SECONDS:.0f} s")
            with work.asking(model):
                result = ask_mod.ask(
                    con, question, on_event=events.put, stop=stop, **kw
                )
            events.put({"event": "answer", "result": result})
        except models.ServerNotReady as exc:
            events.put({"event": "error", "detail": _asked_for_server(exc, model)})
        except Exception as exc:  # noqa: BLE001 - the client gets the reason
            events.put({"event": "error", "detail": str(exc)})
        finally:
            con.close()
            events.put(None)

    # the request's context goes with it: the viewer of a named token is in
    # it, and a thread of its own would otherwise read unfiltered (stage U)
    context = contextvars.copy_context()
    threading.Thread(
        target=context.run, args=(run,), name="prax-ask", daemon=True
    ).start()

    def next_event() -> dict[str, Any] | None | bool:
        try:
            return events.get(timeout=1.0)
        except queue.Empty:
            return False  # nothing yet: look again (and notice a cancel)

    async def lines() -> AsyncIterator[str]:
        try:
            while True:
                event = await anyio.to_thread.run_sync(
                    next_event, abandon_on_cancel=True
                )
                if event is None:
                    break
                if event is False:
                    continue
                yield json.dumps(event, ensure_ascii=False) + "\n"
        finally:
            stop.set()

    return StreamingResponse(lines(), media_type="application/x-ndjson")


@router.post("/ask/save")
def ask_save(req: SaveReq, request: Request) -> dict[str, Any]:
    """Append an answer (the result of ``POST /ask``) to a page as the agent."""
    return ask_mod.save(
        _con(request),
        req.result,
        req.slug,
        heading=req.heading,
        create=req.create,
    )
