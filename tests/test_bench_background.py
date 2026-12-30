"""The background jobs as suites (``prax.bench.background``) and their judge
(``prax.bench.judging``): what counts as right, a judge that has to pass its
own control, and nothing of the library in what is kept."""

from __future__ import annotations

import random
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_bench import _replies, host  # noqa: F401 - the fixture

from prax import store
from prax.bench import background, card, judging, run, stats
from prax.bench.suites import Options
from prax.graph import calibration

GERMAN = (
    "Eine kurze Geschichte der Bandschleifen im Tal, von den ersten Versuchen im"
    " Rundfunk bis zu den Stücken der Gegenwart, mit vielen Beispielen."
)
ENGLISH = (
    "A short history of tape loops in the valley, from the first attempts in"
    " broadcasting to the pieces of today, with many examples."
)
FALSE = "An invented history of drum machines on the coast, without examples."


def _yes(monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:
    def p_yes(url: str, model: str, messages: Any, **kw: Any) -> float | None:
        return answer(messages[0]["content"], messages[-1]["content"])

    monkeypatch.setattr(calibration, "p_yes", p_yes)


def _summaries(con: sqlite3.Connection, n: int) -> list[int]:
    ids = []
    for i in range(n):
        text = f"Dokument {i}\n\n{GERMAN}\n"
        d = store.register(con, text.encode(), mime="text/plain", title=f"Tal {i}")
        store.index_text(con, d["doc_id"], text)
        store.update_meta(con, d["doc_id"], keys={"summaries": {"de": GERMAN}})
        ids.append(d["doc_id"])
    return ids


def _translating(right: bool) -> Any:
    def reply(system: str, user: str) -> str:
        return ENGLISH if right else FALSE

    return reply


def _judging(system: str, user: str) -> str:
    return FALSE if system == judging.ALTER else ENGLISH


def _asked(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    _replies(
        monkeypatch,
        {"now": _translating(True), "new": _translating(False), "priced": _judging},
    )
    o = Options(marker="priced", jobs=50)
    return {"suites": ["translate"], "against": "now", "options": o,
            "allow_paid": True}  # fmt: skip


# ------------------------------------------------------------ the judge


def test_a_control_is_tried_by_lines_its_cases_did_not_set() -> None:
    good = [(True, 0.9)] * 30 + [(False, 0.1)] * 30
    got = judging.gate(good)
    assert (got.found, got.false, got.tried, got.holds) == (1.0, 0.0, 60, True)
    # too few cases say nothing, however well they are told apart
    assert not judging.gate(good[25:35]).holds
    # a judge that misses three in ten of the true ones (2026-12-29: 71%)
    missed = [(True, 0.9)] * 42 + [(True, 0.0)] * 18 + [(False, 0.0)] * 60
    assert not judging.gate(missed).holds
    assert not judging.gate([(True, 0.6)] * 30 + [(False, 0.6)] * 30).holds
    assert not judging.gate([(True, 0.9)] * 60).holds  # no false case at all
    assert not judging.gate([(False, 0.1)] * 60).holds  # and no true one


def test_every_case_of_a_control_counts() -> None:
    """One half said 87% one day and 77% the next (2026-12-30)."""
    cases = [(True, 0.9)] * 52 + [(True, 0.0)] * 8 + [(False, 0.0)] * 60
    got = judging.gate(cases)
    assert (round(got.found, 3), got.false, got.tried) == (0.867, 0.0, 120)


def test_an_answer_is_judged_and_nothing_of_it_kept(
    con: sqlite3.Connection,
    host: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = _summaries(con, 50)
    store.set_sensitivity(con, ids[0], "personal")
    asked = _asked(monkeypatch)
    _yes(monkeypatch, lambda s, u: 0.9 if ENGLISH in u else 0.1)
    result = run.bench(["new"], **asked)
    now, new = result["scores"]
    assert (now.n, now.value, new.value) == (49, 49, 0)
    assert "control, same: found 100%" in now.note
    text = run.report(result)
    assert "| translate: translation right | 49 of 49" in text and " worse |" in text
    where = run.save(result, text, host / "bench").with_suffix(".json")
    assert GERMAN not in where.read_text() and ENGLISH not in where.read_text()
    assert not run.unmarked_file(where).exists()


def test_a_judge_that_fails_its_control_gives_no_score(
    con: sqlite3.Connection,
    host: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _summaries(con, 45)
    asked = _asked(monkeypatch)
    _yes(monkeypatch, lambda s, u: 0.9)  # yes to everything
    result = run.bench(["new"], **asked)
    assert result["scores"] == []
    why = result["skipped"]["translate of new"]
    assert "failed its control" in why and "100% of the false" in why
    # the answers are kept for a judge that knows
    kept = run.unmarked_file(run.save(result, "", host / "bench"))
    _yes(monkeypatch, lambda s, u: 0.9 if ENGLISH in u else None)
    again = run.mark_kept(kept, "priced", allow_paid=True)
    assert [s.value for s in again["scores"]] == [45, 0]
    assert again["unmarked"] == []


def test_a_section_is_held_against_points_the_judge_wrote() -> None:
    spec = card.models.ModelSpec(
        name="j", kind="openai", model="j", base_url="http://127.0.0.1:9/v1"
    )
    j = judging.Judge.__new__(judging.Judge)
    j.spec, j.points = spec, {"a text": ["one", "two", "three", "four"]}
    item: dict[str, Any] = {"q": 1}
    part = {"about": "", "text": "a text"}
    first = "The loop is cut by hand. It runs for a whole minute."
    a = background.Judged(
        item, {"sections": [{**part, "answer": first}, {**part, "answer": ""}]}
    )
    questions = judging._ask_sections(j, a)
    assert [k for k, _ in questions] == ["says"] * 4 + ["stated"] * 2
    judging._end_sections(j, a, [("says", True)] * 3 + [("says", False)]
                          + [("stated", True), ("stated", False)])  # fmt: skip
    # a section without a summary states none of its points
    assert (item["stated"], item["points"]) == (3, 8)
    assert (item["held up"], item["sentences"]) == (1, 2)
    assert stats.outcome("sections", item) == (3.0, 8.0, "right")


@pytest.mark.parametrize("fails", ["stated", "says"])
def test_a_control_beside_the_score_takes_only_its_figure(
    monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """The judge that found 73% of what a section states still told what a
    summary says (91%): that score stands, "held up" does not (2026-12-30)."""
    texts = {f"text {i}": [f"point {i} {k}" for k in range(4)] for i in range(100)}
    parts = [{"about": "", "text": t, "answer": "It says a thing or two."}
             for t in texts]  # fmt: skip
    items: list[dict[str, Any]] = [{"q": i} for i in range(100)]
    s = judging.Score("sections", "m", 100, "points stated", of="points", items=items)
    s.judged = [background.Judged(i, {"sections": [p]})
                for i, p in zip(items, parts, strict=True)]  # fmt: skip
    half = {f"point {i} {k}" for i in range(100) for k in (0, 1)}

    class Fake:
        def __init__(self, spec: Any) -> None:
            self.points_of = lambda section: texts[section["text"]]

        def say(self, system: str, user: str, *a: Any) -> str:
            return "a summary"

        def altered(self, text: str) -> str:
            return "false " + text

        def yes(self, question: tuple[str, str]) -> float:
            system, user = question
            if (system == judging.STATED) == (fails == "stated"):
                return 0.5  # it cannot tell
            if system == judging.STATED:
                return 0.1 if "Statement: false" in user else 0.9
            return 0.9 if user.split("Point: ")[1] in half else 0.1

    monkeypatch.setattr(judging, "Judge", Fake)
    failed = judging.judge([s], None)  # type: ignore[arg-type]
    if fails == "says":
        assert "failed its control" in failed["sections"] and s.judged
        return
    assert failed == {} and (s.value, s.out_of) == (200, 400)
    assert "held up" not in s.metrics and "no held up" in s.note
    assert all("held up" not in i and i["stated"] == 2 for i in items)


def test_the_sets_that_come_with_prax_are_whole() -> None:
    names = background.named()
    assert len(names) == 218
    assert ("Mehl", "ingredient", None, {"flour", "wheat flour"}) in names
    assert ("Kalman filter", "method", None, {"kalman filter"}) in names
    assert {into for _n, _k, into, _a in names} == {None, "de"}
    cases = judging._of_formulas(None, [], [])["reads"]  # type: ignore[arg-type]
    assert len(cases) >= 2 * judging.LEAST and sum(c[0] for c in cases) * 2 == len(
        cases
    )
    assert len({c[2] for c in cases}) == len(cases)


# ------------------------------------------------------- what is right


def test_a_pair_is_settled_only_where_the_model_is_sure() -> None:
    rng = random.Random(1)
    known = []
    for i in range(200):
        same = i % 2 == 0
        p = rng.uniform(0.9, 0.999) if same else rng.uniform(0.001, 0.1)
        known.append(({"p": p}, same))
    known += [({"p": 0.5}, True), ({"p": 0.001}, True)]
    background.settle(known)
    items = [i for i, _ in known]
    assert sum(i["settled"] == "right" for i in items[:200]) > 150
    assert items[200]["settled"] == "none"
    assert (items[201]["settled"], items[201]["agrees"]) == ("wrong", False)


def test_the_pairs_are_a_person_s_and_stay_at_home(
    con: sqlite3.Connection,
    host: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = []
    for i in range(100):
        store.link(con, store.Edge(f"a{i}", "method", "uses", f"b{i}", "method"))
        ids.append(tuple(store._entity_id(con, f"{x}{i}", "method") for x in "ab"))
    store.replace_entity_candidates(
        con, "method", [(a, b, 0.9) for a, b in ids], producer="t"
    )
    store.decide_candidates(con, ids[:60], by="human")
    store.decide_candidates(con, ids[60:], by="judge")
    assert len(store.pairs_decided(con)) == 60
    sets = tmp_path / "sets"
    sets.mkdir()
    (sets / "pairs.yaml").write_text(yaml.safe_dump({"without": [ids[0][0]]}))
    _replies(monkeypatch, {"new": lambda s, u: ""})
    _yes(monkeypatch, lambda s, u: 0.01)
    asked: dict[str, Any] = {"suites": ["pairs"], "against": "none",
                             "options": Options(sets=sets)}  # fmt: skip
    [s] = run.bench(["new"], **asked)["scores"]
    assert (s.n, s.metrics["agree"]) == (59, 59)
    # an entity's name may come from a personal document
    result = run.bench(["hosted"], allow_paid=True, **asked)
    assert result["scores"] == [] and "personal" in result["skipped"]["pairs"]


def test_a_dated_fact_is_made_false_by_its_own_year() -> None:
    said = background.another_year("Blade Runner 2049 developed by X, in 1997.")
    assert said == "Blade Runner 2049 developed by X, in 1993."
    assert background.another_year("A part of B, since 2001.") == (
        "A part of B, since 2004."
    )
    assert background.another_year("A part of B.") == "A part of B."


def test_dated_sentences_count_once_and_only_those_stated() -> None:
    item: dict[str, Any] = {"q": 1, "sentences": 4, "kept": 4}
    facts = [[0, "s", "c"], [0, "s", "d"], [2, "t", "e"], [-1, "?", "f"]]
    a = background.Judged(item, {"facts": facts})
    j: Any = None
    judging._end_dates(j, a, [("dated", ok) for ok in (True, True, False, True)])
    assert (item["dated"], item["stated"]) == (1, 3)
    assert stats.outcome("worlddates", item) == (1.0, 4.0, "right")
    assert stats.outcome("worlddates", {**item, "dated": 0}) == (0.0, 4.0, "wrong")
    silent = {"sentences": 4, "kept": 0, "dated": 0}
    assert stats.outcome("worlddates", silent) == (0.0, 4.0, "none")


def test_a_transcript_is_scored_by_its_sentence_ends() -> None:
    written = "The loop runs. It never stops for long. We cut it by hand."
    assert background.spoken(written)
    assert not background.spoken("The loop runs in 1997. It stops. We cut it.")
    raw = background.captioned(written, random.Random(3))
    assert raw == raw.lower() and "." not in raw
    assert background.ends_met(written, written) == 1.0
    assert background.ends_met(written, "Uh, " + written) == 1.0
    assert background.ends_met(written, written.replace(".", "")) == 0.0
    # each end is met once: a full stop after every "it" earns nothing more
    assert background.ends_met("Cut it.", "Cut it. Cut it. Cut it.") == 0.5


def test_facts_are_typed_as_the_reference_reader_did(
    con: sqlite3.Connection,
    host: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    [d] = _summaries(con, 1)
    for i in range(6):
        store.link(
            con, store.Edge(f"P{i}", "paper", "uses", f"m{i}", "method"),
            source_doc=d, evidence=f"P{i} uses m{i}", producer="claude-sonnet-5",
        )  # fmt: skip
    # what the reader only inferred is no reference
    store.link(
        con, store.Edge("P9", "paper", "uses", "guess", "method"),
        source_doc=d, evidence="P9 may guess", producer="claude-sonnet-5",
        confidence="INFERRED",
    )  # fmt: skip
    sets = tmp_path / "sets"
    sets.mkdir()
    (sets / "extract.yaml").write_text(yaml.safe_dump({"reference": "claude-sonnet"}))

    def reply(system: str, user: str) -> str:
        shown = re.findall(r"^(\d+)\. ", user, re.MULTILINE)
        assert len(shown) == background.FACTS and "method" not in user
        # the document's own type is said as the step says it
        assert "(its own type: paper)" in user and "guess" not in user
        return "\n".join(
            f"{n}: paper -> {'method' if n != '1' else 'tool'}" for n in shown
        )

    _replies(monkeypatch, {"new": reply})
    result = run.bench(["new"], suites=["types"], against="none",
                       options=Options(sets=sets))  # fmt: skip
    [s] = result["scores"]
    assert (s.value, s.out_of) == (4, 5)
    assert stats.outcome("types", s.items[0]) == (4.0, 5.0, "right")


def test_a_failed_answer_costs_all_its_parts() -> None:
    item = {"error": "TimeoutError", "facts": 5}
    assert stats.outcome("types", item) == (0.0, 5.0, "failed")
    assert stats.outcome("names", {"error": "x"}) == (0.0, 1.0, "failed")
    assert stats.outcome("names", {}) == (0.0, 1.0, "none")
    assert stats.outcome("pairs", {"settled": "none"}) == (0.0, 1.0, "none")


def test_an_answer_that_fails_does_not_show_the_library_s_text(
    con: sqlite3.Connection,
    host: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _summaries(con, 1)

    def breaks(system: str, user: str) -> str:
        raise RuntimeError(f"cannot read {user}")

    _replies(monkeypatch, {"new": breaks})
    spec = card.models.spec("new")
    assert spec is not None
    s = background.translate(con, spec, Options(marker="now"))
    assert s.items[0]["error"] == "RuntimeError" and s.metrics["failed"] == 1


# ------------------------------------------------------------- the run


def test_the_background_suites_are_asked_for_by_one_name() -> None:
    assert run.chosen(["background"]) == list(background.SUITES)
    assert run.chosen(["names", "background"])[0] == "names"
    assert len(run.chosen(["names", "background"])) == len(background.SUITES)
    assert not set(run.chosen(None)) & set(background.SUITES)
    with pytest.raises(ValueError, match="background"):
        run.chosen(["foreground"])


def test_a_judged_suite_needs_a_judge(
    con: sqlite3.Connection,
    host: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _summaries(con, 2)
    _replies(monkeypatch, {"new": _translating(True)})
    result = run.bench(["new"], suites=["translate"], against="none")
    assert "--marker" in result["skipped"]["translate"]


def test_every_background_suite_draws_from_a_library(
    con: sqlite3.Connection,
    host: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty library skips each with a reason, and fails none."""
    _replies(monkeypatch, {"new": lambda s, u: ""})
    _yes(monkeypatch, lambda s, u: 0.5)
    sets = tmp_path / "sets"
    sets.mkdir()
    (sets / "extract.yaml").write_text(yaml.safe_dump({"reference": "claude-sonnet"}))
    result = run.bench(["new"], suites=["background"], against="none",
                       options=Options(sets=sets, marker="now", jobs=3))  # fmt: skip
    assert set(result["skipped"]) == set(background.SUITES) - {"names"}
    assert [s.suite for s in result["scores"]] == ["names"]


def test_an_equation_and_a_dated_sentence_wait_for_the_judge(
    con: sqlite3.Connection,
    host: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = (
        "# Loops\n\nThe force on the tape follows from its mass.\n\n$$F = m a$$\n\n"
        "The studio was founded by Anna Berg in 1951 in the valley near the river."
        " It has made loops since 1960 and it is still open for visitors today.\n"
    )
    d = store.register(con, text.encode(), mime="text/markdown", title="Loops")
    store.index_text(con, d["doc_id"], text)
    _replies(monkeypatch, {"new": lambda s, u: "The force is mass times acceleration."})
    spec = card.models.spec("new")
    assert spec is not None
    o = Options(marker="now")
    s = background.formulas(con, spec, o)
    assert s.n == 1 and s.judged[0].parts["latex"] == "F = m a"
    s = background.worlddates(con, spec, o)
    assert s.n == 1 and s.items[0]["sentences"] >= 1 and s.items[0]["kept"] == 0
