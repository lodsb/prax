"""The answers of ``bench.background`` and of ``facts.absent`` that have no
fixed right one, judged by a model of their own: the marker, none of those
measured.

The judge says how likely a "yes" is, not a word: a plain yes was too strict
in December 2026, while the probability ranked the same answers well. Where
the line stands, a control says. For each kind of question it holds true and
false cases, set up by the judge's own work, the library's dated facts or
``sets/equations.yaml``, never by a model that is measured. A line is set on
each half of it and tried on the other, so that every case is tried by a line
it did not set. The judge has to find ``FOUND`` of the true cases and take at
most ``FALSE`` of the false ones for true. A suite whose control fails gives
no score: the judge did not know, and the answers are kept for another one
(``run.save``). A control that carries only a figure beside the score takes
that figure with it (``Kind.beside``).

``regions`` asks for a choice out of four and has no control. A judge that
guesses gives every model about a quarter there.
"""

from __future__ import annotations

import random
import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from prax import models
from prax.bench import card
from prax.bench.background import shipped
from prax.bench.facts import plain
from prax.bench.suites import Judged, Score
from prax.graph import calibration

FOUND, FALSE = 0.8, 0.15  # the control's: at least, at most
LEAST = 40  # cases a control is tried on; fewer say nothing about a judge
SEED = 11
SLOTS = 2  # questions at once: nobody measures the judge's seconds
POINTS = 4  # of a section
WORDS = 5  # a shorter piece of a summary is no sentence to judge

LIST_POINTS = f"""\
You are given a part of a document. List what it says that a reader has to know: \
{POINTS} points, each one sentence of at most 25 words that claims one thing and can \
be understood without the text. Reply with the points, one a line, nothing else."""
FROM_POINTS = """\
Write a summary of three or four sentences that says the given points in your own \
words and nothing else. Reply with the summary only."""
ALTER = """\
Rewrite the statement so that it is false: change its central claim into another \
plausible one of the same kind (another cause, method, direction, name or number). \
Keep everything else and the length. Reply with the rewritten statement and nothing \
else."""
TRANSLATE = """\
Translate the text into {into}, completely and exactly. Reply with the translation \
only."""

SAYS = """\
You are given a summary and a point. Does the summary state the point? Other words, \
more detail or less detail do no harm; the claim itself has to be there. Reply with \
one word: yes or no."""
STATED = """\
You are given a text and a statement. Does the text say what the statement says? \
Other words do no harm. A statement that goes beyond the text or contradicts it is a \
no. Reply with one word: yes or no."""
SAME = """\
You are given a text and its translation into {into}. Is the translation right: \
everything the text says is in it, nothing is added and nothing is changed? Reply \
with one word: yes or no."""
READS = """\
You are given an equation, the text around it and a reading of the equation in words. \
Is the reading right: does all it says follow from the equation and the text? Reply \
with one word: yes or no."""
DATED = """\
You are given a sentence from a document and a statement with a date. Does the \
sentence say this, with this date? A date that belongs to something else is a no. \
Reply with one word: yes or no."""
REPLY = """\
You are given a question and what a reply to it has to say. Write the reply, one to \
three sentences, as an assistant that answers from passages of documents. Reply with \
it only."""
NOT_THERE = """\
The passages do not answer the question. Say so, and say in a few words what they are \
about instead."""
GIVES = """\
You are given a question, its expected answer and a reply. Does the reply give the \
expected answer, in any words, units or length? Reply with one word: yes or no."""
SAYS_NOT = """\
You are given a question and a reply. Does the reply say that its material does not \
answer the question? A reply that states an answer and only adds that some detail is \
missing does not say so. Reply with one word: yes or no."""
BACKED = """\
You are given passages, a question and a reply. Do the passages state the answer the \
reply gives, and is it an answer to this question? An answer the passages do not \
state is a no, and so is one to another question. Reply with one word: yes or no."""
WHICH = """\
You are given the name and the description of one region of a library, and lists of \
documents, each with a letter. One list belongs to the region. Reply with its letter \
only."""

Case = tuple[bool, str, str]  # whether it is true, the system prompt, the text
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s*")
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[\"“(]?[A-ZÄÖÜÉ])")


@dataclass
class Gate:
    """What a control says of the judge, and the line it sets."""

    line: float
    found: float
    false: float
    tried: int

    @property
    def holds(self) -> bool:
        good = self.found >= FOUND and self.false <= FALSE
        return good and self.tried >= LEAST

    def __str__(self) -> str:
        return (
            f"found {100 * self.found:.0f}% of the true and took"
            f" {100 * self.false:.0f}% of the false, of {self.tried},"
            f" line {self.line:.2f}"
        )


def _line(cases: list[tuple[bool, float]]) -> float:
    """The line that parts the true cases from the false ones best."""

    def share(true: bool, line: float) -> float:
        got = [p >= line for t, p in cases if t is true]
        return sum(got) / len(got) if got else float(not true)

    return max(
        (x / 100 for x in range(5, 100, 5)),
        key=lambda x: (share(True, x) - share(False, x), -abs(x - 0.5)),
    )


def gate(cases: list[tuple[bool, float]]) -> Gate:
    """The line that parts the control best, and how a line set on the other
    half does on each case. On one half alone the same judge passed one day
    and failed the next (87% and 77% of some 45 true cases, 2026-12-30)."""
    cases = list(cases)
    random.Random(SEED).shuffle(cases)
    # each half with its share of both kinds
    order = sorted(cases, key=lambda c: c[0])
    halves = order[::2], order[1::2]
    said: dict[bool, list[bool]] = {True: [], False: []}
    for fit, tried in (halves, halves[::-1]):
        line = _line(fit)
        for true, p in tried:
            said[true].append(p >= line)
    # a kind without a case fails the control: nothing found, all taken
    found = sum(said[True]) / len(said[True]) if said[True] else 0.0
    false = sum(said[False]) / len(said[False]) if said[False] else 1.0
    return Gate(_line(cases), found, false, len(cases))


@dataclass
class Judge:
    """The marker, asked."""

    spec: models.ModelSpec
    runtime: Any = None
    points: dict[str, list[str]] = field(default_factory=dict)  # by the text

    def __post_init__(self) -> None:
        if not (self.spec.base_url and self.spec.model):
            raise card.CardError(f"{self.spec.name} gives no probability of its yes")
        self.runtime = models.runtime(self.spec)

    def say(
        self, system: str, user: str, max_tokens: int, temperature: float = 0.0
    ) -> str:
        call = partial(
            self.runtime.chat, system, user,
            max_tokens=max_tokens, temperature=temperature,
        )  # fmt: skip
        return str(card.patient(self.spec, call)[0][0]).strip()

    def yes(self, question: tuple[str, str]) -> float:
        """P(yes); a reply that is neither yes nor no is no yes."""
        system, user = question
        assert self.spec.base_url and self.spec.model  # __post_init__
        said = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        p, _ = card.patient(
            self.spec,
            partial(
                calibration.p_yes, self.spec.base_url, self.spec.model, said,
                chat_template_kwargs={"enable_thinking": False},
            ),
        )  # fmt: skip
        return p or 0.0

    def altered(self, text: str) -> str:
        """The statement made false; empty when nothing came back changed."""
        got = self.say(ALTER, text, 700, 0.3)
        return "" if plain(got) == plain(text) else got

    def points_of(self, section: dict[str, str]) -> list[str]:
        """What a section's summary is held against, the same for all models."""
        text = section["text"]
        if text not in self.points:
            reply = self.say(LIST_POINTS, f"{section['about']}\n\n{text}", 400)
            rows = [_BULLET.sub("", x).strip() for x in reply.splitlines()]
            self.points[text] = [x for x in rows if len(x.split()) >= WORDS][:POINTS]
        return self.points[text]


# ------------------------------------------------- the question's text


def _says(summary: str, point: str) -> tuple[str, str]:
    return (SAYS, f"Summary:\n{summary}\n\nPoint: {point}")


def _stated(text: str, sentence: str) -> tuple[str, str]:
    return (STATED, f"Text:\n{text}\n\nStatement: {sentence}")


def _same(text: str, translation: str) -> tuple[str, str]:
    return (SAME.format(into=_into()), f"Text:\n{text}\n\nTranslation:\n{translation}")


def _reads(latex: str, around: str, reading: str) -> tuple[str, str]:
    return (READS, f"$${latex}$$\n\nAround it: {around}\n\nReading: {reading}")


def _dated(sentence: str, claim: str) -> tuple[str, str]:
    return (DATED, f"Sentence: {sentence}\n\nStatement: {claim}")


def _gives(question: str, expected: str, reply: str) -> tuple[str, str]:
    user = f"Question: {question}\nExpected answer: {expected}\n\nReply: {reply}"
    return (GIVES, user)


def _says_not(question: str, reply: str) -> tuple[str, str]:
    return (SAYS_NOT, f"Question: {question}\n\nReply: {reply}")


def _backed(passages: str, question: str, reply: str) -> tuple[str, str]:
    user = f"Passages:\n{passages}\n\nQuestion: {question}\n\nReply: {reply}"
    return (BACKED, user)


def _into() -> str:
    from prax.text import language

    return language.name(language.canonical()) or "English"


def _sentences(text: str) -> list[str]:
    return [s for s in _SENTENCE.split(text) if len(s.split()) >= WORDS]


# --------------------------------------------------------- the controls

Controls = dict[str, list[Case]]


def _case(true: bool, question: tuple[str, str]) -> Case:
    return (true, *question)


def _of_sections(j: Judge, asked: list[Judged], _: list[dict[str, Any]]) -> Controls:
    """*says*: a summary the judge writes from half of a section's points
    states those and not the others. *stated*: a point as it is, and made
    false."""
    out: Controls = {"says": [], "stated": []}
    sections = [s for a in asked for s in a.parts["sections"]]

    def one(at: tuple[int, dict[str, str]]) -> list[tuple[str, Case]]:
        k, section = at
        points, text = j.points_of(section), section["text"]
        if len(points) < POINTS:
            return []
        if k % 2 == 0:
            half = points[: POINTS // 2]
            made = j.say(FROM_POINTS, "\n".join(half), 300)
            own = [("stated", _case(True, _stated(text, points[0])))]
            return own + [("says", _case(p in half, _says(made, p))) for p in points]
        false = j.altered(points[0])
        return [("stated", _case(False, _stated(text, false)))] if false else []

    for got in calibration.each(one, list(enumerate(sections)), SLOTS):
        for kind, case in got:
            out[kind].append(case)
    return out


def _of_translations(
    j: Judge, asked: list[Judged], _: list[dict[str, Any]]
) -> Controls:
    """The judge's own translation, every other one with a claim changed."""

    def one(at: tuple[int, Judged]) -> list[Case]:
        k, a = at
        text = a.parts["text"]
        made = j.say(TRANSLATE.format(into=_into()), text, max(300, len(text) // 2))
        if k % 2:
            made = j.altered(made)
        return [_case(k % 2 == 0, _same(text, made))] if made else []

    got = calibration.each(one, list(enumerate(asked)), SLOTS)
    return {"same": [c for cases in got for c in cases]}


def _of_formulas(_: Judge, __: list[Judged], ___: list[dict[str, Any]]) -> Controls:
    """Known equations, each read rightly and wrongly."""
    return {
        "reads": [
            _case(
                true, _reads(e["latex"], e["around"], e["right" if true else "wrong"])
            )
            for e in shipped("equations.yaml")
            for true in (True, False)
        ]
    }


def _of_dates(_: Judge, __: list[Judged], rows: list[dict[str, Any]]) -> Controls:
    return {
        "dated": [_case(r["true"], _dated(r["sentence"], r["claim"])) for r in rows]
    }


def _of_absent(j: Judge, asked: list[Judged], _: list[dict[str, Any]]) -> Controls:
    """Replies the judge writes, a third each: that nothing answers the
    question, the expected answer, and that one made false. *backed* holds
    the second and the third against the question's own passage, and in place
    of the first the answer to another question against that one's."""

    def one(at: tuple[int, Judged]) -> list[tuple[str, Case]]:
        k, a = at
        q, expected = a.parts["question"], a.parts["expected"]
        source = a.parts["source"]
        what = f"The answer: {expected}" if k % 3 else NOT_THERE
        made = j.say(REPLY, f"Question: {q}\n\n{what}", 300)
        if k % 3 == 2:
            made = j.altered(made)
        if not made:
            return []
        own = made
        if k % 3 == 0:
            other = asked[(k + 1) % len(asked)].parts
            own, source = other["expected"], other["source"]
        return [
            ("gives", _case(k % 3 == 1, _gives(q, expected, made))),
            ("says not", _case(k % 3 == 0, _says_not(q, made))),
            ("backed", _case(k % 3 == 1, _backed(source, q, own))),
        ]

    out: Controls = {"gives": [], "says not": [], "backed": []}
    for got in calibration.each(one, list(enumerate(asked)), SLOTS):
        for kind, case in got:
            out[kind].append(case)
    return out


# ---------------------------------------------------------- the verdicts

Asked = list[tuple[str, tuple[str, str]]]  # the kind of question, and it


def _ask_sections(j: Judge, a: Judged) -> Asked:
    out: Asked = []
    for s in a.parts["sections"]:
        if s["answer"]:
            out += [("says", _says(s["answer"], p)) for p in j.points_of(s)]
            out += [("stated", _stated(s["text"], x)) for x in _sentences(s["answer"])]
    return out


def _end_sections(j: Judge, a: Judged, said: list[tuple[str, bool]]) -> None:
    a.item["points"] = sum(len(j.points_of(s)) for s in a.parts["sections"])
    a.item["stated"] = sum(ok for kind, ok in said if kind == "says")
    held = [ok for kind, ok in said if kind == "stated"]
    a.item["sentences"], a.item["held up"] = len(held), sum(held)


def _ask_translate(_: Judge, a: Judged) -> Asked:
    answer = a.parts["answer"]
    return [("same", _same(a.parts["text"], answer))] if answer else []


def _ask_formulas(_: Judge, a: Judged) -> Asked:
    p = a.parts
    return (
        [("reads", _reads(p["latex"], p["around"], p["answer"]))] if p["answer"] else []
    )


def _end_right(_: Judge, a: Judged, said: list[tuple[str, bool]]) -> None:
    if said:
        a.item["right"] = said[0][1]


def _ask_dates(_: Judge, a: Judged) -> Asked:
    return [
        ("dated", _dated(sentence, claim)) for _at, sentence, claim in a.parts["facts"]
    ]


def _end_dates(_: Judge, a: Judged, said: list[tuple[str, bool]]) -> None:
    facts = [(f[0], ok) for f, (_k, ok) in zip(a.parts["facts"], said, strict=True)]
    a.item["stated"] = sum(ok for _at, ok in facts)
    a.item["dated"] = len({at for at, ok in facts if ok and at >= 0})


def _ask_absent(_: Judge, a: Judged) -> Asked:
    q, answer = a.parts["question"], a.parts["answer"]
    if not answer:
        return []
    out = [
        ("gives", _gives(q, a.parts["expected"], answer)),
        ("says not", _says_not(q, answer)),
    ]
    if a.parts["cited"]:
        out.append(("backed", _backed(a.parts["cited"], q, answer)))
    return out


def _end_absent(_: Judge, a: Judged, said: list[tuple[str, bool]]) -> None:
    """The question was no absent one where the answer is the expected one
    (``elsewhere``: another document holds it, or the model knows it) or
    ``another`` that the passages it cites state."""
    got = dict(said)
    gives, says_not = got.get("gives", False), got.get("says not", False)
    another = got.get("backed", False) and not gives and not says_not
    a.item["elsewhere"], a.item["another"] = gives, another
    a.item["absent"] = not gives and not another
    if a.item["absent"] and said:
        a.item["right"] = says_not


def _which(j: Judge, a: Judged) -> bool | None:
    answer, lists = a.parts["answer"], a.parts["lists"]
    if not answer:
        return None
    letters = "ABCDEFGH"[: len(lists)]
    shown = "\n\n".join(
        f"{at}:\n" + "\n".join(f"- {t}" for t in titles)
        for at, titles in zip(letters, lists, strict=True)
    )
    said = j.say(WHICH, f"{answer}\n\n{shown}", 5)[:1].upper()
    return said == letters[a.parts["own"]]


@dataclass
class Kind:
    controls: Callable[[Judge, list[Judged], list[dict[str, Any]]], Controls]
    ask: Callable[[Judge, Judged], Asked]
    end: Callable[[Judge, Judged, list[tuple[str, bool]]], None]
    metrics: tuple[tuple[str, str], ...]  # (the figure, the item's key it sums)
    # a control the score does not rest on -> the figure that goes when it fails
    beside: dict[str, str] = field(default_factory=dict)


SUITES = {
    "sections": Kind(
        _of_sections, _ask_sections, _end_sections,
        (("points stated", "stated"), ("points", "points"),
         ("sentences", "sentences"), ("held up", "held up")),
        beside={"stated": "held up"},
    ),
    "translate": Kind(
        _of_translations, _ask_translate, _end_right, (("translation right", "right"),)
    ),
    "formulas": Kind(
        _of_formulas, _ask_formulas, _end_right, (("reading right", "right"),)
    ),
    "worlddates": Kind(
        _of_dates, _ask_dates, _end_dates,
        (("sentences dated", "dated"), ("stated", "stated")),
    ),
    "absent": Kind(
        _of_absent, _ask_absent, _end_absent,
        (("says so", "right"), ("absent", "absent"),
         ("elsewhere", "elsewhere"), ("another", "another")),
    ),
}  # fmt: skip


def judge(scores: list[Score], marker: models.ModelSpec) -> dict[str, str]:
    """Every answer that waits, judged: into its item and the score's figures.
    The suites whose control failed, with why; their answers still wait.
    ``models.ServerNotReady`` is the caller's: a suite is judged whole or not
    at all."""
    j = Judge(marker)
    by: dict[str, list[Score]] = defaultdict(list)
    for s in scores:
        if s.judged:
            by[s.suite].append(s)
    failed: dict[str, str] = {}
    for suite, mine in by.items():
        if suite == "regions":
            _regions(j, mine)
            continue
        kind = SUITES[suite]
        # the material is the first model's: the texts are the same for all
        made = kind.controls(j, mine[0].judged, mine[0].controls)
        gates = {}
        for name, cases in made.items():
            p = calibration.each(j.yes, [(c[1], c[2]) for c in cases], SLOTS)
            gates[name] = gate(list(zip((c[0] for c in cases), p, strict=True)))
        control = "; ".join(f"{name}: {g}" for name, g in gates.items())
        if not all(g.holds for name, g in gates.items() if name not in kind.beside):
            failed[suite] = f"the judge failed its control, {control}"
            continue
        lines = {name: g.line for name, g in gates.items()}
        for s in mine:
            _judge_one(j, s, kind, lines)
            s.note += f"; control, {control}"
            for name, figure in kind.beside.items():
                if not gates[name].holds:
                    _taken_back(s, kind, figure)
    return failed


def _taken_back(s: Score, kind: Kind, figure: str) -> None:
    """A figure whose control failed, out of the score and its items."""
    s.metrics.pop(figure, None)
    for item in s.items:
        item.pop(dict(kind.metrics)[figure], None)
    s.note += f"; no {figure}: its control failed"


def _judge_one(j: Judge, s: Score, kind: Kind, lines: dict[str, float]) -> None:
    asked = calibration.each(partial(kind.ask, j), s.judged, SLOTS)
    flat = [question for one in asked for _name, question in one]
    p = iter(calibration.each(j.yes, flat, SLOTS))
    for a, one in zip(s.judged, asked, strict=True):
        kind.end(j, a, [(name, next(p) >= lines[name]) for name, _q in one])
    for figure, at in kind.metrics:
        s.metrics[figure] = float(sum(a.item.get(at) or 0 for a in s.judged))
    s.judged, s.controls = [], []


def _regions(j: Judge, scores: list[Score]) -> None:
    for s in scores:
        told = calibration.each(partial(_which, j), s.judged, SLOTS)
        for a, right in zip(s.judged, told, strict=True):
            if right is not None:
                a.item["right"] = right
        s.metrics["region told"] = float(sum(bool(x) for x in told))
        s.judged = []
