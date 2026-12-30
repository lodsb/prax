"""How sure a bench is: what each item came to, the range a score stands in,
and whether two models differ on the same items by more than chance.

Everything here is a pure function of the per-item results a run keeps
(``run.save``), so an old report can be read again (``prax bench --compare``).

An item is a question or a document. Its answers in repeated runs
(``Options.repeat``) are averaged first: a model asked the same question
three times has answered one question, not three. Two models are compared
over the items both were asked:

- the range (95%) of a score with one point an item is Wilson's; of one with
  several (an extraction's facts) and of every difference, a bootstrap over
  the items, with a fixed seed;
- the chance of a difference this large between equal models is the sign-flip
  test, exact: each item's difference could as well have been the other way
  round. With one yes or no an item it is McNemar's exact test. A bootstrap
  alone is too sure where few items differ;
- a report makes many comparisons, so each chance is corrected for their
  number (Holm).

The verdict is ``better`` or ``worse`` when the corrected chance is under
``ALPHA``, ``same`` when the whole range of the difference lies within
``CLOSE``, and ``open`` when the items are too few to say either.
"""

from __future__ import annotations

import math
import random
from collections import Counter, defaultdict
from collections.abc import Hashable, Iterable
from dataclasses import dataclass, field
from statistics import NormalDist
from typing import Any

from prax.bench.suites import Score

ALPHA = 0.05
CLOSE = 0.05  # a difference of less than this share decides nothing in practice
Z = 1.959964  # 95%, two-sided
POWER = 0.8  # how often a difference of CLOSE is to be found (``needed``)
DRAWS = 4000
SEED = 7

# What an item can come to. ``wrong`` contradicts the reference; ``other``
# differs from it and may still hold (another passage, a fact the reference
# reader left out); ``none`` is no answer.
KINDS = ("right", "wrong", "other", "none", "failed")

_QUOTE = {"stands": "right", "not there": "wrong", "number": "wrong",
          "no quote": "none", "short": "none", "failed": "failed"}  # fmt: skip


# the suites of ``bench.background`` whose items have several parts:
# (what the item got, out of what)
_PARTS = {"worlddates": ("dated", "sentences"), "sections": ("stated", "points"),
          "types": ("typed", "facts")}  # fmt: skip
_YES_NO = ("names", "translate", "regions", "formulas")
MET = 0.8  # the F1 from which a transcript's sentences count as right


def _part(suite: str, item: dict[str, Any]) -> tuple[float, float, str] | None:
    got, of = _PARTS[suite]
    total = float(item.get(of) or 0)
    if not total:
        return None  # nothing to be right about
    if item.get("error"):
        return (0.0, total, "failed")
    earned = float(item.get(got) or 0)
    if earned:
        kind = "right"
    elif suite == "worlddates":  # kept facts, and none its sentence states
        kind = "wrong" if item.get("kept") else "none"
    elif suite == "sections":
        kind = "other" if item.get("sentences") else "none"
    else:
        kind = "wrong" if item.get("answered") else "none"
    return (earned, total, kind)


def outcome(suite: str, item: dict[str, Any]) -> tuple[float, float, str] | None:
    """What an item earned, out of how much, and its kind (``KINDS``); None
    for a suite a person grades and an answer nobody marked."""
    if suite in _PARTS:
        return _part(suite, item)
    if item.get("error"):
        return (0.0, float(item.get("reference", 1)), "failed")
    if suite == "dates":
        date = item.get("date")
        kind = (
            "none" if not date else
            "right" if date[:4] == item["gold"][:4] else "wrong"
        )  # fmt: skip
    elif suite == "absent":
        if not item.get("absent"):
            return None  # the library answers it after all; or nobody judged it
        kind = {True: "right", False: "other"}.get(item.get("right", ""), "none")
    elif suite == "titles" or suite in _YES_NO:
        kind = {True: "right", False: "wrong"}.get(item.get("right", ""), "none")
    elif suite == "extract":
        said = "other" if item["triples"] else "none"
        kind = "right" if item["in common"] else said
        return (float(item["in common"]), float(item["reference"]), kind)
    elif suite == "ask":
        silent = item.get("cites") == 0
        kind = "right" if item["match"] else "none" if silent else "other"
    elif suite == "pairs":
        kind = item["settled"]
    elif suite == "transcripts":
        met = item.get("f1")
        if met is None:
            return (0.0, 1.0, "none")
        return (float(met), 1.0, "right" if met >= MET else "other")
    elif suite == "quote":
        kind = _QUOTE[item["quote"]]
    elif suite == "again":
        looked = "search" in (item.get("moves") or [])
        kind = "right" if item["found"] else "other" if looked else "none"
    elif suite == "reads":
        mark = item.get("found")
        if mark is None:
            return None
        kind = mark if mark in KINDS else "failed"
    else:
        return None
    return (float(kind == "right"), 1.0, kind)


@dataclass
class Tally:
    """A model's items in one suite, over all runs and parts of it."""

    suite: str
    model: str
    earned: dict[Hashable, float] = field(default_factory=dict)  # an item's mean
    out_of: dict[Hashable, float] = field(default_factory=dict)
    kinds: Counter[str] = field(default_factory=Counter)  # answers, not items
    seconds: list[float] = field(default_factory=list)  # an answer's
    runs: int = 0

    @property
    def value(self) -> float:
        return sum(self.earned.values())

    @property
    def total(self) -> float:
        return sum(self.out_of.values())

    @property
    def share(self) -> float:
        return self.value / self.total if self.total else 0.0


def key(suite: str, item: dict[str, Any]) -> Hashable:
    """An item's identity in every run: the question of its set (two sets
    both have a question 0) or the document."""
    if suite == "ask":
        return (item.get("set", ""), item["q"])
    at: Hashable = item["q"] if "q" in item else item["doc"]
    return at


def tally(scores: Iterable[Score]) -> list[Tally]:
    """The scores of a suite and a model as one, in the order they come."""
    out: dict[tuple[str, str], Tally] = {}
    earned: dict[tuple[str, str], dict[Hashable, list[float]]] = {}
    for s in scores:
        at = (s.suite, s.model)
        for item in s.items:
            got = outcome(s.suite, item)
            if got is None:
                continue
            t = out.setdefault(at, Tally(s.suite, s.model))
            k = key(s.suite, item)
            earned.setdefault(at, defaultdict(list))[k].append(got[0])
            t.out_of[k] = got[1]
            t.kinds[got[2]] += 1
            if "s" in item:
                t.seconds.append(float(item["s"]))
    for at, t in out.items():
        t.earned = {k: sum(v) / len(v) for k, v in earned[at].items()}
        t.runs = max(len(v) for v in earned[at].values())
    return list(out.values())


def wilson(share: float, n: int) -> tuple[float, float]:
    """The 95% range of a share seen in ``n`` items."""
    if n == 0:
        return (0.0, 1.0)
    z2 = Z * Z / n
    mid = (share + z2 / 2) / (1 + z2)
    half = Z * math.sqrt(share * (1 - share) / n + z2 / (4 * n)) / (1 + z2)
    return (max(0.0, mid - half), min(1.0, mid + half))


def _bootstrap(rows: list[tuple[float, float]]) -> tuple[float, float]:
    """The 95% range of ``sum(first) / sum(second)`` over drawn rows."""
    rng = random.Random(SEED)
    got = []
    for _ in range(DRAWS):
        drawn = rng.choices(rows, k=len(rows))
        total = sum(o for _, o in drawn)
        got.append(sum(e for e, _ in drawn) / total if total else 0.0)
    got.sort()
    return (got[int(DRAWS * 0.025)], got[int(DRAWS * 0.975) - 1])


def spread(t: Tally) -> tuple[float, float]:
    """The 95% range of a tally's share."""
    if all(o == 1 for o in t.out_of.values()):
        return wilson(t.share, len(t.out_of))
    return _bootstrap([(t.earned[k], t.out_of[k]) for k in t.earned])


def chance(differences: list[float]) -> float:
    """How often equal models would differ by this much or more in sum, each
    item's difference as likely to fall the other way (the exact sign-flip
    test)."""
    # whole numbers: thirds, quarters and fifths of a point add up exactly
    whole = [round(d * 840) for d in differences]
    seen = abs(sum(whole))
    sums: dict[int, float] = {0: 1.0}
    for step in whole:
        if step:
            new: dict[int, float] = defaultdict(float)
            for at, p in sums.items():
                new[at + step] += p / 2
                new[at - step] += p / 2
            sums = new
    return min(1.0, sum(p for at, p in sums.items() if abs(at) >= seen))


@dataclass
class Compared:
    """``other`` against ``base`` on the items both were asked."""

    suite: str
    base: str
    other: str
    n: int
    difference: float  # of the share, other less base
    low: float
    high: float
    p: float  # the chance, not yet corrected
    corrected: float = 1.0
    variance: float = 0.0  # of an item's difference, in average items
    among: int = 1  # comparisons corrected for

    @property
    def needed(self) -> int:
        """Items that would show a difference of ``CLOSE`` four times in five,
        when it has to stand against the other comparisons too."""
        z = NormalDist().inv_cdf(1 - ALPHA / 2 / self.among)
        reach = z + NormalDist().inv_cdf(POWER)
        return math.ceil(reach**2 * self.variance / CLOSE**2)

    @property
    def verdict(self) -> str:
        if self.corrected < ALPHA:
            return "better" if self.difference > 0 else "worse"
        # among n items without a difference, up to 3/n may still have one
        if self.n * CLOSE >= 3 and self.low > -CLOSE and self.high < CLOSE:
            return "same"
        return "open"


def compare(base: Tally, other: Tally) -> Compared:
    both = [k for k in base.earned if k in other.earned]
    out = Compared(base.suite, base.model, other.model, len(both), 0.0, 0.0, 0.0, 1.0)
    total = sum(base.out_of[k] for k in both)
    if not total:
        return out
    differences = [other.earned[k] - base.earned[k] for k in both]
    out.difference = sum(differences) / total
    out.low, out.high = _bootstrap(
        [(d, base.out_of[k]) for d, k in zip(differences, both, strict=True)]
    )
    out.p = chance(differences)
    # the spread of an item's difference, in shares of an average item
    each = total / len(both)
    left = [
        (d - out.difference * base.out_of[k]) / each
        for d, k in zip(differences, both, strict=True)
    ]
    out.variance = sum(x * x for x in left) / len(both)
    return out


def corrected(compared: list[Compared]) -> list[Compared]:
    """Holm's correction over all of them, written into each."""
    held = 0.0
    ranked = sorted(compared, key=lambda c: c.p)
    for i, c in enumerate(ranked):
        held = max(held, min(1.0, c.p * (len(ranked) - i)))
        c.corrected, c.among = held, len(ranked)
    return compared
