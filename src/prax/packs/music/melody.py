"""A melody as words a full-text index can search (plan item AZ 3).

A reading of notation (a reader's MusicXML) becomes a line of notes: each a
pitch in semitones, ``ps`` as music21 counts it (middle C 60, a quarter tone
.5), or ``None`` for a rest, with its length in quarter notes. What makes two
melodies the same tune is not their pitches but their steps: the interval
from each note to the next, counted in quarter tones (so a Western interval
is an even number and a maqam's neutral second an odd one), and the ratio of
each note's span to the one before (its length and the rests after it), on a
log scale. A tune transposed has the same steps; played twice as slow, too.

``words`` turns the steps into tokens of 3 to 5 steps each, two kinds: the
intervals alone (``mp`` and the run, ``mpu4d2s0``) and the intervals with
their rhythm (``mr``, a letter after each interval). Indexed as text, an
exact run of a query is a phrase of tokens and a near one (a note misread,
which spoils the tokens that hold it and leaves the rest) still ranks by
BM25; ``align`` orders the best few by a local alignment of the steps.

A query's quarter-tone notes are also searched as their Western readings
(``turns``): a reading of maqam notation that lost a half-flat keeps the
note a quarter tone up or down, and a person types the jins as it sounds
(``4,3,3``). ``query_words`` asks for each reading's words, ``align`` takes
the best reading of each note as it goes; the words kept are the line as
read, so this needs no ``VERSION``.

Pure: no prax module, no music21. A Turkish comma (a ninth of a whole tone)
is rounded to the nearest quarter tone here; a reader that writes cents
needs a finer unit, and the words a version of their own (``VERSION``).
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Iterable, Sequence
from xml.etree import ElementTree

VERSION = "melody1"
SIZES = (3, 4, 5)
MAX_STEP = 48  # quarter tones: two octaves; a wider leap is a reading's slip
# a query's word is read at most this many quarter-tone notes ways (27 words)
ROUNDED = 3
_RHYTHM = "hijklmn"  # log2 of the ratio, -3 to 3

Note = tuple[float | None, float]
Step = tuple[int, int]

_STEPS = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def from_musicxml(xml: str) -> list[Note]:
    """The top line of a MusicXML score's first part: its first staff and the
    first voice on it, a chord's highest note, tied notes as one, grace notes
    left out. A fractional ``alter`` (-0.5, a half-flat) is kept. Divisions of
    0 (Audiveris, 2026-12-11) keep the ones before."""
    root = ElementTree.fromstring(xml)
    part = root.find("part")
    if part is None:
        return []
    notes: list[Note] = []
    divisions = 1.0
    voice: str | None = None
    tied = False
    for measure in part.iter("measure"):
        for el in measure:
            if el.tag == "attributes":
                d = float(el.findtext("divisions") or 0)
                if d > 0:  # Audiveris writes 0 for a whole note's measure
                    divisions = d
                continue
            if el.tag != "note" or el.find("grace") is not None:
                continue
            if (el.findtext("staff") or "1") != "1":
                continue
            v = el.findtext("voice") or "1"
            voice = voice or v
            if v != voice:
                continue
            length = float(el.findtext("duration") or 0) / divisions
            pitch = _pitch(el)
            if el.find("chord") is not None and notes:
                last, span = notes[-1]
                if pitch is not None and (last is None or pitch > last):
                    notes[-1] = (pitch, span)
                continue
            ties = {t.get("type") for t in el.findall("tie")}
            if tied and "stop" in ties and notes and notes[-1][0] == pitch:
                notes[-1] = (pitch, notes[-1][1] + length)
            else:
                notes.append((pitch, length))
            tied = "start" in ties
    return notes


def _pitch(note: ElementTree.Element) -> float | None:
    p = note.find("pitch")
    if p is None:
        return None
    step, octave = p.findtext("step"), p.findtext("octave")
    if step not in _STEPS or not octave:
        return None
    return 12 * (int(octave) + 1) + _STEPS[step] + float(p.findtext("alter") or 0)


def steps(notes: Iterable[Note]) -> list[Step]:
    """The interval to each note from the one before, in quarter tones, and
    the log2 ratio of its span to the one before, rounded and clamped. A
    note's span runs to the next note, so a rest lengthens the note before
    it. A leap past ``MAX_STEP`` breaks the line (a misread clef, a second
    staff): the steps on either side are kept, the leap is not."""
    spans: list[tuple[float, float]] = []
    for pitch, length in notes:
        if pitch is None:
            if spans:
                spans[-1] = (spans[-1][0], spans[-1][1] + length)
            continue
        spans.append((pitch, length))
    out: list[Step] = []
    for (p1, d1), (p2, d2) in itertools.pairwise(spans):
        q = round((p2 - p1) * 2)
        if abs(q) > MAX_STEP:
            continue
        r = 0 if d1 <= 0 or d2 <= 0 else round(math.log2(d2 / d1))
        out.append((q, max(-3, min(3, r))))
    return out


def _interval(q: int) -> str:
    return ("u" if q > 0 else "d" if q < 0 else "s") + str(abs(q))


def words(found: Sequence[Step], sizes: Sequence[int] = SIZES) -> list[str]:
    """Every run of ``sizes`` steps as a token, the intervals alone and with
    their rhythm, in order (so a run of the query is a phrase of them)."""
    out: list[str] = []
    for n in sizes:
        for i in range(len(found) - n + 1):
            run = found[i : i + n]
            out.append("mp" + "".join(_interval(q) for q, _ in run))
            out.append("mr" + "".join(_interval(q) + _RHYTHM[r + 3] for q, r in run))
    return out


def turns(found: Sequence[Step]) -> list[tuple[int, ...]]:
    """How far each note of a line may be from where its steps put it, in
    quarter tones: a note a quarter tone off the line's Western notes as
    written or either neighbour (``(0, -1, 1)``), any other as written. The
    Western notes are the larger class of the line's pitches counted from
    its first note, even or odd; when the two are equal, the first note's."""
    pitch = [0, *itertools.accumulate(q for q, _ in found)]
    odd = [p % 2 for p in pitch]
    off = 1 if 2 * sum(odd) <= len(pitch) else 0
    return [(0, -1, 1) if o == off else (0,) for o in odd]


def query_words(
    found: Sequence[Step], *, rhythm: bool = True, limit: int | None = None
) -> list[str]:
    """The words a search asks for: ``words`` of every reading of the
    line's quarter-tone notes (``turns``), each window of words read so
    when it holds ``ROUNDED`` of them or fewer, and as written otherwise;
    the intervals alone (``mp``) unless ``rhythm``. Once each. With
    ``limit``, the words as written first, then the other readings' while
    there is room: 64 intervals of quarter tones read every way are some
    3,000 words, a second of FTS5 on a reader's route (the review of
    2026-12-13)."""
    written = [w for w in words(found) if rhythm or w[1] == "p"]
    out = list(dict.fromkeys(written))
    if limit is not None and len(out) >= limit:
        return out[:limit]
    turn = turns(found)
    for n in SIZES:
        for i in range(len(found) - n + 1):
            run = found[i : i + n]
            notes = turn[i : i + n + 1]
            if sum(len(t) > 1 for t in notes) > ROUNDED:
                notes = [(0,)] * (n + 1)
            for moved in itertools.product(*notes):
                line = [
                    (q + moved[k + 1] - moved[k], r) for k, (q, r) in enumerate(run)
                ]
                out.extend(w for w in words(line, (n,)) if rhythm or w[1] == "p")
                if limit is not None and len(set(out)) >= limit:
                    return list(dict.fromkeys(out))[:limit]
    return list(dict.fromkeys(out))


def encode(found: Sequence[Step]) -> str:
    """Steps as a line a store keeps (``4:0 -2:1``), for ``align`` later."""
    return " ".join(f"{q}:{r}" for q, r in found)


def decode(line: str) -> list[Step]:
    """The steps ``encode`` wrote."""
    out: list[Step] = []
    for part in line.split():
        q, _, r = part.partition(":")
        out.append((int(q), int(r or 0)))
    return out


def parse_intervals(line: str) -> list[Step]:
    """A person's run of intervals in quarter tones, signed, separated by
    commas or spaces (``4,3,3``: a jins of Rast, up), as steps with no
    rhythm. Anything else is refused."""
    parts = line.replace(",", " ").split()
    try:
        found = [(int(p), 0) for p in parts]
    except ValueError as exc:
        raise ValueError(
            f"intervals are whole numbers of quarter tones, signed: {line!r}"
        ) from exc
    if any(abs(q) > MAX_STEP for q, _ in found):
        raise ValueError(f"an interval past {MAX_STEP} quarter tones: {line!r}")
    return found


def text(notes: Iterable[Note]) -> str:
    """The notes' words as one line, as the index keeps them (``tunes``)."""
    return " ".join(words(steps(notes)))


def align(
    query: Sequence[Step], target: Sequence[Step], *, rhythm: bool = True
) -> float:
    """How well the query's steps occur in the target, 0 to 1: a local
    alignment (Smith-Waterman) of the intervals, a match 2, a near interval
    (a quarter or a half step off) 1 less a mismatch, a gap 1.5, divided by
    what the query would score against itself. A note misread spoils two
    neighbouring intervals, which this forgives where a token cannot. A
    match whose rhythm differs scores 0.5 less, unless ``rhythm`` is off
    (a query of intervals alone). A quarter-tone note of the query
    (``turns``) is read as it is or as either neighbour, whichever aligns
    best, so its two intervals match a Western reading of it whole; the
    alignment keeps one row per reading of the query's note."""
    if not query or not target:
        return 0.0
    turn = turns(query)
    best = 0.0
    # rows by the reading of the note the next interval starts from
    prev = {a: [0.0] * (len(target) + 1) for a in turn[0]}
    for i, (q, rq) in enumerate(query):
        lifted = [max(col) for col in zip(*prev.values(), strict=True)]
        rows: dict[int, list[float]] = {}
        for b in turn[i + 1]:
            ways = [(prev[a], q + b - a) for a in turn[i]]
            row = [0.0] * (len(target) + 1)
            for j, (t, rt) in enumerate(target, 1):
                diag = 0.0
                for before, e in ways:
                    d = abs(e - t)
                    s = 2.0 if d == 0 else 0.5 if d <= 2 else -1.0
                    if d == 0 and rhythm and rq != rt:
                        s -= 0.5
                    diag = max(diag, before[j - 1] + s)
                row[j] = max(diag, lifted[j] - 1.5, row[j - 1] - 1.5)
                best = max(best, row[j])
            rows[b] = row
        prev = rows
    return best / (2.0 * len(query))
