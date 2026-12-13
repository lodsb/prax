"""The ``notation`` step (plan item AZ 2): a figure of music notation read
into MusicXML by homr, with Audiveris as a second reader whose agreement is
the reading's confidence.

The pilot of 2026-12-11 (``docs/eval/omr-pilot-2026-12-11.md``, graded
2026-12-12) chose homr. It was usable on 16 of 32 figures. Where Audiveris's
pitches agreed with it at 0.8 or more, homr was usable on 7 of 9; below
0.5, on 4 of 12. Audiveris's own notes are rarely usable, so only its
agreement is kept. Qwen4 was not a candidate. No reader writes a quarter
tone, so a maqam figure is read in its Western rounding.

**Which figures.** The figures whose reading names notation, by the pack
lexicon's ``notation_words``. The door hands out figure chunks not read at
``VERSION`` (``store.chunks_to_mark`` with those words).

**The worker.** It fetches each figure from the door and runs homr on it in
a child process (``music.homr``, the command of an environment of its own).
Audiveris runs on the figure scaled 2.5 times on a white A4 page at 300 dpi
(``music.audiveris``, optional), because it reads a whole page and fails on
a crop. Both run on the CPU: homr about 4 s a figure, Audiveris about 13 s.
Four figures are read at once (``at_once``), twice as fast as one by one.

**The door.** It files the MusicXML in the archive by its sha256, indexes
the figure's melody (``tunes``, plan item AZ 3) and keeps the mark as the
chunk's ``data.notation``:
- ``v``, ``sha`` (of the figure's ref), ``reader``;
- ``xml`` (the archive digest), ``notes``;
- ``agree``: difflib's ratio of the two top lines' pitches, or absent;
- or ``failed`` with why.

A failed figure keeps its version, so it is not handed out again. Only the
figure's own fault fails it: homr finding no staff, or a reading that
raises on it. A fault of the reader or the machine (homr ending without
saying so, a timeout, the figure not fetched: ``Transient``) is a ``tries``
count on a mark with no version, handed out again, and failed at
``TRIES``. A batch of two or more whose every reading met such a fault
marks nothing and
fails the pass, so a broken homr stops the worker (five passes alike)
instead of failing the library's figures. Bump ``VERSION`` when the
readers or how they run change.
"""

from __future__ import annotations

import difflib
import hashlib
import io
import os
import shlex
import subprocess
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, TypedDict

from prax import config, store
from prax.graph import ontology
from prax.steps import leases
from prax.steps.base import HandOut, Pass, Step, TakeIn

from . import melody

VERSION = 1
BATCH = 12  # figures a batch: about a minute with both readers, 4 at a time,
# which every other step of the worker waits through (it runs them in turn)
AT_ONCE = 4  # figures read at once, at most half the cores: 8 figures took
# 95 s one by one, 44 s 4 at a time and 41 s 8 at a time (2026-12-13)
READER = "homr"
TIMEOUT_S = 300.0  # one reader on one figure
TRIES = 3  # a figure's readings that met a fault not its own, before failed
# what homr says when a picture holds no staff (it exits 2 then)
NO_STAFF = ("No staffs found", "No noteheads or clefs found")


class Mark(TypedDict):
    """Which chunks a pack marks, and under what (``store.chunks_to_mark``)."""

    kind: str
    key: str
    field: str


MARK: Mark = {"kind": "figure", "key": "notation", "field": "ref"}
PAGE = (2480, 3508)  # A4 at 300 dpi, what Audiveris reads
SCALE = 2.5  # a figure is a crop of a page at screen resolution
MARGIN = 120


class Transient(RuntimeError):
    """A reading failed for the reader or the machine, not the figure."""


class NotationUnavailable(Transient):
    """This worker has no homr to run."""


def ref_sha(ref: str) -> str:
    return hashlib.sha256(ref.encode("utf-8")).hexdigest()


def words() -> tuple[str, ...]:
    """The phrases a notation figure's reading uses (the lexicon's)."""
    got = ontology.lexicon().section("notation_words") or ()
    return tuple(str(w) for w in got)


def _command(raw: object, posix: bool = os.name != "nt") -> list[str] | None:
    """A command setting as its argv: a YAML list as it is, a string split
    as its platform's shell would, so a Windows path keeps its backslashes
    (a quoted word loses its quotes)."""
    if not raw:
        return None
    if isinstance(raw, (list, tuple)):
        return [str(w) for w in raw]
    if posix:
        return shlex.split(str(raw))
    return [w.strip('"') for w in shlex.split(str(raw), posix=False)]


def homr() -> list[str]:
    cmd = _command(config.setting("music.homr", "PRAX_MUSIC_HOMR"))
    if not cmd:
        raise NotationUnavailable(
            "the notation step needs music.homr in prax.yaml: the homr command"
            " of an environment that has it (docs/howto.md, 'Reading notation')"
        )
    if not Path(cmd[0]).exists():
        raise NotationUnavailable(f"music.homr names {cmd[0]}, which does not exist")
    return cmd


def audiveris() -> list[str] | None:
    cmd = _command(config.setting("music.audiveris", "PRAX_MUSIC_AUDIVERIS"))
    return cmd if cmd and Path(cmd[0]).exists() else None


def at_once() -> int:
    """How many figures this worker reads at once: ``AT_ONCE``, or half its
    cores where that is fewer (each reading is a JVM and a model)."""
    return max(1, min(AT_ONCE, (os.cpu_count() or 2) // 2))


def _timeout() -> float:
    return config.number("music.timeout_s", "PRAX_MUSIC_TIMEOUT_S", TIMEOUT_S)


def read_homr(image: Path, cmd: list[str]) -> str:
    """homr's MusicXML of one figure. homr writes it beside the image.
    No MusicXML is the figure's fault when homr says it found no staff,
    and ``Transient`` otherwise (a crash, a timeout, a broken install)."""
    try:
        done = subprocess.run(
            [*cmd, image.name],
            cwd=image.parent,
            capture_output=True,
            timeout=_timeout(),
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise Transient(f"homr took longer than {e.timeout:.0f} s") from e
    except OSError as e:
        raise Transient(f"homr did not start: {e}") from e
    out = image.with_suffix(".musicxml")
    if out.exists():
        return out.read_text(encoding="utf-8")
    said = (done.stdout + done.stderr).decode("utf-8", "replace")
    if any(w in said for w in NO_STAFF):
        raise RuntimeError("homr found no staff")
    last = [line for line in said.splitlines() if line.strip()][-1:] or [""]
    raise Transient(f"homr ended {done.returncode}: {last[0].strip()}"[:200])


def as_page(data: bytes) -> bytes:
    """The figure scaled on a white A4 page at 300 dpi, as a PNG."""
    from PIL import Image

    fig = Image.open(io.BytesIO(data)).convert("L")
    room = PAGE[0] - 2 * MARGIN
    scale = min(SCALE, room / fig.width)
    fig = fig.resize(
        (max(1, round(fig.width * scale)), max(1, round(fig.height * scale)))
    )
    page = Image.new("L", PAGE, 255)
    page.paste(fig, (MARGIN, MARGIN))
    out = io.BytesIO()
    page.save(out, format="PNG", dpi=(300, 300))
    return out.getvalue()


def read_audiveris(image: Path, cmd: list[str]) -> str | None:
    """Audiveris's MusicXML of the figure on a page, or None."""
    page = image.with_name("page.png")
    page.write_bytes(as_page(image.read_bytes()))
    out = image.parent / "aud"
    subprocess.run(
        [*cmd, "-batch", "-export", "-output", str(out), str(page)],
        capture_output=True,
        timeout=_timeout(),
        check=False,
    )
    for mxl in sorted(out.rglob("*.mxl")):
        with zipfile.ZipFile(mxl) as z:
            names = [
                n
                for n in z.namelist()
                if n.endswith((".xml", ".musicxml")) and not n.startswith("META-INF")
            ]
            if names:
                return z.read(names[0]).decode("utf-8", "replace")
    return None


def _pitches(xml: str) -> list[float]:
    return [p for p, _ in melody.from_musicxml(xml) if p is not None]


def agreement(first: str, second: str | None) -> float | None:
    """How alike two readings' top lines are, 0 to 1 (difflib's ratio of
    their pitches), or None when one has none."""
    if not second:
        return None
    try:
        a, b = _pitches(first), _pitches(second)
    except Exception:  # noqa: BLE001 - a reading no parser takes agrees with nothing
        return None
    if not a or not b:
        return None
    return round(difflib.SequenceMatcher(None, a, b).ratio(), 2)


def _read_kept(item: dict[str, Any], data: bytes) -> dict[str, Any]:
    """``read_one``, or a failed mark naming the fault: one figure's fault
    lost the batch's other readings, minutes of CPU (the review of
    2026-12-13). A failed mark is not handed out again until ``VERSION``
    moves; a ``Transient`` fault is ``{"retry": why}``, tried again."""
    try:
        return read_one(item, data)
    except Transient as e:
        return {"retry": str(e)[:200]}
    except Exception as e:  # noqa: BLE001 - said on the figure, the rest kept
        return {
            "v": VERSION,
            "sha": ref_sha(str(item["ref"])),
            "reader": READER,
            "failed": f"the reading failed: {type(e).__name__}: {e}"[:200],
        }


def read_one(item: dict[str, Any], data: bytes) -> dict[str, Any]:
    """One figure's mark, the MusicXML in it as text (the door files it)."""
    mark: dict[str, Any] = {
        "v": VERSION,
        "sha": ref_sha(str(item["ref"])),
        "reader": READER,
    }
    with tempfile.TemporaryDirectory(prefix="prax-notation-") as tmp:
        image = Path(tmp) / "figure.png"
        image.write_bytes(data)
        try:
            xml = read_homr(image, homr())
        except Transient:
            raise
        except RuntimeError as e:
            return {**mark, "failed": str(e)[:200]}
        try:
            notes = len(_pitches(xml))
        except Exception:  # noqa: BLE001 - kept: the MusicXML is homr's, unparsed here
            notes = 0
        mark.update(xml=xml, notes=notes)
        second = audiveris()
        if second:
            try:
                agree = agreement(xml, read_audiveris(image, second))
            except (OSError, subprocess.TimeoutExpired, zipfile.BadZipFile):
                agree = None
            if agree is not None:
                mark["agree"] = agree
    return mark


def _retried(con: Any, chunk_id: int, said: dict[str, Any]) -> dict[str, Any]:
    """The mark of a reading that met a fault not the figure's: a count of
    the tries with no version, so the figure is handed out again, and
    failed at ``TRIES``."""
    chunk = store.get_chunk(con, chunk_id) or {}
    held = ((chunk.get("data") or {}).get("notation")) or {}
    tries = int(held.get("tries") or 0) if held.get("sha") == said.get("sha") else 0
    tries += 1
    mark = {"sha": said.get("sha"), "reader": READER, "fault": said["retry"]}
    if tries >= TRIES:
        return {**mark, "v": VERSION, "failed": f"{TRIES} tries: {said['retry']}"[:200]}
    return {**mark, "tries": tries}


class Notation(Step):
    name = "notation"

    def hand_out(self, h: HandOut) -> dict[str, Any]:
        found = store.chunks_to_mark(
            h.con,
            version=VERSION,
            limit=BATCH,
            skip=tuple(sorted(leases.leased(self.name))),
            words=words(),
            **MARK,
        )
        h.lease([f["chunk_id"] for f in found])
        return h.batch(
            [
                {"chunk_id": f["chunk_id"], "doc_id": f["doc_id"], "ref": f["value"]}
                for f in found
            ]
        )

    def take_in(self, t: TakeIn) -> dict[str, Any]:
        from . import tunes

        t.release([int(r["chunk_id"]) for r in t.results])
        marks = []
        xml: dict[int, str] = {}
        for r in t.results:
            mark = dict(r.get("mark") or {})
            if r.get("error") or not mark:
                continue
            if mark.get("retry"):
                mark = _retried(t.con, int(r["chunk_id"]), mark)
            if mark.get("xml"):
                xml[int(r["chunk_id"])] = str(mark["xml"])
                mark["xml"] = store.archive_blob(
                    xml[int(r["chunk_id"])].encode("utf-8")
                )
            marks.append({"chunk_id": r["chunk_id"], "mark": mark})
        t.out["applied"] = store.set_chunk_marks(t.con, marks, **MARK)
        t.out["failed"] = sum(1 for m in marks if m["mark"].get("failed"))
        t.out["retried"] = sum(1 for m in marks if "tries" in m["mark"])
        # the melodies of the marks that landed (a chunk whose ref changed
        # under its mark kept none): plan item AZ 3, ``tunes``
        readings = []
        for m in marks:
            cid = int(m["chunk_id"])
            chunk = store.get_chunk(t.con, cid) if cid in xml else None
            ref = str(((chunk or {}).get("data") or {}).get("ref") or "")
            if ref and ref_sha(ref) == m["mark"].get("sha"):
                readings.append((ref, str(m["mark"]["xml"]), xml[cid]))
        t.out["melodies"] = tunes.index(t.con, readings)
        return t.out

    def run(self, p: Pass) -> str | None:
        try:
            homr()
        except NotationUnavailable:
            return None  # no homr on this worker: nothing asked
        items = p.fetch(self.name).get("items") or []
        if not items:
            return None
        t0 = time.monotonic()
        results = []
        fetched = []
        for it in items:
            try:
                data = p.door.get_bytes(f"/doc/{it['doc_id']}/figure/{it['ref']}")
            except Exception as e:  # noqa: BLE001 - tried again, TRIES at most
                why = f"the figure could not be fetched: {e}"[:200]
                sha = ref_sha(str(it["ref"]))
                results.append(
                    {"chunk_id": it["chunk_id"], "mark": {"retry": why, "sha": sha}}
                )
                continue
            fetched.append((it, data))
        # each reading is child processes in a directory of its own
        with ThreadPoolExecutor(at_once()) as pool:
            marks = list(pool.map(lambda f: _read_kept(*f), fetched))
        results += [
            {"chunk_id": it["chunk_id"], "mark": {**m, "sha": ref_sha(str(it["ref"]))}}
            for (it, _), m in zip(fetched, marks, strict=True)
        ]
        faults = [r["mark"]["retry"] for r in results if r["mark"].get("retry")]
        if len(faults) > 1 and len(faults) == len(results):
            # the reader, not the figures: nothing marked, the leases freed;
            # a batch of one says nothing of the reader, so its try counts
            p.post(
                self.name,
                {
                    "results": [
                        {"chunk_id": r["chunk_id"], "error": r["mark"]["retry"]}
                        for r in results
                    ]
                },
            )
            raise Transient(f"every reading of the batch failed: {faults[0]}")
        rep = p.post(self.name, {"results": results})
        return (
            f"{rep.get('applied', 0)} figures of notation read, {rep.get('failed', 0)}"
            f" without a staff, {rep.get('retried', 0)} to try again"
            f" ({time.monotonic() - t0:.0f} s)"
        )


REGISTERED = {"notation": Notation()}
