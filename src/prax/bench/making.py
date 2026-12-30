"""The question sets of ``bench.facts``, made: from a library's own
documents (``write``), or from the public GraphRAG-Bench (``graphrag``), whose
store and set anybody can build. ``scripts/make_facts.py`` runs both.

A library's set is written by one model from a passage a document, held to
rules that need no model (``refused``), and sifted by another. Neither
should be a model the set is to measure: a model finds its own questions
easy. The set holds the library's text, so it stays on the host.
"""

from __future__ import annotations

import json
import random
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any

import yaml

from prax import models, store
from prax.bench import card
from prax.bench.facts import plain
from prax.ml import embeddings
from prax.text import language

CHARS = (500, 3500)  # of a passage a question is made from
PASSAGES = 5  # the least a document has of them: not a stub or a cover sheet
FACT_WORDS, WHY_WORDS = 12, 30  # the longest answer
COPIED = 8  # words in a row a question may not take from its passage
ASIDE = re.compile(
    r"reference|acknowledg|bibliograph|contribution|contents|index"
    r"|literatur|danksagung|inhalt|verzeichnis",
    re.IGNORECASE,
)

_COMMON = """\
The question must be understood by somebody who has never seen the passage: name the \
method, system, data or subject it is about. Never write "the paper", "the passage", \
"the authors", "this study", "the text" or "the proposed method". It must have one \
right answer. Do not copy a run of eight or more words from the passage, and do not \
let the question hold its answer.
Reply with one JSON object and nothing else: {"question": "...", "answer": "..."}. If \
no good question can be made, reply {"question": "none", "answer": ""}."""
FACT = f"""\
You write one test question from a passage of a document. Ask for a single fact the \
passage states: a name, a number, a material, a method, a place, a property. The \
answer is at most {FACT_WORDS} words.
{_COMMON}"""
WHY = f"""\
You write one test question from a passage of a document. Ask how something works or \
why something is so, where the passage gives the reason. The answer is one phrase or \
sentence of at most {WHY_WORDS} words.
{_COMMON}"""
SIFT = """\
You check a test question made from a passage. Say yes only if all three hold:
1. The passage states the given answer to the question.
2. The question can be understood without the passage: it names what it is about.
3. The passage gives no other answer to it.
Reply with one word: yes or no."""

_LEANS = re.compile(
    r"\b(the|this|these|that) (paper|passage|authors?|study|text|article|document"
    r"|excerpt|proposed)\b"
    # German; in any other language the sifter alone catches it
    r"|\b(der|die|das|dem|den|des|diese[mnrs]?|im|vom|zum|laut|genannte[mnrs]?)"
    r" (paper|passage|autor(in|en|innen|s)?|verfasser(in|s)?|studie|text(es|s)?"
    r"|artikels?|dokument(es|s)?|abschnitt(es|s)?|auszug(es|s)?|beitrag(es|s)?)\b",
    re.IGNORECASE,
)


# said last and by name: told "the passage's language" in the middle of the
# rules, a 9B asked 131 of 200 questions on German passages in English
WRITTEN_IN = "\nWrite the question and the answer in {language}."
QUESTION_WORDS = 4  # the least a question has for its language to be told


def refused(
    kind: str, question: str, answer: str, passage: str, lang: str | None = None
) -> str:
    """Why a written question is not taken, by rule; empty when it is.
    ``lang``: the language it was to be written in."""
    q, a = f" {plain(question)} ", plain(answer)
    if q.strip() in ("", "none"):
        return "none made"
    if not a or len(answer.split()) > (WHY_WORDS if kind == "why" else FACT_WORDS):
        return "answer length"
    if f" {a} " in q:
        return "answer in the question"
    if _LEANS.search(question):
        return "speaks of the document"
    if lang and language.detect(question, least=QUESTION_WORDS) not in (lang, None):
        return "another language"
    words, text = q.split(), f" {plain(passage)} "
    runs = (" ".join(words[i : i + COPIED]) for i in range(len(words) - COPIED + 1))
    if any(f" {run} " in text for run in runs):
        return "copied"
    return ""


def write(
    con: sqlite3.Connection,
    writer: str,
    sifter: str,
    n: int,
    *,
    lang: str = "en",
    seed: int = 3,
    without: Collection[int] = (),
    allow_paid: bool = False,
    say: Callable[[str], None] = print,
) -> list[dict[str, Any]]:
    """Up to ``n`` questions of as many open documents in ``lang``, a third
    of them how or why; none of the documents ``without``, which another
    set asks about. Half as many again are written, since the sifter drops
    some."""
    if writer == sifter:
        raise ValueError("a model does not sift its own questions: name another")
    drawn = [d for d in store.open_documents(con, lang=lang) if d not in set(without)]
    random.Random(seed).shuffle(drawn)
    within = WRITTEN_IN.format(language=language.name(lang))
    made: list[dict[str, Any]] = []
    dropped: Counter[str] = Counter()
    with card.hold(writer, allow_paid=allow_paid, say=say) as spec:
        runtime = models.runtime(spec)
        for doc in drawn:
            if len(made) >= n + n // 2:
                break
            passages = [
                c["text"]
                for c in store.list_chunks(con, doc)
                if c["kind"] == "text"
                and CHARS[0] <= len(c["text"]) <= CHARS[1]
                and not ASIDE.search(str(c.get("heading") or ""))
            ]
            if len(passages) < PASSAGES:
                continue
            source = random.Random(f"{seed}-{doc}").choice(passages)
            kind = "why" if len(made) % 3 == 2 else "fact"
            system = (WHY if kind == "why" else FACT) + within
            (reply, _), _ = card.patient(
                spec,
                lambda sys=system, s=source: runtime.chat(  # type: ignore[misc]
                    sys, f"Passage:\n{s}", max_tokens=300
                ),
            )
            question, answer = _pair(reply)
            why = refused(kind, question, answer, source, lang)
            if why:
                dropped[why] += 1
                continue
            made.append(
                {"q": question, "answer": answer, "source": source, "doc": doc,
                 "kind": kind}
            )  # fmt: skip
    kept: list[dict[str, Any]] = []
    with card.hold(sifter, allow_paid=allow_paid, say=say) as spec:
        runtime = models.runtime(spec)
        for x in made:
            if len(kept) >= n:
                break
            user = (
                f"Passage:\n{x['source']}\n\nQuestion: {x['q']}\nAnswer: {x['answer']}"
            )
            (reply, _), _ = card.patient(
                spec,
                lambda u=user: runtime.chat(SIFT, u, max_tokens=8),  # type: ignore[misc]
            )
            if plain(reply).startswith("yes"):
                kept.append(x)
            else:
                dropped["sifted out"] += 1
    say(f"{len(kept)} questions kept; dropped: {dict(dropped) or 'none'}")
    return kept


def _pair(reply: str) -> tuple[str, str]:
    m = re.search(r"\{.*\}", reply, re.DOTALL)
    try:
        got = json.loads(m.group(0)) if m else {}
    except ValueError:
        got = {}
    return str(got.get("question") or ""), str(got.get("answer") or "")


def save(path: Path, questions: list[dict[str, Any]], about: str) -> None:
    """The set as ``facts.yaml``; one that is there is not replaced."""
    if path.exists():
        raise ValueError(f"{path} is there already: move it away first")
    path.parent.mkdir(parents=True, exist_ok=True)
    body = yaml.safe_dump({"questions": questions}, allow_unicode=True, sort_keys=False)
    path.write_text(f"# prax bench ({about})\n{body}", encoding="utf-8")


# the kinds of GraphRAG-Bench's questions a marker can hold against one
# expected answer; the other two ask for a summary or a story
GRAPHRAG_KINDS = ("Fact Retrieval", "Complex Reasoning")


def graphrag(
    con: sqlite3.Connection,
    files: Path,
    part: str,
    *,
    say: Callable[[str], None] = print,
) -> list[dict[str, Any]]:
    """GraphRAG-Bench's ``part`` (``medical``, or ``novel``: twenty of them)
    from its files (``<part>.json``, ``<part>_questions.json``) into ``con``,
    an empty store, embedded, and its questions as a set. The ``source`` of
    one is its evidence, which restates the text and does not quote it. The
    scores are not those the benchmark's authors publish: they mark with
    their own prompts and a paid model."""
    if store.newest_document(con):
        raise ValueError("this store holds documents: build the bench in an empty one")
    corpus = json.loads((files / f"{part}.json").read_text(encoding="utf-8"))
    rows = json.loads((files / f"{part}_questions.json").read_text(encoding="utf-8"))
    ids: dict[str, int] = {}
    for text in corpus if isinstance(corpus, list) else [corpus]:
        name = str(text["corpus_name"])
        got = store.ingest_text(con, text["context"], title=name)
        ids[name] = int(got["doc_id"])
    embedder = embeddings.current()
    if embedder is not None:
        waiting = store.pending_embeddings(con, embedder.name)
        for i in range(0, len(waiting), 64):
            some = waiting[i : i + 64]
            vectors = embedder.embed([c["text"] for c in some])
            store.store_embeddings(
                con,
                [
                    (c["chunk_id"], c["kind"], v)
                    for c, v in zip(some, vectors, strict=True)
                ],
                embedder.name,
            )
        store.save_vectors(embedder.name)
        say(f"{len(ids)} texts, {len(waiting)} passages embedded")
    else:
        say(f"{len(ids)} texts; embeddings are off here, so search is by words alone")
    return [
        {"q": r["question"], "answer": r["answer"], "source": r["evidence"],
         "doc": ids[str(r["source"])], "kind": r["question_type"]}
        for r in rows
        if r["question_type"] in GRAPHRAG_KINDS and str(r["source"]) in ids
    ]  # fmt: skip
