"""What the steps ask of a capture's life after it arrives: which
documents want a title or a summary in the library's language
(``titles_needed``, ``summaries_needed``), and which reading the door asks
for next once a parse has landed (``follow_ups``), only from a model that
costs nothing and is free.

The in-process runner that once took a capture through parse, title,
extract and embed on the door (``process_captures`` and its passes) is
gone (2026-09-30): the worker's steps (``prax.steps``) do that work,
and nothing called it but its own test.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Mapping
from typing import Any

from prax import config, models, store
from prax.parsers import figures, quality
from prax.text import language
from prax.writing import summaries, titles

log = logging.getLogger("prax.pipeline")

# ---------------------------------------------------------------- titles


def file_name(doc: Mapping[str, Any]) -> str | None:
    z = (doc["meta"] or {}).get("zotero") or {}
    got: str | None = z.get("filename") or doc["title"]
    return got


def summaries_needed(
    con: sqlite3.Connection,
    *,
    ids: list[int] | None = None,
    untried_only: bool = False,
) -> list[tuple[int, str]]:
    """``(doc_id, lang)`` for the documents whose summary is not in the
    language the document field is written in.

    The language is read from ``meta.summary_lang``, which the extraction
    writes and the ``languages`` pass of ``prax maintain`` fills in for
    the summaries written before it existed. A summary nobody has
    detected yet is not handed out: detecting it is free and belongs to
    that pass, not to a model call.

    A translation already made but not good enough to keep is asked for
    again, from the original ``meta.summaries`` held on to. That is what
    makes the check worth tightening: a model that handed the prompt's
    labels back with the answer (2026-09-24) is corrected by improving
    ``summaries.acceptable`` and running the pass, not by repairing rows.
    It cannot loop — a second refusal is the worker's, which writes
    ``meta.summary_tried``.

    With ``untried_only`` the documents a translation already failed on
    are left out, as a guess costs a model call; a pass that wants them
    again clears ``meta.summary_tried``.
    """
    lang = language.canonical()
    # two narrow questions rather than one pass over every summary: this
    # runs on every hand-out, and a worker asks every twenty seconds
    out = store.summaries_in_other_languages(
        con, lang, untried_only=untried_only, ids=ids
    )
    # and the ones a translation has already been made for, which are only
    # the documents this pass has touched
    for doc_id, summary, held in store.translated_summaries(
        con, lang, untried_only=untried_only, ids=ids
    ):
        native = summaries.native(held, lang)
        if native is not None and summaries.acceptable(summary, native[1]):
            out.append((doc_id, native[0]))  # translated, but not usably
    return sorted(out)


def titles_needed(
    con: sqlite3.Connection,
    *,
    reasons: tuple[str, ...] = (
        "empty",
        "filename",
        "identifier",
        "zotero-auto",
        "caps",
    ),
    ids: list[int] | None = None,
    untried_only: bool = False,
) -> list[tuple[int, str]]:
    """``(doc_id, why)`` for the documents whose title is not one. With
    ``untried_only`` (the pipeline) documents a guess already failed on,
    and documents without text, are left out: a guess costs a model call."""
    out = []
    # a title many documents carry is the reason only where it was asked
    # for: the watched titles step asks, and names it to the model
    shared = store.shared_titles(con) if "shared" in reasons else set()
    # a guess that failed before, or nothing to guess from, is left out by
    # the titles step's stamp (``store.STAMPS``)
    for r in store.title_rows(con, ids, untried_only=untried_only):
        meta = r["meta"]
        why = titles.needs_title(r["title"], meta)
        if (
            why is None
            and r["title"] in shared
            and meta.get("title_source") in (None, "zotero")
        ):
            why = "shared"
        if why in reasons:
            out.append((r["id"], why))
    return out


# ------------------------------------------------- the readings the door asks for
# The edges of the process graph: after a parse lands, what the door asks
# the worker to read next, on its own — only from a model that costs
# nothing (a local server), never over a request still waiting, one at a
# time (a document has one reading slot; the next is placed when this one
# lands). Both roads into the library call this: a capture parsed inline
# at ingest, and a parse posted by a worker.


def free(step: str) -> bool:
    """Whether a reading by that step's model costs nothing
    (``ModelSpec.paid``): the readings the door asks for on its own are
    only those. Until 2026-11-07 any OpenAI-shaped model counted as free,
    a priced API among them; four wrappers, one a step each, went on
    2026-11-09 (structure review finding 21)."""
    try:
        spec = models.resolve(step)
    except Exception:  # noqa: BLE001 - a broken prax.yaml is not this step's problem
        return False
    return spec is not None and not spec.paid


# -------------------------------------------------------- the PDF's reader
# A PDF's first text is its text layer (pymupdf4llm), which loses the
# mathematics and, for a scan, is an old OCR's. What reads it better
# depends on what it is, and the door asks for that by itself instead of a
# person asking per document (2026-10-17: thirty-four arXiv papers and
# fourteen scans put right by hand in one night):
#
# - a paper on arXiv: its LaTeX source (``latex-source``), exact and
#   without the card; marker if the source fails;
# - a scan, with an OCR layer or not: marker reading every page itself
#   (``fast-ocr``), its maths as LaTeX;
# - a born-digital PDF that sets formulas in a maths font: marker as it is.
#
# Only for what a person added (``CAPTURE_SOURCES``): an import of a
# thousand papers is a decision about the card, not a follow-up.
#
# What a scan is, and which readers write LaTeX, is the checks' to say
# (``parsers.quality``): the reader choice acts on their findings only.

# the readers whose text this door judges a reader for: the PDF's own layer
FIRST_READ = "pymupdf4llm/"
SOURCE_READ = "latex-source/"


def choose_reader_on() -> bool:
    """``parse.choose_reader`` [``PRAX_CHOOSE_READER``], on by default."""
    return config.flag("parse.choose_reader", "PRAX_CHOOSE_READER", True)


def _tried(meta: Mapping[str, Any]) -> set[str]:
    """The extractors that have read the document already, by name."""
    return {
        str(h.get("extractor") or "").split("/", 1)[0]
        for h in meta.get("parse_history") or []
    }


def source_failed(stamp: str, action: str) -> bool:
    """Whether the reading that landed is the LaTeX source, failing."""
    return stamp.startswith(SOURCE_READ) and action in ("error", "kept", "empty")


def assess(
    con: sqlite3.Connection, doc_id: int
) -> tuple[list[quality.Finding], dict[str, Any] | None]:
    """The checks of the document's current text under the stamp of what
    wrote it (``quality.assess``, stage AO), kept in ``meta.quality``
    with the text's hash; the findings and the original's profile (None
    but for a PDF), which is read from the original only once."""
    doc = store.get_document(con, doc_id)
    if doc is None or not doc.get("text"):
        return [], None
    meta = store.get_meta(con, doc_id)

    def read() -> bytes | None:
        info = store.original_info(con, doc_id)
        try:
            return info["path"].read_bytes() if info else None
        except OSError:
            return None

    got = quality.assess(
        doc["text"],
        stamp=str(meta.get("text_source") or ""),
        mime=doc.get("mime"),
        original=doc.get("hash"),
        meta=meta,
        read=read,
    )
    store.set_quality(
        con,
        doc_id,
        [f.as_dict() for f in got.findings],
        version=quality.VERSION,
        text_hash=str(doc["text_hash"]),
        profile=got.keep,
    )
    return got.findings, got.profile


def choose_reader(
    con: sqlite3.Connection,
    doc_id: int,
    *,
    stamp: str,
    action: str,
    pending: set[str],
    found: list[quality.Finding],
    profile: dict[str, Any] | None,
) -> str | None:
    """The reading a captured PDF should have next for its text (the
    section's comment), asked for and named; None when it has what suits
    it, is not a captured PDF, or the host turned this off. What the
    checks found decides (``found``): a scan read from its OCR layer, or
    maths left as loose symbols, gets marker; a paper on arXiv its source
    first, whatever was found."""
    if not choose_reader_on() or profile is None:
        return None
    meta = store.get_meta(con, doc_id)
    if meta.get("source") not in store.CAPTURE_SOURCES:
        return None
    tried = _tried(meta)
    if {"latex-source", "marker"} & pending:
        return None  # one is on its way
    failed = source_failed(stamp, action)
    if failed and str(meta.get("text_source") or "").startswith(SOURCE_READ):
        # a re-read of the source that failed leaves the source's own text:
        # no marker over it (the review of 2026-10-18)
        return None
    first_text = stamp.startswith(FIRST_READ) and action in ("created", "upgraded")
    if not (failed or first_text):
        return None
    if first_text and "latex-source" not in tried and profile.get("arxiv"):
        try:
            store.request_reading(
                con, doc_id, "latex-source", mode=str(profile["arxiv"]), by="door"
            )
            return "latex-source"
        except ValueError:  # an id the mode refuses costs this reading only
            log.warning("doc %d: no latex-source for %r", doc_id, profile["arxiv"])
    if "marker" in tried:
        return None
    named = quality.fixes(found)
    # the source failing, or a finding the source would have fixed: marker
    # instead, reading every page itself when a finding says the PDF is a scan
    marker = named.get("marker")
    if marker is not None or "latex-source" in named or failed:
        _, mode = quality.reading(marker or quality.Fix("marker"))
        store.request_reading(con, doc_id, "marker", mode=mode, by="door")
        return "marker"
    return None


def follow_ups(
    con: sqlite3.Connection, doc_id: int, *, stamp: str, action: str
) -> str | None:
    """The reading the door places after a text landed under ``stamp``
    with ``action`` (``created``/``upgraded``; nothing after ``same`` or an
    error, but for a source that failed), or None. A captured PDF gets the
    reader that suits it first (``choose_reader``); a video capture with
    an automatic transcript gets the polish first and its frames read once
    that has landed; a marker read or a text from the LaTeX source with
    display equations gets the formula readings; a capture with figures
    nobody has read gets the vision model."""
    # what the document is already waiting for: since migration 21 a
    # reading queues beside the others instead of replacing them, so the
    # door only declines to ask for the same one twice
    pending = {r["extractor"] for r in store.pending_readings(con, doc_id)}
    landed = action in ("created", "upgraded")
    if action == "same" and stamp.startswith(("figure-crops/", "formulas/")):
        # an annotating reading that found nothing to add has still run on
        # this text: checked again, its finding stops naming it (the
        # review of 2026-10-18)
        assess(con, doc_id)
        return None
    if not (landed or source_failed(stamp, action)):
        return None
    # what the checks find in the text the document now holds: kept, and
    # what decides the reader and the crops below
    found, prof = assess(con, doc_id)
    chosen = choose_reader(
        con,
        doc_id,
        stamp=stamp,
        action=action,
        pending=pending,
        found=found,
        profile=prof,
    )
    if chosen is not None:
        return chosen
    if not landed:
        return None
    meta = store.get_meta(con, doc_id)
    video = meta.get("video") or {}
    if (
        video.get("captions") == "asr"
        and not stamp.startswith("polish/")
        and free("polish")
    ):
        if "polish" not in pending:
            store.request_reading(con, doc_id, "polish", by="door")
        return "polish"
    # a PDF whose captions have no picture: the crop pass renders them off
    # the page and runs no model at all, so there is nothing to be free.
    # Never after itself. Asked beside the formulas, not after them: the
    # door asks for one follow-up a text, and the formulas' own stamp never
    # led to the crops (2026-10-17: 438 of 465 figures of a week's papers
    # read from their source or by marker were a caption alone)
    crops = (
        (
            stamp.startswith((*quality.LAYER_READERS, "formulas/"))
            or quality.writes_latex(stamp)
        )
        and "figure-crops" not in pending
        and "figure-crops" in quality.fixes(found)
    )
    if crops:
        store.request_reading(con, doc_id, "figure-crops", by="door")
    # a layout reader ranks headings by font size a window at a time; the
    # PDF's own outline says what the chapters are. Asked beside the rest,
    # no model, a second a book (prax.parsers.outline)
    outline = (
        stamp.startswith(OUTLINE_AFTER)
        and "outline" not in pending
        and _has_outline(con, doc_id)
    )
    if outline:
        store.request_reading(con, doc_id, "outline", by="door")
    if (
        quality.writes_latex(stamp)
        and free("formulas")
        and store.has_unread_formulas(con, doc_id)
    ):
        if "formulas" not in pending:
            store.request_reading(con, doc_id, "formulas", by="door")
        return "formulas"
    if crops:
        return "figure-crops"
    # never the edge whose reading just landed: a model that read none of
    # the figures would be asked for them without end
    if (
        meta.get("source") in store.CAPTURE_SOURCES
        and not stamp.startswith("figures/")
        and free("vision")
    ):
        doc = store.get_document(con, doc_id)
        if doc and any(not r["described_by"] for r in figures.refs(doc["text"])):
            if "figures" not in pending:
                # a talk is found by its words at once; its slides wait
                # behind everything else, fifty of them some ten minutes
                by = store.LATER if video else "door"
                store.request_reading(con, doc_id, "figures", by=by)
            return "figures"
    return "outline" if outline else None


# the texts whose headings the outline sets: the layout readers', the OCR's
# over a scan among them. A LaTeX source and marker set their own
# (measured 2026-11-27: the outline changed nothing in 330 LaTeX-read books)
OUTLINE_AFTER = ("pymupdf4llm/", "pymupdf4llm-ocr/")


def _has_outline(con: sqlite3.Connection, doc_id: int) -> bool:
    """Whether the document is a PDF with an outline worth reading."""
    from prax.parsers import readings

    doc = store.get_document(con, doc_id, max_chars=0)
    if not doc or doc.get("mime") != "application/pdf":
        return False
    path = store.original_file(con, doc["hash"])
    return path.is_file() and readings.has_outline(path)
