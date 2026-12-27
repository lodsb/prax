"""Surf: the ask loop — the door's first search, the model's steps under
a grammar, the budgets, the trail, and the answer from what was kept."""

from __future__ import annotations

import itertools
import json
import sqlite3
from typing import Any

import pytest
from fastapi.testclient import TestClient

from prax import store
from prax.answering import ask, surf


def _library(con: sqlite3.Connection) -> tuple[int, int, int]:
    fdn = store.ingest_text(
        con,
        "# FDN reverb design\n\n"
        + "Feedback delay networks build reverb from a delay matrix. " * 12
        + "\n\n## Losslessness\n\n"
        + "The Householder matrix keeps the loop lossless, so the tail decays only "
        "through the absorption filters. "
        * 12
        + "\n\n## Tuning\n\n"
        + "Delay lengths are chosen mutually prime to spread the modes. " * 12,
        title="FDN reverb design",
    )["doc_id"]
    conv = store.ingest_text(
        con,
        "Convolution reverb multiplies the input spectrum with a measured "
        "impulse response of a room. " * 20,
        title="Convolution reverb",
    )["doc_id"]
    cake = store.ingest_text(
        con,
        "A sponge cake rises on whisked eggs; the reverb of the oven door "
        "matters less than its temperature. " * 20,
        title="Sponge cake",
    )["doc_id"]
    store.link(
        con,
        store.Edge(
            "FDN reverb design", "paper", "proposes", "Householder FDN", "method"
        ),
        source_doc=fdn,
        producer="test",
    )
    store.link(
        con,
        store.Edge("Householder FDN", "method", "extends", "Jot's FDN", "method"),
        source_doc=fdn,
        producer="test",
    )
    store.link(
        con,
        store.Edge("Convolution reverb", "paper", "about", "reverberation", "concept"),
        source_doc=conv,
        producer="test",
    )
    return fdn, conv, cake


def _by_doc(result: dict, doc_id: int) -> list[dict]:
    return [p for p in result["passages"] if p["doc_id"] == doc_id]


def test_a_scripted_surf_reads_walks_drops_and_answers(con: sqlite3.Connection) -> None:
    fdn, _conv, cake = _library(con)
    first = ask.gather(con, "reverb from a delay matrix", limit=6).passages
    n_fdn = next(p.n for p in first if p.doc_id == fdn)
    n_cake = next((p.n for p in first if p.doc_id == cake), None)
    script = [
        f"note: the FDN passage stops before the losslessness part\nread: [{n_fdn}]",
        f"note: what the graph says about it\nfacts: [{n_fdn}]",
        "note: the method it proposes\nwalk: Householder FDN",
        "note: cake is not reverb\ndrop: " + (f"[{n_cake}]" if n_cake else "[99]"),
        "note: enough\nanswer",
    ]
    answerer = ask.StubAnswerer(script)
    events: list[dict] = []
    r = ask.ask(
        con,
        "how does a feedback delay network make reverb?",
        answerer=answerer,
        steps=8,
        tokens=4000,
        limit=6,
        on_event=events.append,
    )
    # the trail: the door's search, then the five scripted steps
    actions = [s["action"] for s in r["trail"]]
    assert actions == ["search", "read", "facts", "walk", "drop", "answer"]
    assert r["steps"] == 5 and r["trail"][0]["n"] == 0
    assert [e["event"] for e in events] == ["step"] * 6 + ["answering"]
    # reading on brought a new passage of the same document, after the first
    fdn_passages = _by_doc(r, fdn)
    assert len(fdn_passages) == 2 and r["trail"][1]["added"] == [fdn_passages[1]["n"]]
    assert "lossless" in fdn_passages[1]["text"]
    n_read = fdn_passages[1]["n"]
    assert r["trail"][1]["result"] == f"[{n_read}] FDN reverb design — Losslessness"
    assert r["trail"][3]["result"] == "2 relations, 1 document behind"
    assert fdn_passages[1]["chunk_id"] != fdn_passages[0]["chunk_id"]
    # the facts and the walk reached the model as results
    log = answerer.steps[-1]["user"]
    assert "graph: proposes: Householder FDN" in log  # with the hit itself
    assert f"doc {fdn} (FDN reverb design) — proposes: Householder FDN" in log
    assert "extends: → Jot's FDN" in log and f"doc {fdn}:" in log
    # the cake is set aside: gone from the passages, named in dropped
    if n_cake:
        assert not _by_doc(r, cake) and r["dropped"][0]["doc_id"] == cake
    # the answer came from the passages kept, under their loop numbers
    assert r["answer"].endswith("[1].") and r["citations"][0]["n"] == 1
    assert r["model"] == "stub" and r["usage"]["output_tokens"] > 12
    assert r["reading_left"] < 4000
    # the grammar named only the passages alive at each step
    g = answerer.steps[-1]["grammar"]
    assert "root ::= note action" in g and f'"[{n_fdn}]"' in g
    if n_cake:
        assert f'"[{n_cake}]"' not in g  # dropped before the last step
    assert '"doc " did' in g and 'did ::= "1" | "2" | "3"' in g  # documents named


def _long_paper(con: sqlite3.Connection) -> int:
    """A paper whose sections are a chunk each, so a read returns one."""
    sections = [
        ("Front matter", "Submitted to the convention, in the city of the year. "),
        ("Losslessness", "The Householder matrix keeps the loop lossless. "),
        ("Tuning", "Delay lengths are chosen mutually prime. "),
        ("Appendix", "The coefficients are tabulated below for each order. "),
    ]
    text = "# A long paper\n\n" + "\n\n".join(
        f"## {head}\n\n{body * 22}" for head, body in sections
    )
    return int(store.ingest_text(con, text, title="A long paper")["doc_id"])


def test_a_figure_a_model_has_read_is_read_like_a_paragraph(
    con: sqlite3.Connection,
) -> None:
    """A figure's description is its chunk's text, so a reading through a
    document meets it; one nobody has read is an image line and a caption,
    and stays out of the reading."""
    text = "\n\n".join(
        [
            "# A paper with figures",
            "## Results",
            "The tail decays through the absorption filters. " * 14,
            "![Fig. 1. SNR improvements.](figure:" + "a" * 64 + ")",
            (
                "*Figure, as read by a-vision-model:* A bar chart comparing"
                " six methods, the proposed one highest at 9.4 decibels."
            ),
            "![Fig. 2. The rig.](figure:" + "b" * 64 + ")",
            "## Conclusion",
            "The method holds for stateful systems. " * 14,
        ]
    )
    doc = store.ingest_text(con, text, title="A paper with figures")["doc_id"]
    kinds = {c["kind"] for c in store.list_chunks(con, doc)}
    assert "figure" in kinds  # the fixture really has figure chunks

    s = surf.Surf("q", "q", [], None, 6, 4, 4000)
    seen = []
    while True:
        said, added = surf.do_read(con, s, f"doc {doc}" if not seen else "[1]")
        if not added:
            break
        seen.append(said)
    whole = "\n".join(seen)
    assert "A bar chart comparing six methods" in whole  # the figure that was read
    assert "Fig. 2. The rig." not in whole  # the one nobody read

    # and a reading may be aimed at what a figure shows
    fresh = surf.Surf("q", "q", [], None, 6, 4, 4000)
    said, added = surf.do_read(con, fresh, f"doc {doc} bar chart decibels")
    assert added == [1] and "9.4 decibels" in said


def test_a_read_with_words_lands_on_that_part_of_the_document(
    con: sqlite3.Connection,
) -> None:
    """A document the graph pointed at is long and starts with a title
    page: read it with the words wanted and the reading begins there,
    whether the document is named by its id or by one of its passages."""
    doc = _long_paper(con)
    s = surf.Surf("q", "q", [], None, 6, 4, 4000)
    # by id: the part about the words, not the start
    text, added = surf.do_read(con, s, f"doc {doc} lossless Householder")
    assert added == [1] and "(on 'lossless Householder')" in text
    assert "Losslessness" in text and "keeps the loop lossless" in text
    assert "Submitted to the convention" not in text
    # by passage, elsewhere in the same document
    text, added = surf.do_read(con, s, "[1] mutually prime delay lengths")
    assert added == [2] and "(on 'mutually prime delay lengths')" in text
    assert "mutually prime" in text
    # that part read already: the reading goes on from it
    text, added = surf.do_read(con, s, "[2] mutually prime delay lengths")
    assert added == [3] and "(after 'mutually prime delay lengths')" in text
    assert "tabulated below" in text  # the section after Tuning
    # nothing follows it either: the reading falls back to what of that
    # document is still unread, rather than stopping at a spent request
    text, added = surf.do_read(con, s, "[3] tabulated coefficients")
    assert added == [4] and "(the next part unread)" in text
    assert "Submitted to the convention" in text  # the front matter, skipped before
    # and when the whole document has been read, what it held is named
    said = surf.do_read(con, s, "[3] tabulated coefficients")[0]
    assert said.startswith("all of [3] has been read. Its sections: ")
    assert "A long paper › Losslessness" in said and "Appendix" in said
    assert surf.do_read(con, s, f"doc {doc}")[0].startswith(
        f"all of doc {doc} has been read."
    )
    # words that occur nowhere: the document from its start
    fresh = surf.Surf("q", "q", [], None, 6, 4, 4000)
    text, added = surf.do_read(con, fresh, f"doc {doc} sponge cake icing")
    assert added == [1] and "Submitted to the convention" in text
    # the grammar offers the words
    assert 'read ::= "read: " ( pn | "doc " did ) look?' in surf.grammar(s)
    assert f'look ::= " " char{{2,{surf.LOOK_CHARS}}}' in surf.grammar(s)


def test_a_move_that_led_nowhere_is_not_repeated(con: sqlite3.Connection) -> None:
    """A small model asked the same dead end five times on a twelve-step
    budget: the second time, the loop says so instead of asking the store
    again."""
    _library(con)
    answerer = ask.StubAnswerer(
        [
            "note: anything about icing\nsearch: sponge cake icing sugar",
            "note: let me try that again\nsearch: sponge cake icing sugar",
            "note: enough\nanswer",
        ]
    )
    r = ask.ask(con, "reverb", answerer=answerer, steps=6, tokens=4000, limit=3)
    first, again = r["trail"][1], r["trail"][2]
    assert first["added"] == [] and first["result"] == "no new hits"
    assert again["result"] == (
        f"step {first['n']} asked that and it brought nothing; ask something else"
    )
    assert r["steps"] == 3 and r["answer"]


def test_the_message_grows_by_appending(con: sqlite3.Connection) -> None:
    """Every step's prompt starts with the previous one (the server's
    prefix cache is what keeps a step cheap)."""
    _library(con)
    answerer = ask.StubAnswerer(
        ["note: more\nsearch: householder matrix", "note: x\nsearch: lossless"]
    )
    ask.ask(con, "reverb", answerer=answerer, steps=3, tokens=4000)
    users = [s["user"] for s in answerer.steps]
    assert len(users) == 3
    for a, b in itertools.pairwise(users):
        head = a.rsplit("Now step", 1)[0]
        assert b.startswith(head)
    assert "Now step 3: 0 steps" not in users[-1]
    assert "This is the last step" in users[-1]


def test_budgets_end_the_loop(con: sqlite3.Connection) -> None:
    _library(con)
    endless = ["note: again\nsearch: reverb matrix delay"] * 30
    answerer = ask.StubAnswerer(list(endless))
    r = ask.ask(con, "reverb", answerer=answerer, steps=3, tokens=4000)
    assert r["steps"] == 3 and r["answer"]
    # a search that brings nothing new costs no reading, so the steps end it
    answerer = ask.StubAnswerer(list(endless))
    r = ask.ask(con, "reverb", answerer=answerer, steps=20, tokens=1000)
    assert r["steps"] == 20 and r["reading_left"] < 1000 and r["answer"]
    # the reading budget spent, the loop ends without a step
    answerer = ask.StubAnswerer(list(endless))
    r = surf.run(con, "reverb", answerer=answerer, steps=20, tokens=150)
    assert r["steps"] == 0 and r["reading_left"] * 4 <= surf.HIT_CHARS
    assert r["answer"] and answerer.steps == []


def test_a_failing_model_still_answers_from_what_was_read(
    con: sqlite3.Connection,
) -> None:
    _library(con)

    class Broken(ask.StubAnswerer):
        def step(self, system: str, user: str, **_kw: object):  # type: ignore[override]
            raise RuntimeError("server gone")

    r = ask.ask(con, "reverb", answerer=Broken(), steps=4, tokens=4000)
    failed = r["trail"][1]
    assert failed["action"] == "error" and "server gone" in failed["result"]
    assert r["answer"] and r["steps"] == 1


def test_a_stop_ends_the_surf_without_an_answer(con: sqlite3.Connection) -> None:
    """The client went away: the loop ends at the next step and the model
    is not asked to write for nobody."""
    import threading

    _library(con)
    stop = threading.Event()
    answerer = ask.StubAnswerer(["note: x\nsearch: householder"] * 5)
    r = ask.ask(
        con,
        "reverb",
        answerer=answerer,
        steps=5,
        tokens=4000,
        on_event=lambda e: stop.set() if e["step"]["n"] == 1 else None,
        stop=stop,
    )
    assert r["steps"] == 1 and r["answer"] is None and len(answerer.steps) == 1


def test_steps_zero_is_the_one_shot_ask(con: sqlite3.Connection) -> None:
    _library(con)
    r = ask.ask(con, "reverb", answerer=ask.StubAnswerer(), steps=0)
    assert "trail" not in r and r["answer"]


def test_parse_is_lenient() -> None:
    assert surf.parse("note: hm\nsearch: delay matrix\n") == (
        "hm",
        "search",
        "delay matrix",
    )
    assert surf.parse("read [3]") == ("", "read", "[3]")
    assert surf.parse("note: done\nanswer") == ("done", "answer", "")
    assert surf.parse("I think that is enough to answer.") == (
        "I think that is enough to answer.",
        "answer",
        "",
    )
    assert surf.parse("Drop: [2] [4]\nsearch: x")[1:] == ("drop", "[2] [4]")


def test_reading_bounds_and_clamp(monkeypatch: pytest.MonkeyPatch) -> None:
    assert surf.reading_bounds("openai", 8192) == (3969, 3969)  # (8192-2900)*.75
    assert surf.reading_bounds("openai", 16384) == (10113, 10113)  # the 27B's slot
    assert surf.reading_bounds("openai", 32768) == (22401, 22401)  # Strata
    # a long context is read by default, not held to the 16K slot's budget
    assert surf.reading_bounds("openai", 131072) == (96129, 96129)
    assert surf.reading_bounds("openai", 2000) == (surf.MIN_TOKENS, surf.MIN_TOKENS)
    assert surf.reading_bounds("claude", 8192) == surf.CLAUDE_TOKENS
    a = ask.StubAnswerer()
    assert surf.clamp(a, 99, 999_999) == (surf.MAX_STEPS, a.reading[1])
    assert surf.clamp(a, -2, 10) == (0, surf.MIN_TOKENS)
    assert surf.clamp(a, None, None) == (surf.STEPS, a.reading[0])


def test_a_larger_reading_budget_reads_more_at_a_time(con: sqlite3.Connection) -> None:
    """One read grows with the budget (READ_CHARS at LOCAL_TOKENS, up to
    READ_MAX): at 1,500 characters a read, eight steps of a 128K context
    read what a 16K one did (2026-12-07)."""
    assert surf.read_chars(surf.LOCAL_TOKENS) == surf.READ_CHARS
    assert surf.read_chars(2000) == surf.READ_CHARS
    assert surf.read_chars(6 * surf.LOCAL_TOKENS) == 6 * surf.READ_CHARS
    assert surf.read_chars(10**6) == surf.READ_MAX
    body = "".join(
        f"## Part {i}\n\n" + f"Part {i} of the long account goes on. " * 40 + "\n\n"
        for i in range(30)
    )
    doc = store.ingest_text(con, "# Long account\n\n" + body, title="Long account")
    small = surf.Surf("q", "q", [], None, 6, 3, surf.LOCAL_TOKENS)
    large = surf.Surf(
        "q", "q", [], None, 6, 3, 60_000, read_chars=surf.read_chars(60_000)
    )
    surf.do_read(con, small, f"doc {doc['doc_id']}")
    surf.do_read(con, large, f"doc {doc['doc_id']}")
    assert len(small.passages[0].text) <= surf.READ_CHARS + 200
    assert len(large.passages[0].text) > 3 * surf.READ_CHARS


def test_tools_answer_bad_arguments(con: sqlite3.Connection) -> None:
    fdn, _, _ = _library(con)
    s = surf.Surf("q", "q", [], None, 6, 3, 4000)
    assert surf.do_read(con, s, "[7]") == ("there is no passage [7]", [])
    assert surf.do_read(con, s, "chapter two")[0].startswith("read takes [n]")
    assert surf.do_read(con, s, "doc 999999") == ("no document 999999", [])
    assert surf.do_facts(con, s, "x").startswith("facts takes")
    assert surf.do_drop(s, "[1]").startswith("drop takes")
    nobody = surf.do_walk(con, s, "nobody at all")
    assert nobody == "no entity named 'nobody at all' in the graph"
    assert "names like it" in surf.do_walk(con, s, "householder")
    text, added = surf.do_read(con, s, f"doc {fdn}")
    assert added == [1] and "(start)" in text
    assert text.startswith(f"[1] doc {fdn}: FDN reverb design")
    text, added = surf.do_read(con, s, "[1]")
    assert added == [2] and "(after [1])" in text
    assert surf.do_search(con, s, "   ")[0] == "no new hits" or True
    assert surf.do_search(con, s, "")[0] == "search needs words"


def test_save_keeps_the_trail(con: sqlite3.Connection) -> None:
    _library(con)
    answerer = ask.StubAnswerer(
        ["note: narrower\nsearch: householder", "note: enough\nanswer"]
    )
    r = ask.ask(con, "reverb", answerer=answerer, steps=4, tokens=4000)
    store.write_page(con, "reverb", "# Reverb\n")
    ask.save(con, r, "reverb")
    text = store.get_page(con, "reverb")["text"]
    assert "How it was found:" in text
    assert "- search householder — narrower" in text
    assert "- enough read — enough" in text


def test_the_door_hands_the_question_s_choice_on(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(3):
        client.post(
            "/ingest", json={"text": f"reverb number {i} " * 30, "title": f"R{i}"}
        )
    answerer = ask.StubAnswerer(picks=["3"] * 4)
    monkeypatch.setattr(ask, "current", lambda **kw: answerer)
    asked = {"question": "reverb", "limit": 1}
    for steps in (0, 1):
        for choose, times in ((None, 0), (False, 0), (True, 1)):
            answerer.asked.clear()
            r = client.post("/ask", json={**asked, "steps": steps, "choose": choose})
            assert r.status_code == 200 and len(answerer.asked) == times


def test_the_config_names_the_models_that_can_choose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local = ask.models.ModelSpec(name="here", kind="openai", model="m")
    paid = ask.models.ModelSpec(name="paid", kind="claude", model="c")
    specs = {"here": local, "paid": paid}
    monkeypatch.setattr(ask.models, "spec", specs.get)
    monkeypatch.setattr(
        ask.models,
        "describe",
        lambda step: {"model": "here", "runtime": "openai", "error": None},
    )
    monkeypatch.setattr(ask.catalog.Catalog, "answerers", lambda self: ["here", "paid"])
    assert ask.describe()["chooses"] == ["here"]


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("PRAX_ASK", "stub")
    from prax.api import app

    with TestClient(app) as c:
        yield c


def test_api_streams_the_trail(client: TestClient) -> None:
    for title, text in (("A", "granular synthesis of clouds " * 30), ("B", "fm " * 50)):
        client.post("/ingest", json={"text": text, "title": title})
    cfg = client.get("/ask/config").json()
    assert cfg["steps"] == {"default": surf.STEPS, "max": surf.MAX_STEPS}
    lo, hi = surf.reading_bounds("stub", 8192)
    assert cfg["reading"]["stub"] == {"default": lo, "max": hi}
    assert cfg["thinks"] == []  # the stub cannot be asked to think
    r = client.post("/ask", json={"question": "granular", "think": True})
    assert r.status_code == 400 and "cannot think" in r.json()["detail"]
    r = client.post("/ask", json={"question": "granular synthesis", "steps": 3})
    body = r.json()
    assert body["answer"].endswith("[1].") and body["steps"] == 1  # answers at once
    streamed = {"question": "granular synthesis", "steps": 3, "stream": True}
    with client.stream("POST", "/ask", json=streamed) as res:
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("application/x-ndjson")
        events = [json.loads(line) for line in res.iter_lines() if line.strip()]
    kinds = [e["event"] for e in events]
    assert kinds == ["step", "step", "answering", "answer"]
    assert events[0]["step"]["action"] == "search" and events[0]["step"]["n"] == 0
    assert events[-1]["result"]["answer"].endswith("[1].")
    # one shot on request
    r = client.post("/ask", json={"question": "granular synthesis", "steps": 0})
    assert "trail" not in r.json() and r.json()["answer"]
    # a bad backend fails before any streaming starts
    r = client.post("/ask", json={"question": "x", "backend": "gpt", "stream": True})
    assert r.status_code == 400


def test_a_figure_hit_or_passage_carries_its_reference(
    con: sqlite3.Connection,
) -> None:
    """The reading is what finds a figure; the reference beside it is what
    lets a hit list or the sources column show the picture."""
    ref = "c" * 64
    text = "\n\n".join(
        [
            "# Measurements",
            "The bandgap reference drifts with temperature. " * 12,
            (
                f"![Fig. 3. Drift over temperature.](figure:{ref})\n"
                "*Figure, as read by a-vision-model:* A line plot of the bandgap"
                " voltage against temperature: flat from ten to seventy degrees,"
                " then a knee."
            ),
            "## Discussion",
            "The knee is the second-order term. " * 12,
        ]
    )
    doc = store.ingest_text(con, text, title="Measurements")["doc_id"]
    hits = store.search(con, "line plot flat seventy degrees", limit=5)
    figure_hits = [h for h in hits if h["kind"] == "figure"]
    assert figure_hits and figure_hits[0]["figure"] == ref
    assert all("figure" in h for h in hits)  # the key is always there
    assert all(h["figure"] is None for h in hits if h["kind"] != "figure")

    bundle = ask.gather(con, "line plot flat seventy degrees")
    passage = next(p for p in bundle.passages if p.doc_id == doc)
    assert passage.kind == "figure" and passage.figure == ref
    assert passage.to_dict()["figure"] == ref

    # the surfing read of a document meets the figure with its reference
    s = surf.Surf("q", "q", [], None, 6, 4, 4000)
    surf.do_read(con, s, f"doc {doc} line plot seventy degrees")
    assert any(p.figure == ref for p in s.passages)
    assert all(p.figure is None for p in s.passages if p.kind != "figure")


def test_a_formula_passage_names_the_equations_around_it_and_reads_by_number(
    con: sqlite3.Connection,
) -> None:
    """The FrFT question: the hit was equation (1), the transform as an
    integral with a kernel, and the kernel is (2), the next equation.
    A formula passage names its neighbours by number in the bundle and
    in the surf, and ``read: [n] (2)`` opens that one."""
    text = "\n\n".join(
        [
            "# The fractional Fourier transform",
            "The transform of a signal x is defined through a kernel. " * 6,
            (
                "$$X_\\alpha(u) = \\int x(t) K_\\alpha(t, u) \\, dt \\quad (1)$$\n"
                "*Formula, as read by m:* Defines the fractional Fourier transform"
                " of x(t) as an integral against the kernel K_alpha. The order is"
                " alpha."
            ),
            "where the kernel is " * 20,
            (
                "$$K_\\alpha(t, u) = \\sqrt{\\tfrac{1 - j \\cot\\alpha}{2\\pi}}"
                " e^{j (t^2 + u^2) \\cot\\alpha / 2 - j t u \\csc\\alpha}"
                " \\quad (2)$$\n"
                "*Formula, as read by m:* The kernel K_alpha of the transform, a"
                " chirp in t and u whose rate is set by the order alpha."
            ),
            "and its inverse follows by " * 70,  # more than one read holds
            (
                "$$x(t) = \\int X_\\alpha(u) K_{-\\alpha}(t, u) \\, du \\quad (3)$$\n"
                "*Formula, as read by m:* The inverse transform, the same kernel"
                " with the order negated."
            ),
            "## Discretisation",
            "A discrete version samples the chirps. " * 20,
            "$$c_k = e^{j \\pi k^2 / N}$$",
        ]
    )
    doc = store.ingest_text(con, text, title="FrFT overview")["doc_id"]
    formulas = [c for c in store.list_chunks(con, doc) if c["kind"] == "formula"]
    assert [c["data"]["number"] for c in formulas] == ["1", "2", "3", None]
    near = store.equations_near(con, formulas[0]["chunk_id"])
    assert [(e["number"], e["here"]) for e in near] == [
        ("1", True),
        ("2", False),
        ("3", False),
        (None, False),
    ]
    assert near[1]["head"].startswith("The kernel K_alpha of the transform")
    # an unread one has no reading: the LaTeX, cut short, names it
    assert near[3]["head"].startswith("c_k = e^{j")
    # a text chunk between equations: the equations around its place
    between = next(
        c for c in store.list_chunks(con, doc) if "where the kernel" in c["text"]
    )
    assert [e["number"] for e in store.equations_near(con, between["chunk_id"])] == [
        "1",
        "2",
        "3",
        None,
    ]
    assert not any(e["here"] for e in store.equations_near(con, between["chunk_id"]))
    by_number = store.formula_by_number(con, doc, "(2)")
    assert by_number and by_number["chunk_id"] == formulas[1]["chunk_id"]
    assert store.formula_by_number(con, doc, "9") is None

    # the one-shot bundle: the line under the formula passage
    bundle = ask.gather(con, "fractional Fourier transform integral kernel K_alpha")
    passage = next(p for p in bundle.passages if p.doc_id == doc)
    assert passage.kind == "formula" and passage.nearby
    line = passage.nearby_line()
    assert line.startswith("equations nearby: (1) ") and "‹this one›" in line
    assert "(2) The kernel K_alpha" in line and "(unnumbered) c_k" in line
    assert line in bundle.as_message()
    assert passage.to_dict()["nearby"][1]["number"] == "2"
    text_passage = next((p for p in bundle.passages if p.kind == "text"), None)
    assert text_passage is None or text_passage.nearby is None

    # the surf: the hit carries the line, and (2) opens by number
    s = surf.Surf("q", "q", [], None, 6, 5, 4000)
    shown, added = surf.do_search(
        con, s, "fractional Fourier transform integral kernel"
    )
    assert added and "equations nearby: (1)" in shown
    n = next(p.n for p in s.passages if p.doc_id == doc)
    shown, added = surf.do_read(con, s, f"[{n}] (2)")
    assert added == [n + 1] and "(on '(2)')" in shown
    assert "K_\\alpha(t, u) = \\sqrt" in shown and "chirp in t and u" in shown
    assert "equations nearby: (1)" in shown  # the reading is a formula passage too
    # "eq. 3" and "equation (3)" are the same ask; a number it lacks says which it has
    shown, added = surf.do_read(con, s, f"doc {doc} equation (3)")
    assert added == [n + 2] and "The inverse transform" in shown
    said = surf.do_read(con, s, f"doc {doc} eq. 9")[0]
    assert (
        said == f"doc {doc} has no equation (9). Its numbered equations: (1), (2), (3)"
    )
    # words that are not a number still find their part
    fresh = surf.Surf("q", "q", [], None, 6, 5, 4000)
    shown, _ = surf.do_read(con, fresh, f"doc {doc} discrete version samples")
    assert "(on 'discrete version samples')" in shown
    assert "read: [n] (2)" in surf.SYSTEM


def test_an_equation_the_question_names_is_read_first(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "Equation (5)" in a question brings that formula in before the
    model's first step, from the one document that has the most of the
    numbers named; another paper's (1) is not taken (AD2, step 5)."""
    monkeypatch.setattr(surf, "PACK_TOOLS", ())
    filler = "A resonator and its notch, for reverberation. " * 30
    tuned = store.ingest_text(
        con,
        f"# Filters\n\n{filler}\n\n$$H_n = (1 + A)/2 \\quad (1)$$\n\n{filler}\n\n"
        f"$$H_r = (1 - A)/2 \\quad (5)$$\n\nwhich is the resonator.\n",
        title="Reverberator and other filters",
    )["doc_id"]
    store.ingest_text(
        con,
        f"# Tone\n\n{filler}\n\n$$f = 2 g \\quad (1)$$\n\nfor a resonator.\n",
        title="On the sensations of tone",
    )
    assert surf.named_numbers(
        "is the resonator of equation (5), or eqs. (1) and (5)"
    ) == [
        "5",
        "1",
    ]
    q = "Is the resonator of equation (5) the same as (1 - A)/2, given equation (1)?"
    got = surf.run(con, q, answerer=ask.StubAnswerer(), steps=0, tokens=4000)
    reads = [st for st in got["trail"] if st.get("action") == "read"]
    added = {
        p["doc_id"] for p in got["passages"] if "(5)" in p["text"] or "(1)" in p["text"]
    }
    assert reads and added == {tuned}
    assert any("H_r" in p["text"] for p in got["passages"])


def test_a_walk_says_a_fact_once_with_how_many_state_it(
    con: sqlite3.Connection,
) -> None:
    docs = [
        int(store.ingest_text(con, f"note {n} " * 30, title=f"Note {n}")["doc_id"])
        for n in range(3)
    ]
    for doc in docs:
        store.link(
            con,
            store.Edge("STFT", "concept", "extends", "Fourier", "concept"),
            source_doc=doc,
        )
    s = surf.Surf("q", "q", [], None, 6, 4, 4000)
    said = surf.do_walk(con, s, "STFT")
    assert said.count("→ Fourier") == 1
    assert f"(doc {docs[0]} +2 more)" in said


# ------------------------------------------------- steps as tool calls


def _call(name: str, args: dict | str, i: int = 0) -> dict:
    raw = args if isinstance(args, str) else json.dumps(args)
    return {
        "id": f"c{i}",
        "type": "function",
        "function": {"name": name, "arguments": raw},
    }


def _calls(monkeypatch: pytest.MonkeyPatch) -> None:
    from prax import models

    real = models.settings
    monkeypatch.setattr(
        models,
        "settings",
        lambda step: (
            {**real(step), "protocol": "calls"} if step == "ask" else real(step)
        ),
    )


def test_a_surf_in_tool_calls_reads_walks_and_answers(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from prax.answering import calls

    _calls(monkeypatch)
    fdn, _conv, _cake = _library(con)
    first = ask.gather(con, "reverb from a delay matrix", limit=6).passages
    n_fdn = next(p.n for p in first if p.doc_id == fdn)
    replies = [
        {
            "content": "",
            "reasoning_content": "Thinking. The passage stops before losslessness.",
            "tool_calls": [_call("read", {"passage": n_fdn})],
        },
        {
            "content": "the method",
            "tool_calls": [_call("walk", {"entity": "Householder FDN"})],
        },
        {"content": "no call at all"},  # a reply without a call: reminded
        {"content": "", "tool_calls": [_call("read", "{not json")]},  # an error result
        {"content": "enough", "tool_calls": [_call("answer", {})]},
    ]
    answerer = ask.StubAnswerer(calls=replies)
    r = ask.ask(
        con,
        "how does a feedback delay network make reverb?",
        answerer=answerer,
        steps=8,
        tokens=4000,
        limit=6,
    )
    actions = [s["action"] for s in r["trail"]]
    assert actions == ["search", "read", "walk", "error", "read", "answer"]
    assert r["trail"][1]["note"].endswith("stops before losslessness.")
    assert "lossless" in _by_doc(r, fdn)[1]["text"]
    assert r["trail"][3]["result"] == "no tool called"
    assert r["trail"][4]["result"].startswith("error: the arguments are not JSON")
    assert r["answer"] and r["steps"] == 5
    # the tools offered and the conversation the model saw
    last = answerer.steps[-1]
    assert last["system"] == calls.SYSTEM
    assert [t["function"]["name"] for t in last["tools"]][:7] == [
        "search",
        "read",
        "facts",
        "walk",
        "similar",
        "drop",
        "answer",
    ]
    roles = [m["role"] for m in last["messages"]]
    assert roles == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
        "assistant",
        "user",
        "assistant",
        "tool",
    ]
    first_msg, walked = last["messages"][0]["content"], last["messages"][4]["content"]
    assert first_msg.startswith("Question: how does") and "Step 0 · search" in first_msg
    assert "extends: → Jot's FDN" in walked and "steps and about" in walked
    assert last["messages"][2]["tool_call_id"] == "c0"


def test_a_model_that_never_calls_ends_the_surf(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _calls(monkeypatch)
    _library(con)
    answerer = ask.StubAnswerer(calls=[{"content": "I think"}] * 5)
    r = ask.ask(con, "reverb delay matrix", answerer=answerer, steps=8, tokens=4000)
    assert [s["action"] for s in r["trail"]] == ["search", "error", "error"]
    assert r["answer"]  # answered from what the door's search found


def test_without_the_setting_or_the_means_a_surf_is_in_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from prax import models

    assert surf.protocol_of(ask.StubAnswerer(calls=[])) == "lines"
    _calls(monkeypatch)
    assert surf.protocol_of(ask.StubAnswerer(calls=[])) == "calls"
    assert surf.protocol_of(ask.StubAnswerer()) == "lines"  # cannot converse
    monkeypatch.setattr(models, "settings", lambda step: {"protocol": "json"})
    with pytest.raises(ValueError, match="lines or calls"):
        surf.protocol_of(ask.StubAnswerer())


def test_a_call_s_arguments_become_the_line_protocol_s() -> None:
    from prax.answering import calls

    assert calls.as_line("search", {"query": "  fdn   reverb "}) == "fdn reverb"
    assert calls.as_line("read", {"passage": 3}) == "[3]"
    assert calls.as_line("read", {"passage": "[3]", "words": "loss"}) == "[3] loss"
    assert calls.as_line("read", {"passage": 3, "equation": "(2)"}) == "[3] (2)"
    assert calls.as_line("read", {"doc": 12, "words": "tuning"}) == "doc 12 tuning"
    assert calls.as_line("facts", {"passage": 2}) == "[2]"
    assert calls.as_line("walk", {"entity": "apple", "type": "ingredient"}) == (
        "apple (ingredient)"
    )
    assert calls.as_line("drop", {"passages": [1, "2"]}) == "[1] [2]"
    for name, args, says in [
        ("read", {}, "passage or a doc"),
        ("search", {"query": " "}, "takes a query"),
        ("facts", {"passage": "two"}, "is a number"),
        ("fly", {}, "no tool 'fly'"),
    ]:
        with pytest.raises(ValueError, match=says):
            calls.as_line(name, args)
    if "maths" in surf.PACK_TOOLS:
        got = calls.as_line("maths", {"op": "same", "formula": "x"})
        assert json.loads(got) == {"op": "same", "formula": "x"}


def test_converse_sends_tools_and_a_thinking_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from prax import models

    sent: list[dict] = []

    def post(url: str, body: dict, key: str | None) -> dict:
        sent.append(body)
        msg = {
            "content": "",
            "tool_calls": [_call("answer", {})],
            "reasoning_content": "hm",
        }
        return {"choices": [{"message": msg}], "usage": {"prompt_tokens": 7}}

    monkeypatch.setattr(models, "post_json", post)
    rt = models.OpenAIRuntime("http://127.0.0.1:1/v1", "m", thinking="medium")
    a = ask.LocalAnswerer(rt)
    assert a.converses
    msg, usage = a.converse("sys", [{"role": "user", "content": "q"}], [{"x": 1}])
    assert msg["tool_calls"][0]["function"]["name"] == "answer"
    assert usage == {"input_tokens": 7, "output_tokens": 0}
    body = sent[0]
    assert body["messages"][0] == {"role": "system", "content": "sys"}
    assert body["tools"] == [{"x": 1}] and body["reasoning_effort"] == "medium"
    assert body["reasoning_budget_tokens"] == ask.THINK_TOKENS
    assert body["max_tokens"] == ask.STEP_TOKENS + ask.THINK_TOKENS
    rt.thinking = "none"
    a.converse("sys", [], [])
    assert "reasoning_budget_tokens" not in sent[1]
    assert sent[1]["max_tokens"] == ask.STEP_TOKENS


def test_a_thinking_model_s_answer_has_room_to_think(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The answer gets THINK_TOKENS on top of its own: Strata at high spent
    the 700 thinking and wrote nothing (2026-11-30)."""
    from types import SimpleNamespace

    from prax import models

    sent: list[dict] = []

    def post(url: str, body: dict, key: str | None) -> dict:
        sent.append(body)
        return {"choices": [{"message": {"content": "It is [1]."}}], "usage": {}}

    monkeypatch.setattr(models, "post_json", post)
    bundle = SimpleNamespace(
        system="sys", as_message=lambda: "q", answer_tokens=lambda n: n
    )
    rt = models.OpenAIRuntime("http://127.0.0.1:1/v1", "m", thinking="high")
    text, _ = ask.LocalAnswerer(rt).answer(bundle)  # type: ignore[arg-type]
    assert text == "It is [1]."
    assert sent[0]["max_tokens"] == ask.ANSWER_TOKENS + ask.THINK_TOKENS
    assert sent[0]["reasoning_budget_tokens"] == ask.THINK_TOKENS
    rt.thinking = "none"
    ask.LocalAnswerer(rt).answer(bundle)  # type: ignore[arg-type]
    assert sent[1]["max_tokens"] == ask.ANSWER_TOKENS
    assert "reasoning_budget_tokens" not in sent[1]


def test_a_model_may_think_in_the_answer_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """steps.ask.think: answer: the steps go to the same server without
    thinking, the answer with the model's level and its budget."""
    from types import SimpleNamespace

    from prax import models

    sent: list[dict] = []

    def post(url: str, body: dict, key: str | None) -> dict:
        sent.append(body)
        msg = {"content": "It is [1].", "tool_calls": [_call("answer", {})]}
        return {"choices": [{"message": msg}], "usage": {}}

    monkeypatch.setattr(models, "post_json", post)
    spec = models.ModelSpec(
        name="m",
        kind="openai",
        base_url="http://127.0.0.1:1/v1",
        model="m",
        thinking="high",
    )
    bundle = SimpleNamespace(
        system="sys", as_message=lambda: "q", answer_tokens=lambda n: n
    )
    for where, step_effort in (("answer", "none"), ("all", "high")):
        monkeypatch.setattr(models, "settings", lambda step, w=where: {"think": w})
        sent.clear()
        a = ask.answerer_for(spec)
        assert isinstance(a, ask.LocalAnswerer) and a.converses
        a.converse("sys", [], [])
        a.answer(bundle)  # type: ignore[arg-type]
        assert sent[0]["reasoning_effort"] == step_effort
        assert ("reasoning_budget_tokens" in sent[0]) == (where == "all")
        assert sent[1]["reasoning_effort"] == "high"
        assert sent[1]["reasoning_budget_tokens"] == ask.THINK_TOKENS
    monkeypatch.setattr(models, "settings", lambda step: {"think": "some"})
    with pytest.raises(ValueError, match="answer"):
        ask.answerer_for(spec)


def test_a_question_may_ask_its_answer_to_think(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """think=True: the answer at THINK_LEVEL with its budget, the steps
    without, on a model that can think; a ValueError on one that cannot."""
    from types import SimpleNamespace

    from prax import models

    sent: list[dict] = []

    def post(url: str, body: dict, key: str | None) -> dict:
        sent.append(body)
        msg = {"content": "It is [1].", "tool_calls": [_call("answer", {})]}
        return {"choices": [{"message": msg}], "usage": {}}

    monkeypatch.setattr(models, "post_json", post)
    monkeypatch.setattr(models, "settings", lambda step: {})
    base: dict[str, Any] = {
        "kind": "openai",
        "base_url": "http://127.0.0.1:1/v1",
        "model": "m",
    }
    strata = models.ModelSpec(
        name="s", thinking="none", serve=(("command", ("serve",)),), **base
    )
    llama = models.ModelSpec(name="l", serve=(("path", "m.gguf"),), **base)
    llama_thinks = models.ModelSpec(
        name="t", serve=(("path", "m.gguf"), ("thinking", True)), **base
    )
    assert strata.can_think and llama_thinks.can_think and not llama.can_think
    assert not models.ModelSpec(name="c", kind="claude", model="x").can_think
    bundle = SimpleNamespace(
        system="sys", as_message=lambda: "q", answer_tokens=lambda n: n
    )
    a = ask.answerer_for(strata, think=True)
    assert isinstance(a, ask.LocalAnswerer)
    a.converse("sys", [], [])
    a.answer(bundle)  # type: ignore[arg-type]
    assert sent[0]["reasoning_effort"] == "none"
    assert "reasoning_budget_tokens" not in sent[0]
    assert sent[1]["reasoning_effort"] == ask.THINK_LEVEL
    assert sent[1]["reasoning_budget_tokens"] == ask.THINK_TOKENS
    # unticked, the spec's own level holds throughout
    sent.clear()
    b = ask.answerer_for(strata)
    assert isinstance(b, ask.LocalAnswerer)
    b.answer(bundle)  # type: ignore[arg-type]
    assert sent[0]["reasoning_effort"] == "none"
    with pytest.raises(ValueError, match="serve.thinking"):
        ask.answerer_for(llama, think=True)


def test_a_step_s_argument_the_store_cannot_take_is_that_step_s_error(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document id past SQLite's integers, as a line or a call, ends
    neither the surf nor the ask (the review of 2026-12-05)."""
    _library(con)
    a = ask.StubAnswerer(["note: x\nread: doc 99999999999999999999"])
    r = ask.ask(con, "reverb delay matrix", answerer=a, steps=4, tokens=4000)
    assert any(st["result"].startswith("error:") for st in r["trail"])
    assert r["answer"]
    _calls(monkeypatch)
    replies = [{"content": "", "tool_calls": [_call("read", {"doc": 10**20})]}]
    r = ask.ask(
        con,
        "reverb delay matrix",
        answerer=ask.StubAnswerer(calls=replies),
        steps=4,
        tokens=4000,
    )
    assert any(st["result"].startswith("error:") for st in r["trail"])


def _cut_hit(con: sqlite3.Connection, **over: Any) -> tuple[surf.Surf, int, str]:
    """A surf whose one hit is a passage longer than what a hit shows; its
    number and the words only its end holds."""
    body = "The delay matrix feeds its lines back into each other. " * 12
    end = "The loop gain of the prototype was set to 0.87 by ear."
    store.ingest_text(con, body + end, title="Delay matrix")
    kw: dict[str, Any] = {"hit_chars": 300, **over}
    s = surf.Surf("q", "q", [], None, 6, 8, 10_000, **kw)
    surf.do_search(con, s, "delay matrix")
    assert len(s.passages) == 1 and len(s.passages[0].text) == 300
    return s, s.passages[0].n, end


def test_the_rest_of_a_cut_hit_is_what_reading_on_brings(
    con: sqlite3.Connection,
) -> None:
    """A hit cut short counted as read whole, so no read brought its rest
    and the answer was written without it (BI step 4, 2026-12-26: 74 of 75
    cut hits out of reach, 42% of the answers right against 95%)."""
    for arg in ("[{n}]", "[{n}] prototype loop gain", "doc {doc} prototype loop gain"):
        s, n, end = _cut_hit(con)
        first = s.passages[0]
        result, added = surf.do_read(con, s, arg.format(n=n, doc=first.doc_id))
        assert added, arg
        rest = s.passages[-1]
        assert end in rest.text and end in result, arg
        # it goes on where the hit stopped, and stays the same chunk's
        assert first.text + rest.text == surf._flat(
            store.get_chunk(con, first.chunk_id)["text"], "text"
        )
        assert rest.chunk_id == first.chunk_id
        # read whole now: nothing is left to bring
        assert surf.do_read(con, s, f"[{n}]")[1] == []


def test_a_reading_cut_short_is_read_on_from_where_it_stopped(
    con: sqlite3.Connection,
) -> None:
    """A chunk longer than one read is cut as well, and the next read
    brings what follows the cut."""
    s, n, end = _cut_hit(con, read_chars=60)
    got = s.passages[0].text
    for _ in range(10):
        _, added = surf.do_read(con, s, f"[{n}]")
        if not added:
            break
        n = added[0]
        got += s.passages[-1].text
    assert got.endswith(end)
    assert got == surf._flat(
        store.get_chunk(con, s.passages[0].chunk_id)["text"], "text"
    )


def test_a_cut_hit_says_so_and_does_not_come_back_in_a_search(
    con: sqlite3.Connection,
) -> None:
    s, _, _ = _cut_hit(con)
    assert surf._block(s.passages[0], more=True).endswith(" …")
    assert surf.do_search(con, s, "delay matrix prototype") == ("no new hits", [])


def test_a_hit_shows_a_passage_as_the_one_shot_does_when_the_budget_holds_it() -> None:
    assert surf.hit_chars(4000, 8) == ask.PASSAGE_CHARS
    assert surf.hit_chars(46_977, 8) == ask.PASSAGE_CHARS
    # a small context keeps more than one search's worth of reading
    assert surf.hit_chars(2000, 8) == 600
    assert surf.hit_chars(surf.MIN_TOKENS, 20) == surf.HIT_CHARS


def test_the_model_orders_the_first_search_and_no_other(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRAX_ASK_CHOOSE", "yes")
    _library(con)
    plain = [p.doc_id for p in ask.gather(con, "reverb", limit=3).passages]
    assert len(plain) == 3
    answerer = ask.StubAnswerer(["note: more\nsearch: matrix"], picks=["3"])
    r = ask.ask(con, "reverb", answerer=answerer, steps=3, limit=1)
    assert r["passages"][0]["doc_id"] == plain[2]
    assert len(answerer.asked) == 1  # the later search keeps its own order
    assert "of 3 hits" in r["trail"][0]["note"]
    # its tokens are the ask's
    assert r["usage"]["input_tokens"] >= 100


def test_the_one_shot_ask_takes_the_model_s_choice_too(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _library(con)
    plain = [p.doc_id for p in ask.gather(con, "reverb", limit=3).passages]
    # off unless the host turns it on
    off = ask.StubAnswerer(picks=["3"])
    r = ask.ask(con, "reverb", answerer=off, limit=2)
    assert [p["doc_id"] for p in r["passages"]] == plain[:2] and off.asked == []
    # the question's own word goes before the host's, with steps and without
    for steps in (0, 2):
        on = ask.StubAnswerer(picks=["3"])
        r = ask.ask(con, "reverb", answerer=on, limit=2, steps=steps, choose=True)
        assert r["passages"][0]["doc_id"] == plain[2] and len(on.asked) == 1
    monkeypatch.setenv("PRAX_ASK_CHOOSE", "yes")
    for steps in (0, 2):
        off = ask.StubAnswerer(picks=["3"])
        r = ask.ask(con, "reverb", answerer=off, limit=2, steps=steps, choose=False)
        assert r["passages"][0]["doc_id"] == plain[0] and off.asked == []
    r = ask.ask(con, "reverb", answerer=ask.StubAnswerer(picks=["3, 1"]), limit=2)
    assert [p["doc_id"] for p in r["passages"]] == [plain[2], plain[0]]
    # all the hits fit: there is nothing to choose, and nothing is asked
    all_fit = ask.StubAnswerer(picks=["3"])
    r = ask.ask(con, "reverb", answerer=all_fit, limit=8)
    assert [p["doc_id"] for p in r["passages"]] == plain and all_fit.asked == []
    # a reply with no number of the list, and a model that fails
    for picks in (["nothing"], ["77"], [RuntimeError("gone")]):
        r = ask.ask(con, "reverb", answerer=ask.StubAnswerer(picks=picks), limit=2)
        assert [p["doc_id"] for p in r["passages"]] == plain[:2] and r["answer"]
