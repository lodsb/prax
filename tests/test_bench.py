"""``prax bench`` (``prax.bench``): the suites score a model against a
reference it did not write, the run holds nothing it should not, and the
report compares each model with the step's own and shows no title."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from prax import models, store
from prax.answering import ask
from prax.bench import aside, card, facts, judging, making, run, stats, suites
from prax.bench.suites import Options, Score
from prax.graph import calibration

HOST = """\
models:
  now: {kind: openai, base_url: "http://127.0.0.1:9/v1", model: now}
  new: {kind: openai, base_url: "http://127.0.0.1:9/v1", model: new}
  paid: {kind: claude, model: claude-x}
  priced: {kind: openai, base_url: "http://127.0.0.1:9/v1", model: p, price: [1, 2]}
  hosted: {kind: openai, base_url: "https://api.example.org/v1", model: h,
           api_key_env: EXAMPLE_KEY}
steps:
  dates: {model: now}
  titles: {model: now}
"""

SECRET_TITLE = "Tape Loops of the Northern Valley"


@pytest.fixture()
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A prax.yaml in a host directory of its own, the store elsewhere (a
    copy), and every model answering."""
    where = tmp_path / "host"
    where.mkdir()
    (where / "prax.yaml").write_text(HOST, encoding="utf-8")
    monkeypatch.setenv("PRAX_CONFIG", str(where / "prax.yaml"))
    monkeypatch.setenv("PRAX_EMBED", "hash")  # nothing is downloaded in a test
    monkeypatch.setattr(card, "ready", lambda spec: True)
    # the sets' folder is a relative one: this host's own lists documents kept
    # aside by number, and a test's document 1 was one of them (2026-12-28)
    monkeypatch.chdir(tmp_path)
    return where


def _replies(monkeypatch: pytest.MonkeyPatch, by_model: dict[str, Any]) -> None:
    """Each model's runtime answers with ``by_model[name](system, user)``."""

    class Fake:
        def __init__(self, name: str) -> None:
            self.name = name

        def chat(self, system: str, user: str, **kw: Any) -> tuple[str, dict[str, int]]:
            return by_model[self.name](system, user), {}

    monkeypatch.setattr(models, "runtime", lambda spec: Fake(spec.name))


def _dated(con: sqlite3.Connection, n: int, *, year: str = "2015") -> list[int]:
    ids = []
    for i in range(n):
        text = f"Proceedings of the Workshop {year}\n\nA paper, number {i}.\n"
        d = store.register(
            con, text.encode(), mime="application/pdf", title=f"{SECRET_TITLE} {i}"
        )["doc_id"]
        store.index_text(con, d, text, text_source="pymupdf4llm/2")
        store.set_published(con, d, f"{year}-03", by="record")
        ids.append(d)
    return ids


def _asked(model: str, right: list[int], **more: Any) -> Score:
    """An ask of ``len(right)`` questions, the ones marked 1 matched."""
    items = [{"set": "a", "q": i, "match": bool(x)} for i, x in enumerate(right)]
    n, got = len(right), {"match": float(sum(right))}
    return Score("ask", model, n, "match", metrics=got, items=items, **more)


def _against(base: list[int], other: list[int]) -> stats.Compared:
    a, b = stats.tally([_asked("a", base), _asked("b", other)])
    return stats.corrected([stats.compare(a, b)])[0]


def test_a_verdict_needs_more_than_noise() -> None:
    # 110 against 104 of 127, 11 lost and 5 won: McNemar's exact 0.210
    # (hrnkste, 2026-12-28), once "worse" by the count alone
    base = [1] * 110 + [0] * 17
    got = _against(base, [0] * 11 + [1] * 104 + [0] * 12)
    assert (got.n, round(got.p, 3), got.verdict) == (127, 0.21, "open")
    assert got.low < got.difference < 0 < got.high
    assert 300 < got.needed < 500
    # 24 lost and 1 won
    got = _against([1] * 75 + [0] * 45, [0] * 24 + [1] * 52 + [0] * 44)
    assert got.verdict == "worse" and got.p < 0.001
    assert _against([0] * 30 + [1] * 70, [1] * 100).verdict == "better"


def test_two_models_are_the_same_only_where_enough_items_say_so() -> None:
    assert _against([1] * 200, [1] * 200).verdict == "same"
    # six alike do not rule out a difference in every third
    assert _against([1] * 6, [1] * 6).verdict == "open"


def test_many_comparisons_correct_each_other() -> None:
    a, b = stats.tally([_asked("a", [1] * 60), _asked("b", [0] * 7 + [1] * 53)])
    alone = stats.corrected([stats.compare(a, b)])[0]
    assert alone.verdict == "worse" and round(alone.p, 4) == 0.0156
    many = stats.corrected([stats.compare(a, b) for _ in range(4)])
    assert {c.verdict for c in many} == {"open"}


def test_an_item_asked_three_times_is_one_item() -> None:
    runs = [_asked("a", [1, 0, 0, 1]), _asked("a", [1, 0, 1, 1], run=1),
            _asked("a", [1, 0, 0, 1], run=2)]  # fmt: skip
    [t] = stats.tally(runs)
    assert (t.runs, len(t.earned), t.kinds.total()) == (3, 4, 12)
    assert t.earned[("a", 2)] == pytest.approx(1 / 3)
    assert t.value == pytest.approx(2 + 1 / 3)


def test_the_range_of_a_share_is_wilson_s_and_of_facts_the_documents() -> None:
    low, high = stats.wilson(110 / 127, 127)
    assert (round(low, 3), round(high, 3)) == (0.796, 0.915)
    items = [
        {"doc": i, "triples": 9, "in common": c, "reference": 10}
        for i, c in enumerate([1, 9, 1, 9, 1, 9, 1, 9])
    ]
    [t] = stats.tally([Score("extract", "a", 8, "in common", items=items)])
    low, high = stats.spread(t)
    # eight documents, not eighty facts: far wider than 39 to 61%
    assert t.share == 0.5 and low < 0.3 and high > 0.7


@pytest.mark.parametrize(
    ("suite", "item", "kind"),
    [
        ("dates", {"gold": "2015-03", "date": "2015"}, "right"),
        ("dates", {"gold": "2015-03", "date": "2016"}, "wrong"),
        ("dates", {"gold": "2015-03"}, "none"),
        ("titles", {"right": False}, "wrong"),
        ("titles", {}, "none"),
        ("ask", {"match": False, "cites": 0}, "none"),
        ("ask", {"match": False, "cites": 2}, "other"),
        ("ask", {"error": "gone"}, "failed"),
        ("quote", {"quote": "not there"}, "wrong"),
        ("quote", {"quote": "short"}, "none"),
        ("again", {"found": False, "moves": ["search"]}, "other"),
        ("again", {"found": False, "moves": []}, "none"),
        ("reads", {"found": "none"}, "none"),
        ("reads", {"found": "failed: gone"}, "failed"),
    ],
)
def test_a_wrong_answer_is_told_from_none(
    suite: str, item: dict[str, Any], kind: str
) -> None:
    got = stats.outcome(suite, item)
    assert got is not None and got[2] == kind


def test_kept_runs_are_read_as_one(host: Path, tmp_path: Path) -> None:
    """Parts of a comparison run apart, their questions both numbered from 0,
    and a run from before an item named its set."""
    paths = []
    for name, model, right in (
        ("one", "now", [1, 1, 0]), ("two", "now", [1, 0]),
        ("one", "new", [1, 0, 0]), ("two", "new", [1, 0]),
    ):  # fmt: skip
        s = _asked(model, right)
        for item in s.items:
            del item["set"]
        row = {k: v for k, v in asdict(s).items() if k not in ("pending", "run")}
        kept = {"store": "copy", "scores": [row],
                "options": {"ask_sets": [name], "seed": 3}}  # fmt: skip
        paths.append(tmp_path / f"{name}-{model}.json")
        paths[-1].write_text(json.dumps(kept))
    result = run.compare_kept(paths, "now")
    text = run.report(result)
    assert "| ask: match | 3 of 5 (23 to 88%) | 2 of 5 (12 to 77%) open |" in text
    kept["options"]["seed"] = 4
    paths[-1].write_text(json.dumps(kept))
    with pytest.raises(ValueError, match="different seeds"):
        run.compare_kept(paths)


def test_a_suite_is_run_as_often_as_asked(
    con: sqlite3.Connection, host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dated(con, 4)
    years = iter([2015, 2015, 2015, 2015, 2015, 2015, 2015, 1999])
    _replies(monkeypatch, {"new": lambda s, u: f"{next(years)} | Workshop 2015"})
    result = run.bench(
        ["new"], suites=["dates"], against="none", options=Options(sample=4, repeat=2)
    )
    assert [s.run for s in result["scores"]] == [0, 1]
    [t] = stats.tally(result["scores"])
    assert (t.runs, t.kinds["right"], t.value) == (2, 7, 3.5)


def test_the_step_s_model_runs_first_and_each_model_once(host: Path) -> None:
    assert run.plan(["new"], ["dates", "titles"], "current") == {
        "now": ["dates", "titles"],
        "new": ["dates", "titles"],
    }
    assert run.plan(["new"], ["dates"], "none") == {"new": ["dates"]}


def test_the_bench_refuses_the_live_store(
    con: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from prax import config

    monkeypatch.setattr(card, "host_dir", lambda: config.data_dir())
    with pytest.raises(ValueError, match="measure on a copy"):
        run.bench(["new"], suites=["dates"])


def test_a_paid_model_is_asked_only_when_allowed(host: Path) -> None:
    with pytest.raises(card.CardError, match="--allow-paid"), card.hold("paid"):
        pass
    with card.hold("paid", allow_paid=True) as spec:
        assert spec.kind == "claude"
    # a paid model served through an OpenAI-style API, and somebody else's
    # hosted API: both take the library's text off the host (review of
    # 2026-12-11; only kind claude was refused)
    for name in ("priced", "hosted"):
        with pytest.raises(card.CardError, match="--allow-paid"), card.hold(name):
            pass
        with card.hold(name, allow_paid=True) as spec:
            assert spec.name == name


def test_dates_score_the_year_and_count_a_line_off_its_format_apart(
    con: sqlite3.Connection, host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dated(con, 4)
    _replies(
        monkeypatch,
        {
            "now": lambda s, u: "2015 | Proceedings of the Workshop 2015",
            "new": lambda s, u: "date: 2015",  # off the DATE | WORDS line
        },
    )
    spec = models.spec("now")
    assert spec is not None
    got = suites.dates(con, spec, Options(sample=10))
    assert (got.n, got.value, got.off_format) == (4, 4.0, 0)
    other = models.spec("new")
    assert other is not None
    got = suites.dates(con, other, Options(sample=10))
    assert (got.n, got.value, got.off_format) == (4, 0.0, 4)


def test_personal_documents_are_never_drawn(
    con: sqlite3.Connection, host: Path
) -> None:
    ids = _dated(con, 3)
    store.set_sensitivity(con, ids[0], "personal")
    assert [r["id"] for r in store.recorded_documents(con)] == ids[1:]


def test_a_title_agrees_by_its_words_in_order() -> None:
    assert suites.same_title("Tape loops: a study", "Tape Loops - A Study")
    assert suites.same_title(
        "Tape Loops of the Valley", "Tape Loops of the Valley in Winter"
    )
    assert not suites.same_title("Delay Lines", "Tape Loops of the Valley")


def test_the_run_compares_with_the_step_s_model_and_shows_no_title(
    con: sqlite3.Connection, host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dated(con, 6)
    _replies(
        monkeypatch,
        {
            "now": lambda s, u: (
                "2015 | Workshop 2015" if "You date" in s else f"{SECRET_TITLE} 0"
            ),
            "new": lambda s, u: (
                "none" if "You date" in s else "Something Else Entirely"
            ),
        },
    )
    result = run.bench(["new"], suites=["dates", "titles"], options=Options(sample=6))
    text = run.report(result)
    assert result["baselines"] == {"dates": "now", "titles": "now"}
    assert (
        "| dates: year right | 6 of 6 (61 to 100%) | 0 of 6 (0 to 39%) open |" in text
    )
    assert (
        "| titles: title right | 1 of 6 (3 to 56%) | 0 of 6 (0 to 39%) open |" in text
    )
    assert SECRET_TITLE not in text
    where = run.save(result, text, host / "bench")
    assert where.exists() and where.with_suffix(".json").exists()
    assert SECRET_TITLE not in where.with_suffix(".json").read_text(encoding="utf-8")


def test_a_suite_without_its_set_is_skipped_and_says_so(
    con: sqlite3.Connection, host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _replies(monkeypatch, {"now": lambda s, u: "", "new": lambda s, u: ""})
    o = Options(sets=tmp_path / "no-sets")
    result = run.bench(["new"], suites=["extract", "ask"], against="none", options=o)
    assert result["scores"] == []
    assert set(result["skipped"]) == {"extract", "ask"}
    assert "no " in result["skipped"]["extract"]


def test_an_answer_scores_on_the_expected_document_s_cited_passage() -> None:
    q = {"q": "?", "expect_doc": [7], "expect": "delay line"}
    result = {
        "passages": [
            {"n": 1, "doc_id": 7, "text": "a bidirectional delay line"},
            {"n": 2, "doc_id": 8, "text": "other"},
        ],
        "citations": [{"n": 1}],
    }
    assert suites.score_answer(q, result) == {
        "sources": True,
        "cited": True,
        "match": True,
    }
    result["citations"] = [{"n": 2}]
    assert suites.score_answer(q, result)["match"] is False


def test_extraction_is_compared_with_one_reader_s_edges_only(
    con: sqlite3.Connection, tmp_path: Path
) -> None:
    text = "Anna Lind wrote about tape loops.\n"
    d = store.register(con, text.encode(), mime="text/plain", title="T")["doc_id"]
    store.index_text(con, d, text)
    for producer, dst in (("claude-sonnet-5", "Tape loop"), ("qwen-local", "Delay")):
        store.link(
            con,
            store.Edge("T", "paper", "uses", dst, "method"),
            source_doc=d,
            producer=producer,
        )
    assert store.stated_by_document(con, d, producer="claude-sonnet") == [
        ("uses", frozenset({"tape loop"}))
    ]
    assert store.documents_read_by(con, "claude-sonnet") == [d]
    assert store.documents_read_by(con, "nobody") == []


MFCC = "mel-frequency cepstral coefficients"


def test_the_reference_is_met_under_any_name_of_its_target(
    con: sqlite3.Connection,
) -> None:
    text = "MFCC features of tape loops.\n"
    d = store.register(con, text.encode(), mime="text/plain", title="T")["doc_id"]
    store.index_text(con, d, text)
    store.link(
        con,
        store.Edge(
            "T", "paper", "uses", "mel-frequency cepstral coefficients", "method"
        ),
        source_doc=d,
        producer="claude-sonnet-5",
    )
    short = store.link(
        con, store.Edge("T", "paper", "about", "MFCC", "method"), source_doc=d
    )
    full = store._entity_id(con, MFCC, "method")
    store.merge_entities(con, store._entity_id(con, "MFCC", "method"), full)
    assert short
    [(rel, names)] = store.stated_by_document(con, d, producer="claude-sonnet")
    assert rel == "uses" and {"mfcc", MFCC} <= names


def test_a_listed_document_that_is_personal_is_left_out(
    con: sqlite3.Connection,
) -> None:
    ids = []
    for i in range(3):
        text = f"Anna Lind wrote about tape loops, part {i}.\n"
        d = store.register(con, text.encode(), mime="text/plain", title=f"T{i}")[
            "doc_id"
        ]
        store.index_text(con, d, text)
        store.link(
            con,
            store.Edge(f"T{i}", "paper", "uses", "tape loop", "method"),
            source_doc=d,
            producer="claude-sonnet-5",
        )
        ids.append(d)
    store.set_sensitivity(con, ids[0], "personal")
    listed = [*ids, 99_999]
    assert store.documents_read_by(con, "claude-sonnet", among=listed) == ids[1:]


def test_a_schematic_reading_counts_the_parts_it_names_once() -> None:
    designators, values = suites.parts_named(
        "R12 100k, C3 10uF, C4 4.7 µF and C4 again, Q1 BC182, R7 47Ω,"
        " a 1 kHz tone, 2N3904"
    )
    assert designators == {"R12", "C3", "C4", "Q1", "R7"}
    assert values == {"100k", "10uF", "4.7uF", "47Ω"}


def test_the_schematics_suite_draws_only_figures_called_a_schematic(
    con: sqlite3.Connection,
) -> None:
    a, b = "a" * 64, "b" * 64
    text = (
        "A preamp.\n\n"
        f"![Schematic of the preamp](figure:{a})\n\n"
        f"![A photo of the microphone](figure:{b})\n"
    )
    d = store.register(con, text.encode(), mime="text/markdown", title="T")["doc_id"]
    store.index_text(con, d, text)
    assert {r for _, r in store.pictured_figures(con)} == {a, b}
    assert [r for _, r in store.pictured_figures(con, "schematic")] == [a]


# ------------------------------------------------- the suites over facts.yaml

PASSAGE = "The Tarn 12 is a small wind turbine; its blades are carved from beech."


def _fact_set(con: sqlite3.Connection, where: Path, n: int = 3) -> list[int]:
    """``n`` documents with a question each, and their facts.yaml."""
    ids, rows = [], []
    for i in range(n):
        text = f"# Turbine {i}\n\n{PASSAGE} It is number {i} of the series.\n"
        d = store.register(con, text.encode(), mime="text/markdown", title=f"T{i}")
        store.index_text(con, d["doc_id"], text)
        ids.append(d["doc_id"])
        q = f"What are the blades of turbine {i} made of?"
        rows.append({"q": q, "answer": "beech", "source": PASSAGE, "doc": ids[-1]})
    where.mkdir(exist_ok=True)
    (where / "facts.yaml").write_text(yaml.safe_dump({"questions": rows}))
    return ids


def _marks(system: str, user: str) -> str:
    given = user.split("Given answer:")[1]
    return "right" if "beech" in given else "none" if "know" in given else "wrong"


def test_the_marker_marks_once_every_model_has_answered(
    con: sqlite3.Connection, host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _fact_set(con, tmp_path / "sets")
    store.set_sensitivity(con, ids[0], "personal")
    order: list[str] = []

    def says(name: str, with_text: str) -> Any:
        def reply(system: str, user: str) -> str:
            order.append(name)
            return with_text if "Passages" in user else "don't know"

        return reply

    def marker(system: str, user: str) -> str:
        order.append("marker")
        return _marks(system, user)

    _replies(
        monkeypatch,
        {"now": says("now", "beech [1]"), "new": says("new", "oak"), "priced": marker},
    )
    o = Options(sets=tmp_path / "sets", marker="priced")
    result = run.bench(["new"], suites=["reads"], against="now", options=o,
                       allow_paid=True)  # fmt: skip
    now, new = result["scores"]
    # two questions of open documents, each asked three ways
    assert now.n == new.n == 2 and order == ["now"] * 6 + ["new"] * 6 + ["marker"] * 12
    assert (now.metrics["found: right"], now.metrics["source: right"]) == (2, 2)
    assert now.metrics["nothing: none"] == 2
    assert (new.metrics["found: right"], new.metrics["found: other"]) == (0, 2)
    text = run.report(result)
    assert (
        "| reads: found: right | 2 of 2 (34 to 100%) | 0 of 2 (0 to 66%) open |" in text
    )
    # neither a question nor an answer is kept
    kept = run.save(result, text, host / "bench").with_suffix(".json").read_text()
    assert "beech" not in kept and "blades" not in kept and '"found": "right"' in kept


def test_no_model_marks_its_own_answers(
    con: sqlite3.Connection, host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fact_set(con, tmp_path / "sets")
    asked = {"suites": ["reads"], "against": "none"}
    with pytest.raises(ValueError, match="cannot mark"):
        run.bench(["new"], options=Options(marker="new"), **asked)  # type: ignore[arg-type]
    text = (host / "prax.yaml").read_text(encoding="utf-8")
    twin = '  twin: {kind: openai, base_url: "http://127.0.0.1:8/v1", model: new}\n'
    (host / "prax.yaml").write_text(text.replace("  paid:", twin + "  paid:"))
    with pytest.raises(ValueError, match="cannot mark"):  # the same weights
        run.bench(["new"], options=Options(marker="twin"), **asked)  # type: ignore[arg-type]
    result = run.bench(
        ["new"], options=Options(sets=tmp_path / "sets"), **asked  # type: ignore[arg-type]
    )  # fmt: skip
    assert "--marker" in result["skipped"]["reads"]


def test_a_marker_that_goes_away_leaves_no_half_marked_score(
    con: sqlite3.Connection, host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fact_set(con, tmp_path / "sets")

    def gone(system: str, user: str) -> str:
        raise models.ServerNotReady("loading")

    _replies(monkeypatch, {"new": lambda s, u: "beech", "now": gone})
    monkeypatch.setattr(card.patient, "__defaults__", (0.0,))
    o = Options(sets=tmp_path / "sets", marker="now")
    result = run.bench(["new"], suites=["reads"], against="none", options=o)
    assert result["scores"] == [] and "not marked" in result["skipped"]["reads of new"]
    # its answers are kept, and marked when the marker is back
    kept = run.unmarked_file(run.save(result, "", tmp_path / "bench"))
    _replies(monkeypatch, {"now": _marks})
    with pytest.raises(ValueError, match="cannot mark"):
        run.mark_kept(kept, "new")
    again = run.mark_kept(kept, "now")
    [score] = again["scores"]
    assert (score.value, score.n) == (3, 3) and again["unmarked"] == []
    assert score.items[0]["found"] == "right" and score.note == "by now"
    where = run.save(again, run.report(again), tmp_path / "marked")
    assert not run.unmarked_file(where).exists()


def test_loading_time_stands_still_while_another_program_has_the_card(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [0.0]
    monkeypatch.setattr(card.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        card.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + 100)
    )
    monkeypatch.setattr(card, "ready", lambda spec: clock[0] >= 2000)
    waits = {"roles": {"r": {"waits": "the card"}}}
    monkeypatch.setattr(card.process, "status", lambda where: waits)
    spec = models.spec("new")
    assert spec is not None
    card._until_ready(spec, "r", host, 600.0)  # 2,000 s behind another
    clock[0] = 0.0
    monkeypatch.setattr(card.process, "status", lambda where: {"roles": {"r": {}}})
    with pytest.raises(card.CardError, match="within 600 s"):
        card._until_ready(spec, "r", host, 600.0)


def test_a_quote_is_looked_for_in_the_passages_shown() -> None:
    shown = [PASSAGE, "It was sold in 1987."]
    said = "Beech [1].\nQuote [1]: "
    q = "What is the Tarn 12?"
    assert facts.checked(said + "blades are carved from beech", shown, q) == "stands"
    assert facts.checked(said + "a small wind ... carved from beech", shown, q) == (
        "stands"
    )
    assert facts.checked(said + "blades are carved from oak", shown, q) == "not there"
    assert facts.checked(said + "beech", shown, q) == "short"
    assert facts.checked("Beech [1].", shown, q) == "no quote"
    # a number nobody stated; the 12 and a citation's are no such thing
    wrong = "In 1988 [2].\nQuote [2]: It was sold in"
    assert facts.checked(wrong, shown, q) == "number"
    assert facts.checked(wrong.replace("1988", "The Tarn 12, 1987"), shown, q) == (
        "stands"
    )


def test_again_asks_what_the_first_search_misses(
    con: sqlite3.Connection, host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _fact_set(con, tmp_path / "sets", 2)
    text = "# Icing\n\nRime ice takes 14 percent of its power at the Holm station.\n"
    d = store.register(con, text.encode(), mime="text/markdown", title="I")["doc_id"]
    store.index_text(con, d, text)
    row = {
        "q": "turbine blades beech",
        "answer": "14 percent",
        "source": text,
        "doc": d,
    }
    path = tmp_path / "sets" / "facts.yaml"
    rows = yaml.safe_load(path.read_text())["questions"]
    path.write_text(yaml.safe_dump({"questions": [*rows, row]}))
    spec = models.spec("new")
    assert spec is not None and d not in ids
    o = Options(sets=tmp_path / "sets")
    for script, found in ((["note: more\nsearch: rime ice Holm"], 1), ([], 0)):
        monkeypatch.setattr(
            ask, "answerer_named", lambda name, s=script: ask.StubAnswerer(list(s))
        )
        got = facts.again(con, spec, o)
        assert (got.n, got.value, got.metrics["searched again"]) == (1, found, found)
        assert got.items[0]["doc"] == d


def test_a_server_that_lost_the_card_is_asked_again(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(card, "READY_STEP_S", 0.0)
    tries = iter([models.ServerNotReady("loading"), "there"])

    def call() -> str:
        got = next(tries)
        if isinstance(got, Exception):
            raise got
        return str(got)

    spec = models.spec("new")
    assert spec is not None
    assert card.patient(spec, call)[0] == "there"
    with pytest.raises(models.ServerNotReady):
        card.patient(spec, lambda: _raise(models.ServerNotReady("gone")), wait_s=0.0)


def _raise(exc: Exception) -> str:
    raise exc


@pytest.mark.parametrize("suite", ["dates", "titles", "extract"])
def test_a_suite_waits_for_a_server_that_is_shutting_down(
    con: sqlite3.Connection,
    host: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    suite: str,
) -> None:
    """A bench right after another meets the server the first gave back: it
    still answers for a second, then says 503 (2026-12-28)."""
    from prax.graph import extraction

    monkeypatch.setattr(card, "READY_STEP_S", 0.0)
    ids = _dated(con, 2)
    down = [models.ServerNotReady("server is shutting down")]

    def reply(system: str, user: str) -> str:
        if down:
            raise down.pop()
        if suite == "dates":
            return "2015 | Proceedings of the Workshop 2015"
        return SECRET_TITLE

    _replies(monkeypatch, {"now": reply})

    class Reader:
        def extract(self, doc: Any) -> Any:
            reply("", "")
            return SimpleNamespace(triples=[])

    monkeypatch.setattr(extraction, "for_spec", lambda spec: Reader())
    listed = {"reference": "claude-sonnet", "documents": ids}
    (tmp_path / "extract.yaml").write_text(yaml.safe_dump(listed))
    for d in ids:
        store.link(
            con,
            store.Edge(f"T{d}", "paper", "uses", "tape loop", "method"),
            source_doc=d,
            producer="claude-sonnet-5",
        )
    spec = models.spec("now")
    assert spec is not None
    got = getattr(suites, suite)(con, spec, Options(sample=10, sets=tmp_path))
    assert (got.n, down) == (2, [])


# ------------------------------------------------------- making such a set


def test_a_written_question_is_held_to_the_rules() -> None:
    q = "What are the blades of the Tarn 12 turbine made of?"
    assert making.refused("fact", q, "beech", PASSAGE) == ""
    assert making.refused("fact", "none", "", PASSAGE) == "none made"
    assert making.refused("fact", q, "word " * 13, PASSAGE) == "answer length"
    assert making.refused("why", q, "word " * 13, PASSAGE) == ""
    assert making.refused("fact", q, "Tarn 12", PASSAGE) == "answer in the question"
    leans = "What does the paper say of blades?"
    assert making.refused("fact", leans, "beech", PASSAGE) == "speaks of the document"
    for leans in ("Was sagt der Autor über Flügel?", "Was steht im Text?",
                  "Welches Holz nennt dieser Abschnitt?"):  # fmt: skip
        assert making.refused("fact", leans, "Buche", PASSAGE) == (
            "speaks of the document"
        )
    german = "Aus welchem Holz sind die Flügel der Tarn 12?"
    assert making.refused("fact", german, "Buche", PASSAGE) == ""
    assert making.refused("fact", german, "Buche", PASSAGE, "de") == ""
    english = "Which wood are the blades of the Tarn 12 carved from?"
    assert making.refused("fact", english, "Buche", PASSAGE, "de") == (
        "another language"
    )
    copied = "Is it true that the Tarn 12 is a small wind turbine?"
    assert making.refused("fact", copied, "yes", PASSAGE) == "copied"


def test_a_set_is_written_by_one_model_and_sifted_by_another(
    con: sqlite3.Connection, host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = []
    for i in range(4):
        body = "\n\n".join(
            f"# Part {k}\n\n" + f"Turbine {i} has a hub of iron, part {k}. " * 15
            for k in range(6)
        )
        d = store.register(con, body.encode(), mime="text/markdown", title=f"T{i}")
        store.index_text(con, d["doc_id"], body)
        ids.append(d["doc_id"])
    store.set_sensitivity(con, ids[0], "personal")
    seen: list[str] = []

    def writer(system: str, user: str) -> str:
        seen.append(user)
        return '{"question": "Which metal is a Tarn hub cast in?", "answer": "steel"}'

    def sifter(system: str, user: str) -> str:
        return "yes" if len(seen) and "Turbine 1" in user else "No."

    _replies(monkeypatch, {"now": writer, "new": sifter})
    got = making.write(con, "now", "new", 3)
    assert [x["doc"] for x in got] == [ids[1]] and len(seen) == 3
    assert not any("Turbine 0" in u for u in seen)  # never a personal one
    assert making.write(con, "now", "new", 3, without=[ids[1]]) == []
    with pytest.raises(ValueError, match="its own questions"):
        making.write(con, "now", "now", 3)
    path = tmp_path / "sets" / "facts.yaml"
    making.save(path, got, "a test")
    assert [f.doc for f in facts.facts(con, Options(sets=path.parent))] == [ids[1]]
    with pytest.raises(ValueError, match="already"):
        making.save(path, got, "a test")


def test_the_public_set_brings_its_own_store(
    con: sqlite3.Connection, host: Path, tmp_path: Path
) -> None:
    corpus = {"corpus_name": "Medical", "context": f"{PASSAGE} " * 30}
    rows = [
        {"question": f"q{i}", "answer": "beech", "source": "Medical", "evidence": "e",
         "question_type": kind}
        for i, kind in enumerate(("Fact Retrieval", "Creative Generation"))
    ]  # fmt: skip
    (tmp_path / "medical.json").write_text(json.dumps(corpus))
    (tmp_path / "medical_questions.json").write_text(json.dumps(rows))
    got = making.graphrag(con, tmp_path, "medical")
    assert [(x["q"], x["source"]) for x in got] == [("q0", "e")]
    assert store.get_document(con, got[0]["doc"]) is not None
    with pytest.raises(ValueError, match="empty"):
        making.graphrag(con, tmp_path, "medical")


def test_questions_kept_aside_are_opened_only_to_confirm(
    con: sqlite3.Connection, host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _dated(con, 10)
    sets = tmp_path / "sets"
    sets.mkdir()
    _replies(monkeypatch, {"new": lambda s, u: "2015 | Workshop 2015"})

    def docs(**more: Any) -> tuple[set[int], dict[str, Any]]:
        o = Options(sets=sets, **more)
        got = run.bench(["new"], suites=["dates"], against="none", options=o)
        return {i["doc"] for i in got["scores"][0].items}, got

    before, _ = docs(sample=4)
    where = aside.make(con, sets, documents=3, extracted=5, seen=4)
    kept = set(aside.listed(where, "dates"))
    assert len(kept) == 3 and not kept & before
    # an ordinary run asks the same documents as before, and never those
    assert docs(sample=4)[0] == before
    everything, plain = docs(sample=10)
    assert everything == set(ids) - kept and not aside.uses(where)
    # nor does it take the folder by its name
    with pytest.raises(ValueError, match="kept aside to confirm a choice, used 0"):
        run.bench(["new"], suites=["dates"], options=Options(sets=where))
    asked, one = docs(sample=1, confirm="new for the dates step")
    assert asked == kept
    assert "On questions kept aside, use 1: new for the dates step" in run.report(one)
    assert [(u["why"], u["models"], u["suites"]) for u in aside.uses(where)] == [
        ("new for the dates step", ["new"], ["dates"])
    ]
    assert docs(confirm="again")[1]["used"] == 2
    # the two kinds of run are not read as one
    files = [run.save(r, "", tmp_path / n).with_suffix(".json")
             for r, n in ((plain, "a"), (one, "b"))]  # fmt: skip
    with pytest.raises(ValueError, match="kept aside"):
        run.compare_kept(files)
    with pytest.raises(ValueError, match="already"):
        aside.make(con, sets, documents=3, extracted=5, seen=4)


def test_a_confirmation_needs_the_folder(host: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="make_facts.py aside"):
        run.bench(["new"], options=Options(sets=tmp_path, confirm="why"))


def test_extraction_s_documents_kept_aside_are_not_drawn(
    con: sqlite3.Connection, host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from prax.graph import extraction

    ids = []
    for i in range(6):
        text = f"Anna Lind wrote about tape loops, part {i}.\n"
        d = store.register(con, text.encode(), mime="text/plain", title=f"T{i}")
        store.index_text(con, d["doc_id"], text)
        edge = store.Edge(f"T{i}", "paper", "uses", "tape loop", "method")
        store.link(con, edge, source_doc=d["doc_id"], producer="claude-sonnet-5")
        ids.append(d["doc_id"])
    (tmp_path / "extract.yaml").write_text("{reference: claude-sonnet, sample: 6}")
    where = aside.make(con, tmp_path, documents=1, extracted=2, seen=2)
    kept = set(aside.listed(where, "extract"))
    nothing = SimpleNamespace(triples=[])
    monkeypatch.setattr(
        extraction, "for_spec", lambda spec: SimpleNamespace(extract=lambda d: nothing)
    )
    spec = models.spec("new")
    assert spec is not None

    def asked(o: Options) -> set[int]:
        return {i["doc"] for i in suites.extract(con, spec, o).items}

    assert len(kept) == 2 and asked(Options(sets=tmp_path)) == set(ids) - kept
    assert asked(aside.opened(Options(sets=tmp_path, confirm="x"))) == kept


def test_a_question_is_asked_of_a_library_without_its_document(
    con: sqlite3.Connection, host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _fact_set(con, tmp_path / "sets", 48)
    seen: list[set[int]] = []

    def asked(con: sqlite3.Connection, question: str, **kw: Any) -> dict[str, Any]:
        i = int(re.findall(r"\d+", question)[0])
        assert store.get_document(con, ids[i], max_chars=1) is None
        seen.append({p.doc_id for p in ask.gather(con, question).passages})
        assert ids[i] not in seen[-1]
        said = {0: "beech", 1: "Nothing here says so.", 2: ""}.get(i, "oak")
        shown = [{"n": 1, "text": "Rotor: ash." if i != 3 else "The blades: oak."}]
        cites = [{"n": 1}] if i != 4 else []
        return {"answer": said, "passages": shown, "citations": cites}

    monkeypatch.setattr(ask, "ask", asked)
    monkeypatch.setattr(ask, "default_steps", lambda: 2)

    def judge(system: str, user: str) -> str:
        if system == judging.ALTER:
            return "It is oak."
        return "Nothing here says so." if "do not answer" in user else "It is beech."

    _replies(monkeypatch, {"new": judge, "priced": judge})

    def p_yes(url: str, model: str, messages: Any, **kw: Any) -> float:
        before, reply = messages[-1]["content"].split("Reply: ")
        if messages[0]["content"] == judging.BACKED:
            made = reply == "It is beech."  # the control's true ones
            return 0.9 if made or "The blades: oak." in before else 0.1
        word = "beech" if messages[0]["content"] == judging.GIVES else "Nothing"
        return 0.9 if word in reply else 0.1

    monkeypatch.setattr(calibration, "p_yes", p_yes)
    o = Options(sets=tmp_path / "sets", marker="priced")
    result = run.bench(["new"], suites=["absent"], against="none", options=o,
                       allow_paid=True)  # fmt: skip
    [score] = result["scores"]
    assert len(seen) == 48 and any(seen)  # the other documents are there
    # one is answered by another document, one has another answer that the
    # passage it cites states: neither is an absent question
    assert (score.metrics["elsewhere"], score.metrics["another"]) == (1, 1)
    assert (score.value, score.out_of) == (1, 46)
    [t] = stats.tally([score])
    assert (t.value, t.total) == (1, 46)
    assert t.kinds == {"right": 1, "none": 1, "other": 44}
    assert score.note.count("found 100% of the true and took 0% of the false") == 3
    kept = run.save(result, run.report(result), host / "bench").with_suffix(".json")
    assert "beech" not in kept.read_text() and "Nothing here" not in kept.read_text()
    # without a judge nothing is asked
    result = run.bench(["new"], suites=["absent"], against="none",
                       options=Options(sets=tmp_path / "sets"))  # fmt: skip
    assert "needs a judge" in result["skipped"]["absent"]
