"""What waits for a decision: the review queue of facts that did not fit,
and the candidate pairs of entity resolution."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from prax.graph import ontology

from ..base import _NOW, LIVE, NotFound, _reading, _serialized, hidden_documents

# who offers a pair a person must decide, not a worker's computation: an
# acronym with rival meanings and one of them (``resolution._rival_abbreviations``).
# A worker's run of a type replaces its own pairs, never these, and these
# do not say when a type was last computed.
OFFERED = "abbreviation"


@_serialized
def replace_entity_candidates(
    con: sqlite3.Connection,
    etype: str,
    pairs: list[tuple[int, int, float]],
    *,
    producer: str,
) -> int:
    """A worker's likely pairs for one type replace the type's earlier
    undecided ones: an unordered pair each (``a < b``) with the cosine of
    the two names. Pairs naming an entity that is not of that type, or no
    longer unmerged, are left out; a pair already decided keeps its
    decision (the question cost money once)."""
    ids = {
        int(r["id"])
        for r in con.execute(
            "SELECT id FROM entities WHERE type = ? AND canonical_id IS NULL", (etype,)
        )
    }
    rows = []
    for x, y, score in pairs:
        a, b = (int(x), int(y)) if int(x) < int(y) else (int(y), int(x))
        if a != b and a in ids and b in ids:
            rows.append((a, b, etype, float(score), producer))
    con.execute(
        "DELETE FROM entity_candidates WHERE type = ? AND decided IS NULL"
        " AND producer != ?",
        (etype, OFFERED),
    )
    con.executemany(
        "INSERT OR IGNORE INTO entity_candidates (a, b, type, score, producer, at)"
        f" VALUES (?, ?, ?, ?, ?, {_NOW})",
        rows,
    )
    con.commit()
    return len(rows)


@_serialized
def decide_candidates(
    con: sqlite3.Connection, pairs: list[tuple[int, int]], *, by: str
) -> int:
    """An adjudicator (a model, a person) said these pairs are different
    things: marked so, they leave the plan and are not asked about again."""
    rows = [
        ((min(a, b), max(a, b)), by) for a, b in ((int(x), int(y)) for x, y in pairs)
    ]
    before = con.total_changes
    # ``at`` stays the computation's time: it is what says a type is due
    con.executemany(
        "UPDATE entity_candidates SET decided = 'different', decided_by = ?"
        " WHERE a = ? AND b = ? AND decided IS NULL",
        [(who, a, b) for (a, b), who in rows],
    )
    n = con.total_changes - before
    con.commit()
    return n


@_serialized
def score_candidates(
    con: sqlite3.Connection, scores: list[tuple[int, int, float]], *, by: str
) -> int:
    """A model's calibrated probability that each pair is one thing, kept
    on the undecided pair: the adjudicate step does not hand a scored pair
    out again, and the review page can show the number."""
    before = con.total_changes
    con.executemany(
        "UPDATE entity_candidates SET p_same = ?, p_by = ?"
        " WHERE a = ? AND b = ? AND decided IS NULL",
        [
            (float(p), by, min(int(x), int(y)), max(int(x), int(y)))
            for x, y, p in scores
        ],
    )
    n = con.total_changes - before
    con.commit()
    return n


@_reading
def scored_pairs(con: sqlite3.Connection) -> set[tuple[int, int]]:
    """The undecided pairs a model has already put a number on."""
    return {
        (int(r[0]), int(r[1]))
        for r in con.execute(
            "SELECT a, b FROM entity_candidates"
            " WHERE decided IS NULL AND p_same IS NOT NULL"
        )
    }


@_reading
def pairs_decided(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """The candidate pairs a person decided, with both names as they are now
    and whether they are the same (``prax bench``, the pairs)."""
    rows = con.execute(
        "SELECT c.a, c.b, c.type, c.decided, ea.name AS name_a, eb.name AS name_b"
        " FROM entity_candidates c JOIN entities ea ON ea.id = c.a"
        " JOIN entities eb ON eb.id = c.b WHERE c.decided_by = 'human'"
        " ORDER BY c.a, c.b"
    )
    return [{**dict(r), "same": r["decided"] == "same"} for r in rows]


@_reading
def resolution_stamp(con: sqlite3.Connection) -> tuple[Any, ...]:
    """What a resolution plan reads, as a value that moves when it does: the
    undecided pairs, the unmerged entities and the newest entity and label
    (a rename writes one). Not the edges, which move a survivor's degree
    with every extraction; a holder of a plan bounds that by its age.
    Some 25 ms, against the plan's 3 s (2026-10-18)."""
    pairs = con.execute(
        "SELECT count(*), max(rowid), count(p_same) FROM entity_candidates"
        " WHERE decided IS NULL AND held IS NULL"
    ).fetchone()
    ents = con.execute(
        "SELECT count(*) FROM entities WHERE canonical_id IS NULL"
    ).fetchone()
    newest = con.execute(
        "SELECT (SELECT max(id) FROM entities), (SELECT max(id) FROM entity_labels)"
    ).fetchone()
    return (*pairs, ents[0], *newest)


def entity_candidates(
    con: sqlite3.Connection, etype: str | None = None
) -> list[dict[str, Any]]:
    """The likely pairs a worker left and nobody has decided, highest
    cosine first, with both names; a pair one of whose entities has been
    merged since is skipped (it was decided, or is moot)."""
    rows = con.execute(
        "SELECT c.a, c.b, c.type, c.score, c.producer, c.at,"
        " ea.name AS a_name, eb.name AS b_name"
        " FROM entity_candidates c"
        " JOIN entities ea ON ea.id = c.a JOIN entities eb ON eb.id = c.b"
        " WHERE ea.canonical_id IS NULL AND eb.canonical_id IS NULL"
        " AND c.decided IS NULL AND c.held IS NULL"
        + (" AND c.type = ?" if etype else "")
        + " ORDER BY c.score DESC, c.a, c.b",
        (etype,) if etype else (),
    ).fetchall()
    return [dict(r) for r in rows]


# a merge reaches far when an entity carries this many live edges: half the
# library's entities carry one, 99% at most 32, the largest 2,758 (2026-10-03)
HUB_EDGES = 100


@_reading
def merge_risk(con: sqlite3.Connection, keep: int, drop: int) -> str | None:
    """Why an automatic merge of these two should wait for a person, or
    None (after Utopia's execution gate): either carries ``HUB_EDGES`` live
    edges or more, so a wrong merge would move many facts; or one of the
    person's pages says something about it. Edges a rule derived would be
    a third reason, when there are any (stage AN)."""
    for side in (keep, drop):
        live = con.execute(
            "SELECT (SELECT count(*) FROM edges WHERE src = ? AND valid_to IS NULL)"
            " + (SELECT count(*) FROM edges WHERE dst = ? AND valid_to IS NULL)",
            (side, side),
        ).fetchone()[0]
        if live >= HUB_EDGES:
            return f"entity {side} carries {live} live edges"
    on_page = con.execute(
        "SELECT e.src, e.dst FROM edges e JOIN pages p ON p.doc_id = e.source_doc"
        " WHERE e.valid_to IS NULL AND (e.src IN (?, ?) OR e.dst IN (?, ?)) LIMIT 1",
        (keep, drop, keep, drop),
    ).fetchone()
    if on_page:
        return "a page says something about it"
    return None


@_serialized
def hold_candidate(con: sqlite3.Connection, x: int, y: int, reason: str) -> bool:
    """The pair waits for a person: out of the automatic adjudicator's
    list, at the head of the Review page's, with the reason."""
    a, b = (x, y) if x < y else (y, x)
    cur = con.execute(
        "UPDATE entity_candidates SET held = ?"
        " WHERE a = ? AND b = ? AND decided IS NULL",
        (reason, a, b),
    )
    con.commit()
    return cur.rowcount > 0


@_serialized
def offer_candidates(
    con: sqlite3.Connection, pairs: list[tuple[int, int, str, float, str]]
) -> int:
    """Pairs only a person decides: (entity, entity, type, score, why),
    held at the head of the Review page's "same thing?" list with the
    reason, out of every model's list. A pair decided before stays
    decided; a worker's undecided pair is held with the reason. Returns
    the pairs newly offered or held."""
    before = con.total_changes
    for x, y, etype, score, why in pairs:
        a, b = (int(x), int(y)) if int(x) < int(y) else (int(y), int(x))
        if a == b:
            continue
        con.execute(
            "INSERT OR IGNORE INTO entity_candidates"
            " (a, b, type, score, producer, at, held)"
            f" VALUES (?, ?, ?, ?, ?, {_NOW}, ?)",
            (a, b, etype, float(score), OFFERED, why),
        )
        con.execute(
            "UPDATE entity_candidates SET held = ?"
            " WHERE a = ? AND b = ? AND decided IS NULL AND held IS NULL",
            (why, a, b),
        )
    n = con.total_changes - before
    con.commit()
    return n


def candidate_runs(con: sqlite3.Connection) -> dict[str, str]:
    """When each type's likely pairs were last computed (its newest row's
    stamp, a worker's); a type with no pairs left has no entry."""
    rows = con.execute(
        "SELECT type, max(at) AS at FROM entity_candidates WHERE producer != ?"
        " GROUP BY type",
        (OFFERED,),
    ).fetchall()
    return {str(r["type"]): str(r["at"]) for r in rows}


@_serialized
def queue_review(
    con: sqlite3.Connection,
    *,
    src: str,
    src_type: str | None,
    rel: str,
    dst: str,
    dst_type: str | None,
    reason: str,
    source_doc: int | None = None,
    evidence: str | None = None,
    ontology_version: str | None = None,
) -> int:
    """Park a triple that does not fit the ontology (invariant 9): it is
    kept for a person to decide, never written to the graph."""
    version = ontology_version or ontology.current().version
    cur = con.execute(
        "INSERT INTO review_queue (source_doc, src, src_type, rel, dst, dst_type,"
        " evidence, reason, ontology_version) VALUES (?,?,?,?,?,?,?,?,?)",
        (source_doc, src, src_type, rel, dst, dst_type, evidence, reason, version),
    )
    con.commit()
    return int(cur.lastrowid or 0)


def _review_where(
    open_only: bool, rel: str | None, unmapped: bool | None
) -> tuple[str, list[Any]]:
    """The filter shared by listing, counting and bulk resolution: open
    items only, a relation, and whether the item is an ``unmapped`` triple
    (no types, the model's own relation name) or a typed misfit."""
    clauses: list[str] = []
    args: list[Any] = []
    if open_only:
        clauses.append("resolved_at IS NULL")
    if rel:
        clauses.append("lower(rel) = ?")
        args.append(rel.lower())
    if unmapped is True:
        clauses.append("reason LIKE 'unmapped:%'")
    elif unmapped is False:
        clauses.append("reason NOT LIKE 'unmapped:%'")
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", args


@_reading
def list_review(
    con: sqlite3.Connection,
    *,
    open_only: bool = True,
    limit: int = 100,
    offset: int = 0,
    rel: str | None = None,
    unmapped: bool | None = None,
) -> list[dict[str, Any]]:
    where, args = _review_where(open_only, rel, unmapped)
    rows = con.execute(
        f"SELECT * FROM review_queue{where} ORDER BY id LIMIT ? OFFSET ?",
        (*args, limit, offset),
    ).fetchall()
    return [dict(r) for r in rows]


@_reading
def count_review(
    con: sqlite3.Connection,
    *,
    open_only: bool = True,
    rel: str | None = None,
    unmapped: bool | None = None,
) -> int:
    where, args = _review_where(open_only, rel, unmapped)
    row = con.execute(f"SELECT count(*) FROM review_queue{where}", args).fetchone()
    return int(row[0])


@_serialized
def resolve_review_many(
    con: sqlite3.Connection,
    resolution: str,
    *,
    rel: str | None = None,
    unmapped: bool | None = None,
) -> int:
    """Close every open item matching the filter; returns how many."""
    if resolution not in ("linked", "dropped", "ontology"):
        raise ValueError("resolution must be linked, dropped or ontology")
    where, args = _review_where(True, rel, unmapped)
    cur = con.execute(
        f"UPDATE review_queue SET resolved_at = {_NOW}, resolution = ?{where}",
        (resolution, *args),
    )
    con.commit()
    return cur.rowcount


@_reading
def get_review(con: sqlite3.Connection, review_id: int) -> dict[str, Any] | None:
    row = con.execute(
        "SELECT * FROM review_queue WHERE id = ?", (review_id,)
    ).fetchone()
    return dict(row) if row else None


@_serialized
def retype_review(
    con: sqlite3.Connection, review_id: int, src_type: str, dst_type: str
) -> None:
    """Write the types a model (or a person) gave an untyped item onto
    it, the item staying open: a typed misfit now, which the rules and a
    replay against a later ontology work on, and which the typing pass
    does not put to the model again."""
    con.execute(
        "UPDATE review_queue SET src_type = ?, dst_type = ?"
        " WHERE id = ? AND resolved_at IS NULL",
        (src_type, dst_type, review_id),
    )
    con.commit()


# how long a resolved review item is kept (the user, 2026-09-30): a month
# to reopen a drop clicked by mistake. A linked item's record is its
# edge, and a dropped one was mostly superseded by a later reading
REVIEW_KEEP_DAYS = 30


@_serialized
def forget_resolved_reviews(
    con: sqlite3.Connection, *, days: int = REVIEW_KEEP_DAYS
) -> int:
    """Delete the review items resolved more than ``days`` ago; the open
    ones are never touched. Returns how many went."""
    cur = con.execute(
        "DELETE FROM review_queue WHERE resolved_at IS NOT NULL"
        " AND resolved_at < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)",
        (f"-{int(days)} days",),
    )
    con.commit()
    return int(cur.rowcount)


@_serialized
def reopen_reviews(
    con: sqlite3.Connection, ids: list[int], *, resolution: str = "dropped"
) -> int:
    """Open again the items given that were closed as ``resolution``: a
    drop by mistake undone (the references pass dropped other passes'
    items from 2026-09-20 to 10-04). An item another of the same triple
    is open for again is left closed; returns how many opened."""
    done = 0
    for start in range(0, len(ids), 500):
        part = ids[start : start + 500]
        marks = ",".join("?" * len(part))
        cur = con.execute(
            "UPDATE review_queue SET resolution = NULL, resolved_at = NULL"
            f" WHERE id IN ({marks}) AND resolution = ?"
            " AND NOT EXISTS (SELECT 1 FROM review_queue o WHERE o.resolution IS NULL"
            " AND o.source_doc IS review_queue.source_doc AND o.src = review_queue.src"
            " AND o.rel = review_queue.rel AND o.dst = review_queue.dst)",
            [*part, resolution],
        )
        done += cur.rowcount
    con.commit()
    return done


@_serialized
def resolve_review(con: sqlite3.Connection, review_id: int, resolution: str) -> None:
    """Close a review item: ``linked`` (written as an edge by hand),
    ``dropped`` or ``ontology`` (the ontology grew to fit it)."""
    if resolution not in ("linked", "dropped", "ontology"):
        raise ValueError("resolution must be linked, dropped or ontology")
    cur = con.execute(
        f"UPDATE review_queue SET resolved_at = {_NOW}, resolution = ? WHERE id = ?",
        (resolution, review_id),
    )
    if cur.rowcount == 0:
        raise NotFound(f"no such review item: {review_id}")
    con.commit()


DROP_EXAMPLES = 3  # examples kept per reason in the library's account


@_reading
def extraction_drops(con: sqlite3.Connection) -> dict[str, Any]:
    """What the extractions left out without a review item, over the
    library: each reason with its count, the documents it happened in and
    a few examples (``meta.extraction.drops``, written by
    ``graph.extraction.apply``). Beside the review queue, which holds what
    a person may still decide; these were never offered. A document
    hidden from the viewer is not counted (the wall)."""
    hidden = hidden_documents(con)
    reasons: dict[str, dict[str, Any]] = {}
    for doc_id, raw in con.execute(
        "SELECT id, json_extract(meta, '$.extraction.drops') FROM documents"
        " WHERE json_extract(meta, '$.extraction.drops') IS NOT NULL"
        f" AND {LIVE}"
    ):
        if int(doc_id) in hidden:
            continue
        for reason, seen in (json.loads(raw) or {}).items():
            row = reasons.setdefault(
                reason, {"count": 0, "documents": 0, "examples": []}
            )
            row["count"] += int(seen.get("count") or 0)
            row["documents"] += 1
            if len(row["examples"]) < DROP_EXAMPLES:
                row["examples"].append(
                    {"doc_id": int(doc_id), "said": seen.get("example", "")}
                )
    total = sum(r["count"] for r in reasons.values())
    ordered = dict(sorted(reasons.items(), key=lambda kv: -kv[1]["count"]))
    return {"total": total, "reasons": ordered}
