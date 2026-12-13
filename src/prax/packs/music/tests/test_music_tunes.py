"""Tunes by melody (plan item AZ 3): the figures the notation step read are
indexed by their steps' words and found by another figure or a run of
intervals, in any key and at any speed, and only where the viewer may see
them."""

from __future__ import annotations

import hashlib
import random
import sqlite3
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from prax import store
from prax.packs.music import melody, tunes

ADMIN = "admin-secret"
NAMES = ("C", "D", "E", "F", "G", "A", "B")


def _xml(notes: list[tuple[str, int, int]]) -> str:
    """MusicXML of one line: (step, octave, duration in divisions)."""
    body = "".join(
        f"<note><pitch><step>{s}</step><octave>{o}</octave></pitch>"
        f"<duration>{d}</duration></note>"
        for s, o, d in notes
    )
    return (
        '<?xml version="1.0"?><score-partwise><part id="P1"><measure number="1">'
        f"<attributes><divisions>1</divisions></attributes>{body}"
        "</measure></part></score-partwise>"
    )


# a scale's run, the same a fifth up at half speed, and another tune
TUNE = _xml([(s, 4, 1) for s in ("C", "D", "E", "F", "G", "A")])
FIFTH = _xml(
    [("G", 4, 2), ("A", 4, 2), ("B", 4, 2), ("C", 5, 2), ("D", 5, 2), ("E", 5, 2)]
)
OTHER = _xml([(s, 4, 1) for s in ("C", "G", "E", "C", "A", "F")])


def _figure(con: sqlite3.Connection, title: str, caption: str, xml: str | None) -> int:
    """A document with one figure read into ``xml`` (None: a failed
    reading); the figure's chunk id."""
    ref = hashlib.sha256(title.encode()).hexdigest()
    text = (
        f"# {title}\n\nA page about the tune. " * 5
        + f"\n\n![{caption}](figure:{ref})\n"
    )
    doc = int(store.ingest_text(con, text, title=title)["doc_id"])
    (fig,) = [
        c for c in store.list_chunks(con, doc) if (c["data"] or {}).get("ref") == ref
    ]
    _read(con, int(fig["chunk_id"]), ref, xml)
    return int(fig["chunk_id"])


def _read(con: sqlite3.Connection, chunk: int, ref: str, xml: str | None) -> None:
    """The figure's notation mark: read into ``xml``, or failed."""
    mark: dict[str, object] = {"v": 1, "sha": hashlib.sha256(ref.encode()).hexdigest()}
    if xml is None:
        mark["failed"] = "no staff"
    else:
        mark |= {"reader": "homr", "xml": store.archive_blob(xml.encode()), "notes": 6}
    store.set_chunk_marks(
        con,
        [{"chunk_id": chunk, "mark": mark}],
        kind="figure",
        key="notation",
        field="ref",
    )


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("PRAX_TOKEN", ADMIN)
    from prax.api import app

    with TestClient(app) as c:
        yield c


def _library(con: sqlite3.Connection) -> dict[str, int]:
    got = {
        "tune": _figure(con, "Tune book", "Example 1, the tune", TUNE),
        "fifth": _figure(con, "Other book", "The tune a fifth up", FIFTH),
        "other": _figure(con, "Third book", "Another tune", OTHER),
    }
    assert tunes.backfill(con) == {
        "due": 3,
        "indexed": 3,
        "no_line": 0,
        "missing": 0,
        "pruned": 0,
    }
    return got


def test_a_figure_finds_its_tune_in_another_key_and_speed(
    con: sqlite3.Connection,
) -> None:
    figs = _library(con)
    found = tunes.search(con, figure=figs["tune"])
    assert found["steps"] == 5
    first = found["hits"][0]
    assert first["figure"] == figs["fifth"] and first["score"] == 1.0
    assert first["caption"] == "The tune a fifth up"
    assert figs["tune"] not in [h["figure"] for h in found["hits"]]  # not itself
    other = [h for h in found["hits"] if h["figure"] == figs["other"]]
    assert not other or other[0]["score"] < first["score"]


def test_a_run_of_intervals_finds_the_figures_that_hold_it(
    con: sqlite3.Connection,
) -> None:
    figs = _library(con)
    # up a whole tone, a whole tone, a semitone: in quarter tones
    found = tunes.search(con, intervals="4, 4, 2")
    best = [h["figure"] for h in found["hits"] if h["score"] == 1.0]
    assert sorted(best) == sorted([figs["tune"], figs["fifth"]])
    # a jins with a neutral third: the half-flat is an E or an E flat read
    found = tunes.search(con, intervals="4,3,3")
    best = [h["figure"] for h in found["hits"] if h["score"] == 1.0]
    assert sorted(best) == sorted([figs["tune"], figs["fifth"]])
    with pytest.raises(ValueError, match="3 intervals"):
        tunes.search(con, intervals="4,4")
    with pytest.raises(ValueError, match="whole numbers"):
        tunes.search(con, intervals="4,x,2")
    with pytest.raises(ValueError, match="a figure or intervals"):
        tunes.search(con)


def test_the_index_is_kept_by_the_picture_and_filled_once(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    figs = _library(con)
    assert tunes.backfill(con)["due"] == 0  # nothing left to index
    # a reading too short for a melody is looked at once, not at every pass
    short = _figure(con, "Short book", "Two notes", _xml([("C", 4, 1), ("D", 4, 1)]))
    assert tunes.backfill(con) == {
        "due": 1,
        "indexed": 0,
        "no_line": 1,
        "missing": 0,
        "pruned": 0,
    }
    assert tunes.backfill(con)["due"] == 0
    with pytest.raises(ValueError, match="no melody"):
        tunes.search(con, figure=short)
    doc = store.get_chunk(con, figs["tune"])["doc_id"]  # type: ignore[index]
    store.rechunk(con, doc)  # the mark and the melody stay with the ref
    (fig,) = [
        c
        for c in store.list_chunks(con, doc)
        if (c["data"] or {}).get("notation") is not None
    ]
    assert store.melody_of_figure(con, fig["chunk_id"])["steps"]  # type: ignore[index]
    # a change of the words indexes every reading again
    assert tunes.backfill(con)["due"] == 0
    monkeypatch.setattr(melody, "VERSION", "melody-test")
    assert tunes.backfill(con)["indexed"] == 3  # and the short one has none


def test_a_hidden_figure_is_not_found(client: TestClient) -> None:
    con = client.app.state.con
    figs = _library(con)
    admin = {"Authorization": f"Bearer {ADMIN}"}
    doc = store.get_chunk(con, figs["fifth"])["doc_id"]  # type: ignore[index]
    got = client.put(
        f"/doc/{doc}/sensitivity", json={"state": "personal"}, headers=admin
    )
    assert got.status_code == 200
    secret = client.post("/tokens", json={"name": "r"}, headers=admin).json()["secret"]
    me = {"Authorization": f"Bearer {secret}"}
    seen = client.get("/melody", params={"figure": figs["tune"]}, headers=admin).json()
    assert figs["fifth"] in [h["figure"] for h in seen["hits"]]
    seen = client.get("/melody", params={"figure": figs["tune"]}, headers=me).json()
    assert figs["fifth"] not in [h["figure"] for h in seen["hits"]]
    # the hidden figure itself is as if not there
    got = client.get("/melody", params={"figure": figs["fifth"]}, headers=me)
    assert got.status_code == 404
    got = client.get("/melody", params={"intervals": "4,4"}, headers=me)
    assert got.status_code == 400


def test_a_query_is_held_to_its_opening(con: sqlite3.Connection) -> None:
    """A figure asks with its first ``MAX_QUERY`` steps, and a run of
    intervals past ``MAX_TYPED`` is refused: 5,000 took 12 s on a reader's
    route."""
    figs = _library(con)
    run = [("C", 4, 1), ("E", 4, 1)] * (tunes.MAX_QUERY // 2 + 4)
    long = _figure(con, "Long book", "A long line", _xml(run))
    tunes.backfill(con)
    assert tunes.search(con, figure=long)["steps"] == tunes.MAX_QUERY
    assert tunes.search(con, figure=figs["tune"])["steps"] == 5
    many = ",".join(["4"] * (tunes.MAX_TYPED + 1))
    with pytest.raises(ValueError, match="at most"):
        tunes.search(con, intervals=many)


def test_a_query_asks_for_so_many_words() -> None:
    """A run of quarter tones read every way would ask for thousands of
    words; the words as written come first, the other readings fill the
    rest (the review of 2026-12-13). A figure's whole opening fits."""
    pick = random.Random(2).choice
    odd = [(pick([1, 3, 5, 7, -1, -3, -5, -7]), 0) for _ in range(tunes.MAX_QUERY)]
    assert len(melody.query_words(odd, rhythm=False)) > tunes.MAX_WORDS
    got = melody.query_words(odd, rhythm=False, limit=tunes.MAX_WORDS)
    assert len(got) == tunes.MAX_WORDS
    assert {w for w in melody.words(odd) if w[1] == "p"} <= set(got)  # as written
    line = [(4, 0), (-2, 1)] * (tunes.MAX_QUERY // 2)
    assert len(melody.query_words(line)) <= tunes.MAX_WORDS


def test_a_reading_gone_from_its_figure_is_forgotten(
    con: sqlite3.Connection,
) -> None:
    figs = _library(con)
    fig = store.get_chunk(con, figs["other"])
    assert fig is not None
    _read(con, figs["other"], fig["data"]["ref"], None)  # re-read: no staff
    assert tunes.backfill(con)["pruned"] == 1
    assert store.melody_of_figure(con, figs["other"])["steps"] is None  # type: ignore[index]
    assert tunes.backfill(con)["pruned"] == 0


def test_a_hidden_melody_takes_no_place_of_a_seen_one(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The index's best candidate is a hidden figure's, and the one the
    viewer may see is still found with room for one candidate only."""
    con = client.app.state.con
    figs = _library(con)
    # its line is the query alone, so BM25 puts it before the longer ones
    hid = _figure(
        con, "Hidden book", "The run", _xml([(s, 4, 1) for s in ("C", "D", "E", "F")])
    )
    tunes.backfill(con)
    admin = {"Authorization": f"Bearer {ADMIN}"}
    for fig in (hid, figs["tune"]):
        doc = store.get_chunk(con, fig)["doc_id"]  # type: ignore[index]
        got = client.put(
            f"/doc/{doc}/sensitivity", json={"state": "personal"}, headers=admin
        )
        assert got.status_code == 200
    secret = client.post("/tokens", json={"name": "r"}, headers=admin).json()["secret"]
    me = {"Authorization": f"Bearer {secret}"}
    monkeypatch.setattr(tunes, "CANDIDATES", 1)
    q = {"intervals": "4,4,2"}
    seen = client.get("/melody", params=q, headers=admin).json()
    assert [h["figure"] for h in seen["hits"]] == [hid]
    seen = client.get("/melody", params=q, headers=me).json()
    assert [h["figure"] for h in seen["hits"]] == [figs["fifth"]]
