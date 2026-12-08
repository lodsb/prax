"""Graph enrichment: typed triples extracted from documents by Claude.

For each document the extractor gets a compact input (title, creators,
date, venue, abstract, then the text's first chunks up to a character
budget) and returns triples against the *current* ontology, each with a
confidence and a short quote as evidence, plus triples it could not fit
(``unmapped``) and a one-paragraph summary. ``apply`` writes the fitting
triples through ``store.link`` (invariant 3), parks the rest in the review
queue (invariant 9), stores the summary in ``meta.summary`` and stamps
``meta.extraction`` so runs are incremental per ontology version.

The prompt is built from the composed ontology itself, so a version bump changes
what the model is asked for and re-selects every document. The Claude call
uses structured output (a JSON schema the response must satisfy) and a
cached system prompt shared by all documents. The ``extract`` step of
``prax.yaml`` (``prax.models``) chooses the model, ``PRAX_EXTRACT`` overrides
it for a run (default ``claude-opus-5``); ``PRAX_EXTRACT_EFFORT`` the
effort (default ``medium``). A stub extractor exists for tests.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Protocol

from prax import config, models, store
from prax.errors import NotFound
from prax.graph import ontology
from prax.text import evidence, quotes

DEFAULT_MODEL = "claude-opus-5"
INPUT_CHARS = 12_000  # of document text after the metadata header
# …and of its UTF-8, for the same reason the sections pass has one: a
# character costs what its script makes it cost, and 12,000 characters of
# Arabic was 23,834 tokens against a 16,384-token slot (2026-09-25).
INPUT_BYTES = 12_000
# After the head budget, the closing sections (conclusion, discussion) are
# appended up to this many characters: that is where a paper states what it
# showed, and the head alone stops in the middle of the method.
TAIL_CHARS = 4_000
_TAIL_HEADING = re.compile(
    r"conclu|discussion|summary|future work|outlook|limitations", re.IGNORECASE
)
TAIL_MARK = "\n\n[...]\n\n"
# the chunks a reading leaves out: figure captions and code, and what a
# capture holds that is not the document (its advertising, its comments)
SKIPPED_KINDS = ("figure", "code", "ad", "comment", "figure-text")
MAX_TRIPLES = 20  # the models rarely need more; halves output tokens (docs/eval)
# The version of the instructions a model is given (``system_prompt`` and
# the line format): an extraction edge's producer names it after the model
# (``store.prompted``: ``…@127.0.0.1:8080/prompt1``), so a reader can tell
# readings under different instructions apart (AV, 2026-11-19). Bump it with
# any change to what the prompt says; tests/test_prompt_versions.py holds the
# fingerprint of each version and fails on a change made without a bump.
# The ontology's part is its own version (``ontology_version``), not this.
# 2 (2026-11-26): what a document is asked by its genre (genres.yaml's
# ``reading``), and a part of a reading in full asked only what its text
# states.
PROMPT_VERSION = 2
# what the prompt asks of a document that genres.yaml's ``reading`` asks
# nothing else of: a paper's questions, as from the start
PAPER_ASK = (
    "what the paper is about (2-6 concepts), what it proposes, what methods,"
    " tools and datasets it uses, its listed authors and venue, its central"
    " claims (at most 3), and other papers it names by title"
)
# a label counts for the ask at this probability or more
ASK_P = 0.5
CONFIDENCES = ("EXTRACTED", "INFERRED", "AMBIGUOUS")
# What a small model writes for the document itself instead of its title.
_SELF_NAMES = frozenset(
    {
        "paper",
        "this paper",
        "the paper",
        "document",
        "this document",
        "the document",
        "this manual",
        "the manual",
        "this datasheet",
        "this article",
    }
)
# "Turner & Sahani, 2014", "Smith and Goto", "Solin et al., 2018": a citation
# without a title, which the review queue cannot resolve either
_AUTHOR_YEAR = re.compile(
    r"(\bet al\b|\b(19|20)\d\d[a-z]?\b|^[A-Z][\w'\-]+( (and|&) [A-Z][\w'\-]+)?$)"
)
# an unmapped item whose reason admits the text does not say it ("does not
# mention any dataset", "likely published in") is a guess, not a misfit
_HEDGED = re.compile(
    r"\b(does not|doesn't|do not|not) (mention|state|specify|name|say|provide)"
    r"|\b(likely|probably|presumably|possibly|may be|might be|appears to)\b",
    re.IGNORECASE,
)


def noise_reason(item: dict[str, Any]) -> str | None:
    """Why an unmapped item is one the review queue should never see, or
    None: a citation by number or author-year, or a guess the model itself
    hedges."""
    dst = str(item.get("dst", ""))
    if item.get("rel") == "cites" and (
        ontology.reference_name(dst) or _AUTHOR_YEAR.search(dst)
    ):
        return "a citation without a title"
    if _HEDGED.search(str(item.get("reason", ""))):
        return "a guess the model hedged"
    return None


def unmapped_is_noise(item: dict[str, Any]) -> bool:
    """Unmapped items the review queue should never see (``noise_reason``)."""
    return noise_reason(item) is not None


# ------------------------------------------------------------------ input


@dataclass
class DocumentInput:
    doc_id: int
    title: str
    header: str  # metadata lines
    text: str  # the text budget of the document
    domains: list[str] | None = None  # the ontology modules to read it against
    asks: str | None = None  # genres.yaml's ask for it; None: a paper's
    part: bool = False  # one part of a reading in full

    def as_message(self) -> str:
        return f"{self.header}\n\n---\n\n{self.text}"

    def ontology(self) -> ontology.Ontology:
        """The ontology this document is extracted against: the core plus
        its domains, or the whole when it has no domain set."""
        return ontology.current().for_domains(self.domains)


def asks_of(meta: dict[str, Any]) -> str | None:
    """What an extraction asks of a document by its genre labels
    (``meta.genres`` at ``ASK_P`` or more; genres.yaml's ``reading``),
    None for a paper's questions."""
    labels = [
        g["genre"] if isinstance(g, dict) else str(g)
        for g in meta.get("genres") or []
        if not isinstance(g, dict) or float(g.get("p", 1.0)) >= ASK_P
    ]
    return ontology.genres().ask_for(labels)


def self_types(onto: ontology.Ontology) -> tuple[str, ...]:
    """What the document itself may be in this ontology: the modules'
    self types (a paper; a manual, datasheet, schematic or article), or a
    plain document when no module says."""
    return onto.self_types or ("document",)


def _self_rule(onto: ontology.Ontology) -> str:
    kinds = self_types(onto)
    if len(kinds) == 1:
        what = f"a {kinds[0]} entity"
    else:
        what = (
            "an entity of whichever of these types fits the text best:"
            f" {', '.join(kinds)}"
        )
    return (
        f"The document itself is {what}, named exactly by its Title line, or"
        " a page or project entity when the header has a Kind line saying so."
        " Every triple about the document uses that name."
    )


def build_input(
    con: sqlite3.Connection,
    doc_id: int,
    *,
    max_chars: int = INPUT_CHARS,
    max_bytes: int = INPUT_BYTES,
    tail_chars: int = TAIL_CHARS,
) -> DocumentInput:
    doc = store.get_document(con, doc_id, max_chars=0)
    if doc is None:
        raise NotFound(f"no such document: {doc_id}")
    meta = doc["meta"] or {}
    domains = list(meta["domains"]) if meta.get("domains") else None
    # the text: chunks in order, up to the head budget; then the closing
    # sections that fell past it, up to the tail. Figure captions and code
    # are skipped, and so are the regions of a capture that are not the
    # document: its advertising and what its readers wrote under it
    chunks = [
        c
        for c in store.list_chunks(con, doc_id)
        if c["kind"] not in SKIPPED_KINDS and c["text"].strip()
    ]
    parts, cut = _head_parts(chunks, max_chars, max_bytes)
    tail = _tail_parts(chunks[cut:], tail_chars)
    text = "\n\n".join(parts)
    if tail:
        text += TAIL_MARK + "\n\n".join(tail)
    header = _header_lines(doc["title"], meta, domains)
    return DocumentInput(
        doc_id,
        doc["title"] or "",
        "\n".join(header),
        text,
        domains=domains,
        asks=asks_of(meta),
    )


def document_header(doc: dict[str, Any]) -> DocumentInput:
    """A document's title, header lines and domains without its text (a
    ``store.get_document`` row): what a part of it is read under."""
    meta = doc.get("meta") or {}
    domains = list(meta["domains"]) if meta.get("domains") else None
    header = _header_lines(doc.get("title"), meta, domains)
    return DocumentInput(
        int(doc["id"]),
        doc.get("title") or "",
        "\n".join(header),
        "",
        domains=domains,
        asks=asks_of(meta),
        part=True,
    )


def _header_lines(
    title: str | None, meta: dict[str, Any], domains: list[str] | None
) -> list[str]:
    """What the prompt says of the document before its text: the title,
    the domains, a page's kind, and the record's authors, date, venue, DOI
    and abstract."""
    lines = [f"Title: {title or '(untitled)'}"]
    if domains:
        lines.append("Domains: " + ", ".join(domains))
    page = meta.get("page") or {}
    if page.get("kind"):
        kind = page["kind"]
        lines.append("Kind: project" if kind == "project" else f"Kind: page ({kind})")
    creators = [c.get("name") for c in meta.get("creators", []) if c.get("name")]
    if creators:
        lines.append("Authors: " + ", ".join(creators))
    if meta.get("date"):
        lines.append(f"Date: {meta['date']}")
    fields = meta.get("fields", {})
    venue = (
        fields.get("publicationTitle")
        or fields.get("proceedingsTitle")
        or fields.get("conferenceName")
        or fields.get("publisher")
    )
    if venue:
        lines.append(f"Venue: {venue}")
    if meta.get("doi"):
        lines.append(f"DOI: {meta['doi']}")
    if meta.get("abstract"):
        lines.append(f"Abstract: {meta['abstract']}")
    return lines


def _head_parts(
    chunks: list[dict[str, Any]], max_chars: int, max_bytes: int
) -> tuple[list[str], int]:
    """The chunks from the start, within both budgets (the last one trimmed
    to fit), and the index of the first chunk not read."""
    parts: list[str] = []
    used = 0
    used_bytes = 0
    for i, c in enumerate(chunks):
        piece = c["text"].strip()
        room = max(0, max_chars - used)
        room_bytes = max(0, max_bytes - used_bytes)
        if len(piece) > room or len(piece.encode("utf-8")) > room_bytes:
            piece = models.trim_guessed(piece, chars=room, byts=room_bytes)
        if piece:
            parts.append(piece)
        used += len(piece) + 2
        used_bytes += len(piece.encode("utf-8")) + 2
        if used >= max_chars or used_bytes >= max_bytes:
            return parts, i + 1
    return parts, len(chunks)


def _tail_parts(rest: list[dict[str, Any]], tail_chars: int) -> list[str]:
    """Of the chunks past the head, those under a closing heading
    (``_TAIL_HEADING``: the conclusions), up to ``tail_chars``."""
    tail: list[str] = []
    tail_used = 0
    for c in rest:
        heading = c.get("heading") or []
        if not (heading and _TAIL_HEADING.search(heading[-1])):
            continue
        piece = c["text"].strip()
        if tail_used + len(piece) > tail_chars:
            piece = piece[: max(0, tail_chars - tail_used)]
        if piece:
            tail.append(piece)
        tail_used += len(piece) + 2
        if tail_used >= tail_chars:
            break
    return tail


# ----------------------------------------------------------------- output


@dataclass
class Triple:
    src: str
    src_type: str
    rel: str
    dst: str
    dst_type: str
    confidence: str
    evidence: str
    # the names as the document printed them, where the graph's name is
    # another (a common noun written in the library's language); empty
    # when they are the same
    src_as: str = ""
    dst_as: str = ""
    # when the fact holds in the world, where the text says so (AL step 5):
    # YYYY, YYYY-MM or YYYY-MM-DD; world_to "unknown" when it ended at a
    # date the text does not give; empty when the text says nothing
    world_from: str = ""
    world_to: str = ""


def standard_names() -> bool:
    """Whether the prompt gives each relation its standard name
    (``same_as``: ``schema:author``) beside prax's (AN; measured before
    it is on: ``extraction.standard_names``, ``PRAX_EXTRACT_STANDARD``)."""
    return config.flag("extraction.standard_names", "PRAX_EXTRACT_STANDARD", False)


def world_dates() -> bool:
    """Whether the prompt asks for a fact's world dates where the text
    states them (AL step 5; ``extraction.world_dates``,
    ``PRAX_EXTRACT_DATES``)."""
    return config.flag("extraction.world_dates", "PRAX_EXTRACT_DATES", False)


_DATE = re.compile(r"^(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?$")


def checked_date(value: str, evidence: str, *, end: bool = False) -> str | None:
    """A world date a model gave, kept only when it is a date and its year
    is in the quote it gave for the fact: a model told the document's
    date is not a fact's date still writes it (the ``dates`` step's rule,
    ``writing.dates.checked``). ``unknown`` passes for an end."""
    value = (value or "").strip().lower()
    if end and value == "unknown":
        return "unknown"
    m = _DATE.match(value)
    if not m or m.group(1) not in (evidence or ""):
        return None
    return value


@dataclass
class Extraction:
    triples: list[Triple] = field(default_factory=list)
    unmapped: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""
    usage: dict[str, int] = field(default_factory=dict)


def output_schema(onto: ontology.Ontology) -> dict[str, Any]:
    """The JSON schema the model's answer must satisfy."""
    types = sorted(onto.entity_types)
    rels = sorted(onto.relations)
    entity = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "type": {"type": "string", "enum": types},
            # the name as the document printed it, only where it differs;
            # the schema says so itself, since the shared rules must not
            # name one output format's fields
            "as": {
                "type": "string",
                "description": "the name as the document prints it, where"
                " name is written in another language; omitted otherwise",
            },
        },
        "required": ["name", "type"],
        "additionalProperties": False,
    }
    triple = {
        "type": "object",
        "properties": {
            "src": entity,
            "rel": {"type": "string", "enum": rels},
            "dst": entity,
            "confidence": {"type": "string", "enum": list(CONFIDENCES)},
            "evidence": {"type": "string"},
            "from": {"type": "string", "description": "YYYY[-MM[-DD]], or omitted"},
            "to": {
                "type": "string",
                "description": "YYYY[-MM[-DD]], unknown, or omitted",
            },
        },
        "required": ["src", "rel", "dst", "confidence", "evidence"],
        "additionalProperties": False,
    }
    unmapped = {
        "type": "object",
        "properties": {
            "src": {"type": "string"},
            "rel": {"type": "string"},
            "dst": {"type": "string"},
            "reason": {"type": "string"},
        },
        "required": ["src", "rel", "dst", "reason"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "triples": {"type": "array", "items": triple},
            "unmapped": {"type": "array", "items": unmapped},
        },
        "required": ["summary", "triples", "unmapped"],
        "additionalProperties": False,
    }


def _written_in() -> str:
    """The language this library is written in, named (`graph.language`).

    The prompt is cached across calls, so this is part of the cache key
    in effect: a host that changes the setting gets a different prompt
    and the cache is cold once.
    """
    from prax.text import language

    return language.name(language.canonical()) or "English"


def system_prompt(
    onto: ontology.Ontology,
    *,
    output: str = "json",
    max_triples: int = MAX_TRIPLES,
    asks: str | None = None,
    part: bool = False,
) -> str:
    """Built from the ontology file, so the prompt and the validator agree.

    ``output`` is ``json`` (the schema of ``output_schema``, Claude) or
    ``lines`` (the tab-separated format of ``prax.graph.lineformat``, local
    models). The json text must stay stable: it is cached across calls.
    ``asks`` names what the document is asked (genres.yaml's ``reading``;
    None or an ask the file lacks: a paper's questions), ``part`` that it
    is one part of a reading in full, asked only what its text states.
    """
    if output not in ("json", "lines"):
        raise ValueError(f"unknown output format {output!r}")
    ent = "\n".join(
        f"- {name}: {_desc(onto, name)}" for name in sorted(onto.entity_types)
    )
    ask = (ontology.genres().ask(asks) if asks else None) or PAPER_ASK
    named = standard_names()
    rel = "\n".join(
        f"- {r.name} ({', '.join(sorted(r.domain)) or 'any'} -> "
        f"{', '.join(sorted(r.range)) or 'any'})"
        + (f" [{', '.join(r.same_as)}]" if named and r.same_as else "")
        + f": {r.description}"
        for r in (onto.relations[n] for n in sorted(onto.relations))
    )
    rules = [
        _self_rule(onto),
        (
            f"Emit at most {max_triples} triples. Prefer the few that a reader"
            f" searching this library would want: {ask}."
        ),
        (
            "Entity names are canonical: full author names as printed; concepts and"
            " methods as established lowercase noun phrases, singular, acronyms"
            " expanded once if the text does; do not invent entities the text does"
            " not support."
        ),
        (
            # Names are not translated here. From 2026-09-24 to -26 this rule
            # asked for common names in the library's language, and a new
            # entity then kept no trace of the word the document printed —
            # which is the label a query in that language crosses on. The
            # watched `vocabulary` step translates the common names instead
            # (which types those are is the ontology's `naming:` key) and
            # keeps the printed word as a label every time it does
            # (docs/eval/apfelkuchen-2026-09-26.md). A model asked to write
            # both names on one line wrote neither, or wrote junk.
            f"Write the summary in {_written_in()} even where the document is not."
            " Write every name as the document prints it, in the document's"
            " language, accents and all — never translate a name; the library"
            " puts the common ones into its own language afterwards and keeps"
            " the word you wrote beside them."
        ),
        *([_PART_RULE] if part else []),
        (
            _PART_CONFIDENCE
            if part
            else "confidence: EXTRACTED when the text states it, INFERRED when it"
            " clearly follows, AMBIGUOUS when you are unsure."
        )
        + " evidence: a short verbatim quote (under 200 characters) from the text"
        " that supports the triple; for authored_by and published_in quote the"
        " header line.",
        (
            # Without this the container becomes a `paper` and then a hub:
            # one proceedings volume reached degree 1,951 in this library,
            # the largest node in it (docs/eval/
            # traverse-neighbourhood-2026-09-25.md)
            "A proceedings volume, journal, conference series or book that a work"
            " appeared *in* is a venue, not a paper. Name it with published_in and"
            " never as something the document cites; cite the individual work by"
            " its own title."
        ),
        *(
            [
                (
                    "Where the text states when a fact began or ended (an"
                    " affiliation from 2015, a device made until 2003, a law in"
                    " force since 1990-07), give it as from and to: YYYY, YYYY-MM"
                    " or YYYY-MM-DD, as precise as the text, with the year in"
                    " the evidence; to is unknown when it ended at a date the"
                    " text does not give. Leave both out otherwise: the date"
                    " the document appeared is not the date of its facts."
                )
            ]
            if world_dates()
            else []
        ),
        (
            "If a relationship matters but no relation or type fits, put it in unmapped"
            " with a one-line reason instead of forcing it."
        ),
        (
            f"summary: two or three sentences in {_written_in()} that a reader would"
            " use to decide whether to open the document."
        ),
    ]
    answer = (
        "Return JSON matching the schema."
        if output == "json"
        else "Answer in the line format given at the end."
    )
    parts = [
        (
            "You extract a small knowledge graph from one research document at a"
            " time, for a personal research library about audio, signal processing"
            f" and music. Work only from the text given. {answer}"
        ),
        "",
        f"Entity types (ontology {onto.version}):",
        ent,
        "",
        "Relation types, with the allowed source -> target types:",
        rel,
        "",
        "Rules:",
        *(f"- {r}" for r in rules),
    ]
    if output == "lines":
        from prax.graph import lineformat

        parts += ["", lineformat.prompt_section(max_triples=max_triples)]
    return "\n".join(parts)


# a part of a reading in full (``prax.graph.parts``): the first reading
# holds the document's authors and venue, and a part is read for what its
# own text says. In the pilot's parts a quarter of the triples were
# INFERRED and 8% AMBIGUOUS, against 13% and 3% of first readings; of
# 136 graded, EXTRACTED were 2% wrong, INFERRED 18%, AMBIGUOUS 44%
# (trumpeters given saxophones, docs/log.md 2026-11-26)
_PART_RULE = (
    "The text is one part of a longer document; its header names the part."
    " The document's authors and venue were read already: do not give them"
    " again. A heading or a title alone states no relation: quote the"
    " sentence that does."
)
_PART_CONFIDENCE = (
    "State only what this text states, never what you know of the things"
    " it names (an instrument a player is not said to play here)."
    " confidence: EXTRACTED when the text states it, AMBIGUOUS when you"
    " are unsure, which a person then decides."
)


def _desc(onto: ontology.Ontology, name: str) -> str:
    """The type's description for the prompt, with its parent when it has
    one ("a kind of person"), so the model knows the family it belongs to."""
    text = onto.describe(name)
    parent = onto.parent(name)
    return f"{text} (a kind of {parent})" if parent else text


# -------------------------------------------------------------- extractors


class Extractor(Protocol):
    @property
    def name(self) -> str: ...

    def extract(self, doc: DocumentInput) -> Extraction: ...


def parse_output(data: dict[str, Any]) -> Extraction:
    """The model's answer as triples. A name is mended on the way in
    (``store.mended_name``): an accent beside its letter, as the PDF's
    text gave it, and a type the model wrote into the name."""
    triples = []
    for t in data.get("triples", []):
        src_type, dst_type = str(t["src"]["type"]), str(t["dst"]["type"])
        triples.append(
            Triple(
                src=store.mended_name(str(t["src"]["name"]).strip(), src_type),
                src_type=src_type,
                rel=str(t["rel"]),
                dst=store.mended_name(str(t["dst"]["name"]).strip(), dst_type),
                dst_type=dst_type,
                confidence=str(t.get("confidence", "AMBIGUOUS")),
                evidence=str(t.get("evidence", ""))[:300],
                src_as=str(t["src"].get("as") or "").strip(),
                dst_as=str(t["dst"].get("as") or "").strip(),
                world_from=str(t.get("from") or "").strip(),
                world_to=str(t.get("to") or "").strip(),
            )
        )
    return Extraction(
        triples=triples,
        unmapped=list(data.get("unmapped", [])),
        summary=str(data.get("summary", "")).strip(),
    )


@dataclass
class ClaudeExtractor:
    """One ``messages.create`` per document with a JSON-schema output format
    and the ontology prompt cached across calls."""

    model: str = DEFAULT_MODEL
    effort: str = "medium"
    client: Any = None
    # prompt and schema per ontology subset (a document's domains), keyed by
    # the subset's version so the cached prompt text stays identical
    _prompts: dict[str, tuple[str, dict[str, Any]]] = field(
        default_factory=dict, init=False, repr=False
    )
    _rt: models.ClaudeRuntime | None = field(default=None, init=False, repr=False)

    @property
    def name(self) -> str:
        return self.model

    def _runtime(self) -> models.ClaudeRuntime:
        if self._rt is None:
            self._rt = models.ClaudeRuntime(
                self.model, effort=self.effort, client=self.client
            )
        return self._rt

    def _prompt(self, doc: DocumentInput) -> tuple[str, dict[str, Any]]:
        onto = doc.ontology()
        key = f"{onto.version}|{doc.asks}|{doc.part}"
        if key not in self._prompts:
            self._prompts[key] = (
                system_prompt(onto, asks=doc.asks, part=doc.part),
                output_schema(onto),
            )
        return self._prompts[key]

    def params(self, doc: DocumentInput) -> dict[str, Any]:
        """The request parameters (shared by the sync and the batch path):
        the ontology's prompt cached, the answer in its JSON schema."""
        system, schema = self._prompt(doc)
        return self._runtime().params(
            system, doc.as_message(), max_tokens=8000, schema=schema, cache_system=True
        )

    def extract(self, doc: DocumentInput) -> Extraction:
        # the extraction carries its usage home itself (``Extraction.usage``)
        response = self._runtime().create(self.params(doc), record=False)
        try:
            return self.from_message(response)
        except Exception:
            # a refusal or an answer cut short was paid for all the same: it
            # goes home with the error's post (``prax.ml.usage``), where it
            # was not counted at all (the safety review of 2026-11-11)
            from prax.ml import usage

            usage.record(self.model, getattr(response, "usage", None))
            raise

    @staticmethod
    def from_message(response: Any) -> Extraction:
        if response.stop_reason == "refusal":
            raise RuntimeError(f"refused: {getattr(response, 'stop_details', None)}")
        text = next(b.text for b in response.content if b.type == "text")
        out = parse_output(json.loads(text))
        out.usage = models.claude_usage(response.usage)
        return out


_WORD = re.compile(r"[A-Za-z][A-Za-z-]{3,}")


@dataclass
class StubExtractor:
    """Deterministic triples from the metadata header, for tests: authors,
    venue, the two most frequent long words as concepts, one unmapped."""

    name: str = "stub"

    def extract(self, doc: DocumentInput) -> Extraction:
        triples: list[Triple] = []
        for line in doc.header.splitlines():
            if line.startswith("Authors: "):
                for a in line[9:].split(", "):
                    triples.append(
                        Triple(
                            doc.title,
                            "paper",
                            "authored_by",
                            a,
                            "author",
                            "EXTRACTED",
                            line,
                        )
                    )
            if line.startswith("Venue: "):
                triples.append(
                    Triple(
                        doc.title,
                        "paper",
                        "published_in",
                        line[7:],
                        "venue",
                        "EXTRACTED",
                        line,
                    )
                )
        counts: dict[str, int] = {}
        for w in _WORD.findall(doc.text.lower()):
            counts[w] = counts.get(w, 0) + 1
        for w, _ in sorted(counts.items(), key=lambda kv: -kv[1])[:2]:
            triples.append(
                Triple(doc.title, "paper", "about", w, "concept", "INFERRED", w)
            )
        return Extraction(
            triples=triples,
            unmapped=[
                {
                    "src": doc.title,
                    "rel": "funded_by",
                    "dst": "?",
                    "reason": "no relation",
                }
            ],
            summary=f"Stub summary of {doc.title}.",
            usage={"input_tokens": len(doc.text) // 4, "output_tokens": 50},
        )


Runtime = models.Runtime  # where the runtimes that answer it live


@dataclass
class LocalExtractor:
    """A GGUF model in process answering in the line format of
    ``prax.graph.lineformat`` under a grammar that bounds the output (small models
    do not stop on their own; see ``docs/eval/local-llm-2026-09-08.md``)."""

    runtime: Runtime
    max_triples: int = 20
    max_tokens: int = 2000
    # Greedy decoding loops on the rigid line format; a little temperature
    # and a repeat penalty keep a 7B model moving (benchmark in docs/eval).
    temperature: float = 0.3
    repeat_penalty: float = 1.1
    _prompts: dict[str, tuple[str, str]] = field(
        default_factory=dict, init=False, repr=False
    )

    @property
    def name(self) -> str:
        return self.runtime.name

    def _prompt(self, doc: DocumentInput) -> tuple[ontology.Ontology, str, str]:
        from prax.graph import lineformat

        onto = doc.ontology()
        key = f"{onto.version}|{doc.asks}|{doc.part}"
        if key not in self._prompts:
            self._prompts[key] = (
                system_prompt(
                    onto,
                    output="lines",
                    max_triples=self.max_triples,
                    asks=doc.asks,
                    part=doc.part,
                ),
                lineformat.grammar(onto, max_triples=self.max_triples),
            )
        system, grammar = self._prompts[key]
        return onto, system, grammar

    def extract(self, doc: DocumentInput) -> Extraction:
        from prax.graph import lineformat

        onto, system, grammar = self._prompt(doc)
        cut = 0
        try:
            text, usage = self._chat(system, doc, grammar)
        except models.ContextTooLong as exc:
            # the server's slot is smaller than this prompt (a schematic's
            # symbols, a dense script tokenize far past four chars a
            # token): cut the text to the ratio the server states and ask
            # once more, rather than fail every pass
            fit = exc.keep()
            doc = DocumentInput(
                doc.doc_id,
                doc.title,
                doc.header,
                doc.text[: max(500, int(len(doc.text) * fit))],
                doc.domains,
                asks=doc.asks,
                part=doc.part,
            )
            cut = 1
            text, usage = self._chat(system, doc, grammar)
        result = lineformat.parse(text)
        if cut:
            result.usage["cut"] = cut
        me = set(self_types(onto))
        for t in result.triples:  # the document is named by its title
            if t.src.lower() in _SELF_NAMES and t.src_type in me:
                t.src = doc.title
            if t.dst.lower() in _SELF_NAMES and t.dst_type in me:
                t.dst = doc.title
        result.usage.update(usage)
        return result

    def _chat(
        self, system: str, doc: DocumentInput, grammar: str
    ) -> tuple[str, dict[str, Any]]:
        return self.runtime.chat(
            system,
            doc.as_message(),
            grammar=grammar,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
            repeat_penalty=self.repeat_penalty,
            # the extraction carries its usage home (``Extraction.usage``),
            # which the door charges; the runtime's own record would charge
            # a keyed server twice (quality review 2026-11-11, finding 19)
            record=False,
        )


def note_failure(
    con: sqlite3.Connection, doc_id: int, error: str, *, extractor: str
) -> None:
    """Remember that ``extractor`` could not read this document under the
    current ontology (``meta.extraction_error``), so the selection leaves
    it out until the ontology moves or a reading succeeds; the
    ``extraction-failed`` ailment lists them."""
    onto = ontology.current().for_domains(store.document_domains(con, doc_id))
    failed = {
        "extractor": extractor,
        "ontology_version": onto.version,
        "at": store.now(),
        "error": error[:500],
    }
    store.update_meta(con, doc_id, keys={"extraction_error": failed})


def current(step: str = "extract") -> Extractor:
    """The extractor for a step of ``prax.yaml`` (``extract``, or ``promote``
    for the expensive pass over flagged documents; ``PRAX_<STEP>`` overrides):
    Claude with the JSON schema, a stub, or a local or served model with the
    line format and grammar."""
    from prax import models

    spec = models.resolve(step)
    if spec is None:
        raise RuntimeError(
            f"extraction is off: steps.{step}.model / PRAX_{step.upper()} is none"
        )
    return for_spec(spec, step)


def for_spec(spec: Any, step: str = "extract") -> Extractor:
    """The extractor for the model ``spec`` with the step's settings
    (``max_triples``, ``effort``): what ``current`` builds for the step's
    own model, and ``prax bench`` for another."""
    from prax import models

    opts = models.settings(step)
    if spec.kind == "stub":
        return StubExtractor()
    if spec.kind == "claude":
        assert spec.model is not None
        return ClaudeExtractor(
            model=spec.model, effort=str(opts.get("effort") or spec.effort or "medium")
        )
    return LocalExtractor(
        models.runtime(spec), max_triples=int(opts.get("max_triples", MAX_TRIPLES))
    )


# ------------------------------------------------------------------ apply


def _placeholder(name: str) -> bool:
    """A name the model copied out of its own prompt instead of reading it
    from the text: "source name", "<name>", "unknown". The heal pass
    (`store.repair`) mends what older passes wrote; this keeps new ones
    from writing it at all."""
    plain = name.strip().lower()
    return plain in store.PLACEHOLDER_NAMES or not store.clean_name(name)


@dataclass
class ApplyReport:
    retired: int = 0  # the producer's earlier reading under another version
    linked: int = 0
    existing: int = 0
    queued: int = 0
    rejected: int = 0
    printed: int = 0  # words kept as the document printed them
    # what was dropped without a review item, by reason: how many and the
    # first of them (Utopia's extraction drops), kept on the stamp
    drops: dict[str, dict[str, Any]] = field(default_factory=dict)

    def drop(self, reason: str, example: str) -> None:
        """One more triple or item left out for ``reason``."""
        self.rejected += 1
        seen = self.drops.setdefault(reason, {"count": 0, "example": example[:160]})
        seen["count"] += 1


def _drop_reason(t: Triple) -> str | None:
    """Why a triple is left out without a review item, or None: an end
    without a name, a confidence that is none of ``CONFIDENCES``, a bare
    reference number ("[12]") for an end, or a placeholder name the model
    copied from its prompt."""
    if not t.src or not t.dst:
        return "an end without a name"
    if t.confidence not in CONFIDENCES:
        return "a confidence that is not one"
    if ontology.reference_name(t.src) or ontology.reference_name(t.dst):
        return "a reference number for a name"
    if _placeholder(t.src) or _placeholder(t.dst):
        return "a placeholder for a name"
    return None


def _place_of(
    text: str, text_hash: str | None, evidence: str
) -> tuple[int, int, str] | None:
    """Where a triple's quote stands in the text it was read from, with
    that text's hash; None when the quote is not in it (``quotes.place``)."""
    if not text_hash:
        return None
    at = quotes.place(text, evidence)
    return (at[0], at[1], text_hash) if at else None


def _one_self_type(
    con: sqlite3.Connection,
    doc_id: int,
    triples: list[Triple],
    onto: ontology.Ontology,
    *,
    settled: bool = False,
) -> None:
    """The document itself as one entity: every triple that names it by its
    title as a document type gets the same type and the title itself. A
    relation whose domain is ``document`` (``published_by``, ``needs``) had
    the model write ``document`` on that line and ``recipe`` on the
    others, and the recipe became two entities (doc 13559, 2026-10-06;
    ``store.link`` keys an entity by name and type). The type is the most
    frequent one more specific than ``document`` (ties to the one the
    graph already gives it, ``store.document_node``), else what
    ``document_node`` gives; when ``settled`` (a part of a reading in
    full), always what it gives. A name is the title when it differs from
    it only in case, spacing, punctuation or a file ending: a book read in
    27 parts was three nodes, "… (Bob Pilkington) .pdf" as a document,
    "… (Bob Pilkington).pdf" with no document, and a guide as a document
    and an article (the pilot of 2026-11-26)."""
    try:
        title, known = store.document_node(con, doc_id)
    except KeyError:
        return
    if known in ontology.SELF_KINDS:
        return
    key = _title_key(title)
    if not key:  # a title of punctuation names nothing to match
        return

    def own(name: str, etype: str) -> bool:
        return (
            _title_key(name) == key
            and etype in onto.entity_types
            and onto.is_a(etype, "document")
            and etype not in ontology.SELF_KINDS
        )

    counts: dict[str, int] = {}
    for t in triples:
        for name, etype in ((t.src, t.src_type), (t.dst, t.dst_type)):
            if own(name, etype) and etype != "document":
                counts[etype] = counts.get(etype, 0) + 1
    if counts and not settled:
        top = max(counts.values())
        best = [k for k, n in counts.items() if n == top]
        chosen = known if known in best else min(best)
    else:
        chosen = known
    if chosen not in onto.entity_types:
        return
    for t in triples:
        if own(t.src, t.src_type):
            t.src, t.src_type = title, chosen
        if own(t.dst, t.dst_type):
            t.dst, t.dst_type = title, chosen


# a file's ending a title may carry or not ("….pdf"), and what is not a
# letter or a digit: the key two spellings of one title share
_FILE_ENDING = re.compile(
    r"\.(?:pdf|epub|djvu|docx?|odt|html?|txt|md)\s*$", re.IGNORECASE
)
_NOT_WORD = re.compile(r"[\W_]+", re.UNICODE)


def _title_key(name: str) -> str:
    return _NOT_WORD.sub("", _FILE_ENDING.sub("", name.strip()).casefold())


def apply(
    con: sqlite3.Connection,
    doc_id: int,
    extraction: Extraction,
    *,
    extractor: str,
    run: str | None = None,
    prompt: int | None = None,
) -> ApplyReport:
    """Write an extraction: fitting triples become edges (once), misfits go
    to the review queue, the document gets ``meta.summary`` and the
    ``meta.extraction`` stamp. The ontology is the document's own subset
    (its domains), and the stamp carries that subset's version.

    ``prompt`` is the version of the instructions the model was given
    (``PROMPT_VERSION`` where the worker built them): an edge's producer
    names it after the model (``store.prompted``), and the stamp keeps it.
    A re-reading supersedes the model's earlier one under any prompt."""
    onto = ontology.current().for_domains(store.document_domains(con, doc_id))
    report = ApplyReport()
    # the same producer read this document before under another subset
    # or module version: that reading is superseded by this one
    report.retired = store.retire_reading(
        con, doc_id, producer=extractor, except_version=onto.version
    )
    stale = store.get_meta(con, doc_id).get("extraction_stale")
    whole = False  # the producer's whole earlier reading retired
    if stale and (stale.get("extractor") == extractor or stale.get("requested")):
        # the text this producer read has been replaced since (a parser
        # that reads the mathematics, OCR over a scan), or a person asked
        # for the document to be read again: this producer's whole
        # earlier reading of the document goes, whatever version it was
        # under, and this one is written afresh — history kept (invariant 8)
        report.retired += store.retire_reading(
            con, doc_id, producer=extractor, except_version=""
        )
        whole = True
    _write(
        con,
        doc_id,
        extraction,
        onto,
        report,
        extractor=extractor,
        run=run,
        prompt=prompt,
    )
    stamp = {
        "extractor": extractor,
        "ontology_version": onto.version,
        **({"prompt": prompt} if prompt is not None else {}),
        "run": run,
        "at": store.now(),
        "linked": report.linked,
        "existing": report.existing,
        "queued": report.queued,
        "rejected": report.rejected,
        **({"drops": report.drops} if report.drops else {}),
        **extraction.usage,
    }

    def took(meta: store.DocumentMeta) -> None:
        meta.pop("extraction_error", None)  # a reading that worked
        stale_now = meta.get("extraction_stale") or {}
        if stale_now.get("extractor") == extractor or stale_now.get("requested"):
            meta.pop("extraction_stale")
        if extraction.summary:
            store.keep_summary(meta, extraction.summary)
        if meta.get("extraction"):  # every model that has read the document
            meta.setdefault("extraction_history", []).append(meta["extraction"])
        meta["extraction"] = stamp
        held = meta.get("parts")
        if held and (whole or report.retired):
            # the parts were read into the reading just retired: read again
            held.pop("plan", None)
            held.pop("done", None)

    store.update_meta(con, doc_id, took)
    _settle(con, doc_id, onto, report, run=run, extractor=extractor)
    return report


def apply_part(
    con: sqlite3.Connection,
    doc_id: int,
    part: int,
    extraction: Extraction,
    *,
    plan: dict[str, Any],
    extractor: str,
    run: str | None = None,
    prompt: int | None = None,
) -> ApplyReport | None:
    """Write the extraction of one part of a document read in full
    (``prax.graph.parts``): its triples as ``apply`` writes them, the
    summary and the ``meta.extraction`` stamp left as they are, and the
    part marked done in ``meta.parts``. ``plan`` is the plan the part was
    handed out under (its text hash and version); a result for a plan
    that is no longer the document's is not written (None), and one for
    a part the plan does not have is refused."""
    meta = store.get_meta(con, doc_id)
    held = (meta.get("parts") or {}).get("plan") or {}
    keys = ("text_hash", "version")
    if not held or any(held.get(k) != plan.get(k) for k in keys):
        return None
    if not 0 <= part < len(held.get("parts") or []):
        raise ValueError(
            f"part {part} of document {doc_id}: its plan has"
            f" {len(held.get('parts') or [])} parts"
        )
    onto = ontology.current().for_domains(store.document_domains(con, doc_id))
    if onto.version != held.get("version"):
        return None
    report = ApplyReport()
    _write(
        con,
        doc_id,
        extraction,
        onto,
        report,
        extractor=extractor,
        run=run,
        prompt=prompt,
        settled=True,
    )
    _settle(con, doc_id, onto, report, run=run, extractor=extractor)
    store.part_done(
        con,
        doc_id,
        part,
        counts={
            "linked": report.linked,
            "existing": report.existing,
            "queued": report.queued,
            "input_tokens": int(extraction.usage.get("input_tokens") or 0),
            "output_tokens": int(extraction.usage.get("output_tokens") or 0),
        },
        run=run,
        extractor=store.prompted(extractor, prompt),
    )
    return report


def _write(
    con: sqlite3.Connection,
    doc_id: int,
    extraction: Extraction,
    onto: ontology.Ontology,
    report: ApplyReport,
    *,
    extractor: str,
    run: str | None,
    prompt: int | None,
    settled: bool = False,
) -> None:
    """The triples of one reading into the graph: the fitting ones as
    edges (once for this reader and document), the misfits and the
    unmapped into the review queue, counted in ``report``. ``settled``:
    a part of a reading in full, whose document's own type is the one
    its node has, not the one this reading names it by most, and whose
    triples its model was unsure of go to the review queue."""
    cues = ontology.evidence_cues()
    page_titles = store.page_titles(con)
    # where each quote stands in the text it was read from (migration 48)
    read = store.get_document(con, doc_id)
    text, text_hash = (read["text"], read["text_hash"]) if read else ("", None)
    lang = store.get_meta(con, doc_id).get("lang")
    _one_self_type(con, doc_id, extraction.triples, onto, settled=settled)
    for t in extraction.triples:
        edge = store.Edge(t.src, t.src_type, t.rel, t.dst, t.dst_type)
        # page and project entities exist only as pages in the store; a
        # model that names one from paper text (a research consortium, a
        # web page) parks the triple for a person (rationale R15)
        stray = [
            n
            for n, ty in ((t.src, t.src_type), (t.dst, t.dst_type))
            if ty in ontology.SELF_KINDS and n not in page_titles
        ]
        if stray:
            store.queue_review(
                con,
                src=t.src,
                src_type=t.src_type,
                rel=t.rel,
                dst=t.dst,
                dst_type=t.dst_type,
                reason=f"{stray[0]!r} is not a page in the store",
                source_doc=doc_id,
                evidence=t.evidence,
            )
            report.queued += 1
            continue
        why = _drop_reason(t)
        if why is not None:
            report.drop(why, f"{t.src} {t.rel} {t.dst}")
            continue
        # a quote that cannot carry the fact: the model's own note (a quote
        # its text holds is not one), a contents line or a negation behind a
        # relation that asserts something (AV, measured 2026-11-17); a part's
        # triple its model was unsure of (44% of them wrong in the pilot,
        # `_PART_CONFIDENCE`), but for a citation its quote names. Asked
        # before the types: a type refusal goes to the typing rules and the
        # replay, which link it without reading the quote (review of
        # 2026-12-05, G1), so a doubted quote's reason opens with REASON
        # and names the type refusal after it
        place = _place_of(text, text_hash, t.evidence)
        doubts = evidence.doubts(
            t.evidence,
            t.src,
            t.rel,
            t.dst,
            cues,
            in_text=place is not None,
            unsure=settled and t.confidence == "AMBIGUOUS",
        )
        refused = None
        try:
            onto.check_edge(t.src_type, t.rel, t.dst_type)
            onto.check_names(t.src, t.src_type, t.rel, t.dst, t.dst_type)
        except ValueError as exc:
            refused = str(exc)
        if doubts or refused:
            reason = f"{evidence.REASON}: {', '.join(doubts)}" if doubts else ""
            store.queue_review(
                con,
                src=t.src,
                src_type=t.src_type,
                rel=t.rel,
                dst=t.dst,
                dst_type=t.dst_type,
                reason="; ".join(r for r in (reason, refused) if r),
                source_doc=doc_id,
                evidence=t.evidence,
            )
            report.queued += 1
            continue
        # this reader's reading of this document holds it already (a
        # triple said twice); another document's is its own evidence
        if store.find_edges(con, edge, source_doc=doc_id, producer=extractor):
            report.existing += 1
        else:
            try:
                store.link(
                    con,
                    edge,
                    confidence=t.confidence,
                    source_doc=doc_id,
                    ontology_version=onto.version,
                    evidence=t.evidence or None,
                    producer=store.prompted(extractor, prompt),
                    run=run,
                    world_from=checked_date(t.world_from, t.evidence),
                    world_to=checked_date(t.world_to, t.evidence, end=True),
                    place=place,
                )
            except store.SelfLoop:
                report.drop("an edge to itself", f"{t.src} {t.rel} {t.dst}")
                continue
            report.linked += 1
        # the word the document printed, kept whether or not the edge was
        # new: the label is about the thing, not about this fact
        for name, etype, said in (
            (t.src, t.src_type, t.src_as),
            (t.dst, t.dst_type, t.dst_as),
        ):
            if said:
                report.printed += store.keep_printed(
                    con,
                    name,
                    etype,
                    said,
                    lang=lang,
                    source_doc=doc_id,
                    producer=extractor,
                    run=run,
                )
    for u in extraction.unmapped:
        why = noise_reason(u)
        if why is not None:
            report.drop(
                why, f"{u.get('src', '')} {u.get('rel', '')} {u.get('dst', '')}"
            )
            continue
        store.queue_review(
            con,
            src=str(u.get("src", "")),
            src_type=None,
            rel=str(u.get("rel", "")),
            dst=str(u.get("dst", "")),
            dst_type=None,
            reason="unmapped: " + str(u.get("reason", "")),
            source_doc=doc_id,
        )
        report.queued += 1


def _settle(
    con: sqlite3.Connection,
    doc_id: int,
    onto: ontology.Ontology,
    report: ApplyReport,
    *,
    run: str | None,
    extractor: str,
) -> None:
    if report.queued:
        # the rules never invent; what they can settle from the names and
        # the document's title need not wait in the queue for a pass
        from prax.graph import review

        rules = review.apply_typing_rules(
            con, onto=onto, source_doc=doc_id, run=f"typing-after-{run or extractor}"
        )
        report.queued -= rules.linked + rules.existing + rules.dropped
        report.linked += rules.linked
