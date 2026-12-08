"""The readings a model writes into a document's current text: figures,
formulas, a polished transcript, figure references and crops, and an
image described by the vision model.
"""

from __future__ import annotations

from pathlib import Path

from prax.parsers import figures

from .base import ExtractionError


def _figures(
    data: bytes, *, filename: str | None = None, previous: str | None = None
) -> str:
    """The vision model's reading of every figure the text references,
    written under each; needs the document parsed first."""
    if not previous:
        raise ExtractionError("no text to put readings in: parse the document first")
    return figures.describe(data, previous)


def _formulas(
    data: bytes, *, filename: str | None = None, previous: str | None = None
) -> str:
    """A reading in words under every display equation of the current
    text (``prax.parsers.formulas``); the original is not needed."""
    from prax.parsers import formulas

    if not previous:
        raise ExtractionError("no text to read the formulas of")
    return formulas.describe(previous)


def _polish(
    data: bytes, *, filename: str | None = None, previous: str | None = None
) -> str:
    """The transcript paragraphs of the current text punctuated
    (``prax.parsers.polish``); the original is not needed."""
    from prax.parsers import polish

    if not previous:
        raise ExtractionError("no text to polish: parse the document first")
    text, _counts = polish.polish(previous)
    return text


def _polish_model() -> str:
    from prax import models

    spec = models.resolve("polish")
    return spec.name if spec is not None else "none"


def _formulas_model() -> str:
    from prax.parsers import formulas

    return formulas.model_name()


def _figures_model() -> str:
    from prax.parsers import vision

    return vision.model_name()


def _figure_refs(
    data: bytes, *, filename: str | None = None, previous: str | None = None
) -> str:
    """The original's figures referenced in the current text, nothing else
    changed: the retroactive pass over a library parsed before figures
    were found, without re-reading the pages."""
    if not previous:
        raise ExtractionError("no text to put the figures in: parse the document first")
    return figures.add_refs(data, previous)


def _outline(
    data: bytes, *, filename: str | None = None, previous: str | None = None
) -> str:
    """The current text's headings set by the PDF's outline (its
    bookmarks), nothing else read again: ``prax.parsers.outline``. A PDF
    without an outline, or with one its text does not match, gives the
    text back as it was."""
    from prax.parsers import outline
    from prax.parsers.pdf import _pymupdf_open

    if not previous:
        raise ExtractionError(
            "no text to set the headings of: parse the document first"
        )
    with _pymupdf_open(data) as doc:
        toc = outline.entries(doc)
    return outline.apply(previous, toc)


def has_outline(source: bytes | Path) -> bool:
    """Whether a PDF carries an outline of ``outline.MIN_ENTRIES`` or more,
    which the door reads before it asks for the reading. ``source`` is the
    PDF's bytes or its path; the door passes the path, so MuPDF reads the
    outline from the file rather than a copy of a whole book in the door's
    memory (review of 2026-12-05, G3)."""
    from prax.parsers import outline
    from prax.parsers.pdf import _pymupdf_open

    try:
        with _pymupdf_open(source) as doc:
            return len(outline.entries(doc)) >= outline.MIN_ENTRIES
    except Exception:  # noqa: BLE001 - MuPDF's errors: no outline to read
        return False


def _figure_crops(
    data: bytes, *, filename: str | None = None, previous: str | None = None
) -> str:
    """The picture a caption claims, rendered off the page, where no
    extractor could pull an image object out: a plot drawn with vector
    paths is not an image object, and more than half the store's figure
    chunks were captions with nothing behind them."""
    if not previous:
        raise ExtractionError(
            "no text to put the pictures in: parse the document first"
        )
    return figures.add_crops(data, previous)


def _vision(
    data: bytes, *, filename: str | None = None, previous: str | None = None
) -> str:
    from prax.parsers import vision

    return vision.describe(data, filename=filename, previous=previous)


def _claude_vision(data: bytes, *, filename: str | None = None) -> str:
    from prax.parsers import vision

    return vision.describe(data, filename=filename, claude_only=True)


def _vision_model() -> str:
    from prax.parsers import vision

    return vision.model_name()
