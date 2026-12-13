"""The HTTP door: the FastAPI app, its lifespan, middleware and the UI.
The endpoints are the routers beside this file, one per area.

The store connection is opened in the app lifespan and shared by all
handlers; prax.store serializes access.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ValidationError

from prax import config, store
from prax.capture import inbox
from prax.errors import NotFound
from prax.host import schedule
from prax.ml import embeddings
from prax.wall import auth

from . import (
    admin,
    ask,
    capture,
    curation,
    documents,
    graph,
    importing,
    maths,
    music,
    pages,
    passes,
    places,
    process,
    wall,
    work,
)
from ._base import _con, max_upload
from .passes import _answering, _answering_lock
from .ui import UI_DIR, UIFiles

__all__ = ["_answering", "_answering_lock", "_con", "app", "max_upload"]


def _warm(started: str) -> None:
    """The index views opened and read through, and the vectors a killed
    door had not written forgotten: only those stamped before ``started``,
    since this door, serving meanwhile, holds its own in its delta."""
    try:
        emb = embeddings.serving()
        if emb is not None and store.vectors_available():
            store.warm_indexes(emb.name)
        con = store.connect()
        try:
            if emb is not None and store.vectors_available():
                # the vectors a killed door had not written yet: their rows
                # are forgotten, so the chunks are embedded again
                got = store.reconcile_unsaved(con, emb.name, before=started)
                if got["forgotten"]:
                    logging.getLogger("prax.door").info(
                        "vectors lost at the last stop, to embed again: %s", got
                    )
            if store.vectors_available():
                # the same for the face vectors (plan item AT step 2)
                got = store.reconcile_face_vectors(con, before=started)
                if got["forgotten"]:
                    logging.getLogger("prax.door").info(
                        "face vectors lost at the last stop, to read again: %s", got
                    )
            store.warm_fts(con)
        finally:
            con.close()
    except Exception:
        logging.getLogger("prax.door").exception("warming the indexes failed")


def _scan_inbox(app: FastAPI, stop: threading.Event, every: float) -> None:
    """The door consumes its own drop folder (``data/inbox/``): what lands
    there is registered through the store without any other process.
    Parsing and the model passes are a worker's business (``prax.worker``)."""
    con = store.connect()
    try:
        while not stop.wait(every):
            try:
                rep = inbox.scan(con, inbox.inbox_dir())
                if rep.registered or rep.failed:
                    logging.getLogger("prax.inbox").info("drop folder: %s", rep)
                if store.job_reap(con):
                    logging.getLogger("prax.jobs").info(
                        "closed jobs whose process is gone"
                    )
            except Exception:
                logging.getLogger("prax.inbox").exception("drop folder scan failed")
    finally:
        con.close()


def _clock(stop: threading.Event, every: float) -> None:
    """The door's clock (``schedule:``): maintain and backup at their
    hours, as the jobs their endpoints start; the jobs table remembers
    what ran, so a restart does not run the night again."""
    con = store.connect()
    try:
        while not stop.wait(every):
            try:
                schedule.tick(con, passes.clock_starters(con))
            except Exception:
                logging.getLogger("prax.schedule").exception("the clock failed")
    finally:
        con.close()


class _QuietResets(logging.Filter):
    """A client that goes away mid-response — a tab closed, a poll cut,
    a curl that timed out — makes asyncio's proactor on Windows log a
    traceback ("_call_connection_lost … forcibly closed by the remote
    host") that says nothing about the door; the log keeps the rest."""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        return not (
            isinstance(exc, ConnectionResetError)
            and "connection_lost" in record.getMessage()
        )


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    logging.getLogger("asyncio").addFilter(_QuietResets())
    config.check()  # a mistyped switch stops the start, not a parse later
    con = store.connect()
    store.init_db(con)
    app.state.con = con  # the main connection: migrations, the change stamp
    app.state.con_lock = threading.Lock()  # one thread on it at a time
    store.job_reap(con)  # sessions left behind by a killed door or worker
    _say_auth()
    # the index views opened and the keyword index read through, beside
    # the serving: a search that comes first waits on the index lock for
    # the load (seconds) rather than the door being down for it — a cold
    # start read for a minute and a half with llama-server on the disk
    threading.Thread(
        target=_warm, args=(store.now(),), name="prax-warm", daemon=True
    ).start()
    stop = threading.Event()
    every = config.number("door.inbox_scan_seconds", "PRAX_INBOX_SCAN", 20.0)
    scanner = None
    if every > 0:
        scanner = threading.Thread(
            target=_scan_inbox, args=(app, stop, every), name="prax-inbox", daemon=True
        )
        scanner.start()
    clock = None
    if schedule.entries():
        tick = config.number("door.clock_seconds", "PRAX_CLOCK", schedule.TICK)
        clock = threading.Thread(
            target=_clock, args=(stop, tick), name="prax-clock", daemon=True
        )
        clock.start()
    try:
        yield
    finally:
        stop.set()
        for thread in (scanner, clock):
            if thread is not None:
                thread.join(timeout=5)
        con.close()


SHORT_TOKEN = 24  # characters; under this a token is guessable over a network


def _say_auth() -> None:
    """One line in the door's log at start: what gates it. A short token
    gets a warning, since the door has no lock-out and a LAN or a tailnet
    is a network."""
    log = logging.getLogger("prax.door")
    secret = auth.token()
    if secret is None:
        log.info("auth: no PRAX_TOKEN; loopback clients only, others are refused")
    elif len(secret) < SHORT_TOKEN:
        log.warning(
            "auth: the token is %d characters; a network can guess that. Use 32"
            " random ones (python -c 'import secrets; print(secrets.token_hex(24))')"
            " and keep door.token readable by you alone",
            len(secret),
        )
    else:
        log.info("auth: token (%d characters)", len(secret))


app = FastAPI(title="prax", version="0.0.1", lifespan=_lifespan)
app.middleware("http")(auth.middleware)
app.state.writes = 0


@app.exception_handler(NotFound)
async def _not_found(request: Request, exc: NotFound) -> JSONResponse:
    """The store's "no such …", and the wall's "as if absent": 404 with
    its message. A route that means another code catches it itself."""
    return JSONResponse({"detail": str(exc)}, status_code=404)


# ValueErrors no caller causes: a corrupt row's JSON or text, a host's
# setting the code cannot follow, a model built from a bad row. Each is a
# bug or the host's, so a 500 with its traceback in the log, never the
# caller's 400 (the quality review of 2026-11-11, findings 13 and 22). A
# route that parses what the caller sent catches its own decode error.
NOT_THE_CALLERS = (
    json.JSONDecodeError,
    UnicodeError,
    config.ConfigError,
    ValidationError,
)


@app.exception_handler(ValueError)
async def _refused(request: Request, exc: ValueError) -> JSONResponse:
    """What the store refuses (a bad relation, an empty title, a cycle):
    400 with its reason, logged with the route. A route that means 409 or
    422 catches it itself. One of ``NOT_THE_CALLERS`` is a 500."""
    log = logging.getLogger("prax.door")
    route = f"{request.method} {request.url.path}"
    if isinstance(exc, NOT_THE_CALLERS):
        log.error("%s failed", route, exc_info=exc)
        return JSONResponse({"detail": "internal error"}, status_code=500)
    log.info("%s refused: %s", route, exc)
    return JSONResponse({"detail": str(exc)}, status_code=400)


SLOW_SECONDS = 2.0  # a request slower than this is logged with what else was on
app.state.in_flight = 0


@app.middleware("http")
async def _cap_body(request: Request, call_next: Any) -> Any:
    """A body larger than ``max_upload`` is refused at the door with 413
    before it is read, when the client says how large it is."""
    length = request.headers.get("content-length")
    cap = max_upload()
    if length and length.isdigit() and int(length) > cap:
        return JSONResponse(
            {"detail": f"request body over {cap >> 20} MB (door.max_upload_mb)"},
            status_code=413,
        )
    return await call_next(request)


@app.middleware("http")
async def _count_writes(request: Request, call_next: Any) -> Any:
    """Every mutating request bumps a counter: with SQLite's data_version
    (other writers) it makes the change stamp the UI polls. A slow
    request is logged with how many others were in flight and which jobs
    ran, so "loading takes ages" leaves a trace of what the door was
    doing at the time (a GET of one document took 77 s once, on
    2026-09-17, with three book-sized readings being taken in)."""
    state = request.app.state
    state.in_flight += 1
    others = state.in_flight - 1
    started = time.monotonic()
    try:
        response = await call_next(request)
    finally:
        state.in_flight -= 1
    seconds = time.monotonic() - started
    if request.method not in ("GET", "HEAD", "OPTIONS") and response.status_code < 400:
        state.writes += 1
    if seconds >= SLOW_SECONDS and not request.url.path.startswith("/ask"):
        jobs = ""
        with contextlib.suppress(Exception):
            running = store.list_jobs(store.thread_connection(), limit=1)["running"]
            jobs = ", ".join(j["name"] for j in running)
        detail = getattr(request.state, "detail", None)
        where = ""
        if isinstance(detail, dict) and detail:
            where = "; " + ", ".join(f"{k} {v:.1f} s" for k, v in detail.items())
        logging.getLogger("prax.door").warning(
            "slow: %s %s took %.1f s (%d other requests in flight%s%s)",
            request.method,
            request.url.path,
            seconds,
            others,
            f"; jobs: {jobs}" if jobs else "",
            where,
        )
    return response


# A browser extension calls the door from its own origin
# (chrome-extension://…, moz-extension://…). Every extension origin is
# answered: the token is what gates the door, not the origin, and a
# browser that withholds its host permission (Firefox until granted,
# Chrome in some contexts) then runs the request through CORS.
# door.cors_origins in prax.yaml (or PRAX_CORS_ORIGINS, comma-separated)
# adds web origins; the UI itself is same-origin.
from fastapi.middleware.cors import CORSMiddleware

EXTENSION_ORIGINS = r"^(chrome|moz|safari-web)-extension://.+$"
_cors = list(config.words("door.cors_origins", "PRAX_CORS_ORIGINS"))
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors,
    allow_origin_regex=EXTENSION_ORIGINS,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
    # Chrome's private network access: a request from an extension (or a
    # public page) into a private address asks in its preflight whether
    # the target consents; a door on the private network does
    allow_private_network=True,
)

# The door's answers are compressed: JSON, the UI's scripts and a captured
# page shrink five to ten times, which over a VPN is most of a page's
# wait. What is compressed already (a PDF, a picture, a font) and a
# range of a file are sent as they are. Level 6 is zlib's own default:
# 9 costs the board twice the CPU for a few per cent.
from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES, GZipMiddleware

app.add_middleware(
    GZipMiddleware,
    minimum_size=1024,
    compresslevel=6,
    exclude_content_types=(
        *DEFAULT_EXCLUDED_CONTENT_TYPES,
        "application/pdf",
        "application/octet-stream",
        "image/*",
    ),
)


class SessionReq(BaseModel):
    token: str


@app.get("/health", include_in_schema=False)
def health() -> dict[str, Any]:
    return {"ok": True, "auth": "token" if auth.token() else "loopback-only"}


@app.post("/session")
def session(req: SessionReq, request: Request) -> JSONResponse:
    """Exchange a token for the session cookie the UI uses: the
    administrator's, or a named token's, which then sees in the UI what it
    sees anywhere (``auth.RESTRICTED_ROUTES``, each read filtered)."""
    who = auth.whose(req.token.strip())
    if auth.token() is None and who is None:
        if not auth.is_loopback(request):
            raise HTTPException(401, "no token configured")
        return JSONResponse({"ok": True, "cookie": False, "admin": True})
    if who is None:
        raise HTTPException(401, "invalid token")
    response = JSONResponse({"ok": True, "cookie": True, **who})
    auth.session_cookie(
        response, req.token.strip(), secure=request.url.scheme == "https"
    )
    return response


@app.get("/session")
def session_whose(request: Request) -> dict[str, Any]:
    """Who the page is signed in as, so it shows only the views that one
    may use: ``admin``, or a named token's ``name``. A 401 when neither."""
    who = auth.whose(auth.presented(request))
    if who is None and auth.token() is None and auth.is_loopback(request):
        who = {"admin": True}
    if who is None:
        raise HTTPException(401, "not signed in")
    return who


@app.delete("/session")
def end_session() -> JSONResponse:
    response = JSONResponse({"ok": True})
    response.delete_cookie(auth.COOKIE, path="/")
    return response


class UIError(BaseModel):
    kind: str = "error"
    message: str
    stack: str | None = None
    hash: str | None = None
    agent: str | None = None


@app.post("/ui/error", include_in_schema=False)
def ui_error(err: UIError, request: Request) -> dict[str, bool]:
    """A client-side error, logged by the door so it can be read later."""
    logging.getLogger("prax.ui").warning(
        "browser %s at %s: %s\n%s\n%s",
        err.kind,
        err.hash,
        err.message,
        err.stack or "",
        err.agent or "",
    )
    return {"logged": True}


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/ui/")


app.mount("/ui", UIFiles(directory=UI_DIR, html=True), name="ui")


for _router in (
    capture,
    documents,
    graph,
    pages,
    ask,
    process,
    work,
    curation,
    importing,
    admin,
    wall,
    maths,
    music,
    places,
):
    app.include_router(_router.router)
