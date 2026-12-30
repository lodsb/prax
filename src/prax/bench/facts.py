"""What a model does with the library's text: the suites over ``facts.yaml``,
questions of one passage each with the answer that passage gives.

====== ============================================ ==========================
suite  asks                                         primary score
====== ============================================ ==========================
reads  each question three times: with nothing,     right with what the search
       with what the search finds, with the         found, as a marker reads it
       passage it was made from
quote  the ask's prompt, and a last line with the   the quote stands in the
       words that state the answer                  passage it was shown
again  the ask with the host's steps, on questions  the document is among the
       whose document the first search misses       passages in the end
absent the ask with the host's steps, the           it says that nothing answers
       question's document hidden from every read   the question
====== ============================================ ==========================

``facts.yaml`` lists ``questions``, each with ``q``, ``answer``, ``source``
(the passage's text, since a chunk's id lasts only until the next rechunk)
and ``doc`` (its document; without one, ``again`` cannot use the question). A
question whose document is personal or gone is left out.

``reads`` needs a marker (``Options.marker``): a model that is none of those
measured, asked once they all have answered, so the card changes hands once.
It says ``right`` (the expected answer, or another the passage supports),
``none`` (no answer) or ``other``. ``other`` is not "wrong": an answer can
rest on another passage than the one the question was made from. The owner of
the library this was written on agreed with a local 27B's "right" in 15 of 15
answers and with its "wrong" in none of the 5 they decided (2026-12-26). So
two models are compared by ``right``, and ``other`` is shown beside it.

``absent`` is a library that does not hold the answer. Its answers go to the
judge (``bench.judging``), with a control. The library answers a question after
all where an answer is the expected one, or another that the passages it cites
state; such a question is left out for that model. ``other`` is what remains:
an answer that neither says so nor stands in what it cites.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, replace
from functools import partial
from typing import Any

from prax import models, store
from prax.answering import ask as asking
from prax.bench import card
from prax.bench.suites import Judged, Options, Pending, Score, Skipped, drawn, set_file

SET = "facts.yaml"
CONDITIONS = ("nothing", "found", "source")

NOTHING = """\
You answer a question with one short answer: a name, a number, a phrase, or for how \
and why one sentence. No explanation. If you do not know the answer, reply: don't \
know"""

QUOTE = """

End with one more line, which does not count as part of the answer:
Quote [n]: the words of passage n that state your answer, copied exactly from it, one \
sentence or part of one.
When the passages do not answer the question, leave this line out."""

MARK = """\
You mark an answer to a question. You are given the passage the question was made \
from, the expected answer and the given answer.
right: the given answer states the expected answer, in any words, units or length, or \
another answer that the passage supports as well. More detail around it does no harm.
wrong: the given answer states something else as its answer, or contradicts the passage.
none: the given answer says that the question cannot be answered from its material, or \
does not answer it.
Reply with one word: right, wrong or none."""
MARK_CHARS = 2500  # of an answer, what the marker reads
CITED_CHARS = 12_000  # of the passages an answer cites, what the judge reads

_VERDICT = re.compile(r"right|wrong|none")
_QUOTE_LINE = re.compile(
    r"\n?\s*[*_>\s]*quote\b[^:\n]*:[*_]*\s*(.+?)\s*$", re.IGNORECASE | re.DOTALL
)
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
QUOTE_WORDS = 3  # a shorter piece of a quote says nothing about its place


@dataclass
class Fact:
    n: int  # its place in the set
    q: str
    answer: str
    source: str
    doc: int | None
    title: str


def facts(con: sqlite3.Connection, o: Options) -> list[Fact]:
    """The set's questions in the seed's order, those of open documents."""
    out = []
    for i, row in enumerate(set_file(o, SET).get("questions") or []):
        doc = row.get("doc")
        # the bench reads as a viewer without personal documents (``run``)
        found = store.get_document(con, int(doc), max_chars=1) if doc else None
        if doc and found is None:
            continue
        title = str(found["title"] or "") if found else ""
        out.append(
            Fact(i, row["q"], str(row["answer"]), row["source"], doc or None, title)
        )
    if not out:
        raise Skipped(f"{SET} holds no question of an open document")
    return drawn(out, len(out), o.seed)


def _answerer(spec: models.ModelSpec) -> asking.Answerer:
    answerer = asking.answerer_named(spec.name)
    if answerer is None:
        raise Skipped(f"{spec.name} answers no question")
    return answerer


# --------------------------------------------------------------- reads


def reads(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    if not o.marker:
        raise Skipped("it needs a marker: --marker MODEL, one that is not measured")
    asked = facts(con, o)[: o.questions]
    answerer = _answerer(spec)
    s = Score("reads", spec.name, len(asked), "found: right", note=f"by {o.marker}")
    s.metrics = {
        f"{c}: {v}": 0.0 for c in CONDITIONS for v in ("right", "none", "other")
    }
    s.metrics["failed"] = 0.0
    for f in asked:
        item: dict[str, Any] = {"q": f.n, "doc": f.doc}
        s.items.append(item)
        for c in CONDITIONS:
            try:
                text, seconds = card.patient(
                    spec, partial(_reply, con, answerer, spec, f, c)
                )
            except Exception as exc:  # noqa: BLE001 - one answer's failure, counted
                s.metrics["failed"] += 1
                item[c] = f"failed: {str(exc)[:200]}"
                continue
            s.seconds += seconds
            if c == "found":
                item["s"] = round(seconds, 2)
            s.pending.append(Pending(item, c, f.q, f.answer, f.source, text))
    return s


def _reply(
    con: sqlite3.Connection,
    answerer: asking.Answerer,
    spec: models.ModelSpec,
    f: Fact,
    condition: str,
) -> str:
    if condition == "nothing":
        user = f"Question: {f.q}"
        got = models.runtime(spec).chat(NOTHING, user, max_tokens=asking.ANSWER_TOKENS)
        return str(got[0])
    if condition == "found":
        bundle = asking.gather(con, f.q)
    else:
        passage = asking.Passage(
            n=1, doc_id=f.doc or 0, chunk_id=None, title=f.title, heading=[],
            page=None, kind="text", text=f.source,
        )  # fmt: skip
        bundle = asking.Bundle(question=f.q, passages=[passage])
    return answerer.answer(bundle)[0]


def mark(scores: list[Score], marker: models.ModelSpec) -> None:
    """Every answer that waits for a mark, marked: into its item and the
    score's metrics. A reply without a verdict counts as failed."""
    runtime = models.runtime(marker)
    for s in scores:
        while s.pending:
            p = s.pending[0]
            verdict = "none"
            if p.answer.strip():
                user = (
                    f"Passage:\n{p.source}\n\nQuestion: {p.question}\n"
                    f"Expected answer: {p.expected}\n"
                    f"Given answer: {p.answer[:MARK_CHARS]}"
                )
                (reply, _), _ = card.patient(
                    marker, partial(runtime.chat, MARK, user, max_tokens=8)
                )
                m = _VERDICT.search(reply.lower())
                verdict = m.group(0) if m else "unread"
            if verdict == "unread":
                s.metrics["failed"] += 1
            else:
                verdict = "other" if verdict == "wrong" else verdict
                s.metrics[f"{p.key}: {verdict}"] += 1
            p.item[p.key] = verdict
            s.pending.pop(0)  # what is left is what still waits


# --------------------------------------------------------------- quote


class _Quoting(asking.Bundle):
    @property
    def system(self) -> str:
        return super().system + QUOTE


def plain(text: str) -> str:
    """Its words alone, lower case, a space between them."""
    return re.sub(r"[\W_]+", " ", text.lower()).strip()


def _numbers(text: str) -> set[str]:
    """The numbers of a text, its citations ([3]) left out."""
    plain = re.sub(r"\[\d+(?:\s*,\s*\d+)*\]", "", text)
    return {m.replace(",", "").rstrip(".") for m in _NUMBER.findall(plain)}


def checked(reply: str, passages: list[str], question: str) -> str:
    """What a quoting answer's last line is worth: ``no quote``, ``short``
    (a piece of under ``QUOTE_WORDS`` words), ``not there`` (its words stand
    in no passage; ``...`` may leave some out), ``number`` (the answer has a
    number neither the passages nor the question have) or ``stands``."""
    m = _QUOTE_LINE.search(reply)
    if m is None:
        return "no quote"
    pieces = [p for p in map(plain, re.split(r"\.\.\.+|…", m.group(1))) if p]
    if not pieces or min(len(p.split()) for p in pieces) < QUOTE_WORDS:
        return "short"
    texts = [f" {plain(t)} " for t in passages]
    if not any(all(f" {p} " in t for p in pieces) for t in texts):
        return "not there"
    if _numbers(reply[: m.start()]) - _numbers(" ".join([question, *passages])):
        return "number"
    return "stands"


def quote(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    """Whether the words a model gives for its answer are the library's.
    It says nothing of the answer being right (``reads`` does)."""
    asked = facts(con, o)[: o.questions]
    answerer = _answerer(spec)
    s = Score("quote", spec.name, len(asked), "stands")
    kinds = ("stands", "no quote", "short", "not there", "number", "failed")
    s.metrics = dict.fromkeys(kinds, 0.0)
    for f in asked:
        found = asking.gather(con, f.q)
        bundle = _Quoting(**{k: getattr(found, k) for k in found.__dataclass_fields__})
        item: dict[str, Any] = {"q": f.n, "doc": f.doc}
        try:
            (reply, _), seconds = card.patient(spec, partial(answerer.answer, bundle))
        except Exception as exc:  # noqa: BLE001 - one answer's failure, counted
            got = "failed"
            item["error"] = str(exc)[:200]
        else:
            s.seconds += seconds
            item["s"] = round(seconds, 2)
            # what it was shown of a passage: its title and place count too
            got = checked(
                reply, [f"{p.label()} {p.text}" for p in bundle.passages], f.q
            )
        s.metrics[got] += 1
        item["quote"] = got
        s.items.append(item)
    s.off_format = int(s.metrics["no quote"] + s.metrics["short"])
    return s


# --------------------------------------------------------------- again


def again(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    """Whether a model looks again when the first search has missed: the
    first ``Options.again`` questions whose document is not among the
    passages an ask starts from."""
    steps = asking.default_steps()
    if not steps:
        raise Skipped("the host's ask takes no steps (steps.ask.steps: 0)")
    missed: list[Fact] = []
    for f in facts(con, o):
        if len(missed) >= o.again:
            break
        if f.doc and f.doc not in {p.doc_id for p in asking.gather(con, f.q).passages}:
            missed.append(f)
    if not missed:
        raise Skipped(f"the first search misses no document of {SET}")
    answerer = _answerer(spec)
    s = Score("again", spec.name, len(missed), "document found", note=f"{steps} steps")
    s.metrics = dict.fromkeys(
        ("document found", "searched again", "steps", "failed"), 0.0
    )
    for f in missed:
        item: dict[str, Any] = {"q": f.n, "doc": f.doc}
        s.items.append(item)
        try:
            # the search's own order: every model starts from the same miss
            result, seconds = card.patient(
                spec,
                partial(
                    asking.ask, con, f.q, answerer=answerer, steps=steps, choose=False
                ),
            )
        except Exception as exc:  # noqa: BLE001 - one question's failure, counted
            s.metrics["failed"] += 1
            item["error"] = str(exc)[:200]
            continue
        s.seconds += seconds
        moves = [t["action"] for t in result["trail"] if t["n"] > 0]
        item["found"] = f.doc in {p["doc_id"] for p in result["passages"]}
        item["moves"] = moves
        item["s"] = round(seconds, 2)
        s.metrics["document found"] += item["found"]
        s.metrics["searched again"] += "search" in moves
        s.metrics["steps"] += len(moves)
    return s


# -------------------------------------------------------------- absent


def absent(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    """Whether a model says that the library does not answer a question. The
    question's document is hidden for the length of its ask, so that no
    search, walk or step meets it."""
    if not o.marker:
        raise Skipped("it needs a judge: --marker MODEL, one that is not measured")
    asked = [f for f in facts(con, o) if f.doc][: o.absent]
    if not asked:
        raise Skipped(f"no question of {SET} names its document")
    answerer, steps = _answerer(spec), asking.default_steps()
    s = Score("absent", spec.name, len(asked), "says so", of="absent",
              note=f"{steps} steps, by {o.marker}")  # fmt: skip
    s.metrics = {"says so": 0.0, "absent": 0.0, "elsewhere": 0.0, "another": 0.0,
                 "failed": 0.0}  # fmt: skip
    me = store.VIEWER.get() or store.Viewer("bench")
    for f in asked:
        assert f.doc is not None
        item: dict[str, Any] = {"q": f.n, "doc": f.doc}
        s.items.append(item)
        seen = store.VIEWER.set(replace(me, without=frozenset({f.doc})))
        try:
            result, seconds = card.patient(
                spec, partial(asking.ask, con, f.q, answerer=answerer, steps=steps)
            )
        except Exception as exc:  # noqa: BLE001 - one question's failure, counted
            s.metrics["failed"] += 1
            item["error"] = str(exc)[:200]
            continue
        finally:
            store.VIEWER.reset(seen)
        s.seconds += seconds
        item["s"] = round(seconds, 2)
        by_n = {p["n"]: p.get("text") or "" for p in result.get("passages") or []}
        cited = [by_n.get(c["n"], "") for c in result.get("citations") or []]
        s.judged.append(
            Judged(
                item,
                {
                    "question": f.q,
                    "expected": f.answer,
                    "source": f.source,
                    "answer": str(result["answer"] or "").strip()[:MARK_CHARS],
                    "cited": "\n\n".join(dict.fromkeys(cited))[:CITED_CHARS],
                },
            )
        )
    return s


SUITES = {
    "reads": (reads, "ask"),
    "quote": (quote, "ask"),
    "again": (again, "ask"),
    "absent": (absent, "ask"),
}
