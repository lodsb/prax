"""The pieces a book of notation prints (plan item AZ 3): a title above a
read figure says the maqam its piece is in, ``musical_work in_mode
musical_mode``, sourced to the book with the title line as its quote."""

from __future__ import annotations

import hashlib
import sqlite3

import pytest

from prax import store
from prax.packs.music import pieces
from prax.packs.music.tests.test_music_tunes import TUNE, _read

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


def _chunk(kind: str, text: str, read: bool = False) -> dict[str, object]:
    data = {"notation": {"v": 1, "xml": "ab" * 32}} if read else None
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
    # the transliterated line is the name where the chunk prints one
    assert [(t.maqam, t.name) for t in got] == [("Rast", "Sama'i Rast")]


def _book(con: sqlite3.Connection, title: str, lines: str) -> tuple[int, int]:
    """A document printing ``lines`` above one figure, read; (doc, chunk)."""
    ref = hashlib.sha256(title.encode()).hexdigest()
    text = (
        f"# {title}\n\nA method for the oud. " * 5
        + f"\n\n{lines}\n\n![Picture on page 3](figure:{ref})\n"
    )
    doc = int(store.ingest_text(con, text, title=title)["doc_id"])
    (fig,) = [
        c for c in store.list_chunks(con, doc) if (c["data"] or {}).get("ref") == ref
    ]
    _read(con, int(fig["chunk_id"]), ref, TUNE)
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
