"""The ailments of the graph: entities named after the prompt, mangled or
split names, edges that loop or point at a container, part_of the wrong
way round, functional relations with two values, slow walks, stray
ontology versions."""

from __future__ import annotations

import functools
import json
import re
import sqlite3
import time
from typing import Any

from prax.graph import ontology
from prax.text import evidence, glyphs, language, names

from ..base import (
    LIST_PAGE,
    LIVE,
    NotFound,
    _node_doc,
    _serialized,
    hidden_documents,
    media_node_name,
    rows_in,
    run_name,
)
from ..graph import (
    Edge,
    _noted_sql,
    _refresh_name,
    add_label,
    correct_edge,
    document_node,
    end_edges,
    entities_with_degree,
    entity_named_in,
    find_edges,
    functional_breaches,
    merge_entities,
    part_of_ancestry,
    part_of_suspects,
    rename_entity,
    reopen_reviews,
    set_aside_label,
    traverse_map,
)
from ..retrieval import term_documents
from .common import (
    CAP,
    _entity_rows,
    _live_edge_counts,
    _repair_entities,
    _with_edge_counts,
)

# Words a model copies out of its own prompt instead of naming a thing.
# Conservative on purpose: anything that could be a real concept in a
# library about sound, text or making ("text", "value", "subject") is left
# out, because a wrong repair costs more than an unrepaired edge.
PLACEHOLDER_NAMES = frozenset(
    {
        "source name",
        "target name",
        "entity name",
        "concept name",
        "method name",
        "tool name",
        "author name",
        "document title",
        "paper title",
        "the document",
        "the source",
        "the target",
        "name",
        "title",
        "unknown",
        "unknown author",
        "n/a",
        "na",
        "none",
        "null",
        "nil",
        "tbd",
        "todo",
        "placeholder",
        "xxx",
        "...",
        "-",
        "--",
        "?",
        "no name",
        "not specified",
        "not stated",
        "not mentioned",
        "unnamed",
        "untitled",
    }
)


# Markup and line breaks a citation importer leaves in a title, as in
# "<i>The Origins of Music</i>" or a title broken across the lines of
# the XML it came from, indentation and all.
MARKUP = re.compile(r"<[^>]{1,40}>")


MANGLED = re.compile("<[^>]{1,40}>|[" + chr(10) + chr(13) + chr(9) + "]|  ")


# A name longer than this is a whole citation or a paragraph rather than a
# name — except for a claim, which the ontology defines as a sentence.
NAME_TOO_LONG = 300


# an extractor's own wire syntax glued to a name: a line the model wrote in
# the triple format and the parser took whole — "chord dst_type=concept
# (confidence=EXTRACTED evidence=…", "no_correspondence(dst=Sundberg)"
WIRE = re.compile(
    r"\s*\(?\b(?:dst_type|src_type|triple_src|confidence|evidence|evedence|src|dst"
    r"|rel|type)\s*=.*$",
    re.IGNORECASE | re.DOTALL,
)


SENTENCE_TYPES = ("claim",)


FUNCTIONAL_SHOWN = 200  # subjects a functional-conflicts finding lists


def _backwards_part_of(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """The live ``part_of`` edges whose names say they are wrong
    (``ontology.part_of_suspect``): reversed, a misfit either way round,
    or doubtful, the verdict and its reason on each."""
    return [{**r, "id": r["edge_id"]} for r in part_of_suspects(con, limit=CAP)]


def _functional_conflicts(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """The subjects with two or more answers for a relation the ontology
    calls functional (``published_in``: a paper in one venue), each with
    its values and how many edges say each (stage AN: a constraint's
    breach is a finding for a person, never an edge). What a breach is,
    finer and coarser being one answer, is ``functional_breaches``, the
    conflicts pass's own definition."""
    ancestors = part_of_ancestry(con)
    out: list[dict[str, Any]] = []
    for rel in sorted(
        r.name for r in ontology.current().relations.values() if r.functional
    ):
        found = functional_breaches(con, rel, ancestors)
        ids = set(found)
        for breach in found.values():
            ids.update(v for edges in breach.values() for _, v, _ in edges)
        marks = ",".join("?" * len(ids))
        named = (
            {
                int(r["id"]): (r["name"], r["type"])
                for r in con.execute(
                    f"SELECT id, name, type FROM entities WHERE id IN ({marks})",
                    sorted(ids),
                )
            }
            if ids
            else {}
        )
        rows = []
        for subject, breach in found.items():
            counts: dict[int, int] = {}
            for edges in breach.values():
                for _, value, _ in edges:
                    counts[value] = counts.get(value, 0) + 1
            name, etype = named.get(subject, ("", ""))
            rows.append(
                {
                    "relation": rel,
                    "subject": name,
                    "type": etype,
                    "values": [
                        {"value": named.get(v, ("", ""))[0], "edges": n}
                        for v, n in sorted(counts.items(), key=lambda kv: kv[0])
                    ],
                }
            )
        for row in sorted(rows, key=lambda r: (r["subject"], r["type"])):
            out.append(row)
            if len(out) >= FUNCTIONAL_SHOWN:
                return out
    return out


def _placeholder_entities(con: sqlite3.Connection) -> list[dict[str, Any]]:
    marks = ",".join("?" * len(PLACEHOLDER_NAMES))
    return _entity_rows(
        con, f"lower(trim(name)) IN ({marks})", tuple(sorted(PLACEHOLDER_NAMES))
    )


def _reference_entities(con: sqlite3.Connection) -> list[dict[str, Any]]:
    # every name, as extraction tests every name: a cap of 64 characters
    # left a long "Surname et al. [12, …, 20]" dropped by the one and never
    # listed by the other (the quality review of 2026-11-11, finding 9);
    # the lexicon read once, not once a name
    lex = ontology.lexicon()
    rows = con.execute(
        "SELECT id, name, type FROM entities WHERE name GLOB '*[0-9]*'"
    ).fetchall()
    return _with_edge_counts(
        con, [r for r in rows if ontology.reference_name(r["name"] or "", lex)]
    )


def _unnamed_entities(con: sqlite3.Connection) -> list[dict[str, Any]]:
    marks = ",".join("?" * len(SENTENCE_TYPES))
    return _entity_rows(
        con,
        f"trim(name) = '' OR (length(name) > ? AND type NOT IN ({marks}))",
        (NAME_TOO_LONG, *SENTENCE_TYPES),
    )


def clean_name(name: str) -> str:
    """A name with the markup taken out and its whitespace collapsed."""
    return re.sub(r"\s+", " ", MARKUP.sub("", name)).strip()


def _mangled_names(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Only entities that are a name in their own right: an alias merged
    into another entity keeps the string it was found under, which is
    history rather than a name, and mending it would only collide with the
    clean one it already points at."""
    found = []
    for row in con.execute(
        "SELECT id, name, type FROM entities WHERE canonical_id IS NULL"
    ):
        if not MANGLED.search(row["name"] or ""):
            continue
        cleaned = clean_name(row["name"])
        if cleaned and cleaned != row["name"]:
            found.append({**dict(row), "cleaned": cleaned})
    counts = _live_edge_counts(con, [r["id"] for r in found])
    for row in found:
        row["edges"] = counts.get(row["id"], 0)
    return found[:CAP]


# the kinds a document is: a document beside its topic (the paper
# *Timbre*, the concept timbre) is two things, not one in pieces
DOCUMENT_KINDS = frozenset(
    {
        "paper",
        "document",
        "page",
        "project",
        "work",
        "manual",
        "article",
        "datasheet",
        "schematic",
        "recipe",
        "build",
    }
)


def _split_names(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """One name held by things of unrelated types: `SuperCollider` a tool
    with 65 edges and a method with 7, `TU Munich` an organization and an
    author. Mostly one thing the extraction typed differently from
    document to document, sometimes two things (the concept *music
    perception*, the journal *Music Perception*); which is a person's call.

    A type and its subtype, and one type twice, are left to resolution,
    which merges them on the door's clock; a document beside its topic is
    two things and is not listed. The biggest part first, with the others
    and their edges (docs/eval/fractured-names-2026-09-27.md)."""

    onto = ontology.current()

    def related(a: str, b: str) -> bool:
        return a == b or onto.is_a(a, b) or onto.is_a(b, a)

    groups: dict[str, list[dict[str, Any]]] = {}
    for row in con.execute(
        "SELECT id, name, type FROM entities WHERE canonical_id IS NULL"
    ):
        if row["type"] in DOCUMENT_KINDS or not (row["name"] or "").strip():
            continue
        groups.setdefault(row["name"].casefold().strip(), []).append(dict(row))
    split = [
        g
        for g in groups.values()
        if len(g) > 1 and any(not related(a["type"], b["type"]) for a in g for b in g)
    ]
    counts = _live_edge_counts(con, [e["id"] for g in split for e in g])
    found = []
    for g in split:
        parts = sorted(
            ({**e, "edges": counts.get(e["id"], 0)} for e in g),
            key=lambda e: (-e["edges"], e["id"]),
        )
        parts = [e for e in parts if e["edges"]]
        if len({e["type"] for e in parts}) < 2:
            continue
        lead = parts[0]
        found.append(
            {
                "id": lead["id"],
                "name": lead["name"],
                "type": lead["type"],
                "edges": lead["edges"],
                "also": [
                    {"id": e["id"], "type": e["type"], "edges": e["edges"]}
                    for e in parts[1:]
                ],
            }
        )
    found.sort(key=lambda f: -(f["edges"] + sum(a["edges"] for a in f["also"])))
    return found[:CAP]


def split_names_page(
    con: sqlite3.Connection, *, offset: int = 0, limit: int = 30
) -> dict[str, Any]:
    """The names held by things of unrelated types (``split-names``) that a
    person has not settled: a group every pair of which was kept apart is
    left out, and one whose parts were merged is gone by itself. Each part
    with a document naming it, for the review page."""
    decided = {
        (int(r[0]), int(r[1]))
        for r in con.execute(
            "SELECT a, b FROM entity_candidates WHERE decided = 'different'"
        )
    }
    open_groups = []
    for g in _split_names(con):
        ids = [g["id"], *(a["id"] for a in g["also"])]
        pairs = {(min(x, y), max(x, y)) for x in ids for y in ids if x != y}
        if not pairs <= decided:
            open_groups.append(g)
    limit = max(1, min(limit, LIST_PAGE))
    page = open_groups[max(0, offset) : max(0, offset) + limit]
    items = []
    for g in page:
        parts = [
            {"id": g["id"], "type": g["type"], "edges": g["edges"]},
            *g["also"],
        ]
        for part in parts:
            part["document"] = entity_named_in(con, int(part["id"]))
        items.append({"name": g["name"], "parts": parts})
    return {"total": len(open_groups), "limit": limit, "items": items}


def _container_citations(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """`cites` edges whose target is the container a work appeared in — a
    proceedings volume, a journal, a conference series — rather than the
    work itself.

    The extraction reached for the volume on the reference line instead of
    the paper printed above it, so the citation points at a container and
    names no work. One volume collected 733 of these here and became the
    largest node in the library
    (``docs/eval/traverse-neighbourhood-2026-09-25.md``). The prompt now
    asks for the individual work (``prax.graph.extraction``), so a library
    started today grows none; this is what predates the prompt.

    Only the citation ends. The container is **not** retyped: 38 of the
    914 container-named entities here are real documents in the library —
    someone imported the whole volume — so their own edges are earned and
    a blanket retype would have ended 3,844 of them. The words are the
    ontology's (``lexicon.by_type``), not a pattern here.
    """

    lex = ontology.lexicon()
    found = []
    for row in con.execute(
        "SELECT e.id, e.src, e.dst, e.source_doc, s.name AS citing,"
        " d.name AS container FROM edges e"
        " JOIN entities s ON s.id = e.src JOIN entities d ON d.id = e.dst"
        " WHERE e.valid_to IS NULL AND e.rel = 'cites'"
    ):
        if lex.type_of(row["container"] or "") == "venue":
            found.append(dict(row))
    return found[:CAP]


def _wire_names(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Unmerged entities whose name holds the wire syntax, with the name
    cut at it (``cleaned``; empty when nothing but syntax was there)."""
    found = []
    for row in con.execute(
        "SELECT id, name, type FROM entities WHERE canonical_id IS NULL"
    ):
        if not WIRE.search(row["name"] or ""):
            continue
        cleaned = clean_name(WIRE.sub("", row["name"]).strip(" (,;:"))
        found.append({**dict(row), "cleaned": cleaned})
    counts = _live_edge_counts(con, [r["id"] for r in found])
    for row in found:
        row["edges"] = counts.get(row["id"], 0)
    # nothing but syntax and no live edge: already dealt with, invisible
    return [r for r in found if r["cleaned"] or r["edges"]][:CAP]


def _self_edges(con: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = con.execute(
        """
        SELECT g.id, g.rel, n.name, g.source_doc
        FROM edges g
        JOIN entities a ON a.id = g.src
        JOIN entities b ON b.id = g.dst
        JOIN entities n ON n.id = COALESCE(a.canonical_id, a.id)
        WHERE g.valid_to IS NULL
          AND COALESCE(a.canonical_id, a.id) = COALESCE(b.canonical_id, b.id)
        ORDER BY g.id LIMIT ?
        """,
        (CAP,),
    ).fetchall()
    return [dict(r) for r in rows]


def _specializes_own_type(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Live ``specializes`` edges whose target only names the source's own
    type ("jins Rast specializes jins", ``Ontology.names_own_type``),
    written before an extraction refused them (2026-12-11)."""
    onto = ontology.current()
    rows = con.execute(
        """
        SELECT g.id, a.name AS src, a.type, b.name AS dst, g.source_doc
        FROM edges g
        JOIN entities a ON a.id = g.src
        JOIN entities b ON b.id = g.dst
        WHERE g.valid_to IS NULL AND g.rel = 'specializes'
        ORDER BY g.id
        """
    ).fetchall()
    return [
        dict(r)
        for r in rows
        if r["type"] in onto.types and onto.names_own_type(r["type"], r["dst"])
    ][:CAP]


def _doubtful_evidence(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Live edges whose quote cannot carry them (``prax.text.evidence``,
    the lexicon's ``evidence`` cues): the model's own note for a quote, a
    contents line or a negation behind a relation that asserts something,
    OCR noise. Each with its flags; at most ``CAP``. A note of where a fact
    came from (``graph.edges.NOTED``) is no quote and is not read; a quote
    placed in its text (``evidence_start``) is the text's words, no note."""
    cues = ontology.evidence_cues()
    out: list[dict[str, Any]] = []
    rows = con.execute(
        "SELECT e.id, e.rel, e.evidence, e.source_doc, e.evidence_start,"
        " s.name AS src, d.name AS dst"
        " FROM edges e JOIN entities s ON s.id = e.src JOIN entities d ON d.id = e.dst"
        " WHERE e.valid_to IS NULL AND e.evidence IS NOT NULL AND e.evidence != ''"
        f" AND NOT {_noted_sql('e.producer')}"
    )
    for r in rows:
        found = evidence.flags(
            r["evidence"],
            r["src"],
            r["rel"],
            r["dst"],
            cues,
            in_text=r["evidence_start"] is not None,
        )
        if not found:
            continue
        out.append(
            {
                "id": int(r["id"]),
                "fact": f"{r['src']} {r['rel']} {r['dst']}"[:160],
                "flags": found,
                "evidence": str(r["evidence"])[:160],
                "source_doc": r["source_doc"],
            }
        )
        if len(out) >= CAP:
            break
    return out


REPLAYED_PRODUCER = "heal:replayed-refusals"


def _replayed_refusals(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """The live edges the nightly replay wrote from review items an
    extraction sent there for their quote (``evidence.REASON``): until
    2026-11-27 ``review.replay`` linked every item that fit the ontology,
    and those fit. One row an item, with the replay's edges of its fact
    from its document; an item whose only doubt was the model's and that
    ``evidence.stands_unsure`` now lets stand is left. At most ``CAP``."""
    cues = ontology.evidence_cues()
    out: list[dict[str, Any]] = []
    rows = con.execute(
        "SELECT id, source_doc, src, src_type, rel, dst, dst_type, evidence, reason"
        " FROM review_queue WHERE resolution = 'linked' AND reason LIKE ?"
        " AND src_type IS NOT NULL AND dst_type IS NOT NULL ORDER BY id",
        (evidence.REASON + "%",),
    ).fetchall()
    for r in rows:
        said = str(r["reason"])[len(evidence.REASON) :].lstrip(": ")
        flags = [f.strip() for f in said.split(",")]
        if flags == ["unsure"] and evidence.stands_unsure(
            r["evidence"], r["rel"], r["dst"], cues
        ):
            continue
        edge = Edge(r["src"], r["src_type"], r["rel"], r["dst"], r["dst_type"])
        ids = find_edges(con, edge, source_doc=r["source_doc"], producer="replay")
        if not ids:
            continue
        out.append(
            {
                "id": ids[0],
                "edges": ids,
                "review": int(r["id"]),
                "fact": f"{r['src']} {r['rel']} {r['dst']}"[:160],
                "flags": flags,
                "source_doc": r["source_doc"],
            }
        )
        if len(out) >= CAP:
            break
    return out


def _repair_replayed_refusals(
    con: sqlite3.Connection, rows: list[dict[str, Any]]
) -> int:
    """End the replay's edges under a run of their own (``restore_run``
    undoes it) and open the items again, for a person."""
    run = run_name(REPLAYED_PRODUCER, sep=":")
    ended = set(end_edges(con, sorted({e for r in rows for e in r["edges"]}), run=run))
    reopen_reviews(con, [r["review"] for r in rows], resolution="linked")
    return sum(1 for r in rows if ended & set(r["edges"]))


# The graph's threshold (CLAUDE.md, "Decision thresholds"): a walk from
# one of the most connected entities, warm, past this many milliseconds
# for its number of hops. On 2026-09-30, at 160,571 entities and after
# migration 0031: one hop 3 to 41 ms (the route's default), two hops 34
# to 276 ms, over the ten most connected
SLOW_WALK_MS = {1: 50.0, 2: 500.0}


WALKS_TIMED = 10  # the most connected entities walked from


def _slow_walks(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """The walks that answer slower than ``SLOW_WALK_MS`` for their hops:
    each the best of two, so a cold page cache is not the finding."""
    top = sorted(entities_with_degree(con), key=lambda e: -int(e["degree"]))
    slow = []
    for e in top[:WALKS_TIMED]:
        for hops, limit in sorted(SLOW_WALK_MS.items()):
            best = float("inf")
            for _ in range(2):
                t0 = time.perf_counter()
                traverse_map(con, str(e["name"]), hops, type=str(e["type"]))
                best = min(best, (time.perf_counter() - t0) * 1000)
            if best > limit:
                slow.append(
                    {
                        "entity": e["name"],
                        "type": e["type"],
                        "degree": int(e["degree"]),
                        "hops": hops,
                        "ms": round(best, 1),
                    }
                )
    return slow


HEAL_PRODUCER = "heal:part_of-direction"


def _repair_part_of(con: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    """Turn a reversed ``part_of`` round (the old edge ended, the turned
    one written with its document and evidence, INFERRED, by this repair)
    and end a misfit. A doubtful one is left for a person: a topic is in
    an exercise sheet as often as a course is wrongly said to be. A turn
    the ontology does not take is left alone."""
    onto = ontology.current()
    done = 0
    for row in rows:
        if row["verdict"] == "misfit":
            done += len(end_edges(con, [int(row["id"])], run=HEAL_PRODUCER))
            continue
        if row["verdict"] != "reversed":
            continue
        turned = Edge(
            row["dst"], row["dst_type"], "part_of", row["src"], row["src_type"]
        )
        try:
            onto.check_edge(turned.src_type, turned.rel, turned.dst_type)
        except ValueError:
            continue
        if correct_edge(
            con, int(row["id"]), turned, run=HEAL_PRODUCER, producer=HEAL_PRODUCER
        ):
            done += 1
    return done


def _repair_names(con: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    """Clean the name in place, or merge into the entity that already
    carries the clean one (a paper cited twice, once with markup)."""
    done = 0
    for row in rows:
        try:
            how = rename_entity(con, row["id"], row["cleaned"])
        except NotFound:  # merged away by an earlier row of this pass
            continue
        except ValueError:
            # the clean name is already an alias of this one: an earlier
            # resolution pass merged them the other way round and the graph
            # already treats them as one thing. Only the display name is
            # ugly, and flipping which of the two is canonical is not
            # something a repair should do behind a person's back.
            continue
        if how != "unchanged":
            done += 1
    return done


def _repair_wire_names(con: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    """Mend the name where one is left after the cut (the edge under it
    is real); end the edges of the few that were nothing but syntax."""
    named = [r for r in rows if r["cleaned"]]
    junk = [r for r in rows if not r["cleaned"]]
    return _repair_names(con, named) + (_repair_entities(con, junk) if junk else 0)


# A composed version names its modules, each with its own version
# ("core8+research9"). A name there that is a file beside the modules
# (genres, subjects, the lexicon) was a door reading that file as a module
# before it knew its name: 2026-09-29, "+genres1" and "+subjects1".
_VERSION_PART = re.compile(r"(?P<name>[a-z_]+)(?P<version>\d+)")


def _without_stray(version: str) -> str | None:
    """The version without the parts that name no module, or None when
    every part names one."""
    parts = version.split("+")
    kept = [
        p
        for p in parts
        if not (
            (m := _VERSION_PART.fullmatch(p)) and m.group("name") in ontology.BESIDE
        )
    ]
    return "+".join(kept) if len(kept) < len(parts) else None


def _stray_version_modules(con: sqlite3.Connection) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for table, live in (
        ("edges", "valid_to IS NULL"),
        ("review_queue", "resolved_at IS NULL"),
    ):
        for version, n in con.execute(
            f"SELECT ontology_version, count(*) FROM {table}"
            f" WHERE {live} AND ontology_version LIKE '%+%'"
            " GROUP BY ontology_version"
        ):
            right = _without_stray(str(version))
            if right is not None:
                rows.append(
                    {"table": table, "version": version, "right": right, "count": n}
                )
    return rows


def _repair_stray_versions(con: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    done = 0
    for r in rows:
        live = "valid_to IS NULL" if r["table"] == "edges" else "resolved_at IS NULL"
        cur = con.execute(
            f"UPDATE {r['table']} SET ontology_version = ?"
            f" WHERE ontology_version = ? AND {live}",
            (r["right"], r["version"]),
        )
        done += cur.rowcount
    con.commit()
    return done


NOT_VENUE_PRODUCER = "heal:not-venues"
# what a "published in" a non-venue was meant to say, by what the name is
NOT_VENUE_FACT = {
    "publisher": "published_by",
    "company": "published_by",
    "institution": "written_at",
}


def _not_venues(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Entities typed as a venue that a paper is said to be "published in"
    and whose name says they are not one (``venues.not_a_venue``): a
    publisher, a company, a university or institute, or nothing of the
    kind (a date, a semester, an exercise sheet, a licence). Each with
    what it is and how many ``published_in`` edges reach it."""
    from prax.graph import venues

    rows = con.execute(
        """
        SELECT COALESCE(t.canonical_id, t.id) AS id, count(*) AS edges
        FROM edges e JOIN entities t ON t.id = e.dst
        WHERE e.rel = 'published_in' AND e.valid_to IS NULL
        GROUP BY COALESCE(t.canonical_id, t.id)
        """
    ).fetchall()
    counts = {int(r["id"]): int(r["edges"]) for r in rows}
    out: list[dict[str, Any]] = []
    for r in rows_in(
        con, "SELECT id, name, type FROM entities WHERE id IN ({ids})", sorted(counts)
    ):
        if r["type"] != "venue":
            continue
        kind = venues.not_a_venue(str(r["name"]))
        if kind:
            out.append(
                {
                    "id": int(r["id"]),
                    "name": r["name"],
                    "is": kind,
                    "edges": counts[int(r["id"])],
                }
            )
    out.sort(key=lambda x: (-x["edges"], x["name"]))
    return out[:CAP]


def _repair_not_venues(con: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    """End each ``published_in`` edge into such an entity, and write what
    it was meant to say beside it: ``published_by`` the publisher or the
    company, ``written_at`` the institution, both of an organization by
    the same name; for a date or an exercise sheet nothing. The new edge
    keeps the old one's document, evidence and world dates, INFERRED, by
    this repair (``heal:not-venues``), so the run is retired whole if it
    was wrong."""
    onto = ontology.current()
    done = 0
    for row in rows:
        edges = con.execute(
            """
            SELECT e.id, s.name AS src, s.type AS src_type, e.source_doc,
                   e.evidence, e.world_from, e.world_to
            FROM edges e JOIN entities t ON t.id = e.dst
            JOIN entities s0 ON s0.id = e.src
            JOIN entities s ON s.id = COALESCE(s0.canonical_id, s0.id)
            WHERE e.rel = 'published_in' AND e.valid_to IS NULL
              AND COALESCE(t.canonical_id, t.id) = ?
            """,
            (row["id"],),
        ).fetchall()
        rel = NOT_VENUE_FACT.get(row["is"])
        for e in edges:
            edge = (
                Edge(e["src"], e["src_type"], rel, row["name"], "organization")
                if rel
                else None
            )
            if edge is not None:
                try:
                    onto.check_edge(edge.src_type, edge.rel, edge.dst_type)
                except ValueError:
                    edge = None  # what it was meant to say does not fit: ended only
            if edge is not None:
                fixed = (
                    correct_edge(
                        con,
                        int(e["id"]),
                        edge,
                        run=NOT_VENUE_PRODUCER,
                        producer=NOT_VENUE_PRODUCER,
                    )
                    is not None
                )
            else:
                fixed = bool(end_edges(con, [int(e["id"])], run=NOT_VENUE_PRODUCER))
            done += fixed
    return done


TWINS_PRODUCER = "heal:document-twins"
# a page or a project is its page's node, never folded into a document type
_NOT_FOLDED = ontology.SELF_KINDS


def _document_twins(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """One library document known to the graph as two or more entities of
    different document types: the paper *X* and the article *X*, because a
    page link or a citation typed every document a paper while its own
    extraction named it an article (the quality review of 2026-10-05,
    finding 11). Only a title exactly one live, open document carries,
    and never a page or a project: a name two documents share may be two
    things. Each with the type ``document_node`` gives it (the most
    connected) and the entities to fold into it."""
    onto = ontology.current()
    kinds = {
        t
        for t in onto.entity_types
        if onto.is_a(t, "document") and t not in _NOT_FOLDED
    }
    titles: dict[str, list[int]] = {}
    for r in con.execute(
        "SELECT id, title FROM documents WHERE title IS NOT NULL"
        f" AND sensitivity IS NULL AND {LIVE}"
        " AND id NOT IN (SELECT doc_id FROM pages)"
    ):
        titles.setdefault(str(r["title"]), []).append(int(r["id"]))
    groups: dict[str, list[dict[str, Any]]] = {}
    marks = ",".join("?" * len(kinds))
    for r in con.execute(
        f"SELECT id, name, type FROM entities WHERE canonical_id IS NULL"
        f" AND type IN ({marks})",
        sorted(kinds),
    ):
        if len(titles.get(r["name"], ())) == 1:
            groups.setdefault(r["name"], []).append(dict(r))
    twins = {n: g for n, g in groups.items() if len({e["type"] for e in g}) > 1}
    counts = _live_edge_counts(con, [e["id"] for g in twins.values() for e in g])
    out: list[dict[str, Any]] = []
    for name, group in twins.items():
        parts = sorted(
            ({**e, "edges": counts.get(e["id"], 0)} for e in group),
            key=lambda e: (-e["edges"], e["id"]),
        )
        if len({e["type"] for e in parts if e["edges"]}) < 2:
            continue
        lead = parts[0]  # what document_node gives: the most connected type
        out.append(
            {
                "id": lead["id"],
                "name": name,
                "type": lead["type"],
                "edges": lead["edges"],
                "doc_id": titles[name][0],
                "also": [
                    {"id": e["id"], "type": e["type"], "edges": e["edges"]}
                    for e in parts[1:]
                ],
            }
        )
    out.sort(key=lambda x: (-sum(a["edges"] for a in x["also"]), x["name"]))
    return out[:CAP]


def _repair_document_twins(con: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    """Fold each document's other entities into the one ``document_node``
    gives: a merge across types, signed by this repair under one run, so
    ``unmerge_run`` takes the round back whole. Nothing is ended: the
    folded entities' edges are evidence and now reach the document's
    node."""
    run = run_name(TWINS_PRODUCER, sep=":")
    done = 0
    for row in rows:
        for other in row["also"]:
            try:
                merge_entities(
                    con,
                    int(other["id"]),
                    int(row["id"]),
                    across_types=True,
                    producer=TWINS_PRODUCER,
                    run=run,
                )
            except (NotFound, ValueError):
                continue  # merged away meanwhile, or a cycle: left alone
            done += 1
    return done


SPACING_PRODUCER = "heal:spacing-twins"
SPACING_MIN_CHARS = 6  # a shorter name joined up says too little ("ws fl")
_NOT_SPACED = ontology.SELF_KINDS  # a page is its own node
# an accent a PDF's text left beside its letter ("Fakulta¨t", "me´ta")
_DETACHED = re.compile("[\u00a8\u00b4\u0060\u02c6\u02dc]")


SPACING_WORD_DOCS = 3  # a word of a name fewer chunks hold is not a word
_WORD = re.compile(r"[^\W\d_]+")


def _unknown_share(con: sqlite3.Connection, name: str) -> float:
    """The share of a name's letters in words the library's text does not
    use: a fragment of a word spaced apart ("Separ ation", "c sound") or a
    run of words joined ("CollaborativeMusic"), which PDF text yields both
    ways. A share, not a count: joined up, a name has fewer words to be
    unknown."""
    words = _WORD.findall(name)
    total = sum(len(w) for w in words)
    unknown = 0
    for word in words:
        if len(word) < 2:
            unknown += len(word)
            continue
        try:
            seen = term_documents(con, word.lower(), cap=SPACING_WORD_DOCS)
        except sqlite3.Error:
            continue  # a word the index cannot be asked about counts as known
        if seen < SPACING_WORD_DOCS:
            unknown += len(word)
    return unknown / total if total else 0.0


def _keeper_rank(
    con: sqlite3.Connection, e: dict[str, Any]
) -> tuple[int, float, int, int, int, int]:
    """Which spelling of a group is kept: one without detached accents,
    then the least of it in words the library does not use, then not all
    capitals, then the most live edges, the longer name, the older."""
    name = str(e["name"])
    return (
        len(_DETACHED.findall(name)) + name.count("\ufffd"),  # and a lost glyph
        _unknown_share(con, name),
        int(name.isupper()),
        -int(e["edges"]),
        -len(name),
        int(e["id"]),
    )


def _spacing_twins(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Entities of one type whose names differ only in spacing: "Valhalla
    DSP" and "ValhallaDSP", "sub-pattern" and "subpattern", "CHI2004" and
    "CHI 2004". The resolution's sure tier folds case, punctuation, accents
    and a plural (``names.normalize``) and keeps the word boundaries, so
    these survive it (827 groups of 1,663 entities on 2026-10-06). The
    names joined up must be ``SPACING_MIN_CHARS`` long and hold the same
    numbers (``names.same_numbers``). Each group with the entity to keep
    (``_keeper_rank``: the clean spelling first, not the most connected,
    since the keeper's name is the one shown) and the ones to fold into
    it."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in con.execute(
        "SELECT id, name, type FROM entities WHERE canonical_id IS NULL"
    ):
        if r["type"] in _NOT_SPACED:
            continue
        key = names.normalize(str(r["name"])).replace(" ", "")
        if len(key) >= SPACING_MIN_CHARS:
            groups.setdefault((str(r["type"]), key), []).append(dict(r))
    found = {
        k: g
        for k, g in groups.items()
        if len({names.normalize(str(e["name"])) for e in g}) > 1
        and all(names.same_numbers(g[0]["name"], e["name"]) for e in g[1:])
    }
    counts = _live_edge_counts(con, [e["id"] for g in found.values() for e in g])
    out: list[dict[str, Any]] = []
    for (etype, _key), group in found.items():
        parts = sorted(
            ({**e, "edges": counts.get(e["id"], 0)} for e in group),
            key=lambda e: _keeper_rank(con, e),
        )
        lead = parts[0]
        out.append(
            {
                "id": lead["id"],
                "name": lead["name"],
                "type": etype,
                "edges": lead["edges"],
                "also": [
                    {"id": e["id"], "name": e["name"], "edges": e["edges"]}
                    for e in parts[1:]
                ],
            }
        )
    out.sort(key=lambda x: (-sum(a["edges"] for a in x["also"]), x["name"]))
    return out[:CAP]


def _repair_spacing_twins(con: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    """Fold each group into its keeper, signed by this repair under one run,
    so ``unmerge_run`` takes the round back whole. Nothing is ended: the
    folded entities' edges are evidence, and their names stay as labels."""
    run = run_name(SPACING_PRODUCER, sep=":")
    done = 0
    for row in rows:
        for other in row["also"]:
            try:
                merge_entities(
                    con,
                    int(other["id"]),
                    int(row["id"]),
                    producer=SPACING_PRODUCER,
                    run=run,
                )
            except (NotFound, ValueError):
                continue  # merged away meanwhile, or a cycle: left alone
            done += 1
    return done


DAMAGED_PRODUCER = "heal:damaged-names"
# the type a model wrote into the name, before it ("concept=social
# networks", "Concept: creativity support system", "device=Minimoog") or
# after it ("rhythm complexity concept=EXTRACTED", "situated creativity
# concept=target"): any type of the composed ontology and its aliases, and
# the line format's own keys. Every pack's, not research's alone (the
# quality review of 2026-10-18: a studio or kitchen name kept "device=").
# A colon only after the words seen so, a title's own "Tool:" being common
_WIRE_KEYS = ("type", "target")
_COLON_TYPES = ("concept", "method")


@functools.lru_cache(maxsize=4)
def _type_marks(version: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    onto = ontology.current()
    words = sorted(
        {*onto.types, *onto.type_aliases, *_WIRE_KEYS, "dataset"},
        key=len,
        reverse=True,
    )
    alt = "|".join(re.escape(w).replace("_", "[ _]") for w in words)
    colon = "|".join(_COLON_TYPES)
    head = re.compile(rf"^\s*(?:(?:{alt})\s*=|(?:{colon})\s*:)\s*", re.IGNORECASE)
    tail = re.compile(rf"\s+(?:{alt})\s*=\s*\S+\s*$", re.IGNORECASE)
    return head, tail


# a drop cap the text layer gave twice, the letter and then the word that
# starts with it: "f face recognition", "d discrete cosine transform"
_DROP_CAP = re.compile(r"^([a-z]) (?=\1[a-z])")
# the types whose names are titles or people's names, where "Concept:" may
# be the title's own word and a single letter an initial
_TITLED = DOCUMENT_KINDS | {"person", "author"}


def mended_name(name: str, etype: str) -> str:
    """A name with what the text layer and the model left in it taken out:
    UTF-8 read as a one-byte encoding decoded back (``glyphs.mojibake``),
    accents put back on their letters (``glyphs.accents``), and, for the
    things that are not titles or people, a type written into the name and
    a drop cap given twice. The drop cap only on a type whose names are
    common (a kind of thing, lowercased from running text): a proper name
    keeps a single letter it opens with, because there it is a symbol
    ("e equals limit of …", Euler's e, lost to the rule on 2026-11-14).
    The name as it was when there is nothing to mend."""
    out = glyphs.accents(glyphs.mojibake(name))
    if etype not in _TITLED:
        onto = ontology.current()
        head, tail = _type_marks(onto.version)
        out = tail.sub("", head.sub("", out))
        if etype in onto.common_types:
            out = _DROP_CAP.sub("", out)
    out = re.sub(r"\s+", " ", out).strip()
    return out if len(out) >= 2 else name


# the entity a mended name already belongs to
_CARRIER = "SELECT COALESCE(canonical_id, id) FROM entities WHERE name = ? AND type = ?"
# the entity that holds a name, and what it was folded into
_HOLDER = "SELECT id, canonical_id FROM entities WHERE name = ? AND type = ?"
_DAMAGE_HINT = re.compile(
    "[" + "".join(glyphs.ACCENTS) + "Â-ô]|[=:]|^[a-z] ", re.IGNORECASE
)


def _restored(con: sqlite3.Connection, name: str, etype: str) -> str | None:
    """The name a lost byte of mojibake took a letter from ("Anne
    BrÃggemann-Klein"), when exactly one of its possible letters gives a
    name an entity of its type already carries: the library's own spelling
    confirms the guess. None otherwise."""
    held = {
        c
        for c in glyphs.lost_letters(name)
        if con.execute(_CARRIER, (c, etype)).fetchone() is not None
    }
    return held.pop() if len(held) == 1 else None


def _damaged_names(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Unmerged entities whose name ``mended_name`` changes, each with the
    mended name and whether an entity of its type already carries it (the
    two are then one thing)."""
    found = []
    for row in con.execute(
        "SELECT id, name, type FROM entities WHERE canonical_id IS NULL"
    ):
        name = str(row["name"] or "")
        if not _DAMAGE_HINT.search(name):
            continue
        mended = mended_name(name, str(row["type"]))
        if mended == name:
            mended = _restored(con, name, str(row["type"])) or name
        if mended != name:
            found.append({**dict(row), "cleaned": mended})
    counts = _live_edge_counts(con, [r["id"] for r in found])
    kept = []
    for r in found:
        r["edges"] = counts.get(r["id"], 0)
        twin = con.execute(_HOLDER, (r["cleaned"], r["type"])).fetchone()
        if twin is not None and int(twin[0]) != r["id"]:
            if twin[1] == r["id"]:
                # the mended name is an alias already folded into this one:
                # the graph treats the two as one thing, only the name shown
                # is ugly, and flipping which is canonical is a person's call
                # (as _repair_names leaves it)
                continue
            r["into"] = int(twin[1] or twin[0])
        kept.append(r)
    kept.sort(key=lambda r: (-r["edges"], r["name"]))
    return kept[:CAP]


@_serialized
def _repair_damaged_names(con: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    """Fold each into the entity that carries the mended name, or give it
    that name: the mended one preferred, the old one kept as a label that
    says it was the name. One run for the round, so ``unmerge_run`` takes
    the folds and the renames back."""
    run = run_name(DAMAGED_PRODUCER, sep=":")
    done = 0
    for row in rows:
        here = con.execute(
            "SELECT name, canonical_id FROM entities WHERE id = ?", (row["id"],)
        ).fetchone()
        if (
            here is None
            or here["canonical_id"] is not None
            or here["name"] != row["name"]
        ):
            continue  # merged or renamed since it was found
        twin = con.execute(
            _CARRIER,
            (row["cleaned"], row["type"]),
        ).fetchone()
        if twin is not None and int(twin[0]) != row["id"]:
            # the clean name may itself have been folded into a thing of
            # another type (an organization into the venue of its name, by
            # a person's decision): this one follows it there
            into = con.execute(
                "SELECT type FROM entities WHERE id = ?", (int(twin[0]),)
            ).fetchone()
            try:
                merge_entities(
                    con,
                    int(row["id"]),
                    int(twin[0]),
                    producer=DAMAGED_PRODUCER,
                    run=run,
                    across_types=into is not None and into["type"] != row["type"],
                )
            except (NotFound, ValueError):
                continue
            done += 1
            continue
        old = con.execute(
            "SELECT lang FROM entity_labels WHERE entity_id = ? AND label = ?"
            " AND kind = 'pref' ORDER BY lang IS NULL LIMIT 1",
            (row["id"], row["name"]),
        ).fetchone()
        lang = old["lang"] if old is not None else language.canonical()
        # the old name stays, as the name it was (unmerge_run prefers it again)
        con.execute(
            "UPDATE entity_labels SET kind = 'alt', was = 1, run = ?"
            " WHERE entity_id = ? AND label = ?",
            (run, row["id"], row["name"]),
        )
        add_label(
            con,
            int(row["id"]),
            row["cleaned"],
            lang=lang,
            kind="pref",
            producer=DAMAGED_PRODUCER,
            run=run,
        )
        _refresh_name(con, int(row["id"]))
        done += 1
    con.commit()
    return done


DUPLICATES_PRODUCER = "heal:duplicate-facts"


def _duplicate_facts(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """One fact live twice from one document and one producer: the same
    (subject, relation, object), the ends taken as merged, stated again
    by a later run of the same reader (edges 7402 and 47184, one extraction
    under ontology v1 and again under v3, their objects merged since; AL
    step 9, G2). The same fact from two producers (the Zotero record and a
    model) is two pieces of evidence and is not listed. Each with the
    oldest edge, which stays, and the later ones."""
    rows = con.execute(
        """
        SELECT COALESCE(a.canonical_id, a.id) AS s, e.rel,
               COALESCE(b.canonical_id, b.id) AS d, e.source_doc,
               COALESCE(e.producer, '') AS producer,
               group_concat(e.id) AS ids, ca.name AS sname, cb.name AS dname
        FROM edges e
        JOIN entities a ON a.id = e.src
        JOIN entities ca ON ca.id = COALESCE(a.canonical_id, a.id)
        JOIN entities b ON b.id = e.dst
        JOIN entities cb ON cb.id = COALESCE(b.canonical_id, b.id)
        WHERE e.valid_to IS NULL AND e.source_doc IS NOT NULL
        GROUP BY s, e.rel, d, e.source_doc, producer
        HAVING count(*) > 1
        """
    ).fetchall()
    hidden = hidden_documents(con)
    out: list[dict[str, Any]] = []
    for r in rows:
        ids = sorted(int(i) for i in str(r["ids"]).split(","))
        out.append(
            {
                "id": ids[0],
                # a fact of a document behind the wall is counted, not named
                "name": "(behind the wall)"
                if int(r["source_doc"]) in hidden
                else f"{r['sname']} {r['rel']} {r['dname']}",
                "doc": int(r["source_doc"]),
                "edges": len(ids),
                "later": ids[1:],
            }
        )
    out.sort(key=lambda x: (-x["edges"], x["id"]))
    return out[:CAP]


def _repair_duplicate_facts(con: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    """End the later edges of each fact, the oldest kept: recorded under
    this repair's run (``edge_endings``), so ``restore_run`` states them
    again if it was wrong."""
    later = [i for row in rows for i in row["later"]]
    return len(end_edges(con, later, run=DUPLICATES_PRODUCER))


WIRE_LABELS_PRODUCER = "heal:wire-labels"


def _wire_labels(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Labels that hold an extractor's wire syntax, with the label cut at
    it (``cleaned``; empty when nothing but syntax was there, or ``same``
    when the entity has that label already). A label marked ``was`` is
    what an entity used to be called and stays as history; a label of an
    entity whose own name still holds the syntax is ``wire-names``'s to
    repair first, which renames the entity and its preferred label."""
    have: dict[int, set[str]] = {}
    found = []
    for row in con.execute(
        "SELECT l.id, l.entity_id, l.label, l.kind, e.name FROM entity_labels l"
        " JOIN entities e ON e.id = l.entity_id"
        " WHERE COALESCE(l.was, 0) = 0 AND l.kind != 'wire'"
        " AND (l.label LIKE '%=%')"
    ):
        if not WIRE.search(row["label"] or "") or WIRE.search(row["name"] or ""):
            continue
        cleaned = clean_name(WIRE.sub("", row["label"]).strip(" (,;:"))
        entity = int(row["entity_id"])
        if entity not in have:
            have[entity] = {
                str(r[0]).lower()
                for r in con.execute(
                    "SELECT label FROM entity_labels WHERE entity_id = ?", (entity,)
                )
            }
        found.append(
            {
                "id": int(row["id"]),
                "name": row["label"][:120],
                "kind": row["kind"],
                "cleaned": cleaned,
                "same": bool(cleaned) and cleaned.lower() in have[entity],
            }
        )
    return found[:CAP]


def _repair_wire_labels(con: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    """Set each such label aside (``kind = 'wire'``, kept) and write the
    words before the syntax as a label of its own where the entity has
    none such (``store.set_aside_label``)."""
    return sum(
        set_aside_label(
            con,
            int(row["id"]),
            None if row["same"] else (row["cleaned"] or None),
            run=WIRE_LABELS_PRODUCER,
        )
        for row in rows
    )


STALE_NODES_PRODUCER = "heal:retitled-nodes"


def _stale_document_nodes(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Document nodes still named by a title their document no longer has:
    until 2026-11-07 ``rename_entity`` wrote no label, so the names pass put
    a retitled document's node back under its old title. Each row is the
    node, the name it should have (``document_node``) and, when a node
    already carries that name, the one it folds into. A node that is not
    this document's alone is listed with ``left`` and not touched: another
    live document holds the old title, or the node states facts read from
    other documents too."""
    onto = ontology.current()
    found = []
    for doc in con.execute(
        "SELECT id, title, json_extract(meta, '$.title_history') AS history"
        " FROM documents WHERE json_extract(meta, '$.title_history') IS NOT NULL"
        f" AND {LIVE}"
    ):
        try:
            target = document_node(con, int(doc["id"]))[0]
        except NotFound:  # untitled or hidden: nothing to name it after
            continue
        media = target != doc["title"]
        olds = {
            str(h["title"])
            for h in json.loads(doc["history"])
            if h.get("title") and h["title"] != doc["title"]
        }
        for old in sorted(olds):
            name = media_node_name(old, int(doc["id"])) if media else old
            for e in con.execute(
                "SELECT e.id, e.name, e.type FROM entities e WHERE e.name = ?"
                " AND e.canonical_id IS NULL AND EXISTS (SELECT 1 FROM edges x"
                " WHERE (x.src = e.id OR x.dst = e.id) AND x.source_doc = ?"
                " AND x.valid_to IS NULL)",
                (name, doc["id"]),
            ):
                etype = str(e["type"])
                if etype not in onto.entity_types or not onto.is_a(etype, "document"):
                    continue
                row: dict[str, Any] = {
                    **dict(e),
                    "doc_id": int(doc["id"]),
                    "cleaned": target,
                }
                if con.execute(
                    f"SELECT 1 FROM documents WHERE title = ? AND id != ? AND {LIVE}",
                    (old, doc["id"]),
                ).fetchone():
                    row["left"] = "another document holds the old title"
                elif (
                    con.execute(
                        "SELECT count(DISTINCT source_doc) FROM edges"
                        " WHERE src = ? AND valid_to IS NULL",
                        (e["id"],),
                    ).fetchone()[0]
                    > 1
                ):
                    row["left"] = "it states facts from other documents too"
                else:
                    twin = con.execute(_HOLDER, (target, etype)).fetchone()
                    if twin is not None and twin[1] == row["id"]:
                        # the title is a name already folded into this node:
                        # which of the two is canonical is a person's call
                        # (as _repair_damaged_names leaves it)
                        row["left"] = "its title is an alias folded into it"
                    elif twin is not None and int(twin[0]) != row["id"]:
                        row["into"] = int(twin[1] or twin[0])
                found.append(row)
                if len(found) >= CAP:
                    return found
    return found


@_serialized
def _repair_stale_document_nodes(
    con: sqlite3.Connection, rows: list[dict[str, Any]]
) -> int:
    """Rename each node to its document's title through ``rename_entity``,
    which folds it into a namesake of its type and keeps the old name as a
    ``was`` label. One run for the round, which ``unmerge_run`` takes back.
    The rows with ``left`` are skipped."""
    run = run_name(STALE_NODES_PRODUCER, sep=":")
    done = 0
    for row in rows:
        if row.get("left"):
            continue
        here = con.execute(
            "SELECT name, canonical_id FROM entities WHERE id = ?", (row["id"],)
        ).fetchone()
        if here is None or here["canonical_id"] is not None:
            continue  # merged since it was found
        if here["name"] != row["name"]:
            continue  # renamed since
        try:
            how = rename_entity(
                con,
                int(row["id"]),
                row["cleaned"],
                producer=STALE_NODES_PRODUCER,
                run=run,
            )
        except (NotFound, ValueError):  # a merge the store refuses: left
            continue
        done += how != "unchanged"
    return done


# Which document a node is (migration 69, structure review finding 17):
# kept when an edge first reaches the node and read back by
# ``node_document``. A node with none is one a cited title named before
# its document came, or one an interrupted upgrade did not reach.


def _unlinked_document_nodes(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """The unmerged entities of a document type with no document kept
    (``entities.doc_id``) that a document answers to by ``_node_doc``'s
    rule, each with that document."""
    onto = ontology.current()
    types = [t for t in onto.entity_types if onto.is_a(t, "document")]
    found: list[dict[str, Any]] = []
    for r in rows_in(
        con,
        "SELECT id, name, type FROM entities WHERE doc_id IS NULL"
        " AND canonical_id IS NULL AND type IN ({ids}) ORDER BY id",
        types,
    ):
        doc = _node_doc(con, str(r["name"]), entity_id=int(r["id"]))
        if doc is not None:
            found.append({**dict(r), "doc_id": doc})
            if len(found) >= CAP:
                break
    return found


@_serialized
def _repair_unlinked_document_nodes(
    con: sqlite3.Connection, rows: list[dict[str, Any]]
) -> int:
    """Keep each node's document, where none was kept since it was found."""
    done = 0
    for row in rows:
        done += con.execute(
            "UPDATE entities SET doc_id = ? WHERE id = ? AND doc_id IS NULL",
            (row["doc_id"], row["id"]),
        ).rowcount
    con.commit()
    return done


PAGE_TWINS_PRODUCER = "heal:page-node-twins"


def _page_node_twins(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """A page's nodes of the other page type beside the one
    ``document_node`` names it by: until 2026-11-10 a project page was a
    ``project`` to its own writes and a ``page`` to a ``link`` by its
    document id, two entities for one page. Each row is the other node
    and the one it folds ``into``."""
    found: list[dict[str, Any]] = []
    for page in con.execute(
        "SELECT p.doc_id, p.kind, d.title FROM pages p"
        " JOIN documents d ON d.id = p.doc_id ORDER BY p.doc_id"
    ).fetchall():
        nodes = {
            str(r["type"]): r
            for r in con.execute(
                "SELECT id, name, type FROM entities WHERE doc_id = ?"
                " AND canonical_id IS NULL AND type IN ('page', 'project')",
                (page["doc_id"],),
            )
        }
        want = "project" if page["kind"] == "project" else "page"
        if want not in nodes:
            continue
        for etype, r in nodes.items():
            if etype != want:
                found.append(
                    {
                        **dict(r),
                        "doc_id": int(page["doc_id"]),
                        "into": int(nodes[want]["id"]),
                    }
                )
        if len(found) >= CAP:
            break
    return found


def _repair_page_node_twins(con: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    """Fold each twin into the node ``document_node`` names its page by,
    across the two page types, under one run ``unmerge_run`` takes back
    (``merge_entities``, which commits)."""
    run = run_name(PAGE_TWINS_PRODUCER, sep=":")
    done = 0
    for row in rows:
        try:
            merge_entities(
                con,
                int(row["id"]),
                int(row["into"]),
                across_types=True,
                producer=PAGE_TWINS_PRODUCER,
                run=run,
            )
        except (NotFound, ValueError):  # merged or gone since it was found
            continue
        done += 1
    return done
