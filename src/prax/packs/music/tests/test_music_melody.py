"""A melody's words: the same tune in another key or tempo gives the same
words, a misread note spoils only the words that hold it, and a reader's
MusicXML becomes its top line (plan item AZ 3)."""

from __future__ import annotations

from prax.packs.music import melody

# An invented tune: C D E C | G (half) | E F G (quarter-note C = 1).
TUNE = [
    (60.0, 1.0),
    (62.0, 1.0),
    (64.0, 1.0),
    (60.0, 1.0),
    (67.0, 2.0),
    (64.0, 1.0),
    (65.0, 1.0),
    (67.0, 1.0),
]


def _moved(
    notes: list[melody.Note], by: float, slower: float = 1.0
) -> list[melody.Note]:
    return [(None if p is None else p + by, d * slower) for p, d in notes]


def test_the_same_tune_in_another_key_and_tempo_has_the_same_words() -> None:
    assert melody.words(melody.steps(TUNE)) == melody.words(
        melody.steps(_moved(TUNE, 5, 2.0))
    )
    assert melody.steps(TUNE)[:3] == [(4, 0), (4, 0), (-8, 0)]


def test_a_quarter_tone_is_an_odd_step() -> None:
    rast = [(60.0, 1.0), (62.0, 1.0), (63.5, 1.0), (65.0, 1.0)]  # C D E-half-flat F
    assert [q for q, _ in melody.steps(rast)] == [4, 3, 3]
    assert "mpu4u3u3" in melody.words(melody.steps(rast))


def test_a_quarter_tone_is_searched_as_its_western_readings() -> None:
    """A jins typed as it sounds finds the line a reader wrote of it, with
    the half-flat kept or lost, whole; a line of no such reading does not."""
    rast = [(4, 0), (3, 0), (3, 0)]  # C D E-half-flat F
    assert melody.turns(rast) == [(0,), (0,), (0, -1, 1), (0,)]
    assert melody.query_words(rast, rhythm=False) == [
        "mpu4u3u3",
        "mpu4u2u4",  # E flat
        "mpu4u4u2",  # E
    ]
    flat, natural = [(4, 0), (2, 0), (4, 0)], [(2, 0), (4, 0), (4, 0), (2, 0)]
    assert melody.align(rast, flat, rhythm=False) == 1.0
    assert melody.align(rast, natural, rhythm=False) == 1.0
    assert melody.align(rast, [(4, 0), (4, 0), (4, 0)], rhythm=False) < 1.0
    # from the half-flat, the Western notes are the odd ones: it is the first
    assert melody.turns([(3, 0), (4, 0), (4, 0)]) == [(0, -1, 1), (0,), (0,), (0,)]
    # a Western line is as before: one reading, its own words
    tune = melody.steps(TUNE)
    assert set(melody.turns(tune)) == {(0,)}
    assert set(melody.query_words(tune)) == set(melody.words(tune))


def test_a_rest_lengthens_the_note_before_it() -> None:
    assert melody.steps([(60.0, 1.0), (None, 1.0), (62.0, 1.0), (64.0, 2.0)]) == [
        (4, -1),
        (4, 1),
    ]


def test_a_misread_note_spoils_only_the_words_that_hold_it() -> None:
    misread = list(TUNE)
    misread[6] = (66.0, 1.0)
    a = set(melody.words(melody.steps(TUNE)))
    b = set(melody.words(melody.steps(misread)))
    assert a & b and a != b
    assert melody.align(melody.steps(TUNE), melody.steps(misread)) > 0.6
    assert melody.align(melody.steps(TUNE), melody.steps(TUNE)) == 1.0
    other = [(60.0, 1.0), (59.0, 1.0), (57.0, 1.0), (55.0, 1.0), (53.0, 1.0)]
    assert melody.align(melody.steps(TUNE), melody.steps(other)) < 0.3


def test_a_wide_leap_breaks_the_line() -> None:
    assert melody.steps([(60.0, 1.0), (62.0, 1.0), (98.0, 1.0), (100.0, 1.0)]) == [
        (4, 0),
        (4, 0),
    ]


def _note(
    pitch: str, length: int, voice: int = 1, staff: int = 1, extra: str = ""
) -> str:
    """A MusicXML note: ``pitch`` is a step, an alter and an octave ("E-0.54")
    or "rest"; ``extra`` goes inside it (a chord, a tie, a grace mark)."""
    if pitch == "rest":
        what = "<rest/>"
    else:
        alter = f"<alter>{pitch[1:-1]}</alter>" if len(pitch) > 2 else ""
        what = (
            f"<pitch><step>{pitch[0]}</step>{alter}<octave>{pitch[-1]}</octave></pitch>"
        )
    took = f"<duration>{length}</duration>" if length else ""
    return (
        f"<note>{extra}{what}{took}<voice>{voice}</voice><staff>{staff}</staff></note>"
    )


M2 = '<measure number="2">'
XML = (
    '<?xml version="1.0"?><score-partwise><part id="P1"><measure number="1">'
    "<attributes><divisions>2</divisions></attributes>"
    + _note("C4", 2)
    + _note("E4", 2, extra="<chord/>")
    + _note("A4", 0, extra="<grace/>")
    + _note("E-0.54", 2, extra='<tie type="start"/>')
    + _note("C3", 4, voice=5, staff=2)
    + "</measure>"
    + M2
    + _note("E-0.54", 2, extra='<tie type="stop"/>')
    + _note("rest", 2)
    + _note("G4", 2, voice=2)
    + "</measure></part></score-partwise>"
)


def test_a_reading_becomes_its_top_line() -> None:
    assert melody.from_musicxml(XML) == [(64.0, 1.0), (63.5, 2.0), (None, 1.0)]
    assert melody.text([(60.0, 1.0)]) == ""


def test_divisions_of_nought_keep_the_ones_before() -> None:
    xml = XML.replace(M2, M2 + "<attributes><divisions>0</divisions></attributes>")
    assert melody.from_musicxml(xml) == melody.from_musicxml(XML)
