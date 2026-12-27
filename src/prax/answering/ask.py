"""Ask: a question answered from the library, with citations.

Three steps, the first two the store's. ``gather`` runs the hybrid search,
takes the best chunk of each of the top documents as a numbered passage,
and adds what the graph records about those documents (their extracted
relations, canonical names), everything bounded in characters: the
bundle is the whole context a model gets, and it fits a 7B model with an
8 K window. ``answer`` hands the bundle to the model of the ``ask`` step
in ``prax.yaml`` (``prax.models``; ``PRAX_ASK`` overrides it for a run): a
GGUF model in process, an OpenAI-compatible server, Claude, or ``none``,
which returns the bundle alone, for a client that is itself a model
(Claude Code over MCP) and for the Pi-class serving host, which loads no
model (invariant 7). Without a file the default is ``none``: the bundle
comes back for the caller's own model.

The answer cites passages as ``[n]``. ``citations`` resolves the numbers
back to chunk and document ids, so the UI links them, and ``save``
appends the answer to a page as the agent, with the sources listed and
``annotates`` edges to the documents it rests on: an answer worth keeping
becomes part of a topic page, and the graph knows what it drew on.

With ``steps`` the model surfs before it answers (``prax.answering.surf``): it
searches again, reads on, walks the graph and drops what is beside the
point, for as many steps and as much reading as asked, and the answer is
written from what it kept; the trail of steps comes back with the
answer and is kept with it on the page.
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from prax import catalog, config, models, packs, store
from prax.answering import choice
from prax.graph import extraction
from prax.ml import pricing
from prax.text import markup

PASSAGES = 8  # documents per bundle; one passage each
PASSAGE_CHARS = 1200
FACTS_PER_DOC = 6
ANSWER_TOKENS = 700
DEFAULT_CLAUDE_MODEL = "claude-sonnet-5"

SYSTEM = """\
You answer questions from a personal research library. Use only the numbered
passages and the graph facts given below the question; you have no other
knowledge of these documents. After each claim, cite the passages that
support it in square brackets, like [2] or [1][3]; cite nothing else and
never invent a number. When the question asks for an
equation, a formula or a definition and a passage shows it, write it out
as that passage has it
— in full, every term and condition, the whole display, not a part of it
or a paraphrase (LaTeX between $$ on a line of its own) — before you
explain it; a passage that shows the equation answers the question even
when it does not name it. When the passages do not answer the question, say so
in one sentence and say what they do cover. Answer in plain Markdown under
250 words, without a heading, and name documents by their titles. When
earlier turns of the conversation are given, the question may refer to
them ("that method", "the second one"); answer the new question in their
light, but cite only the passages numbered below it, never an earlier
turn's."""

# The open mode (docs/ask.md): the same search and surfing, and an answer
# that may go past the library. The passages are cited where they are
# used; the rest is the model's own, and the answer says which is which.
# A page kept from it is marked, so it is never taken as evidence later.
OPEN_SYSTEM = """\
You answer a question for someone whose personal research library is searched
for you: numbered passages from it and the graph's facts about their
documents are given below the question. Use them where they bear on the
question and cite them in square brackets, like [2] or [1][3], right after
what they support; cite nothing else and never invent a number. Beyond
them you may use your own knowledge: explain, derive, compare, write code,
at the length the task needs. Keep the two apart. What rests on a passage
carries its citation; what is your own carries none, and where the library
says nothing on a point, say that the answer there is your own. When the
passages and your knowledge disagree, say so and give both. Write equations
in LaTeX between $$ on a line of their own and code in fenced blocks with
the language named. Answer in Markdown, without a heading, and name
documents by their titles. When earlier turns are given, answer the new
question in their light, but cite only the passages numbered below it."""
OPEN_TOKENS = 3000  # an open answer may explain and write code
MODES = ("grounded", "open")

HISTORY_TURNS = 6  # what a follow-up carries along, at most
HISTORY_CHARS = 1500  # of each earlier answer
# of the packs this host runs, what each says of its mark on a nearby
# equation (``Pack.chunk_marks``; the maths pack's check)
MARK_NOTES = packs.mark_notes(config.host_packs())
_FOLLOW_UP = re.compile(
    r"\b(it|its|that|this|these|those|they|them|their|the same|the other|"
    r"the second|the first|the latter|the former|he|she|his|her|also|too|"
    r"instead|why|how so|more)\b",
    re.IGNORECASE,
)


@dataclass
class Passage:
    n: int
    doc_id: int
    chunk_id: int | None
    title: str
    heading: list[str]
    page: int | None
    kind: str | None
    text: str
    figure: str | None = None  # a figure chunk's reference: the image beside it
    nearby: list[dict[str, Any]] | None = None  # a formula's neighbouring equations
    time: int | None = None  # seconds into a recording (a transcript's passage)
    published: str | None = None  # when its document was published, as it says
    stale: dict[str, Any] | None = None  # no longer current: state, since, replaced_by
    cite: str | None = None  # its link that survives a re-chunk (store.cite_link)

    def label(self) -> str:
        title = self.title or "(untitled)"
        # its year, so the answering model can weigh a source's age
        bits = [f"{title} ({self.published[:4]})" if self.published else title]
        if self.heading:
            bits.append(" › ".join(self.heading))
        if self.page:
            bits.append(f"p. {self.page}")
        if self.time is not None:
            from prax.text.chunking import format_time

            bits.append(f"at {format_time(self.time)}")
        s = " — ".join(bits)
        if self.kind and self.kind != "text":
            s += f" [{self.kind}]"
        if self.stale:
            # the answering model is told, and may say which word is current
            note = str(self.stale.get("state") or "stale")
            if self.stale.get("since"):
                note += f" {self.stale['since']}"
            named = self.stale.get("replaced_by") or []
            if named:
                note += " by " + "; ".join(str(r["title"]) for r in named[:2])
            s += f" [no longer current: {note}]"
        return s

    def to_dict(self) -> dict[str, Any]:
        return {
            "n": self.n,
            "doc_id": self.doc_id,
            "chunk_id": self.chunk_id,
            "title": self.title,
            "heading": self.heading,
            "page": self.page,
            "kind": self.kind,
            "text": self.text,
            "figure": self.figure,
            "published": self.published,
            "stale": self.stale,
            "cite": self.cite,
            "nearby": self.nearby,
            "time": self.time,
        }

    def nearby_line(self) -> str:
        """The equations around a formula passage, by number: what the
        paper has next door, so "the kernel is equation (2)" is a thing
        the model can say, or read."""
        if not self.nearby:
            return ""
        bits = []
        for e in self.nearby:
            num = f"({e['number']})" if e.get("number") else "(unnumbered)"
            bit = f"{num} {e['head']}" + (" ‹this one›" if e.get("here") else "")
            for key, mark in (e.get("marks") or {}).items():
                # what a pack says of its mark (the maths pack: a link of
                # the display does not hold)
                note = MARK_NOTES[key](mark) if key in MARK_NOTES else None
                if note:
                    bit += f" ‹{note}›"
            bits.append(bit)
        return "equations nearby: " + "; ".join(bits)


def nearby_of(
    con: sqlite3.Connection, kind: str | None, chunk_id: int | None
) -> list[dict[str, Any]] | None:
    """The neighbourhood for a formula chunk, None for anything else."""
    if kind != "formula" or chunk_id is None:
        return None
    return store.equations_near(con, chunk_id) or None


@dataclass
class Bundle:
    question: str
    passages: list[Passage] = field(default_factory=list)
    facts: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    history: list[dict[str, str]] = field(default_factory=list)  # earlier turns
    note: str = ""  # a word to the model beside the question, not searched for
    # the region of the library the passages come from ("A way in"): its
    # name, its summary and its parts, for a question about a region
    region: dict[str, Any] | None = None
    # grounded: the passages alone; open: the model's own knowledge beside
    # them (``OPEN_SYSTEM``)
    mode: str = "grounded"
    # what a pack's tool worked out while the library was read (the maths
    # pack's calculator), a section of its own; and the words a pack gives
    # the answer for them, which are in the prompt only when there are any
    results: list[str] = field(default_factory=list)
    results_prompt: str = ""
    # what gathering it used of a model (the choice of the first hits)
    usage: dict[str, int] = field(default_factory=dict)

    @property
    def system(self) -> str:
        """The prompt the answer is asked with, by the mode; a tool's
        results bring their pack's words for them."""
        base = OPEN_SYSTEM if self.mode == "open" else SYSTEM
        if self.results and self.results_prompt:
            return base + "\n\n" + self.results_prompt.strip()
        return base

    def answer_tokens(self, grounded: int) -> int:
        """The answer's length budget: ``grounded`` for a grounded answer,
        the open mode's own otherwise."""
        return OPEN_TOKENS if self.mode == "open" else grounded

    def as_message(self) -> str:
        n = len(self.passages)
        parts: list[str] = []
        if self.history:
            parts.append("Earlier in this conversation:")
            for turn in self.history:
                q = " ".join(str(turn.get("question", "")).split())
                a = " ".join(str(turn.get("answer", "")).split())[:HISTORY_CHARS]
                parts += ["", f"Q: {q}", f"A: {a}"]
            parts.append("")
        contiguous = [p.n for p in self.passages] == list(range(1, n + 1))
        numbered = f"Passages (1 to {n}):" if contiguous else "Passages:"
        parts.append(f"Question: {self.question.strip()}")
        if self.note:
            parts.append(f"Note: {self.note.strip()}")
        if self.results:
            parts += [
                "",
                (
                    "Worked out with the tools while reading (each request,"
                    " then the tool's answer):"
                ),
                *self.results,
            ]
        parts += ["", numbered]
        for p in self.passages:
            parts += ["", f"[{p.n}] {p.label()}", p.text]
            if p.nearby:
                parts.append(p.nearby_line())
        lines = []
        for p in self.passages:
            facts = self.facts.get(p.doc_id) or []
            if not facts:
                continue
            by_rel: dict[str, list[str]] = {}
            for f in facts:
                by_rel.setdefault(f["rel"], []).append(f["name"])
            rels = "; ".join(f"{r}: {', '.join(n)}" for r, n in by_rel.items())
            lines.append(f"- [{p.n}] {p.title or '(untitled)'}: {rels}")
        if lines:
            parts += ["", "What the library's graph records about these documents:"]
            parts += lines
        if self.region:
            r = self.region
            parts += [
                "",
                (
                    "The region of the library these passages come from (the"
                    " library's own map of itself: say what it covers when the"
                    " question asks about the whole field, but cite only the"
                    " passages):"
                ),
                f"{r['label']}: {r['summary']}",
            ]
            if r.get("parts"):
                parts.append("Its parts: " + "; ".join(r["parts"]) + ".")
        return "\n".join(parts) + "\n"

    def to_dict(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "passages": [p.to_dict() for p in self.passages],
            "facts": {str(k): v for k, v in self.facts.items()},
            "turns_before": len(self.history),
            "region": self.region,
            "mode": self.mode,
            "results": self.results,
        }


def clean_history(history: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    """The last few turns, question and answer only, each a string."""
    turns = []
    for t in history or []:
        if not isinstance(t, dict):
            continue
        q = str(t.get("question") or "").strip()
        a = str(t.get("answer") or "").strip()
        if q and a:
            turns.append({"question": q, "answer": a})
    return turns[-HISTORY_TURNS:]


def evidence(
    con: sqlite3.Connection, hits: list[store.SearchHit]
) -> list[store.SearchHit]:
    """The hits that may be passages: a page kept from an open answer holds
    the model's own knowledge and is never the library's evidence."""
    marked = store.open_answer_documents(con, [int(h["doc_id"]) for h in hits])
    return [h for h in hits if int(h["doc_id"]) not in marked]


def search_query(question: str, history: list[dict[str, str]]) -> str:
    """What to search for: the question, and when it leans on the
    conversation — short, or pointing back with "it", "that", "the second
    one" — the previous question's words too, so the passages come from
    the same neighbourhood."""
    q = " ".join(question.split())
    if not history:
        return q
    if len(q.split()) <= 5 or _FOLLOW_UP.search(q):
        return f"{q} {history[-1]['question']}"
    return q


def first_hits(
    con: sqlite3.Connection,
    query: str,
    limit: int,
    chooser: Any = None,
    *,
    choose: bool | None = None,
    doctype: str | None = None,
    domain: str | None = None,
) -> tuple[list[store.SearchHit], int, dict[str, int]]:
    """The hits an ask starts from, how many of them ``chooser`` put first
    (``choice.order``), and what choosing used. Without a chooser, or where
    neither the question (``choose``) nor the host asks for the choice, the
    search's order."""
    chooses = chooser is not None and choice.offered(chooser, choose)
    wanted = max(limit * 3, choice.HITS) if chooses else limit * 3
    hits = evidence(
        con, store.search(con, query, wanted, doctype=doctype, domain=domain)
    )
    if not chooses:
        return hits, 0, {}
    return choice.order(con, query, hits, chooser, limit)


def gather(
    con: sqlite3.Connection,
    question: str,
    *,
    limit: int = PASSAGES,
    doctype: str | None = None,
    domain: str | None = None,
    passage_chars: int = PASSAGE_CHARS,
    history: list[dict[str, str]] | None = None,
    note: str = "",
    regions: bool = False,
    chooser: Any = None,
    choose: bool | None = None,
) -> Bundle:
    """The context for a question: one passage per document from the
    hybrid search (the matched chunk, or the document field for a hit that
    came from the field alone) and the graph facts about those documents.
    ``history`` (earlier turns) rides along for the model and widens the
    search when the question leans on it. With ``regions``, the region of
    the library most of the first passages live in comes along with its
    summary (``store.regions_of``), for a question about a whole field.
    A ``chooser`` (the answerer) orders the hits the passages are taken
    from where ``choose``, or the host, says so (``prax.answering.choice``);
    what that used is ``bundle.usage``."""
    bundle = Bundle(question=question.strip(), history=list(history or []), note=note)
    if not bundle.question:
        return bundle
    # hybrid search fuses at document level; the FTS-only fallback does not,
    # so one passage per document is enforced here and the search over-fetches
    query = search_query(bundle.question, bundle.history)
    hits, _, bundle.usage = first_hits(
        con, query, limit, chooser, choose=choose, doctype=doctype, domain=domain
    )
    seen: set[int] = set()
    for h in hits:
        if h["doc_id"] in seen or len(bundle.passages) >= limit:
            continue
        seen.add(h["doc_id"])
        n = len(bundle.passages) + 1
        chunk_id = h.get("chunk_id")
        text = ""
        if chunk_id is not None:
            chunk = store.get_chunk(con, chunk_id)
            text = chunk["text"] if chunk else ""
        if not text:
            text = store.document_field(con, h["doc_id"]) or h.get("snippet") or ""
        text = (
            " ".join(text.split()) if h.get("kind") not in ("code", "table") else text
        )
        bundle.passages.append(
            Passage(
                n=n,
                doc_id=h["doc_id"],
                chunk_id=chunk_id,
                title=h.get("title") or "",
                heading=list(h.get("heading") or []),
                page=h.get("page"),
                kind=h.get("kind"),
                text=text[:passage_chars],
                figure=h.get("figure"),
                nearby=nearby_of(con, h.get("kind"), chunk_id),
                time=h.get("time"),
                published=h.get("published"),
                stale=h.get("stale"),
            )
        )
    # each passage's link with words of it (the citation an agent pastes),
    # within the time a search allows itself for them
    deadline = time.monotonic() + store.CITE_BUDGET
    folded: dict[int, list[tuple[int, str]]] = {}
    for p in bundle.passages:
        if p.chunk_id is not None:
            p.cite = store.cite_link(
                con, p.doc_id, p.chunk_id, folded, deadline, bundle.question
            )
    ids = list(dict.fromkeys(p.doc_id for p in bundle.passages))
    bundle.facts = store.document_facts(con, ids, limit=FACTS_PER_DOC)
    if regions and ids:
        where = store.regions_of(con, ids[: store.REGION_HITS])
        whole = store.community(con, where["region"]["id"]) if where else None
        if whole and whole.get("summary"):
            bundle.region = {
                "id": whole["id"],
                "label": whole["label"],
                "summary": whole["summary"],
                "parts": [
                    c["label"] for c in whole.get("parts") or [] if c.get("label")
                ],
            }
    return bundle


# ---------------------------------------------------------------- backends


# a surfing step's two lines; a tool's step (the maths pack's JSON, two
# transfer functions in it) runs past 160 tokens, and 21 of 291 maths steps
# were cut off mid-string at that (2026-10-02). The step's grammar bounds
# its length, so this only has to let a whole one through
STEP_TOKENS = 400
THINK_TOKENS = 2000  # what a thinking model may think before a call or the answer


class Answerer(Protocol):
    """A model that answers from a bundle and, surfing, takes a step: two
    lines under a grammar for a local model (``prax.answering.surf``). ``reading``
    is its default and largest reading budget in tokens."""

    @property
    def name(self) -> str: ...

    reading: tuple[int, int]

    def answer(self, bundle: Bundle) -> tuple[str, dict[str, int]]: ...

    def step(
        self,
        system: str,
        user: str,
        *,
        grammar: str | None = None,
        check: Callable[[str], str | None] | None = None,
    ) -> tuple[str, dict[str, int]]: ...


@dataclass
class LocalAnswerer:
    """A GGUF model in process; a little temperature keeps a 7B model from
    the loops greedy decoding falls into, the repeat penalty stays mild so
    citations can repeat."""

    runtime: extraction.Runtime
    max_tokens: int = ANSWER_TOKENS
    temperature: float = 0.2
    repeat_penalty: float = 1.05
    reading: tuple[int, int] = (4000, 4000)
    # the surf's steps on another runtime than the answer: the same server
    # without thinking, where only the answer thinks (``steps.ask.think``)
    steps_runtime: extraction.Runtime | None = None

    @property
    def _stepper(self) -> extraction.Runtime:
        return self.steps_runtime or self.runtime

    @property
    def name(self) -> str:
        return self.runtime.name

    def answer(self, bundle: Bundle) -> tuple[str, dict[str, int]]:
        try:
            return self._answer(bundle)
        except models.ContextTooLong as exc:
            # the slot cannot hold what was read: a token is nearer three
            # characters than four in dense text, so a surf that spent its
            # whole reading budget can overrun the context the budget was
            # derived from. Every passage keeps its number and its head,
            # shorter, so the answer still cites what it rests on.
            fit = exc.keep()
            shorter = replace(
                bundle,
                passages=[
                    replace(p, text=p.text[: max(200, int(len(p.text) * fit))])
                    for p in bundle.passages
                ],
            )
            text, usage = self._answer(shorter)
            usage["cut"] = 1
            return text, usage

    def _think(self, runtime: Any = None) -> int:
        """What a thinking model may think before a step's call or the
        answer, on top of their own tokens; 0 for a model that does not."""
        thinking = getattr(runtime or self.runtime, "thinking", None)
        return THINK_TOKENS if thinking and thinking != "none" else 0

    def _answer(self, bundle: Bundle) -> tuple[str, dict[str, int]]:
        # a thinking model's reasoning counts against max_tokens: without
        # its own budget it spent the answer's 700 and wrote nothing (21 of
        # 30 answers empty, Strata at high, 2026-11-30)
        think = self._think()
        extra: dict[str, Any] = {"think_tokens": think} if think else {}
        return self.runtime.chat(
            bundle.system,
            bundle.as_message(),
            max_tokens=bundle.answer_tokens(self.max_tokens) + think,
            temperature=self.temperature,
            repeat_penalty=self.repeat_penalty,
            **extra,
        )

    def step(
        self,
        system: str,
        user: str,
        *,
        grammar: str | None = None,
        check: Callable[[str], str | None] | None = None,
    ) -> tuple[str, dict[str, int]]:
        return self._stepper.chat(
            system,
            user,
            grammar=grammar,
            check=check,
            max_tokens=STEP_TOKENS,
            temperature=self.temperature,
            repeat_penalty=self.repeat_penalty,
        )

    def choose(
        self, system: str, user: str, grammar: str
    ) -> tuple[str, dict[str, int]]:
        """The numbers of the hits to read first (``prax.answering.choice``)."""
        think = self._think(self._stepper)
        extra: dict[str, Any] = {"think_tokens": think} if think else {}
        return self._stepper.chat(
            system,
            user,
            grammar=grammar,
            max_tokens=choice.CHOICE_TOKENS + think,
            temperature=0.0,
            **extra,
        )

    @property
    def converses(self) -> bool:
        """Whether the runtime takes tool calls (``prax.answering.calls``)."""
        return callable(getattr(self._stepper, "converse", None))

    def converse(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], dict[str, int]]:
        """A surf step as a tool call: a thinking model gets ``THINK_TOKENS``
        to think in on top of the step's own."""
        think = self._think(self._stepper)
        got: tuple[dict[str, Any], dict[str, int]] = self._stepper.converse(  # type: ignore[attr-defined]
            system,
            messages,
            tools,
            max_tokens=STEP_TOKENS + think,
            temperature=self.temperature,
            repeat_penalty=self.repeat_penalty,
            think_tokens=think or None,
        )
        return got


@dataclass
class ClaudeAnswerer:
    model: str = DEFAULT_CLAUDE_MODEL
    effort: str = "low"
    client: Any = None
    reading: tuple[int, int] = (16_000, 60_000)

    @property
    def name(self) -> str:
        return self.model

    def _chat(
        self, system: str, user: str, max_tokens: int
    ) -> tuple[str, dict[str, int]]:
        """One call through ``models.ClaudeRuntime``, which every Claude
        text step uses; the client is kept for the next call."""
        rt = models.ClaudeRuntime(self.model, effort=self.effort, client=self.client)
        got = rt.chat(system, user, max_tokens=max_tokens)
        self.client = rt.client
        return got

    def answer(self, bundle: Bundle) -> tuple[str, dict[str, int]]:
        return self._chat(
            bundle.system, bundle.as_message(), bundle.answer_tokens(2 * ANSWER_TOKENS)
        )

    def step(
        self,
        system: str,
        user: str,
        *,
        grammar: str | None = None,
        check: Callable[[str], str | None] | None = None,
    ) -> tuple[str, dict[str, int]]:
        # Claude keeps to the two lines without a grammar; the reply is
        # parsed leniently and free text counts as being done
        return self._chat(system, user, STEP_TOKENS)


class StubAnswerer:
    """Tests: cites the first passage, names the question; surfing, plays
    the ``script`` of step replies given (an empty one answers at once)."""

    name = "stub"
    reading = (4000, 6000)

    def __init__(
        self,
        script: list[str] | None = None,
        calls: list[dict[str, Any]] | None = None,
        picks: list[Any] | None = None,
    ) -> None:
        self.script = list(script or [])
        # the replies to the choice of hits, in order (an exception is
        # raised); None: this answerer does not choose
        self.asked: list[str] = []
        if picks is not None:
            self.choose = self._choose
            self.picks = list(picks)
        self.steps: list[dict[str, Any]] = []
        # surfing with tool calls: the assistant messages to play, in order
        # (an empty list answers at once); None surfs in lines
        self.calls = None if calls is None else list(calls)

    def _choose(
        self, system: str, user: str, grammar: str
    ) -> tuple[str, dict[str, int]]:
        self.asked.append(user)
        reply = self.picks.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply, {"input_tokens": 100, "output_tokens": 3}

    @property
    def converses(self) -> bool:
        return self.calls is not None

    def converse(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], dict[str, int]]:
        self.steps.append(
            {"system": system, "messages": [dict(m) for m in messages], "tools": tools}
        )
        reply = self.calls.pop(0) if self.calls else None
        if reply is None:
            reply = {
                "content": "",
                "tool_calls": [
                    {
                        "id": "end",
                        "type": "function",
                        "function": {"name": "answer", "arguments": "{}"},
                    }
                ],
            }
        return reply, {"input_tokens": 10, "output_tokens": 20}

    def answer(self, bundle: Bundle) -> tuple[str, dict[str, int]]:
        cite = "[1]" if bundle.passages else ""
        own = " And my own." if bundle.mode == "open" else ""
        return (
            f"Stub answer to '{bundle.question}' {cite}.".replace(" .", ".") + own,
            {"input_tokens": len(bundle.as_message()) // 4, "output_tokens": 12},
        )

    def step(
        self,
        system: str,
        user: str,
        *,
        grammar: str | None = None,
        check: Callable[[str], str | None] | None = None,
    ) -> tuple[str, dict[str, int]]:
        self.steps.append({"system": system, "user": user, "grammar": grammar})
        reply = self.script.pop(0) if self.script else "note: enough\nanswer"
        return reply, {"input_tokens": len(user) // 4, "output_tokens": 20}


def answerer_for(
    spec: models.ModelSpec | None, *, think: bool = False
) -> Answerer | None:
    """The answerer for a model spec, with the reading budget its context
    holds (``prax.answering.surf.reading_bounds``); None for none.
    ``think`` asks for thinking in the answer alone, at the spec's level or
    ``THINK_LEVEL``, the surf's steps without (a ValueError for a model
    that cannot, ``ModelSpec.can_think``)."""
    from prax.answering import surf

    if spec is None:
        return None
    if think:
        if not spec.can_think:
            raise ValueError(
                f"{spec.name} cannot think here (a llama-server needs"
                " serve.thinking: true)"
            )
        level = spec.thinking if spec.thinking not in (None, "none") else THINK_LEVEL
        return LocalAnswerer(
            models.runtime(replace(spec, thinking=level)),
            reading=surf.reading_bounds(spec.kind, spec.n_ctx),
            steps_runtime=models.runtime(replace(spec, thinking="none")),
        )
    if spec.kind == "stub":
        stub = StubAnswerer()
        stub.reading = surf.reading_bounds("stub", spec.n_ctx)
        return stub
    if spec.kind == "claude":
        assert spec.model is not None
        return ClaudeAnswerer(
            model=spec.model,
            effort=spec.effort or "low",
            reading=surf.reading_bounds("claude", spec.n_ctx),
        )
    stepper = None
    if think_where() == "answer" and spec.thinking not in (None, "none"):
        stepper = models.runtime(replace(spec, thinking="none"))
    return LocalAnswerer(
        models.runtime(spec),
        reading=surf.reading_bounds(spec.kind, spec.n_ctx),
        steps_runtime=stepper,
    )


THINK_WHERE = ("all", "answer")
# the level a question asked to think answers at, when its model's spec
# does not think: Strata at high, thinking in the answer alone, matched 25
# of the 30 section questions against 22 without (2026-11-30)
THINK_LEVEL = "high"


def think_where() -> str:
    """Where a thinking model thinks in an ask (``steps.ask.think``): in
    every surf step and the answer (``all``, the default), or in the
    answer alone (``answer``), the steps on the same server without."""
    chosen = str(models.settings("ask").get("think", "all"))
    if chosen not in THINK_WHERE:
        raise ValueError(
            f"steps.ask.think is {' or '.join(THINK_WHERE)}, not {chosen!r}"
        )
    return chosen


def answerer_named(name: str, *, think: bool = False) -> Answerer | None:
    """The answerer for a model name (``prax.yaml`` or an implicit name);
    ``none`` is None; an unknown name is a ValueError."""
    if name in ("none", ""):
        return None
    spec = models.spec(name)
    if spec is None:
        raise ValueError(f"no model named {name!r}; known: {models.names()}")
    return answerer_for(spec, think=think)


def current(*, think: bool = False) -> Answerer | None:
    """The ``ask`` step's answerer (``prax.yaml``, ``PRAX_ASK``)."""
    return answerer_for(models.resolve("ask"), think=think)


def default_steps() -> int:
    """How many surfing steps an ask takes when the request does not say:
    the host's ``steps.ask.steps`` (``prax.answering.surf.STEPS`` otherwise)."""
    from prax.answering import surf

    return max(
        0, min(int(models.settings("ask").get("steps", surf.STEPS)), surf.MAX_STEPS)
    )


def describe() -> dict[str, Any]:
    """What the door answers with and what it could use, for the UI, with
    the surfing budgets: the default number of steps and, per model, the
    default and largest reading budget in tokens, and which models may be
    asked to think and which to pick what they read first."""
    from prax.answering import surf

    d = models.describe("ask")
    # what the file serves for OCR or reranking answers no question
    d["models"] = catalog.current().answerers()
    opts = models.settings("ask")
    reading: dict[str, dict[str, int]] = {}
    thinks: list[str] = []
    chooses: list[str] = []
    for name in dict.fromkeys([*d["models"], d["model"]]):
        s = models.spec(name)
        if s is None:
            continue
        lo, hi = surf.reading_bounds(s.kind, s.n_ctx)
        reading[name] = {"default": min(hi, int(opts.get("tokens", lo))), "max": hi}
        if s.can_think:
            thinks.append(name)
        if s.kind not in ("claude", "stub"):  # what LocalAnswerer runs
            chooses.append(name)
    return {
        "default": d["model"],
        "runtime": d["runtime"],
        "models": d["models"],
        "error": d["error"],
        "steps": {"default": default_steps(), "max": surf.MAX_STEPS},
        "reading": reading,
        "thinks": thinks,  # the models a question may ask to think
        "chooses": chooses,  # and to pick what they read first
    }


# ------------------------------------------------------------------- ask

_CITE = re.compile(r"\[(\d+)\]")


def citations(text: str, bundle: Bundle) -> list[dict[str, Any]]:
    """The passages an answer cites, in order of first mention."""
    by_n = {p.n: p for p in bundle.passages}
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for m in _CITE.finditer(text):
        n = int(m.group(1))
        if n in by_n and n not in seen:
            seen.add(n)
            p = by_n[n]
            out.append(
                {
                    "n": n,
                    "doc_id": p.doc_id,
                    "chunk_id": p.chunk_id,
                    "title": p.title,
                    "heading": p.heading,
                    "page": p.page,
                    "time": p.time,
                }
            )
    return out


def ask(
    con: sqlite3.Connection,
    question: str,
    *,
    limit: int = PASSAGES,
    doctype: str | None = None,
    domain: str | None = None,
    answerer: Answerer | None = None,
    history: list[dict[str, Any]] | None = None,
    steps: int = 0,
    tokens: int | None = None,
    on_event: Any = None,
    stop: Any = None,
    note: str = "",
    regions: bool = False,
    mode: str = "grounded",
    tools: bool = True,
    choose: bool | None = None,
) -> dict[str, Any]:
    """Gather, then answer with ``answerer`` (None: the bundle alone, the
    caller's model answers). ``history`` is the conversation so far, as
    the client kept it: the model sees the earlier turns, the search
    widens for a follow-up, and the answer cites only this turn's
    passages. ``note`` is a word to the model beside the question — what
    a standing question's re-ask says about what is new — that the
    search never sees. With ``steps`` and an answerer the model surfs first
    (``prax.answering.surf.run``: that many steps, ``tokens`` of reading, each step
    an ``on_event``, ``stop`` an event that ends the surf early). The
    store is only held while gathering; the model runs outside the
    lock. ``mode`` is ``grounded`` (the passages alone) or ``open`` (the
    model's own knowledge beside them, and an answer even when the search
    finds nothing). ``choose`` says whether the model picks what it reads
    first (``prax.answering.choice``; None: the host's default)."""
    if mode not in MODES:
        raise ValueError(f"mode is {' or '.join(MODES)}, not {mode!r}")
    if steps > 0 and answerer is not None:
        from prax.answering import surf

        steps, tokens = surf.clamp(answerer, steps, tokens)
        return surf.run(
            con,
            question,
            answerer=answerer,
            steps=steps,
            tokens=tokens,
            limit=limit,
            doctype=doctype,
            domain=domain,
            history=clean_history(history),
            on_event=on_event,
            stop=stop,
            note=note,
            mode=mode,
            tools=tools,
            choose=choose,
        )
    bundle = gather(
        con,
        question,
        limit=limit,
        doctype=doctype,
        domain=domain,
        history=clean_history(history),
        note=note,
        regions=regions,
        chooser=answerer,
        choose=choose,
    )
    bundle.mode = mode
    out = bundle.to_dict()
    out.update(answer=None, model=None, citations=[], usage={}, seconds=0.0)
    if answerer is None or (not bundle.passages and mode != "open"):
        return out
    t0 = time.monotonic()
    text, usage = answerer.answer(bundle)
    usage = {
        k: usage.get(k, 0) + bundle.usage.get(k, 0) for k in {**usage, **bundle.usage}
    }
    out.update(
        answer=text.strip(),
        model=answerer.name,
        citations=citations(text, bundle),
        usage=usage,
        seconds=round(time.monotonic() - t0, 1),
        cost_usd=round(pricing.cost_usd(answerer.name, usage), 5),
    )
    return out


def trail_lines(result: dict[str, Any]) -> list[str]:
    """A surfing result's steps as short lines, for the page an answer is
    kept on (the door's own first search left out)."""
    out = []
    for st in result.get("trail") or []:
        if not isinstance(st, dict) or not st.get("n"):
            continue
        action = str(st.get("action") or "")
        line = f"{action} {st.get('arg') or ''}".strip()
        if action == "answer":
            line = "enough read"
        if st.get("note"):
            line += f" — {st['note']}"
        out.append(line)
    return out


def section_of(result: dict[str, Any], *, trail: bool = True) -> tuple[str, list[int]]:
    """An answer as a page section — the answer, a source list linking
    the cited documents (all passages when nothing was cited), the trail
    unless told otherwise (an ask block keeps only answer and sources) —
    and the documents it draws on, for the page's edges."""
    answer = (result.get("answer") or "").strip()
    if not answer:
        raise ValueError("nothing to save: the result has no answer")
    cited = result.get("citations") or []
    if not cited:
        cited = [
            {
                k: p.get(k)
                for k in ("n", "doc_id", "chunk_id", "title", "heading", "page")
            }
            for p in result.get("passages") or []
        ]
    lines = []
    for c in cited:
        where = " › ".join(c.get("heading") or [])
        if c.get("page"):
            where = f"{where}, p. {c['page']}" if where else f"p. {c['page']}"
        title = c.get("title") or f"document {c['doc_id']}"
        lines.append(
            f"- [{c['n']}] {markup.doc_link(title, c['doc_id'])}"
            + (f" — {where}" if where else "")
        )
    section = answer + "\n\nSources:\n\n" + "\n".join(lines) if lines else answer
    found = trail_lines(result) if trail else []
    if found:
        section += "\n\nHow it was found:\n\n" + "\n".join(f"- {t}" for t in found)
    docs = list(dict.fromkeys(c["doc_id"] for c in cited if c.get("title")))
    return section, docs


def save(
    con: sqlite3.Connection,
    result: dict[str, Any],
    slug: str,
    *,
    heading: str | None = None,
    create: str | None = None,
) -> dict[str, Any]:
    """Append an answer to a page as the agent: the question as heading,
    the answer, a source list linking the cited documents (all passages
    when nothing was cited), and ``annotates`` edges to those documents
    (``synthesizes`` on a synthesis page). ``create`` names a page kind to
    create when no page has the slug: a new synthesis page is an answer
    kept as the seed of a write-up across its sources."""
    section, docs = section_of(result)
    model = result.get("model") or "?"
    if result.get("mode") == "open":
        section = (
            "*An open answer: the model's own knowledge beside the library's"
            " cited passages. Not the library's evidence.*\n\n" + section
        )
        saved = _save(con, result, slug, section, docs, model, heading, create)
        store.mark_open_answer(con, int(saved["doc_id"]))
        return saved
    return _save(con, result, slug, section, docs, model, heading, create)


def _save(
    con: sqlite3.Connection,
    result: dict[str, Any],
    slug: str,
    section: str,
    docs: list[int],
    model: str,
    heading: str | None,
    create: str | None,
) -> dict[str, Any]:
    if create and store.get_page(con, store.slugify(slug)) is None:
        title = heading or result.get("question") or slug
        text = f"# {title}\n\n{section}\n"
        return store.write_page(
            con,
            slug,
            text,
            title=title,
            kind=create,
            author="agent",
            note=f"ask: {model}",
            annotates=docs,
        )
    return store.append_page(
        con,
        slug,
        section,
        heading=heading or result.get("question"),
        author="agent",
        note=f"ask: {model}",
        annotates=docs,
    )
