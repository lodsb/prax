"""The review queue's second life: replaying items against a newer ontology.

Extraction parks a triple whose types or relation the ontology of the day
rejected (invariant 9), with its evidence and source document. When the
ontology grows, ``replay`` re-checks every open item that has both types
and links the ones that now fit through ``store.link``, keeping evidence
and source; the item is closed as ``linked``. Nothing is re-extracted and
no model is called. Items still rejected stay open, and ``unmapped`` items
(no types) are never replayed: those need a person or a typing pass.

``apply_typing_rules`` is that typing pass for the systematic misfits a
model produces (the document typed as what it is about, ``authored_by``
reversed, ``cites`` for a tool it uses): rules retype, flip, rename or
drop, never invent, and write what they link as INFERRED edges with the
producer ``typing-rules``.
"""

from __future__ import annotations

import functools
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from prax import store
from prax.graph import ontology
from prax.text import evidence, quotes


@dataclass
class ReplayReport:
    checked: int = 0
    linked: int = 0
    existing: int = 0  # the edge was already in the graph; item closed
    still_open: int = 0
    ontology_version: str = ""


class _Subsets:
    """The ontology each document is read against (its domains' subset),
    one per document: an item fits, or a rule's edge does, only under the
    modules its document is read with. Before 2026-11-26 the queue was
    checked against every module, and a music book's triple could have
    been linked through research's ``about``, which the book is not read
    against."""

    def __init__(self, con: sqlite3.Connection, fixed: ontology.Ontology | None):
        self.con, self.fixed, self.full = con, fixed, ontology.current()
        self._by_doc: dict[int | None, ontology.Ontology] = {}

    def of(self, doc_id: int | None) -> ontology.Ontology:
        if self.fixed is not None:
            return self.fixed
        if doc_id not in self._by_doc:
            domains = store.document_domains(self.con, doc_id) if doc_id else None
            self._by_doc[doc_id] = self.full.for_domains(domains)
        return self._by_doc[doc_id]


class _Quotes:
    """Whether an open item's quote carries what would be written of it
    (``evidence.doubts``, the gate an extraction asks before it links):
    the typing rules and the replay linked an item refused for its types
    without it, and a flip's quote was never asked of the flipped edge
    (review of 2026-12-05, G1). The texts the quotes are placed in are
    read once a document, the last few kept."""

    def __init__(self, con: sqlite3.Connection) -> None:
        self.con = con
        self.cues = ontology.evidence_cues()
        self._text = functools.lru_cache(maxsize=16)(self._read)

    def _read(self, doc_id: int) -> str:
        doc = store.get_document(self.con, doc_id)
        return str(doc["text"] or "") if doc else ""

    def doubted(
        self, it: dict[str, Any], edges: list[store.Edge] | None = None
    ) -> bool:
        """Whether the item was queued for its quote, or its quote cannot
        carry the edges a rule would write of it (``edges``; the item as it
        stands when None): a flip's target is not the item's, and a quote
        that names the person and no instrument is no evidence that the
        person plays it."""
        if str(it.get("reason") or "").startswith(evidence.REASON):
            return True
        quote = it.get("evidence")
        if not quote:
            return False
        doc = it.get("source_doc")
        in_text = bool(doc) and quotes.place(self._text(doc), quote) is not None
        said = edges or [
            store.Edge(
                str(it.get("src") or ""),
                "",
                str(it.get("rel") or ""),
                str(it.get("dst") or ""),
                "",
            )
        ]
        return any(
            evidence.doubts(quote, e.src, e.rel, e.dst, self.cues, in_text=in_text)
            for e in said
        )


def replay(
    con: sqlite3.Connection, *, onto: ontology.Ontology | None = None
) -> ReplayReport:
    """Link the open items that fit now, each under its document's own
    subset of the ontology (``onto`` for all of them when given). An item
    sent here for its quote (``evidence.REASON``) is a person's: it fits
    the ontology, which is not why it is here. Until 2026-11-27 the
    nightly replay linked every one of them (415 of 434 since 11-17; heal's
    ``replayed-refusals``)."""
    subsets = _Subsets(con, onto)
    gate = _Quotes(con)
    rep = ReplayReport(ontology_version=(onto or subsets.full).version)
    offset = 0
    while True:
        items = store.list_review(con, limit=500, offset=offset, unmapped=False)
        if not items:
            break
        offset += len(items)
        for it in items:
            if not (it["src_type"] and it["dst_type"] and it["rel"]):
                continue
            if gate.doubted(it):
                rep.checked += 1
                rep.still_open += 1
                continue
            rep.checked += 1
            onto = subsets.of(it["source_doc"])
            try:
                onto.check_edge(it["src_type"], it["rel"], it["dst_type"])
                onto.check_names(
                    it["src"], it["src_type"], it["rel"], it["dst"], it["dst_type"]
                )
            except ValueError:
                rep.still_open += 1
                continue
            edge = store.Edge(
                it["src"], it["src_type"], it["rel"], it["dst"], it["dst_type"]
            )
            if store.find_edges(con, edge, source_doc=it["source_doc"]):
                rep.existing += 1
            else:
                try:
                    store.link(
                        con,
                        edge,
                        confidence="EXTRACTED",
                        source_doc=it["source_doc"],
                        ontology_version=onto.version,
                        evidence=it["evidence"],
                        producer="replay",
                        run=f"ontology-v{rep.ontology_version}",
                    )
                except store.SelfLoop:
                    store.resolve_review(con, it["id"], "dropped")
                    offset -= 1
                    continue
                rep.linked += 1
            store.resolve_review(con, it["id"], "linked")
            offset -= 1  # the item left the open set the listing pages over
    return rep


# ------------------------------------------------------------ typing rules
# A local model's misfits are systematic (docs/eval/extractors-local-2026-09-11.md
# and the queue after the backlog): it writes the document under the type
# of what the document is about ("this manual" as a tool), reverses
# authored_by, says "cites" for a tool or method it references, and "about"
# for a claim it makes or a paper it discusses. Each of those is a rule:
# what the model meant is recoverable from the item itself and the source
# document's title. Rules never invent content: they retype, flip or
# rename a relation, or drop what no relation can hold; everything else
# stays in the queue for a person or a bigger ontology.

RULES_PRODUCER = "typing-rules"


def rule_producer(rule: str | None) -> str:
    """The producer an edge carries: the pass, then the rule that decided
    it — ``typing-rules/flip-authored_by``.

    Which rule wrote an edge was not recorded until 2026-09-24, so no rule
    could be judged after the fact; the pass could only be judged whole,
    and the passes that were withdrawn were withdrawn whole
    (`docs/eval/typing-rules-2026-09-24.md`). A rule is a claim like any
    other and signs its work. The prefix is kept, so everything that asks
    for the pass still finds it with ``LIKE 'typing-rules%'``.
    """
    return f"{RULES_PRODUCER}/{rule}" if rule else RULES_PRODUCER


# a relation name that is an attribute of one thing, not a relation
# between two: "date 2004-03-06", "language German", "role tutor" (the
# queue held 130 of these on 2026-09-22); dropped, whatever the names
ATTRIBUTES = frozenset(
    {
        "date",
        "year",
        "language",
        "document_type",
        "type",
        "format",
        "has_content",
        "content",
        "has_grade",
        "grade",
        "domain",
        "role",
        "title",
        "status",
        "version",
        "pages",
        "length",
        "duration",
    }
)
# The words that say what a name is live in ``ontology/lexicon.yaml``
# beside the types they are about, not here: they are data about the
# ontology, and a regular expression in this module was invisible to it
# (docs/stratification.md, stratum C). Built once per lexicon version.


@functools.lru_cache(maxsize=4)
def _cues(version: str) -> dict[str, re.Pattern[str]]:
    lex = ontology.lexicon()
    return {
        "org": ontology.cue_pattern(lex.organization),
        "top": ontology.cue_pattern(lex.top_organization),
        "never": re.compile(
            "|".join(r"^" + re.escape(w) for w in lex.never_start) or r"(?!x)x",
            re.IGNORECASE,
        ),
        # case-sensitive on purpose: "The Beatles" and "Various Artists" stay
        "vague": re.compile(
            "|".join(r"^" + re.escape(w) + r"\b" for w in lex.vague_start) or r"(?!x)x"
        ),
    }


def cues() -> dict[str, re.Pattern[str]]:
    return _cues(ontology.lexicon().version)


_PARTICLES = "van|von|de|der|den|du|la|le|di|da"
_PERSON = re.compile(
    r"^[A-ZÀ-Ý][\w'\-\.]*(?: (?:[A-ZÀ-Ý][\w'\-\.]*|" + _PARTICLES + r")){1,4}$"
)


_URL = re.compile(r"^(https?://|www\.)", re.IGNORECASE)
_ACRONYM = re.compile(r"^[A-Z]{2,7}$")
_NOT_A_NAME = re.compile(r"not stated|unknown|/|\bn\.?d\.?\b|^\W*$", re.IGNORECASE)


# what the lexicon cannot say in words: a shape
_NOT_A_THING_SHAPE = re.compile(
    r"^(comment: \d+ pages?|fig(ure)?\.? ?\d)", re.IGNORECASE
)


def _placeholder(name: str) -> bool:
    """A name the model left as a placeholder or a non-name: "source name",
    "target name", "unknown", "(unknown paper)", "this inference scheme",
    "supporting document [34]", a bare URL, an empty pattern."""
    low = " ".join(name.lower().split())
    c = cues()
    if ontology.reference_name(name):
        return True
    return (
        low in store.PLACEHOLDER_NAMES
        or low in ontology.lexicon().exact
        or bool(_URL.match(low))
        or bool(_MALFORMED.search(name))
        or bool(c["vague"].match(name))  # case-sensitive: "The Beatles" stays
        or bool(c["never"].match(name))
        or bool(_NOT_A_THING_SHAPE.match(name))
    )


def _looks_title(name: str) -> bool:
    """A cited work rather than a person, a tool or a fragment: several
    words and some length."""
    return (
        len(name) >= 30
        and len(name.split()) >= 5
        and not _looks_person(name)
        and not _placeholder(name)
    )


def _looks_venue(name: str) -> bool:
    """A journal, conference, publisher or series: some letters, no URL
    path, not a placeholder for one."""
    return (
        len(name) >= 4
        and not _placeholder(name)
        and not _NOT_A_NAME.search(name)
        and bool(re.search(r"[A-Za-zÀ-ÿ]{3}", name))
    )


def _inside(src: str, dst: str) -> bool:
    """Two organizations where the first can be part of the second: a
    lab in a university, a group in a company — never a university in a
    course, and never two universities (aliases of one, more likely)."""
    top = cues()["top"]
    return (
        _looks_org(src)
        and _looks_org(dst)
        and not (top.search(src) and not top.search(dst))
        and not (top.search(src) and top.search(dst))
    )


def _looks_org(name: str) -> bool:
    # an organization word wins over the shape of a name: "Stanford
    # University" and "Waves Audio" are two capitalized words, and organizations
    return bool(cues()["org"].search(name))


def _looks_person(name: str) -> bool:
    # two to five capitalized words, none an organization word and none
    # longer than a surname gets ("Betriebssysteme" is a course, not a person)
    return (
        bool(_PERSON.match(name))
        and not cues()["org"].search(name)
        and all(len(w) <= 14 for w in name.split())
    )


Decision = tuple[str, list[store.Edge], str | None]
_OPEN: Decision = ("open", [], None)


@dataclass(frozen=True)
class _Unmapped:
    """What the rules for an untyped item read: its two names and relation,
    the document's title and own type, and whether the source is the
    document itself."""

    item: dict[str, Any]
    src: str
    dst: str
    title: str
    own: str

    @property
    def is_self(self) -> bool:
        return bool(self.title) and self.src == self.title

    @property
    def self_type(self) -> str:
        """The source's type when it is the document, else a paper."""
        return self.own if self.is_self else "paper"


def _link(rule: str, *edges: store.Edge) -> Decision:
    return "link", list(edges), rule


def _affiliation(u: _Unmapped) -> Decision:
    src, dst = u.src, u.dst
    # the document itself and an institution: written there
    if u.is_self and not _looks_person(dst) and _looks_venue(dst):
        return _link(
            "written_at", store.Edge(src, u.own, "written_at", dst, "organization")
        )
    # two institutions "affiliated": the smaller is part of the larger
    if not u.is_self and _inside(src, dst):
        return _link(
            "affiliation->part_of",
            store.Edge(src, "organization", "part_of", dst, "organization"),
        )
    # exactly one side is a person; the other is the institution
    ps, pd = _looks_person(src), _looks_person(dst)
    if ps and not pd:
        return _link(
            "affiliation",
            store.Edge(src, "author", "affiliated_with", dst, "organization"),
        )
    if pd and not ps:
        return _link(
            "affiliation",
            store.Edge(dst, "author", "affiliated_with", src, "organization"),
        )
    return _OPEN


def _located(u: _Unmapped) -> Decision:
    # an organization and a place: nothing else is located anywhere
    if (
        not u.is_self
        and _looks_org(u.src)
        and not _looks_person(u.dst)
        and len(u.dst) >= 3
    ):
        return _link(
            "located_in",
            store.Edge(u.src, "organization", "located_in", u.dst, "place"),
        )
    return _OPEN


def _published_by(u: _Unmapped) -> Decision:
    if u.is_self and not _looks_person(u.dst) and _looks_venue(u.dst):
        return _link(
            "published_by",
            store.Edge(u.src, u.own, "published_by", u.dst, "organization"),
        )
    return _OPEN


def _part_of(u: _Unmapped) -> Decision:
    # a lab in a university, a subsidiary in a group: both organizations
    if not u.is_self and _inside(u.src, u.dst):
        return _link(
            "part_of-organizations",
            store.Edge(u.src, "organization", "part_of", u.dst, "organization"),
        )
    return _OPEN


def _published_in(u: _Unmapped) -> Decision:
    # the document itself, in something that is not a person
    if u.is_self and not _looks_person(u.dst) and _looks_venue(u.dst):
        return _link(
            "published_in", store.Edge(u.src, u.own, "published_in", u.dst, "venue")
        )
    return _OPEN


def _cites(u: _Unmapped) -> Decision:
    # the document itself citing something shaped like a work's title
    if u.is_self and _looks_title(u.dst):
        return _link("cites-title", store.Edge(u.src, u.own, "cites", u.dst, "paper"))
    return _OPEN


def _advised(u: _Unmapped) -> Decision:
    if _looks_person(u.src) and _looks_person(u.dst):
        return _link(
            "advised_by", store.Edge(u.src, "author", "advised_by", u.dst, "author")
        )
    return _OPEN


def _authored(u: _Unmapped) -> Decision:
    a, b = (u.src, u.dst) if _looks_person(u.dst) else (u.dst, u.src)
    if _looks_person(b) and not _looks_person(a) and len(a) > 12:
        return _link("authored_by", store.Edge(a, "paper", "authored_by", b, "author"))
    return _OPEN


def _funded(u: _Unmapped) -> Decision:
    if (_looks_org(u.dst) or _ACRONYM.match(u.dst)) and not _looks_person(u.src):
        return _link(
            "funded_by",
            store.Edge(u.src, u.self_type, "funded_by", u.dst, "organization"),
        )
    return _OPEN


def _developed(u: _Unmapped) -> Decision:
    # "Waves Audio" reads like two names; the organization's words win
    if _looks_org(u.dst):
        return _link(
            "developed_by",
            store.Edge(u.src, "tool", "developed_by", u.dst, "organization"),
        )
    if _looks_person(u.dst):
        return _link(
            "developed_by", store.Edge(u.src, "tool", "developed_by", u.dst, "author")
        )
    return _OPEN


def _mentions(u: _Unmapped) -> Decision:
    said = ontology.lexicon().type_of(u.item.get("reason") or "")
    if said and (u.is_self or u.src == u.item["src"]):
        return _link(
            "mentions", store.Edge(u.src, u.self_type, "mentions", u.dst, said)
        )
    return _OPEN


def _rule_table(
    *rules: tuple[Callable[[_Unmapped], Decision], tuple[str, ...]],
) -> dict[str, Callable[[_Unmapped], Decision]]:
    """Each relation a model says, to the one rule that reads it. A word in
    two rules is refused: the first would take it and the second never
    run ("references" sat under both cites and mentions until 2026-09-30)."""
    table: dict[str, Callable[[_Unmapped], Decision]] = {}
    for rule, words in rules:
        for w in words:
            if w in table:
                raise ValueError(f"{w!r} is read by two rules")
            table[w] = rule
    return table


UNMAPPED_RULES = _rule_table(
    (_affiliation, ("affiliation", "affiliated_with", "affiliated with")),
    (_located, ("located_in", "located_at", "based_in", "location")),
    (_published_by, ("published_by", "publisher", "issued_by")),
    (_part_of, ("part_of", "is_part_of", "member_of", "belongs_to", "division_of")),
    (_published_in, ("published_in", "published in", "appeared_in", "venue")),
    # a work a document names is cited, so "references" is this rule's
    (_cites, ("cites", "references", "cited")),
    (_advised, ("advised_by", "supervised_by", "advisor", "supervisor")),
    (_authored, ("author", "author_of", "authored_by", "authors", "written_by")),
    (_funded, ("funded_by", "funding", "supported_by")),
    (_developed, ("developed_by", "created_by", "made_by", "built_by")),
    (_mentions, ("mentions", "discusses", "names")),
)


def decide_unmapped(
    item: dict[str, Any], doc: tuple[str, str, str | None] | None
) -> Decision:
    """Rules for items without types: the relation the model named and the
    shape of the two names decide (``UNMAPPED_RULES``). Affiliation between
    a person and an organization, supervision between two people,
    authorship between a title and a person, funding and development
    towards an organization, and a mention whose reason names what kind
    of thing it is."""
    if (edges := _self_as_device(item, doc)) is not None:
        return "link", edges, "self-as-device"
    src, dst, rel = item["src"], item["dst"], (item["rel"] or "").lower()
    title, own = (doc or ("", "paper"))[:2]
    if title and src.lower() in ("paper", "this paper", "the paper", "document"):
        src = title
    # an attribute first: its value ("2004") is often no name either
    if rel in ATTRIBUTES:
        return "drop", [], "attribute-not-relation"
    if _placeholder(src) or _placeholder(dst):
        return "drop", [], "placeholder-name"
    if rel in ("unknown", ""):  # related_to stays: the queue is its evidence
        return "drop", [], "no-relation"
    rule = UNMAPPED_RULES.get(rel)
    if rule is None:
        return _OPEN
    return rule(_Unmapped(item, src, dst, title, own))


_MALFORMED = re.compile(
    r"(src_type=|dst_type=|confidence=|evidence=|\trel=|target name=|source name=|"
    r"^[a-z][a-z_]{1,19}=)"  # the model echoing a field: build=, component=
)
# (rel, src_type, dst_type) -> new relation, after the self-name retyping
REMAP: dict[tuple[str, str, str], str] = {
    # an affiliation read as a place is where the thing is (v8: a person
    # can be located_in too); an organization "affiliated with" a paper
    # is the paper's institution, said the other way round (flipped below)
    ("affiliated_with", "organization", "place"): "located_in",
    ("affiliated_with", "person", "place"): "located_in",
    ("affiliated_with", "author", "place"): "located_in",
    ("affiliated_with", "paper", "organization"): "written_at",
    ("affiliated_with", "document", "organization"): "written_at",
    ("affiliated_with", "page", "organization"): "written_at",
    ("affiliated_with", "project", "organization"): "written_at",
    # the affiliation on the first page, read as a location: the document
    # came out of the institution (74 open items, 2026-09-17)
    ("located_in", "paper", "organization"): "written_at",
    ("located_in", "document", "organization"): "written_at",
    ("cites", "paper", "tool"): "uses",
    ("cites", "paper", "method"): "uses",
    ("cites", "paper", "dataset"): "uses",
    ("cites", "paper", "concept"): "about",
    ("cites", "paper", "document"): "mentions",  # when not title-shaped (RETYPE)
    ("cites", "paper", "work"): "mentions",
    ("about", "paper", "document"): "mentions",
    ("affiliated_with", "paper", "author"): "authored_by",
    ("cites", "paper", "person"): "mentions",
    ("cites", "paper", "author"): "mentions",
    ("cites", "paper", "organization"): "mentions",
    ("cites", "paper", "event"): "mentions",
    ("cites", "paper", "place"): "mentions",
    ("part_of", "paper", "venue"): "published_in",
    ("part_of", "paper", "event"): "mentions",
    ("part_of", "paper", "organization"): "mentions",
    ("about", "paper", "claim"): "proposes",
    ("about", "paper", "paper"): "cites",
    ("about", "tool", "concept"): "implements",
    ("about", "tool", "method"): "implements",
    ("about", "method", "concept"): "implements",
    ("about", "method", "method"): "implements",
    ("implements", "paper", "method"): "uses",
    ("implements", "paper", "concept"): "about",
    # a lecture inside its course, a manual inside the thing it documents:
    # part_of is for a document inside a document (2026-09-23)
    ("part_of", "paper", "concept"): "about",
    ("part_of", "paper", "tool"): "about",
    ("part_of", "paper", "method"): "about",
    ("part_of", "document", "tool"): "about",
    ("part_of", "document", "concept"): "about",
    ("implements", "paper", "tool"): "uses",
    # who made the manual is core's published_by ("the manufacturer behind
    # a manual"); developed_by is for the tool itself
    ("developed_by", "paper", "organization"): "published_by",
    # an institution is not a thing a paper uses
    ("uses", "paper", "organization"): "mentions",
    # an ingredient is not a technique: "applies" over one is calls_for
    ("applies", "recipe", "ingredient"): "calls_for",
}
# (rel, src_type, dst_type) -> (src_type, dst_type): a near miss retyped —
# a cited "document" or "work" in a research library is a paper, a listed
# "person" on authored_by is its author
RETYPE: dict[tuple[str, str, str], tuple[str, str]] = {
    ("affiliated_with", "paper", "person"): ("paper", "author"),
    ("cites", "paper", "document"): ("paper", "paper"),
    ("cites", "paper", "work"): ("paper", "paper"),
    ("cites", "document", "paper"): ("paper", "paper"),
    ("cites", "document", "document"): ("paper", "paper"),
    ("authored_by", "paper", "person"): ("paper", "author"),
    ("authored_by", "document", "author"): ("paper", "author"),
    ("authored_by", "document", "person"): ("paper", "author"),
    ("published_in", "paper", "organization"): ("paper", "venue"),
    ("published_in", "document", "venue"): ("paper", "venue"),
    ("applies", "paper", "ingredient"): ("recipe", "ingredient"),
    ("applies", "document", "ingredient"): ("recipe", "ingredient"),
}
# (rel, src_type, dst_type) with "*" as a wildcard -> dropped
DROP: set[tuple[str, str, str]] = {
    ("cites", "paper", "venue"),
    ("cites", "paper", "claim"),
    ("cites", "paper", "project"),
    ("cites", "paper", "page"),
    ("about", "paper", "author"),
    ("about", "author", "*"),
    ("about", "concept", "*"),
    ("about", "venue", "*"),
    ("uses", "author", "*"),
    ("authored_by", "paper", "paper"),
    # a document is not in a city: the institution's place, read off the
    # first page, is the institution's business (located_in organization
    # is remapped above)
    ("located_in", "paper", "place"),
    ("located_in", "document", "place"),
    ("located_in", "page", "*"),
}


@dataclass
class TypingReport:
    checked: int = 0
    linked: int = 0
    dropped: int = 0
    existing: int = 0
    still_open: int = 0
    by_rule: dict[str, int] = field(default_factory=dict)
    run: str = ""

    def hit(self, rule: str) -> None:
        self.by_rule[rule] = self.by_rule.get(rule, 0) + 1


def _doc_titles(
    con: sqlite3.Connection, ids: set[int]
) -> dict[int, tuple[str, str, str | None]]:
    """``{doc_id: (title, own type, device)}``: a page's own type is page or
    project; otherwise the type the graph gave the document itself (a
    paper, a manual), paper by default. ``device`` is what a studio
    document ``describes`` when that is one thing."""
    out: dict[int, tuple[str, str, str | None]] = {}
    for doc_id, title, page_kind in store.documents_as_pages(con, sorted(ids)):
        if page_kind:
            kind = "project" if page_kind == "project" else "page"
        else:
            kind = store.own_type(con, doc_id, title) or "paper"
        devices = store.described_devices(con, doc_id, title)
        out[doc_id] = (title, kind, devices[0] if len(devices) == 1 else None)
    return out


# a studio document put where its device belongs: "the manual has this
# feature" means the device it describes has it
DEVICE_RELS = frozenset(
    {"has_part", "has_feature", "has_spec", "conforms_to", "compatible_with"}
)
DEVICE_DST = {
    "has_part": "component",
    "has_feature": "feature",
    "has_spec": "spec",
    "conforms_to": "standard",
    "compatible_with": "device",
}


def _self_as_device(
    item: dict[str, Any], doc: tuple[str, str, str | None] | None
) -> list[store.Edge] | None:
    if not doc or len(doc) < 3 or not doc[2]:
        return None
    title, device = doc[0], doc[2]
    src, rel, dt = item["src"], item["rel"], item["dst_type"]
    if not title or src != title:
        return None
    if rel == "covers" and dt == "component":
        rel = "has_part"
    if rel not in DEVICE_RELS:
        return None
    return [store.Edge(device, "device", rel, item["dst"], dt or DEVICE_DST[rel])]


def _names_document(src: str, title: str) -> bool:
    """Whether the source names the document itself. The title as it
    stands, or its first part: a captured page carries the site's tail
    ("Mohn-Pfannkuchen …: Sieben Zwetschgen und ein Pfannkuchen | ZEIT")
    and the model names the recipe alone."""
    if not src or not title:
        return False
    a, b = " ".join(src.lower().split()), " ".join(title.lower().split())
    return a == b or (len(a) >= 12 and b.startswith(a))


def _self_document_type(onto: ontology.Ontology, rel: str, own: str) -> str:
    """The type the document itself takes under one relation: its own
    where the relation admits it, else the one kind of document the
    relation's domain names. A recipe calls_for its ingredients and
    makes its dish; a paper uses a tool. Its own type when in doubt."""
    r = onto.relations.get(rel)
    if r is None or not r.domain:
        return own
    if any(onto.is_a(own, allowed) for allowed in r.domain):
        return own
    kinds = sorted(t for t in r.domain if onto.is_a(t, "document"))
    if not kinds or own not in ("document", "paper"):
        # a page of my own, a project, a recipe: what the graph already
        # calls the document stands, and the item waits for the ontology
        return own
    if len(kinds) == 1:
        return kinds[0]
    # several kinds fit (proposes takes a paper or a page): the library's
    # default for a document nobody typed
    return "paper" if "paper" in kinds else own


def _written_backwards(
    onto: ontology.Ontology, src: str, st: str, rel: str, dst: str, dt: str
) -> Decision | None:
    """The shapes a model writes the wrong way round or under a near name,
    decided before the document's own type is looked at: the author
    "authored_by" the paper, the ingredient "calls_for" the dish, the
    organization "affiliated_with" a person or a paper, a manual "covering"
    a device."""
    if (
        rel == "authored_by"
        and st in ("author", "person")
        and dt in ("paper", "document")
        # a paper's author list: only where the document is read with
        # research. A music book's "50. Blue Mitchell:" heads a musical
        # example, and all 18 such items of the pilot (2026-11-26) would
        # have made the player the book's author
        and "paper" in onto.types
    ):
        return _link(
            "flip-authored_by", store.Edge(dst, "paper", "authored_by", src, "author")
        )
    # a manual "covering" a device is the manual of it (studio's describes;
    # covers is for a concept or a standard). A subtype counts: a program is
    # a device and a library or a symbol a component (computing)
    if (
        rel == "covers"
        and (onto.is_a(dt, "device") or onto.is_a(dt, "component"))
        and onto.is_a(st, "document")
    ):
        return _link("covers->describes", store.Edge(src, st, "describes", dst, dt))
    # a document "covering" a way of doing something teaches it (craft's
    # applies; covers' own description sends a technique there): of the 50
    # such open items on 2026-11-27, 45 right, 4 weak and 1 wrong, the
    # wrong one "production technique" itself
    if (
        rel == "covers"
        and "applies" in onto.relations
        and "technique" in onto.types
        and onto.is_a(dt, "technique")
        and onto.is_a(st, "document")
    ):
        return _link("covers->applies", store.Edge(src, st, "applies", dst, dt))
    # a symbol "provides" the library it belongs to: said the other way round
    if (
        rel == "provides"
        and st == "symbol"
        and dt in ("program", "code_library", "programming_language")
    ):
        return _link("flip-provides", store.Edge(dst, dt, "provides", src, "symbol"))
    if rel == "calls_for" and st == "ingredient" and dt in ("dish", "recipe"):
        return _link(
            "flip-calls_for", store.Edge(dst, dt, "calls_for", src, "ingredient")
        )
    if rel != "affiliated_with" or st != "organization":
        return None
    if dt in ("person", "author"):
        return _link(
            "flip-affiliated_with",
            store.Edge(dst, "author", "affiliated_with", src, "organization"),
        )
    if dt in ("paper", "document"):
        return _link(
            "flip-affiliated_with->written_at",
            store.Edge(dst, dt, "written_at", src, "organization"),
        )
    if dt == "organization":
        # one inside the other is part_of, either way round (v7's rule for
        # untyped items); two peers are affiliated, which v8 admits
        if _inside(src, dst):
            return _link(
                "affiliation->part_of",
                store.Edge(src, "organization", "part_of", dst, "organization"),
            )
        if _inside(dst, src):
            return _link(
                "affiliation->part_of",
                store.Edge(dst, "organization", "part_of", src, "organization"),
            )
        return _link(
            "affiliation-between-organizations",
            store.Edge(src, "organization", "affiliated_with", dst, "organization"),
        )
    return None


def _authors(
    src: str, rel: str, st: str, dst: str, dt: str, title: str, own: str
) -> Decision | None:
    """authored_by written backwards, or with authors on both ends: every
    author is the document's."""
    if rel != "authored_by" or st != "author":
        return None
    if title and dst == title and (dt == own or _looks_person(src)):
        return _link(
            "flip-authored_by", store.Edge(title, own, "authored_by", src, "author")
        )
    if dt == "author" and title:
        names = [src] if src == dst else [src, dst]
        return (
            "link",
            [store.Edge(title, own, "authored_by", n, "author") for n in names],
            "authors-both-ends",
        )
    return None


def _by_table(src: str, st: str, rel: str, dst: str, dt: str) -> Decision | None:
    """What ``RETYPE``, ``REMAP`` and ``DROP`` say of the (relation, types)."""
    if (rel, st, dt) in RETYPE and not (
        rel == "cites" and len(dst) < 12 and len(dst.split()) < 2
    ):  # a one-word "document" is not a paper we can name
        st2, dt2 = RETYPE[(rel, st, dt)]
        rel2 = REMAP.get((rel, st2, dt2), rel)
        return _link(
            f"retype-{rel}-{st}-{dt}" + (f"->{rel2}" if rel2 != rel else ""),
            store.Edge(src, st2, rel2, dst, dt2),
        )
    if (rel, st, dt) in REMAP:
        new = REMAP[(rel, st, dt)]
        return _link(f"{rel}->{new}", store.Edge(src, st, new, dst, dt))
    if (rel, st, dt) in DROP or (rel, st, "*") in DROP:
        return "drop", [], f"drop-{rel}-{st}-{dt}"
    return None


# the kinds of thing whose broader kind a model types as a bare concept
# ("minor second specializes prime dissonance", "contrary motion
# specializes contrapuntal motion"): specializes joins two of one sort, so
# the target takes the source's type. Of the 33 open items with a concept
# as the target on 2026-11-27, these sources' 24 were 23 right and 1 weak;
# a compositional technique's 8 were 3/3/2 ("Roman numeral analysis
# specializes harmonic function") and an instrument's one wrong (a sonic
# boom), so those wait for a person
SAME_SORT = frozenset(
    {"musical_interval", "voice_leading", "rhythm", "chord", "harmonic_function"}
)


def _same_sort(
    onto: ontology.Ontology, src: str, st: str, rel: str, dst: str, dt: str
) -> Decision | None:
    """``specializes`` to a bare concept from one of ``SAME_SORT``: the
    target is a broader kind of the same sort, typed as the source."""
    if rel != "specializes" or dt != "concept" or st not in SAME_SORT:
        return None
    if st not in onto.types:
        return None
    return _link(
        f"specializes-same-sort-{st}", store.Edge(src, st, "specializes", dst, st)
    )


def _rewritten(
    onto: ontology.Ontology,
    item: dict[str, Any],
    title: str,
    own: str,
    src: str,
    st: str,
    rel: str,
    dst: str,
    dt: str,
) -> Decision | None:
    """A fact a relation refused for a type, said by the relation the
    ontology has for it. Graded on the open queue of 2026-11-27, 20 items
    of each from open documents (docs/log.md):

    - ``covers`` a method is research's ``about``; studio's ``covers`` and
      research's ``about`` are one relation in two modules (studio aliases
      one to the other). 221 items, 15 right, 4 weak, 1 wrong.
    - a claim ``supports`` the document that states it is the document
      supporting its claim. 244 items with a document as the target, 16
      right, 1 weak, 3 wrong. The wrong three were a conjecture the paper
      cites, typed as a paper, so the target must name the document.
    - a claim ``supports`` a concept or a method is ``about`` it. 441
      items, 14 right, 6 weak.
    - a document ``advocates`` what is not a theory, or is
      ``influenced_by`` anything, mostly names it: an essay that warns of
      AI surveillance, a review citing Spengler. Where the quote names the
      target it ``mentions`` it. 756 and 642 items, graded 2/6/6 and 3/6/6
      as written in the sample of 200; nearly all right as mentions. Only
      where the document is read with research, which has ``mentions``:
      on 2026-11-27 every one of those items came from a document read
      against society alone, so they wait."""
    why = str(item.get("reason") or "")
    if "does not accept" not in why:
        return None
    if (
        rel == "covers"
        and "about" in onto.relations
        and onto.is_a(st, "document")
        and onto.is_a(dt, "method")
    ):
        return _link("covers->about", store.Edge(src, st, "about", dst, dt))
    if rel == "supports" and st == "claim" and "dst type" in why:
        if onto.is_a(dt, "document"):
            if not _names_document(dst, title):
                return None
            own_type = _self_document_type(onto, rel, own)
            return _link(
                "flip-supports-own-claim",
                store.Edge(dst, own_type, "supports", src, st),
            )
        if "about" in onto.relations:
            return _link("supports->about", store.Edge(src, st, "about", dst, dt))
        return None
    if (
        rel in ("advocates", "influenced_by")
        and "mentions" in onto.relations
        and onto.is_a(st, "document")
        and evidence.names(str(item.get("evidence") or ""), dst)
    ):
        return _link(f"{rel}->mentions", store.Edge(src, st, "mentions", dst, dt))
    return None


def decide(
    item: dict[str, Any],
    doc: tuple[str, str, str | None] | None,
    onto: ontology.Ontology | None = None,
) -> Decision:
    """What the rules say about one typed item: ``("link", edges, rule)``,
    ``("drop", [], rule)`` or ``("open", [], None)``. Pure; the ontology
    check happens in ``apply_typing_rules``. ``onto`` is the one the item's
    document is read against (its domains' subset), the whole ontology by
    default. The rules run in this order, and the first that decides wins."""
    src, dst = item["src"], item["dst"]
    rel, st, dt = item["rel"], item["src_type"], item["dst_type"]
    onto = onto or ontology.current()
    if onto.is_reversed(rel):  # "X publisher_of Y": Y published_by X
        src, dst, st, dt = dst, src, dt, st
    rel = onto.canonical_relation(rel)
    aliased = rel != item["rel"]  # the model's name for a relation that exists
    if _MALFORMED.search(src) or _MALFORMED.search(dst):
        return "drop", [], "malformed-name"
    if _placeholder(src) or _placeholder(dst):
        return "drop", [], "placeholder-name"
    if rel == "unknown":
        return "drop", [], "no-relation"
    title, own = (doc or ("", "paper"))[:2]
    if (edges := _self_as_device(item, doc)) is not None:
        return "link", edges, "self-as-device"
    if (d := _written_backwards(onto, src, st, rel, dst, dt)) is not None:
        return d
    # the document under a wrong type: it is itself, in the shape the
    # relation wants it (a recipe where a recipe is asked for)
    rule = None
    if _names_document(src, title):
        want = _self_document_type(onto, rel, own)
        if want != st:
            st, rule = want, "self-name"
    if (d := _authors(src, rel, st, dst, dt, title, own)) is not None:
        return d
    if " ".join(src.lower().split()) == " ".join(dst.lower().split()):
        return "drop", [], "self-edge"  # after the authored_by rules
    if (d := _by_table(src, st, rel, dst, dt)) is not None:
        return d
    if (d := _same_sort(onto, src, st, rel, dst, dt)) is not None:
        return d
    if (d := _rewritten(onto, item, title, own, src, st, rel, dst, dt)) is not None:
        return d
    if rule == "self-name":
        return _link(rule, store.Edge(src, st, rel, dst, dt))
    if aliased:  # under its canonical name (and way round) as it stands
        return _link(f"alias-{item['rel']}", store.Edge(src, st, rel, dst, dt))
    if (d := _written_the_other_way(onto, item, src, st, rel, dst, dt)) is not None:
        return d
    return _OPEN


# relations a flip never writes: part_of has its own check of which end is
# the part (``ontology.part_of_suspect``), authored_by its own rule for a
# paper's author list (a music book's "50. Blue Mitchell:" is a player's
# example, not its author); depicts, example_of, links_to, taken_in and
# recorded_at are never read from a text at all (a person's answer, the
# sync, a GPS position). And uses: a model's "X uses Y" with X of a type
# the relation refuses is mostly said the right way round with the wrong
# type ("the digital spring uses the bilinear transform"): of 8 such flips
# in a sample of the whole queue (2026-11-26), none was right
NEVER_FLIPPED = frozenset(
    {
        "part_of",
        "authored_by",
        "depicts",
        "example_of",
        "links_to",
        "taken_in",
        "recorded_at",
        "uses",
    }
)


def _written_the_other_way(
    onto: ontology.Ontology,
    item: dict[str, Any],
    src: str,
    st: str,
    rel: str,
    dst: str,
    dt: str,
) -> Decision | None:
    """The ends the wrong way round, for any relation: the source's type
    was what the relation refused, the edge does not fit as written and
    does reversed. A model writes the thing that is named first ("the
    de-esser remedies sibilance" as ``de-esser remedied_by sibilance``,
    "Bach's Brandenburg concerto" as ``Bach composed_by …``). Measured on
    the pilot's queue (2026-11-26): of 80 items whose reverse fit, the
    wrong flips were those where the target's type was refused ("decay
    time affects rhythm"), a ``depicts`` and a ``part_of``, which this
    rule leaves open. INFERRED, like every rule's edge."""
    if rel in NEVER_FLIPPED or "does not accept src type" not in str(
        item.get("reason") or ""
    ):
        return None
    r = onto.relations.get(rel)
    if r is None or r.symmetric:
        return None
    try:
        onto.check_edge(st, rel, dt)
        return None  # it fits as written: not this rule's to turn
    except ValueError:
        pass
    try:
        onto.check_edge(dt, rel, st)
    except ValueError:
        return None
    return _link("flip-fits", store.Edge(dst, dt, rel, src, st))


def apply_typing_rules(
    con: sqlite3.Connection,
    *,
    commit: bool = True,
    onto: ontology.Ontology | None = None,
    source_doc: int | None = None,
    run: str | None = None,
) -> TypingReport:
    """Run the rules over every open typed item (or one document's, with
    ``source_doc``: what the door does right after an extraction). Links
    carry the item's evidence and source document, confidence INFERRED (a
    rule read what the model meant), producer ``typing-rules`` and one run
    id per pass; an edge already in the graph closes the item as
    ``linked`` too. With ``commit=False`` nothing is written and the
    report says what would be. Each item is judged under its document's
    subset of the ontology (``onto`` for all of them when given)."""
    subsets = _Subsets(con, onto)
    gate = _Quotes(con)
    rep = TypingReport(run=run or store.run_name("typing"))
    items: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = store.list_review(con, limit=1000, offset=offset)
        if not page:
            break
        offset += len(page)
        items.extend(
            it for it in page if source_doc is None or it["source_doc"] == source_doc
        )
    docs = _doc_titles(con, {it["source_doc"] for it in items if it["source_doc"]})
    for it in items:
        rep.checked += 1
        if str(it.get("reason") or "").startswith(evidence.REASON):
            rep.still_open += 1  # the quote, not the type: a person decides
            continue
        onto = subsets.of(it["source_doc"])
        if it["src_type"] and it["dst_type"]:
            action, edges, rule = decide(it, docs.get(it["source_doc"]), onto)
        else:
            action, edges, rule = decide_unmapped(it, docs.get(it["source_doc"]))
        if action == "open":
            rep.still_open += 1
            continue
        if action == "drop":
            rep.dropped += 1
            rep.hit(rule or "drop")
            if commit:
                store.resolve_review(con, it["id"], "dropped")
            continue
        try:
            for e in edges:
                onto.check_edge(e.src_type, e.rel, e.dst_type)
                onto.check_names(e.src, e.src_type, e.rel, e.dst, e.dst_type)
        except ValueError:
            rep.still_open += 1
            continue
        if gate.doubted(it, edges):
            rep.still_open += 1  # what it would write, its quote does not carry
            continue
        rep.hit(rule or "link")
        wrote = False
        for e in edges:
            if store.find_edges(con, e, source_doc=it["source_doc"]):
                continue
            if commit:
                try:
                    store.link(
                        con,
                        e,
                        confidence="INFERRED",
                        source_doc=it["source_doc"],
                        ontology_version=onto.version,
                        evidence=it["evidence"],
                        producer=rule_producer(rule),
                        run=rep.run,
                    )
                except store.SelfLoop:
                    continue  # a rule's edge of a thing to itself says nothing
            wrote = True
        if wrote:
            rep.linked += 1
        else:
            rep.existing += 1
        if commit:
            store.resolve_review(con, it["id"], "linked")
    return rep
