"""Tunes in the library by their melody (plan item AZ 3): the figures the
``notation`` step read, found by another figure or by a run of intervals,
in any key and at any speed.

A figure's MusicXML becomes its top line's steps and their words
(``melody``), kept by the figure's ref (``store.set_melodies``, migration
80). The notation step's take-in indexes each batch it files, and the
``melodies`` pass of ``prax maintain`` indexes the readings filed before
(``backfill``) and again after a change of ``melody.VERSION``.

``search`` asks the index for the ``CANDIDATES`` best melodies by BM25 and
orders them by ``melody.align``. A query of intervals alone (a jins, a
motif) searches the ``mp`` words and aligns without rhythm. A query's
quarter-tone notes are searched as written and as their Western readings
(``melody.query_words``), which is what a reading of maqam notation keeps.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Hashable, Sequence
from typing import Any, TypeVar

from prax import store

from . import melody

K = TypeVar("K", bound=Hashable)  # what a caller keys its candidates by

CANDIDATES = 50  # melodies the index hands to the alignment
CAPTION = 120  # characters of a figure's caption in a hit
MIN_STEPS = min(melody.SIZES)  # a query or a melody shorter has no word
# a query's steps at most: a figure's opening, as an incipit is; a run of
# intervals longer is refused. 64 steps align with the longest melody read
# (632 steps, 2026-12-13) in 10 ms, the 50 candidates in half a second;
# 5,000 intervals took 12 s on a reader's route (the review of 12-13)
MAX_QUERY = 64
# a typed run of intervals at most: a person types a phrase of 3 to 5, and
# each quarter tone in it is read three ways, words and alignment rows both
MAX_TYPED = 16
# words a query asks the index for at most: a figure's 64 steps write 366;
# 64 typed quarter tones read every way some 3,000, 0.3 s of FTS5 over 910
# melodies where 512 take 48 ms (the review of 2026-12-13)
MAX_WORDS = 512


def entry(ref: str, digest: str, xml: str) -> dict[str, Any]:
    """A figure's melody for the store. A reading with no line of
    ``MIN_STEPS`` steps, or one that does not parse, is kept with no steps
    and no words: looked at once, not again at every pass."""
    try:
        found = melody.steps(melody.from_musicxml(xml))
    except Exception:  # noqa: BLE001 - a reading no parser takes has no melody
        found = []
    if len(found) < MIN_STEPS:
        found = []
    return {
        "ref": ref,
        "xml": digest,
        "steps": melody.encode(found),
        "words": " ".join(melody.words(found)),
        "version": melody.VERSION,
    }


def index(con: sqlite3.Connection, readings: list[tuple[str, str, str]]) -> int:
    """Keep the melodies of ``(ref, digest, xml)`` readings; how many had a
    line long enough to search."""
    rows = [entry(*r) for r in readings]
    if rows:
        store.set_melodies(con, rows)
    return sum(1 for r in rows if r["steps"])


def backfill(con: sqlite3.Connection) -> dict[str, int]:
    """Forget the melodies no figure holds a reading of any more, and index
    every reading the store holds whose ref has no melody at this
    ``melody.VERSION``."""
    pruned = store.prune_melodies(con)
    due = store.melodies_unindexed(con, melody.VERSION)
    readings = []
    missing = 0
    for d in due:
        try:
            xml = store.archive_path(d["xml"]).read_text(encoding="utf-8")
        except (OSError, ValueError):
            missing += 1
            continue
        readings.append((d["ref"], d["xml"], xml))
    kept = index(con, readings)
    return {
        "due": len(due),
        "indexed": kept,
        "no_line": len(readings) - kept,
        "missing": missing,
        "pruned": pruned,
    }


def search(
    con: sqlite3.Connection,
    *,
    figure: int | None = None,
    intervals: str | None = None,
    maqam: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """The figures whose melody holds the query's, best first: ``figure``
    (a figure chunk with a melody, its first ``MAX_QUERY`` steps; itself
    left out) or ``intervals`` (quarter tones, ``melody.parse_intervals``,
    ``MAX_TYPED`` at most). Each hit is one picture,
    with every live figure that shows it: ``{figure, doc, ref, score,
    caption, also}``, ``also`` the other ``[chunk, doc]`` pairs. With
    ``maqam``, only the figures of the pieces the graph holds in it
    (``pieces.figures_in``)."""
    if (figure is None) == (intervals is None):
        raise ValueError("give a figure or intervals")
    skip = None
    if figure is not None:
        own = store.melody_of_figure(con, figure)
        if own is None:
            raise store.NotFound(f"no figure {figure}")
        if not own["steps"]:
            raise ValueError(f"figure {figure} has no melody read")
        query, rhythm, skip = melody.decode(own["steps"]), True, own["ref"]
        query = query[:MAX_QUERY]
    else:
        query, rhythm = melody.parse_intervals(intervals or ""), False
        if len(query) > MAX_TYPED:
            raise ValueError(f"a run of {MAX_TYPED} intervals at most")
    if len(query) < MIN_STEPS:
        raise ValueError(f"a melody needs {MIN_STEPS} intervals or more")
    words = query_words(query, rhythm=rhythm)
    refs = None
    if maqam is not None:
        from prax.packs.music import pieces

        refs = pieces.figures_in(con, maqam)
    found = store.melody_candidates(
        con, words, limit=CANDIDATES, skip_ref=skip, refs=refs
    )
    hits: dict[str, dict[str, Any]] = {}
    for c in found:
        hit = hits.get(c["ref"])
        if hit is not None:
            hit["also"].append([c["chunk_id"], c["doc_id"]])
            continue
        hits[c["ref"]] = {
            "figure": c["chunk_id"],
            "doc": c["doc_id"],
            "ref": c["ref"],
            "caption": " ".join(c["caption"].split())[:CAPTION],
            "also": [],
            "steps": melody.decode(c["steps"]),
        }
    ranked = []
    for ref, score in rank(
        query, [(r, h.pop("steps")) for r, h in hits.items()], rhythm=rhythm
    )[:limit]:
        hit = hits[ref] | {"score": score}
        if not hit["also"]:
            del hit["also"]
        ranked.append(hit)
    return {"steps": len(query), "candidates": len(hits), "hits": ranked}


def query_words(query: Sequence[melody.Step], *, rhythm: bool) -> list[str]:
    """The words a search asks the index for (``MAX_WORDS`` at most): the
    search's, and ``eval_melody``'s."""
    return melody.query_words(query, rhythm=rhythm, limit=MAX_WORDS)


def rank(
    query: Sequence[melody.Step],
    found: Sequence[tuple[K, Sequence[melody.Step]]],
    *,
    rhythm: bool,
) -> list[tuple[K, float]]:
    """The candidates (key, steps), in the index's order, by their score
    (``melody.align``, three places), best first; a tie keeps the index's
    order. The search's, and ``eval_melody``'s."""
    scored = [(k, round(melody.align(query, s, rhythm=rhythm), 3)) for k, s in found]
    return sorted(scored, key=lambda ks: -ks[1])
