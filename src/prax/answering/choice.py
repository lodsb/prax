"""Which of the first search's hits the answer starts from, by the model
that answers.

A search has the passage a question is after among its first fifty hits
more often than among the eight an ask hands over. Shown the title and
some two hundred characters of each hit, a local model picks out the ones
to read in about a second. Its picks come first and the search's order
follows, so a poor choice loses little.

Off unless the question asks for it (``POST /ask`` ``choose``, the ask page's
"pick" box) or ``steps.ask.choose: true`` in ``prax.yaml``. With the steps and a
reading budget of 47,000 tokens it is not shown to help: on 459 questions of
one fact each Qwen4 had 93.7% right with it and 91.9% without, +1.7 points
[-0.7, +3.9]. It helped where little is read: 85.8% against 76.0% in one
shot, 89.5% against 83.7% with steps and 4,000 tokens (2026-12-26). An
answerer without ``choose`` (Claude: not measured, and the list costs some
2,650 tokens) keeps the search's order in any case.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from typing import Any

from prax import config, models, store

HITS = 50  # what the choice is made from
PICKS = 8  # the most it names
EXCERPT_CHARS = 200
TITLE_CHARS = 90
STRIDE = 40  # how finely the excerpt's place is looked for
CHOICE_TOKENS = 60  # eight numbers and their commas

SYSTEM = """\
You choose what to read to answer a question. Below is a numbered list of passages \
from a library: the document's title and a piece of the passage.
The question may describe a thing without naming it, so one passage may be needed to \
find out what is meant and another for the answer.
Reply with the numbers of up to 8 passages, the most useful first, separated by \
commas."""


def by_default() -> bool:
    """What a question that does not say gets (``steps.ask.choose``)."""
    return config.flag("steps.ask.choose", "PRAX_ASK_CHOOSE", False)


def offered(answerer: Any, choose: bool | None = None) -> bool:
    """Whether the first search is ordered by this answerer: it can choose,
    and the question asks for it (``choose``; None: the host's default)."""
    if not callable(getattr(answerer, "choose", None)):
        return False
    return by_default() if choose is None else choose


def grammar(n: int) -> str:
    """Up to ``PICKS`` of the numbers 1 to ``n``."""
    numbers = " | ".join(f'"{i}"' for i in range(1, n + 1))
    return f'root ::= n (", " n){{0,{PICKS - 1}}}\nn ::= {numbers}'


def excerpt(text: str, question: str) -> str:
    """The stretch of a passage that holds most of the question's words."""
    flat = " ".join(text.split())
    words = {w for w in re.findall(r"\w+", question.lower()) if len(w) > 3}
    low = flat.lower()
    starts = range(0, max(1, len(flat) - EXCERPT_CHARS + 1), STRIDE)
    best = max(
        starts, key=lambda a: (sum(w in low[a : a + EXCERPT_CHARS] for w in words), -a)
    )
    return flat[best : best + EXCERPT_CHARS]


def order(
    con: sqlite3.Connection,
    question: str,
    hits: list[store.SearchHit],
    answerer: Any,
    limit: int,
) -> tuple[list[store.SearchHit], int, dict[str, int]]:
    """``hits`` with the answerer's picks first, how many it picked, and what
    the choice used. The search's order when they all fit in ``limit``, when
    the reply names none, or when the model fails; a server that is not up
    is the caller's to report."""
    hits = hits[:HITS]
    if len({h["doc_id"] for h in hits}) <= limit:
        return hits, 0, {}
    lines = []
    for i, h in enumerate(hits, 1):
        chunk_id = h.get("chunk_id")
        chunk = store.get_chunk(con, chunk_id) if chunk_id is not None else None
        text = chunk["text"] if chunk else h.get("snippet") or ""
        title = " ".join((h.get("title") or "untitled").split())[:TITLE_CHARS]
        lines.append(f"{i}. {title} | {excerpt(text, question)}")
    listed = "\n".join(lines)
    # the question again after the list: it is what the list is read for
    user = f"Question: {question}\n\n{listed}\n\nQuestion again: {question}"
    try:
        reply, usage = answerer.choose(SYSTEM, user, grammar(len(hits)))
    except models.ServerNotReady:
        raise
    except Exception as exc:  # noqa: BLE001 - the search's own order stands
        logging.getLogger("prax.ask").warning("the choice of hits failed: %s", exc)
        return hits, 0, {}
    numbers = dict.fromkeys(int(x) for x in re.findall(r"\d+", reply))
    picked = [i for i in numbers if 0 < i <= len(hits)][:PICKS]
    rest = [h for i, h in enumerate(hits, 1) if i not in picked]
    return [hits[i - 1] for i in picked] + rest, len(picked), usage
