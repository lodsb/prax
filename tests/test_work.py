"""The work protocol end to end: the door hands out, a worker that only
speaks HTTP does the work, the door takes the results in and stays the
only writer."""

from __future__ import annotations

import itertools
import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from prax import config, models, steps, store, work, worker
from prax.capture import inbox
from prax.ml import embeddings
from prax.steps import leases
from prax.steps import parse as step_parse


def pending_one(con: Any, doc_id: int) -> dict[str, Any]:
    """The reading a document is waiting for, or {} — a pending request
    is a row of the queue since migration 21, not a field on the
    document."""
    rows = store.pending_readings(con, doc_id)
    return rows[0] if rows else {}


needs_usearch = pytest.mark.skipif(
    not store.vectors_available(), reason="usearch not installed"
)


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("PRAX_EXTRACT", "stub")
    monkeypatch.setenv("PRAX_TITLES", "none")
    monkeypatch.setenv("PRAX_EMBED", "hash")
    work._leases.clear()
    from prax.api import app

    with TestClient(app) as c:
        yield c


def _door(client: TestClient) -> worker.Door:
    return worker.Door("http://testserver", client=client, name="test-worker")


def test_hand_out_and_take_in_extract(client: TestClient) -> None:
    con = client.app.state.con
    a = client.post(
        "/ingest",
        json={"text": "reverb design by feedback delay networks " * 30, "title": "A"},
    ).json()["doc_id"]
    inbox.ingest_upload(
        con, ("a note on granular synthesis " * 30).encode(), filename="b.txt"
    )
    # captures only: the plain ingest is not a capture
    batch = client.get("/work/extract", params={"limit": 5}).json()
    ids = [i["doc_id"] for i in batch["items"]]
    assert a not in ids and len(ids) == 1
    item = batch["items"][0]
    assert item["header"].startswith("Title:") and item["ontology_version"]
    # leased: a second worker gets nothing
    assert client.get("/work/extract", params={"limit": 5}).json()["items"] == []
    assert (
        client.get("/work/extract", params={"limit": 5, "scope": "all"}).json()[
            "items"
        ][0]["doc_id"]
        == a
    )
    # the worker does it with the stub extractor and posts
    d = _door(client)
    work._leases.clear()  # the hand-outs above went to this test, not the worker
    out = worker.run_once(d, steps=("extract",), scope="all", log_=lambda t: None)
    assert "extract" in out
    for doc_id in ids + [a]:
        assert store.get_meta(con, doc_id)["extraction"]["extractor"] == "stub"
    assert (
        client.get("/work/extract", params={"limit": 5, "scope": "all"}).json()["items"]
        == []
    )
    assert client.get("/work/nope").status_code == 400


def test_what_a_worker_posts_beside_its_results_reaches_the_step(
    client: TestClient,
) -> None:
    """The prompt's version and the paid calls' spending go through the
    door's request model, which drops a key it does not name: until
    2026-11-27 both were dropped, no producer named its prompt and no
    ``Pass.post`` spending reached the ledger."""
    con = client.app.state.con
    doc = client.post(
        "/ingest", json={"text": "feedback delay networks " * 40, "title": "FDN"}
    ).json()["doc_id"]
    (item,) = client.get("/work/extract", params={"scope": "all"}).json()["items"]
    assert item["doc_id"] == doc
    triple = {
        "src": "FDN",
        "src_type": "paper",
        "rel": "uses",
        "dst": "a delay line",
        "dst_type": "method",
        "confidence": "EXTRACTED",
        "evidence": "feedback delay networks",
    }
    result = {"doc_id": doc, "extraction": {"summary": "s", "triples": [triple]}}
    spent = {"claude-haiku-5-5": {"input_tokens": 1000, "output_tokens": 10}}
    body = {
        "results": [result],
        "extractor": "local@h",
        "prompt": 7,
        "spent": spent,
        "run": "work-test",
    }
    assert client.post("/work/extract", json=body).json()["applied"] == 1
    producers = {
        r[0]
        for r in con.execute(
            "SELECT producer FROM edges WHERE source_doc = ? AND valid_to IS NULL",
            (doc,),
        )
    }
    assert producers == {"local@h/prompt7"}
    assert store.get_meta(con, doc)["extraction"]["prompt"] == 7
    ledger = store.spending(con)
    assert [m["model"] for m in ledger["by_model"]] == ["claude-haiku-5-5"]


def test_parse_and_titles_through_the_door(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    con = client.app.state.con
    # the reader a capture gets next is pipeline.choose_reader's (its own
    # tests); here the parse alone
    monkeypatch.setenv("PRAX_CHOOSE_READER", "off")
    # a pdf the door only registered: the worker fetches the original and parses
    # sorted: rglob's order is the directory's, which differs between
    # checkouts, and another of the fixture's papers has a caption with no
    # picture, which asks for the crops (CI, 2026-12-04)
    pdf = sorted(Path("tests/fixtures/zotero/storage").rglob("*.pdf"))
    src = next(iter(pdf), None)
    if src is None:
        pytest.skip("no fixture PDF")
    cap = inbox.ingest_upload(
        con, src.read_bytes(), filename="paper.pdf", mime="application/pdf"
    )
    assert not cap.indexed
    batch = client.get("/work/parse").json()
    assert [i["doc_id"] for i in batch["items"]] == [cap.doc_id]
    assert batch["items"][0]["original"] == f"/doc/{cap.doc_id}/original"
    d = _door(client)
    work._leases.clear()
    out = worker.run_once(d, steps=("parse",), log_=lambda t: None)
    assert out["parse"].startswith("1 parsed")
    assert store.get_document(con, cap.doc_id, max_chars=0)["text_len"] > 0
    # nothing to parse again; the paper's outline is a reading the door asks
    # for after a layout read (pipeline.follow_ups), its headings and no more
    after = client.get("/work/parse").json()["items"]
    assert [i.get("extractor") for i in after] in ([], ["outline"])
    # the worker counted the pages on the way and the door kept the count
    assert store.get_meta(con, cap.doc_id)["pages"] >= 1
    # titles: the file name is not a title; a worker with no titles model
    # asks for nothing and marks nothing, so the document waits for one that
    # has a model (it used to be marked tried, and left out for good)
    batch = client.get("/work/titles").json()
    assert [i["doc_id"] for i in batch["items"]] == [cap.doc_id] and batch["items"][0][
        "why"
    ] == "filename"
    work._leases.clear()
    out = worker.run_once(d, steps=("titles",), log_=lambda t: None)
    assert "titles" not in out
    assert "titles_tried" not in store.get_meta(con, cap.doc_id)
    assert [i["doc_id"] for i in client.get("/work/titles").json()["items"]] == [
        cap.doc_id
    ]
    work._leases.clear()
    # a retitle through the door
    rep = client.post(
        "/work/titles",
        json={
            "results": [
                {
                    "doc_id": cap.doc_id,
                    "title": "A Real Title",
                    "source": "test",
                    "confidence": "printed",
                }
            ]
        },
    ).json()
    assert rep["applied"] == 1
    assert store.get_document(con, cap.doc_id, max_chars=0)["title"] == "A Real Title"


@needs_usearch
def test_embed_through_the_door(client: TestClient) -> None:
    con = client.app.state.con
    emb = embeddings.current()
    assert emb is not None
    doc = client.post(
        "/ingest",
        json={"text": "wave digital filters for diode clippers " * 30, "title": "W"},
    ).json()["doc_id"]
    batch = client.get("/work/embed", params={"limit": 50}).json()
    assert batch["model"] == emb.name and batch["chunks"] and batch["fields"]
    assert (
        client.get("/work/embed", params={"limit": 50}).json()["chunks"] == []
    )  # leased
    d = _door(client)
    work._leases.clear()
    out = worker.run_once(d, steps=("embed",), log_=lambda t: None)
    assert out["embed"].endswith("vectors")
    assert store.count_pending_embeddings(con, emb.name) == 0
    assert store.count_pending_document_embeddings(con, emb.name) == 0
    hits = client.get(
        "/search", params={"q": "diode clipper wave digital", "mode": "vec"}
    ).json()
    assert hits and hits[0]["doc_id"] == doc
    merged = client.post("/vectors/merge").json()
    assert merged["chunks"]["delta"] == 0
    # a wrong model is refused
    assert (
        client.post(
            "/work/embed", json={"model": "other", "chunks": [], "fields": []}
        ).status_code
        == 400
    )


def test_a_beat_renews_the_leases_its_worker_holds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    con = client.app.state.con
    inbox.ingest_upload(con, ("a note " * 60).encode(), filename="n.txt")
    work._leases.clear()
    items = client.get("/work/extract", headers={"X-Prax-Worker": "w1"}).json()["items"]
    doc = items[0]["doc_id"]
    held_until = work._leases[("extract", doc)][1]
    job = client.post("/work/session", json={"name": "worker"}).json()["job_id"]
    # another worker's beat does not touch w1's lease
    r = client.post(
        f"/work/session/{job}",
        json={"renew": {"step": "extract", "items": [doc]}},
        headers={"X-Prax-Worker": "w2"},
    ).json()
    assert r["renewed"] == 0 and work._leases[("extract", doc)][1] == held_until
    # the holder's does, for a whole lease again
    monkeypatch.setattr(leases, "LEASE_SECONDS", 5000)
    r = client.post(
        f"/work/session/{job}",
        json={"done": 0, "renew": {"step": "extract", "items": [doc]}},
        headers={"X-Prax-Worker": "w1"},
    ).json()
    assert r["renewed"] == 1 and work._leases[("extract", doc)][1] > held_until + 4000
    # a free item is not leased by a renewal
    assert work.renew("extract", [doc + 1], "w1") == 0
    assert ("extract", doc + 1) not in work._leases


def test_parse_results_land_one_document_at_a_time(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch of two: the first is posted (and its lease released) before
    the second is read, and the session is beaten with the count."""
    con = client.app.state.con
    a = inbox.ingest_upload(
        con, b"first note " * 50, filename="a.txt", mime="text/plain"
    )
    b = inbox.ingest_upload(
        con, b"second note " * 50, filename="b.txt", mime="text/plain"
    )
    for cap in (a, b):  # unindexed, so the parse step wants them
        con.execute(
            "UPDATE documents SET text_hash = NULL, parsed_at = NULL WHERE id = ?",
            (cap.doc_id,),
        )
    con.commit()
    work._leases.clear()
    d = _door(client)
    seen: list[tuple[int, int]] = []  # (doc posted, how many were still leased)
    real_post = d.post_json

    def spying_post(path: str, body: dict | None = None):  # type: ignore[no-untyped-def]
        if path == "/work/parse":
            leased = sum(1 for (step, _), _v in work._leases.items() if step == "parse")
            seen.append((int(body["results"][0]["doc_id"]), leased))
        return real_post(path, body)

    monkeypatch.setattr(d, "post_json", spying_post)
    out = worker.run_once(d, steps=("parse",), log_=lambda t: None, scope="all")
    assert out["parse"].startswith("2 parsed")
    # two posts, one per document; the second document was still leased
    # when the first landed, nothing was when the second did
    assert [doc for doc, _ in seen] == [a.doc_id, b.doc_id]
    assert [leased for _, leased in seen] == [2, 1]
    assert store.get_document(con, a.doc_id, max_chars=0)["text_len"] > 0
    assert store.get_document(con, b.doc_id, max_chars=0)["text_len"] > 0


def test_session_job_and_watch_once(client: TestClient, tmp_path: Path) -> None:
    con = client.app.state.con
    drop = tmp_path / "prax-inbox"
    drop.mkdir()
    f = drop / "note.txt"
    f.write_text("a dropped note about reverb " * 20, encoding="utf-8")
    (drop / "note.txt.json").write_text(
        json.dumps({"title": "Dropped", "tags": ["t"], "domains": ["research"]}),
        encoding="utf-8",
    )
    import os
    import time

    for p in drop.iterdir():
        os.utime(p, (time.time() - 10, time.time() - 10))
    d = _door(client)
    worker.watch(d, folders=[drop], once=True, log_=lambda t: None)
    assert not f.exists()
    recent = inbox.recent(con)
    assert recent and recent[0]["title"] == "Dropped" and recent[0]["tags"] == ["t"]
    jobs = store.list_jobs(con)
    assert (
        jobs["recent"]
        and jobs["recent"][0]["name"] == "worker"
        and jobs["recent"][0]["host"] == "test-worker"
    )
    assert jobs["recent"][0]["status"] == "done"


def test_leases_expire(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    con = client.app.state.con
    inbox.ingest_upload(con, ("a note " * 60).encode(), filename="n.txt")
    assert len(client.get("/work/extract").json()["items"]) == 1
    assert client.get("/work/extract").json()["items"] == []
    monkeypatch.setattr(leases, "LEASE_SECONDS", 0)
    # a fresh hand-out after the lease ran out
    work._leases.clear()
    assert len(client.get("/work/extract").json()["items"]) == 1


def test_the_resolve_step_computes_the_likely_pairs_off_the_door(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The likely tier used to embed every entity name inside the door
    (and crashed it at 138,000 of them): now the door hands a type's
    names to a worker, the worker embeds them and posts the close pairs,
    and the plan reads those. A type is due once a week."""
    from prax.graph import resolution

    con = client.app.state.con
    for paper, concept in (
        ("P", "granular synthesis"),
        ("Q", "granular synthesis method"),
        ("R", "room acoustics"),
    ):
        store.link(
            con,
            store.Edge(paper, "paper", "about", concept, "concept"),
            source_doc=None,
            producer="test",
        )
    monkeypatch.setattr(resolution, "LIKELY_THRESHOLD", 0.8)  # the hash embedder
    batch = client.get("/work/resolve").json()
    assert batch["type"] == "concept" and len(batch["names"]) == 3
    assert batch["threshold"] == 0.8 and batch["model"] == "hash-test"
    # leased: nothing else of that type goes out; the next type may
    again = client.get("/work/resolve").json()
    assert again["type"] != "concept"
    work._leases.clear()
    said: list[str] = []
    out = worker.run_once(_door(client), steps=("resolve",), log_=said.append)
    assert out["resolve"].startswith("concept: 1 likely pairs among 3 names")
    rows = store.entity_candidates(con, "concept")
    assert len(rows) == 1 and rows[0]["producer"] == "hash-test via test-worker"
    assert {rows[0]["a_name"], rows[0]["b_name"]} == {
        "granular synthesis",
        "granular synthesis method",
    }
    plan = client.post("/graph/resolve", json={}).json()["plan"]
    assert plan["likely"]["count"] == 1
    assert plan["likely"]["computed"].keys() == {"concept"}
    # computed this week: the type is not handed out again, the others are
    work._leases.clear()
    types = set()
    for _ in range(6):
        b = client.get("/work/resolve").json()
        if b["type"]:
            types.add(b["type"])
    assert "concept" not in types
    # a wrong model is refused, as for embed
    r = client.post(
        "/work/resolve", json={"type": "concept", "model": "other", "pairs": []}
    )
    assert r.status_code == 400
    assert (
        client.post(
            "/work/resolve", json={"type": "paper", "model": "hash"}
        ).status_code
        == 400
    )


def test_the_adjudicate_step_spends_only_when_told_and_records_its_decisions(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The likely pairs go to the adjudicate step's model through the
    worker (paid: --spend), the decisions come back as merges and
    recorded declines, and the script that opened the database file for
    this is no longer the way."""
    from prax import models
    from prax.graph import resolution

    con = client.app.state.con
    for paper, concept in (
        ("P", "granular synthesis"),
        ("Q", "granular synthesis method"),
        ("R", "spatial audio"),
        ("S", "spatial audio coding"),
    ):
        store.link(
            con,
            store.Edge(paper, "paper", "about", concept, "concept"),
            source_doc=None,
            producer="test",
        )
    monkeypatch.setattr(resolution, "LIKELY_THRESHOLD", 0.7)
    work._leases.clear()
    worker.run_once(_door(client), steps=("resolve",), log_=lambda t: None)
    assert len(resolution.plan(con).likely) == 2
    # no adjudicate model: the step is silent
    monkeypatch.setattr(models, "resolve", lambda s: None)
    out = worker.run_once(_door(client), steps=("adjudicate",), log_=lambda t: None)
    assert "adjudicate" not in out
    assert client.get("/work/adjudicate").json()["items"] == []
    # a paid model without --spend: skipped, nothing fetched
    spec = models.ModelSpec(name="opus", kind="claude", model="claude-opus-5")
    monkeypatch.setattr(
        models, "resolve", lambda s: spec if s == "adjudicate" else None
    )
    out = worker.run_once(_door(client), steps=("adjudicate",), log_=lambda t: None)
    assert out["adjudicate"].startswith("skipped: the adjudicate step is opus (paid)")

    # with --spend the model decides: the granular pair merges, the audio pair is a no
    class Judge:
        name = "claude-opus-5"
        cost = 0.0055

        def __init__(self, model=""):
            self.usage = {"input_tokens": 900, "output_tokens": 40}

        def decide(self, cands):
            return ["granular" in c.keep_name for c in cands]

    monkeypatch.setattr(resolution, "ClaudeAdjudicator", Judge)
    said: list[str] = []
    out = worker.run_once(
        _door(client), steps=("adjudicate",), spend=True, log_=said.append
    )
    assert out["adjudicate"] == (
        "1 merged, 1 kept apart, 0 left for a person, of 2 pairs"
    )
    assert resolution.plan(con).likely == []
    merged = con.execute(
        "SELECT count(*) FROM entities WHERE canonical_id IS NOT NULL"
    ).fetchone()[0]
    assert merged == 1
    assert (
        con.execute(
            "SELECT decided_by FROM entity_candidates WHERE decided = 'different'"
        ).fetchone()["decided_by"]
        == "claude-opus-5"
    )
    assert client.get("/work/adjudicate").json()["items"] == []  # nothing left


def test_a_local_adjudicator_settles_the_sure_pairs_and_leaves_the_rest(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A local model's calibrated probability decides a pair it is sure
    about and leaves the middle to a person: the number is kept on the
    pair, which the step does not hand out again, and the review page
    shows it. Free, so no --spend (docs/eval/confidence-2026-09-28.md)."""
    from prax import models
    from prax.graph import resolution

    con = client.app.state.con
    for paper, concept in (
        ("P", "granular synthesis"),
        ("Q", "granular synthesis method"),
        ("R", "spatial audio"),
        ("S", "spatial audio coding"),
    ):
        store.link(
            con,
            store.Edge(paper, "paper", "about", concept, "concept"),
            source_doc=None,
            producer="test",
        )
    monkeypatch.setattr(resolution, "LIKELY_THRESHOLD", 0.7)
    work._leases.clear()
    worker.run_once(_door(client), steps=("resolve",), log_=lambda t: None)
    assert len(resolution.plan(con).likely) == 2
    spec = models.ModelSpec(
        name="srv", kind="openai", base_url="http://127.0.0.1:1/v1", model="q"
    )
    monkeypatch.setattr(
        models, "resolve", lambda s: spec if s == "adjudicate" else None
    )
    monkeypatch.setattr(
        models,
        "settings",
        lambda s: (
            {"settle": 0.9, "platt": {"a": 1.0, "b": 0.0}} if s == "adjudicate" else {}
        ),
    )
    asked: list[str] = []

    def probability(self, c):  # the server's answer, without a server
        asked.append(c.keep_name)
        return 0.97 if "granular" in c.keep_name else 0.5

    monkeypatch.setattr(resolution.LocalAdjudicator, "probability", probability)
    out = worker.run_once(_door(client), steps=("adjudicate",), log_=lambda t: None)
    assert out["adjudicate"] == (
        "1 merged, 0 kept apart, 1 left for a person, of 2 pairs"
    )
    left = con.execute(
        "SELECT decided, p_same, p_by FROM entity_candidates WHERE p_same IS NOT NULL"
    ).fetchall()
    # both keep their number; the merged one left the plan by its merge
    assert sorted(r["p_same"] for r in left) == [0.5, 0.97]
    assert {r["p_by"] for r in left} == {"q (calibrated, 0.9)"}
    # the middle is a person's now: not handed out again, shown on the page
    assert client.get("/work/adjudicate").json()["items"] == []
    page = store.candidates_page(con)
    assert [i["p_same"] for i in page["items"]] == [0.5]
    assert len(asked) == 2


def test_the_local_adjudicator_settles_by_its_threshold() -> None:
    from prax.graph import resolution

    judge = resolution.LocalAdjudicator(base_url="http://x", model="q", settle=0.9)
    assert [judge.settled(p) for p in (0.95, 0.9, 0.5, 0.1, 0.02, None)] == [
        True,
        True,
        None,
        False,
        False,
        None,
    ]
    assert "Answer yes or no" in resolution.local_prompt("tool", "a", "b")


def test_a_title_whose_server_is_down_is_deferred_not_the_whole_pass(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The titles model's server paused for marker failed the whole titles
    pass ("pass failed: ServerNotReady") every cycle; now the item is
    deferred like a reading, no try recorded against it."""
    from prax import models

    con = client.app.state.con
    cap = inbox.ingest_upload(
        con, ("a paper on granular synthesis " * 40).encode(), filename="scan_01.txt"
    )
    spec = models.ModelSpec(
        name="srv", kind="openai", base_url="http://127.0.0.1:1/v1", model="q"
    )
    monkeypatch.setattr(models, "resolve", lambda s: spec if s == "titles" else None)

    class Down:
        name = "q@127.0.0.1:1"

        def chat(self, system, user, **kw):
            raise models.ServerNotReady("http://127.0.0.1:1/v1: not answering")

    monkeypatch.setattr(models, "runtime", lambda s: Down())
    said: list[str] = []
    out = worker.run_once(_door(client), steps=("titles",), log_=said.append)
    assert "pass failed" not in " ".join(said)
    assert any("not yet" in line for line in said)
    assert "titles" in out
    assert "titles_tried" not in store.get_meta(con, cap.doc_id)
    held = work._leases[("titles", cap.doc_id)]
    assert held[1] > time.monotonic() + work.DEFER_SECONDS - 60
    assert client.get("/work/titles").json()["items"] == []  # deferred, not out again


def test_a_requested_reading_goes_out_first_and_comes_back_with_its_outcome(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person asks for the vision model over a scanned PDF from the
    document page; the door hands the request out before the pending
    captures, the worker runs the named extractor in the asked mode with
    force, and the outcome lands on the document."""
    import pymupdf

    from prax import models

    con = client.app.state.con
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "A printed page.")
    doc.new_page()  # a scan
    pdf = doc.tobytes()
    doc.close()
    scan = store.register(con, pdf, mime="application/pdf", title="scan.pdf")["doc_id"]
    store.index_text(con, scan, "old OCR text " * 40, text_source="pymupdf4llm-ocr/1")
    # the request: validated against the type
    r = client.post(f"/doc/{scan}/reading", json={"extractor": "vision", "mode": None})
    assert r.status_code == 400 and "does not read" in r.json()["detail"]
    ask = {"extractor": "vision-pages", "mode": "all"}
    r = client.post(f"/doc/{scan}/reading", json=ask)
    assert r.status_code == 200 and r.json()["state"] == "requested"
    assert client.get("/readings").json()["requested"][0]["doc_id"] == scan
    # the door hands it out first, named, forced, in its mode
    batch = client.get("/work/parse").json()
    item = batch["items"][0]
    assert item["doc_id"] == scan and item["extractor"] == "vision-pages"
    assert item["mode"] == "all" and item["force"] is True and "previous" not in item
    work._leases.clear()
    # the worker: a fake vision model; every page rendered, since mode is all
    seen: list[str] = []
    spec = models.ModelSpec(
        name="server-vl", kind="openai", base_url="http://127.0.0.1:1/v1", model="vl"
    )
    monkeypatch.setattr(models, "resolve", lambda s: spec if s == "vision" else None)

    class FakeRuntime:
        def chat(self, system, user, **kw):
            seen.append(
                str(config.setting("parse.vision_pages", "PRAX_VISION_PAGES", ""))
            )
            return "(handwritten) a transcribed page " + "word " * 100, {}

    monkeypatch.setattr(models, "runtime", lambda s: FakeRuntime())
    monkeypatch.delenv("PRAX_VISION_PAGES", raising=False)
    out = worker.run_once(_door(client), steps=("parse",), log_=lambda t: None)
    assert out["parse"].startswith("1 parsed")
    assert seen == ["all", "all"] and os.environ.get("PRAX_VISION_PAGES") is None
    text = store.get_document(con, scan)["text"]
    assert "(handwritten) a transcribed page" in text and "old OCR" not in text
    reading = store.get_meta(con, scan)["reading"]
    assert reading["state"] == "done" and reading["outcome"] == "upgraded"
    assert reading["stamp"].startswith("vision-pages/")
    assert reading["stamp"].endswith("+vl@127.0.0.1:1+all")
    assert client.get("/work/parse").json()["items"] == []  # done, not handed out again
    assert client.get("/readings").json()["recent"][0]["state"] == "done"
    # a paid vision model is refused, and the refusal is the outcome
    client.post(f"/doc/{scan}/reading", json={"extractor": "vision-pages"})
    work._leases.clear()
    paid = models.ModelSpec(name="sonnet", kind="claude", model="claude-sonnet-5")
    monkeypatch.setattr(models, "resolve", lambda s: paid if s == "vision" else None)
    worker.run_once(_door(client), steps=("parse",), log_=lambda t: None)
    # the refusal is the reading's outcome: it is finished, not waiting
    assert not store.pending_readings(con, scan)
    reading = store.get_meta(con, scan)["reading"]
    assert reading["state"] == "error" and "(paid)" in reading["error"]
    assert client.delete(f"/doc/{scan}/reading").json()["removed"] is True


def test_the_door_asks_for_readings_of_captures_when_the_vision_model_is_free(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An uploaded image, and a captured page whose parse found figures,
    get a reading request from the door itself — only when the vision
    model is a local server; with Claude set, nothing is asked."""
    from prax import models

    con = client.app.state.con
    png = b"\x89PNG\r\n\x1a\n" + bytes(40)
    image = inbox.ingest_upload(con, png, filename="panel.png", mime="image/png")
    # Claude as the vision model: the door leaves the image alone
    paid = models.ModelSpec(name="sonnet", kind="claude", model="claude-sonnet-5")
    monkeypatch.setattr(models, "resolve", lambda s: paid if s == "vision" else None)
    client.get("/work/parse")
    assert not store.pending_readings(con, image.doc_id)
    # a local server: the image is asked for, once, and handed out next
    free = models.ModelSpec(
        name="server-vl", kind="openai", base_url="http://127.0.0.1:1/v1", model="vl"
    )
    monkeypatch.setattr(models, "resolve", lambda s: free if s == "vision" else None)
    client.get("/work/parse")
    reading = pending_one(con, image.doc_id)
    assert reading["extractor"] == "vision" and reading["by"] == "door"
    work._leases.clear()
    items = client.get("/work/parse").json()["items"]
    assert [i["extractor"] for i in items if i["doc_id"] == image.doc_id] == ["vision"]
    # a captured page whose parse found a figure: its figures are asked for
    html = b"<html><body>x</body></html>"
    page = inbox.ingest_upload(con, html, filename="p.html", mime="text/html")
    text = "# A page\n\nProse.\n\n![A plot](figure:" + "ab" * 32 + ")\n"
    result = {"doc_id": page.doc_id, "extractor": "trafilatura/9", "text": text * 20}
    rep = client.post("/work/parse", json={"results": [result]}).json()
    assert rep["applied"] == 1
    reading = pending_one(con, page.doc_id)
    assert reading["extractor"] == "figures" and reading["by"] == "door"
    # a parse without figures asks for nothing
    plain = inbox.ingest_upload(con, html + b" ", filename="q.html", mime="text/html")
    prose = "Prose. " * 60
    result = {"doc_id": plain.doc_id, "extractor": "trafilatura/9", "text": prose}
    client.post("/work/parse", json={"results": [result]})
    assert not store.pending_readings(con, plain.doc_id)


def test_a_backlog_pass_re_reads_what_a_revised_extractor_would_read_differently(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document whose text came from an earlier revision of its extractor
    is stale; scope 'all' hands it out after the captures, the re-read moves
    the stamp (and costs only the parse when the words are the words), and
    the record keeps every artifact's hash."""
    from prax import parsers
    from prax.parsers import queue

    con = client.app.state.con
    doc_id = store.ingest_text(con, "Plain words. " * 40, title="old")["doc_id"]
    # as if read by revision 1 of the plain extractor (the current one is later)
    store.set_text_source(con, doc_id, "plain/1")
    assert parsers.behind("plain/1") is not None
    assert queue.stale(con) == [doc_id]
    assert client.get("/work/parse").json()["items"] == []  # captures only
    work._leases.clear()
    items = client.get("/work/parse", params={"scope": "all"}).json()["items"]
    assert [i["doc_id"] for i in items] == [doc_id]
    assert "extractor" not in items[0]
    work._leases.clear()
    out = worker.run_once(
        _door(client), steps=("parse",), scope="all", log_=lambda t: None
    )
    assert "same" in out["parse"] or "upgraded" in out["parse"]
    meta = store.get_meta(con, doc_id)
    assert meta["text_source"] == parsers.by_name("plain").stamp
    assert queue.stale(con) == []
    # the health panel lists what a nightly pass would still have to do;
    # a repair moves nothing here, since no annotation covers the revision
    store.set_text_source(con, doc_id, "plain/1")
    found = client.get("/heal", params={"check": "stale-parses"}).json()
    ailment = found["ailments"][0]
    assert ailment["count"] == 1 and ailment["examples"][0]["covered"] is None
    assert client.post("/heal", json={"checks": ["stale-parses"]}).json()[
        "stale-parses"
    ] == {"found": 1, "repaired": 0, "left alone": 1}
    # an annotation that is what a revision added moves the stamp itself
    pdf = b"%PDF-1.4 fake"  # figure-refs covers pymupdf4llm r2, the current one
    page = inbox.ingest_upload(con, pdf, filename="p.pdf", mime="application/pdf")
    queue.apply_parse(con, page.doc_id, stamp="pymupdf4llm/1.28.2", text="Prose. " * 60)
    assert queue.stale(con) == [doc_id, page.doc_id]
    refs = "Prose. " * 60 + "\n\n![A plot](figure:" + "ab" * 32 + ")\n"
    queue.apply_parse(
        con, page.doc_id, stamp="figure-refs/1", text=refs, keep_source=True
    )
    assert store.get_meta(con, page.doc_id)["text_source"] == "pymupdf4llm/1.28.2-r2"
    assert queue.stale(con) == [doc_id]
    # ...and where it did so before stamps moved, the history says so and
    # the repair moves the stamp instead of reading the document again
    store.set_text_source(con, page.doc_id, "pymupdf4llm/1.28.2")
    assert queue.covered_by_history(store.get_meta(con, page.doc_id)) == (
        "pymupdf4llm/1.28.2-r2"
    )
    assert client.post("/heal", json={"checks": ["stale-parses"]}).json()[
        "stale-parses"
    ] == {"found": 2, "repaired": 1, "left alone": 1}
    meta = store.get_meta(con, page.doc_id)
    assert meta["text_source"] == "pymupdf4llm/1.28.2-r2"
    assert meta["parse_history"][-1]["outcome"] == "stamped"
    assert queue.stale(con) == [doc_id]
    # a text that did change keeps the earlier artifact addressable
    other = store.ingest_text(con, "First words. " * 40, title="changed")["doc_id"]
    queue.apply_parse(
        con, other, stamp="plain/1-r3", text="Second words. " * 40, force=True
    )
    hist = store.get_meta(con, other)["parse_history"]
    assert hist[-1]["outcome"] == "upgraded" and len(hist[-1]["text_hash"]) == 64
    old_text = store._read_archive(hist[-1]["text_hash"])
    assert old_text.decode("utf-8").startswith("Second words.")


def _blank_pdf() -> bytes:
    fitz = pytest.importorskip("pymupdf")
    doc = fitz.open()
    doc.new_page()
    return doc.tobytes()


def test_a_capture_nothing_could_read_is_tried_once_and_then_left_alone(
    client: TestClient,
) -> None:
    """A scan without a text layer: the first extractor refuses it, the
    fallback finds nothing. The worker reports both attempts, so the door
    sees the chain was run, stops handing the document out (it used to
    come back every cycle, and ten of them filled every batch) and the
    inbox and the health panel say what happened."""
    from prax.parsers import queue

    con = client.app.state.con
    scan = inbox.ingest_upload(con, _blank_pdf(), filename="scan.pdf")
    items = client.get("/work/parse").json()["items"]
    assert [i["doc_id"] for i in items] == [scan.doc_id]
    work._leases.clear()
    out = worker.run_once(_door(client), steps=("parse",), log_=lambda t: None)
    assert "empty" in out["parse"]
    hist = store.get_meta(con, scan.doc_id)["parse_history"]
    assert [h["extractor"].split("/")[0] for h in hist] == ["pymupdf4llm", "pymupdf"]
    assert "error" in hist[0] and hist[1]["outcome"] == "empty"
    assert queue.seen(store.get_meta(con, scan.doc_id), hist[0]["extractor"])
    work._leases.clear()
    assert client.get("/work/parse").json()["items"] == []
    # the inbox says so, and a reading asked for on its page goes out
    row = next(r for r in inbox.recent(con) if r["doc_id"] == scan.doc_id)
    assert row["indexed"] is False and row["tried"] == "empty"
    store.request_reading(con, scan.doc_id, "vision-pages", by="human")
    work._leases.clear()
    items = client.get("/work/parse").json()["items"]
    assert [i["extractor"] for i in items] == ["vision-pages"]
    store.cancel_reading(con, scan.doc_id)
    found = client.get("/heal", params={"check": "unreadable-documents"}).json()
    ailment = found["ailments"][0]
    assert ailment["count"] == 1 and not ailment["repairable"]
    assert ailment["examples"][0]["id"] == scan.doc_id


def test_a_figures_request_may_ask_for_every_image(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The figures reading takes a mode like vision-pages does: the
    captioned figures (the default) or every image the text references;
    the worker runs the extractor with that setting for the one call, and
    a mode an extractor does not take is refused."""
    from prax import models
    from prax.parsers import figures

    con = client.app.state.con
    html = b"<html><body><p>Prose.</p></body></html>"
    page = inbox.ingest_upload(con, html, filename="p.html", mime="text/html")
    text = "# A page\n\nProse.\n\n![A plot](figure:" + "ab" * 32 + ")\n"
    store.index_text(con, page.doc_id, text * 5, text_source="trafilatura/2.2.0-r3")
    r = client.post(
        f"/doc/{page.doc_id}/reading", json={"extractor": "figures", "mode": "scans"}
    )
    assert r.status_code == 400 and "mode" in r.json()["detail"]
    r = client.post(
        f"/doc/{page.doc_id}/reading", json={"extractor": "trafilatura", "mode": "all"}
    )
    assert r.status_code == 400 and "takes no mode" in r.json()["detail"]
    r = client.post(
        f"/doc/{page.doc_id}/reading", json={"extractor": "figures", "mode": "all"}
    )
    assert r.status_code == 200
    item = client.get("/work/parse").json()["items"][0]
    assert item["extractor"] == "figures" and item["mode"] == "all"
    assert item["previous"].startswith("# A page")  # the text the readings go into
    work._leases.clear()
    # the worker: what the extractor sees as its setting during the call
    seen: list[str | None] = []
    spec = models.ModelSpec(
        name="server-vl", kind="openai", base_url="http://127.0.0.1:1/v1", model="vl"
    )
    monkeypatch.setattr(models, "resolve", lambda s: spec if s == "vision" else None)

    def fake_describe(data: bytes, previous: str) -> str:
        seen.append(config.setting("parse.figures", "PRAX_FIGURES"))
        return previous

    monkeypatch.setattr(figures, "describe", fake_describe)
    worker.run_once(_door(client), steps=("parse",), log_=lambda t: None)
    assert seen == ["all"] and "PRAX_FIGURES" not in os.environ
    reading = store.get_meta(con, page.doc_id)["reading"]
    assert reading["state"] == "done" and reading["error"] is None


def test_the_promote_step_reads_flagged_documents_and_spends_only_when_told(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The expensive pass as a work step: the door hands out the flagged
    documents the promote model has not read; the worker refuses the
    step while the model is paid and --spend was not given, and does it
    otherwise; the stamp says the promote model read it."""
    from prax import models

    con = client.app.state.con
    doc_id = client.post(
        "/ingest",
        json={"text": "a paper on wave digital filters " * 40, "title": "P"},
    ).json()["doc_id"]
    assert client.get("/work/promote").json()["items"] == []  # nothing flagged
    store.promote(con, doc_id, by="test", reason="a test")
    monkeypatch.setenv("PRAX_PROMOTE", "stub")
    items = client.get("/work/promote").json()["items"]
    assert [i["doc_id"] for i in items] == [doc_id] and "header" in items[0]
    work._leases.clear()
    # a paid promote model and no --spend: refused before anything is fetched
    paid = models.ModelSpec(name="sonnet", kind="claude", model="claude-sonnet-5")
    real = models.resolve
    monkeypatch.setattr(
        models, "resolve", lambda s: paid if s == "promote" else real(s)
    )
    out = worker.run_once(_door(client), steps=("promote",), log_=lambda t: None)
    assert out["promote"].startswith("skipped") and "--spend" in out["promote"]
    assert client.get("/work/promote").json()["items"], "still waiting, not leased"
    work._leases.clear()
    # the stub is free: the step runs, with or without --spend
    monkeypatch.setattr(models, "resolve", real)
    out = worker.run_once(
        _door(client), steps=("promote",), spend=True, log_=lambda t: None
    )
    assert out["promote"].startswith("1 documents")
    stamp = store.get_meta(con, doc_id)["extraction"]
    assert stamp["extractor"] == "stub" and stamp["run"].startswith("promote-")
    assert store.promoted_documents(con, producer="stub")[0]["done"] is True
    assert client.get("/work/promote").json()["items"] == []
    assert client.get("/promote").json()["promoted"][0]["done"] is True


def test_readings_asked_for_a_selection_at_once(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A named extractor over a selection — every scan nothing could read,
    every PDF still stamped by an old extractor, a list of ids — is one
    request that places a reading on each; the worker drains them like
    any other. What the extractor does not read is skipped and counted;
    a dry run only counts."""
    con = client.app.state.con
    scan = inbox.ingest_upload(con, _blank_pdf(), filename="scan.pdf")
    work._leases.clear()
    worker.run_once(
        _door(client), steps=("parse",), log_=lambda t: None
    )  # tried, empty
    html = b"<html><body>x</body></html>"
    page = inbox.ingest_upload(con, html, filename="p.html", mime="text/html")
    store.index_text(con, page.doc_id, "Prose. " * 60, text_source="trafilatura/2.2.0")
    paper = store.register(con, b"%PDF-1.4 fake", mime="application/pdf", title="paper")
    store.index_text(
        con, paper["doc_id"], "Words. " * 60, text_source="pymupdf4llm/1.28.2"
    )
    assert store.unreadable_documents(con) == [scan.doc_id]
    # the unreadable ones, OCR: the page is not among them, the scan is
    dry = client.post(
        "/readings/bulk",
        json={"extractor": "pymupdf4llm-ocr", "unreadable": True, "dry_run": True},
    ).json()
    # a dry run counts what it would ask for, and asks for nothing
    assert dry == {"selected": 1, "requested": 1, "skipped": 0, "dry_run": True}
    assert not store.pending_readings(con, scan.doc_id)
    done = client.post(
        "/readings/bulk", json={"extractor": "pymupdf4llm-ocr", "unreadable": True}
    ).json()
    assert done["requested"] == 1
    assert pending_one(con, scan.doc_id)["extractor"] == "pymupdf4llm-ocr"
    # by stamp prefix, with a mode; a document the extractor cannot read is skipped
    r = client.post(
        "/readings/bulk",
        json={
            "extractor": "figures",
            "mode": "all",
            "ids": [page.doc_id, paper["doc_id"], scan.doc_id],
            "text_source": "pymupdf4llm/",
        },
    ).json()
    assert (
        r["selected"] == 1 and r["requested"] == 1
    )  # only the paper matches the prefix
    assert pending_one(con, paper["doc_id"])["mode"] == "all"
    r = client.post(
        "/readings/bulk",
        json={"extractor": "trafilatura", "ids": [page.doc_id, paper["doc_id"]]},
    ).json()
    assert r == {"selected": 2, "requested": 1, "skipped": 1, "dry_run": False}
    # an unknown extractor is refused; the requests are what the worker sees
    assert (
        client.post(
            "/readings/bulk", json={"extractor": "nope", "unreadable": True}
        ).status_code
        == 400
    )
    waiting = {r["doc_id"] for r in client.get("/readings").json()["requested"]}
    assert waiting == {scan.doc_id, paper["doc_id"], page.doc_id}
    # the health panel offers the two readings for the unreadable ones
    found = client.get("/heal", params={"check": "unreadable-documents"}).json()
    offers = found["ailments"][0]["offers"]
    assert [o["extractor"] for o in offers] == ["pymupdf4llm-ocr", "vision-pages"]


def test_the_typing_step_puts_untyped_review_items_to_the_model_through_the_door(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model typing pass as a work step: the door hands out batches of
    untyped review items with their documents' titles and domains, the
    worker asks the typing model, the door applies the answers — an edge
    for a fit, dropped for 'none', open for a misfit. A paid model is
    refused; no model, nothing handed out."""
    from prax import models

    con = client.app.state.con
    doc = client.post(
        "/ingest",
        json={"text": "a paper at a symposium " * 30, "title": "Cuckoo Hashing"},
    ).json()["doc_id"]
    for dst, rel in (
        ("European Symposium on Algorithms", "published_in"),
        ("nothing", "about"),
        ("a claim", "cites"),
    ):
        store.queue_review(
            con,
            src="Cuckoo Hashing",
            src_type=None,
            rel=rel,
            dst=dst,
            dst_type=None,
            source_doc=doc,
            reason="untyped",
            evidence="…",
        )
    assert store.count_review(con) == 3
    # no typing model: nothing to hand out, the worker says nothing
    monkeypatch.setattr(models, "resolve", lambda s: None)
    assert client.get("/work/typing").json()["items"] == []
    out = worker.run_once(_door(client), steps=("typing",), log_=lambda t: None)
    assert "typing" not in out
    # a paid model: refused before anything is fetched
    paid = models.ModelSpec(name="sonnet", kind="claude", model="claude-sonnet-5")
    monkeypatch.setattr(models, "resolve", lambda s: paid if s == "typing" else None)
    out = worker.run_once(_door(client), steps=("typing",), log_=lambda t: None)
    assert out["typing"].startswith("skipped") and "paid" in out["typing"]
    # a local server: one batch of three, answered
    local = models.ModelSpec(
        name="server", kind="openai", base_url="http://127.0.0.1:1/v1", model="m"
    )
    monkeypatch.setattr(models, "resolve", lambda s: local if s == "typing" else None)
    items = client.get("/work/typing").json()["items"]
    assert len(items) == 1 and len(items[0]["items"]) == 3
    assert items[0]["docs"][str(doc)][0] == "Cuckoo Hashing"
    work._leases.clear()
    prompts: list[str] = []

    class FakeRuntime:
        name = "m"

        def chat(self, system, user, **kw):
            prompts.append(user)
            return "1: paper, venue\n2: paper, none\n3: venue, author\n", {
                "input_tokens": 5
            }

    monkeypatch.setattr(models, "runtime", lambda s: FakeRuntime())
    out = worker.run_once(_door(client), steps=("typing",), log_=lambda t: None)
    assert "1 requests" in out["typing"] and "linked 1" in out["typing"]
    assert "misfit 1" in out["typing"]
    assert (
        "European Symposium" in prompts[0] and "Document: Cuckoo Hashing" in prompts[0]
    )
    # the misfit (a venue cites an author) stays open, typed as the model
    # said: the rules' and a later ontology's business, not asked again
    left = store.list_review(con, limit=10)
    assert [(it["src_type"], it["dst_type"]) for it in left] == [("venue", "author")]
    edges = store.traverse(con, "European Symposium on Algorithms", hops=1)
    assert (
        edges
        and edges[0]["producer"] == "typing:m@127.0.0.1:1"  # the runtime's name
        and edges[0]["confidence"] == "INFERRED"
    )
    assert client.get("/work/typing").json()["items"] == []  # nothing untyped left


def test_a_reading_whose_server_is_loading_waits_instead_of_failing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model server answers 503 for a minute or three after a start (or
    marker's server is not up): the reading is not the document's fault,
    so the worker posts nothing, the lease runs out and the request is
    handed out again; the outcome the person sees is still 'requested'."""
    from prax import models, parsers

    con = client.app.state.con
    doc = store.ingest_text(
        con, "# Maths\n\nSee\n\n$$E = mc^2 \\quad (1)$$\n\nwhich holds. " * 3, title="M"
    )["doc_id"]
    r = client.post(f"/doc/{doc}/reading", json={"extractor": "formulas"})
    assert r.status_code == 200
    spec = models.ModelSpec(
        name="srv", kind="openai", base_url="http://127.0.0.1:1/v1", model="q"
    )
    monkeypatch.setattr(models, "resolve", lambda s: spec if s == "formulas" else None)

    class Loading:
        name = "q@127.0.0.1:1"

        def chat(self, system, user, **kw):
            raise models.ServerNotReady("HTTP 503: Loading model")

    monkeypatch.setattr(models, "runtime", lambda s: Loading())
    said: list[str] = []
    out = worker.run_once(_door(client), steps=("parse",), log_=said.append)
    assert out.get("parse", "0 parsed").startswith("0 parsed")
    assert any("not yet" in line and "Loading model" in line for line in said)
    reading = pending_one(con, doc)
    assert reading["state"] == "requested"  # still waiting, no error recorded
    assert "parse_history" not in store.get_meta(con, doc)
    # and deferred: leased well past a batch, so the next hand-outs hold
    # other work — the follow-ups of the first papers marker read filled
    # every batch of ten with "not yet" and starved the 228 requests behind
    # — and only the reading waits, not the document: its other readings
    # go on (a deferred marker reading held two vision-pages readings of
    # its document back for two days)
    from prax.steps import leases

    assert ("parse", doc) not in work._leases
    assert leases.reading_deferred("formulas", doc, time.monotonic() + 500)
    store.request_reading(con, doc, "marker")  # a second reading, set up directly
    again = client.get("/work/parse").json()["items"]
    assert [(i["doc_id"], i["extractor"]) for i in again] == [(doc, "marker")]
    # a text document is not marker's type, so use a fake PDF-typed one
    pdf = store.register(con, b"%PDF-1.4 fake", mime="application/pdf", title="p")[
        "doc_id"
    ]
    store.index_text(con, pdf, "old text " * 40, text_source="pymupdf4llm/1")
    assert (
        client.post(f"/doc/{pdf}/reading", json={"extractor": "marker"}).status_code
        == 200
    )
    handed = client.get("/work/parse").json()["items"]
    assert [i["doc_id"] for i in handed] == [pdf]  # the deferred one waits
    # once the lease runs out it goes out again; marker's absent server is the same
    work._leases.clear()
    monkeypatch.setenv("PRAX_MARKER_URL", "http://127.0.0.1:9")
    said.clear()
    worker.run_once(_door(client), steps=("parse",), log_=said.append)
    assert any("marker's server" in line and "not yet" in line for line in said)
    assert pending_one(con, pdf)["state"] == "requested"
    assert isinstance(parsers.NotYet("x"), parsers.ExtractionError)


def test_the_hand_out_sees_the_whole_reading_queue_oldest_first(
    client: TestClient,
) -> None:
    """The status view lists the newest fifty requests; the hand-out used
    the same list, so sixty older marker requests behind ten newer
    follow-ups were never handed out once those ten were leased. The
    hand-out reads the whole queue, oldest first."""
    con = client.app.state.con
    older = []
    for i in range(60):
        pdf = store.register(
            con, b"%PDF-1.4 " + str(i).encode(), mime="application/pdf", title=f"p{i}"
        )["doc_id"]
        store.index_text(con, pdf, f"old text {i} " * 40, text_source="pymupdf4llm/1")
        assert (
            client.post(f"/doc/{pdf}/reading", json={"extractor": "marker"}).status_code
            == 200
        )
        older.append(pdf)
    newer = []
    for i in range(10):
        maths = f"# M{i}\n\n$$x_{i} = 1 \\quad (1)$$\n\ntext " * 3
        doc = store.ingest_text(con, maths)["doc_id"]
        assert (
            client.post(
                f"/doc/{doc}/reading", json={"extractor": "formulas"}
            ).status_code
            == 200
        )
        newer.append(doc)
    # the newest ten are leased (say deferred: their server is down)
    work._lease("parse", newer, "w", seconds=work.DEFER_SECONDS)
    handed = [i["doc_id"] for i in client.get("/work/parse").json()["items"]]
    assert handed == older[:10]  # oldest first, none of the leased ones
    handed = [i["doc_id"] for i in client.get("/work/parse").json()["items"]]
    assert handed == older[10:20]
    # the status view keeps its newest-first window
    listed = client.get("/readings").json()["requested"]
    assert len(listed) == 50 and set(newer) <= {r["doc_id"] for r in listed}


def test_a_capture_is_not_starved_by_a_queue_of_readings(
    client: TestClient,
) -> None:
    """3,625 figure readings were asked for at once (2026-10-03): with the
    readings first and the captures in what was left, every batch was
    full of readings and a page sent from the browser would have waited
    ten days. Waiting captures keep up to half of each batch."""
    con = client.app.state.con
    for i in range(30):
        pdf = store.register(
            con, b"%PDF-1.4 r" + str(i).encode(), mime="application/pdf", title=f"r{i}"
        )["doc_id"]
        store.index_text(con, pdf, f"old text {i} " * 40, text_source="pymupdf4llm/1")
        client.post(f"/doc/{pdf}/reading", json={"extractor": "marker"})
    capture = store.register(
        con,
        b"%PDF-1.4 a capture",
        mime="application/pdf",
        title="sent from the browser",
        meta={"source": "capture"},
    )["doc_id"]
    items = client.get("/work/parse").json()["items"]
    handed = [i["doc_id"] for i in items]
    assert capture in handed
    assert len(handed) > 1 and handed.count(capture) == 1  # readings still go out
    work._leases.clear()
    # a capture no parser takes keeps no room: the readings fill the batch
    con.execute(
        "UPDATE documents SET meta = json_set(meta, '$.retired', 1) WHERE id = ?",
        (capture,),
    )
    con.commit()
    store.register(
        con,
        b"no parser reads this",
        mime="application/x-nothing",
        title="unreadable",
        meta={"source": "capture"},
    )
    full = client.get("/work/parse").json()["items"]
    assert len(full) == len(handed) and all(i["extractor"] == "marker" for i in full)


def test_an_extraction_whose_server_is_down_is_not_a_failure_of_the_document(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass that ran while llama-server was paused recorded 'connection
    refused' as the document's extraction error, which kept it out of the
    selection under this ontology. The worker posts nothing for a server
    that is not ready; and the errors already recorded that way are
    forgotten by the extraction-failed repair — the others kept."""
    from prax import models
    from prax.graph import extraction

    con = client.app.state.con
    a = client.post(
        "/ingest",
        json={"text": "reverb design by feedback delay networks " * 30, "title": "A"},
    ).json()["doc_id"]

    class Down(extraction.StubExtractor):
        def extract(self, doc):  # type: ignore[override]
            raise models.ServerNotReady("http://127.0.0.1:1/v1: not answering")

    monkeypatch.setattr(extraction, "current", lambda step="extract": Down())
    said: list[str] = []
    out = worker.run_once(
        _door(client), steps=("extract",), scope="all", log_=said.append
    )
    assert any("not yet" in line for line in said)
    assert "extraction_error" not in store.get_meta(con, a)
    assert "extraction" not in store.get_meta(con, a)
    assert out.get("extract", "").startswith("0 ") or "extract" not in out
    assert work._leases[("extract", a)][1] > time.monotonic() + work.DEFER_SECONDS - 60
    # what an earlier pass wrote is the ailment's business
    extraction.note_failure(con, a, "URLError: actively refused it", extractor="x")
    b = client.post(
        "/ingest", json={"text": "a second paper " * 60, "title": "B"}
    ).json()["doc_id"]
    extraction.note_failure(
        con, b, "prompt of 40,000 tokens exceeds the slot", extractor="x"
    )
    ailment = next(x for x in store.AILMENTS if x.name == "extraction-failed")
    found = ailment.find(con)
    assert {f["id"] for f in found} == {a, b}
    assert ailment.repair is not None and ailment.repair(con, found) == 1
    assert "extraction_error" not in store.get_meta(con, a)
    assert store.get_meta(con, b)["extraction_error"]["error"].startswith("prompt")


def test_who_runs_says_why_a_queue_sits_still(
    con: store.sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Why a flagged document sits at "pending" with nothing broken: no
    worker asks for the promote step unless the run names it, and its
    model costs money. The door says both, and the command that moves
    it. A watched step only waits for a worker to turn up."""
    for var in ("PRAX_PROMOTE", "PRAX_PROMOTE_MODEL", "PRAX_CONFIG"):
        monkeypatch.delenv(var, raising=False)
    models.reset()
    work._asked.clear()
    it = work.who_runs(con, "promote")
    assert it["model"] == "claude-sonnet-5" and it["paid"] is True
    assert it["watched"] is False and it["asked"] is None
    assert "unless the run names it" in it["why"] and "costs money" in it["why"]
    assert it["how"] == "prax work --steps promote --spend"
    parse = work.who_runs(con, "parse")
    assert parse["watched"] is True and parse["paid"] is False
    assert parse["why"] == "no worker has asked this door for parse work"
    work.hand_out(con, "parse", limit=1)
    after = work.who_runs(con, "parse")
    assert after["asked"] and after["why"] == ""
    assert work.asked_at("parse") == after["asked"]


def test_the_steps_are_named_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """One list of steps for the door, the worker and the command line."""
    from prax_cli.main import build_parser

    assert work.STEPS is steps.STEPS and worker.STEPS is steps.STEPS
    assert set(steps.WATCHED_STEPS) < set(steps.STEPS)
    assert steps.NAMED_ONLY == ("promote", "typing", "videos")
    a = build_parser().parse_args(["work"])
    assert tuple(a.steps.split(",")) == steps.WATCHED_STEPS
    assert all(hasattr(a, f"no_{s}") for s in steps.STEPS)


def test_no_reading_spends_without_being_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every reading that runs a step's model is refused while the model
    costs money and --spend was not given — by the step it runs, never by
    what the reading is called. The guard used to key on the name, so
    `figures` and `formulas` walked past it and read 30 figures with
    claude-sonnet-5 on 2026-09-23.
    """
    from prax import models

    monkeypatch.setenv("PRAX_VISION", "claude-sonnet-5")
    monkeypatch.setenv("PRAX_FORMULAS", "claude-sonnet-5")
    models.reset()
    for name in ("vision", "vision-pages", "figures", "formulas"):
        exts, refused = step_parse._requested({"extractor": name, "mime": "image/png"})
        assert exts == [], f"{name} ran a paid model unasked"
        assert refused and "(paid)" in refused and "--spend" in refused
    # with --spend the same request goes through
    exts, refused = step_parse._requested(
        {"extractor": "figures", "mime": "application/pdf"}, spend=True
    )
    assert refused is None and exts
    # and a local model needs no asking at all
    monkeypatch.setenv("PRAX_VISION", "none")
    models.reset()
    exts, refused = step_parse._requested({"extractor": "figures", "mime": "image/png"})
    assert refused is None or "(paid)" not in refused


def test_every_reading_that_runs_a_model_is_named(monkeypatch) -> None:
    """A reading missing from READING_STEPS is a reading nothing guards,
    which is how this got out. The readings that run a step's model are
    the vision ones, the formulas and the polish."""
    from prax import steps as steps_mod
    from prax import store

    assert set(steps_mod.READING_STEPS) <= set(store.READINGS)
    assert set(steps_mod.READING_STEPS) == {
        "vision",
        "vision-pages",
        "figures",
        "formulas",
        "polish",
    }


def test_a_figures_request_with_nothing_to_read_is_dropped(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Half the live queue (1,818 of 3,477 on 2026-09-23) asked the
    vision model to read documents whose every figure it had read
    already: a fetch, a parse and a round trip each, all coming back
    "same". The door drops such a request instead of handing it out.
    """
    from prax import models, store

    con = client.app.state.con
    monkeypatch.setenv("PRAX_VISION", "claude-sonnet-5")
    models.reset()
    who = models.resolve("vision").runtime_name
    html = b"<html><body><p>Prose.</p></body></html>"
    page = inbox.ingest_upload(con, html, filename="p.html", mime="text/html")
    ref = "ab" * 32
    store.index_text(
        con,
        page.doc_id,
        "# A page\n\nProse about it.\n\n![A plot](figure:" + ref + ")\n",
        text_source="trafilatura/2.2.0-r3",
    )
    assert store.figures_to_read(con, page.doc_id, model=who) == 1

    # the reading is handed out while the figure is unread
    client.post(f"/doc/{page.doc_id}/reading", json={"extractor": "figures"})
    assert [it["doc_id"] for it in client.get("/work/parse").json()["items"]] == [
        page.doc_id
    ]
    work._leases.clear()

    # once that model has read it, the same request has nothing to do
    chunk = next(
        c for c in store.list_chunks(con, page.doc_id) if c["kind"] == "figure"
    )
    data = dict(chunk["data"] or {})
    data["readings"] = [{"model": who, "text": "a plot of two lines"}]
    con.execute(
        "UPDATE chunks SET data = ? WHERE id = ?",
        (json.dumps(data), chunk["chunk_id"]),
    )
    con.commit()
    assert store.figures_to_read(con, page.doc_id, model=who) == 0
    client.post(f"/doc/{page.doc_id}/reading", json={"extractor": "figures"})
    assert client.get("/work/parse").json()["items"] == []
    # and the request is gone, not left waiting for ever
    assert store.reading_requests(con) == []

    # "every image" is a different question: an uncaptioned figure is
    # left alone by the captioned pass and read by this one
    data["caption"] = "Figure on page 3"
    data["readings"] = []
    con.execute(
        "UPDATE chunks SET data = ? WHERE id = ?",
        (json.dumps(data), chunk["chunk_id"]),
    )
    con.commit()
    assert store.figures_to_read(con, page.doc_id, model=who) == 0
    assert store.figures_to_read(con, page.doc_id, model=who, every=True) == 1

    # and a caption with no picture behind it is nothing to read at all:
    # a PDF whose images no extractor could pull out leaves those, and
    # 55,607 of the live store's 108,781 figure chunks were counted as a
    # backlog because of it (2026-09-24)
    con.execute(
        "UPDATE chunks SET data = ? WHERE id = ?",
        (json.dumps({"caption": "Figure 1: the signal path"}), chunk["chunk_id"]),
    )
    con.commit()
    assert store.figures_to_read(con, page.doc_id, model=who) == 0
    assert store.figures_to_read(con, page.doc_id, model=who, every=True) == 0


def test_a_document_waits_for_several_readings(con: store.sqlite3.Connection) -> None:
    """A reading queues beside the others instead of replacing them.

    Until migration 21 the request was one field on the document, so a
    figures request wiped the formulas the door had queued behind a
    marker read, and a bulk re-read wiped every pending reading it
    touched. The plan carried it from 2026-09-20 as "worth a queue some
    day"; the crop pass, which every PDF wants alongside its other
    readings, made it due.
    """
    doc = store.ingest_text(con, "a paper about reverb " * 40, title="P")["doc_id"]
    store.request_reading(con, doc, "vision-pages", mode="scans", by="door")
    store.request_reading(con, doc, "formulas", by="human")
    store.request_reading(con, doc, "vision-pages", mode="scans")  # again: nothing new
    waiting = store.pending_readings(con, doc)
    assert [r["extractor"] for r in waiting] == ["vision-pages", "formulas"]
    assert waiting[0]["by"] == "door"  # the first asking stands
    assert store.count_reading_requests(con) == 2

    # the hand-out serves them oldest first, one document at a time
    first = work.hand_out(con, "parse", limit=10, scope="all")["items"]
    assert [it["extractor"] for it in first] == ["vision-pages"]
    work._leases.clear()

    # except that a reading running no model goes ahead of one that does,
    # however long the queue: it costs seconds and it makes the pictures
    # the expensive readings then read
    other = store.register(con, b"%PDF-1.4 x", mime="application/pdf")["doc_id"]
    store.index_text(
        con,
        other,
        "# A paper\n\nProse.\n\nFigure 1: A plot of two lines.\n",
        text_source="pymupdf4llm/1.28.2-r2",
    )
    store.request_reading(con, other, "figure-crops")
    out = work.hand_out(con, "parse", limit=1, scope="all")["items"]
    assert [it["doc_id"] for it in out] == [other]
    work._leases.clear()

    # finishing one leaves the other waiting, and the document remembers
    # the one that finished
    store.finish_reading(
        con,
        doc,
        outcome="upgraded",
        stamp="vision-pages/1+local",
        extractor="vision-pages",
    )
    assert [r["extractor"] for r in store.pending_readings(con, doc)] == ["formulas"]
    last = store.get_meta(con, doc)["reading"]
    assert last["extractor"] == "vision-pages" and last["state"] == "done"

    # and one can be withdrawn by name
    assert store.cancel_reading(con, doc, extractor="formulas") is True
    assert store.pending_readings(con, doc) == []
    assert store.cancel_reading(con, doc, extractor="formulas") is False


def test_the_door_asks_for_the_crops_of_a_pdf_itself(
    con: store.sqlite3.Connection,
) -> None:
    """A caption with no picture behind it is a figure drawn in vector
    paths. Rendering it runs no model, so the door asks for it after any
    PDF parse, beside whatever else is waiting."""
    from prax.capture import pipeline

    doc = store.register(con, b"%PDF-1.4 fake", mime="application/pdf")["doc_id"]
    store.index_text(
        con,
        doc,
        "# A paper\n\nProse about it.\n\nFigure 1: A plot of two lines.\n",
        text_source="pymupdf4llm/1.28.2-r2",
    )
    store.request_reading(con, doc, "formulas", by="human")
    assert (
        pipeline.follow_ups(con, doc, stamp="pymupdf4llm/1.28.2-r2", action="upgraded")
        == "figure-crops"
    )
    # queued beside the formulas, not over it
    assert [r["extractor"] for r in store.pending_readings(con, doc)] == [
        "formulas",
        "figure-crops",
    ]
    # and not twice
    pipeline.follow_ups(con, doc, stamp="pymupdf4llm/1.28.2-r2", action="upgraded")
    assert len(store.pending_readings(con, doc)) == 2
    # a document whose captions all have pictures is left alone
    other = store.register(con, b"%PDF-1.4 other", mime="application/pdf")["doc_id"]
    store.index_text(
        con,
        other,
        "# Another\n\n![Figure 1: A plot.](figure:" + "ab" * 32 + ")\n",
        text_source="pymupdf4llm/1.28.2-r2",
    )
    assert (
        pipeline.follow_ups(
            con, other, stamp="pymupdf4llm/1.28.2-r2", action="upgraded"
        )
        != "figure-crops"
    )


def test_a_worker_stops_when_every_pass_fails_the_same_way(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker started before a change to prax.yaml or to the code fails
    identically for ever: 519 passes in three hours on 2026-09-24, doing
    no work and growing by 350 MB an hour. Exiting is the repair — the
    supervisor starts one that has read the current configuration."""
    calls = {"n": 0}

    def always_fails(*a: object, **k: object) -> None:
        calls["n"] += 1
        raise RuntimeError("unknown step 'sections'")

    monkeypatch.setattr(worker, "run_once", always_fails)
    monkeypatch.setattr(worker.time, "sleep", lambda _s: None)

    class Stub:
        name = "test"

        def post_json(self, path: str, body: dict) -> dict:
            return {"job": 1}

        def get_json(self, path: str, params: dict | None = None) -> dict:
            return {}

    with pytest.raises(SystemExit) as caught:
        worker.watch(Stub(), steps=("parse",), interval=0)
    assert caught.value.code == 1
    assert calls["n"] == worker.GIVE_UP_AFTER


def test_a_worker_outlives_a_pass_that_fails_differently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass that fails a different way each time is having trouble, not
    stuck: only one kind repeated says the worker itself is the problem."""
    calls = {"n": 0}
    troubles = [
        RuntimeError("connection reset"),
        ValueError("a bad row"),
        OSError("disk hiccup"),
        RuntimeError("the model said nothing"),
    ]

    def flaky(*a: object, **k: object) -> None:
        calls["n"] += 1
        if calls["n"] > worker.GIVE_UP_AFTER * 2:
            raise KeyboardInterrupt
        raise troubles[calls["n"] % len(troubles)]

    monkeypatch.setattr(worker, "run_once", flaky)
    monkeypatch.setattr(worker.time, "sleep", lambda _s: None)

    class Stub:
        name = "test"

        def post_json(self, path: str, body: dict) -> dict:
            return {"job": 1}

        def get_json(self, path: str, params: dict | None = None) -> dict:
            return {}

    with pytest.raises(KeyboardInterrupt):
        worker.watch(Stub(), steps=("parse",), interval=0)
    assert calls["n"] > worker.GIVE_UP_AFTER  # it kept going


def test_the_give_up_counter_sees_a_kind_not_a_string() -> None:
    """Three documents a worker cannot read fail with messages differing
    only in a token count. The first version of the rule wanted them
    byte-identical and so never fired: 71 failures, no give-up
    (2026-09-25)."""
    a = RuntimeError("HTTP 400: request (23834 tokens) exceeds 16384")
    b = RuntimeError("HTTP 400: request (26255 tokens) exceeds 16384")
    assert worker._kind_of_trouble(a) == worker._kind_of_trouble(b)

    other = RuntimeError("the door is not reachable")
    assert worker._kind_of_trouble(a) != worker._kind_of_trouble(other)
    assert worker._kind_of_trouble(ValueError("x")) != worker._kind_of_trouble(
        RuntimeError("x")
    )


def test_who_runs_carries_what_the_model_says(monkeypatch: pytest.MonkeyPatch) -> None:
    """The resource differs by kind, so each model answers for itself and
    `who_runs` is the one question (2026-09-25)."""
    monkeypatch.setattr(
        work.models,
        "ready",
        lambda spec, **k: {
            "model": "x",
            "ok": False,
            "why": "the server is not answering",
            "how": "prax up --start llama-server",
            "warn": "",
        },
    )
    got = work.who_runs(None, "extract")
    assert got["why"] == "the server is not answering"
    assert got["how"] == "prax up --start llama-server"


def test_who_runs_warns_when_a_step_would_run_badly(
    con: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model that refuses is visible; one that quietly runs at a
    thirtieth of the speed is not, which cost most of 2026-09-25."""
    monkeypatch.setattr(
        work.models,
        "ready",
        lambda spec, **k: {
            "model": "x",
            "ok": True,
            "why": "",
            "how": "",
            "warn": "every slot is busy: this will queue rather than refuse",
        },
    )
    got = work.who_runs(con, "extract")
    assert "queue rather than refuse" in got["warn"]
    assert got["why"] != "the server is not answering"  # still ran the rest


# ------------------------------------------ the embed hand-out, Stage D


_NOTES = itertools.count()


def _chunks_for(client: TestClient, n: int) -> list[int]:
    """``n`` documents of one chunk each; their chunk ids, highest first."""
    con = client.app.state.con
    for _ in range(n):
        i = next(_NOTES)  # the same text twice is one document
        client.post(
            "/ingest", json={"text": f"note {i} about filters", "title": f"N{i}"}
        )
    return [r[0] for r in con.execute("SELECT id FROM chunks ORDER BY id DESC")]


def _embed(client: TestClient, chunk_ids: list[int], model: str) -> None:
    client.post(
        "/work/embed",
        json={
            "model": model,
            "chunks": [[c, "text", [0.1] * store.VEC_DIM] for c in chunk_ids],
            "fields": [],
        },
    )


def test_the_hand_out_walks_on_from_where_it_was(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It asks below the lowest id it handed out, not from the top again:
    the finished chunks above are never walked twice in one pass."""
    emb = embeddings.current()
    assert emb is not None
    ids = _chunks_for(client, 12)
    asked: list[dict[str, Any]] = []
    real = store.pending_embeddings

    def spy(con: Any, model: str, **kw: Any) -> list[dict[str, Any]]:
        asked.append(kw)
        return real(con, model, **kw)

    monkeypatch.setattr(store, "pending_embeddings", spy)
    first = client.get("/work/embed", params={"limit": 4}).json()["chunks"]
    assert [c["chunk_id"] for c in first] == ids[:4]
    _embed(client, [c["chunk_id"] for c in first], emb.name)
    asked.clear()
    second = client.get("/work/embed", params={"limit": 4}).json()["chunks"]
    assert [c["chunk_id"] for c in second] == ids[4:8]
    assert any(kw.get("below") == ids[3] for kw in asked)


def test_a_new_chunk_is_handed_out_before_the_walk_goes_on(
    client: TestClient,
) -> None:
    emb = embeddings.current()
    assert emb is not None
    ids = _chunks_for(client, 12)
    first = client.get("/work/embed", params={"limit": 4}).json()["chunks"]
    _embed(client, [c["chunk_id"] for c in first], emb.name)
    newest = _chunks_for(client, 1)[0]
    assert newest > ids[0]
    got = [
        c["chunk_id"]
        for c in client.get("/work/embed", params={"limit": 4}).json()["chunks"]
    ]
    assert got[0] == newest and got[1:] == ids[4:7]


def test_what_a_lease_let_go_is_found_when_the_walk_reaches_the_bottom(
    client: TestClient,
) -> None:
    """A chunk handed out and never answered sits above the walk; the
    look back at the bottom finds it, and nothing is left behind."""
    con = client.app.state.con
    emb = embeddings.current()
    assert emb is not None
    _chunks_for(client, 9)
    dropped = client.get("/work/embed", params={"limit": 3}).json()["chunks"]
    work._leases.clear()  # the worker died; the lease ran out
    for _ in range(6):
        batch = client.get("/work/embed", params={"limit": 3}).json()["chunks"]
        if not batch:
            break
        _embed(client, [c["chunk_id"] for c in batch], emb.name)
    assert store.count_pending_embeddings(con, emb.name) == 0
    assert dropped


def test_the_delta_is_written_on_a_timer_and_when_the_queue_drains(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    emb = embeddings.current()
    assert emb is not None
    saved: list[str] = []
    monkeypatch.setattr(store, "save_vectors", lambda model: saved.append(model))
    monkeypatch.setenv("PRAX_VECTOR_SAVE", "3600")
    _chunks_for(client, 4)
    batch = client.get("/work/embed", params={"limit": 2}).json()["chunks"]
    _embed(client, [c["chunk_id"] for c in batch], emb.name)
    assert saved == []  # not after every batch any more
    rest = client.get("/work/embed", params={"limit": 10}).json()["chunks"]
    _embed(client, [c["chunk_id"] for c in rest], emb.name)
    assert client.get("/work/embed", params={"limit": 10}).json()["chunks"] == []
    assert saved == [emb.name]  # the queue drained: written now
    monkeypatch.setenv("PRAX_VECTOR_SAVE", "0")
    _chunks_for(client, 1)
    batch = client.get("/work/embed", params={"limit": 2}).json()["chunks"]
    _embed(client, [c["chunk_id"] for c in batch], emb.name)
    assert saved == [emb.name, emb.name]  # the timer


def test_vectors_a_killed_door_had_not_written_are_embedded_again(
    client: TestClient,
) -> None:
    """``prax up`` ends the door by terminating it, so nothing is written
    at the end: the rows since the last write are asked about at start."""
    con = client.app.state.con
    emb = embeddings.current()
    assert emb is not None
    ids = _chunks_for(client, 3)
    _embed(client, ids[:1], emb.name)
    store.save_vectors(emb.name)
    _embed(client, ids[1:], emb.name)  # taken in, never written
    assert store.count_pending_embeddings(con, emb.name) == 0
    # the door is killed: the delta in memory goes with it
    path = store._delta_path(store._index_path(emb.name))
    store._indexes.pop((str(path), True)).close()
    got = store.reconcile_unsaved(con, emb.name)
    assert got["forgotten"] == 2
    left = {r["chunk_id"] for r in store.pending_embeddings(con, emb.name)}
    assert left == set(ids[1:])


def test_work_deferred_for_a_missing_server_is_demand_for_its_role(
    con: Any, monkeypatch: pytest.MonkeyPatch, data_dir: Path
) -> None:
    """A worker's "not yet" (the server was not there) counts as work
    waiting for the role serving that step's model, which is what brings
    an idle server back (``prax up``'s ``idle_minutes``)."""
    (data_dir / "prax.yaml").write_text(
        "models:\n"
        "  big: {kind: openai, base_url: 'http://127.0.0.1:8085/v1', model: q}\n"
        "steps:\n  extract: {model: big}\n  titles: {model: none}\n"
        "run:\n  llama-server: {model: big}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(work, "_wanted", {})
    assert work.role_of_step("extract") == "llama-server"
    assert work.role_of_step("titles") is None
    work.want("extract", [11, 12])
    work.want("titles", [13])  # no server of prax up's: no demand
    assert work.demand(con)["roles"]["llama-server"] == 2
    monkeypatch.setattr(work, "DEFER_SECONDS", -1.0)  # long ago
    work.want("extract", [14])
    work._wanted.pop(("extract", 11))
    work._wanted.pop(("extract", 12))
    assert work.wanted_roles() == {}


def test_a_worker_whose_model_is_down_leaves_its_step_as_the_key(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker skips a step whose model cannot answer and leaves the
    step's name with the door (``want``). When the step has work it is
    demand for the role serving that model, and ``prax up`` starts the
    idled server again. Before, the extraction backlog never reached the
    demand, and the nightly pass found the server stopped as quiet and
    extracted nothing (2026-11-24). Nothing stays leased."""
    monkeypatch.setattr(work, "_wanted", {})
    monkeypatch.setattr(
        work, "role_of_step", lambda s: "llama-server" if s == "extract" else None
    )
    asked = {"want": "true", "scope": "all"}

    def waiting() -> int:
        return int(client.get("/work/demand").json()["roles"].get("llama-server", 0))

    got = client.get("/work/extract", params=asked).json()
    assert got["items"] == [] and got["wanted"] is False and waiting() == 0
    a = client.post(
        "/ingest",
        json={"text": "reverb design by feedback delay networks " * 30, "title": "A"},
    ).json()["doc_id"]
    got = client.get("/work/extract", params=asked).json()
    assert got["items"] == [] and got["wanted"] is True and waiting() == 1
    assert work.leased("extract") == set()
    batch = client.get("/work/extract", params={"scope": "all"}).json()
    assert [i["doc_id"] for i in batch["items"]] == [a]


def test_a_step_on_the_served_address_wakes_the_server_by_another_name(
    con: Any, data_dir: Path
) -> None:
    """During stage AK the steps named the 35B's entry while ``run:``
    served the 27B's on the same address: an ask's demand matched no role
    and an idled server never came back (2026-10-03)."""
    (data_dir / "prax.yaml").write_text(
        "models:\n"
        "  old: {kind: openai, base_url: 'http://127.0.0.1:8085/v1', model: a}\n"
        "  new: {kind: openai, base_url: 'http://127.0.0.1:8085/v1/', model: b}\n"
        "  far: {kind: openai, base_url: 'http://127.0.0.1:9000/v1', model: c}\n"
        "steps:\n  ask: {model: old}\n  titles: {model: far}\n"
        "run:\n  llama-server: {model: new}\n",
        encoding="utf-8",
    )
    assert work.role_of_step("ask") == "llama-server"
    assert work.role_of_step("titles") is None


def test_do_it_now_stands_until_its_work_is_done(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``POST /work/now`` fast-forwards what waits for a role: the demand
    groups it by role and action, names the role under ``now`` until
    nothing of it waits, and says whether an ask holds the card (stage
    AI). Unknown roles and actions are refused."""
    monkeypatch.setattr(work, "_now", {})
    monkeypatch.setattr(work, "_asks", {})
    pdf = client.post(
        "/ingest/file",
        files={"file": ("scan.pdf", b"%PDF-1.4 fake", "application/pdf")},
    ).json()
    client.post(f"/doc/{pdf['doc_id']}/reading", json={"extractor": "marker"})
    demand = client.get("/work/demand").json()
    assert demand["groups"] == [
        {
            "role": "marker",
            "action": "marker",
            "waiting": 1,
            "rate": None,
            "hours_left": None,
            "oldest": demand["groups"][0]["oldest"],
            "asked_by": "human",
            "now": False,
        }
    ]
    assert demand["groups"][0]["oldest"].endswith("Z")
    assert demand["now"] == {} and demand["ask_holds"] is False
    assert client.post("/work/now", json={"role": "nobody"}).status_code == 400
    wrong = {"role": "marker", "action": "vision"}  # not marker's
    assert client.post("/work/now", json=wrong).status_code == 400
    work.defer_reading("marker", pdf["doc_id"])
    r = client.post("/work/now", json={"role": "marker", "action": "marker"}).json()
    assert r["released"] == 1 and r["after_ask"] is False
    demand = client.get("/work/demand").json()
    assert demand["now"] == {"marker": "marker"} and demand["groups"][0]["now"]
    # the plan: a person asked, so marker goes next; no supervisor here, so
    # the swap's cost is a guess
    planned = client.get("/work/plan").json()
    assert planned["order"] == ["marker"]
    (row,) = planned["groups"]
    assert row["decision"] == "next" and row["swap_guessed"]
    # what prax up asks: the demand with the plan, one request
    assert client.get("/work/demand?plan=true").json()["plan"]["order"] == ["marker"]
    assert "plan" not in client.get("/work/demand").json()
    with work.asking():
        assert work.ask_holds()
    assert work.ask_holds()  # the last few minutes still hold it
    # the reading done: the request is forgotten
    con = store.connect()
    try:
        store.cancel_reading(con, pdf["doc_id"], extractor="marker")
    finally:
        con.close()
    assert client.get("/work/demand").json()["now"] == {}


def test_status_tells_not_yet_from_never_from_no_worker(client: TestClient) -> None:
    """``GET /work/status``: each document's state on its way to being
    read, and whether a worker is about (the first client's feedback,
    2026-10-03: no text and nothing pending told it nothing)."""
    from prax import parsers

    con = client.app.state.con
    pdf = client.post(
        "/ingest/file",
        files={"file": ("scan.pdf", b"%PDF-1.4 fake", "application/pdf")},
    ).json()["doc_id"]
    text = client.post("/ingest", json={"text": "read " * 30, "title": "T"}).json()

    def ask() -> dict[str, Any]:
        got: dict[str, Any] = client.get(
            "/work/status", params={"ids": f"{pdf},{text['doc_id']},999999"}
        ).json()
        return got

    got = ask()
    rows = {r["doc_id"]: r for r in got["documents"]}
    assert rows[pdf]["state"] == "queued" and rows[pdf]["place"] >= 1
    assert rows[text["doc_id"]]["state"] == "indexed"
    assert rows[999999]["state"] == "unknown"
    assert got["worker"]["alive"] is False  # nobody has asked for work
    # a worker takes it
    work._lease("parse", [pdf], "w", seconds=60)
    first = ask()
    assert first["documents"][0]["state"] == "processing"
    assert first["worker"]["alive"] is True  # it holds a lease
    work.release_lease("parse", [pdf])
    # a reading asked for, its server down
    client.post(f"/doc/{pdf}/reading", json={"extractor": "marker"})
    work.defer_reading("marker", pdf)
    row = ask()["documents"][0]
    assert row["state"] == "reading" and row["waits_for"] == ["marker"]
    assert row["server_down"] == "marker"
    store.cancel_reading(con, pdf)
    # the readers ran and found nothing: a scan wants a reading
    stamp = parsers.candidates("application/pdf")[0].stamp
    meta = store.get_meta(con, pdf)
    meta["parse_history"] = [{"extractor": stamp, "outcome": "empty", "at": "x"}]
    store.set_meta(con, pdf, meta)
    row = ask()["documents"][0]
    assert row["state"] == "nothing found" and "OCR" in row["why"]
    assert row["last_attempt"]["outcome"] == "empty"
    # a worker that asked lately is about, with nothing in hand
    work._leases.clear()
    client.get("/work/titles")
    assert ask()["worker"]["alive"] is True
    assert client.get("/work/status", params={"ids": "a,b"}).status_code == 400


def test_which_step_may_spend_is_said_in_one_place() -> None:
    """Structure review 2026-11-07, finding 21: five steps decided and
    worded a paid refusal each their own way."""
    from prax import models, steps
    from prax.steps.base import paid_refusal

    paid = models.ModelSpec(name="opus", kind="claude", model="o", paid_=True)
    free = models.ModelSpec(name="local", kind="openai", model="q", paid_=False)
    may = {name for name in steps.STEPS if steps.get(name).spend_allowed}
    assert {"promote", "adjudicate"} <= may and "extract" not in may
    assert paid_refusal("extract", paid, True) == (
        "skipped: the extract step is opus (paid)"
    )
    assert paid_refusal("promote", paid, True, spend_allowed=True) is None
    assert paid_refusal("promote", paid, False, spend_allowed=True) == (
        "skipped: the promote step is opus (paid); --spend runs it"
    )
    assert paid_refusal("extract", free) is None and paid_refusal("x", None) is None


def test_a_bad_setting_defers_the_parse_and_fails_no_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ConfigError inside a parse (a switch read in an extractor's stamp
    or while it reads) was that document's error, and the queue counts an
    error as an attempt: every document the batch touched was never read
    by that extractor again, even after prax.yaml was fixed (the quality
    review of 2026-11-11, finding 37). It is the host's, not the
    document's: the document and the rest of the batch are deferred."""

    class Broken:
        name = "html"
        annotates = False

        @property
        def stamp(self) -> str:
            raise config.ConfigError("parse.comments: 'keep' is not on or off")

        def __call__(self, data: bytes, **kw: Any) -> str:
            return "never"

    class FakeDoor:
        def get_bytes(self, ref: str) -> bytes:
            return b"<html></html>"

    monkeypatch.setattr(
        step_parse, "_requested", lambda it, spend=False: ([Broken()], None)
    )
    lines: list[str] = []
    items = [
        {"doc_id": 1, "original": "a", "mime": "text/html"},
        {"doc_id": 2, "original": "b", "mime": "text/html"},
    ]
    out = step_parse.do_parse(FakeDoor(), items, log_=lines.append)  # type: ignore[arg-type]
    assert out == [{"doc_id": 1, "defer": True}, {"doc_id": 2, "defer": True}]
    assert any("parse.comments" in line for line in lines)


def test_an_ask_of_a_chosen_model_is_demand_for_and_held_by_its_role(
    con: Any, monkeypatch: pytest.MonkeyPatch, data_dir: Path
) -> None:
    """An ask of a model a person chose (not the ask step's) wants the role
    serving that model, as an ask, and holds the card for it while it
    answers (2026-11-30: an ask on the 27B failed while Strata held the
    card, and Strata's asks counted for the 27B)."""
    (data_dir / "prax.yaml").write_text(
        "models:\n"
        "  big: {kind: openai, base_url: 'http://127.0.0.1:8085/v1', model: q}\n"
        "  other: {kind: openai, base_url: 'http://127.0.0.1:8086/v1', model: r}\n"
        "steps:\n  ask: {model: big}\n"
        "run:\n  llama-server: {model: big}\n  llama-server-b: {model: other}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(work, "_wanted", {})
    monkeypatch.setattr(work, "_asks", {})
    assert work.role_of_step("ask@other") == "llama-server-b"
    work.want("ask@other")
    assert work.wanted_steps() == {("llama-server-b", "ask"): 1}
    assert work.ask_role() == "llama-server"  # no ask holds: the step's
    with work.asking("other"):
        assert work.ask_holds() and work.ask_role() == "llama-server-b"
    assert work.ask_role() == "llama-server-b"  # held a while after


def test_two_asks_of_two_models_each_hold_the_card_for_their_own_server(
    con: Any, monkeypatch: pytest.MonkeyPatch, data_dir: Path
) -> None:
    """Review of 2026-12-05, H3: one record kept the role of the last ask,
    so a second ask of another model took the first's claim, and prax up
    could give its server's card away while it still answered. Each role
    is held by its own asks now, and the plan and prax up read them all."""
    (data_dir / "prax.yaml").write_text(
        "models:\n"
        "  big: {kind: openai, base_url: 'http://127.0.0.1:8085/v1', model: q}\n"
        "  other: {kind: openai, base_url: 'http://127.0.0.1:8086/v1', model: r}\n"
        "steps:\n  ask: {model: big}\n"
        "run:\n  llama-server: {model: big}\n  llama-server-b: {model: other}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(work, "_asks", {})
    monkeypatch.setattr(work, "_wanted", {})
    with work.asking():
        with work.asking("other"):
            assert work.ask_roles() == ["llama-server", "llama-server-b"]
        assert work.ask_role() == "llama-server"  # the one still answering
    assert work.ask_roles() == ["llama-server", "llama-server-b"]  # both held
    assert work.asking_roles() == ["llama-server", "llama-server-b"]
    monkeypatch.setattr(work, "ASK_HOLD_SECONDS", 0.0)
    assert not work.ask_holds() and work.ask_roles() == []
    from prax.host import plan

    got = plan.plan(
        {
            "groups": [],
            "ask_holds": True,
            "ask_role": "llama-server-b",
            "ask_roles": ["llama-server", "llama-server-b"],
        },
        {},
    )
    assert got["ask_roles"] == ["llama-server", "llama-server-b"]
