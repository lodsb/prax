"""The jobs that run in the background, as suites: each asks the model what
the step asks, with the step's prompt, parser and checks.

=========== ============= =========================================== =======
suite       step          right is                                    judge
=========== ============= =========================================== =======
pairs       adjudicate    settled at ``SURE`` as the person decided   no
worlddates  worlddates    a dated sentence with a kept fact it states yes
names       vocabulary    one of the accepted names (sets/names.yaml) no
translate   summaries     complete, nothing added, nothing changed    yes
sections    sections      the points of a section its summary states  yes
regions     communities   its own documents are told by its text      yes
types       typing        both ends typed as the reference reader did no
formulas    formulas      the reading follows from the equation       yes
transcripts polish        F1 of the sentence ends                     no
=========== ============= =========================================== =======

The items are drawn from the library with the run's seed: open documents
only. Two suites show names of the graph that may come from a personal
document (``pairs``, ``regions``), so a paid or hosted model is not asked
those. What has no fixed answer waits for the marker
(``prax.bench.judging``), which is no model of the run.
"""

from __future__ import annotations

import random
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from importlib import resources
from typing import Any, TypeVar

import yaml

from prax import models, store
from prax.bench import card
from prax.bench.suites import Judged, Options, Score, Skipped, set_file

T = TypeVar("T")

# items a suite asks, where ``Options.jobs`` names no number: what the
# comparison of 2026-12-29 had (docs/howto.md)
SIZES = {
    "pairs": 1000, "worlddates": 250, "names": 1000, "translate": 100,
    "sections": 60, "regions": 80, "types": 60, "formulas": 100,
    "transcripts": 80,
}  # fmt: skip
SURE = 0.95  # a pair is settled past it, on either side
FOLDS = 5  # of the pairs: each is judged by a fit that did not see it
LEAST_PAIRS = 40  # fewer give no fit worth the name
FACTS = 5  # of a document, for its types
SECTIONS = 3  # of a document
LISTS = 4  # of documents, one of them the region's
CONTROLS = 120  # dated facts for the judge's control


def set_of_names() -> dict[str, str]:
    return dict(shipped("names.yaml"))


def shipped(name: str) -> Any:
    """A set that comes with prax: general knowledge, no library's text."""
    path = resources.files("prax.bench").joinpath("sets", name)
    return yaml.safe_load(path.read_text(encoding="utf-8"))


@dataclass
class _Run:
    """One suite asking one model."""

    s: Score
    spec: models.ModelSpec
    runtime: Any

    def ask(self, item: dict[str, Any], call: Callable[[], T]) -> T | None:
        """The answer, its seconds added to the item's; None when it failed,
        which the item says. An item may be asked more than once."""
        if not any(item is i for i in self.s.items):
            self.s.items.append(item)
            self.s.n += 1
        try:
            got, seconds = card.patient(self.spec, call)
        except models.ServerNotReady:
            raise  # the card went away for good: the run's, not the item's
        except Exception as exc:  # noqa: BLE001 - one answer's failure, counted
            item["error"] = type(exc).__name__  # its text may hold the library's
            self.s.metrics["failed"] = self.s.metrics.get("failed", 0.0) + 1
            return None
        self.s.seconds += seconds
        item["s"] = round(item.get("s", 0.0) + seconds, 2)
        return got

    def none(self) -> None:
        self.s.off_format += 1


def _start(
    suite: str, spec: models.ModelSpec, o: Options, primary: str, of: str = ""
) -> _Run:
    if o.confirm:
        raise Skipped("no questions are kept aside for it")
    if suite in JUDGED and not o.marker:
        raise Skipped("it needs a judge: --marker MODEL, one that is not measured")
    s = Score(suite, spec.name, 0, primary, of=of)
    s.metrics = {primary: 0.0}
    if suite in JUDGED:
        s.note = f"by {o.marker}"
    return _Run(s, spec, models.runtime(spec))


def _size(suite: str, o: Options) -> int:
    return o.jobs or SIZES[suite]


def _rng(o: Options, *what: Any) -> random.Random:
    return random.Random("-".join(map(str, (o.seed, *what))))


def _drawn(rows: list[T], suite: str, o: Options) -> list[T]:
    rows = list(rows)
    _rng(o, suite).shuffle(rows)
    return rows


def _title(con: sqlite3.Connection, doc: int) -> str:
    return store.document_titles(con, [doc]).get(doc) or ""


def _at_home(spec: models.ModelSpec) -> None:
    if spec.paid or spec.server == "hosted":
        raise Skipped("the graph's names may come from personal documents")


def _enough(rows: list[T], what: str) -> list[T]:
    if not rows:
        raise Skipped(f"the library holds no {what}")
    return rows


# --------------------------------------------------------------- pairs


def pairs(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    """The pairs of names a person decided, asked as the adjudicator asks
    them. ``pairs.yaml`` in the sets may list entities whose decisions were
    not a person's (``without``)."""
    from prax.graph import calibration, ontology, resolution

    run = _start("pairs", spec, o, "settled right")
    _at_home(spec)
    if spec.kind != "openai" or not (spec.base_url and spec.model):
        raise Skipped(f"{spec.name} gives no probability of its answers")
    out: set[int] = set()
    if (o.sets / "pairs.yaml").is_file():
        out = {int(i) for i in set_file(o, "pairs.yaml").get("without") or []}
    types = ontology.current().entity_types
    have = [
        r
        for r in store.pairs_decided(con)
        if r["type"] in types and r["a"] not in out and r["b"] not in out
    ]
    if len(have) < LEAST_PAIRS:
        raise Skipped(f"a person decided {len(have)} pairs, {LEAST_PAIRS} are needed")
    asked = _drawn(have, "pairs", o)[: _size("pairs", o)]
    known: list[tuple[dict[str, Any], bool]] = []
    for r in asked:
        prompt = resolution.local_prompt(r["type"], r["name_a"], r["name_b"])
        item: dict[str, Any] = {"q": f"{r['a']}-{r['b']}"}
        p = run.ask(
            item,
            partial(
                calibration.p_yes, spec.base_url, spec.model,
                [{"role": "user", "content": prompt}],
            ),
        )  # fmt: skip
        if p is None:
            item["settled"] = "none"
            if "error" not in item:
                run.none()
            continue
        item["p"] = p
        known.append((item, bool(r["same"])))
    settle(known)
    for kind in ("right", "wrong"):
        run.s.metrics[f"settled {kind}"] = float(
            sum(i["settled"] == kind for i, _ in known)
        )
    run.s.metrics["agree"] = float(sum(i["agrees"] for i, _ in known))
    return run.s


def settle(known: list[tuple[dict[str, Any], bool]]) -> None:
    """What each pair comes to, into its item: ``settled`` right, wrong or
    none, by a Platt fit on the other folds. The model's own fit, since a
    probability means something else in every model."""
    from prax.graph import calibration

    for k in range(FOLDS):
        rest = [x for i, x in enumerate(known) if i % FOLDS != k]
        if not rest:
            continue
        fit = calibration.fit_platt(
            [i["p"] for i, _ in rest], [int(y) for _, y in rest]
        )
        for item, same in known[k::FOLDS]:
            p = fit(item["p"])
            item["agrees"] = (p >= 0.5) == same
            sure = p >= SURE or p <= 1 - SURE
            said = "right" if item["agrees"] else "wrong"
            item["settled"] = said if sure else "none"
    for item, _ in known:  # a single pair has no other fold
        item.setdefault("agrees", False)
        item.setdefault("settled", "none")


# ---------------------------------------------------------- worlddates


def worlddates(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    """Dated facts, read and checked as the step does; those it would keep
    (``worlddates.supported_line``) go to the judge with their sentence."""
    from prax.graph import lineformat, ontology
    from prax.graph import worlddates as reading

    run = _start("worlddates", spec, o, "sentences dated", "sentences")
    onto, line = ontology.current(), reading.supported_line()
    run.s.metrics |= {"sentences": 0.0, "kept": 0.0}
    run.s.controls = dated_controls(con, o)
    for doc in _drawn(store.documents_holding(con, kind="text"), "worlddates", o):
        if run.s.n >= _size("worlddates", o):
            break
        said = reading.sentences(store.text_chunks(con, doc))
        if not said:
            continue
        item: dict[str, Any] = {"q": doc, "doc": doc, "sentences": len(said)}
        run.s.metrics["sentences"] += len(said)
        got = run.ask(
            item,
            partial(
                run.runtime.chat, reading.system_prompt(onto),
                reading.user_message(_title(con, doc), said),
                grammar=reading.grammar(onto), max_tokens=1200, temperature=0.0,
            ),
        )  # fmt: skip
        parts: dict[str, Any] = {"facts": []}
        if got is not None:
            for t in reading.checked(
                list(lineformat.parse(got[0]).triples), said, onto
            ):
                sentence = reading.sentence_of(t, said)
                claim = reading.statement(t, onto)
                p, seconds = card.patient(
                    spec, partial(reading.supported, run.runtime, sentence, claim)
                )
                run.s.seconds += seconds
                item["s"] = round(item["s"] + seconds, 2)
                if p is not None and p >= line:
                    at = said.index(sentence) if sentence in said else -1
                    parts["facts"].append([at, sentence, claim])
        item["kept"] = len(parts["facts"])
        run.s.metrics["kept"] += item["kept"]
        run.s.judged.append(Judged(item, parts))
    _enough(run.s.items, "sentence with a date")
    return run.s


def dated_controls(con: sqlite3.Connection, o: Options) -> list[dict[str, Any]]:
    """Dated facts of the library with their quote, every other one with
    another year: what the judge has to tell apart."""
    from prax.graph import ontology
    from prax.graph import worlddates as reading

    onto = ontology.current()
    out = []
    rows = _drawn(store.facts_read_by(con, reading.PRODUCER, dated=True), "dated", o)
    for k, r in enumerate(rows[:CONTROLS]):
        t = reading.Triple(
            r["src"], r["src_type"], r["rel"], r["dst"], r["dst_type"],
            "EXTRACTED", r["evidence"],
            world_from=r["world_from"] or "", world_to=r["world_to"] or "",
        )  # fmt: skip
        claim, true = reading.statement(t, onto), k % 2 == 0
        if not true:
            moved = another_year(claim)
            if moved == claim:
                continue
            claim = moved
        out.append({"true": true, "sentence": r["evidence"], "claim": claim})
    return out


def another_year(claim: str) -> str:
    """The statement with its last year moved by three or four: the date
    stands at the end, an earlier year may belong to a name."""
    found = list(re.finditer(r"\b(?:1[5-9]|20)\d\d\b", claim))
    if not found:
        return claim
    m = found[-1]
    year = int(m.group(0))
    moved = year + 3 if year % 100 < 90 else year - 4
    return claim[: m.start()] + str(moved) + claim[m.end() :]


# --------------------------------------------------------------- names


def names(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    from prax.graph import vocabulary
    from prax.text import language

    run = _start("names", spec, o, "name right")
    if language.canonical() != "en":
        raise Skipped("its names are written for a library in English")
    asked = named()
    for k, (name, kind, into, accepted) in _drawn(list(enumerate(asked)), "names", o)[
        : _size("names", o)
    ]:
        item: dict[str, Any] = {"q": k}
        got = run.ask(
            item, partial(vocabulary.rename, run.runtime, name, kind, into=into)
        )
        if got is None:
            if "error" not in item:
                run.none()  # the step refuses the reply
            continue
        item["right"] = got.name.strip().casefold() in accepted
        run.s.metrics["name right"] += item["right"]
    return run.s


def named() -> list[tuple[str, str, str | None, set[str]]]:
    """(name, type, the language asked for or None for English, accepted)."""
    out = []
    for key, block in set_of_names().items():
        for row in block.splitlines():
            name, kind, *ok = (x.strip() for x in row.split("|"))
            accepted = ok[0].split(";") if ok else [name]
            into = "de" if key == "into_german" else None
            out.append((name, kind, into, {a.strip().casefold() for a in accepted}))
    return out


# ----------------------------------------------- translate, sections


def translate(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    from prax.text import language
    from prax.writing import summaries

    run = _start("translate", spec, o, "translation right")
    rows = [
        r
        for r in store.summaries_not_in(con, language.canonical())
        if len(r["text"]) > 80
    ]
    asked = _drawn(_enough(rows, "summary in another language"), "translate", o)
    for r in asked[: _size("translate", o)]:
        item: dict[str, Any] = {"q": f"{r['doc']}-{r['lang']}", "doc": r["doc"]}
        got = run.ask(
            item,
            partial(
                summaries.translate, run.runtime, r["text"],
                lang=r["lang"], title=r["title"],
            ),
        )  # fmt: skip
        if got is None and "error" not in item:
            run.none()
        parts = {"text": r["text"], "answer": got.text if got else ""}
        run.s.judged.append(Judged(item, parts))
    return run.s


def sections(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    """An item is a document: three of its sections are summarized."""
    from prax.writing import sections as writing

    run = _start("sections", spec, o, "points stated", "points")
    run.s.metrics |= {"points": 0.0}
    held = store.documents_holding(con, meta="$.sections")
    for doc in _drawn(_enough(held, "document with sections"), "sections", o):
        if run.s.n >= _size("sections", o):
            break
        have = store.document_sections(con, doc)
        if len(have) < SECTIONS:
            continue
        _rng(o, "section", doc).shuffle(have)
        title = _title(con, doc)
        item: dict[str, Any] = {"q": doc, "doc": doc}
        read = []
        for sec in have[:SECTIONS]:
            text = sec["text"][: writing.READ_CHARS]
            got = run.ask(
                item,
                partial(
                    writing.summarize, run.runtime, sec["heading"], text, title=title
                ),
            )
            if got is None and "error" not in item:
                run.none()
            read.append(
                {
                    "about": f"{title}, {sec['heading']}",
                    "text": text,
                    "answer": got.summary if got else "",
                }
            )
        run.s.judged.append(Judged(item, {"sections": read}))
    _enough(run.s.items, f"document with {SECTIONS} sections")
    return run.s


# ------------------------------------------------------------- regions


def regions(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    """A region named and described; the judge then picks its documents out
    of ``LISTS`` lists, the others those of its neighbours first."""
    from prax.graph import communities

    run = _start("regions", spec, o, "region told")
    _at_home(spec)
    hidden = store.hidden_documents(con)
    have = []
    tops = store.list_communities(con, level=0, limit=500)
    for top in tops:
        beneath = store.list_communities(con, level=1, parent=top["id"], limit=500)
        for r in (top, *beneath):
            region = store.community(
                con, r["id"], members=communities.SHOW_MEMBERS, documents=50
            )
            # none in which a personal document is among the first fifty
            if region is None or any(d["id"] in hidden for d in region["documents"]):
                continue
            titles = [{"title": d["title"]} for d in region["documents"] if d["title"]]
            if len(titles) < LISTS:
                continue
            above = str(top["label"] or "") if r is not top else ""
            members = [
                {"name": m["name"], "type": m["type"]} for m in region["members"]
            ]
            have.append(
                {"id": r["id"], "parent": r["parent"], "region": above,
                 "members": members, "documents": titles[: communities.SHOW_DOCUMENTS]}
            )  # fmt: skip
    if len(have) < LISTS:
        raise Skipped("the graph has no regions to tell apart")
    for x in _drawn(have, "regions", o)[: _size("regions", o)]:
        item: dict[str, Any] = {"q": x["id"]}
        got = run.ask(item, partial(communities.summarize, run.runtime, x))
        if got is None and "error" not in item:
            run.none()
        others = [y for y in have if y["id"] != x["id"]]
        rng = _rng(o, "lists", x["id"])
        rng.shuffle(others)
        others.sort(key=lambda y: y["parent"] != x["parent"])
        shown = [x, *others[: LISTS - 1]]
        rng.shuffle(shown)
        parts = {
            "answer": "\n".join(got) if got else "",
            "lists": [[d["title"] for d in y["documents"]] for y in shown],
            "own": shown.index(x),
        }
        run.s.judged.append(Judged(item, parts))
    return run.s


# --------------------------------------------------------------- types


def types(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    """Facts of the reader ``extract.yaml`` names, their ends' types taken
    away: does the model type both ends as that reader did?"""
    from prax.graph import typing_pass

    run = _start("types", spec, o, "facts typed", "facts")
    run.s.metrics |= {"facts": 0.0}
    reference = str(set_file(o, "extract.yaml").get("reference") or "")
    by: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for f in store.facts_read_by(con, reference) if reference else []:
        if f["confidence"] == "EXTRACTED":
            by[f["doc"]].append(f)
    enough = [doc for doc, fs in by.items() if len(fs) >= FACTS]
    asked = _drawn(_enough(enough, f"facts of {reference!r}"), "types", o)
    for doc in asked[: _size("types", o)]:
        facts = by[doc]
        _rng(o, "types", doc).shuffle(facts)
        facts = facts[:FACTS]
        batch = typing_pass.batch_of(
            {
                "items": [
                    {**{k: f[k] for k in ("id", "src", "rel", "dst", "evidence")},
                     "source_doc": doc}
                    for f in facts
                ],
                "docs": typing_pass.own_types(con, {doc}),
                "domains": store.document_domains(con, doc) or [],
            }
        )  # fmt: skip
        item: dict[str, Any] = {"q": doc, "doc": doc, "facts": len(facts)}
        got = run.ask(
            item,
            partial(
                run.runtime.chat, typing_pass.system_prompt(batch.onto),
                typing_pass.user_prompt(batch), max_tokens=40 * len(facts) + 50,
            ),
        )  # fmt: skip
        said = typing_pass.parse_answer(got[0], len(facts)) if got else {}
        if got and not said:
            run.none()
        item["answered"] = len(said)
        item["typed"] = sum(
            said.get(k) == (f["src_type"], f["dst_type"])
            for k, f in enumerate(facts, 1)
        )
        run.s.metrics["facts typed"] += item["typed"]
        run.s.metrics["facts"] += len(facts)
    return run.s


# ------------------------------------------------------------ formulas


def formulas(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    from prax.parsers import formulas as reading

    run = _start("formulas", spec, o, "reading right")
    held = store.documents_holding(con, kind="formula")
    for doc in _drawn(_enough(held, "display equation"), "formulas", o):
        if run.s.n >= _size("formulas", o):
            break
        whole = store.get_document(con, doc, max_chars=10**8)
        text = str(whole["text"] or "") if whole else ""
        refs = reading.refs(text)
        if not refs:
            continue
        ref = _rng(o, "formula", doc).choice(refs)
        near = reading.around(text.split("\n"), ref["at"])
        user = reading.user_message(_title(con, doc), ref["latex"], ref["number"], near)
        item: dict[str, Any] = {"q": doc, "doc": doc}
        got = run.ask(
            item,
            partial(
                run.runtime.chat, reading.SYSTEM, user,
                max_tokens=reading.MAX_TOKENS, temperature=0.0,
            ),
        )  # fmt: skip
        answer = " ".join(got[0].split()) if got else ""
        if got and not answer:
            run.none()
        parts = {"latex": ref["latex"], "around": near, "answer": answer}
        run.s.judged.append(Judged(item, parts))
    return run.s


# --------------------------------------------------------- transcripts

FILLERS = ("uh", "um", "you know", "so uh", "i mean")
LENGTH = (250, 450)  # characters of a passage
APART = 6  # words a sentence end may be off: fillers are dropped or kept
_WORD = re.compile(r"[\w'’-]+")
_ENDED = re.compile(r"([\w'’-]+)([.!?]*)")
# what a spoken paragraph would not hold: figures, markup, brackets
_WRITTEN = re.compile(r"[\[\]$|#*_`=<>\\()]|\d")


def transcripts(con: sqlite3.Connection, spec: models.ModelSpec, o: Options) -> Score:
    """Written passages as automatic captions would hold them: no capitals,
    no punctuation, fillers put in. The writer's own sentences are what the
    answer is held against, and an answer the step refuses is none."""
    from prax.parsers import polish

    run = _start("transcripts", spec, o, "sentence ends")
    rows = [
        {**r, "text": " ".join(r["text"].split())}
        for r in store.passages_in(con, "en", *LENGTH)
    ]
    rows = [r for r in rows if spoken(r["text"])]
    asked = _drawn(_enough(rows, "English passage to speak"), "transcripts", o)
    for r in asked[: _size("transcripts", o)]:
        raw = captioned(r["text"], _rng(o, "fillers", r["chunk"]))
        item: dict[str, Any] = {"q": r["chunk"], "doc": r["doc"]}
        got = run.ask(
            item,
            partial(
                run.runtime.chat, polish.SYSTEM, raw,
                max_tokens=polish.MAX_TOKENS, temperature=0.0,
            ),
        )  # fmt: skip
        if got is None:
            continue
        answer = " ".join(got[0].split())
        if not polish.acceptable(raw, answer):
            run.none()
            continue
        item["f1"] = round(ends_met(r["text"], answer), 4)
        run.s.metrics["sentence ends"] += item["f1"]
    return run.s


def spoken(text: str) -> bool:
    """Three whole sentences or more, of words alone."""
    whole = len(re.findall(r"[.!?] [A-Z]", text)) >= 2 and text.endswith(".")
    return whole and not _WRITTEN.search(text)


def captioned(text: str, rng: random.Random) -> str:
    words = _WORD.findall(text.lower())
    for _ in range(max(1, len(words) // 20)):
        words.insert(rng.randrange(len(words)), rng.choice(FILLERS))
    return " ".join(words)


def _ends(text: str) -> list[tuple[str, int]]:
    """The words a sentence ends after, with their place."""
    out, n = [], 0
    for m in _ENDED.finditer(text):
        word = m.group(1).lower()
        if word in ("uh", "um"):
            continue
        n += 1
        if m.group(2):
            out.append((word, n))
    return out


def ends_met(written: str, answer: str) -> float:
    """F1 of the sentence ends: the same word, at most ``APART`` off, and
    each end of the answer met once."""
    want, left = _ends(written), _ends(answer)
    total, hit = len(want) + len(left), 0
    for word, at in want:
        near = [e for e in left if e[0] == word and abs(e[1] - at) <= APART]
        if near:
            left.remove(min(near, key=lambda e: abs(e[1] - at)))
            hit += 1
    return 2 * hit / total if total else 1.0


JUDGED = ("worlddates", "translate", "sections", "regions", "formulas")
SUITES = {
    "pairs": (pairs, "adjudicate"),
    "worlddates": (worlddates, "worlddates"),
    "names": (names, "vocabulary"),
    "translate": (translate, "summaries"),
    "sections": (sections, "sections"),
    "regions": (regions, "communities"),
    "types": (types, "typing"),
    "formulas": (formulas, "formulas"),
    "transcripts": (transcripts, "polish"),
}
