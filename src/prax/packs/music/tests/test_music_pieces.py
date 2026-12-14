"""The pieces a book of notation prints (plan item AZ 3): a title above a
read figure says the maqam its piece is in, ``musical_work in_mode
musical_mode``, sourced to the book with the title line as its quote."""

from __future__ import annotations

import hashlib
import sqlite3

import pytest
from fastapi.testclient import TestClient

from prax import store
from prax.packs.music import pieces, tunes
from prax.packs.music.tests.test_music_tunes import (
    ADMIN,
    FIFTH,
    TUNE,
    _read,
)

NAMES = pieces.Names.of(
    {
        "Rast": ["rast", "راست"],
        "Bayati": ["bayati", "بياتي", "بيات"],
        "Hijaz": ["hijaz", "hidjaz", "حجاز"],
        "Hijaz Kar": ["hijaz kar", "حجاز كار"],
        "Saba": ["saba", "صبا"],
    },
    {
        "mode": ["maqam", "مقام", "نغم"],
        "form": ["sama'i", "mowachaha", "bashraf", "سماعي", "مقدمة"],
    },
)


@pytest.mark.parametrize(
    ("line", "maqam", "name"),
    [
        ("Sama'i Bayati", "Bayati", "Sama'i Bayati"),
        ("سماعی بیاتی", "Bayati", "سماعی بیاتی"),  # Persian letter forms
        ("سكاين بيات قديم", "Bayati", "سكاين بيات قديم"),  # the form misread
        (
            "El Rahag ( Ainaka ) Mowachaha maqam Rast <sup>24</sup>",
            "Rast",
            "El Rahag ( Ainaka ) Mowachaha maqam Rast",
        ),
        ("Bashraf maqam Hijaz Kar | = 80", "Hijaz Kar", "Bashraf maqam Hijaz Kar"),
        ("Hijaz Intro مقدمة موسيقية في مقام الحجاز", "Hijaz", None),
        ("مقدمة موسيقية من نغم الصبا", "Saba", None),
    ],
)
def test_a_title_names_its_maqam(line: str, maqam: str, name: str | None) -> None:
    got = pieces.title_of(line, NAMES)
    assert got is not None and got.maqam == maqam
    assert got.name == (name or line)
    assert got.line == line.strip()


@pytest.mark.parametrize(
    "line",
    [
        "maqam Rast",  # the maqam alone is no piece
        "Rast",
        "Bayati and Rast in a sama'i",  # two maqamat
        "ثم تعزف قطعة من نغم الحسيني ،",  # a sentence
        (  # prose: too long
            "The sama'i is a form, and the most played of them in the Arab"
            " world is in maqam Bayati"
        ),
        "Sama'i Jamil Bashir",  # no maqam
        "Longa Firak - Jamil Bashir",
    ],
)
def test_a_line_that_is_no_title(line: str) -> None:
    assert pieces.title_of(line, NAMES) is None


@pytest.mark.parametrize(
    ("line", "maqam"),
    [
        ("Hicaz Peşrev", "Hijaz"),
        ("Uşşak Saz Semaisi", "Ushshaq"),
        ("Karcığar Saz Semaisi", "Qarjighar"),  # dotless i folded
        ("Hüzzam Peşrev", "Huzam"),
        ("Nihavend Longa", "Nahawand"),
    ],
)
def test_a_turkish_title_puts_the_makam_first(line: str, maqam: str) -> None:
    got = pieces.title_of(line, pieces.names())
    assert got is not None and got.maqam == maqam


def test_a_maqam_spelled_with_gaf_is_found() -> None:
    got = pieces.title_of("سماعي سيگاه", pieces.names())  # kaf written as gaf
    assert got is not None and got.maqam == "Sikah"


@pytest.mark.parametrize(
    "line",
    [
        "Hicaz",  # no form
        "Rast is the first makam",  # no form word
        "Hicaz ve Uşşak peşrevleri",  # two makams
        "Segah taksim in the old style of the city",  # too long to be first
    ],
)
def test_a_line_that_puts_a_makam_first_and_is_no_title(line: str) -> None:
    assert pieces.title_of(line, pieces.names()) is None


def _chunk(kind: str, text: str, read: bool = False) -> dict[str, object]:
    ref = text.rsplit(":", 1)[-1].rstrip(")")
    data = {"ref": ref, "notation": {"v": 1, "xml": "ab" * 32}} if read else None
    return {"kind": kind, "text": text, "data": data}


def test_a_title_counts_only_before_a_read_figure() -> None:
    chunks = [
        _chunk("text", "Contents\n\nSama'i Saba"),  # a contents page
        _chunk("text", "An introduction to the sama'i, at some length."),
        _chunk("text", "Sama'i Rast\n\nJamil Bashir\n\nسماعي راست\n\nجميل بشير"),
        _chunk("text", "12"),  # a page's number between them
        _chunk("figure", "![Picture on page 12](figure:aa)"),  # not read
        _chunk("figure", "![Picture on page 12](figure:bb)", read=True),
        _chunk("text", "سماعي حجاز"),
        _chunk("figure", "![Picture on page 13](figure:cc)"),  # never read
    ]
    got = pieces.titles(chunks, NAMES)
    # the transliterated line is the name where the chunk prints one, and
    # the read figures under it are its own
    assert [(t.maqam, t.name, t.refs) for t in got] == [
        ("Rast", "Sama'i Rast", ("bb",))
    ]


def _book(
    con: sqlite3.Connection, title: str, lines: str, xml: str = TUNE
) -> tuple[int, int]:
    """A document printing ``lines`` above one figure, read into ``xml``;
    (doc, chunk)."""
    ref = hashlib.sha256(title.encode()).hexdigest()
    text = (
        f"# {title}\n\nA method for the oud. " * 5
        + f"\n\n{lines}\n\n![Picture on page 3](figure:{ref})\n"
    )
    doc = int(store.ingest_text(con, text, title=title)["doc_id"])
    (fig,) = [
        c for c in store.list_chunks(con, doc) if (c["data"] or {}).get("ref") == ref
    ]
    _read(con, int(fig["chunk_id"]), ref, xml)
    return doc, int(fig["chunk_id"])


def _in_mode(con: sqlite3.Connection, doc: int) -> list[tuple[str, str, str]]:
    return [
        (e["src"], e["dst"], e["evidence"])
        for e in store.document_edges(con, doc)
        if e["rel"] == "in_mode"
    ]


def test_the_pass_states_the_piece_in_its_maqam(con: sqlite3.Connection) -> None:
    doc, fig = _book(con, "Oud method", "Sama'i Bayati\n\nJamil Bashir")
    other, _ = _book(con, "Not music", "Sama'i Rast")
    store.set_domains(con, doc, ["music"])
    got = pieces.backfill(con)
    assert got["documents"] == 2 and got["not_music"] == 1  # no domain set
    assert got["due"] == 1 and got["added"] == 1
    assert _in_mode(con, doc) == [("Sama'i Bayati", "maqam Bayati", "Sama'i Bayati")]
    assert _in_mode(con, other) == []
    # read once, and again when its figures change
    assert pieces.backfill(con)["due"] == 0
    _read(con, fig, store.get_chunk(con, fig)["data"]["ref"], None)  # type: ignore[index]
    again = pieces.backfill(con)
    assert again["due"] == 1 and again["ended"] == 1  # no read figure any more
    assert _in_mode(con, doc) == []


def test_a_melody_search_keeps_to_a_maqam(client: TestClient) -> None:
    """The same tune, a fifth apart, in a Bayati piece and a Rast one:
    ``maqam`` keeps the search to the figures of the pieces the graph
    holds in it now."""
    con = client.app.state.con
    bayati, fig_b = _book(con, "Bayati book", "Sama'i Bayati\n\nJamil Bashir")
    rast, fig_r = _book(con, "Rast book", "Bashraf maqam Rast", FIFTH)
    for doc in (bayati, rast):
        store.set_domains(con, doc, ["music"])
    assert pieces.backfill(con)["added"] == 2
    tunes.backfill(con)
    meta = store.get_meta(con, bayati)["pieces"]
    ref = store.get_chunk(con, fig_b)["data"]["ref"]  # type: ignore[index]
    assert meta["figures"] == {"Sama'i Bayati": [ref]}

    def found(**q: str) -> list[int]:
        got = tunes.search(con, intervals="4,4,2,4", **q)  # type: ignore[arg-type]
        return sorted(h["figure"] for h in got["hits"])

    assert found() == sorted([fig_b, fig_r])
    assert found(maqam="Bayati") == [fig_b]
    assert found(maqam="maqam بياتي") == [fig_b]  # any spelling, a mode word
    assert found(maqam="rast") == [fig_r]
    assert found(maqam="Saba") == []  # no piece in it
    with pytest.raises(ValueError, match="no maqam"):
        found(maqam="Ionian")
    admin = {"Authorization": f"Bearer {ADMIN}"}
    got = client.get(
        "/melody", params={"intervals": "4,4,2", "maqam": "Rast"}, headers=admin
    )
    assert [h["figure"] for h in got.json()["hits"]] == [fig_r]
    got = client.get(
        "/melody", params={"intervals": "4,4,2", "maqam": "x"}, headers=admin
    )
    assert got.status_code == 400
    # a person corrects the Rast piece to Saba: its figures move with it
    (edge,) = store.edges_into(
        con, "in_mode", "maqam Rast", "musical_mode", producer=pieces.PRODUCER
    )
    assert store.end_edge(con, edge["id"], run="human")
    assert found(maqam="Rast") == []
    store.link(
        con,
        store.Edge(
            "Bashraf maqam Rast",
            "musical_work",
            "in_mode",
            "maqam Saba",
            "musical_mode",
        ),
        source_doc=rast,
        producer="human",
    )
    assert found(maqam="Saba") == [fig_r]
    # a piece renamed keeps its figures
    work = store.entity_answering(con, "Sama'i Bayati", "musical_work")
    assert work is not None
    assert store.rename_entity(con, work, "Sama'i Bayati (Jamil Bashir)") == "renamed"
    assert found(maqam="Bayati") == [fig_b]
