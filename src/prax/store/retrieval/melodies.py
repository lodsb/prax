"""The melodies of read figures (plan item AZ 3, migration 80): kept by the
figure's ref with their steps and words, searched by a full-text index of
their own. The words and their alignment are the music pack's
(``prax.packs.music.melody``, ``.tunes``); here is only what is kept, and
which figures a candidate's ref is in."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Collection
from typing import Any

from ..base import (
    _guards,
    _reading,
    _scrubbed,
    _serialized,
    hidden_documents,
    live,
)

# a melody word as melody.words writes it: m, p or r, then letters and digits
_WORD = re.compile(r"m[pr][a-z0-9]+")
_REF = re.compile(r"[0-9a-f]{16,64}")  # a figure's ref: a digest, one token
# refs looked at for one search at most, a multiple of its limit: a ref no
# live figure the viewer may see shows takes no place, and the scan for
# the ones that do is bounded (the review of 2026-12-13)
SCAN = 10

# the figure chunks that hold a reading of notation, as SQL
_READ = (
    "SELECT json_extract(data, '$.ref') FROM chunks WHERE kind = 'figure'"
    " AND instr(data, '\"notation\"')"
    " AND json_extract(data, '$.notation.xml') IS NOT NULL"
)


def melody_match(words: list[str]) -> str:
    """The FTS5 match expression for these melody words, any of them: a
    word ``melody.words`` would not write is refused, so nothing else
    reaches MATCH (CLAUDE.md, "Retrieval design"). The search's, and the
    one ``eval_melody`` measures it with."""
    bad = [w for w in words if not _WORD.fullmatch(w)]
    if bad:
        raise ValueError(f"not a melody word: {bad[0]!r}")
    return " OR ".join(f'"{w}"' for w in dict.fromkeys(words))


@_serialized
def set_melodies(con: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    """Keep each figure's melody (``{ref, xml, steps, words, version}``),
    replacing the one its ref had; returns how many were kept."""
    con.executemany(
        "INSERT INTO melodies (ref, xml, steps, words, version) VALUES (?,?,?,?,?)"
        " ON CONFLICT(ref) DO UPDATE SET xml = excluded.xml,"
        " steps = excluded.steps, words = excluded.words,"
        " version = excluded.version,"
        " indexed_at = strftime('%Y-%m-%dT%H:%M:%SZ','now')",
        [(r["ref"], r["xml"], r["steps"], r["words"], r["version"]) for r in rows],
    )
    con.commit()
    return len(rows)


@_serialized
def prune_melodies(con: sqlite3.Connection) -> int:
    """Forget the melodies no figure holds a reading of any more (its
    document gone, its picture re-read as another); how many."""
    gone = con.execute(
        f"DELETE FROM melodies WHERE ref NOT IN ({_READ}"
        " AND json_extract(data, '$.ref') IS NOT NULL)"
    ).rowcount
    con.commit()
    return int(gone)


@_reading
def melodies_unindexed(con: sqlite3.Connection, version: str) -> list[dict[str, str]]:
    """The figures read into MusicXML whose ref has no melody at
    ``version``, once a ref: ``{ref, xml}``. A scan of the figure chunks,
    a third of a second at 161,739 of them (2026-12-13)."""
    rows = con.execute(
        "SELECT json_extract(c.data, '$.ref') AS ref,"
        " json_extract(c.data, '$.notation.xml') AS xml FROM chunks c"
        " WHERE c.kind = 'figure' AND instr(c.data, '\"notation\"')"
        " AND json_extract(c.data, '$.notation.xml') IS NOT NULL"
        " AND json_extract(c.data, '$.ref') IS NOT NULL"
        " AND NOT EXISTS (SELECT 1 FROM melodies m"
        "  WHERE m.ref = json_extract(c.data, '$.ref') AND m.version = ?)"
        " GROUP BY ref",
        (version,),
    ).fetchall()
    return [{"ref": str(r["ref"]), "xml": str(r["xml"])} for r in rows]


@_guards("chunk", lambda: None)
@_reading
def melody_of_figure(con: sqlite3.Connection, chunk_id: int) -> dict[str, Any] | None:
    """A figure chunk's ref and its melody's steps (``steps`` None when it
    has none), or None when the chunk is not a figure."""
    row = con.execute(
        "SELECT json_extract(data, '$.ref') FROM chunks"
        " WHERE id = ? AND kind = 'figure'",
        (chunk_id,),
    ).fetchone()
    if row is None or not row[0]:
        return None
    ref = str(row[0])
    got = con.execute("SELECT steps FROM melodies WHERE ref = ?", (ref,)).fetchone()
    return {"ref": ref, "steps": got[0] if got else None}


@_scrubbed
@_reading
def melody_candidates(
    con: sqlite3.Connection,
    words: list[str],
    *,
    limit: int = 50,
    skip_ref: str | None = None,
    refs: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """The melodies whose words best match any of ``words`` (BM25), up to
    ``limit`` refs, each in every live figure chunk the viewer may see that
    shows it: ``{ref, steps, rank, chunk_id, doc_id, caption}``, best
    first. A ref no such chunk shows is passed over before the limit, at
    most ``SCAN`` times it looked at. A word melody.words would not write
    is refused, and the match expression is built here (CLAUDE.md,
    "Retrieval design"). With ``refs``, only those pictures are searched
    (the figures of a maqam's pieces, ``pieces.figures_in``)."""
    if not words or (refs is not None and not refs):
        return []
    expr = melody_match(words)
    hidden = hidden_documents(con)
    among, args = "", [expr, skip_ref]
    if refs is not None:
        among = " AND m.ref IN (SELECT value FROM json_each(?))"
        args.append(json.dumps(sorted(refs)))
    found = con.execute(
        "SELECT m.ref, m.steps FROM melodies_fts f JOIN melodies m ON m.id = f.rowid"
        f" WHERE melodies_fts MATCH ? AND m.ref IS NOT ? AND m.steps != ''{among}"
        " ORDER BY bm25(melodies_fts) LIMIT ?",
        (*args, limit * SCAN),
    ).fetchall()
    out: list[dict[str, Any]] = []
    rank = 0
    for ref, steps in found:
        if rank >= limit:
            break
        if not _REF.fullmatch(str(ref)):
            continue
        # the chunk's text holds `figure:<ref>`, one token of the chunk index
        shown = [
            c
            for c in con.execute(
                "SELECT c.id, c.doc_id, json_extract(c.data, '$.caption')"
                " FROM chunks c JOIN documents d ON d.id = c.doc_id"
                " WHERE c.id IN"
                " (SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?)"
                " AND c.kind = 'figure' AND json_extract(c.data, '$.ref') = ?"
                f" AND {live('d')}"
                " ORDER BY c.id",
                (f'"{ref}"', ref),
            )
            if int(c[1]) not in hidden
        ]
        for c in shown:
            out.append(
                {
                    "ref": ref,
                    "steps": steps,
                    "rank": rank,
                    "chunk_id": int(c[0]),
                    "doc_id": int(c[1]),
                    "caption": str(c[2] or ""),
                }
            )
        rank += bool(shown)
    return out
