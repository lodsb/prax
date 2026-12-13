#!/usr/bin/env python
"""How well melody search finds a tune from a spoiled fragment of it (plan
item AZ 3, ``prax.packs.music.tunes``), and how a candidate stage compares
with aligning everything.

    python scripts/eval_melody.py export SONGS.json
    python scripts/eval_melody.py run --songs SONGS.json [--pairs DIR]
        [--db PATH] [--queries 300] [--brute 60] [--seed 20261213]

``export`` writes music21's bundled Essen folk songs (8,471 of 16 notes or
more) as note lines, and needs music21: run it with an interpreter that has
it and ``PYTHONPATH=src``. ``run`` needs only prax.

The pool is the songs, plus with ``--db`` the melodies the library's
notation step read (the ``melodies`` table, opened read-only, ``mode=ro``,
like the other measurement scripts; only counts are printed). A query is a
fragment of 8, 12 or 16 notes of a song (or a library melody) at a random
place, transposed by up to 7 semitones and played at half, the same or
double speed, then spoiled one way:

- ``exact``: as it is;
- ``misread1``, ``misread2``: one or two inner notes 1 or 2 semitones off;
- ``dropped``, ``added``: an inner note left out, or one put in beside
  its neighbour;
- ``octave``: an inner note an octave off;
- ``rhythm``: an inner note twice or half as long;
- ``quarter``: an inner note a quarter tone off, as a maqam's neutral note
  against the Western rounding a reader writes.

With ``--pairs`` (a directory of ``<id>.homr.musicxml`` and
``<id>.audiveris.musicxml``, two readers of one figure), the real readers'
errors: homr's reading is the query, and Audiveris's, added to the pool,
the one to find.

A cell is how often the source comes first (@1) and in the first ten
(@10), how often it is among the candidates the index hands to the
alignment (cand), and the median time a query. ``brute`` aligns the query
with every melody of the pool, on the first ``--brute`` queries of a cell
of 8 or 12 notes: the ceiling a candidate stage can reach with this
alignment. ``typed`` is a person's run of intervals (``--typed`` runs a
row), with and without a quarter tone the melodies do not have.
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import statistics
import sys
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from prax import store
from prax.packs.music import melody, tunes
from prax.packs.music.melody import Note, Step

CANDIDATES = tunes.CANDIDATES
LENGTHS = (8, 12, 16)
BRUTE_LENGTHS = (8, 12)  # where the candidates lose the source
PROCESSES = 6  # for the brute force; the notation step has four cores
SAMPLE = 5  # the typed runs' holders are counted on one melody in this many
KINDS = (
    "exact",
    "misread1",
    "misread2",
    "dropped",
    "added",
    "octave",
    "rhythm",
    "quarter",
)


def export(out: Path) -> None:
    """music21's Essen folk songs as ``[{id, notes: [[ps|None, length]]}]``."""
    import music21 as m21  # only here: prax does not need it
    from music21 import corpus

    songs = []
    for path in corpus.getPaths(fileExtensions=("abc",)):
        if "essenFolksong" not in str(path):
            continue
        try:
            opus = corpus.parse(path)
        except Exception:  # noqa: BLE001, S112 - a file music21 cannot read is left out
            continue
        scores = opus.scores if isinstance(opus, m21.stream.Opus) else [opus]
        for i, score in enumerate(scores):
            line: list[list[float | None]] = []
            for n in score.flatten().notesAndRests:
                length = float(n.quarterLength)
                if n.isRest:
                    line.append([None, length])
                elif n.isNote:
                    line.append([n.pitch.ps, length])
                elif n.isChord:
                    line.append([max(p.ps for p in n.pitches), length])
            if sum(1 for p, _ in line if p is not None) >= 16:
                songs.append({"id": f"{path.name}#{i}", "notes": line})
    out.write_text(json.dumps(songs), encoding="utf-8")
    print(f"{len(songs)} songs to {out}")


def notes_of(steps: Sequence[Step]) -> list[Note]:
    """Notes that have these steps: from middle C, a quarter note long."""
    pitch, length = 60.0, 1.0
    out: list[Note] = [(pitch, length)]
    for q, r in steps:
        pitch += q / 2
        length *= 2.0**r
        out.append((pitch, length))
    return out


class Words:
    """The index as the store keeps it: the melody's words in FTS5, the
    best ``CANDIDATES`` by BM25 (``store.melody_candidates``)."""

    name = "words"

    def __init__(self, pool: dict[str, list[Step]]) -> None:
        self.con = sqlite3.connect(":memory:")
        self.con.execute("CREATE VIRTUAL TABLE m USING fts5(w)")
        self.ids: list[str] = []
        for key, steps in pool.items():
            self.add(key, steps)

    def add(self, key: str, steps: Sequence[Step]) -> None:
        self.ids.append(key)
        self.con.execute(
            "INSERT INTO m (rowid, w) VALUES (?, ?)",
            (len(self.ids), " ".join(melody.words(steps))),
        )

    def candidates(self, query: Sequence[Step], rhythm: bool = True) -> list[str]:
        """The best ``CANDIDATES`` by BM25, as ``store.melody_candidates``
        asks its index (the same words and the same match expression)."""
        words = tunes.query_words(query, rhythm=rhythm)
        if not words:
            return []
        rows = self.con.execute(
            "SELECT rowid FROM m WHERE m MATCH ? ORDER BY bm25(m) LIMIT ?",
            (store.melody_match(words), CANDIDATES),
        )
        return [self.ids[r[0] - 1] for r in rows]


def ranked(
    query: Sequence[Step], found: list[str], pool: dict[str, list[Step]]
) -> list[str]:
    """The candidates by ``melody.align``, as ``tunes.search`` orders them."""
    return [k for k, _ in tunes.rank(query, [(k, pool[k]) for k in found], rhythm=True)]


Tone = tuple[float, float]  # a pitched note: no rest in a fragment


def fragment(notes: Sequence[Note], k: int, rnd: random.Random) -> list[Tone] | None:
    pitched = [(p, d) for p, d in notes if p is not None]
    if len(pitched) <= k:
        return None
    a = rnd.randrange(0, len(pitched) - k)
    by, speed = rnd.randint(-7, 7), rnd.choice((0.5, 1.0, 2.0))
    return [(p + by, d * speed) for p, d in pitched[a : a + k]]


def spoil(frag: list[Tone], kind: str, rnd: random.Random) -> list[Tone]:
    f = list(frag)
    inner = range(1, len(f) - 1)
    if kind.startswith("misread"):
        for j in rnd.sample(inner, int(kind[-1])):
            f[j] = (f[j][0] + rnd.choice((-2, -1, 1, 2)), f[j][1])
    elif kind == "dropped":
        del f[rnd.choice(inner)]
    elif kind == "added":
        j = rnd.choice(inner)
        f.insert(j, (f[j][0] + rnd.choice((-2, -1, 1, 2)), f[j][1] / 2))
    elif kind == "octave":
        j = rnd.choice(inner)
        f[j] = (f[j][0] + rnd.choice((-12, 12)), f[j][1])
    elif kind == "rhythm":
        j = rnd.choice(inner)
        f[j] = (f[j][0], f[j][1] * rnd.choice((0.5, 2.0)))
    elif kind == "quarter":
        j = rnd.choice(inner)
        f[j] = (f[j][0] + rnd.choice((-0.5, 0.5)), f[j][1])
    return f


class Cell:
    def __init__(self) -> None:
        self.ranks: list[int | None] = []
        self.cand: list[bool] = []
        self.ms: list[float] = []
        self.brute: list[int | None] = []

    def line(self, label: str) -> str:
        def at(v: list[int | None], n: int) -> str:
            return f"{sum(1 for r in v if r is not None and r <= n) / len(v):.2f}"

        b = f"{at(self.brute, 1)} | {at(self.brute, 10)}" if self.brute else "– | –"
        return (
            f"| {label} | {len(self.ranks)} | {at(self.ranks, 1)}"
            f" | {at(self.ranks, 10)} | {sum(self.cand) / len(self.cand):.2f} | {b}"
            f" | {statistics.median(self.ms):.0f} ms |"
        )


HEAD = (
    "| query | n | @1 | @10 | cand | brute @1 | brute @10 | time |\n"
    "|---|---|---|---|---|---|---|---|"
)


_POOL: dict[str, list[Step]] = {}


def _share(pool: dict[str, list[Step]]) -> None:
    _POOL.clear()
    _POOL.update(pool)


def _brute(job: tuple[list[Step], str]) -> int:
    """The target's place when the query is aligned with every melody,
    equal scores the shorter melody first: the index breaks a tie by BM25,
    which prefers the shorter, and the pool's order would put the target
    after every melody it ties with (a third of the queries tie)."""
    query, target = job
    pool = sorted(_POOL, key=lambda k: len(_POOL[k]))
    return ranked(query, pool, _POOL).index(target) + 1


def measure(
    cell: Cell,
    query: Sequence[Step],
    target: str,
    index: Words,
    pool: dict[str, list[Step]],
) -> None:
    t = time.perf_counter()
    found = index.candidates(query)
    order = ranked(query, found, pool)
    cell.ms.append((time.perf_counter() - t) * 1000)
    cell.cand.append(target in found)
    cell.ranks.append(order.index(target) + 1 if target in order else None)


def brute(jobs: list[tuple[list[Step], str]], pool: dict[str, list[Step]]) -> list[int]:
    if not jobs:
        return []
    with ProcessPoolExecutor(PROCESSES, initializer=_share, initargs=(pool,)) as ex:
        return list(ex.map(_brute, jobs, chunksize=4))


def synthetic(
    title: str,
    sources: dict[str, list[Note]],
    index: Words,
    pool: dict[str, list[Step]],
    a: argparse.Namespace,
) -> None:
    rnd = random.Random(a.seed)
    keys = sorted(sources)
    picks = rnd.sample(keys, min(a.queries, len(keys)))
    print(f"\n### {title}: {len(picks)} sources, a pool of {len(pool)}\n\n{HEAD}")
    for k in LENGTHS:
        for kind in KINDS:
            cell = Cell()
            jobs: list[tuple[list[Step], str]] = []
            for key in picks:
                frag = fragment(sources[key], k, rnd)
                if frag is None:
                    continue
                query = melody.steps(spoil(frag, kind, rnd))
                measure(cell, query, key, index, pool)
                if k in BRUTE_LENGTHS and kind != "exact" and len(jobs) < a.brute:
                    jobs.append((query, key))
            cell.brute = brute(jobs, pool)  # type: ignore[assignment]
            if cell.ranks:
                print(cell.line(f"{k} notes, {kind}"), flush=True)


def pairs(
    folder: Path, index: Words, pool: dict[str, list[Step]], a: argparse.Namespace
) -> None:
    """homr's reading of a figure as the query, Audiveris's the target."""
    readings: dict[str, tuple[list[Step], list[Step]]] = {}
    for h in sorted(folder.glob("*.homr.musicxml")):
        fid = h.name.split(".")[0]
        other = folder / f"{fid}.audiveris.musicxml"
        try:
            q = melody.steps(melody.from_musicxml(h.read_text(encoding="utf-8")))
            t = melody.steps(melody.from_musicxml(other.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001, S112 - a reading that does not parse is left out
            continue
        if len(q) >= 5 and len(t) >= 5:
            readings[fid] = (q, t)
    for fid, (_, t) in readings.items():
        pool[f"pair:{fid}"] = t
        index.add(f"pair:{fid}", t)
    print(f"\n### Two readers of {len(readings)} figures\n\n{HEAD}")
    for label, cut in (("homr's first 12 steps", 12), ("homr's first 64", 64)):
        cell = Cell()
        jobs: list[tuple[list[Step], str]] = []
        for fid, (q, _) in readings.items():
            measure(cell, q[:cut], f"pair:{fid}", index, pool)
            jobs.append((q[:cut], f"pair:{fid}"))
        cell.brute = brute(jobs, pool)  # type: ignore[assignment]
        print(cell.line(label))


def _holds(steps: Sequence[Step], run: Sequence[int]) -> bool:
    q = [s for s, _ in steps]
    n = len(run)
    return any(q[i : i + n] == list(run) for i in range(len(q) - n + 1))


def typed(index: Words, pool: dict[str, list[Step]], a: argparse.Namespace) -> None:
    """A person's run of 3 to 5 intervals, searched as ``tunes.search``
    does with ``intervals`` (the ``mp`` words, aligned without rhythm).
    Many melodies hold a short run, so a hit is right when it holds it:
    P@10 is the share of the first ten that do, and ``any`` whether one
    does. ``maqam`` moves one inner note a quarter tone, so the person's
    run has a neutral interval and the melodies its Western rounding:
    a hit is right when it holds the run before the move. ``either`` also
    takes the other rounding (the note a half step the other way), which a
    reading of the same maqam may as well have written."""
    rnd = random.Random(a.seed + 1)
    keys = sorted(k for k in pool if not k.startswith("pair:"))
    print(f"\n### Typed intervals, {a.typed} runs each\n")
    print(
        "| run | n | P@10 | either | any | holders in the pool (median) |"
        "\n|---|---|---|---|---|---|"
    )
    for size in (3, 4, 5):
        for kind in ("exact", "maqam"):
            precision: list[float] = []
            either: list[float] = []
            any_hit: list[bool] = []
            holders: list[int] = []
            while len(precision) < a.typed:
                steps = pool[rnd.choice(keys)]
                if len(steps) <= size:
                    continue
                at = rnd.randrange(0, len(steps) - size)
                run = [q for q, _ in steps[at : at + size]]
                query = [(q, 0) for q in run]
                other = list(run)
                if kind == "maqam":
                    j = rnd.randrange(0, size - 1)  # the note after interval j
                    d = rnd.choice((-1, 1))
                    query[j] = (query[j][0] + d, 0)
                    query[j + 1] = (query[j + 1][0] - d, 0)
                    other[j], other[j + 1] = run[j] + 2 * d, run[j + 1] - 2 * d
                found = index.candidates(query, rhythm=False)
                if not found:
                    continue
                top = [
                    k
                    for k, _ in tunes.rank(
                        query, [(k, pool[k]) for k in found], rhythm=False
                    )
                ][:10]
                right = [_holds(pool[k], run) for k in top]
                precision.append(sum(right) / 10)
                either.append(
                    sum(
                        r or _holds(pool[k], other)
                        for k, r in zip(top, right, strict=True)
                    )
                    / 10
                )
                any_hit.append(any(right))
                # counted on every SAMPLE-th melody: an estimate
                seen = keys[::SAMPLE]
                holders.append(sum(_holds(pool[k], run) for k in seen) * SAMPLE)
            print(
                f"| {size} intervals, {kind} | {len(precision)}"
                f" | {statistics.mean(precision):.2f}"
                f" | {statistics.mean(either):.2f}"
                f" | {sum(any_hit) / len(any_hit):.2f}"
                f" | {statistics.median(holders):.0f} |",
                flush=True,
            )


def library(db: Path) -> dict[str, list[Step]]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    rows = con.execute("SELECT id, steps FROM melodies WHERE steps != ''").fetchall()
    return {f"lib:{i}": melody.decode(s) for i, s in rows}


def run(a: argparse.Namespace) -> None:
    songs = json.loads(Path(a.songs).read_text(encoding="utf-8"))
    notes: dict[str, list[Note]] = {
        s["id"]: [(p, float(d)) for p, d in s["notes"]] for s in songs
    }
    pool = {k: melody.steps(v) for k, v in notes.items()}
    lib = library(Path(a.db)) if a.db else {}
    pool.update(lib)
    t = time.perf_counter()
    index = Words(pool)
    print(
        f"{len(notes)} songs and {len(lib)} library melodies indexed"
        f" in {time.perf_counter() - t:.1f} s"
    )
    synthetic("Songs", notes, index, pool, a)
    if lib:
        synthetic(
            "Library melodies", {k: notes_of(v) for k, v in lib.items()}, index, pool, a
        )
    typed(index, pool, a)
    if a.pairs:
        pairs(Path(a.pairs), index, pool, a)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    ex = sub.add_parser("export")
    ex.add_argument("out", type=Path)
    r = sub.add_parser("run")
    r.add_argument("--songs", required=True)
    r.add_argument("--pairs")
    r.add_argument("--db")
    r.add_argument("--queries", type=int, default=300)
    r.add_argument("--brute", type=int, default=40)
    r.add_argument("--typed", type=int, default=200)
    r.add_argument("--seed", type=int, default=20261213)
    a = ap.parse_args(argv)
    act: Callable[[], None] = (
        (lambda: export(a.out)) if a.cmd == "export" else (lambda: run(a))
    )
    act()


if __name__ == "__main__":
    main()
