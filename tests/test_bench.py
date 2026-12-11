"""``prax bench`` (``prax.bench``): the suites score a model against a
reference it did not write, the run holds nothing it should not, and the
report compares each model with the step's own and shows no title."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from prax import models, store
from prax.bench import card, run, suites
from prax.bench.suites import Options, Score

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
    monkeypatch.setattr(card, "ready", lambda spec: True)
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


def test_a_verdict_needs_more_than_noise() -> None:
    now = Score("dates", "now", 100, "year right", metrics={"year right": 70})
    assert run.verdict(
        now, Score("dates", "a", 100, "year right", metrics={"year right": 80})
    )
    assert run.verdict(
        now, Score("d", "a", 100, "year right", metrics={"year right": 76})
    ) == ("better")
    assert run.verdict(
        now, Score("d", "a", 100, "year right", metrics={"year right": 73})
    ) == ("close")
    assert run.verdict(
        now, Score("d", "a", 100, "year right", metrics={"year right": 50})
    ) == ("worse")
    assert run.verdict(None, now) == ""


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
    assert "| dates: year right | 6 of 6 | 0 of 6 (worse) |" in text
    assert "| titles: title right | 1 of 6 | 0 of 6 (close) |" in text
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
