"""The notation step (plan item AZ 2): the figures whose reading names
notation are read by homr and Audiveris, the MusicXML filed in the
archive and the mark kept on the chunk; a figure no reader can read is
kept as failed and not handed out again."""

from __future__ import annotations

import base64
import io
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from prax import config, store, work, worker
from prax.packs.music import notation
from prax.parsers import queue
from prax.steps.base import Pass

XML = """<?xml version="1.0"?><score-partwise><part id="P1"><measure number="1">
<attributes><divisions>1</divisions></attributes>
<note><pitch><step>C</step><octave>4</octave></pitch><duration>1</duration></note>
<note><pitch><step>D</step><octave>4</octave></pitch><duration>1</duration></note>
<note><pitch><step>E</step><octave>4</octave></pitch><duration>2</duration></note>
<note><pitch><step>G</step><octave>4</octave></pitch><duration>2</duration></note>
</measure></part></score-partwise>"""
OTHER = XML.replace("<step>E</step>", "<step>G</step>")


def _png(colour: int, size: tuple[int, int] = (300, 120), noise: bool = True) -> bytes:
    im = Image.new("RGB", size, (colour, colour, colour))
    px = im.load()
    assert px is not None
    for x in range(0, size[0], 3) if noise else ():  # a flat image is an icon
        for y in range(0, size[1], 3):
            px[x, y] = ((x * 7 + colour) % 256, (y * 11) % 256, (x + y) % 256)
    out = io.BytesIO()
    im.save(out, format="PNG")
    return out.getvalue()


def _url(data: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(data).decode()


SCORE, PORTRAIT, SMUDGE = _png(250), _png(40), _png(120)
WORDS = "A paragraph about the lesson at hand, long enough to be a page. " * 6
PAGE = f"""<html><head><title>Lesson</title></head><body><main>
<h1>Lesson</h1><p>{WORDS}</p>
<figure><img src="{_url(SCORE)}" alt="score"><figcaption>Example 1, a melody
on a treble clef staff</figcaption></figure><p>{WORDS}</p>
<figure><img src="{_url(PORTRAIT)}" alt="portrait"><figcaption>The composer in
1910</figcaption></figure><p>{WORDS}</p>
<figure><img src="{_url(SMUDGE)}" alt="smudge"><figcaption>Example 2, in staff
notation, badly printed</figcaption></figure><p>{WORDS}</p>
</main></body></html>"""


def _fake(path: Path, body: str) -> str:
    """A reader's command: a Python script run by this interpreter, so the
    fake runs where the suite does (Windows has no /bin/sh)."""
    path.write_text("import shutil, sys\nfrom pathlib import Path\n" + body)
    return f'"{sys.executable}" "{path}"'


@pytest.fixture()
def readers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """homr writes XML beside a figure, except the smudge's, where it says
    it found no staff, as homr does; Audiveris exports OTHER as an .mxl."""
    (tmp_path / "x.musicxml").write_text(XML)
    mxl = tmp_path / "page.mxl"
    import zipfile

    with zipfile.ZipFile(mxl, "w") as z:
        z.writestr("page.xml", OTHER)
    (tmp_path / "smudge.png").write_bytes(SMUDGE)
    smudge, xml = str(tmp_path / "smudge.png"), str(tmp_path / "x.musicxml")
    homr = _fake(
        tmp_path / "homr.py",
        "image = Path(sys.argv[1])\n"
        f"if image.read_bytes() == Path({smudge!r}).read_bytes():\n"
        "    print('No staffs found on any page', file=sys.stderr)\n"
        "    sys.exit(2)\n"
        f"shutil.copy({xml!r}, image.with_suffix('.musicxml'))\n",
    )
    aud = _fake(
        tmp_path / "audiveris.py",
        "out = Path(sys.argv[sys.argv.index('-output') + 1])\n"
        f"out.mkdir(parents=True, exist_ok=True)\nshutil.copy({str(mxl)!r}, out)\n",
    )
    monkeypatch.setenv("PRAX_MUSIC_HOMR", homr)
    monkeypatch.setenv("PRAX_MUSIC_AUDIVERIS", aud)


def _lesson(con: sqlite3.Connection) -> int:
    doc = int(
        store.register(con, PAGE.encode(), mime="text/html", title="Lesson")["doc_id"]
    )
    assert queue.run(con, [doc]).actions == {"created": 1}
    return doc


def test_only_the_figures_of_notation_are_handed_out(
    client: TestClient, con: sqlite3.Connection
) -> None:
    _lesson(con)
    handed = client.get("/work/notation").json()["items"]
    work._leases.clear()
    caps = []
    for it in handed:
        chunk = store.get_chunk(con, it["chunk_id"])
        assert chunk is not None
        caps.append(chunk["data"]["caption"])
    assert len(caps) == 2 and all("Example" in c for c in caps)


def test_a_figure_is_read_filed_and_not_handed_out_again(
    client: TestClient, con: sqlite3.Connection, readers: None
) -> None:
    doc = _lesson(con)
    door = worker.Door("http://testserver", client=client, name="test-worker")
    said = notation.REGISTERED["notation"].run(Pass(door=door))
    assert said is not None and said.startswith("2 figures of notation read, 1 without")
    marks = {
        " ".join(c["data"]["caption"].split()).split(",")[0]: c["data"].get("notation")
        for c in store.list_chunks(con, doc)
        if c["kind"] == "figure"
    }
    read, failed = marks["Example 1"], marks["Example 2"]
    assert marks["The composer in 1910"] is None
    assert read["v"] == notation.VERSION and read["notes"] == 4
    assert read["agree"] == pytest.approx(0.75)  # C D E G against C D G G
    assert store.archive_path(read["xml"]).read_text() == XML
    assert failed["failed"] == "homr found no staff" and "xml" not in failed
    # its melody is indexed (plan item AZ 3): C D E G, three steps
    (fig,) = [
        c["chunk_id"]
        for c in store.list_chunks(con, doc)
        if c["kind"] == "figure" and (c["data"].get("notation") or {}).get("xml")
    ]
    assert store.melody_of_figure(con, fig)["steps"] == "4:0 4:1 6:0"  # type: ignore[index]
    assert client.get("/work/notation").json()["items"] == []


def test_a_worker_without_homr_asks_for_nothing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PRAX_MUSIC_HOMR", raising=False)
    door = worker.Door("http://testserver", client=client, name="test-worker")
    assert notation.REGISTERED["notation"].run(Pass(door=door)) is None


def test_a_figure_goes_on_an_a4_page_for_audiveris() -> None:
    page = Image.open(io.BytesIO(notation.as_page(_png(0, (2000, 100), noise=False))))
    assert page.size == notation.PAGE
    assert page.info["dpi"] == pytest.approx((300, 300), abs=0.1)
    # too wide at 2.5 times: scaled to the page's width inside its margins
    assert page.getpixel((notation.PAGE[0] - notation.MARGIN - 2, notation.MARGIN)) == 0
    assert (
        page.getpixel((notation.PAGE[0] - notation.MARGIN + 2, notation.MARGIN)) == 255
    )


def test_a_worker_reads_at_most_half_its_cores_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for cores, at_once in ((16, notation.AT_ONCE), (4, 2), (1, 1), (None, 1)):
        monkeypatch.setattr(notation.os, "cpu_count", lambda c=cores: c)
        assert notation.at_once() == at_once


def test_a_reading_that_fails_loses_only_its_own_figure(
    client: TestClient,
    con: sqlite3.Connection,
    readers: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = _lesson(con)
    real = notation.read_one
    hit: list[str] = []

    def read_one(item: dict[str, object], data: bytes) -> dict[str, object]:
        if not hit:
            hit.append(str(item["ref"]))
            raise OSError("no space left on device")
        return real(item, data)

    monkeypatch.setattr(notation, "read_one", read_one)
    door = worker.Door("http://testserver", client=client, name="test-worker")
    assert notation.REGISTERED["notation"].run(Pass(door=door)) is not None
    marks = [
        c["data"]["notation"]
        for c in store.list_chunks(con, doc)
        if c["kind"] == "figure" and c["data"].get("notation")
    ]
    assert len(marks) == 2  # both kept, the one that raised as failed
    assert ["OSError: no space" in (m.get("failed") or "") for m in marks].count(
        True
    ) == 1


def _marks(con: sqlite3.Connection, doc: int) -> dict[str, dict[str, Any] | None]:
    return {
        " ".join(c["data"]["caption"].split()).split(",")[0]: c["data"].get("notation")
        for c in store.list_chunks(con, doc)
        if c["kind"] == "figure"
    }


def test_a_fault_of_the_reader_is_tried_again_then_failed(
    client: TestClient,
    con: sqlite3.Connection,
    readers: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """homr ending without saying why (a crash, an install gone) is not the
    figure's fault: the figure is handed out again, ``TRIES`` times, and
    only then failed (the review of 2026-12-13, safety finding 1)."""
    doc = _lesson(con)
    smudge, xml = str(tmp_path / "smudge.png"), str(tmp_path / "x.musicxml")
    crash = _fake(
        tmp_path / "crash.py",
        "image = Path(sys.argv[1])\n"
        f"if image.read_bytes() == Path({smudge!r}).read_bytes():\n"
        "    print('Killed', file=sys.stderr)\n"
        "    sys.exit(137)\n"
        f"shutil.copy({xml!r}, image.with_suffix('.musicxml'))\n",
    )
    monkeypatch.setenv("PRAX_MUSIC_HOMR", crash)
    door = worker.Door("http://testserver", client=client, name="test-worker")
    said = notation.REGISTERED["notation"].run(Pass(door=door))
    assert said is not None and "1 to try again" in said
    mark = _marks(con, doc)["Example 2"]
    assert mark is not None and mark["tries"] == 1 and "v" not in mark
    assert "Killed" in mark["fault"]
    for _ in range(notation.TRIES - 1):
        work._leases.clear()
        assert len(client.get("/work/notation").json()["items"]) == 1  # again
        work._leases.clear()
        assert notation.REGISTERED["notation"].run(Pass(door=door)) is not None
    mark = _marks(con, doc)["Example 2"]
    assert mark is not None and mark["v"] == notation.VERSION
    assert mark["failed"].startswith(f"{notation.TRIES} tries")
    work._leases.clear()
    assert client.get("/work/notation").json()["items"] == []


def test_a_broken_reader_marks_nothing(
    client: TestClient,
    con: sqlite3.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every reading of a batch failing for the reader fails the pass and
    marks no figure: a broken homr stops the worker rather than failing the
    library's figures one batch after another."""
    doc = _lesson(con)
    broken = _fake(
        tmp_path / "broken.py",
        "print('ImportError: onnxruntime', file=sys.stderr)\nsys.exit(1)\n",
    )
    monkeypatch.setenv("PRAX_MUSIC_HOMR", broken)
    monkeypatch.delenv("PRAX_MUSIC_AUDIVERIS", raising=False)
    door = worker.Door("http://testserver", client=client, name="test-worker")
    with pytest.raises(notation.Transient, match="onnxruntime"):
        notation.REGISTERED["notation"].run(Pass(door=door))
    assert all(m is None for m in _marks(con, doc).values())
    assert len(client.get("/work/notation").json()["items"]) == 2  # leases freed


@pytest.mark.parametrize(
    ("raw", "posix", "argv"),
    [
        (["/opt/homr env/bin/homr", "-v"], True, ["/opt/homr env/bin/homr", "-v"]),
        ('"/opt/homr env/bin/homr" -v', True, ["/opt/homr env/bin/homr", "-v"]),
        (r"C:\homr\homr.exe -v", False, [r"C:\homr\homr.exe", "-v"]),
        (
            r'"C:\Program Files\homr.exe" -v',
            False,
            [r"C:\Program Files\homr.exe", "-v"],
        ),
        ("", True, None),
    ],
)
def test_a_reader_command_keeps_its_paths(
    raw: object, posix: bool, argv: list[str] | None
) -> None:
    assert config.split_command(raw, posix=posix) == argv


def test_failed_figures_are_handed_out_again_when_asked(
    client: TestClient,
    con: sqlite3.Connection,
    readers: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An administrator puts figures failed with given words back in the
    queue (``POST /notation/retry``): before 2026-12-13 any fault of homr
    was marked "found no staff"."""
    doc = _lesson(con)
    door = worker.Door("http://testserver", client=client, name="test-worker")
    assert notation.REGISTERED["notation"].run(Pass(door=door)) is not None
    assert client.get("/work/notation").json()["items"] == []
    monkeypatch.setenv("PRAX_PACKS", "music")
    got = client.post("/notation/retry", json={"failed": "homr found"})
    assert got.json() == {"queued": 1}
    mark = _marks(con, doc)["Example 2"]
    assert mark is not None and "v" not in mark and mark["sha"]
    assert mark["fault"] == "asked again: homr found no staff"
    (item,) = client.get("/work/notation").json()["items"]
    assert store.get_chunk(con, item["chunk_id"])["doc_id"] == doc  # type: ignore[index]
    assert client.post("/notation/retry", json={"failed": " "}).status_code == 400
    monkeypatch.setenv("PRAX_PACKS", "maths")
    assert client.post("/notation/retry", json={"failed": "x"}).status_code == 404
