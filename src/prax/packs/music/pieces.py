"""The pieces a book of notation prints, by their titles (plan item AZ 3):
which maqam each is in, as a fact of the graph.

A method or a collection prints a piece's title above its staves ("Sama'i
Saba", "Mowachaha maqam Rast", "مقدمة موسيقية من نغم السوزناك"), and the
title names the maqam. The notation step reads each staff as a figure of
its own, so a piece of four khanas is a dozen figures under one title: the
fact is the piece's, ``musical_work in_mode musical_mode``, sourced to the
book, with the title line as its quote. No model: the books read on
2026-12-13 were extracted from their first 9,000 tokens, of some 120,000,
most of them the vision model's descriptions of figures.

A title is a line of a text chunk that comes just before a figure read into
MusicXML (``titles``), with the lexicon's ``maqamat`` and ``title_words``
(``Names``): a maqam's name after a form word anywhere in a line of
``MAX_WORDS``, or as the second word of a line of ``SHORT`` words, the first
then the form as a reading spelled it ("سكاين عشاق" for "سماعي عشاق"). A
line that names two maqamat, or ends as a sentence does, is not a title.
The transliterated line is the work's name where the chunk has one, else
the Arabic.

The ``pieces`` pass of ``prax maintain`` (``backfill``) reads the documents
holding a read figure whose domain set takes ``in_mode``, again when their
text, the count of their read figures or ``VERSION`` changed (``meta.pieces``),
and makes the facts it finds there the ones live from ``PRODUCER``. It keeps
the refs of the read figures under each title (``meta.pieces.figures``, by
the work's name), so a melody search can keep to a maqam's pieces
(``figures_in``): through the facts live now, whoever stated them, so a
person's correction of a piece's maqam moves its figures with it.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from prax import store
from prax.graph import ontology

VERSION = 2  # 2: the figures under each title kept (meta.pieces.figures)
PRODUCER = "titles"  # the producer and run of what a piece's title says
MAX_WORDS = 12  # a title's words at most; a longer line is prose
SHORT = 4  # a line this short whose second word is a maqam is a title
_REL = ("musical_work", "in_mode", "musical_mode")

# letters a reading writes in several ways (Persian and Urdu forms, the
# hamza seats, taa marbuta), folded to one before matching
_LETTERS = str.maketrans(
    {
        "ی": "ي",
        "ى": "ي",
        "ک": "ك",
        "گ": "ك",
        "ہ": "ه",
        "ۀ": "ه",
        "ة": "ه",
        "أ": "ا",
        "إ": "ا",
        "آ": "ا",
        "ٱ": "ا",
        "ـ": "",
    }
)
_APOSTROPHES = re.compile(r"['’ʿʾ`ʻ]")
_WORD = re.compile(r"[^\W\d_]+")
_ARTICLES = frozenset({"al", "el", "as", "ash", "ad", "an", "ar", "az", "es", "ul"})
_LATIN = re.compile(r"[A-Za-z]")
# what a line carries that is not its name: a footnote's mark, a tempo, a
# fraction of a time signature, a number in either set of digits
_MARKS = re.compile(
    r"<sup>.*?</sup>|\$[^$]*\$|^\s*\(\s*[\d٠-٩۰-۹]+\s*\)|[|=]|[\d٠-٩۰-۹]+",
)
_SENTENCE = re.compile(r"[.،؛:!?]\s*$")


def fold(text: str) -> list[str]:
    """``text`` as the words a name is matched on: accents and marks gone,
    lower case, Arabic letter forms folded, an article dropped (``al``, or
    ``ال`` before a word of three letters more)."""
    plain = unicodedata.normalize("NFKD", text.translate(_LETTERS))
    plain = "".join(ch for ch in plain if not unicodedata.combining(ch))
    plain = _APOSTROPHES.sub("", plain).lower()
    out = []
    for w in _WORD.findall(plain):
        if w in _ARTICLES:
            continue
        if w.startswith("ال") and len(w) > 4:
            w = w[2:]
        out.append(w)
    return out


@dataclass(frozen=True)
class Names:
    """The lexicon's words, folded: each maqam's spellings (longest first),
    and the words a title puts before a maqam's name."""

    spellings: tuple[tuple[tuple[str, ...], str], ...]
    mode: frozenset[str]
    form: frozenset[str]

    @classmethod
    def of(
        cls, maqamat: Mapping[str, Iterable[str]], words: Mapping[str, Iterable[str]]
    ) -> Names:
        spelled = {
            tuple(fold(s)): str(name) for name, ss in maqamat.items() for s in ss
        }
        ordered = sorted(spelled.items(), key=lambda kv: -len(kv[0]))
        return cls(
            spellings=tuple((k, v) for k, v in ordered if k),
            mode=frozenset(w for s in words.get("mode") or () for w in fold(s)),
            form=frozenset(w for s in words.get("form") or () for w in fold(s)),
        )

    def named(self, words: Sequence[str]) -> list[tuple[int, str]]:
        """The maqamat ``words`` name: ``(index, maqam)``, the longest
        spelling at each place, none overlapping."""
        found = []
        i = 0
        while i < len(words):
            for spelling, name in self.spellings:
                if tuple(words[i : i + len(spelling)]) == spelling:
                    found.append((i, name))
                    i += len(spelling)
                    break
            else:
                i += 1
        return found


def names() -> Names:
    """The current lexicon's ``Names``."""
    lex = ontology.lexicon()
    return Names.of(lex.section("maqamat") or {}, lex.section("title_words") or {})


@dataclass(frozen=True)
class Title:
    """A piece's title: the ``line`` as the text prints it (the quote), the
    work's ``name`` (the line without its marks), its ``maqam``, and the
    ``refs`` of the read figures under it."""

    line: str
    name: str
    maqam: str
    refs: tuple[str, ...] = ()


def _clean(line: str) -> str:
    """A title line without its marks: the work's name."""
    return " ".join(_MARKS.sub(" ", line).split()).strip(" -–—/")


def title_of(line: str, words: Names) -> Title | None:
    """The title ``line`` is, or None (the rules are the module's)."""
    clean = _clean(line)
    if not clean or _SENTENCE.search(clean):
        return None
    folded = fold(clean)
    if not folded or len(folded) > MAX_WORDS:
        return None
    found = words.named(folded)
    if len({m for _, m in found}) != 1:
        return None
    first, maqam = found[0]
    after_form = any(w in words.form for w in folded[: found[-1][0]])
    short = len(folded) <= SHORT and first == 1 and folded[0] not in words.mode
    if not (after_form or short):
        return None
    return Title(line=line.strip(), name=clean, maqam=maqam)


def _letters(text: str) -> bool:
    return bool(re.search(r"[^\W\d_]{3}", text))


def titles(chunks: Sequence[Mapping[str, Any]], words: Names) -> list[Title]:
    """The titles of a document's pieces: in each text chunk that comes
    before a figure read into MusicXML (other figures and a chunk with no
    word of three letters, a page's number or a "D.C.", passed over), its
    lines that are a
    title, one a maqam, the first transliterated line where there is one."""
    out: list[Title] = []
    for i, c in enumerate(chunks):
        if (c.get("kind") or "text") != "text" or not _letters(c.get("text") or ""):
            continue
        refs = tuple(
            str(f["data"]["ref"])
            for f in _figures_after(chunks, i)
            if _read(f) and f["data"].get("ref")
        )
        if not refs:
            continue
        best: dict[str, Title] = {}
        for line in (c.get("text") or "").splitlines():
            t = title_of(line, words)
            if t is None:
                continue
            held = best.get(t.maqam)
            if held is None or (_LATIN.search(t.name) and not _LATIN.search(held.name)):
                best[t.maqam] = replace(t, refs=refs)
        out.extend(best.values())
    return out


def _figures_after(
    chunks: Sequence[Mapping[str, Any]], i: int
) -> Iterable[Mapping[str, Any]]:
    """The figures that follow chunk ``i``, up to the next chunk that is
    neither a figure nor without a word."""
    for c in chunks[i + 1 :]:
        if c.get("kind") == "figure":
            yield c
        elif _letters(c.get("text") or ""):
            return


def _read(chunk: Mapping[str, Any]) -> bool:
    """Whether ``chunk`` is a figure the notation step read into MusicXML."""
    if chunk.get("kind") != "figure":
        return False
    mark = (chunk.get("data") or {}).get("notation") or {}
    return bool(mark.get("xml"))


def facts(doc_id: int, found: Iterable[Title]) -> list[store.Stated]:
    """The facts the titles state, sourced to ``doc_id``."""
    src, rel, dst = _REL
    return [
        store.Stated(
            store.Edge(t.name, src, rel, f"maqam {t.maqam}", dst), doc_id, t.line
        )
        for t in found
    ]


def backfill(con: Any) -> dict[str, int]:
    """Read the titles of every document that holds a read figure and is
    due (``meta.pieces``: its text, its count of read figures, ``VERSION``),
    and make them the live facts of ``PRODUCER`` there. A document whose
    domain set does not take ``in_mode`` (no music) is passed over, and
    what it stated before such a set is ended."""
    words = names()
    onto = ontology.current()
    counts = {"documents": 0, "due": 0, "not_music": 0, "titles": 0}
    counts |= {"added": 0, "kept": 0, "refused": 0, "existing": 0, "ended": 0}
    marked = store.marked_documents(con, key="notation", has="xml", stamp="pieces")
    for d in marked:
        counts["documents"] += 1
        meta = d["meta"]
        held = meta.get("pieces") or {}
        music = True
        try:
            onto.for_domains(meta.get("domains") or None).check_edge(*_REL)
        except ValueError:
            music = False
            counts["not_music"] += 1
            if not held:
                continue
        stamp = {"v": VERSION, "text": d["text_hash"], "read": d["marked"]}
        if not music:
            stamp["read"] = 0  # what it stated before is ended
        if {k: held.get(k) for k in stamp} == stamp:
            continue
        counts["due"] += 1
        chunks = store.list_chunks(con, d["doc_id"]) if music else []
        found = titles(chunks, words)
        counts["titles"] += len(found)
        got = store.sync_facts(
            con,
            facts(d["doc_id"], found),
            producer=PRODUCER,
            run=PRODUCER,
            doc=d["doc_id"],
        )
        counts["ended"] += got.ended
        for state in got.states:
            counts[state] = counts.get(state, 0) + 1
        figures: dict[str, list[str]] = {}
        for t in found:
            figures.setdefault(t.name, []).extend(
                r for r in t.refs if r not in figures.get(t.name, ())
            )
        kept = stamp | {"titles": len(found), "figures": figures}
        store.update_meta(con, d["doc_id"], keys={"pieces": kept})
    return counts


def maqam_named(text: str, words: Names) -> str | None:
    """The lexicon's maqam ``text`` names, in any of its spellings, with or
    without a word for a mode before it ("maqam Bayati", "بياتي"), or None."""
    folded = [w for w in fold(text) if w not in words.mode]
    for spelling, name in words.spellings:
        if list(spelling) == folded:
            return name
    return None


def figures_in(con: Any, maqam: str) -> set[str]:
    """The refs of the read figures of the pieces the graph holds
    ``in_mode`` this maqam now: every live fact of it, whoever stated it
    (a title, a person's correction), in documents the viewer may see.
    Each fact's piece is its canonical entity, and its figures are those
    its document keeps under a name that entity answers to
    (``meta.pieces.figures``), so a rename or a merge of the piece keeps
    them. A fact sourced to no document has none. A name the lexicon has
    no maqam for is refused."""
    words = names()
    name = maqam_named(maqam, words)
    if name is None:
        raise ValueError(f"no maqam called {maqam!r} in the music lexicon")
    src, rel, dst = _REL
    held: dict[int, dict[int, set[str]]] = {}
    out: set[str] = set()
    for e in store.edges_into(con, rel, f"maqam {name}", dst):
        doc = e["source_doc"]
        if doc is None:
            continue
        if doc not in held:
            held[doc] = _pieces_of(con, int(doc), src)
        out |= held[doc].get(int(e["src"]), set())
    return out


def _pieces_of(con: Any, doc: int, etype: str) -> dict[int, set[str]]:
    """A document's figures by the canonical entity of the piece they are
    kept under (``meta.pieces.figures``)."""
    kept = (store.get_meta(con, doc).get("pieces") or {}).get("figures") or {}
    out: dict[int, set[str]] = {}
    for work, refs in kept.items():
        entity = store.entity_answering(con, str(work), etype)
        if entity is not None:
            out.setdefault(entity, set()).update(str(r) for r in refs)
    return out
