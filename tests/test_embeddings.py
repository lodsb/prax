"""Vector layer: the usearch index file, embedding bookkeeping, hybrid search.

Uses the deterministic hash embedder (``PRAX_EMBED=hash``) so nothing is
downloaded; the real ONNX model runs only with ``PRAX_TEST_EMBED=1``.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import numpy as np
import pytest

from prax import store
from prax.ml import embeddings, sessions

needs_usearch = pytest.mark.skipif(
    not store.vectors_available(), reason="usearch not installed"
)


@pytest.fixture(autouse=True)
def hash_embedder(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PRAX_EMBED", "hash")
    embeddings._build.cache_clear()
    store._indexes.clear()
    yield
    for idx in list(store._indexes.values()):
        idx.close()
    store._indexes.clear()
    embeddings._build.cache_clear()


DOCS = {
    "reverb": "Feedback delay networks build artificial reverberation from delays.",
    "pitch": "Monophonic pitch tracking with an extended Kalman filter estimator.",
    "table": (
        "Table 2: filter cutoff\n\n| filter | cutoff |\n|---|---|\n| lowpass | 20 kHz |"
    ),
}


def _load(con: sqlite3.Connection) -> dict[str, int]:
    return {k: store.ingest_text(con, v, title=k)["doc_id"] for k, v in DOCS.items()}


def _embed_all(con: sqlite3.Connection) -> int:
    emb = embeddings.current()
    rows = store.pending_embeddings(con, emb.name)
    vectors = emb.embed([r["text"] for r in rows])
    n = store.store_embeddings(
        con,
        [(r["chunk_id"], r["kind"], v) for r, v in zip(rows, vectors, strict=True)],
        emb.name,
    )
    store.save_vectors(emb.name)
    fields = store.pending_document_embeddings(con, emb.name)
    if fields:
        store.store_document_embeddings(
            con,
            [
                (r["doc_id"], v)
                for r, v in zip(
                    fields, emb.embed([r["text"] for r in fields]), strict=True
                )
            ],
            emb.name,
        )
        store.save_document_vectors(emb.name)
    return n


# --------------------------------------------------------------- embedder


def test_hash_embedder_is_deterministic_and_normalized() -> None:
    emb = embeddings.HashEmbedder()
    a, b = emb.embed(["reverb delay network", "reverb delay network"])
    assert np.allclose(a, b) and abs(float(np.linalg.norm(a)) - 1.0) < 1e-5
    far = emb.embed_query("unrelated words entirely")
    assert float(a @ far) < float(a @ emb.embed_query("reverb network"))
    assert emb.embed([]).shape == (0, 384)


def test_current_respects_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRAX_EMBED", "0")
    embeddings._build.cache_clear()
    assert embeddings.current() is None
    monkeypatch.setenv("PRAX_EMBED", "nope")
    embeddings._build.cache_clear()
    with pytest.raises(ValueError, match="unknown embedding model"):
        embeddings.current()
    monkeypatch.setenv("PRAX_EMBED", "bge-small-en-v1.5")
    embeddings._build.cache_clear()
    emb = embeddings.current()
    assert isinstance(emb, embeddings.OnnxEmbedder) and emb.dim == 384


# ------------------------------------------------------------------ index


@needs_usearch
def test_index_file_and_bookkeeping(con: sqlite3.Connection, data_dir: Path) -> None:
    assert store.schema_version(con) >= 3
    _load(con)
    pending = store.pending_embeddings(con, "hash-test")
    assert len(pending) == 3 and {p["kind"] for p in pending} == {"text", "table"}
    assert store.count_pending_embeddings(con, "hash-test") == 3
    assert _embed_all(con) == 3
    assert store.pending_embeddings(con, "hash-test") == []
    assert len(store.pending_embeddings(con, "other-model")) == 3  # model mismatch
    path = data_dir / "vectors-hash-test.usearch"
    assert path.exists() and not path.with_suffix(".usearch.tmp").exists()
    status = store.vec_status(con)
    assert status["available"] and status["rows"] == 3
    assert status["models"] == {"hash-test": 3} and status["embedder"] == "hash-test"
    assert status["index"]["count"] == 3 and status["index"]["dim"] == 384


@needs_usearch
def test_vector_and_hybrid_search(con: sqlite3.Connection) -> None:
    ids = _load(con)
    _embed_all(con)
    vec = store.search(con, "kalman pitch estimator", mode="vec")
    assert vec[0]["doc_id"] == ids["pitch"] and "kind" in vec[0]
    hybrid = store.search(con, "kalman pitch estimator")
    assert hybrid[0]["doc_id"] == ids["pitch"]
    assert hybrid[0]["fts_rank"] == 1 and hybrid[0]["vec_rank"] == 1
    # first on every list: fts, the rare-terms list ("kalman" and "pitch" are
    # rare in a corpus this small, "estimator" matches nothing), vec, field,
    # document vec
    assert hybrid[0]["fts_rare_rank"] == 1
    assert hybrid[0]["score"] == pytest.approx(
        (1 + store.RARE_TERMS_WEIGHT + 1 + store.FIELD_WEIGHT + 1) / (store.RRF_K + 1)
    )
    assert "[pitch]" in hybrid[0]["snippet"].lower()  # FTS snippet wins
    fts = store.search(con, "kalman pitch estimator", mode="fts")
    assert fts[0]["doc_id"] == ids["pitch"] and "fts_rank" not in fts[0]
    # kind filter is applied after the KNN over a wider candidate set
    tables = store.search(con, "cutoff lowpass", kind="table", mode="vec")
    assert tables and all(h["kind"] == "table" for h in tables)
    with pytest.raises(ValueError):
        store.search(con, "x", mode="sideways")


@needs_usearch
def test_similar_documents_by_centroid(con: sqlite3.Connection) -> None:
    ids = _load(con)
    _embed_all(con)
    twin = store.ingest_text(con, DOCS["pitch"] + " Again.", title="pitch twin")[
        "doc_id"
    ]
    _embed_all(con)
    similar = store.similar_documents(con, ids["pitch"], limit=3)
    assert similar[0]["doc_id"] == twin and similar[0]["score"] >= 1 / (store.RRF_K + 1)
    assert all(d["doc_id"] != ids["pitch"] for d in similar)
    assert store.document_context(con, ids["pitch"])["similar"][0]["doc_id"] == twin
    assert store.similar_documents(con, 999) == []


def test_document_field_follows_text_and_meta(con: sqlite3.Connection) -> None:
    doc = store.ingest_text(
        con,
        "Sidechain notes. " * 5,
        title="1176sch.gif",
        meta={"creators": [{"name": "Ada"}], "zotero": {"kind": "note"}},
    )["doc_id"]
    field = store.document_field(con, doc)
    assert field.startswith("1176sch.gif\ntext note\nby Ada")
    row = con.execute(
        "SELECT field FROM documents_fts WHERE rowid = ?", (doc,)
    ).fetchone()
    assert row[0] == field
    _embed_all(con)
    assert store.count_pending_document_embeddings(con, "hash-test") == 0
    # unchanged metadata keeps the vector; a new summary drops it and rewrites
    meta = store.get_meta(con, doc)
    store.set_meta(con, doc, meta)
    assert store.count_pending_document_embeddings(con, "hash-test") == 0
    meta["summary"] = "A schematic of the UREI 1176 compressor."
    store.set_meta(con, doc, meta)
    assert store.count_pending_document_embeddings(con, "hash-test") == 1
    assert "schematic of the UREI 1176" in store.document_field(con, doc)
    assert store.document_field(con, 999) is None
    assert store.refresh_document_fields(con) == 0  # nothing changed since
    assert store.vec_status(con)["documents"] == {}  # the row was dropped


def test_document_field_says_its_genres(con: sqlite3.Connection) -> None:
    """The genre words a person or the labeller gave go beside "PDF
    document", the sure ones only, and no level (stage AA)."""
    doc = store.ingest_text(
        con,
        "LM317 adjustable regulator. " * 5,
        title="LM317",
        meta={
            "genres": [
                {"genre": "instructional", "p": 0.99},
                {"genre": "datasheet", "p": 0.97},
                {"genre": "manual", "p": 0.2},
                {"genre": "qa", "p": 0.8},
            ]
        },
    )["doc_id"]
    field = store.document_field(con, doc) or ""
    assert field.splitlines()[1] == "text datasheet question and answer"
    assert "instructional" not in field and "manual" not in field


def test_document_field_ranks_identity_first(con: sqlite3.Connection) -> None:
    ids = _load(con)
    sch = store.ingest_text(
        con,
        "Schematic notes: the sidechain and the gain cell.",
        title="1176sch.gif",
        meta={"summary": "A schematic of the UREI 1176 compressor."},
    )["doc_id"]
    manual = store.ingest_text(
        con,
        "\n\n".join(
            "The schematic editor opens a schematic; every schematic sheet holds"
            " nets and a schematic frame."
            for _ in range(12)
        ),
        title="CAD manual",
    )["doc_id"]
    _embed_all(con)
    fts = store.search(con, "schematic", mode="fts")
    assert fts[0]["doc_id"] == manual  # chunk scoring rewards repetition
    hybrid = store.search(con, "schematic")
    assert hybrid[0]["doc_id"] == sch and hybrid[0]["field_rank"] == 1
    assert (
        hybrid[0]["chunk_id"] is not None
        and "[schematic]" in hybrid[0]["snippet"].lower()
    )
    assert manual in {h["doc_id"] for h in hybrid}
    assert {k for k in hybrid[0] if k.endswith("_rank")} == {
        "fts_rank",
        "vec_rank",
        "field_rank",
        "dvec_rank",
    }
    # doctype filters at the end; kind filters skip the field lists
    assert store.search(con, "schematic", doctype="image") == []
    texts = store.search(con, "schematic", doctype="text")
    assert texts and all(h["doc_id"] in (sch, manual, *ids.values()) for h in texts)
    with pytest.raises(ValueError):
        store.search(con, "schematic", doctype="pdf-ish")
    tables = store.search(con, "schematic", kind="text")
    assert all(h.get("field_rank") is None for h in tables)


def test_hybrid_fuses_per_document(con: sqlite3.Connection) -> None:
    long = "\n\n".join(
        f"Kalman pitch tracking section {i}. " + "x " * 200 for i in range(6)
    )
    big = store.ingest_text(con, long, title="big")["doc_id"]
    small = store.ingest_text(con, "Kalman pitch tracking, one short note.", title="s")
    _embed_all(con)
    hits = store.search(con, "kalman pitch tracking", limit=10)
    docs = [h["doc_id"] for h in hits]
    assert len(docs) == len(set(docs)) and set(docs) == {big, small["doc_id"]}
    assert all(h["fts_rank"] is not None and h["vec_rank"] is not None for h in hits)
    assert all("[kalman]" in h["snippet"].lower() for h in hits)  # snippets filled
    chunk_hits = store.search(con, "kalman pitch tracking", limit=10, mode="fts")
    assert len(chunk_hits) > len(hits)  # fts mode stays chunk-level


def test_hybrid_degrades_to_fts_without_vectors(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _load(con)
    hits = store.search(con, "reverberation delays")  # no index file yet
    # chunk BM25 fused with field BM25, no vector side
    assert hits[0]["doc_id"] == ids["reverb"] and hits[0]["fts_rank"] == 1
    assert hits[0].get("vec_rank") is None and hits[0].get("dvec_rank") is None
    monkeypatch.setenv("PRAX_EMBED", "0")
    embeddings._build.cache_clear()
    assert store.search(con, "reverberation delays")[0]["doc_id"] == ids["reverb"]
    with pytest.raises(ValueError, match="unavailable"):
        store.search(con, "x", mode="vec")


@needs_usearch
def test_reindex_leaves_stale_keys_that_queries_skip_and_compact_removes(
    con: sqlite3.Connection,
) -> None:
    ids = _load(con)
    _embed_all(con)
    old_chunk = con.execute(
        "SELECT id FROM chunks WHERE doc_id = ?", (ids["reverb"],)
    ).fetchone()[0]
    store.index_text(con, ids["reverb"], "Completely new text about granular clouds.")
    assert con.execute("SELECT count(*) FROM chunk_embeddings").fetchone()[0] == 2
    assert [p["text"] for p in store.pending_embeddings(con, "hash-test")] == [
        "Completely new text about granular clouds."
    ]
    # the stale key is still in the file but never returned
    hits = store.search(con, "feedback delay reverberation", mode="vec")
    assert old_chunk not in {h["chunk_id"] for h in hits}
    rec = store.compact_vectors(con, "hash-test")
    # one slot of three removed, past COMPACT_REBUILD: the graph built anew
    assert {k: rec[k] for k in ("removed_stale", "forgot_missing", "count")} == {
        "removed_stale": 1,
        "forgot_missing": 0,
        "count": 2,
    }
    assert rec["rebuilt"]
    hits = store.search(con, "pitch tracking", mode="vec")  # the new graph answers
    assert hits and old_chunk not in {h["chunk_id"] for h in hits}
    _embed_all(con)
    assert store.vec_status(con)["index"]["count"] == 3
    assert not store.compact_vectors(con, "hash-test", rebuild=False)["rebuilt"]


@needs_usearch
def test_compact_forgets_bookkeeping_without_vectors(con: sqlite3.Connection) -> None:
    """Bookkeeping rows committed after the last save (a crash) are dropped so
    the chunks get embedded again."""
    _load(con)
    emb = embeddings.current()
    rows = store.pending_embeddings(con, emb.name)
    store.store_embeddings(
        con,
        [
            (r["chunk_id"], r["kind"], v)
            for r, v in zip(rows, emb.embed([r["text"] for r in rows]), strict=True)
        ],
        emb.name,
    )
    store.save_vectors(emb.name)
    # a fourth document is embedded and booked, then the process dies before save
    store.ingest_text(con, "Late arrival about granular clouds.", title="late")
    rows = store.pending_embeddings(con, emb.name)
    store.store_embeddings(
        con,
        [(rows[0]["chunk_id"], rows[0]["kind"], emb.embed([rows[0]["text"]])[0])],
        emb.name,
    )
    for idx in list(store._indexes.values()):
        idx.close()
    store._indexes.clear()  # the unsaved in-memory index is gone
    assert store.count_pending_embeddings(con, emb.name) == 0  # booked, no vector
    rec = store.compact_vectors(con, emb.name)
    assert rec["forgot_missing"] == 1 and rec["count"] == 3
    assert store.count_pending_embeddings(con, emb.name) == 1  # embedded again


def test_store_embeddings_without_usearch_raises(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store.vectors, "available", lambda: False)
    with pytest.raises(RuntimeError):
        store.store_embeddings(con, [(1, "text", np.zeros(384))], "m")


@pytest.mark.skipif(
    not os.environ.get("PRAX_TEST_EMBED"), reason="PRAX_TEST_EMBED unset"
)
def test_real_model_embeds_and_ranks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRAX_EMBED", "bge-small-en-v1.5")
    embeddings._build.cache_clear()
    emb = embeddings.current()
    vs = emb.embed(
        ["artificial reverberation with feedback delay networks", "tax invoice"]
    )
    q = emb.embed_query("how to build a reverb")
    assert vs.shape == (2, 384) and float(vs[0] @ q) > float(vs[1] @ q)


def test_a_prefix_is_put_on_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """e5 has a word for a question and one for a passage. A question went
    through ``embed`` and got both, "passage: query: …", from the day the
    model was added until 2026-12-31."""
    emb = embeddings.OnnxEmbedder(embeddings.MODELS["multilingual-e5-small"])
    seen: list[str] = []

    def vectors(texts: list[str]) -> np.ndarray:
        seen.extend(texts)
        return np.zeros((len(texts), emb.dim), dtype=np.float32)

    monkeypatch.setattr(emb, "_vectors", vectors)
    emb.embed_query("wo?")
    emb.embed(["here"])
    assert seen == ["query: wo?", "passage: here"]


def test_the_door_embeds_a_query_on_the_cpu_and_the_worker_batches_where_told(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same model twice: the door's one query at a time on the CPU
    (never behind the card's other work), the worker's batches on the
    providers embeddings.providers names."""
    pytest.importorskip("onnxruntime")
    from prax.ml import embeddings

    for k in ("PRAX_EMBED", "PRAX_EMBED_PROVIDERS", "PRAX_DOOR_EMBED_PROVIDERS"):
        monkeypatch.delenv(k, raising=False)
    embeddings._build.cache_clear()
    door = embeddings.serving()
    worker = embeddings.current()
    assert door is not None and worker is not None
    assert door.name == worker.name and door is not worker
    assert door.providers == ["CPUExecutionProvider"]
    assert worker.providers is None  # decided at load: DirectML when there
    monkeypatch.setenv(
        "PRAX_DOOR_EMBED_PROVIDERS", "DmlExecutionProvider,CPUExecutionProvider"
    )
    assert embeddings.serving().providers == [
        "DmlExecutionProvider",
        "CPUExecutionProvider",
    ]
    # the test embedder is the same either way
    monkeypatch.setenv("PRAX_EMBED", "hash")
    assert embeddings.serving().name == embeddings.current().name == "hash-test"


def test_a_session_that_lost_its_card_is_built_again_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DirectML's session stays broken once the card is reset under it,
    and every embed pass of a worker failed until the worker restarted
    (887A0005, 2026-09-28). One new session, then the run again; any other
    error is the caller's."""

    class Encoding:
        ids = (1, 2)
        attention_mask = (1, 1)

    class Session:
        def __init__(self, fail: str | None) -> None:
            self.fail = fail

        def run(self, _outputs, feed, _options=None):
            if self.fail:
                raise RuntimeError(self.fail)
            return [np.ones((len(feed["input_ids"]), 2, 4), dtype=np.float32)]

    spec = embeddings.MODELS[next(iter(embeddings.MODELS))]
    emb = embeddings.OnnxEmbedder(spec)
    built: list[int] = []

    def resolve(self) -> None:
        built.append(1)
        self._session = Session(None)

    monkeypatch.setattr(embeddings.OnnxEmbedder, "_resolve", resolve)
    lost = "887A0005 The GPU device instance has been suspended."
    emb._session = Session(lost)
    out = emb._run([Encoding()])
    assert out.shape == (1, 4) and built == [1]
    emb._session = Session("some other failure")
    with pytest.raises(RuntimeError, match="some other failure"):
        emb._run([Encoding()])
    assert built == [1]


def test_the_arena_modes() -> None:
    """``<section>.arena``: ``shrink`` (the default) keeps the CPU arena for
    a batch and gives it back after, ``keep`` holds it for good, ``off`` has
    none (measured 2026-09-30: keep held 2.3 GB for the process's life)."""
    ort = pytest.importorskip("onnxruntime")
    from prax.ml import sessions

    assert sessions.ARENA == "shrink"
    on, run = sessions.arena_options(ort, "shrink", "embeddings")
    assert (
        on
        and run.get_run_config_entry("memory.enable_memory_arena_shrinkage") == "cpu:0"
    )
    on, run = sessions.arena_options(ort, "keep", "embeddings")
    assert on
    on, _ = sessions.arena_options(ort, "off", "embeddings")
    assert not on
    with pytest.raises(ValueError, match="rerank.arena"):
        sessions.arena_options(ort, "sometimes", "rerank")


def test_every_onnx_session_is_built_in_one_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Structure review 2026-11-07, finding 51: five sessions were built by
    hand, and the reranker, which runs inside a search request on the board,
    had neither the arena setting nor the threads."""
    import sys
    from types import SimpleNamespace

    from prax.ml import sessions

    built: list[tuple[object, SimpleNamespace, list[str]]] = []

    class Run:
        def __init__(self) -> None:
            self.entries: dict[str, str] = {}

        def add_run_config_entry(self, key: str, value: str) -> None:
            self.entries[key] = value

    def session(model: object, opts: SimpleNamespace, providers: list[str]) -> str:
        built.append((model, opts, providers))
        return "a session"

    fake = SimpleNamespace(
        SessionOptions=lambda: SimpleNamespace(
            log_severity_level=0, intra_op_num_threads=0, enable_cpu_mem_arena=True
        ),
        RunOptions=Run,
        InferenceSession=session,
        get_available_providers=lambda: ["CPUExecutionProvider"],
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    monkeypatch.setenv("PRAX_RERANK_THREADS", "2")
    _, run = sessions.session("model.onnx", "rerank")
    _, opts, providers = built[-1]
    assert providers == ["CPUExecutionProvider"] and opts.intra_op_num_threads == 2
    assert opts.enable_cpu_mem_arena and run.entries == {
        "memory.enable_memory_arena_shrinkage": "cpu:0"
    }
    monkeypatch.setenv("PRAX_RERANK_ARENA", "off")
    sessions.session("model.onnx", "rerank")
    assert not built[-1][1].enable_cpu_mem_arena
    # without a section: the CPU and onnxruntime's own arena (the face models)
    assert sessions.session(b"model") == ("a session", None)
    assert built[-1][2] == ["CPUExecutionProvider"]
    for path in Path(sessions.__file__).parent.glob("*.py"):
        if path.name != "sessions.py":
            assert "InferenceSession(" not in path.read_text(encoding="utf-8"), path


def test_nothing_pending_is_remembered_until_it_is_not(
    con: sqlite3.Connection,
) -> None:
    """``_all_chunks_embedded`` keeps a mark of the store it found fully
    embedded (the highest chunk id and the model's rows) and counts the
    chunks again only when the mark moves: a new chunk, a lost vector."""

    def stamp(ids: list[int]) -> None:
        con.executemany(
            "INSERT INTO chunk_embeddings (chunk_id, model) VALUES (?, 'm')",
            [(i,) for i in ids],
        )
        con.commit()

    first = int(store.ingest_text(con, "A note on reverb.", title="one")["doc_id"])
    ids = [c["chunk_id"] for c in store.list_chunks(con, first)]
    assert [p["chunk_id"] for p in store.pending_embeddings(con, "m")] == ids
    stamp(ids)
    assert store.pending_embeddings(con, "m") == []
    assert store.pending_embeddings(con, "m") == []  # from the mark
    con.execute("DELETE FROM chunk_embeddings WHERE chunk_id = ?", (ids[0],))
    con.commit()
    assert [p["chunk_id"] for p in store.pending_embeddings(con, "m")] == ids[:1]
    stamp(ids[:1])
    second = int(store.ingest_text(con, "A note on delay.", title="two")["doc_id"])
    more = [c["chunk_id"] for c in store.list_chunks(con, second)]
    assert {p["chunk_id"] for p in store.pending_embeddings(con, "m")} == set(more)


@needs_usearch
def test_the_vectors_pass_merges_and_compacts(con: sqlite3.Connection) -> None:
    """``prax maintain vectors``, on request: the deltas merged, nothing
    stale here, so nothing rebuilt."""
    _load(con)
    _embed_all(con)
    assert "vectors" in store.ON_REQUEST and "vectors" not in store.PASSES
    out = store.maintain(con, only=["vectors"])["vectors"]
    assert out["count"] == 3 and out["removed_stale"] == 0 and not out["rebuilt"]


@needs_usearch
def test_a_hit_carries_only_what_its_shape_declares(con: sqlite3.Connection) -> None:
    """``store.SearchHit`` is what every reader is checked against: a key
    a leg or the fusion adds without declaring it there fails here, since
    mypy sees only the shape."""
    _load(con)
    _embed_all(con)
    declared = set(store.SearchHit.__annotations__)
    for mode in ("hybrid", "fts", "vec"):
        hits = store.search(con, "kalman pitch estimator", mode=mode, cite=True)
        assert hits
        for h in hits:
            assert set(h) <= declared, (mode, set(h) - declared)
            assert set(store.brief_hit(h)) <= declared


@needs_usearch
def test_compact_takes_a_retired_documents_vector_out(
    con: sqlite3.Connection,
) -> None:
    # the document index is compacted too: a retired document's vector
    # stayed in its file for good (structure review finding 9)
    ids = _load(con)
    _embed_all(con)
    store.save_document_vectors("hash-test")
    store.retire_document(con, ids["reverb"], reason="test")
    rec = store.compact_vectors(con, "hash-test")
    assert rec["documents"]["removed_stale"] == 1
    assert rec["documents"]["count"] == len(ids) - 1


def test_a_small_domain_fills_a_vector_page(con: sqlite3.Connection) -> None:
    """A vector-only search drops the documents outside the domain after the
    nearest neighbours are drawn, so it draws as deep as the fused search;
    it drew only the page, and a small domain came back short (the safety
    review of 2026-11-11)."""
    for n in range(40):
        doc = store.ingest_text(
            con, f"reverb reverb reverb hall {n} " * 20, title=f"R{n}"
        )
        store.set_domains(con, doc["doc_id"], ["research"])
    kitchen = set()
    for n in range(12):
        doc = store.ingest_text(
            con, f"reverb at party {n} " + "and cake " * 40, title=f"K{n}"
        )
        store.set_domains(con, doc["doc_id"], ["kitchen"])
        kitchen.add(doc["doc_id"])
    _embed_all(con)
    got = store.search(con, "reverb hall", limit=10, domain="kitchen", mode="vec")
    assert len(got) == 10 and {h["doc_id"] for h in got} <= kitchen


def test_the_real_tokenizer_library_cuts_and_pads(tmp_path: Path) -> None:
    """What the embedder, the reranker and the labeller ask of the
    ``tokenizers`` library, on a vocabulary of three words: its 1.0 dropped
    both calls, and no test had run them (CI, 2026-12-28)."""
    tokenizers = pytest.importorskip("tokenizers")
    words = tokenizers.models.WordLevel({"[PAD]": 0, "tape": 1, "loop": 2}, "[PAD]")
    made = tokenizers.Tokenizer(words)
    made.pre_tokenizer = tokenizers.pre_tokenizers.Whitespace()
    made.save(str(tmp_path / "tokenizer.json"))
    tok = sessions.tokenizer(tmp_path / "tokenizer.json", 3)
    long, short = tok.encode_batch(["tape loop tape loop", "loop"])
    assert (long.ids, long.attention_mask) == ([1, 2, 1], [1, 1, 1])
    assert (short.ids, short.attention_mask) == ([2, 0, 0], [1, 0, 0])
