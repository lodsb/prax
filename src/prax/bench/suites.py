"""One suite per step a model could serve, each asking the model what the
step asks and scoring the answer against a reference that does not come
from the model under test.

====== ==================================== ====================================
suite  reference                            primary score
====== ==================================== ====================================
dates  the record's date (Zotero)           year right
titles the record's title (Zotero)          title right (its words, in order)
extract one reader's live edges on the      edges in common with them
       documents it read (Sonnet's)
ask    a question set (``questions-*.yaml``) a cited passage of the expected
                                            document matches
vision figures of open documents            none: the readings side by side,
                                            for a person to grade
schem- figures an earlier reading named a   designators and values named; the
atics  resistor in (circuits)               readings side by side, for a person
====== ==================================== ====================================

``bench.facts`` has the suites of what a model does with the library's text
(reads, quote, again), ``bench.background`` those of the steps that run in
the background.

The documents are drawn with a fixed seed, the same for every model, and
never a personal one (``store.recorded_documents``, ``pictured_figures``);
a set file names its own. Each suite counts the replies off the step's
format apart from wrong answers, since a format miss is mended by a grammar
or a prompt and a wrong answer is not. A suite whose set is missing is
skipped and says so (the sets of the owner's library are not in the
repository). ``bench.aside`` keeps documents and questions to confirm a
choice with.
"""

from __future__ import annotations

import logging
import random
import re
import sqlite3
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import yaml

from prax import models, store
from prax.bench import aside, card

log = logging.getLogger(__name__)

TEXT_CHARS = 20_000  # what a first-page reading is given at most


@dataclass
class Options:
    sample: int = 120  # documents for dates and titles
    figures: int = 15  # figures for vision
    schematics: int = 20  # figures for schematics
    seed: int = 3
    sets: Path = Path("tests/eval")  # the set files (extract.yaml, questions-*.yaml)
    ask_sets: tuple[str, ...] = ("questions-relations.yaml",)
    questions: int = 120  # of facts.yaml, for reads and quote (``bench.facts``)
    again: int = 40  # of facts.yaml, those the first search misses
    absent: int = 120  # of facts.yaml, asked with their document hidden
    marker: str | None = None  # the model that marks answers; none of those measured
    repeat: int = 1  # how often each model runs each suite (``stats``)
    confirm: str = ""  # what the questions kept aside are used for (``aside``)
    jobs: int | None = None  # items a background job, else ``background.SIZES``


@dataclass
class Pending:
    """An answer that waits for the marker, and where its mark goes."""

    item: dict[str, Any]
    key: str
    question: str
    expected: str
    source: str
    answer: str


@dataclass
class Judged:
    """An answer that waits for the judge (``bench.judging``): what it is to
    be shown, by name, and the item its verdict goes to."""

    item: dict[str, Any]
    parts: dict[str, Any]


@dataclass
class Score:
    suite: str
    model: str
    n: int  # items asked
    primary: str  # the metric that decides between two models
    of: str = ""  # the metric the primary is a share of (else the items)
    metrics: dict[str, float] = field(default_factory=dict)
    seconds: float = 0.0
    off_format: int = 0  # replies off the step's format
    items: list[dict[str, Any]] = field(default_factory=list)  # ids, never titles
    note: str = ""
    run: int = 0  # which of ``Options.repeat``
    # answers to mark once every model has answered; never written to a file
    pending: list[Pending] = field(default_factory=list)
    judged: list[Judged] = field(default_factory=list)
    controls: list[dict[str, Any]] = field(default_factory=list)  # for the judge

    @property
    def waiting(self) -> int:
        return len(self.pending) + len(self.judged)

    @property
    def value(self) -> float:
        return float(self.metrics.get(self.primary, 0.0))

    @property
    def out_of(self) -> float:
        return float(self.metrics.get(self.of, 0.0)) if self.of else float(self.n)


class Skipped(Exception):
    """The suite cannot run here (its set is missing): the reason."""


def drawn(rows: list[Any], n: int, seed: int) -> list[Any]:
    rows = list(rows)
    random.Random(seed).shuffle(rows)
    return rows[:n]


def _recorded(
    con: sqlite3.Connection, o: Options, suite: str, seed: int
) -> list[dict[str, Any]]:
    """The documents ``dates`` and ``titles`` ask: ``sample`` of them, none
    that is kept aside; to confirm a choice, all of those."""
    rows = store.recorded_documents(con)
    if o.confirm:
        kept = set(aside.listed(o.sets, suite))
        if not kept:
            raise Skipped(f"{o.sets} lists no documents for {suite}")
        return [r for r in rows if r["id"] in kept]
    # left out after the draw, so that the others stay the same documents
    away = aside.left_out(o.sets, suite)
    order = drawn(rows, len(rows), seed)
    return [r for r in order if r["id"] not in away][: o.sample]


def _text(con: sqlite3.Connection, doc_id: int) -> str:
    doc = store.get_document(con, doc_id, max_chars=TEXT_CHARS)
    return str(doc["text"] or "") if doc else ""


# --------------------------------------------------------------- dates


def dates(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    from prax.writing import dates as reading

    runtime = models.runtime(spec)
    s = Score("dates", spec.name, 0, "year right")
    m = {"answered": 0, "year right": 0, "month right": 0, "months compared": 0}
    for row in _recorded(con, o, "dates", o.seed):
        text = _text(con, row["id"])
        if not text.strip():
            continue
        s.n += 1
        (raw, _usage), seconds = card.patient(
            spec, partial(reading.ask_date, runtime, text, row["title"] or "")
        )
        s.seconds += seconds
        got = reading.checked(raw, text)
        gold = str(row["published"] or "")
        if reading.off_format(raw):
            s.off_format += 1
        item: dict[str, Any] = {"doc": row["id"], "gold": gold, "s": round(seconds, 2)}
        if got is not None:
            m["answered"] += 1
            item["date"] = got.date
            if got.date[:4] == gold[:4]:
                m["year right"] += 1
                if len(got.date) >= 7 and len(gold) >= 7:
                    m["months compared"] += 1
                    m["month right"] += got.date[:7] == gold[:7]
        s.items.append(item)
    s.metrics = {k: float(v) for k, v in m.items()}
    return s


# -------------------------------------------------------------- titles

_WORD = re.compile(r"\w+", re.UNICODE)


def same_title(got: str, gold: str) -> bool:
    """The record's title and the model's agree: the shorter one's words,
    case aside, are the start of the longer one's, or nine in ten of the
    record's words are there (a subtitle left out or added, a colon read as
    a dash)."""
    a = [w.casefold() for w in _WORD.findall(got)]
    b = [w.casefold() for w in _WORD.findall(gold)]
    if not a or not b:
        return False
    n = min(len(a), len(b))
    if n >= 3 and a[:n] == b[:n]:
        return True
    return len(set(a) & set(b)) >= 0.9 * len(set(b))


def titles(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    from prax.writing import titles as reading

    runtime = models.runtime(spec)
    s = Score("titles", spec.name, 0, "title right")
    m = {"answered": 0, "title right": 0}
    for row in _recorded(con, o, "titles", o.seed + 1):
        gold = str(row["title"] or "")
        text = _text(con, row["id"])
        if not text.strip() or not reading.acceptable(gold, filename=None):
            continue
        s.n += 1
        heading = reading.first_heading(text)
        guess, seconds = card.patient(
            spec,
            partial(reading.guess_title, runtime, text, filename=None, heading=heading),
        )
        s.seconds += seconds
        item: dict[str, Any] = {"doc": row["id"], "s": round(seconds, 2)}
        if guess is None:
            s.off_format += 1  # nothing usable came back
        else:
            m["answered"] += 1
            item["right"] = same_title(guess.title, gold)
            m["title right"] += item["right"]
        s.items.append(item)
    s.metrics = {k: float(v) for k, v in m.items()}
    return s


# ------------------------------------------------------------- extract


def set_file(o: Options, name: str) -> Any:
    path = o.sets / name
    if not path.is_file():
        raise Skipped(f"no {path}")
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def extract(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    """``extract.yaml``: ``reference``, the producer whose live edges an
    extraction is compared with (the beginning of its name:
    ``claude-sonnet``), and ``documents``, the ids, or ``sample``, how many
    of the documents it read to draw. One reader's edges, never the live
    edges as a whole: those are mostly a local model's, and a model met its
    own earlier extraction there (2026-12-08: the 27B 69 against 51)."""
    from prax.graph import extraction

    conf = set_file(o, "extract.yaml")
    reference = str(conf.get("reference") or "")
    if not reference:
        raise Skipped("extract.yaml names no reference producer")
    listed = [int(i) for i in (conf.get("documents") or [])]
    # a listed document is taken only where it is open and the reference
    # read it: the set is a person's, and a paid model may be asked
    ids = store.documents_read_by(con, reference, among=listed) if listed else []
    if listed and len(ids) < len(listed):
        log.info(
            "extract.yaml: %d listed documents left out (personal, retired"
            " or not read by %s)",
            len(listed) - len(ids),
            reference,
        )
    if not listed:
        read = store.documents_read_by(con, reference)
        away = aside.left_out(o.sets, "extract")
        order = drawn(read, len(read), o.seed)
        ids = [i for i in order if i not in away][: int(conf.get("sample") or 12)]
    if not ids:
        raise Skipped(f"no open document has live edges of {reference}")
    ext = extraction.for_spec(spec)
    s = Score("extract", spec.name, 0, "in common", of="reference", note=reference)
    m = {"triples": 0, "valid": 0, "reference": 0, "in common": 0}
    misses = dict(models.FORMAT)
    for doc_id in ids:
        doc = extraction.build_input(con, doc_id)
        onto = doc.ontology()
        result, seconds = card.patient(spec, partial(ext.extract, doc))
        s.seconds += seconds
        s.n += 1
        valid = 0
        for t in result.triples:
            try:
                onto.check_edge(t.src_type, t.rel, t.dst_type)
                valid += 1
            except ValueError:
                pass
        ref = store.stated_by_document(con, doc_id, producer=reference)
        said = {(t.rel, t.dst.lower()) for t in result.triples}
        common = sum(any((rel, n) in said for n in names) for rel, names in ref)
        m["triples"] += len(result.triples)
        m["valid"] += valid
        m["reference"] += len(ref)
        m["in common"] += common
        s.items.append(
            {"doc": doc_id, "triples": len(result.triples), "valid": valid,
             "reference": len(ref), "in common": common, "s": round(seconds, 2)}
        )  # fmt: skip
    # a server that ignores the grammar counts its misses (models.FORMAT)
    s.off_format = models.FORMAT["missed"] - misses["missed"]
    s.metrics = {k: float(v) for k, v in m.items()}
    return s


# ----------------------------------------------------------------- ask


def score_answer(q: dict[str, Any], result: dict[str, Any]) -> dict[str, bool]:
    """``eval_ask.py``'s scores of one answer: the expected document among
    the passages (``sources``), cited (``cited``), and a cited passage of it
    matching the question's ``expect`` (``match``)."""
    want = q["expect_doc"] if isinstance(q["expect_doc"], list) else [q["expect_doc"]]
    expect = re.compile(q.get("expect") or ".", re.IGNORECASE)
    passages = result.get("passages") or []
    cited_n = {c["n"] for c in result.get("citations") or []}
    cited = [p for p in passages if p["n"] in cited_n]
    return {
        "sources": any(p["doc_id"] in want for p in passages),
        "cited": any(p["doc_id"] in want for p in cited),
        "match": any(
            p["doc_id"] in want and expect.search(p.get("text") or "") for p in cited
        ),
    }


def ask(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    """The host's ask with this model answering, at the host's steps
    (``steps.ask.steps``), over each set of ``Options.ask_sets``."""
    from prax.answering import ask as asking

    questions: list[tuple[str, int, dict[str, Any]]] = []
    for name in o.ask_sets:
        rows = set_file(o, name).get("questions") or []
        questions += [(name, i, q) for i, q in enumerate(rows)]
    if not questions:
        raise Skipped("the question sets hold no questions")
    answerer = asking.answerer_named(spec.name)
    steps = asking.default_steps()
    s = Score("ask", spec.name, 0, "match", note=f"{steps} steps")
    m = {"sources": 0, "cited": 0, "match": 0, "failed": 0}
    for name, i, q in questions:
        s.n += 1
        try:
            result, seconds = card.patient(
                spec,
                partial(asking.ask, con, q["q"], answerer=answerer, steps=steps),
            )
        except Exception as exc:  # noqa: BLE001 - one question's failure, counted
            m["failed"] += 1
            s.items.append({"set": name, "q": i, "error": str(exc)[:200]})
            continue
        s.seconds += seconds
        got = score_answer(q, result)
        for k, v in got.items():
            m[k] += v
        cites = len(result.get("citations") or [])
        s.items.append(
            {"set": name, "q": i, **got, "cites": cites, "s": round(seconds, 2)}
        )
    s.metrics = {k: float(v) for k, v in m.items()}
    return s


# -------------------------------------------------------------- vision


def vision(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    """Each figure read with the vision step's prompt. What a reading is
    worth only a person can say against the picture: the readings go to
    the report, the score counts the ones that came back."""
    return _figures(con, spec, o, "vision", "", o.figures)


# a part's designator (R12, C3, Q1, U4A, VR2) and a component value with its
# unit or multiplier (100k, 4.7uF, 10 µF, 47 Ω, 2N3904 is a designator-free
# part number and not counted)
DESIGNATOR = re.compile(r"\b(?:R|C|L|Q|D|U|IC|VR|RV|T|J|SW|K|TR)\d{1,3}[A-Z]?\b")
VALUE = re.compile(
    r"\b\d+(?:[.,]\d+)?\s?(?:[kKMRmunpµ](?:\d+)?\s?(?:Ω|ohms?|F|H)?|Ω|ohms?|[uµnp]F|mH|V)(?![A-Za-z])"
)


def parts_named(text: str) -> tuple[set[str], set[str]]:
    """The designators and the component values a reading names, each once
    (``4.7 uF`` and ``4.7uF`` are one value)."""
    designators = {m.group(0) for m in DESIGNATOR.finditer(text)}
    values = {
        re.sub(r"\s+", "", m.group(0)).replace("µ", "u").replace(",", ".")
        for m in VALUE.finditer(text)
    }
    return designators, values


def schematics(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    """The vision step on circuit schematics: figures an earlier reading
    named a resistor in, read again with the vision prompt. ("schematic"
    draws block diagrams, network architectures and mechanical drawings,
    2026-12-09: 3 parts named in 20 figures by the best model.) The score counts the
    part designators and values a reading names (``parts_named``); whether
    they are the ones printed only a person can say, so the readings go to
    the report beside each other, as vision's do."""
    return _figures(con, spec, o, "schematics", "resistor", o.schematics)


def _figures(
    con: sqlite3.Connection,
    spec: models.ModelSpec,
    o: Options,
    suite: str,
    about: str,
    n: int,
) -> Score:
    from prax.parsers import figures
    from prax.parsers import vision as seeing

    count = suite == "schematics"
    s = Score(suite, spec.name, 0, "parts named" if count else "answered",
              note="graded by a person")  # fmt: skip
    m = {"answered": 0, "characters": 0}
    if count:
        m.update({"parts named": 0, "designators": 0, "values": 0})
    for doc_id, ref in drawn(store.pictured_figures(con, about), n, o.seed):
        info = store.original_info(con, doc_id)
        found = store.figure_blob(ref)
        if found is None and info is not None and info["path"].exists():
            found = figures.find(info["path"].read_bytes(), ref)
        if found is None:
            continue
        s.n += 1
        item: dict[str, Any] = {"doc": doc_id, "figure": ref}
        try:
            (text, _who), seconds = card.patient(
                spec,
                partial(
                    seeing.read, found[0], seeing.PROMPT, spec=spec, max_tokens=3000
                ),
            )
        except Exception as exc:  # noqa: BLE001 - one figure's failure, counted
            item["error"] = str(exc)[:200]
            s.off_format += 1
        else:
            s.seconds += seconds
            m["answered"] += bool(text.strip())
            m["characters"] += len(text)
            item["reading"] = text
            if count:
                designators, values = parts_named(text)
                item["designators"] = sorted(designators)
                item["values"] = sorted(values)
                m["designators"] += len(designators)
                m["values"] += len(values)
                m["parts named"] += len(designators) + len(values)
        s.items.append(item)
    s.metrics = {k: float(v) for k, v in m.items()}
    return s


# the suites by name, and the step each measures a model for (with those of
# ``bench.facts``: ``run.SUITES``)
SUITES = {
    "dates": (dates, "dates"),
    "titles": (titles, "titles"),
    "extract": (extract, "extract"),
    "ask": (ask, "ask"),
    "vision": (vision, "vision"),
    "schematics": (schematics, "vision"),
}
