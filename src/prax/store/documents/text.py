"""A document's text: registering an original, indexing the text artifact
into chunks, the reference list's links, and the two ingest paths."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from prax import packs
from prax.text import chunking, glyphs, language, mimes

from ..base import (
    _NOW,
    _SURROGATE,
    _TOKEN,
    ASIDE_KINDS,
    NotFound,
    _archive_bytes,
    _committing,
    _guards,
    _read_archive,
    _reading,
    _serialized,
    archive_path,
    check_meta,
    now,
)
from .meta import (
    STAMPS,
    _document_meta,
    _is_indexed,
    _put_meta,
    _refresh_document_field,
    get_meta,
)
from .places import (
    _referenced_private,
    live_photo_clip,
    original_file,
    place_roots_of,
    record_places,
    referenced_kind,
)


def _register(
    con: sqlite3.Connection,
    data: bytes,
    *,
    mime: str,
    title: str | None = None,
    source_url: str | None = None,
    meta: dict[str, Any] | None = None,
    original_path: str | None = None,
) -> dict[str, Any]:
    """Archive the original bytes and insert the document row.

    The hash is of the original bytes. Nothing is parsed or indexed here;
    ``parsed_at`` stays NULL until ``index_text`` runs.
    Returns ``{'doc_id', 'hash', 'created'}``; a known hash is a no-op,
    but for a referenced document, whose bytes the archive now holds.
    """
    digest = _archive_bytes(data)
    row = con.execute(
        "SELECT id, held FROM documents WHERE hash = ?", (digest,)
    ).fetchone()
    if row:
        if not row["held"]:
            con.execute("UPDATE documents SET held = 1 WHERE id = ?", (row["id"],))
        return {"doc_id": row["id"], "hash": digest, "created": False}
    check_meta(meta or {})
    cur = con.execute(
        "INSERT INTO documents (hash, mime, title, source_url, original_path, meta)"
        " VALUES (?,?,?,?,?,?)",
        (digest, mime, title, source_url, original_path, json.dumps(meta or {})),
    )
    return {"doc_id": cur.lastrowid, "hash": digest, "created": True}


register = _serialized(_committing(_register))


@_serialized
def register_references(
    con: sqlite3.Connection,
    root: str,
    entries: list[dict[str, Any]],
    *,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """What a crawl with ``--reference`` saw at ``root`` (the entries of
    ``record_places``, each with an optional ``mime``): every entry is a
    place, and each of a referenced kind (``referenced_kind``) whose hash
    is new becomes a document without its bytes (``held`` 0), titled by
    its file name and given ``meta``. A Live Photo's clip stays a place
    (``live_photo_clip``). Returns the counts (``created``, ``known``,
    ``held_kinds``, ``clips``) and ``documents``, each entry's ``path``
    with its ``doc_id`` and ``created``."""
    refused = set(record_places(con, root, entries)["refused"])
    check_meta(meta or {})
    private = _referenced_private()
    out: dict[str, Any] = {
        "created": 0,
        "known": 0,
        "held_kinds": 0,
        "clips": 0,
        "documents": [],
        "refused": sorted(refused),
    }
    made: list[int] = []
    for e in entries:
        path, digest = str(e["path"]), str(e["sha256"]).lower()
        if path in refused:
            continue
        name = path.rsplit("/", 1)[-1]
        mime = str(e.get("mime") or "")
        if not mime or mime == "application/octet-stream":
            mime = mimes.of_name(name)
        if not referenced_kind(mime):
            out["held_kinds"] += 1
            continue
        if live_photo_clip(con, root, path):
            out["clips"] += 1
            continue
        row = con.execute(
            "SELECT id FROM documents WHERE hash = ?", (digest,)
        ).fetchone()
        if row is not None:
            out["known"] += 1
            out["documents"].append(
                {"path": path, "doc_id": row["id"], "created": False}
            )
            continue
        made_meta = dict(meta or {})
        state = None
        if private:
            # suspected, not personal: a person releases it or confirms it
            state = "suspected"
            _suspected(
                made_meta, [f"referenced: {mime.split('/')[0]}"], "rules", read=False
            )
        cur = con.execute(
            "INSERT INTO documents"
            " (hash, mime, title, original_path, meta, held, sensitivity)"
            " VALUES (?, ?, ?, ?, ?, 0, ?)",
            (digest, mime, name, name, json.dumps(made_meta), state),
        )
        doc_id = int(cur.lastrowid or 0)
        made.append(doc_id)
        _refresh_document_field(con, doc_id)
        out["created"] += 1
        out["documents"].append({"path": path, "doc_id": doc_id, "created": True})
    con.commit()
    for doc_id in made:
        # no text to read: the rules look at its name and where it lies
        suspect(con, doc_id, "")
    return out


# The marks a step leaves when it read a document's text and got nothing
# (``step_tried``): the step passes the document by until the text
# changes, and a new text clears them. Until 2026-11-07 none was cleared, so
# a scan that failed on its OCR layer was never asked again after marker
# read it properly (the structure review of that day).
TRIED_ON_TEXT = tuple(s.key for s in STAMPS.values() if s.tried)


def _index_text(
    con: sqlite3.Connection,
    doc_id: int,
    text: str,
    *,
    text_source: str | None = None,
) -> dict[str, Any]:
    """Store parsed text as its own artifact, (re)build chunks and FTS rows.

    ``text_source`` names what produced the text (an extractor stamp such as
    ``"pymupdf4llm/0.0.27"`` or ``"zotero-ft-cache"``) and is written to
    ``meta.text_source`` in the same transaction. So is ``meta.lang``, the
    language the text is in (``prax.text.language``), which nothing recorded
    before and every side of retrieval had to guess.
    """
    exists = con.execute(
        "SELECT text_hash FROM documents WHERE id = ?", (doc_id,)
    ).fetchone()
    if exists is None:
        raise NotFound(f"no such document: {doc_id}")
    text = _cleaned(text)
    data = text.encode("utf-8")
    text_hash = _archive_bytes(data)
    n_chunks = _write_chunks(con, doc_id, text)
    con.execute(
        f"UPDATE documents SET text_hash = ?, text_len = ?, parsed_at = {_NOW}"
        " WHERE id = ?",
        (text_hash, len(text), doc_id),
    )
    if exists["text_hash"] and exists["text_hash"] != text_hash:
        # a step that failed on the old text may do better on this one
        con.execute(
            "UPDATE documents SET meta = json_remove(meta, "
            + ", ".join(f"'$.{k}'" for k in TRIED_ON_TEXT)
            + ") WHERE id = ? AND meta IS NOT NULL",
            (doc_id,),
        )
    if text_source is not None:
        con.execute(
            "UPDATE documents SET meta = json_set(COALESCE(meta, '{}'),"
            " '$.text_source', ?) WHERE id = ?",
            (text_source, doc_id),
        )
    lang = language.detect(text)
    if lang:
        con.execute(
            "UPDATE documents SET meta = json_set(COALESCE(meta, '{}'),"
            " '$.lang', ?) WHERE id = ?",
            (lang, doc_id),
        )
    _refresh_document_field(con, doc_id)
    # a bank statement from the NAS is closed off as it lands (stage V)
    _suspect(con, doc_id, text)
    return {"doc_id": doc_id, "text_hash": text_hash, "n_chunks": n_chunks}


index_text = _serialized(_committing(_index_text))


def _cleaned(text: str) -> str:
    """What every text goes through before it is stored: NUL bytes
    (pdftotext emits them for some page numbers) truncate SQLite's text
    functions and the FTS tokenizer; lone surrogates (MuPDF, broken fonts)
    cannot be encoded at all — neither carries content; ligature and
    Symbol-font code points become the letters they stand for
    (``prax.text.glyphs``)."""
    return glyphs.clean(_SURROGATE.sub("�", text.replace("\x00", "")))


@_serialized
def fill_text_lengths(con: sqlite3.Connection, *, limit: int | None = None) -> int:
    """``documents.text_len`` for the rows indexed before the column (NULL
    with an artifact): each artifact read once. Returns how many were
    filled."""
    sql = (
        "SELECT id, text_hash FROM documents WHERE text_hash IS NOT NULL"
        " AND text_len IS NULL ORDER BY id"
    )
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    rows = con.execute(sql).fetchall()
    for r in rows:
        try:
            n = len(_read_archive(r["text_hash"]).decode("utf-8"))
        except OSError:  # an artifact gone from the archive: heal's business
            continue
        con.execute("UPDATE documents SET text_len = ? WHERE id = ?", (n, r["id"]))
    con.commit()
    return len(rows)


def text_unchanged(con: sqlite3.Connection, doc_id: int, text: str) -> bool:
    """Whether ``text`` is byte for byte the document's current artifact
    (after the same cleaning ``index_text`` applies)."""
    row = con.execute(
        "SELECT text_hash FROM documents WHERE id = ?", (doc_id,)
    ).fetchone()
    if row is None or not row["text_hash"]:
        return False
    digest = hashlib.sha256(_cleaned(text).encode("utf-8")).hexdigest()
    got: bool = digest == row["text_hash"]
    return got


@_serialized
def set_text_source(con: sqlite3.Connection, doc_id: int, stamp: str) -> None:
    """Record which extractor the current text is from, text untouched."""
    con.execute(
        "UPDATE documents SET meta = json_set(COALESCE(meta, '{}'),"
        " '$.text_source', ?) WHERE id = ?",
        (stamp, doc_id),
    )
    con.commit()


# where chunks handed to another document wait for its text: far below the
# -1, -2… that _write_chunks parks the rows it keeps at, since seq is unique
# per document
_ADOPTED = -1_000_000_000


def _adopt_chunks(
    con: sqlite3.Connection, from_doc: int, start: int, end: int, to_doc: int
) -> int:
    """Hand ``to_doc`` the chunks of ``from_doc`` that start in
    ``[start, end)`` of its text, ids and vectors with them, before
    ``to_doc``'s text is indexed: ``_write_chunks`` then keeps each one
    whose text it finds again and rewrites its place (a page split by the
    door, ``store.split_page``). Returns how many moved."""
    moved = [
        int(r[0])
        for r in con.execute(
            "SELECT id FROM chunks WHERE doc_id = ?"
            " AND CAST(json_extract(locator, '$.char_start') AS INTEGER) >= ?"
            " AND CAST(json_extract(locator, '$.char_start') AS INTEGER) < ?",
            (from_doc, start, end),
        )
    ]
    con.executemany(
        "UPDATE chunks SET doc_id = ?, seq = ? WHERE id = ?",
        [(to_doc, _ADOPTED - n, cid) for n, cid in enumerate(moved)],
    )
    return len(moved)


_Row = tuple[str, str, str, str, str | None]


def _carry_marks(con: sqlite3.Connection, doc_id: int, rows: list[_Row]) -> list[_Row]:
    """The new rows with the packs' marks of the old chunks put back
    (``set_chunk_marks``). A mark goes to a new chunk of its kind whose
    ``data`` holds, under the key its pack says the mark is made of
    (its ``ChunkMark.field``), the value its ``sha`` was made of: the same
    figure's ref, the same formula's LaTeX, whatever else changed around
    it. Any other value that happens to be equal (a tag that reads like
    another formula's LaTeX) carries nothing (the review of 2026-12-13)."""
    made_of = {k: packs.chunk_mark(k).field for k in packs.chunk_mark_keys()}
    # (kind, key) -> sha -> the mark
    held: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for r in con.execute(
        "SELECT kind, data FROM chunks WHERE doc_id = ? AND instr(data, ?)",
        (doc_id, '"sha"'),
    ):
        data = json.loads(r["data"])
        for k in made_of:
            m = data.get(k) if isinstance(data, dict) else None
            if isinstance(m, dict) and m.get("sha"):
                held.setdefault((r["kind"], k), {})[str(m["sha"])] = m
    if not held:
        return rows
    out = []
    for row in rows:
        if row[4]:
            data = json.loads(row[4])
            got = {}
            for k, f in made_of.items():
                by_sha = held.get((row[1], k))
                v = data.get(f) if isinstance(data, dict) else None
                if by_sha and isinstance(v, str):
                    m = by_sha.get(hashlib.sha256(v.encode("utf-8")).hexdigest())
                    if m is not None:
                        got[k] = m
            if got:
                row = (*row[:4], json.dumps({**data, **got}))
        out.append(row)
    return out


def _write_chunks(con: sqlite3.Connection, doc_id: int, text: str) -> int:
    """Replace a document's chunks with structure-aware ones (prax.text.chunking).

    A chunk whose text is unchanged keeps its id, and with it its vector
    (``chunk_embeddings`` is keyed by the id): a re-read that adds a figure
    or fixes a page re-embeds the chunks that changed, not the document.
    The others are deleted — their embedding rows cascade away; the index
    keeps stale keys that queries filter out and ``compact_vectors()``
    removes — and the new ones inserted. A pack's marks go with what they
    were made of (``_carry_marks``)."""
    rows = _carry_marks(con, doc_id, chunking.rows(chunking.chunk(text)))
    old: dict[str, int] = {}
    for r in con.execute("SELECT id, text FROM chunks WHERE doc_id = ?", (doc_id,)):
        old.setdefault(r["text"], r["id"])
    kept: dict[int, int] = {}  # new seq -> old id
    used: set[int] = set()
    for i, r in enumerate(rows):
        oid = old.get(r[0])
        if oid is not None and oid not in used:
            kept[i] = oid
            used.add(oid)
    if used:
        marks = ",".join("?" * len(used))
        con.execute(
            f"DELETE FROM chunks WHERE doc_id = ? AND id NOT IN ({marks})",
            (doc_id, *used),
        )
        # seq is unique per document: park the kept rows below zero first
        con.executemany(
            "UPDATE chunks SET seq = ? WHERE id = ?",
            [(-(i + 1), oid) for i, oid in kept.items()],
        )
    else:
        con.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
    con.executemany(
        "INSERT INTO chunks (doc_id, seq, text, kind, locator, heading, data)"
        " VALUES (?,?,?,?,?,?,?)",
        [(doc_id, i, *r) for i, r in enumerate(rows) if i not in kept],
    )
    con.executemany(
        "UPDATE chunks SET seq = ?, kind = ?, locator = ?, heading = ?, data = ?"
        " WHERE id = ?",
        [(i, *rows[i][1:], oid) for i, oid in kept.items()],
    )
    # a kept chunk that became a kind the search sets aside gives up its
    # vector (the bookkeeping row; the index key is filtered until compacted)
    aside = [oid for i, oid in kept.items() if rows[i][1] in ASIDE_KINDS]
    if aside:
        con.executemany(
            "DELETE FROM chunk_embeddings WHERE chunk_id = ?", [(o,) for o in aside]
        )
    return len(rows)


@_serialized
def rechunk(con: sqlite3.Connection, doc_id: int) -> int:
    """Rebuild a document's chunks from its text artifact; return the count.

    The artifact and everything else stay untouched (chunks are disposable,
    rationale R3). Used after a chunker change or a schema migration that
    added chunk columns.
    """
    row = con.execute(
        "SELECT text_hash FROM documents WHERE id = ?", (doc_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"no such document: {doc_id}")
    if not row["text_hash"]:
        return 0
    text = _read_archive(row["text_hash"]).decode("utf-8")
    n = _write_chunks(con, doc_id, text)
    links = (get_meta(con, doc_id).get("references") or {}).get("links") or []
    if links:  # the same text: what the references pass matched still holds
        _apply_reference_links(con, doc_id, links)
    con.commit()
    return n


def reference_chunks(con: sqlite3.Connection, doc_id: int) -> list[dict[str, Any]]:
    """A document's reference chunks (one per entry of its reference list),
    ``{chunk_id, text, data}`` in order."""
    return [
        {
            "chunk_id": r["id"],
            "text": r["text"],
            "data": json.loads(r["data"]) if r["data"] else {},
        }
        for r in con.execute(
            "SELECT id, text, data FROM chunks WHERE doc_id = ? AND kind = 'reference'"
            " ORDER BY seq",
            (doc_id,),
        )
    ]


def _reference_key(data: dict[str, Any]) -> str:
    """What a link is matched to a chunk by: the entry's number, else its
    title normalised."""
    if data.get("number") is not None:
        return f"#{data['number']}"
    return "t:" + " ".join(_TOKEN.findall(str(data.get("title") or "").lower()))


def _apply_reference_links(
    con: sqlite3.Connection, doc_id: int, links: list[dict[str, Any]]
) -> int:
    """Write the references pass's matches (``meta.references.links``:
    number or title, the cited document, score, how) into the reference
    chunks' ``data.cited``; a chunk no link names loses a stale one.
    Chunks are disposable, the links are not: a rechunk calls this."""
    by_key: dict[str, list[dict[str, Any]]] = {}
    for link in links:  # keyed by the entry's number, else the entry's title
        key = _reference_key({"number": link.get("number"), "title": link.get("entry")})
        by_key.setdefault(key, []).append(link)
    n = 0
    for c in reference_chunks(con, doc_id):
        data = dict(c["data"])
        found = by_key.get(_reference_key(data))
        if found:
            best = max(found, key=lambda l: float(l.get("score") or 0))
            cited = {
                "doc_id": best["doc_id"],
                "title": best.get("title"),
                "score": best.get("score"),
                "how": best.get("how"),
            }
            if len(found) > 1:
                cited["also"] = [
                    {"doc_id": o["doc_id"], "title": o.get("title")}
                    for o in found
                    if o is not best
                ]
            if data.get("cited") == cited:
                continue
            data["cited"] = cited
        elif "cited" in data:
            data.pop("cited")
        else:
            continue
        con.execute(
            "UPDATE chunks SET data = ? WHERE id = ?",
            (json.dumps(data), c["chunk_id"]),
        )
        n += 1
    return n


@_serialized
def set_chunk_marks(
    con: sqlite3.Connection,
    marks: list[dict[str, Any]],
    *,
    key: str,
) -> int:
    """Keep a pack's mark on each chunk (``{chunk_id, mark}``) as its
    ``data.<key>``, a key a pack declared (``Pack.chunk_marks``). A chunk
    not of the mark's kind, gone, or whose ``data.<field>`` is not what the
    mark's ``sha`` was made of (a re-chunk reuses ids) is skipped.
    Returns how many were kept."""
    declared = packs.chunk_mark(key)
    kind, field = declared.kind, declared.field
    n = 0
    for m in marks:
        row = con.execute(
            "SELECT data FROM chunks WHERE id = ? AND kind = ?",
            (int(m["chunk_id"]), kind),
        ).fetchone()
        if row is None:
            continue
        data = json.loads(row["data"]) if row["data"] else {}
        sha = (m.get("mark") or {}).get("sha")
        value = str(data.get(field) or "")
        if sha and hashlib.sha256(value.encode("utf-8")).hexdigest() != sha:
            continue  # the chunk changed under the mark
        data[key] = dict(m["mark"])
        con.execute(
            "UPDATE chunks SET data = ? WHERE id = ?",
            (json.dumps(data), int(m["chunk_id"])),
        )
        n += 1
    con.commit()
    return n


@_serialized
def retry_chunk_marks(con: sqlite3.Connection, *, key: str, failed: str) -> int:
    """Put a pack's failed marks back in its queue: each chunk of the mark's
    kind whose ``data.<key>.failed`` begins with ``failed`` keeps its
    ``sha`` and its reader, loses its version, so ``chunks_to_mark`` hands
    it out again, and says what it failed with as ``fault``. A person's
    call (the notation step failed figures for any fault of homr before
    2026-12-13); returns how many."""
    if not failed.strip():
        raise ValueError("say which failures to try again")
    kind = packs.chunk_mark(key).kind
    rows = con.execute(
        "SELECT id, data FROM chunks WHERE kind = ?"
        " AND substr(json_extract(data, ?), 1, ?) = ?",
        (kind, f"$.{key}.failed", len(failed), failed),
    ).fetchall()
    for r in rows:
        data = json.loads(r["data"])
        old = data[key]
        data[key] = {k: old[k] for k in ("sha", "reader") if old.get(k) is not None} | {
            "fault": f"asked again: {old['failed']}"[:200]
        }
        con.execute(
            "UPDATE chunks SET data = ? WHERE id = ?", (json.dumps(data), r["id"])
        )
    con.commit()
    return len(rows)


@_serialized
def set_reference_links(
    con: sqlite3.Connection, doc_id: int, links: list[dict[str, Any]]
) -> int:
    """Keep the pass's matches on the document (``meta.references.links``)
    and on its reference chunks; returns how many chunks changed."""
    meta = get_meta(con, doc_id)
    stamp = dict(meta.get("references") or {})
    stamp["links"] = links
    meta["references"] = stamp
    _put_meta(con, doc_id, meta)
    n = _apply_reference_links(con, doc_id, links)
    con.commit()
    return n


def archive_blob(data: bytes) -> str:
    """Content-address ``data`` into the archive (a filed picture: a
    parser's crop of a scanned page, which no original holds); its sha."""
    return _archive_bytes(data)


@_reading
def get_original(con: sqlite3.Connection, doc_id: int) -> bytes:
    """The archived original bytes of a document (what its hash names)."""
    row = con.execute("SELECT hash FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if row is None:
        raise NotFound(f"no such document: {doc_id}")
    return _read_archive(row["hash"])


@_serialized
def ingest_file(
    con: sqlite3.Connection,
    data: bytes,
    *,
    mime: str,
    title: str | None = None,
    source_url: str | None = None,
    meta: dict[str, Any] | None = None,
    original_path: str | None = None,
    text: str | None = None,
) -> dict[str, Any]:
    """Register a file; index it too when its text is known.

    ``text/*`` files are their own text. Anything else is left for the parse
    queue unless ``text`` is supplied by the caller (a parser).
    """
    result = register(
        con,
        data,
        mime=mime,
        title=title,
        source_url=source_url,
        meta=meta,
        original_path=original_path,
    )
    if text is None and mime.startswith("text/"):
        text = data.decode("utf-8", errors="replace")
    doc_id = result["doc_id"]
    if text is not None and (result["created"] or not _is_indexed(con, doc_id)):
        index_text(con, doc_id, text)
    return result


@_serialized
def ingest_text(
    con: sqlite3.Connection,
    text: str,
    *,
    title: str | None = None,
    source_url: str | None = None,
    mime: str = "text/plain",
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Ingest raw text: register its bytes and index it in one step."""
    return ingest_file(
        con,
        text.encode("utf-8"),
        mime=mime,
        title=title,
        source_url=source_url,
        meta=meta,
        text=text,
    )


@_reading
def text_hashes(con: sqlite3.Connection, doc_ids: list[int]) -> dict[int, str]:
    """The text artifact's hash by id, one query (unknown ids left out; a
    document without text is an empty string): what a standing question
    keeps to tell a re-read source from an unchanged one."""
    ids = list(dict.fromkeys(int(i) for i in doc_ids))
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = con.execute(
        f"SELECT id, text_hash FROM documents WHERE id IN ({marks})", ids
    ).fetchall()
    return {r["id"]: r["text_hash"] or "" for r in rows}


@_guards("doc", lambda: None)
@_reading
def original_info(con: sqlite3.Connection, doc_id: int) -> dict[str, Any] | None:
    """MIME type, title and path of a document's original, for serving
    it (``original_file``: the archive's, or a place's), whether prax
    holds it, and the roots its places are on; None when the document
    does not exist."""
    row = con.execute(
        "SELECT hash, mime, title, original_path, held FROM documents WHERE id = ?",
        (doc_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "path": original_file(con, row["hash"]),
        "mime": row["mime"] or "application/octet-stream",
        "title": row["title"],
        "original_path": row["original_path"],
        "held": bool(row["held"]),
        "roots": place_roots_of(con, row["hash"]),
    }


def _person_decided(meta: dict[str, Any]) -> bool:
    """Whether a person has said what this document is, either way: the
    rules never overrule that."""
    return (meta.get("sensitivity") or {}).get("by") == "human"


def _suspected(
    meta: dict[str, Any], cues: list[str], by: str, **private: Any
) -> dict[str, Any]:
    """``meta`` marked as a rule's ``suspected``: its cues (the reasons the
    Admin page's "personal?" list shows) in ``meta.private``, and the state
    with who set it in ``meta.sensitivity``."""
    at = now()
    meta["private"] = {**(meta.get("private") or {}), **private, "cues": cues, "at": at}
    meta["sensitivity"] = {"state": "suspected", "by": by, "at": at}
    return meta


def mark_suspected(
    con: sqlite3.Connection, doc_id: int, cues: list[str], *, by: str
) -> bool:
    """A rule's mark on one document: ``suspected``, with its ``cues``, when
    it is open and no person has decided about it (the wall's stage V: a
    rule suspects, a person decides). The one writer of that mark; the
    caller commits. True when it was marked."""
    row, meta = _document_meta(con, doc_id, "sensitivity")
    if row["sensitivity"] is not None or _person_decided(meta):
        return False
    _put_meta(con, doc_id, _suspected(meta, cues, by), sensitivity="suspected")
    return True


def _suspect(
    con: sqlite3.Connection,
    doc_id: int,
    text: str | None = None,
    *,
    rules: Any = None,
) -> list[str] | None:
    """The personal-document rules over one document (stage V,
    ``prax.wall.private``): the cues it shows, and, when they are enough, the
    document marked ``suspected`` with them in ``meta.private``. Only an
    open document no person has decided about is looked at (None
    otherwise); ``meta.private.rules`` records which rules looked at a
    document with cues, so the nightly pass does not read it again. ``text`` is the text
    when the caller has it; otherwise the head of the artifact is read."""
    from prax.wall import private

    rules = rules or private.rules()
    row, meta = _document_meta(
        con, doc_id, "sensitivity", "title", "original_path", "source_url", "text_hash"
    )
    if row["sensitivity"] is not None or _person_decided(meta):
        return None
    if text is None and row["text_hash"]:
        path = archive_path(row["text_hash"])
        try:
            with path.open(encoding="utf-8", errors="replace") as fh:
                text = fh.read(rules.head)
        except OSError:
            text = ""
    paths = [
        row["original_path"] or "",
        row["source_url"] or "",
        str((meta.get("origin") or {}).get("path") or ""),
        # where its file lies: a referenced one has no other path
        *(
            f"{p[0]}/{p[1]}"
            for p in con.execute(
                "SELECT root, path FROM places WHERE sha256 ="
                " (SELECT hash FROM documents WHERE id = ?) AND gone IS NULL"
                " LIMIT 20",
                (doc_id,),
            )
        ),
    ]
    cues: list[str] = rules.cues(row["title"] or "", paths, text or "")
    if not cues:
        # nothing to keep: a document with no cue carries no mark, and the
        # nightly pass reads it again (a file read, no write)
        return cues
    read = bool(text) or bool(row["text_hash"])
    state = None
    if rules.suspect(cues):
        state = "suspected"
        _suspected(meta, cues, "rules", rules=rules.stamp(), read=read)
    else:
        meta["private"] = {
            "rules": rules.stamp(),
            "cues": cues,
            "at": now(),
            "read": read,
        }
    _put_meta(con, doc_id, meta, sensitivity=state)
    return cues


suspect = _serialized(_committing(_suspect))
