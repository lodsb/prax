"""An edge and the entities at its ends: linking, finding, invalidating,
retiring a producer's reading, the provenance every edge carries, and
which documents are due for extraction."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Hashable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar

from prax.graph import ontology
from prax.text import dates, mimes, quotes

from ..base import (
    _NOW,
    END_BATCH,
    LIST_PAGE,
    LIVE,
    NotFound,
    _claim_node,
    _committing,
    _end_edges,
    _insert_edge,
    _like_prefix,
    _read_archive,
    _reading,
    _restore_run,
    _serialized,
    doc_visible,
    document_hidden,
    domain_clause,
    domain_sets,
    hidden_documents,
    live,
    marks,
    media_node_name,
    node_name_of,
    personal_sql,
    rows_in,
)

# the second hop is reached through exactly one)


CONFIDENCE_LEVELS = ("EXTRACTED", "INFERRED", "AMBIGUOUS")

# The edges that say on their own whether an entity is spoken of where a
# viewer may look: not a rule's (``producer`` ``rule:…``). A derived fact
# stands on premises that name both its ends, each with its own document,
# while it carries none when they are open by sensitivity; a token limited
# to some modules was then told of an entity only documents outside them
# speak of (the structure review of 2026-11-07).
_ASSERTED = "COALESCE(producer, '') NOT LIKE 'rule:%'"

# The producers whose evidence is a note of where a fact came from, not
# words of its document: a citation record ("crossref W1 references
# doi:…", the import's sources), the reference list's match, a page's
# link, "the library holds a document of this title", a page's markup, a
# place's record, a merge, a rule's premises. The quote matcher never
# looks for one in the text (the ``places`` pass), heal's evidence check
# does not read one as a quote, and ``why`` says what it is (AV,
# 2026-11-20: some 69,000 notes had been stamped "not found" by then). A
# writer of notes adds its producer here; an entry ending in ``:`` is a
# prefix. Its test holds the writers' own names to it.
NOTED = (
    "crossref",
    "openalex",
    "references",
    "page",
    "polysemy",
    "jsonld",
    "geonames",
    "resolution",
    "rule:",
)


def noted(producer: str | None) -> bool:
    """Whether ``producer`` writes a note rather than a quote (``NOTED``)."""
    p = producer or ""
    return any(p.startswith(n) if n.endswith(":") else p == n for n in NOTED)


def _noted_sql(column: str = "producer") -> str:
    """``noted`` as SQL over ``column``: true for a note's producer."""
    col = f"COALESCE({column}, '')"
    exact = ", ".join(f"'{n}'" for n in NOTED if not n.endswith(":"))
    prefixes = [f"{col} LIKE '{n}%'" for n in NOTED if n.endswith(":")]
    return "(" + " OR ".join([f"{col} IN ({exact})", *prefixes]) + ")"


@_reading
def find_entities(
    con: sqlite3.Connection, q: str, *, limit: int = 20
) -> list[dict[str, Any]]:
    """Entities whose name — or a name they are *known by* — contains
    ``q`` (case-insensitive), with their number of currently valid edges,
    most connected first.

    The labels matter as much as the names. A pass that renames
    ``Knoblauchzehen`` to ``garlic cloves`` leaves the German as a label,
    and a search that read only ``entities.name`` would answer nothing
    for the word the document actually used: 522 names reached nothing
    that way on 2026-09-24. A hit found only through a label says so
    (``as``), so a caller can show what it matched.

    The degree is two counts, one per end: an OR across ``src`` and
    ``dst`` made the subquery scan the edges for every matching name (340
    names, 14 s; two indexed counts, 46 ms, 2026-09-22).
    """
    pattern = "%" + _like_prefix(q.lower())[:-1] + "%"
    # SQLite's own lower() is ASCII-only: it leaves Ä and Ü alone, so
    # `lower(name) LIKE '%ästhetik%'` never matched "Ästhetik der Lüge" —
    # in a library a fifth of which is German, silently. Python's does the
    # whole of Unicode, and is used only when the query needs it, because
    # a callback per row costs a few times the scan
    lower = "lower"
    if not q.isascii():
        con.create_function("unicode_lower", 1, lambda s: s.lower() if s else s)
        lower = "unicode_lower"
    rows = con.execute(
        f"""
        WITH hit(id, matched) AS (
            SELECT id, NULL FROM entities
             WHERE {lower}(name) LIKE ? ESCAPE '!' AND canonical_id IS NULL
            UNION
            SELECT COALESCE(e.canonical_id, e.id), l.label
              FROM entity_labels l JOIN entities e ON e.id = l.entity_id
             WHERE {lower}(l.label) LIKE ? ESCAPE '!'
        )
        SELECT e.id, e.name, e.type, min(hit.matched) AS "as",
               (SELECT count(*) FROM edges x
                WHERE x.src = e.id AND x.valid_to IS NULL)
               + (SELECT count(*) FROM edges x
                  WHERE x.dst = e.id AND x.valid_to IS NULL) AS degree
        FROM hit JOIN entities e ON e.id = hit.id
        WHERE e.canonical_id IS NULL
        GROUP BY e.id
        ORDER BY degree DESC, e.name LIMIT ?
        """,
        (pattern, pattern, max(1, min(limit, LIST_PAGE))),
    ).fetchall()
    hidden = hidden_documents(con)
    out = []
    for r in rows:
        row = dict(r)
        if hidden and not _said_openly(con, int(row["id"]), hidden):
            continue  # only documents the viewer may not see name it
        # the name itself matched: nothing to explain
        if q.lower() in row["name"].lower():
            row.pop("as", None)
        elif hidden:
            # found by another name: only a name the viewer could have
            # read somewhere answers (the review of 2026-10-28: a folded
            # entity's name, or a label a hidden document gave)
            said = _open_label(con, int(row["id"]), q.lower(), hidden)
            if said is None:
                continue
            row["as"] = said
        out.append(row)
    return out


def _open_label(
    con: sqlite3.Connection, entity_id: int, q: str, hidden: frozenset[int]
) -> str | None:
    """A name of the entity's that holds ``q`` and that a viewer kept from
    ``hidden`` may know: one no hidden document gave, whose entity (the
    folded one it came from, or the entity itself) has a fact the viewer
    sees. None when every such name came from what they may not see."""
    for r in con.execute(
        "SELECT l.label, l.source_doc, COALESCE(l.from_entity, l.entity_id)"
        " FROM entity_labels l JOIN entities e ON e.id = l.entity_id"
        " WHERE COALESCE(e.canonical_id, e.id) = ? ORDER BY l.label",
        (entity_id,),
    ):
        label, doc, owner = str(r[0]), r[1], int(r[2])
        if q not in label.lower() or not doc_visible(doc, hidden):
            continue
        for end in ("src", "dst"):
            for (src_doc,) in con.execute(
                f"SELECT DISTINCT source_doc FROM edges WHERE {end} = ?"
                f" AND valid_to IS NULL AND {_ASSERTED}",
                (owner,),
            ):
                if doc_visible(src_doc, hidden):
                    return label
    return None


def _said_openly(
    con: sqlite3.Connection, entity_id: int, hidden: frozenset[int]
) -> bool:
    """Whether a live edge of the entity (or of its aliases) comes from a
    document the viewer may see, or from none."""
    group = sorted(with_aliases(con, [entity_id]))
    marks = ",".join("?" * len(group))
    for end in ("src", "dst"):
        for (doc,) in con.execute(
            f"SELECT DISTINCT source_doc FROM edges WHERE {end} IN ({marks})"
            f" AND valid_to IS NULL AND {_ASSERTED}",
            group,
        ):
            if doc_visible(doc, hidden):
                return True
    return False


def _named(
    con: sqlite3.Connection, name: str, etype: str, *, follow: bool
) -> int | None:
    """The entity of this type that answers to ``name``, or None: the one
    called that, else the one unmerged entity carrying it as a label (two
    of one type sharing a label is a question, not an answer). The one
    called that is itself when not ``follow``: ``store.link`` writes an
    edge to the row it names, and a read follows it to its survivor."""
    row = con.execute(
        "SELECT id, canonical_id FROM entities WHERE name = ? AND type = ?",
        (name, etype),
    ).fetchone()
    if row is not None:
        return int((follow and row["canonical_id"]) or row["id"])
    known = con.execute(
        "SELECT DISTINCT e.id FROM entity_labels l JOIN entities e"
        " ON e.id = l.entity_id WHERE l.label = ? COLLATE NOCASE"
        " AND e.type = ? AND e.canonical_id IS NULL LIMIT 2",
        (name, etype),
    ).fetchall()
    return int(known[0]["id"]) if len(known) == 1 else None


class SelfLoop(ValueError):
    """An edge whose two ends are one thing: refused by ``link``."""


def _canonical_of(con: sqlite3.Connection, entity_id: int) -> int:
    row = con.execute(
        "SELECT COALESCE(canonical_id, id) FROM entities WHERE id = ?", (entity_id,)
    ).fetchone()
    return int(row[0]) if row else entity_id


@dataclass
class Edge:
    src: str
    src_type: str
    rel: str
    dst: str
    dst_type: str


def _entity_id(con: sqlite3.Connection, name: str, etype: str) -> int:
    """The entity of this type called ``name``, created if there is none.

    A name the graph already knows this thing by counts: ``Olivenöl`` is
    a label of ``olive oil``, so a German recipe naming it again lands on
    the entity the vocabulary pass folded it into rather than starting
    the split over (`docs/stratification.md`, step 5). Only an unmerged
    entity of the same type, and only when exactly one answers — two
    entities of one type sharing a label is a question, and a question is
    not resolved by picking the lower id.
    """
    known = _named(con, name, etype, follow=False)
    if known is not None:
        return known
    con.execute(
        "INSERT OR IGNORE INTO entities (name, type) VALUES (?,?)", (name, etype)
    )
    made = con.execute(
        "SELECT id FROM entities WHERE name = ? AND type = ?", (name, etype)
    ).fetchone()["id"]
    # a new entity answers to its own name from the start, so the labels
    # are the whole truth about what a thing is called and the name
    # column can be rebuilt from them (migration 23, docs/identity.md)
    con.execute(
        "INSERT OR IGNORE INTO entity_labels (entity_id, label, kind, producer)"
        " VALUES (?, ?, 'pref', 'baseline')",
        (made, name),
    )
    return int(made)


def _link(
    con: sqlite3.Connection,
    edge: Edge,
    *,
    confidence: str = "EXTRACTED",
    source_doc: int | None = None,
    ontology_version: str | None = None,
    evidence: str | None = None,
    producer: str | None = None,
    run: str | None = None,
    world_from: str | None = None,
    world_to: str | None = None,
    place: tuple[int, int, str] | None = None,
) -> int:
    """Insert a currently-valid edge; entities are created on demand.

    Types are validated against the current ontology (invariant 9); the edge
    is stamped with that ontology's version unless one is given. ``evidence``
    is a short quote from ``source_doc`` that supports the edge.

    ``world_from`` and ``world_to`` are when the fact holds in the world,
    as the source states it (a year, a month or a day, ``dates.parse``),
    beside ``valid_from``, which is when prax wrote it. ``world_to`` may be
    ``unknown``: ended, at a date nobody gives. A date that does not parse
    is refused (ValueError), so nothing guessed is stored.

    ``place`` is where ``evidence`` stood: its ``(start, end)`` in the text
    artifact of ``source_doc`` and that artifact's hash (migration 48,
    ``text.quotes.place``), so a re-read can say whether it still stands
    there (``evidence_place``).
    """
    if source_doc is not None and document_hidden(con, source_doc):
        # a restricted viewer writes to nothing it may not see: as if absent
        raise ValueError(f"no such document: {source_doc}")
    if confidence not in CONFIDENCE_LEVELS:
        raise ValueError(f"confidence must be one of {CONFIDENCE_LEVELS}")
    onto = ontology.current()
    onto.check_edge(edge.src_type, edge.rel, edge.dst_type)
    if ontology_version is None:
        ontology_version = onto.version
    begin = _world_date(world_from, "world_from")
    end = (
        (None, "unknown")
        if str(world_to or "").strip().lower() == "unknown"
        else _world_date(world_to, "world_to")
    )
    # "digital waveguide extends digital waveguide", a paper citing itself,
    # a page linking to itself: a fact of a thing about itself says nothing,
    # under one name or two a merge made one (AV, 2026-11-17). One name is
    # refused before an entity is made for it; two names that resolve to
    # one thing are both known already, so nothing was made either
    loop = SelfLoop(f"{edge.src!r} {edge.rel} {edge.dst!r}: an edge to itself")
    if (edge.src, edge.src_type) == (edge.dst, edge.dst_type):
        raise loop
    src = _entity_id(con, edge.src, edge.src_type)
    dst = _entity_id(con, edge.dst, edge.dst_type)
    if _canonical_of(con, src) == _canonical_of(con, dst):
        raise loop
    # which document a node of a document type is, kept the first time an
    # edge reaches it (migration 69, ``node_document``)
    _claim_node(con, src, edge.src_type, edge.src, source_doc, onto)
    _claim_node(con, dst, edge.dst_type, edge.dst, source_doc, onto)
    spot = place if place is not None else (None, None, None)
    return _insert_edge(
        con,
        {
            "src": src,
            "dst": dst,
            "rel": edge.rel,
            "confidence": confidence,
            "source_doc": source_doc,
            "ontology_version": ontology_version,
            "evidence": evidence,
            "producer": producer,
            "run": run,
            "world_from": begin[0],
            "world_from_precision": begin[1],
            "world_to": end[0],
            "world_to_precision": end[1],
            "evidence_start": spot[0],
            "evidence_end": spot[1],
            "evidence_text_hash": spot[2],
        },
    )


link = _serialized(_committing(_link))


@_reading
def evidence_place(con: sqlite3.Connection, edge_id: int) -> dict[str, Any] | None:
    """Where an edge's quote stood and where it stands now: ``stood`` (its
    range in the text it was read from, and that text's hash), and
    ``stands``: ``where it stood`` (the document's text is the same one),
    ``moved`` (the text changed; the quote is found at ``now``) or
    ``gone`` (the quote is in the text no more). An edge whose evidence is
    a note (``NOTED``) says so, ``note`` naming who wrote it, whatever an
    older pass stamped. None for an edge with no place recorded or no
    document."""

    row = con.execute(
        "SELECT e.evidence, e.source_doc, e.evidence_start, e.evidence_end,"
        " e.evidence_text_hash, e.producer, d.text_hash FROM edges e"
        " LEFT JOIN documents d ON d.id = e.source_doc WHERE e.id = ?",
        (edge_id,),
    ).fetchone()
    if row is not None and row["evidence"] and noted(row["producer"]):
        return {"stands": "a note, not a quote", "note": row["producer"]}
    if row is None or row["evidence_text_hash"] is None:
        return None
    stood = {
        "start": row["evidence_start"],
        "end": row["evidence_end"],
        "text_hash": row["evidence_text_hash"],
    }
    if stood["start"] is None:
        # looked for (the ``places`` pass) and not found in that text
        return {"stood": stood, "stands": "not in the text it was looked for in"}
    if row["text_hash"] == row["evidence_text_hash"]:
        return {"stood": stood, "stands": "where it stood"}
    if row["text_hash"] is None:
        return {"stood": stood, "stands": "gone"}
    text = _read_archive(str(row["text_hash"])).decode("utf-8", "replace")
    now = quotes.place(text, row["evidence"])
    if now is None:
        return {"stood": stood, "stands": "gone"}
    return {
        "stood": stood,
        "stands": "moved",
        "now": {"start": now[0], "end": now[1], "text_hash": row["text_hash"]},
    }


@_reading
def run_edges(
    con: sqlite3.Connection, *, producer: str, run: str
) -> list[dict[str, Any]]:
    """The live edges one producer wrote in one run: ``id``, ``source_doc``,
    ``src``, ``rel`` and ``dst`` (the names they were written with). What a
    pass that keeps its own edges in step (a project's links) compares
    against before it adds or ends one."""
    rows = con.execute(
        "SELECT e.id, e.source_doc, s.name AS src, e.rel, t.name AS dst"
        " FROM edges e JOIN entities s ON s.id = e.src JOIN entities t ON t.id = e.dst"
        " WHERE e.producer = ? AND e.run = ? AND e.valid_to IS NULL ORDER BY e.id",
        (producer, run),
    ).fetchall()
    return [dict(r) for r in rows]


@_reading
def _node_name(con: sqlite3.Connection, doc_id: int) -> tuple[str, bool, sqlite3.Row]:
    """A document's node name (``document_node``), whether it is a
    picture's or a recording's, and its row; NotFound as there."""
    row = con.execute(
        "SELECT title, mime, text_hash, json_extract(meta, '$.domains') AS domains"
        " FROM documents WHERE id = ?",
        (doc_id,),
    ).fetchone()
    if row is None or not row["title"] or document_hidden(con, doc_id):
        raise NotFound(f"no such document: {doc_id}")
    name, media = node_name_of(row, doc_id)
    return name, media, row


def _media_node(
    con: sqlite3.Connection, doc_id: int, row: sqlite3.Row
) -> tuple[int, str, str] | None:
    """The node a picture or a recording already has (``entities.doc_id``,
    migration 69): ``(id, name, type)`` of the unmerged entity kept on it
    under its file-and-number name, or None. Its name was given while it
    had no text, and a reading or a transcription that gives it one must
    not give it a second node by its title (the quality review of
    2026-11-11, finding 2)."""
    if not (mimes.is_picture(row["mime"]) or mimes.is_recording(row["mime"])):
        return None
    got = con.execute(
        "SELECT id, name, type FROM entities WHERE doc_id = ? AND name = ?"
        " AND canonical_id IS NULL ORDER BY id LIMIT 1",
        (doc_id, media_node_name(str(row["title"]), doc_id)),
    ).fetchone()
    return None if got is None else (int(got[0]), str(got[1]), str(got[2]))


def doc_node_ids(
    con: sqlite3.Connection, doc_id: int, onto: ontology.Ontology | None = None
) -> list[int]:
    """The entities that are this document in the graph: those called by
    its node name (``document_node``) as a document of any type (a reading
    and an importer may name it a ``paper`` and a ``datasheet``, and a
    ``concept`` of the same name is another thing), unmerged, with every
    row folded into them. One of that name merged into another thing is
    that thing's. What its own edges start from and its citations end at;
    empty when the graph has no node for it yet, NotFound as
    ``document_node``."""
    name, _, row = _node_name(con, doc_id)
    kept = _media_node(con, doc_id, row)
    if kept is not None:
        name = kept[1]
    onto = onto or ontology.current()
    canon = {
        int(r[0])
        for r in con.execute(
            "SELECT id, type FROM entities WHERE name = ? AND canonical_id IS NULL",
            (name,),
        )
        if r[1] in onto.entity_types and onto.is_a(str(r[1]), "document")
    }
    return sorted(with_aliases(con, canon))


def node_document(con: sqlite3.Connection, name: str, etype: str) -> int | None:
    """The document a node is, the reverse of ``document_node``: the one
    kept on the entity of that name and type (migration 69), or on the one
    it was merged into. None for a node that is no document's, or one the
    viewer may not see (the wall)."""
    row = con.execute(
        "SELECT e.doc_id, c.doc_id AS survivor FROM entities e"
        " LEFT JOIN entities c ON c.id = e.canonical_id"
        " WHERE e.name = ? AND e.type = ?",
        (name, etype),
    ).fetchone()
    doc = None if row is None else row["doc_id"] or row["survivor"]
    if doc is None or document_hidden(con, int(doc)):
        return None
    return int(doc)


def document_node(con: sqlite3.Connection, doc_id: int) -> tuple[str, str]:
    """A library document as a node of the graph, ``(name, type)``: its
    title, and the type its entity already has (a project page is a
    ``project`` and any other page a ``page``, whatever wrote to it; else
    the document type the most edges reach it as; else the one type its
    domains let a document be, which its extraction will name it by: a
    research document is a ``paper``; else ``document``). A picture or a
    recording with no text of its own is named by its file and its number,
    ``IMG_0001.JPG (#32778)``: two cameras' ``IMG_0001.JPG`` are two
    photos, and one entity of that name would say both were taken in
    either place (``media_node_name``). A
    document that does not exist, has no title or is hidden from this
    viewer is a KeyError, as if absent (the wall)."""
    title, media, row = _node_name(con, doc_id)
    if media:
        return title, "document"
    kept = _media_node(con, doc_id, row)
    if kept is not None:
        return kept[1], kept[2]
    page = con.execute("SELECT kind FROM pages WHERE doc_id = ?", (doc_id,)).fetchone()
    if page is not None:
        return title, "project" if page["kind"] == "project" else "page"
    onto = ontology.current()
    best: tuple[int, str] | None = None
    for r in con.execute(
        "SELECT e.type, (SELECT count(*) FROM edges x WHERE (x.src = e.id"
        " OR x.dst = e.id) AND x.valid_to IS NULL) AS n FROM entities e"
        " WHERE e.name = ? AND e.canonical_id IS NULL",
        (title,),
    ):
        etype = str(r["type"])
        if (
            etype in onto.entity_types
            and onto.is_a(etype, "document")
            and (best is None or int(r["n"]) > best[0])
        ):
            best = (int(r["n"]), etype)
    if best:
        return title, best[1]
    domains = json.loads(row["domains"]) if row["domains"] else None
    kinds = onto.for_domains(domains).self_types if domains else ()
    return title, kinds[0] if len(kinds) == 1 else "document"


def _world_date(value: str | None, name: str) -> tuple[str | None, str | None]:
    """A world date and its precision, or two Nones for none."""
    if not value:
        return None, None
    got = dates.parse(value)
    if got is None:
        raise ValueError(f"{name}: a year, a month or a day, not {value!r}")
    return got


def held_at(alias: str, as_of: str | None = None) -> tuple[str, list[str]]:
    """The SQL that keeps the edges prax held at a moment (record time),
    and its arguments: written at or before ``as_of`` and not ended before
    it; without one, the edges in force now. One place says it (Utopia's
    ``record_axis``), so "as of" means one thing in every read that takes
    it. The world's time is another question (``world_from``/``world_to``).
    """
    if not as_of:
        return f"{alias}.valid_to IS NULL", []
    got = dates.parse(as_of)
    if got is None and not _MOMENT_ISO.fullmatch(as_of):
        raise ValueError(f"as_of: a date or a UTC moment, not {as_of!r}")
    moment = as_of if _MOMENT_ISO.fullmatch(as_of) else _end_of(got)
    held = (
        f"{alias}.valid_from <= ?"
        f" AND ({alias}.valid_to IS NULL OR {alias}.valid_to > ?)"
    )
    return held, [moment, moment]


def held_in_world(alias: str, world_at: str | None = None) -> tuple[str, list[str]]:
    """The SQL that keeps the facts that hold in the world at a date, as
    their sources state it (``world_from``/``world_to``), and its
    arguments; beside ``held_at``, which is record time. A date meets a
    span when the two meet at the coarser of their precisions, so "2019"
    meets a fact from 2019-07 and "2019-07" one from 2019. A fact no
    source dated is kept, because an undated fact is not one known to
    fail, and so is the start of one whose end nobody gives
    (``world_to_precision`` 'unknown'); the walk says which facts were
    dated. Without a date, every fact."""
    if not world_at:
        return "1 = 1", []
    got = dates.parse(world_at)
    if got is None:
        raise ValueError(f"world_at: a year, a month or a day, not {world_at!r}")
    day = got[0]
    a = alias
    held = (
        f"({a}.world_from IS NULL OR substr({a}.world_from, 1, length(?))"
        f" <= substr(?, 1, length({a}.world_from)))"
        f" AND ({a}.world_to IS NULL OR substr({a}.world_to, 1, length(?))"
        f" >= substr(?, 1, length({a}.world_to)))"
    )
    return held, [day, day, day, day]


def _changed_between(
    alias: str, side: str, begin: str, end: str
) -> tuple[str, list[str], str]:
    """The SQL that keeps the edges prax wrote (``added``) or ended
    (``ended``) between two moments of record time, its arguments, and the
    column that says when. Beside ``held_at``, so a period on record time
    is said in one place too."""
    column = {"added": "valid_from", "ended": "valid_to"}[side]
    return (
        (
            f"{alias}.{column} IS NOT NULL AND {alias}.{column} >= ?"
            f" AND {alias}.{column} <= ?"
        ),
        [begin, end],
        f"{alias}.{column}",
    )


_MOMENT_ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


def _end_of(got: tuple[str, str] | None) -> str:
    """A date as the last moment of its span, so "as of 2026-10" holds
    what prax held at the end of October."""
    assert got is not None
    date, precision = got
    if precision == "year":
        return f"{date}-12-31T23:59:59Z"
    if precision == "month":
        return f"{date}-31T23:59:59Z"  # sorts after every day of the month
    return f"{date}T23:59:59Z"


def _fact_edges(
    con: sqlite3.Connection,
    edge: Edge,
    columns: str,
    *,
    source_doc: int | None = None,
    producer: str | None = None,
) -> list[sqlite3.Row]:
    """The live edges that state the fact ``edge`` names (AV, 2026-11-21).

    An edge is one reader's assertion; the fact is its relation between
    the things its two names stand for. Each name is read as ``link``
    resolves it (the entity called that, else the one that carries it as
    a label) and followed to its survivor, and an edge written under any
    name of that survivor's group states the fact: a merge or a rename
    since does not hide it. Before this, an edge was found only under the
    exact names written, so a pass that asked again after a merge wrote
    the fact a second time.

    ``source_doc`` keeps one document's edges; ``producer`` one reader's,
    the producer or it with a ``/`` suffix (the prompt's version:
    ``store.prompted``)."""
    a = _named(con, edge.src, edge.src_type, follow=True)
    if a is None:
        return []
    return _edges_named(
        con,
        edge.rel,
        edge.dst,
        edge.dst_type,
        columns,
        src=a,
        source_doc=source_doc,
        producer=producer,
    )


def _edges_named(
    con: sqlite3.Connection,
    rel: str,
    dst: str,
    dst_type: str,
    columns: str,
    *,
    src: int | None = None,
    source_doc: int | None = None,
    producer: str | None = None,
) -> list[sqlite3.Row]:
    """The live ``rel`` edges into the thing ``dst`` names, under any name
    of its group, from the entity ``src`` (any name of its group) or from
    anything; ``_fact_edges`` says how a name is read, and what
    ``source_doc`` and ``producer`` keep."""
    b = _named(con, dst, dst_type, follow=True)
    if b is None:
        return []
    dsts = sorted(with_aliases(con, [b]))
    where = ["e.valid_to IS NULL", "e.rel = ?", f"e.dst IN ({marks(len(dsts))})"]
    args: list[Any] = [rel, *dsts]
    if src is not None:
        srcs = sorted(with_aliases(con, [src]))
        where.append(f"e.src IN ({marks(len(srcs))})")
        args += srcs
    if source_doc is not None:
        where.append("e.source_doc = ?")
        args.append(source_doc)
    if producer is not None:
        where.append("(e.producer = ? OR substr(e.producer, 1, ?) = ?)")
        args += [producer, len(producer) + 1, producer + "/"]
    return con.execute(
        f"SELECT {columns} FROM edges e WHERE {' AND '.join(where)} ORDER BY e.id",
        args,
    ).fetchall()


@_reading
def find_edges(
    con: sqlite3.Connection,
    edge: Edge,
    *,
    source_doc: int | None = None,
    producer: str | None = None,
) -> list[int]:
    """Ids of the live edges that state this fact (``_fact_edges``): its
    relation between the things its names stand for, whatever name each
    edge was written under.

    A writer asks whether its own source states the fact already: an
    extraction or an import its document and itself (``source_doc``,
    ``producer``), a reading settled from the review queue its document.
    Without either, any source: for a fact of the graph itself (an
    edition ``part_of`` its series), or a pass that leaves a fact another
    reader holds. A second document stating a fact is a second edge, its
    own evidence (invariant 8)."""
    return [
        int(r["id"])
        for r in _fact_edges(
            con, edge, "e.id", source_doc=source_doc, producer=producer
        )
    ]


@_reading
def stated_by_document(
    con: sqlite3.Connection, doc_id: int, *, producer: str = ""
) -> list[tuple[str, frozenset[str]]]:
    """What the document's live edges state, one per relation and target
    thing, with every name that thing answers to in lower case (its rows
    folded together and their labels), its citations aside; with
    ``producer``, only the edges of the producers whose name begins with
    it. The reference an extraction of the document is compared with
    (``prax bench``, the extract suite): one reader's, so a model is not
    measured against what it wrote itself, and under any name of the
    target, so "MFCC" meets "mel-frequency cepstral coefficients" where
    the library knows them as one (review of 2026-12-11)."""
    facts = {
        (str(r[0]), int(r[1]))
        for r in con.execute(
            "SELECT x.rel, COALESCE(t.canonical_id, t.id) FROM edges x"
            " JOIN entities t ON t.id = x.dst"
            " WHERE x.source_doc = ? AND x.valid_to IS NULL AND x.rel != 'cites'"
            " AND substr(x.producer, 1, length(?)) = ?",
            (doc_id, producer, producer),
        )
    }
    names: dict[int, set[str]] = {}
    for canon in {c for _, c in facts}:
        group = sorted(with_aliases(con, [canon]))
        got = names.setdefault(canon, set())
        for sql in (
            "SELECT name FROM entities WHERE id IN ({ids})",
            "SELECT label FROM entity_labels WHERE entity_id IN ({ids})",
        ):
            got |= {str(r[0]).lower() for r in rows_in(con, sql, group)}
    return sorted((rel, frozenset(names[c])) for rel, c in facts)


@_reading
def documents_read_by(
    con: sqlite3.Connection, producer: str, among: Iterable[int] | None = None
) -> list[int]:
    """The open, live documents with live edges of a producer whose name
    begins with ``producer``: where an extraction can be compared with that
    reader's (``prax bench``); with ``among``, only those of these ids (a
    set a person listed). Personal documents are never in it."""
    sql = (
        "SELECT DISTINCT x.source_doc FROM edges x"
        " JOIN documents d ON d.id = x.source_doc"
        " WHERE x.valid_to IS NULL AND substr(x.producer, 1, length(?)) = ?"
        f" AND {live('d')} AND NOT {personal_sql('d')}"
    )
    if among is None:
        rows = con.execute(sql + " ORDER BY x.source_doc", (producer, producer))
    else:
        rows = rows_in(  # type: ignore[assignment]
            con,
            sql + " AND x.source_doc IN ({ids})",
            sorted({int(i) for i in among}),
            before=(producer, producer),
        )
    return sorted(int(r[0]) for r in rows)


@_reading
def facts_read_by(
    con: sqlite3.Connection, producer: str, *, dated: bool = False
) -> list[dict[str, Any]]:
    """The live, quoted facts of a producer whose name begins with
    ``producer`` in the open, live documents, each with its ends' names and
    types and its confidence; with ``dated``, those that say when they hold
    (``prax bench``, the types and the control of the dated facts). Personal
    documents are never in it."""
    rows = con.execute(
        "SELECT x.id, x.source_doc AS doc, s.name AS src, s.type AS src_type, x.rel,"
        " t.name AS dst, t.type AS dst_type, x.evidence, x.world_from, x.world_to,"
        " x.confidence FROM edges x"
        " JOIN entities s ON s.id = x.src JOIN entities t ON t.id = x.dst"
        " JOIN documents d ON d.id = x.source_doc WHERE x.valid_to IS NULL"
        " AND x.evidence IS NOT NULL AND substr(x.producer, 1, length(?)) = ?"
        + (" AND x.world_from IS NOT NULL" if dated else "")
        + f" AND {live('d')} AND NOT {personal_sql('d')} ORDER BY x.id",
        (producer, producer),
    )
    return [dict(r) for r in rows]


@_reading
def document_edges_of(
    con: sqlite3.Connection, edge: Edge, doc_id: int
) -> list[dict[str, Any]]:
    """The live edges of this fact (``_fact_edges``) that ``doc_id``
    states, with their world dates."""
    rows = _fact_edges(
        con,
        edge,
        "e.id, e.world_from, e.world_to, e.world_to_precision",
        source_doc=doc_id,
    )
    return [dict(r) for r in rows]


@_reading
def edges_into(
    con: sqlite3.Connection,
    rel: str,
    dst: str,
    dst_type: str,
    *,
    producer: str | None = None,
) -> list[dict[str, Any]]:
    """The live ``rel`` edges into the thing ``dst`` names, written under
    any name of its group (a name read as ``_fact_edges`` reads it), from
    the documents the viewer may see: ``{id, src, source_doc, evidence}``,
    ``src`` the canonical entity it comes from, oldest first; with
    ``producer``, one reader's (its ``prompted``
    versions too). A derived edge one of whose premises the viewer may not
    see is left out with them (``hidden_by_premise``). Which pieces are in
    a maqam, for ``melody(maqam=)``."""
    rows = _edges_named(
        con,
        rel,
        dst,
        dst_type,
        "e.id, e.source_doc, e.evidence, e.src",
        producer=producer,
    )
    hidden = hidden_documents(con)
    shown = [r for r in rows if r[1] is None or int(r[1]) not in hidden]
    derived = hidden_by_premise(con, [int(r[0]) for r in shown], hidden)
    return [
        {
            "id": int(r[0]),
            "src": canonical_entity(con, int(r[3])),
            "source_doc": r[1],
            "evidence": r[2],
        }
        for r in shown
        if int(r[0]) not in derived
    ]


@_serialized
def end_edge(
    con: sqlite3.Connection,
    edge_id: int,
    *,
    run: str,
    corrected_by: int | None = None,
) -> bool:
    """End a live edge for ``run`` and record it (``_end_edges``), with
    the edge that corrects it where there is one. False when the edge was
    not live."""
    ended = _end_edges(con, [edge_id], run=run, corrected_by=corrected_by)
    con.commit()
    return bool(ended)


@_serialized
def end_edges(
    con: sqlite3.Connection, edge_ids: list[int], *, run: str | None = None
) -> list[int]:
    """End these edges where they are still live, ``END_BATCH`` to a commit,
    and with ``run`` record each ending (``edge_endings``) so
    ``restore_run`` can undo it. Returns the ids this call ended; one
    another pass ended first is left out."""
    ended: list[int] = []
    for i in range(0, len(edge_ids), END_BATCH):
        ended.extend(_end_edges(con, edge_ids[i : i + END_BATCH], run=run))
        con.commit()
    return ended


def _correct_edge(
    con: sqlite3.Connection,
    edge_id: int,
    edge: Edge,
    *,
    run: str,
    producer: str | None = None,
    confidence: str = "INFERRED",
    evidence: str | None = None,
) -> int | None:
    """End a live edge for ``run`` and state ``edge`` in its place, from
    the old one's document, evidence (unless another is given) and world
    dates, recording which corrects which (``edge_endings.corrected_by``,
    migration 46; ``why`` shows it both ways). One write: a failure leaves
    neither half. Returns the new edge's id, None when the old one was no
    longer live; refuses (ValueError) what the ontology does not take."""
    old = con.execute(
        "SELECT source_doc, evidence, world_from, world_to FROM edges"
        " WHERE id = ? AND valid_to IS NULL",
        (edge_id,),
    ).fetchone()
    if old is None:
        return None
    new = _link(
        con,
        edge,
        confidence=confidence,
        source_doc=old["source_doc"],
        evidence=evidence if evidence is not None else old["evidence"],
        producer=producer,
        run=run,
        world_from=old["world_from"],
        world_to=old["world_to"],
    )
    _end_edges(con, [edge_id], run=run, corrected_by=new)
    return new


correct_edge = _serialized(_committing(_correct_edge))


@_reading
def canonical_entity(con: sqlite3.Connection, entity_id: int) -> int:
    """The entity this one is folded into, or itself; NotFound when there
    is none. A merge points every row at the survivor (``merge_entities``
    flattens), so one step is the whole way."""
    row = con.execute(
        "SELECT canonical_id FROM entities WHERE id = ?", (entity_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"no such entity: {entity_id}")
    return int(row["canonical_id"] or entity_id)


def with_aliases(con: sqlite3.Connection, ids: Iterable[int]) -> set[int]:
    """These entities and every row folded into them: an edge names the
    row it was written to, so a read of an entity's edges reads these."""
    ids = {int(i) for i in ids}
    return ids | {
        int(r[0])
        for r in rows_in(
            con, "SELECT id FROM entities WHERE canonical_id IN ({ids})", sorted(ids)
        )
    }


def alias_group(con: sqlite3.Connection, entity_id: int) -> tuple[int, list[int]]:
    """The canonical entity of ``entity_id`` and its group (itself and
    the rows folded into it, by id); NotFound when there is none."""
    canon = canonical_entity(con, entity_id)
    return canon, sorted(with_aliases(con, [canon]))


def _invalidate_edge(
    con: sqlite3.Connection, edge_id: int, *, run: str | None = None
) -> None:
    """End an edge's validity now (``valid_to``); the old edge stays as
    history (invariant 8). With ``run``, the ending is recorded
    (``_end_edges``), so ``restore_run`` undoes a page's revision or a
    project's sync whole. NotFound when the edge was not live: a write
    that means to end it says so (``end_edge`` answers False instead).
    Correcting an edge is ``correct_edge``."""
    if not _end_edges(con, [edge_id], run=run):
        raise NotFound(f"no such currently valid edge: {edge_id}")


invalidate_edge = _serialized(_committing(_invalidate_edge))


# A model's producer may name, after it, the version of the instructions it
# was given (``qwen3@127.0.0.1:8080/prompt2``; AV, 2026-11-19). A model's
# earlier readings are its own under any prompt: a re-reading supersedes
# them, and retiring the model retires them all.
PROMPT_MARK = "/prompt"
_PROMPTED = re.compile(r"(?P<reader>.+)/prompt(?P<prompt>\d+)")
# the producer itself, or it with a prompt's mark (":" sorts after "9")
_SAME_READER = "(producer = ? OR (producer >= ? AND producer < ?))"


def _reader_args(producer: str) -> tuple[str, str, str]:
    reader = reader_of(producer)[0]
    return (producer, f"{reader}{PROMPT_MARK}0", f"{reader}{PROMPT_MARK}:")


def prompted(producer: str, prompt: int | None) -> str:
    """The producer an edge is written under: the model's name, and the
    version of its prompt after it when there is one."""
    return producer if prompt is None else f"{producer}{PROMPT_MARK}{prompt}"


def reader_of(producer: str) -> tuple[str, int | None]:
    """A producer as the model's name and its prompt's version (None for a
    producer that names none): the reverse of ``prompted``."""
    m = _PROMPTED.fullmatch(producer)
    return (m.group("reader"), int(m.group("prompt"))) if m else (producer, None)


@_serialized
def retire_reading(
    con: sqlite3.Connection,
    doc_id: int,
    *,
    producer: str,
    except_version: str,
    reviews: bool = True,
) -> int:
    """End the live edges ``producer`` wrote from this document under any
    ontology version but ``except_version``: a producer re-reading a
    document under its current subset (another domain, a grown module)
    supersedes its own earlier reading. Other producers' edges stay.
    History is kept (invariant 8); returns how many edges.

    ``reviews`` also drops the document's open review items, which the
    new reading queues again: right for an extraction, wrong for a pass
    that queues none (the markup and references passes), which would
    drop the extraction's misfits with nothing to put them back."""
    cur = con.execute(
        f"UPDATE edges SET valid_to = {_NOW} WHERE valid_to IS NULL"
        f" AND source_doc = ? AND {_SAME_READER}"
        " AND coalesce(ontology_version, '') != ?",
        (doc_id, *_reader_args(producer), except_version),
    )
    # the earlier reading's open review items are superseded as well: the
    # new reading queues its own misfits against the ontology it was read
    # under (review items carry no producer, so this is per document)
    if reviews:
        con.execute(
            f"UPDATE review_queue SET resolution = 'dropped', resolved_at = {_NOW}"
            " WHERE source_doc = ? AND resolution IS NULL"
            " AND coalesce(ontology_version, '') != ?",
            (doc_id, except_version),
        )
    con.commit()
    return cur.rowcount


@dataclass(frozen=True)
class Stated:
    """A fact a reading states: the edge, the document it is read from,
    its quote, when it holds in the world and how sure it is."""

    edge: Edge
    source_doc: int
    evidence: str | None = None
    world_from: str | None = None
    confidence: str = "EXTRACTED"


@dataclass
class Synced:
    """What ``sync_facts`` did: per fact (in the order given) ``added``,
    ``kept``, ``existing`` (live from another reading, left to it) or
    ``refused`` (the store would not take it), and how many of the
    earlier facts it ended."""

    states: list[str]
    ended: int = 0

    def count(self, state: str) -> int:
        return self.states.count(state)


def _sync_facts(
    con: sqlite3.Connection,
    facts: Iterable[Stated],
    *,
    producer: str,
    run: str,
    doc: int | None = None,
    quotes_count: bool = True,
    defer: bool = False,
    end_run: str | None = None,
) -> Synced:
    """Make one reading's live edges the facts it states now: a document's
    edges from ``producer`` (``doc``), or else the edges ``producer`` wrote
    in ``run``. A fact already live there is kept, as it was, under its
    id; a new one is linked; one no longer stated is ended (never
    deleted), its ending recorded under ``end_run`` when given, so
    ``restore_run`` takes it back.

    The same fact is the same ends, relation, document, world date and
    confidence, and the same quote unless ``quotes_count`` is off (a
    project's link keeps its first words). An end is the entity its name
    answers to (``_named``, followed to its survivor) and its type, not the
    name an edge's entity carries now: a fact stated as "maqam Rast" lands
    on the entity called "maqām Rast", and one renamed by the ``names``
    pass or merged since is the same, so neither is ended and stated
    again on every re-read (2026-12-13). The ontology's
    version is not part of it: a fact written under an earlier version is
    kept while the current one still accepts its relation and types, so a
    bump of an unrelated module (kitchen's) restates nothing (quality
    review 2026-11-11, finding 6). A re-read that finds the same facts
    writes nothing. Ending each and stating it again under a new id, which
    the markup and reference passes did until 2026-11-10, left what points
    at an edge (premises, a face's name, a correction) on an ended one,
    and filled the changes with facts that had not changed (structure
    review finding 16).

    ``defer`` leaves a fact that is live from another reading (any
    producer, any document) to it, counted ``existing``. A world date the
    store cannot read is dropped and the fact stated without it."""
    scope = "e.source_doc = ?" if doc is not None else "e.run = ?"
    args: tuple[Any, ...] = (doc if doc is not None else run, producer)
    held: dict[tuple[Any, ...], list[int]] = {}
    older: set[int] = set()  # written under another version than the current
    for r in con.execute(
        "SELECT e.id, e.source_doc, COALESCE(s.canonical_id, s.id) AS src,"
        " s.type AS src_type, e.rel,"
        " COALESCE(t.canonical_id, t.id) AS dst, t.type AS dst_type,"
        " e.evidence, e.world_from,"
        " e.confidence, e.ontology_version FROM edges e"
        " JOIN entities s ON s.id = e.src JOIN entities t ON t.id = e.dst"
        f" WHERE {scope} AND e.producer = ? AND e.valid_to IS NULL ORDER BY e.id",
        args,
    ):
        key = (
            r["source_doc"],
            r["src"],
            r["src_type"],
            r["rel"],
            r["dst"],
            r["dst_type"],
            r["world_from"],
            r["confidence"],
            r["evidence"] if quotes_count else None,
        )
        held.setdefault(key, []).append(int(r["id"]))
        if r["ontology_version"] != ontology.current().version:
            older.add(int(r["id"]))
    onto = ontology.current()
    # this reading's own edges are not another's: a changed quote is restated
    ours_all = {i for ids in held.values() for i in ids}
    kept: set[int] = set()
    stated: set[tuple[Any, ...]] = set()
    states: list[str] = []
    for fact in facts:
        e = fact.edge
        begin = None
        if fact.world_from:
            try:
                begin = _world_date(fact.world_from, "world_from")[0]
            except ValueError:
                begin = None
        same = (begin, fact.confidence, fact.evidence if quotes_count else None)
        named = (fact.source_doc, e.src, e.src_type, e.rel, e.dst, e.dst_type)
        if (*named, *same) in stated:  # the same fact twice in one reading
            states.append("existing")
            continue
        stated.add((*named, *same))
        a = _named(con, e.src, e.src_type, follow=True)
        b = _named(con, e.dst, e.dst_type, follow=True)
        ours = None
        if a is not None and b is not None:
            key = (fact.source_doc, a, e.src_type, e.rel, b, e.dst_type, *same)
            ours = held.get(key)
        if ours and ours[0] in older:
            try:
                onto.check_edge(e.src_type, e.rel, e.dst_type)
            except ValueError:
                ours = None  # no longer accepted: ended, and refused below
        if ours:
            kept.add(ours[0])
            states.append("kept")
            continue
        if defer and set(find_edges(con, e)) - ours_all:
            states.append("existing")
            continue
        try:
            _link(
                con,
                e,
                confidence=fact.confidence,
                source_doc=fact.source_doc,
                evidence=fact.evidence,
                producer=producer,
                run=run,
                world_from=begin,
            )
        except ValueError:
            states.append("refused")
            continue
        states.append("added")
    stale = [i for ids in held.values() for i in ids if i not in kept]
    ended = _end_edges(con, stale, run=end_run)
    return Synced(states, ended=len(ended))


sync_facts = _serialized(_committing(_sync_facts))


def hidden_by_premise(
    con: sqlite3.Connection, edge_ids: list[int], hidden: frozenset[int]
) -> set[int]:
    """Of these edges, the derived ones (``edge_premises``) that stand on a
    premise from a hidden document: a derivation says what its premises
    say, so a viewer who may not see one may not see it either (the
    review of 2026-10-04: a module-limited token read research facts in a
    rule edge's evidence)."""
    if not hidden or not edge_ids:
        return set()
    out: set[int] = set()
    for eid, doc in rows_in(
        con,
        "SELECT p.edge_id, e.source_doc FROM edge_premises p"
        " JOIN edges e ON e.id = p.premise_id WHERE p.edge_id IN ({ids})",
        edge_ids,
    ):
        if doc is not None and int(doc) in hidden:
            out.add(int(eid))
    return out


EdgeRow = TypeVar("EdgeRow", bound=dict[str, Any])

ALSO_SHOWN = 4  # a fact's further assertions listed beside its first
_SUREST = {"EXTRACTED": 0, "INFERRED": 1, "AMBIGUOUS": 2}


def as_facts(
    rows: Iterable[dict[str, Any]],
    key: Callable[[dict[str, Any]], Hashable],
    *,
    doc: str = "source_doc",
    works: Mapping[int, int] | None = None,
) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """Edges as facts, the one grouping every read that lists facts uses
    (AV, 2026-11-21; ``docs/one-edge-per-fact.md``). An edge is one
    reader's assertion; the edges of one ``key`` (a relation between two
    canonical entities) state one fact. Before, a read listed and counted
    a fact two readers or two documents stated twice (the BWS survey,
    2026-11-17).

    Each fact is a copy of its best edge: the surest confidence, then one
    with a quote, then the oldest. It keeps that edge's fields and
    ``edge_id``, so what keys a line by its edge (the canvas, ``why``)
    still can. When more than one edge states it, ``sources`` counts the
    edges, ``support`` the witnesses (absent for one), and ``also`` lists
    the others' ``edge_id``, document and ``producer``, the first
    ``ALSO_SHOWN``. A witness is a document (``doc``), or the work it is a
    version of (``works``, a document's work as
    ``store.retrieval.works_of`` gives it; plan item AS): a preprint and
    its journal version are one witness, not two. Each fact comes with its
    edges, in the order the facts were first met."""
    of_work = works or {}

    def witness(e: dict[str, Any]) -> Hashable:
        d = e.get(doc)
        work = of_work.get(int(d)) if d is not None else None
        return ("work", work) if work is not None else ("doc", d)

    groups: dict[Hashable, list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(key(row), []).append(row)
    out: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    for group in groups.values():
        best = min(
            group,
            key=lambda e: (
                _SUREST.get(str(e.get("confidence")), len(_SUREST)),
                not e.get("evidence"),
                int(e["edge_id"]),
            ),
        )
        fact = dict(best)
        if len(group) > 1:
            witnesses = len({witness(e) for e in group})
            if witnesses > 1:
                fact["support"] = witnesses
            fact["sources"] = len(group)
            fact["also"] = [
                {
                    "edge_id": e["edge_id"],
                    doc: e.get(doc),
                    "producer": e.get("producer"),
                }
                for e in group
                if e is not best
            ][:ALSO_SHOWN]
        out.append((fact, group))
    return out


def visible_edges(
    con: sqlite3.Connection,
    rows: Iterable[EdgeRow],
    hidden: frozenset[int] | None = None,
    *,
    doc: str = "source_doc",
    edge: str = "id",
) -> list[EdgeRow]:
    """Of these edge rows, the ones the viewer may see: its document is
    visible (``doc_visible``) and, for a derived edge, every premise's is
    (``hidden_by_premise``). A row that carries ``producer`` is asked about
    its premises only when a rule wrote it; one that does not, always.
    Until 2026-11-09 a walk, a person's facts, a subgraph and ``why`` each
    wrote the two checks themselves (structure review finding 39)."""
    hidden = hidden_documents(con) if hidden is None else hidden
    out = list(rows)
    if not hidden:
        return out
    out = [r for r in out if doc_visible(r[doc], hidden)]
    derived = [
        int(r[edge])
        for r in out
        if str(r.get("producer", "rule:") or "").startswith("rule:")
    ]
    veiled = hidden_by_premise(con, derived, hidden)
    return [r for r in out if int(r[edge]) not in veiled] if veiled else out


@_reading
def edge_hidden(con: sqlite3.Connection, edge_id: int) -> bool:
    """Whether the viewer may not see this edge: there is none, its
    document is hidden, or it is derived from a premise that is."""
    row = con.execute(
        "SELECT id, source_doc FROM edges WHERE id = ?", (edge_id,)
    ).fetchone()
    return row is None or not visible_edges(con, [dict(row)])


# an edge's own record, as ``why`` gives it: what a compact walk leaves out
RECORD_FIELDS = (
    "confidence",
    "source_doc",
    "producer",
    "run",
    "ontology_version",
    "valid_from",
    "valid_to",
)


@_reading
def edge_record(con: sqlite3.Connection, edge_id: int) -> dict[str, Any] | None:
    """Who wrote an edge, in which run, under which ontology, and when it
    was held: its bookkeeping, apart from the fact. None when there is no
    such edge; the caller checks the wall first (``edge_hidden``)."""
    row = con.execute(
        f"SELECT {', '.join(RECORD_FIELDS)} FROM edges WHERE id = ?", (edge_id,)
    ).fetchone()
    return None if row is None else dict(row)


@_reading
def corrections_of(con: sqlite3.Connection, edge_id: int) -> dict[str, Any]:
    """What a repair said of an edge: the edge that corrects it
    (``corrected_by``, with the run) and the edges it corrects
    (``corrects``); empty when neither."""
    out: dict[str, Any] = {}
    row = con.execute(
        "SELECT corrected_by, run FROM edge_endings"
        " WHERE edge_id = ? AND corrected_by IS NOT NULL",
        (edge_id,),
    ).fetchone()
    if row is not None:
        out["corrected_by"] = {"edge_id": int(row[0]), "run": row[1]}
    corrects = [
        int(r[0])
        for r in con.execute(
            "SELECT edge_id FROM edge_endings WHERE corrected_by = ?", (edge_id,)
        )
    ]
    if corrects:
        out["corrects"] = corrects
    return out


restore_run = _serialized(_committing(_restore_run))


@_serialized
def retire_run(
    con: sqlite3.Connection,
    *,
    producer: str | None = None,
    run: str | None = None,
) -> int:
    """End every live edge a producer or a run wrote (both when both are
    given): what "upgrade" means once a better extractor has re-read the
    documents. History is kept (invariant 8); returns how many edges."""
    if producer is None and run is None:
        raise ValueError("retire_run needs a producer or a run")
    clauses = ["valid_to IS NULL"]
    args: list[Any] = []
    if producer is not None:
        clauses.append(_SAME_READER)
        args.extend(_reader_args(producer))
    if run is not None:
        clauses.append("run = ?")
        args.append(run)
    cur = con.execute(
        f"UPDATE edges SET valid_to = {_NOW} WHERE " + " AND ".join(clauses), args
    )
    con.commit()
    return cur.rowcount


@_reading
def provenance_summary(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Live and retired edge counts per producer and run."""
    rows = con.execute(
        """
        SELECT producer, run, sum(valid_to IS NULL) AS live,
               sum(valid_to IS NOT NULL) AS retired, min(ingested_at) AS first_at
        FROM edges GROUP BY producer, run ORDER BY first_at
        """
    ).fetchall()
    return [dict(r) for r in rows]


@_serialized
def backfill_provenance(con: sqlite3.Connection) -> dict[str, int]:
    """Fill ``producer`` and ``run`` on edges written before migration 0007,
    from the evidence prefix (citations, pages) and the source document's
    stamps (Zotero seeds, extraction). Idempotent: only NULL producers."""
    counts: dict[str, int] = {}

    def tag(
        where: str, producer: str, run_expr: str, args: tuple[Any, ...] = ()
    ) -> None:
        cur = con.execute(
            f"UPDATE edges SET producer = ?, run = {run_expr}"
            f" WHERE producer IS NULL AND {where}",
            (producer, *args),
        )
        counts[producer] = counts.get(producer, 0) + cur.rowcount

    tag("evidence LIKE 'crossref %'", "crossref", "'backfill'")
    tag("evidence LIKE 'openalex %'", "openalex", "'backfill'")
    tag("evidence LIKE 'page %' OR evidence LIKE 'project %'", "page", "'backfill'")
    tag(
        "evidence IS NULL AND rel IN ('authored_by', 'published_in') AND source_doc IN"
        " (SELECT id FROM documents WHERE json_extract(meta, '$.source') = 'zotero')",
        "zotero",
        "'backfill'",
    )
    # extraction: the source document's stamp names the model; the edge's
    # ontology version names the run
    cur = con.execute(
        """
        UPDATE edges SET
            producer = COALESCE(
                (SELECT json_extract(meta, '$.extraction.extractor') FROM documents d
                 WHERE d.id = edges.source_doc), 'extraction'),
            run = 'ontology-v' || COALESCE(ontology_version, '?')
        WHERE producer IS NULL AND evidence IS NOT NULL
        """
    )
    counts["extraction"] = cur.rowcount
    cur = con.execute(
        "UPDATE edges SET producer = 'manual', run = 'backfill' WHERE producer IS NULL"
    )
    counts["manual"] = cur.rowcount
    con.commit()
    return counts


@_reading
def select_for_extraction(
    con: sqlite3.Connection,
    *,
    ontology_version: str,
    limit: int | None = None,
    mime_prefix: str | None = None,
    min_chars: int = 0,
    domain: str | None = None,
    onto: ontology.Ontology | None = None,
    sources: tuple[str, ...] | None = None,
    skip_mime_prefix: str | None = None,
) -> list[int]:
    """Indexed documents not yet extracted under ``ontology_version``
    (``meta.extraction.ontology_version``): the ones whose text was read
    again out from under an extraction first, then oldest first. ``min_chars``
    skips documents whose chunks hold less text than that (Zotero notes,
    scans without a text layer): nothing to extract, a call wasted.
    ``domain`` keeps the documents assigned to that module; with ``onto``
    a document with a domain set is compared against the version of its
    own subset of the ontology, not the whole (one query: a CASE over
    the domain sets in use). ``sources`` keeps documents of those
    ``meta.source`` values (captures); ``skip_mime_prefix`` drops images
    and the like."""
    stamp = "json_extract(meta, '$.extraction.ontology_version')"
    base = f"SELECT id FROM documents WHERE text_hash IS NOT NULL AND {LIVE}"
    sql = ""  # the predicates every variant shares, after the scope's own
    args: list[Any] = []
    want, want_args = _subset_version_case(con, onto, ontology_version)
    sql += f" AND ({stamp} IS NULL OR {stamp} != {want})"
    args.extend(want_args)
    # a reading that failed under this version is not tried every pass
    # (extraction.note_failure); the version moving on re-selects it
    failed = "json_extract(meta, '$.extraction_error.ontology_version')"
    sql += f" AND ({failed} IS NULL OR {failed} != {want})"
    args.extend(want_args)
    if skip_mime_prefix:
        # a DjVu book has an image type and is a document: extracted
        kept = ",".join("?" * len(mimes.DOCUMENT_IMAGES))
        sql += f" AND (coalesce(mime, '') NOT LIKE ? ESCAPE '!' OR mime IN ({kept}))"
        args.append(_like_prefix(skip_mime_prefix))
        args.extend(mimes.DOCUMENT_IMAGES)
    if domain:  # the documents assigned to that module, and only those
        clause, held = domain_clause(con, [domain], unset=False, alias="documents")
        sql += clause
        args.extend(held)
    if min_chars > 0:
        # the chunks' text is never longer than the whole text, so the
        # column rules out the short ones for free; the sum over the
        # chunks is taken below, for candidates in order, until the limit
        # is filled (for every candidate before the sort it cost 1.5 s
        # after an ontology bump, 2026-09-30)
        sql += " AND text_len >= ?"
        args.append(min_chars)
    if mime_prefix:
        sql += " AND mime LIKE ? ESCAPE '!'"
        args.append(_like_prefix(mime_prefix))
    # a document whose text was read again out from under its extraction
    # (meta.extraction_stale) goes before the never-extracted backlog:
    # someone cared enough to re-read it, and the graph speaks of a text
    # that is gone until it is read again
    sql += " ORDER BY json_extract(meta, '$.extraction_stale') IS NULL, id"

    def enough(doc_id: int) -> bool:
        if min_chars <= 0:
            return True
        held = con.execute(
            "SELECT coalesce(sum(length(text)), 0) FROM chunks WHERE doc_id = ?",
            (doc_id,),
        ).fetchone()[0]
        return int(held) >= min_chars

    # a scope of sources (the captures): the source index answers it. A
    # document whose reading a person asked for is due whatever its
    # source, like a promote flag; it goes first, from its own partial
    # index (an OR of the two turned the source index into a scan)
    asked = " AND json_extract(meta, '$.extraction_stale.requested') IS NOT NULL"
    marks = ",".join("?" * len(sources or ()))
    by_source = f" AND json_extract(meta, '$.source') IN ({marks})"
    queries = (
        [(base + sql, args)]
        if sources is None
        else [(base + asked + sql, args), (base + by_source + sql, [*sources, *args])]
    )
    out: list[int] = []
    seen: set[int] = set()
    for query, query_args in queries:
        for (doc_id,) in con.execute(query, query_args).fetchall():
            if doc_id in seen or not enough(doc_id):
                continue
            seen.add(doc_id)
            out.append(doc_id)
            if limit is not None and len(out) >= limit:
                return out
    return out


def _subset_version_case(
    con: sqlite3.Connection, onto: ontology.Ontology | None, whole: str
) -> tuple[str, list[Any]]:
    """The SQL for "the version this document's reading should carry": a
    CASE over the domain sets in use (few) mapping each to the version of
    its subset of ``onto``, and a document without a set to what such a
    document is read against (``for_domains(None)``: every module but the
    ``opt_in`` ones) when ``whole`` is ``onto``'s version or the current
    one's. Without ``onto`` a document with a set is held to ``whole``; a
    ``whole`` of another ontology holds every document to itself."""
    none = whole
    if onto is None:
        current = ontology.current()
        if whole == current.version:
            none = current.for_domains(None).version
        if none == whole:
            return "?", [whole]
        return (
            "CASE WHEN json_extract(meta, '$.domains') IS NULL THEN ? ELSE ? END",
            [none, whole],
        )
    if whole == onto.version:
        none = onto.for_domains(None).version
    whens: list[str] = []
    args: list[Any] = []
    for raw, domains in domain_sets(con):
        if domains is None:
            continue
        whens.append("WHEN ? THEN ?")
        args.extend([raw, onto.for_domains(domains).version])
    if not whens:
        return "?", [none]
    args.append(none)
    return f"CASE json_extract(meta, '$.domains') {' '.join(whens)} ELSE ? END", args


@_reading
def entity_name(con: sqlite3.Connection, entity_id: int) -> str | None:
    """The name an entity shows."""
    row = con.execute("SELECT name FROM entities WHERE id = ?", (entity_id,)).fetchone()
    return str(row["name"]) if row else None


@_reading
def entities_with_degree(
    con: sqlite3.Connection, etype: str | None = None
) -> list[dict[str, Any]]:
    """``id, name, type, degree`` of every canonical entity (of ``etype``),
    oldest first; ``degree`` counts its live edges either way."""
    degree: dict[int, int] = {}
    for col in ("src", "dst"):  # two indexed group-bys instead of an OR per entity
        for r in con.execute(
            f"SELECT {col} AS id, count(*) AS n FROM edges WHERE valid_to IS NULL"
            f" GROUP BY {col}"
        ):
            degree[r["id"]] = degree.get(r["id"], 0) + r["n"]
    where = "WHERE canonical_id IS NULL" + (" AND type = ?" if etype else "")
    args: tuple[Any, ...] = (etype,) if etype else ()
    rows = con.execute(
        f"SELECT e.id, e.name, e.type FROM entities e {where} ORDER BY e.id", args
    ).fetchall()
    return [{**dict(r), "degree": degree.get(r["id"], 0)} for r in rows]
