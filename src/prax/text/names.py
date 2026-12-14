"""The shape of a name for matching: two names are candidates for one thing
when their keys are equal (``normalize``). Case, accents, punctuation and a
name's suffixes (Jr., PhD) do not count, nor, for a thing rather than a
person, a trailing plural ``s``. Nor do the forms one letter of the Arabic
script is written in (``LETTERS``) and its article ``ال`` (``unprefixed``).

Entity resolution builds its tiers on it (``prax.graph.resolution``) and
the store's review lists read it (a merge that narrows a name); it
imports nothing of prax, like the rest of ``prax.text``.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "phd", "dr", "prof"}
_PUNCT = re.compile(r"[^\w\s]")
_SPACES = re.compile(r"\s+")

# Letters written in several ways, folded to one before a name is keyed: the
# Persian and Urdu forms of the Arabic script's ya, kaf and ha, the seats of
# hamza on alif, taa marbuta, the tatweel that only stretches a word, and
# Turkish dotless i, which no decomposition takes to i ("Karcığar"). Not
# Persian gaf (گ) to kaf: they are two sounds, and "گرد" is not "کرد".
LETTERS = str.maketrans(
    {
        "ی": "ي",
        "ى": "ي",
        "ک": "ك",
        "ہ": "ه",
        "ۀ": "ه",
        "ة": "ه",
        "أ": "ا",
        "إ": "ا",
        "آ": "ا",
        "ٱ": "ا",
        "ـ": "",
        "ı": "i",
    }
)
_AL = "ال"


def plain(text: str) -> str:
    """``text`` with ``LETTERS`` folded and accents and marks taken off
    (NFKD, combining characters dropped); case and punctuation kept."""
    if text.isascii():  # ASCII has none of them: the same text
        return text
    s = unicodedata.normalize("NFKD", text.translate(LETTERS))
    return "".join(ch for ch in s if not unicodedata.combining(ch))


def unprefixed(word: str) -> str:
    """An Arabic-script word without its article ``ال``, when three letters
    at least are left ("القاهرة" -> "قاهرة"; "الله" stays). The Latin
    "al-" and "el" are kept: "El Paso" is not "Paso"."""
    return word[2:] if word.startswith(_AL) and len(word) > 4 else word


def normalize(name: str, *, plural: bool = True) -> str:
    """Case-, accent- and punctuation-insensitive key; Arabic letter forms
    and article folded (``plain``, ``unprefixed``); name suffixes dropped;
    with ``plural`` a trailing ``s`` on the last word is dropped too (for
    concepts and methods, never for people)."""
    s = _PUNCT.sub(" ", plain(name).lower())
    words = [unprefixed(w) for w in _SPACES.split(s) if w and w not in SUFFIXES]
    if plural and words and len(words[-1]) > 4 and words[-1].endswith("s"):
        words[-1] = words[-1][:-1]
    return " ".join(words)


def words(name: str, *, plural: bool = True) -> list[str]:
    """``normalize``'s key as its words."""
    return [w for w in _SPACES.split(normalize(name, plural=plural)) if w]


# ------------------------------------------------ one name in two spellings
# "equalisation" and "equalization", "Carbon 2" and "Carbon2": normalizing
# leaves them two keys, and nothing about them says two things (AV, the
# BWS survey of 2026-11-17). The spellings are the lexicon's (``spelling``)
# and are passed in; only a common name is respelled, since a proper
# name's spelling is its owner's.

_GLUED = re.compile(r"(?<=[a-z]) (?=\d)")


@dataclass(frozen=True)
class Spellings:
    """British forms and the American ones they are keyed as: whole words
    first, then a word's ending, the longest ending that fits."""

    words: dict[str, str] = field(default_factory=dict)
    endings: tuple[tuple[str, str], ...] = ()

    def word(self, w: str) -> str:
        if w in self.words:
            return self.words[w]
        for old, new in self.endings:
            if w.endswith(old) and len(w) > len(old) + 1:
                return w[: -len(old)] + new
        return w


def variant(key: str, spellings: Spellings | None = None) -> str:
    """A ``normalize`` key with a letter and the number after it written
    together ("carbon 2" -> "carbon2") and, given ``spellings``, each word
    in its American form."""
    if spellings is not None:
        key = " ".join(spellings.word(w) for w in key.split(" "))
    return _GLUED.sub("", key)


# -------------------------------------------------- names written nearly alike
# A name written two ways that normalizing does not join: a paper cited as
# "…: an overview" and "… - an overview", "onWeb" and "on Web", a word
# missing an article. Character 3-grams, MinHash with locality-sensitive
# hashing to find the pairs worth comparing, then their Jaccard. Graphiti
# merges at 0.9 outright; here a pair is only proposed, and never when the
# numbers in the two names differ: the 17th and the 20th ISMIR, ICASSP 2012
# and 2018 and "Part 2" are other things (2026-10-03, on the library).

NEAR_JACCARD = 0.9
NEAR_MIN_CHARS = 6  # a short name's 3-grams say too little
_PERMS, _BANDS = 32, 8
_DIGITS = re.compile(r"\d+")


def _shingles(s: str) -> set[str]:
    s = f" {s} "
    return {s[i : i + 3] for i in range(len(s) - 2)}


def same_numbers(a: str, b: str) -> bool:
    """Whether two names hold the same numbers: an edition, a year, a part
    or a version written in one and not the other makes them two things."""
    return set(_DIGITS.findall(normalize(a))) == set(_DIGITS.findall(normalize(b)))


def near_pairs(
    items: list[tuple[int, str]], *, threshold: float = NEAR_JACCARD
) -> list[tuple[int, int, float]]:
    """``(id, id, jaccard)``, the smaller id first, highest first: the
    names written nearly alike (3-gram Jaccard of ``threshold`` or more)
    that are not equal once normalized and hold the same numbers. A few
    seconds for ten thousand names."""
    import hashlib

    keys = [i.to_bytes(4, "little") for i in range(_PERMS)]
    rows = _PERMS // _BANDS
    norm: dict[int, str] = {}
    grams: dict[int, set[str]] = {}
    buckets: dict[tuple[int, tuple[int, ...]], list[int]] = {}
    for ident, name in items:
        n = normalize(name)
        if len(n) < NEAR_MIN_CHARS:
            continue
        norm[ident] = n
        grams[ident] = _shingles(n)
        coded = [g.encode() for g in grams[ident]]
        signature = [
            min(
                int.from_bytes(
                    hashlib.blake2b(g, digest_size=8, key=k).digest(), "little"
                )
                for g in coded
            )
            for k in keys
        ]
        for b in range(_BANDS):
            buckets.setdefault(
                (b, tuple(signature[b * rows : (b + 1) * rows])), []
            ).append(ident)
    seen: set[tuple[int, int]] = set()
    out: list[tuple[int, int, float]] = []
    for members in buckets.values():
        if len(members) < 2 or len(members) > 50:  # a crowded bucket is noise
            continue
        for x in range(len(members)):
            for y in range(x + 1, len(members)):
                a, b = sorted((members[x], members[y]))
                if (a, b) in seen:
                    continue
                seen.add((a, b))
                if norm[a] == norm[b]:
                    continue  # equal once normalized: the sure tier's
                if set(_DIGITS.findall(norm[a])) != set(_DIGITS.findall(norm[b])):
                    continue  # another edition, year or part
                j = len(grams[a] & grams[b]) / len(grams[a] | grams[b])
                if j >= threshold:
                    out.append((a, b, round(j, 4)))
    return sorted(out, key=lambda t: -t[2])
