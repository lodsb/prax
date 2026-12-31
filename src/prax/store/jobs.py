"""Jobs: what runs, how far it is, and what ran lately; and beside them
what the passes spend on a paid model and the pages the extension is
asked to capture.

The jobs are bookkeeping only: nothing reads their rows to decide what to
do next. A pass announces itself, beats while it works, and is closed
when its process is gone or its heartbeat stopped (the door reaps). The
named tokens and the viewers they make, which the wall decides by, were
here until 2026-11-09 and are in ``base`` now, beside ``Viewer`` and the
filters (structure review finding 55).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, NotRequired, Self, TypedDict, cast

from .base import (
    _INDEX_LOCK,
    _NOW,
    LIST_PAGE,
    LIVE,
    NotFound,
    _indexes,
    _reading,
    _serialized,
    now,
)

# What runs on the batch host, for the door and the UI to show: each pass
# is a row with a heartbeat; one that stops beating without finishing is
# reported stale. Bookkeeping only (migration 0009).

JOB_STALE_SECONDS = 600


JOB_DEAD_SECONDS = 1800  # no heartbeat this long: the job is closed as failed


def _job_now() -> str:
    return now()  # kept by name: the jobs' own clock is the store's


@_serialized
def job_start(
    con: sqlite3.Connection,
    name: str,
    *,
    total: int | None = None,
    note: str | None = None,
    host: str | None = None,
    pid: int | None = None,
) -> int:
    """A job row for this process, or for a worker elsewhere (``host``,
    ``pid`` 0: the reaper leaves those to their heartbeat)."""
    import os
    import socket

    now = _job_now()
    cur = con.execute(
        "INSERT INTO jobs (name, host, pid, started_at, updated_at, status, done,"
        " total, note) VALUES (?,?,?,?,?,'running',0,?,?)",
        (
            name,
            host or socket.gethostname(),
            os.getpid() if pid is None else pid,
            now,
            now,
            total,
            note,
        ),
    )
    con.commit()
    return int(cur.lastrowid or 0)


@_serialized
def job_update(
    con: sqlite3.Connection,
    job_id: int,
    *,
    done: int | None = None,
    total: int | None = None,
    note: str | None = None,
) -> None:
    con.execute(
        "UPDATE jobs SET updated_at = ?, done = coalesce(?, done),"
        " total = coalesce(?, total), note = coalesce(?, note) WHERE id = ?",
        (_job_now(), done, total, note, job_id),
    )
    con.commit()


@_serialized
def job_finish(
    con: sqlite3.Connection,
    job_id: int,
    *,
    status: str = "done",
    note: str | None = None,
) -> None:
    now = _job_now()
    con.execute(
        "UPDATE jobs SET status = ?, finished_at = ?, updated_at = ?,"
        " note = coalesce(?, note) WHERE id = ?",
        (status, now, now, note, job_id),
    )
    con.commit()


def _pid_alive(pid: int) -> bool:
    """Whether the process is running: the host's one check
    (``prax.host.process._alive``), which on Windows reads the exit code.
    Until 2026-11-07 the store had its own, which called an exited process
    alive while anything held its handle, and kept a dead worker's job
    row running."""
    from prax.host import process

    return process._alive(pid)


@_serialized
def job_reap(con: sqlite3.Connection) -> int:
    """Close the running jobs of this host whose process is gone (killed,
    crashed, a reboot) and, from any host, those without a heartbeat for
    ``JOB_DEAD_SECONDS``: they would otherwise sit as stale for ever. The
    door does this at startup and on each drop-folder pass. Returns how
    many were closed."""
    import socket

    n = 0
    for r in con.execute(
        "SELECT id, pid FROM jobs WHERE status = 'running' AND host = ?",
        (socket.gethostname(),),
    ).fetchall():
        if r["pid"] and not _pid_alive(r["pid"]):
            con.execute(
                f"UPDATE jobs SET status = 'failed', finished_at = {_NOW},"
                " note = coalesce(note, '') || ' (process gone)' WHERE id = ?",
                (r["id"],),
            )
            n += 1
    # a job from another host, or one without a pid to check, whose
    # heartbeat stopped long ago is gone too (a worker's pass is far shorter)
    cur = con.execute(
        f"UPDATE jobs SET status = 'failed', finished_at = {_NOW},"
        " note = coalesce(note, '') || ' (no heartbeat)'"
        " WHERE status = 'running'"
        " AND (julianday('now') - julianday(updated_at)) * 86400 > ?",
        (JOB_DEAD_SECONDS,),
    )
    n += cur.rowcount
    con.commit()
    return n


class JobRow(TypedDict):
    """A row of ``jobs``: one maintenance pass, import or repair the door
    runs, with its heartbeat (``updated_at``) and progress."""

    id: int
    name: str
    host: str | None
    pid: int | None
    started_at: str
    updated_at: str  # the heartbeat
    finished_at: str | None
    status: str  # running, done, failed
    done: int
    total: int | None
    note: str | None
    # a running job as ``list_jobs`` shows it: whether its heartbeat is
    # older than ``JOB_STALE_SECONDS``, and how old, in seconds
    stale: NotRequired[bool]
    age: NotRequired[int]


class JobList(TypedDict):
    running: list[JobRow]
    recent: list[JobRow]


def _job_row(row: sqlite3.Row) -> JobRow:
    # the table's columns; a test holds the two together
    return cast(JobRow, dict(row))


@_reading
def get_job(con: sqlite3.Connection, job_id: int) -> JobRow | None:
    row = con.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return _job_row(row) if row else None


def last_job(con: sqlite3.Connection, name: str) -> JobRow | None:
    """The newest job of that name, running or not: the clock's memory
    (``prax.host.schedule``)."""
    row = con.execute(
        "SELECT * FROM jobs WHERE name = ? ORDER BY started_at DESC, id DESC LIMIT 1",
        (name,),
    ).fetchone()
    return _job_row(row) if row else None


def list_jobs(con: sqlite3.Connection, *, limit: int = 20) -> JobList:
    """``running`` (with ``stale`` when the heartbeat is old) and the last
    ``limit`` finished jobs, newest first."""
    now = datetime.now(UTC)
    running = []
    for r in con.execute(
        "SELECT * FROM jobs WHERE status = 'running' ORDER BY started_at DESC"
    ):
        row = _job_row(r)
        try:
            beat = datetime.fromisoformat(row["updated_at"])
            age = (now - beat).total_seconds()
        except ValueError:
            age = 0.0
        row["stale"] = age > JOB_STALE_SECONDS
        row["age"] = int(age)
        running.append(row)
    recent = [
        _job_row(r)
        for r in con.execute(
            "SELECT * FROM jobs WHERE status != 'running'"
            " ORDER BY finished_at DESC, id DESC LIMIT ?",
            (limit,),
        )
    ]
    return {"running": running, "recent": recent}


class Job:
    """``with store.Job(con, "extract", total=n) as job: job.update(done=i)``:
    started on entry, finished on exit (failed with the error's text when
    the block raised)."""

    def __init__(
        self,
        con: sqlite3.Connection,
        name: str,
        *,
        total: int | None = None,
        note: str | None = None,
    ) -> None:
        self.con = con
        self.name = name
        self.id = job_start(con, name, total=total, note=note)

    @classmethod
    def existing(cls, con: sqlite3.Connection, job_id: int) -> Job:
        """The job row another thread started, to carry on and finish
        here (a thread that opens its own connection)."""
        job = cls.__new__(cls)
        job.con = con
        job.id = job_id
        row = con.execute("SELECT name FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise NotFound(f"no job {job_id}")
        job.name = row["name"]
        return job

    def update(
        self,
        *,
        done: int | None = None,
        total: int | None = None,
        note: str | None = None,
    ) -> None:
        job_update(self.con, self.id, done=done, total=total, note=note)

    def note(self, text: str) -> None:
        job_update(self.con, self.id, note=text)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if exc is not None and exc_type is not None:
            job_finish(
                self.con, self.id, status="failed", note=f"{exc_type.__name__}: {exc}"
            )
        else:
            job_finish(self.con, self.id, status="done")


def release_vector_views() -> int:
    """Drop every memory-mapped read view of the index files so a batch job
    on this machine can replace them (Windows refuses otherwise); the next
    query reopens them. Returns how many views were closed."""
    n = 0
    with _INDEX_LOCK:
        for key in [k for k in _indexes if not k[1]]:
            idx = _indexes.pop(key, None)
            if idx is not None:
                idx.close()
                n += 1
    return n


@_reading
@_serialized
def record_spend(
    con: sqlite3.Connection,
    *,
    step: str,
    model: str,
    usage: dict[str, Any] | None = None,
    usd: float = 0.0,
    doc_id: int | None = None,
    run: str | None = None,
) -> float:
    """One paid call in the ledger (``spend``), with the money at the
    price of this moment. Returns what it cost. A call that cost nothing
    and moved no tokens is not written: the ledger is what was paid."""
    u = usage or {}
    tokens = {
        "input_tokens": int(u.get("input_tokens", 0) or 0),
        "output_tokens": int(u.get("output_tokens", 0) or 0),
        "cached_tokens": int(
            (u.get("cache_read_input_tokens") or 0) + (u.get("cached_tokens") or 0)
        ),
    }
    if not usd and not any(tokens.values()):
        return 0.0
    con.execute(
        "INSERT INTO spend (at, step, model, doc_id, run, input_tokens,"
        " output_tokens, cached_tokens, usd) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            now(),
            step,
            model,
            doc_id,
            run,
            tokens["input_tokens"],
            tokens["output_tokens"],
            tokens["cached_tokens"],
            round(float(usd), 6),
        ),
    )
    con.commit()
    return round(float(usd), 6)


@_reading
def spent_usd(con: sqlite3.Connection, since: str) -> float:
    """What the paid steps have cost since a timestamp (``store.now()``
    shape, so a day is ``2026-09-22T00:00:00Z``)."""
    row = con.execute(
        "SELECT coalesce(sum(usd), 0) FROM spend WHERE at >= ?", (since,)
    ).fetchone()
    return round(float(row[0] or 0.0), 6)


@_reading
def spending(
    con: sqlite3.Connection, *, since: str = "", limit: int = 20
) -> dict[str, Any]:
    """The ledger read three ways: the total, what each step and each
    model cost, and the last calls. What the Jobs view shows."""
    where, args = ("WHERE at >= ?", (since,)) if since else ("", ())
    by_step = [
        {"step": r[0], "usd": round(float(r[1]), 6), "calls": int(r[2])}
        for r in con.execute(
            f"SELECT step, sum(usd), count(*) FROM spend {where}"
            " GROUP BY step ORDER BY sum(usd) DESC",
            args,
        )
    ]
    by_model = [
        {"model": r[0], "usd": round(float(r[1]), 6), "calls": int(r[2])}
        for r in con.execute(
            f"SELECT model, sum(usd), count(*) FROM spend {where}"
            " GROUP BY model ORDER BY sum(usd) DESC",
            args,
        )
    ]
    recent = [
        dict(r)
        for r in con.execute(
            f"SELECT at, step, model, doc_id, run, input_tokens, output_tokens,"
            f" cached_tokens, usd FROM spend {where} ORDER BY id DESC LIMIT ?",
            (*args, int(limit)),
        )
    ]
    total = sum(x["usd"] for x in by_step)
    return {
        "usd": round(total, 6),
        "calls": sum(x["calls"] for x in by_step),
        "by_step": by_step,
        "by_model": by_model,
        "recent": recent,
    }


def data_version(con: sqlite3.Connection) -> int:
    """Changes whenever another connection commits (``PRAGMA data_version``):
    the cheap "did anything change" signal the UI polls. Serialized like
    every other use of the door's one connection: the endpoints run in a
    thread pool and a connection's cursor is not shareable."""
    return int(con.execute("PRAGMA data_version").fetchone()[0])


@_reading
def running_of(
    con: sqlite3.Connection, names: tuple[str, ...]
) -> dict[str, Any] | None:
    """The newest running job of one of these names: ``name``, ``done``,
    ``total``, ``note``. What the UI's banner says while the door is busy
    with a maintenance pass."""
    if not names:
        return None
    marks = ",".join("?" * len(names))
    row = con.execute(
        f"SELECT name, done, total, note FROM jobs WHERE status = 'running'"
        f" AND name IN ({marks}) ORDER BY started_at DESC LIMIT 1",
        names,
    ).fetchone()
    return dict(row) if row else None


@_reading
def running_jobs(con: sqlite3.Connection) -> int:
    return int(
        con.execute("SELECT count(*) FROM jobs WHERE status = 'running'").fetchone()[0]
    )


# ------------------------------------------------------ capture requests
#
# What the door could not fetch and the browser extension can (migration
# 40): kept as a request, asked for by the extension, finished by it.

REQUEST_TRIES = 3  # failed tries of the extension before a request is failed
REQUEST_FIELDS = (
    "id, url, title, domains, tags, by, note, why, state, tries,"
    " last_error, doc_id, asked_at, done_at"
)


def _request_row(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    out["domains"] = json.loads(out["domains"]) if out.get("domains") else None
    out["tags"] = json.loads(out["tags"]) if out.get("tags") else None
    return out


@_serialized
def ask_extension(
    con: sqlite3.Connection,
    url: str,
    why: str,
    *,
    title: str | None = None,
    domains: list[str] | None = None,
    tags: list[str] | None = None,
    by: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Keep a capture the door could not fetch for the extension: the
    waiting request of that URL, made when there is none (the latest
    ``why``, title and domains win)."""
    con.execute(
        "INSERT INTO capture_requests (url, title, domains, tags, by, note, why)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(url) WHERE state = 'waiting' DO UPDATE SET"
        " why = excluded.why, title = COALESCE(excluded.title, title),"
        " domains = COALESCE(excluded.domains, domains),"
        " tags = COALESCE(excluded.tags, tags)",
        (
            url,
            title,
            json.dumps(domains) if domains else None,
            json.dumps(tags) if tags else None,
            by,
            note,
            why,
        ),
    )
    con.commit()
    row = con.execute(
        f"SELECT {REQUEST_FIELDS} FROM capture_requests"
        " WHERE url = ? AND state = 'waiting'",
        (url,),
    ).fetchone()
    return _request_row(row)


@_reading
def capture_requests(
    con: sqlite3.Connection, *, state: str = "waiting", limit: int = 20
) -> list[dict[str, Any]]:
    """The requests of one state, oldest first: what the extension fetches
    next (``waiting``), or what it finished."""
    rows = con.execute(
        f"SELECT {REQUEST_FIELDS} FROM capture_requests WHERE state = ?"
        " ORDER BY id LIMIT ?",
        (state, max(1, min(limit, LIST_PAGE))),
    ).fetchall()
    return [_request_row(r) for r in rows]


@_serialized
def finish_request(
    con: sqlite3.Connection,
    request_id: int,
    *,
    doc_id: int | None = None,
    error: str | None = None,
    drop: bool = False,
) -> dict[str, Any]:
    """What became of a request: ``done`` with the document the extension
    uploaded, ``dropped`` when a person or the extension gives it up, or a
    failed try (``error``), which keeps it waiting until ``REQUEST_TRIES``
    and then fails it. KeyError for an unknown request, ValueError for one
    no longer waiting or a document that does not exist."""
    row = con.execute(
        "SELECT state, tries FROM capture_requests WHERE id = ?", (request_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"no capture request {request_id}")
    if row["state"] != "waiting":
        raise ValueError(f"capture request {request_id} is {row['state']}")
    if doc_id is not None:
        if not con.execute(
            "SELECT 1 FROM documents WHERE id = ?", (doc_id,)
        ).fetchone():
            raise ValueError(f"no such document: {doc_id}")
        con.execute(
            f"UPDATE capture_requests SET state = 'done', doc_id = ?, done_at = {_NOW}"
            " WHERE id = ?",
            (doc_id, request_id),
        )
    elif drop:
        con.execute(
            f"UPDATE capture_requests SET state = 'dropped', done_at = {_NOW}"
            " WHERE id = ?",
            (request_id,),
        )
    else:
        tries = int(row["tries"]) + 1
        state = "failed" if tries >= REQUEST_TRIES else "waiting"
        con.execute(
            "UPDATE capture_requests SET tries = ?, last_error = ?, state = ?,"
            f" done_at = CASE WHEN ? = 'failed' THEN {_NOW} END WHERE id = ?",
            (
                tries,
                error or "the extension could not fetch it",
                state,
                state,
                request_id,
            ),
        )
    con.commit()
    got = con.execute(
        f"SELECT {REQUEST_FIELDS} FROM capture_requests WHERE id = ?", (request_id,)
    ).fetchone()
    return _request_row(got)


# ---------------------------------------------------------------- videos
# What the `videos` role fetches (migration 81, prax.capture.videos): the
# addresses that name many (a channel, a playlist) and the videos.

VIDEO_TRIES = 5  # failed tries of one video before it is failed for good
VIDEO_WAIT_HOURS = (1, 6, 24, 72)  # after the first failed try, the second, …
FOLLOW_HOURS = 24  # a followed source is listed again after this long
# readings of fetched videos that may wait before the next one of a list
# is handed out: a channel arrives at the pace its pictures are read, and
# never stands in front of the library's other work by the hundred
VIDEOS_AHEAD = 4


def _later(hours: float) -> str:
    from datetime import timedelta

    return (datetime.now(UTC) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _listed(text: str | None) -> list[str] | None:
    return json.loads(text) if text else None


def _as_json(items: list[str] | None) -> str | None:
    return json.dumps(items) if items else None


def _video_row(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    out["domains"], out["tags"] = _listed(out["domains"]), _listed(out["tags"])
    return out


def _videos_held(con: sqlite3.Connection) -> dict[tuple[str, str], int]:
    """The live documents that are videos, by site and id there; the newest
    of a video held twice."""
    return {
        (str(r[0]), str(r[1])): int(r[2])
        for r in con.execute(
            "SELECT json_extract(meta, '$.video.provider'),"
            " json_extract(meta, '$.video.id'), id FROM documents"
            f" WHERE json_extract(meta, '$.video.id') IS NOT NULL AND {LIVE}"
            " ORDER BY id"
        )
    }


@_serialized
def add_video_source(
    con: sqlite3.Connection,
    url: str,
    *,
    domains: list[str] | None = None,
    tags: list[str] | None = None,
    by: str | None = None,
    follow: bool = False,
) -> dict[str, Any]:
    """An address that names many videos, to be listed (again) now. Asked
    again it keeps one row; domains and tags given now replace the old."""
    con.execute(
        "INSERT INTO video_sources (url, domains, tags, by, follow)"
        " VALUES (?, ?, ?, ?, ?) ON CONFLICT(url) DO UPDATE SET"
        " domains = COALESCE(excluded.domains, domains),"
        " tags = COALESCE(excluded.tags, tags), follow = excluded.follow,"
        " state = 'waiting', tries = 0, last_error = NULL, next_at = NULL",
        (url, _as_json(domains), _as_json(tags), by, int(follow)),
    )
    con.commit()
    row = con.execute("SELECT * FROM video_sources WHERE url = ?", (url,)).fetchone()
    return _video_row(row)


@_serialized
def want_videos(
    con: sqlite3.Connection,
    entries: list[dict[str, Any]],
    *,
    source_id: int | None = None,
    domains: list[str] | None = None,
    tags: list[str] | None = None,
    by: str | None = None,
    again: bool = False,
) -> dict[str, Any]:
    """Ask for videos (``site``, ``key``, ``url``, and ``title`` and
    ``duration`` where known): how many were ``added``, are ``held`` by the
    library already or ``known`` to the queue, and the queue's ``ids``.
    ``again`` asks for a held one too, whose new copy replaces the old, and
    for one that failed or was dropped."""
    held = _videos_held(con)
    out: dict[str, Any] = {"added": 0, "held": 0, "known": 0, "ids": []}
    for e in entries:
        site, key = str(e["site"]), str(e["key"])
        row = con.execute(
            "SELECT id, state FROM videos WHERE site = ? AND key = ?", (site, key)
        ).fetchone()
        have = held.get((site, key))
        if have is not None and not again:
            out["held"] += 1
            out["doc_id"] = have
            continue
        if row is not None and not again and row["state"] != "done":
            out["known"] += 1
            out["ids"].append(int(row["id"]))
            continue
        cur = con.execute(
            "INSERT INTO videos (site, key, url, title, duration, source_id,"
            " domains, tags, by, again) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(site, key) DO UPDATE SET state = 'waiting', tries = 0,"
            " last_error = NULL, next_at = NULL, done_at = NULL,"
            " again = excluded.again, by = excluded.by,"
            " domains = COALESCE(excluded.domains, domains),"
            " tags = COALESCE(excluded.tags, tags) RETURNING id",
            (
                site,
                key,
                str(e["url"]),
                e.get("title"),
                int(e["duration"]) if e.get("duration") else None,
                source_id,
                _as_json(domains),
                _as_json(tags),
                by,
                int(again),
            ),
        )
        out["ids"].append(int(cur.fetchone()[0]))
        out["added"] += 1
    con.commit()
    return out


@_reading
def next_video_source(con: sqlite3.Connection) -> dict[str, Any] | None:
    """The source to list now: one asked for, or a followed one whose day
    has come round."""
    row = con.execute(
        "SELECT * FROM video_sources WHERE (state = 'waiting' OR"
        " (state = 'listed' AND follow = 1)) AND coalesce(next_at, '') <= ?"
        " ORDER BY state = 'listed', id LIMIT 1",
        (now(),),
    ).fetchone()
    return _video_row(row) if row else None


@_reading
def next_videos(con: sqlite3.Connection, limit: int = 1) -> list[dict[str, Any]]:
    """The videos to fetch next: those a person asked for one by one, then
    the lists' in their order. A list's videos wait while ``VIDEOS_AHEAD``
    readings of videos do."""
    behind = con.execute(
        "SELECT count(*) FROM readings r JOIN documents d ON d.id = r.doc_id"
        " WHERE r.state = 'requested' AND r.extractor IN ('figures', 'polish')"
        " AND json_extract(d.meta, '$.video') IS NOT NULL"
    ).fetchone()[0]
    rows = con.execute(
        "SELECT * FROM videos WHERE state = 'waiting' AND coalesce(next_at, '') <= ?"
        " AND (source_id IS NULL OR ?) ORDER BY source_id IS NOT NULL, id LIMIT ?",
        (now(), behind < VIDEOS_AHEAD, max(1, limit)),
    ).fetchall()
    return [_video_row(r) for r in rows]


@_serialized
def source_listed(
    con: sqlite3.Connection,
    source_id: int,
    *,
    found: int | None = None,
    title: str | None = None,
    error: str | None = None,
    gone: bool = False,
    wait_hours: float | None = None,
) -> None:
    """A source's list was read (``found``), or could not be (``error``):
    tried again later, and failed for good after ``VIDEO_TRIES`` or when
    it is ``gone``; put off for ``wait_hours`` as a video is."""
    if error is None:
        con.execute(
            "UPDATE video_sources SET state = 'listed', tries = 0, last_error = NULL,"
            f" listed_at = {_NOW}, next_at = ?, found = ?, title = COALESCE(?, title)"
            " WHERE id = ?",
            (_later(FOLLOW_HOURS), found, title, source_id),
        )
    elif wait_hours is not None:
        con.execute(
            "UPDATE video_sources SET next_at = ?, last_error = ? WHERE id = ?",
            (_later(wait_hours), error[:500], source_id),
        )
    else:
        row = con.execute(
            "SELECT tries FROM video_sources WHERE id = ?", (source_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"no video source {source_id}")
        tries, state, next_at = _tried(int(row["tries"]), gone)
        con.execute(
            "UPDATE video_sources SET tries = ?, state = ?, next_at = ?,"
            " last_error = ? WHERE id = ?",
            (tries, state, next_at, error[:500], source_id),
        )
    con.commit()


def _tried(tries: int, gone: bool) -> tuple[int, str, str]:
    """After one more failed try: the count, the state, and the moment of
    the next."""
    tries += 1
    failed = gone or tries >= VIDEO_TRIES
    hours = VIDEO_WAIT_HOURS[min(tries, len(VIDEO_WAIT_HOURS)) - 1]
    return tries, "failed" if failed else "waiting", _later(hours)


@_serialized
def video_done(
    con: sqlite3.Connection,
    video_id: int,
    *,
    doc_id: int | None = None,
    title: str | None = None,
    note: str | None = None,
    error: str | None = None,
    gone: bool = False,
    wait_hours: float | None = None,
) -> str:
    """What became of a video: ``done`` with its document; a failed try
    (``error``), tried again after a while and failed for good after
    ``VIDEO_TRIES`` or at once when it is ``gone`` (private, taken down);
    or put off for ``wait_hours`` with no try counted, when the site
    refused prax and not the video. Returns the state it is in."""
    row = con.execute(
        "SELECT state, tries FROM videos WHERE id = ?", (video_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"no video {video_id} in the queue")
    if row["state"] == "dropped" and doc_id is None:
        return "dropped"  # a person gave it up while it was tried
    if doc_id is not None:
        con.execute(
            "UPDATE videos SET state = 'done', doc_id = ?, note = ?, again = 0,"
            " title = COALESCE(?, title),"
            f" last_error = NULL, next_at = NULL, done_at = {_NOW} WHERE id = ?",
            (doc_id, note, title, video_id),
        )
        state = "done"
    elif wait_hours is not None:
        con.execute(
            "UPDATE videos SET next_at = ?, last_error = ? WHERE id = ?",
            (_later(wait_hours), (error or "")[:500], video_id),
        )
        state = "waiting"
    else:
        tries, state, next_at = _tried(int(row["tries"]), gone)
        con.execute(
            "UPDATE videos SET tries = ?, state = ?, next_at = ?, last_error = ?"
            " WHERE id = ?",
            (
                tries,
                state,
                next_at,
                (error or "it could not be fetched")[:500],
                video_id,
            ),
        )
    con.commit()
    return state


@_reading
def get_video(con: sqlite3.Connection, video_id: int) -> dict[str, Any]:
    """One row of the queue."""
    row = con.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
    if row is None:
        raise NotFound(f"no video {video_id} in the queue")
    return _video_row(row)


@_reading
def earlier_copies(
    con: sqlite3.Connection, site: str, key: str, doc_id: int
) -> list[int]:
    """The live documents of this video other than ``doc_id``: what a copy
    fetched again replaces."""
    return [
        int(r[0])
        for r in con.execute(
            "SELECT id FROM documents WHERE json_extract(meta, '$.video.provider') = ?"
            f" AND json_extract(meta, '$.video.id') = ? AND id <> ? AND {LIVE}",
            (site, key, doc_id),
        )
    ]


@_reading
def video_queue(
    con: sqlite3.Connection, *, state: str | None = None, limit: int = 20
) -> dict[str, Any]:
    """The queue as a person looks at it: a count a state, the sources with
    theirs, and the videos of one state (the ones fetched last, the failed
    with why)."""
    counts = {
        str(r[0]): int(r[1])
        for r in con.execute("SELECT state, count(*) FROM videos GROUP BY 1")
    }
    sources = []
    for r in con.execute("SELECT * FROM video_sources ORDER BY id").fetchall():
        row = _video_row(r)
        row["videos"] = {
            str(s): int(n)
            for s, n in con.execute(
                "SELECT state, count(*) FROM videos WHERE source_id = ? GROUP BY 1",
                (r["id"],),
            )
        }
        sources.append(row)
    order = "id" if state == "waiting" else "coalesce(done_at, next_at, asked_at) DESC"
    rows = con.execute(
        "SELECT * FROM videos WHERE state = coalesce(?, state)"
        f" ORDER BY {order} LIMIT ?",
        (state, max(1, min(limit, LIST_PAGE))),
    ).fetchall()
    return {
        "counts": counts,
        "sources": sources,
        "videos": [_video_row(r) for r in rows],
    }


@_serialized
def change_videos(
    con: sqlite3.Connection,
    action: str,
    *,
    video_id: int | None = None,
    source_id: int | None = None,
) -> int:
    """``retry`` what failed or was dropped, or ``drop`` what waits: one
    video, a source's, or all. A dropped source is not listed again.
    Returns how many videos changed."""
    if action not in ("retry", "drop"):
        raise ValueError(f"unknown action {action!r}: retry or drop")
    where, args = "1 = 1", []
    if video_id is not None:
        where, args = "id = ?", [video_id]
    elif source_id is not None:
        where, args = "source_id = ?", [source_id]
    if action == "retry":
        # all of them: the failed, never what a person dropped by the hundred
        states = "('failed', 'dropped')" if args else "('failed')"
        cur = con.execute(
            "UPDATE videos SET state = 'waiting', tries = 0, next_at = NULL"
            f" WHERE {where} AND (state IN {states} OR"
            " (state = 'waiting' AND next_at IS NOT NULL))",
            args,
        )
        if video_id is None:
            con.execute(
                "UPDATE video_sources SET state = 'waiting', tries = 0, next_at = NULL"
                " WHERE state = 'failed' AND id = coalesce(?, id)",
                (source_id,),
            )
    else:
        cur = con.execute(
            f"UPDATE videos SET state = 'dropped' WHERE {where} AND state = 'waiting'",
            args,
        )
        if source_id is not None:
            con.execute(
                "UPDATE video_sources SET follow = 0, state = 'listed' WHERE id = ?",
                (source_id,),
            )
    con.commit()
    return cur.rowcount
