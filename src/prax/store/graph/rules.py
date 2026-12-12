"""What follows from what is stated (stage AN): the closure of a transitive
relation, the converse of a symmetric one, the inverse of one that has
one, and what a chain of two relations gives (the relation's
characteristics in the ontology's YAML).

A derived edge is INFERRED, signed by its rule (producer ``rule:<kind>``,
run ``rule:<relation>``), and written with its premises
(``edge_premises``), so "why is this here" has an answer. An asserted
edge always wins: what is stated is never written again as a derivation.
Premises come from the live asserted edges of open documents only (no
personal or suspected document, none retired): a derivation from a
personal note's facts would otherwise reach a viewer the note is hidden
from (stage U). A pass derives everything again and compares: a new
derivation is linked, one that still follows is kept (its premises
renewed), one that no longer follows is ended; nothing is deleted, and
retiring a run takes all of it back. ``RULE_CAP`` derivations a relation
at most, chains of ``RULE_DEPTH`` steps at most. An edge whose names say it
is wrong (``Ontology.check_names``: a ``part_of`` the wrong way round, a
``specializes`` that only names its own type) is no premise and no
derivation: a closure carries one such fact into every chain through it.

A chain (``attended``: a person a picture depicts was at the event it was
recorded at, plan item AT step 6) may also stand on two premises of one
document whatever its sensitivity, and its fact is then sourced to that
document, so it is hidden wherever the document is: the pictures that
say who was where are suspected nearly all, and a rule kept to open
documents would say nothing of them.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict, deque
from collections.abc import Callable, Iterable
from typing import Any

from prax.graph import ontology
from prax.ml.clusters import DisjointSet

from ..base import _NOW, _reading, _scrubbed, _serialized, live, personal_sql, rows_in
from .edges import Edge, end_edges, link

RULE_CAP = 20_000  # derivations a relation at most
RULE_DEPTH = 6  # steps of a chain at most
RULE_BATCH = 500  # writes a hold of the write lock
EVIDENCE_CHARS = 300

Pair = tuple[int, int]
Plan = dict[Pair, list[int]]  # (src, dst) canonical entities -> premise edge ids
# (edge id, src, dst, world_from, source_doc, how hidden its document is)
Premise = tuple[int, int, int, str | None, int | None, int]


@_reading
def _premises(con: sqlite3.Connection, rel: str) -> list[Premise]:
    """The live asserted edges of ``rel`` a rule may stand on, of any
    document but a retired one, each with its document and how hidden it
    is: 0 open, 1 suspected or personal for another reason
    (``store.personal_sql``), 2 marked personal; the ends as their
    canonical entities. Not a rule's own edge."""
    rows = con.execute(
        f"""
        SELECT e.id, COALESCE(s.canonical_id, s.id), COALESCE(t.canonical_id, t.id),
               e.world_from, e.source_doc,
               CASE WHEN d.id IS NULL THEN 0
                    WHEN d.sensitivity = 'personal' THEN 2
                    WHEN {personal_sql("d")} THEN 1 ELSE 0 END
        FROM edges e JOIN entities s ON s.id = e.src JOIN entities t ON t.id = e.dst
        LEFT JOIN documents d ON d.id = e.source_doc
        WHERE e.rel = ? AND e.valid_to IS NULL
          AND COALESCE(e.producer, '') NOT LIKE 'rule:%'
          AND (e.source_doc IS NULL OR {live("d")})
        """,
        (rel,),
    ).fetchall()
    return [
        (
            int(r[0]),
            int(r[1]),
            int(r[2]),
            r[3],
            None if r[4] is None else int(r[4]),
            int(r[5]),
        )
        for r in rows
        if r[1] != r[2]
    ]


def _by_document(
    premises: list[Premise],
    derive: Callable[..., Plan],
    *,
    cap: int,
) -> tuple[Plan, dict[Pair, int | None]]:
    """What one rule derives, and the document each fact is sourced to:
    from the open premises first (sourced to none), then from the premises
    of each other document alone, the most open first (sourced to it, so
    the wall hides the fact with it). The policy every kind shares with
    ``chain``: a fact stands on what one document says, or on what open
    documents say, never on two documents that are not both open."""
    stated = {(p[1], p[2]) for p in premises}
    openly = [p[:4] for p in premises if p[5] == 0]
    plan = derive(openly, cap=cap)
    sources: dict[Pair, int | None] = dict.fromkeys(plan, None)
    hidden: dict[int, list[Premise]] = defaultdict(list)
    for p in premises:
        if p[5] and p[4] is not None:
            hidden[p[4]].append(p)
    for doc in sorted(hidden, key=lambda d: (min(p[5] for p in hidden[d]), d)):
        if len(plan) >= cap:
            break
        for pair, edges in derive([p[:4] for p in hidden[doc]], cap=cap).items():
            if pair in plan or pair in stated:
                continue
            plan[pair] = edges
            sources[pair] = doc
            if len(plan) >= cap:
                break
    return plan, sources


def _chain(
    first: list[Premise], second: list[Premise], *, cap: int
) -> tuple[Plan, dict[Pair, int | None]]:
    """The pairs ``a -first-> m -second-> c`` reaches, each through the
    one middle that shows it most openly, and the document each is then
    sourced to: two premises of one document (it), or two of open
    documents (none). Two premises of different documents not both open
    give nothing, since no one document would hide the fact with them.
    The edges come oriented already (a ``~`` step reversed)."""
    after: dict[int, list[Premise]] = defaultdict(list)
    for p in second:
        after[p[1]].append(p)
    best: dict[Pair, tuple[tuple[int, int, int, int], int | None]] = {}
    for e1, a, m, _, doc1, rank1 in first:
        for e2, _, c, _, doc2, rank2 in after.get(m, ()):
            if a == c:
                continue
            if doc1 is not None and doc1 == doc2:
                source, rank = doc1, rank1
            elif rank1 == 0 and rank2 == 0:
                source, rank = None, 0
            else:
                continue
            key = (rank, int(source is None), e1, e2)
            held = best.get((a, c))
            if held is None and len(best) >= cap:
                continue
            if held is None or key < held[0]:
                best[(a, c)] = (key, source)
    plan = {k: [v[0][2], v[0][3]] for k, v in best.items()}
    return plan, {k: v[1] for k, v in best.items()}


def _oriented(edges: list[Premise], step: str) -> list[Premise]:
    """A chain's step as ``(id, from, to, ...)``: ``~rel`` walks it back."""
    if not step.startswith("~"):
        return edges
    return [(e, b, a, w, d, r) for e, a, b, w, d, r in edges]


def closure(edges: list[tuple[int, int, int, str | None]], *, cap: int) -> Plan:
    """The pairs a transitive relation's chains reach that no edge states,
    each with the edges of one shortest chain: breadth first from every
    subject, ``RULE_DEPTH`` steps at most, ``cap`` pairs at most."""
    out_edges: dict[int, list[tuple[int, int]]] = defaultdict(list)
    stated: set[Pair] = set()
    for eid, a, b, _ in edges:
        out_edges[a].append((b, eid))
        stated.add((a, b))
    plan: Plan = {}
    for start in sorted(out_edges):
        # how each node was reached: (the node before, the edge)
        came: dict[int, tuple[int, int] | None] = {start: None}
        queue = deque([(start, 0)])
        while queue:
            node, depth = queue.popleft()
            if depth >= RULE_DEPTH:
                continue
            for nxt, eid in out_edges.get(node, ()):
                if nxt in came:
                    continue
                came[nxt] = (node, eid)
                queue.append((nxt, depth + 1))
        for node in came:
            if node == start or (start, node) in stated:
                continue
            chain: list[int] = []
            at = node
            while came[at] is not None:
                prev, eid = came[at]  # type: ignore[misc]
                chain.append(eid)
                at = prev
            plan[(start, node)] = list(reversed(chain))
            if len(plan) >= cap:
                return plan
    return plan


def converse(edges: list[tuple[int, int, int, str | None]], *, cap: int) -> Plan:
    """The other way round of each edge whose converse no edge states: a
    symmetric relation's, or (written under the other relation) an
    inverse's."""
    stated = {(a, b) for _, a, b, _ in edges}
    plan: Plan = {}
    for eid, a, b, _ in edges:
        if (b, a) not in stated and (b, a) not in plan:
            plan[(b, a)] = [eid]
            if len(plan) >= cap:
                break
    return plan


@_scrubbed
@_reading
def part_of_suspects(
    con: sqlite3.Connection, *, limit: int | None = None
) -> list[dict[str, Any]]:
    """The live ``part_of`` edges whose names say they are wrong
    (``ontology.part_of_suspect``): ``edge_id, src, src_type, dst,
    dst_type, source_doc, producer, verdict, reason``, the rule pass's own
    edges left out."""
    onto = ontology.current()
    rows = con.execute(
        """
        SELECT e.id, s.name AS src, s.type AS src_type, t.name AS dst,
               t.type AS dst_type, e.source_doc, e.producer
        FROM edges e JOIN entities s ON s.id = e.src JOIN entities t ON t.id = e.dst
        WHERE e.rel = 'part_of' AND e.valid_to IS NULL
          AND COALESCE(e.producer, '') NOT LIKE 'rule:%'
        ORDER BY e.id
        """
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        said = ontology.part_of_suspect(
            onto, r["src"], r["src_type"], r["dst"], r["dst_type"]
        )
        if said:
            out.append(
                {**dict(r), "edge_id": r["id"], "verdict": said[0], "reason": said[1]}
            )
            if limit and len(out) >= limit:
                break
    for o in out:
        o.pop("id", None)
    return out


@_reading
def _rule_edges(con: sqlite3.Connection, run: str) -> dict[Pair, list[int]]:
    """A run's live derived edges by their (canonical) ends: a merge can
    fold two of them onto one pair, and both must be seen to end one."""
    rows = con.execute(
        "SELECT e.id, COALESCE(s.canonical_id, s.id), COALESCE(t.canonical_id, t.id)"
        " FROM edges e JOIN entities s ON s.id = e.src JOIN entities t ON t.id = e.dst"
        " WHERE e.run = ? AND e.valid_to IS NULL",
        (run,),
    ).fetchall()
    out: dict[Pair, list[int]] = defaultdict(list)
    for r in rows:
        out[(int(r[1]), int(r[2]))].append(int(r[0]))
    return dict(out)


@_reading
def _names(con: sqlite3.Connection, ids: set[int]) -> dict[int, tuple[str, str]]:
    out: dict[int, tuple[str, str]] = {}
    for r in rows_in(
        con, "SELECT id, name, type FROM entities WHERE id IN ({ids})", sorted(ids)
    ):
        out[int(r[0])] = (str(r[1]), str(r[2]))
    return out


def _sound(
    onto: ontology.Ontology,
    rel: str,
    a: int,
    b: int,
    names: dict[int, tuple[str, str]],
) -> bool:
    """Whether the names of ``a rel b`` let it stand (``check_names``): a
    ``part_of`` they say runs the wrong way, or a ``specializes`` that only
    names its own type, is no premise and no derivation. A closure would
    otherwise carry one into every chain through it ("Dorian specializes
    maqām" made five modes specialize "maqam", 2026-12-12)."""
    if a not in names or b not in names:
        return True
    (sa, ta), (sb, tb) = names[a], names[b]
    try:
        onto.check_names(sa, ta, rel, sb, tb)
    except ValueError:
        return False
    return True


@_reading
def _fact_lines(con: sqlite3.Connection, ids: list[int]) -> dict[int, str]:
    """``A rel B`` for each premise, for a derived edge's evidence."""
    out: dict[int, str] = {}
    for r in rows_in(
        con,
        "SELECT e.id, s.name, e.rel, t.name FROM edges e"
        " JOIN entities s ON s.id = e.src JOIN entities t ON t.id = e.dst"
        " WHERE e.id IN ({ids})",
        ids,
    ):
        out[int(r[0])] = f"{r[1]} {r[2]} {r[3]}"
    return out


@_serialized
def _write(
    con: sqlite3.Connection,
    rel: str,
    kind: str,
    run: str,
    items: list[tuple[Pair, list[int], str | None, int | None]],
    names: dict[int, tuple[str, str]],
    lines: dict[int, str],
) -> tuple[int, int]:
    """Link one batch of derivations with their premises, each sourced to
    its document when it has one (a chain's); ``(written, refused)``,
    refused being those the ontology does not take."""
    written = refused = 0
    for (a, b), premises, world_from, source in items:
        if a not in names or b not in names:
            continue
        (sa, ta), (sb, tb) = names[a], names[b]
        because = "; ".join(lines.get(p, "?") for p in premises)
        try:
            eid = link(
                con,
                Edge(sa, ta, rel, sb, tb),
                confidence="INFERRED",
                evidence=f"follows from: {because}"[:EVIDENCE_CHARS],
                producer=f"rule:{kind}",
                run=run,
                world_from=world_from,
                source_doc=source,
            )
        except ValueError:
            refused += 1  # a chain across types the relation does not join
            continue
        con.executemany(
            "INSERT OR IGNORE INTO edge_premises (edge_id, premise_id) VALUES (?, ?)",
            [(eid, p) for p in premises],
        )
        written += 1
    con.commit()
    return written, refused


@_reading
def _sources_of(con: sqlite3.Connection, edge_ids: list[int]) -> dict[int, int | None]:
    """Each edge's document, or None."""
    out: dict[int, int | None] = {}
    for r in rows_in(
        con, "SELECT id, source_doc FROM edges WHERE id IN ({ids})", edge_ids
    ):
        out[int(r[0])] = None if r[1] is None else int(r[1])
    return out


@_serialized
def _renew(con: sqlite3.Connection, kept: dict[int, list[int]]) -> None:
    """A kept derivation's premises as the pass found them this time."""
    for eid, premises in kept.items():
        con.execute("DELETE FROM edge_premises WHERE edge_id = ?", (eid,))
        con.executemany(
            "INSERT INTO edge_premises (edge_id, premise_id) VALUES (?, ?)",
            [(eid, p) for p in premises],
        )
    con.commit()


def derive_rules(
    con: sqlite3.Connection,
    *,
    cap: int = RULE_CAP,
    log: Callable[[str], None] | None = None,
) -> dict[str, dict[str, int]]:
    """One pass of every rule the ontology's characteristics give, kept in
    step with what is stated: per relation, how many derivations were
    added, kept, ended and refused (a chain the relation's types do not
    take), and whether the cap stopped it."""
    say = log or (lambda _t: None)
    onto = ontology.current()
    jobs: list[tuple[str, str, str]] = []  # (relation read, relation written, kind)
    for r in onto.relations.values():
        if r.transitive:
            jobs.append((r.name, r.name, "transitive"))
        if r.symmetric:
            jobs.append((r.name, r.name, "symmetric"))
        if r.inverse_of and r.inverse_of in onto.relations:
            jobs.append((r.name, r.inverse_of, "inverse"))
        if len(r.chain) == 2 and all(
            s.removeprefix("~") in onto.relations for s in r.chain
        ):
            jobs.append((r.name, r.name, "chain"))
    report: dict[str, dict[str, int]] = {}
    for read, writes, kind in sorted(jobs):
        if kind == "chain":
            first, second = (
                _oriented(_premises(con, s.removeprefix("~")), s)
                for s in onto.relations[read].chain
            )
            plan, sources = _chain(first, second, cap=cap)
            premises = first + second
        else:
            premises = _premises(con, read)
            names = _names(con, {x for p in premises for x in (p[1], p[2])})
            premises = [p for p in premises if _sound(onto, read, p[1], p[2], names)]
            plan, sources = _by_document(
                premises,
                closure if kind == "transitive" else converse,
                cap=cap,
            )
        if kind in ("chain", "inverse"):
            # what the relation written states already is not derived
            stated = {(p[1], p[2]) for p in _premises(con, writes)}
            plan = {k: v for k, v in plan.items() if k not in stated}
        # a derivation its names refuse is not one: a held one is ended
        names = _names(con, {x for k in plan for x in k})
        unsound = [k for k in plan if not _sound(onto, writes, k[0], k[1], names)]
        for k in unsound:
            del plan[k]
        edges = [(p[0], p[1], p[2], p[3]) for p in premises]
        run = f"rule:{writes}" if kind != "inverse" else f"rule:{writes}<-{read}"
        held = _rule_edges(con, run)
        # a fact is hidden with its document: one that would be sourced
        # elsewhere now is ended and written again
        now_from = _sources_of(con, [ids[0] for k, ids in held.items() if k in plan])
        for k in [
            k
            for k, ids in held.items()
            if k in plan and now_from.get(ids[0]) != sources.get(k)
        ]:
            end_edges(con, held.pop(k))
        # one edge stands for a pair; a second one a merge folded onto it
        # is ended with those that no longer follow
        have = {k: ids[0] for k, ids in held.items()}
        doubled = [eid for ids in held.values() for eid in ids[1:]]
        world = {eid: wf for eid, _, _, wf in edges}
        new = [k for k in plan if k not in have]
        names = _names(con, {x for k in new for x in k})
        lines = _fact_lines(con, sorted({p for k in new for p in plan[k]}))
        added = refused = 0
        for i in range(0, len(new), RULE_BATCH):
            batch = [
                (
                    k,
                    plan[k],
                    max((w for p in plan[k] if (w := world.get(p))), default=None),
                    sources.get(k),
                )
                for k in new[i : i + RULE_BATCH]
            ]
            got = _write(con, writes, kind, run, batch, names, lines)
            added += got[0]
            refused += got[1]
        gone = [eid for k, eid in have.items() if k not in plan] + doubled
        for i in range(0, len(gone), RULE_BATCH):
            end_edges(con, gone[i : i + RULE_BATCH])
        kept = {eid: plan[k] for k, eid in have.items() if k in plan}
        kept_items = list(kept.items())
        for i in range(0, len(kept_items), RULE_BATCH):
            _renew(con, dict(kept_items[i : i + RULE_BATCH]))
        report[run] = {
            "premises": len(edges),
            "added": added,
            "kept": len(kept),
            "ended": len(gone),
            "refused": refused + len(unsound),
            "capped": int(len(plan) >= cap),
        }
        say(f"{run}: {report[run]}")
    return report


@_scrubbed
@_reading
def edge_premises(con: sqlite3.Connection, edge_id: int) -> list[dict[str, Any]]:
    """What a derived edge follows from: its premises as edges (``edge_id,
    src, rel, dst, source_doc, evidence``), in the order of the chain."""
    rows = con.execute(
        "SELECT e.id, s.name AS src, e.rel, t.name AS dst, e.source_doc, e.evidence"
        " FROM edge_premises p JOIN edges e ON e.id = p.premise_id"
        " JOIN entities s ON s.id = e.src JOIN entities t ON t.id = e.dst"
        " WHERE p.edge_id = ? ORDER BY p.rowid",
        (edge_id,),
    ).fetchall()
    return [
        {
            "edge_id": int(r["id"]),
            "src": r["src"],
            "rel": r["rel"],
            "dst": r["dst"],
            "source_doc": r["source_doc"],
            "evidence": r["evidence"],
        }
        for r in rows
    ]


CONFLICT_PAIRS = 6  # pairs a subject's values make at most
CONFLICT_PRODUCER = "rule:functional"


@_reading
def part_of_ancestry(con: sqlite3.Connection) -> Callable[[int], frozenset[int]]:
    """Each entity's ancestors under the live ``part_of`` edges (what it is
    part of, and what that is part of), read once."""
    parents: dict[int, set[int]] = defaultdict(set)
    for a, b in con.execute(
        "SELECT COALESCE(s.canonical_id, s.id), COALESCE(t.canonical_id, t.id)"
        " FROM edges e JOIN entities s ON s.id = e.src JOIN entities t ON t.id = e.dst"
        " WHERE e.rel = 'part_of' AND e.valid_to IS NULL"
    ):
        if a != b:
            parents[int(a)].add(int(b))
    memo: dict[int, frozenset[int]] = {}

    def ancestors(x: int) -> frozenset[int]:
        got = memo.get(x)
        if got is None:
            seen: set[int] = set()
            todo = list(parents.get(x, ()))
            while todo:
                y = todo.pop()
                if y not in seen:
                    seen.add(y)
                    todo.extend(parents.get(y, ()))
            got = memo[x] = frozenset(seen)
        return got

    return ancestors


def same_answers(
    values: Iterable[int], ancestors: Callable[[int], frozenset[int]]
) -> dict[int, int]:
    """Values of one subject grouped into answers, each value to its
    group's smallest id: two values are one answer said finer and coarser
    when one is part of the other ("NIME 2010" and "NIME"); two siblings
    ("ISMIR 2008" and "ISMIR 2009") are two (the review of 2026-10-04)."""
    vals = sorted(set(values))
    group = DisjointSet(vals)
    for i, v in enumerate(vals):
        for w in vals[i + 1 :]:
            if w in ancestors(v) or v in ancestors(w):
                a, b = group.find(v), group.find(w)
                group.union(max(a, b), min(a, b))  # the smallest id stays
    return {v: group.find(v) for v in vals}


Breach = dict[int, list[tuple[int, int, str]]]


@_reading
def functional_breaches(
    con: sqlite3.Connection, rel: str, ancestors: Callable[[int], frozenset[int]]
) -> dict[int, Breach]:
    """What a conflict of a functional relation is, the one definition the
    conflicts pass and the heal check share: the subjects (canonical ids)
    whose live asserted edges of ``rel`` give two or more answers, two
    values being one answer when one is part of the other (said finer and
    coarser). Each subject maps its answers to their edges, ``(edge id,
    value id, confidence)`` in id order. Rule-derived edges follow from
    asserted ones and are left out."""
    rows = con.execute(
        """
        SELECT e.id, COALESCE(s.canonical_id, s.id) AS subject,
               COALESCE(t.canonical_id, t.id) AS value, e.confidence
        FROM edges e JOIN entities s ON s.id = e.src JOIN entities t ON t.id = e.dst
        WHERE e.rel = ? AND e.valid_to IS NULL
          AND COALESCE(e.producer, '') NOT LIKE 'rule:%'
        ORDER BY e.id
        """,
        (rel,),
    ).fetchall()
    edges_of: dict[int, list[tuple[int, int, str]]] = defaultdict(list)
    for r in rows:
        edges_of[int(r["subject"])].append(
            (int(r["id"]), int(r["value"]), r["confidence"])
        )
    out: dict[int, Breach] = {}
    for subject, edges in edges_of.items():
        if len({v for _, v, _ in edges}) < 2:
            continue
        answer = same_answers((v for _, v, _ in edges), ancestors)
        by_answer: Breach = defaultdict(list)
        for edge in edges:
            by_answer[answer[edge[1]]].append(edge)
        if len(by_answer) > 1:
            out[subject] = dict(by_answer)
    return out


def _functional_pairs(
    con: sqlite3.Connection, rel: str, ancestors: Callable[[int], frozenset[int]]
) -> set[tuple[int, int]]:
    """The pairs of edges that disagree (``functional_breaches``): one
    edge stands for each answer (an EXTRACTED one first, then the oldest),
    and a subject makes ``CONFLICT_PAIRS`` pairs at most."""
    out: set[tuple[int, int]] = set()
    for breach in functional_breaches(con, rel, ancestors).values():
        ids = sorted(
            min(edges, key=lambda e: (0 if e[2] == "EXTRACTED" else 1, e[0]))[0]
            for edges in breach.values()
        )
        pairs = [(a, b) for i, a in enumerate(ids) for b in ids[i + 1 :]]
        out.update(pairs[:CONFLICT_PAIRS])
    return out


@_serialized
def _write_conflicts(
    con: sqlite3.Connection,
    rel: str,
    added: list[tuple[int, int]],
    ended: list[int],
) -> None:
    run = f"conflicts:{rel}"
    con.executemany(
        "INSERT INTO edge_conflicts (edge_a, edge_b, rel, producer, run, found_at)"
        f" VALUES (?, ?, ?, ?, ?, {_NOW})",
        [(a, b, rel, CONFLICT_PRODUCER, run) for a, b in added],
    )
    con.executemany(
        f"UPDATE edge_conflicts SET ended_at = {_NOW} WHERE id = ?",
        [(i,) for i in ended],
    )
    con.commit()


def find_conflicts(
    con: sqlite3.Connection, *, log: Callable[[str], None] | None = None
) -> dict[str, dict[str, int]]:
    """One pass over every relation the ontology calls functional, kept in
    step with the edges: pairs that disagree now and were not recorded are
    added, recorded ones that no longer disagree (an edge ended, a merge,
    a ``part_of`` that joined the two values) are ended. Nothing is
    deleted and no fact is ended: a disagreement is shown, a person
    decides."""
    say = log or (lambda _t: None)
    ancestors = part_of_ancestry(con)
    report: dict[str, dict[str, int]] = {}
    for rel in sorted(
        r.name for r in ontology.current().relations.values() if r.functional
    ):
        now = _functional_pairs(con, rel, ancestors)
        held = {
            (int(r[1]), int(r[2])): int(r[0])
            for r in con.execute(
                "SELECT id, edge_a, edge_b FROM edge_conflicts"
                " WHERE rel = ? AND ended_at IS NULL",
                (rel,),
            )
        }
        added = sorted(now - held.keys())
        ended = [i for pair, i in held.items() if pair not in now]
        _write_conflicts(con, rel, added, ended)
        report[rel] = {"open": len(now), "added": len(added), "ended": len(ended)}
        say(f"conflicts {rel}: {report[rel]}")
    return report


@_scrubbed
@_reading
def edge_conflicts(con: sqlite3.Connection, edge_id: int) -> list[dict[str, Any]]:
    """The facts an edge disagrees with (open conflicts): each the other
    edge as ``edge_id, src, rel, dst, source_doc, evidence``."""
    rows = con.execute(
        """
        SELECT o.id, s.name AS src, o.rel, t.name AS dst, o.source_doc, o.evidence
        FROM edge_conflicts c
        JOIN edges o ON o.id = CASE WHEN c.edge_a = ? THEN c.edge_b ELSE c.edge_a END
        JOIN entities s0 ON s0.id = o.src
        JOIN entities s ON s.id = COALESCE(s0.canonical_id, s0.id)
        JOIN entities t0 ON t0.id = o.dst
        JOIN entities t ON t.id = COALESCE(t0.canonical_id, t0.id)
        WHERE (c.edge_a = ? OR c.edge_b = ?) AND c.ended_at IS NULL
        ORDER BY o.id
        """,
        (edge_id, edge_id, edge_id),
    ).fetchall()
    return [
        {
            "edge_id": int(r["id"]),
            "src": r["src"],
            "rel": r["rel"],
            "dst": r["dst"],
            "source_doc": r["source_doc"],
            "evidence": r["evidence"],
        }
        for r in rows
    ]
