"""What is done to a document: its domains, the promote flag, the routes
from it, an extraction or a reading asked for, the readings queue."""

from __future__ import annotations

from typing import Annotated, Any

import yaml
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from prax import models, packs, store, work
from prax.capture import routes
from prax.graph import ontology
from prax.parsers import quality

from ._base import AtMost, Page, _con
from .passes import request_fixes, request_groups

router = APIRouter()


# ---------------------------------------------------------------- domains


class DomainsReq(BaseModel):
    domains: list[str] | None = None  # None: every module
    by: str = "human"  # "agent" from the MCP proxy


@router.get("/doc/{doc_id}/domains")
def get_domains(doc_id: int, request: Request) -> dict[str, Any]:
    return {
        "domains": store.document_domains(_con(request), doc_id),
        "modules": sorted(m for m in ontology.current().modules if m != ontology.CORE),
    }


@router.put("/doc/{doc_id}/domains")
def put_domains(doc_id: int, req: DomainsReq, request: Request) -> dict[str, Any]:
    """Replace the document's domain set; null means every module.
    ``reread`` says the change left an extraction stale: the worker's
    next extract pass reads the document again against the new set."""
    con = _con(request)
    domains = store.set_domains(con, doc_id, req.domains, by=req.by)
    stale = store.get_meta(con, doc_id).get("extraction_stale") or {}
    return {"domains": domains, "reread": bool(stale.get("domains_changed"))}


@router.post("/doc/{doc_id}/domains/{domain}")
def post_domain(doc_id: int, domain: str, request: Request) -> dict[str, Any]:
    return {"domains": store.add_domain(_con(request), doc_id, domain)}


@router.delete("/doc/{doc_id}/domains/{domain}")
def delete_domain(doc_id: int, domain: str, request: Request) -> dict[str, Any]:
    return {"domains": store.remove_domain(_con(request), doc_id, domain)}


@router.get("/domains/counts")
def domain_counts(request: Request) -> dict[str, Any]:
    """Each module's documents for the domain picker: ``own`` (its filter
    as ``only:<module>``), ``within`` (with the modules built on it, the
    plain filter), ``holds`` (those modules) and ``requires``, which
    draws the tree."""
    got = store.domain_counts(_con(request))
    onto = ontology.current()
    for name, row in got["modules"].items():
        row["requires"] = list(onto.modules[name].requires)
        row["holds"] = sorted(onto.within(name) - {name})
    return got


@router.get("/domains")
def domains(request: Request) -> dict[str, Any]:
    """What a client may choose from when it files a document or filters by
    domain: each module with what it is for, what it is built on, how many
    documents it holds (``own``, and ``within`` with the modules built on
    it), what a document in it may be (``self_types``) and the entity types
    it adds. ``opt_in``: read only where a document names it. Beside them
    the labels a document may carry, by group: what it is (``genres``) and
    what it is about (``subjects``), whose lines are in ``GET /genres``."""
    counts = store.domain_counts(_con(request))
    onto = ontology.current()
    adds: dict[str, list[str]] = {}
    for t in onto.types.values():
        adds.setdefault(t.module, []).append(t.name)
    return {
        "version": onto.version,
        "domains": [
            {
                "name": name,
                "description": onto.modules[name].description,
                "requires": list(onto.modules[name].requires),
                "opt_in": onto.modules[name].opt_in,
                "documents": {"own": row["own"], "within": row["within"]},
                "self_types": list(onto.modules[name].self_types),
                "types": sorted(adds.get(name, [])),
            }
            for name, row in sorted(counts["modules"].items())
        ],
        "unassigned": counts["unassigned"],
        "genres": _labels(ontology.genres()),
        "subjects": _labels(ontology.subjects()),
    }


@router.get("/domains/{name}")
def domain(name: str, request: Request) -> dict[str, Any]:
    """One module in full (``core`` too): the types and relations it
    declares, each with its description, and how many documents name it."""
    onto = ontology.current()
    if name not in onto.modules:
        known = ", ".join(sorted(onto.modules))
        raise store.NotFound(f"no domain {name!r}; there are {known}")
    m = onto.modules[name]
    counts = store.domain_counts(_con(request))["modules"].get(name)
    return {
        "name": name,
        "version": m.version,
        "description": m.description,
        "requires": list(m.requires),
        "opt_in": m.opt_in,
        "documents": counts,
        "self_types": list(m.self_types),
        "types": {
            t.name: {"parent": t.parent, "description": t.description}
            for t in m.types.values()
        },
        "relations": {
            r.name: {
                "domain": sorted(r.domain),
                "range": sorted(r.range),
                "description": r.description,
            }
            for r in m.relations.values()
        },
    }


def _labels(facet: ontology.Facet) -> dict[str, list[str]]:
    """A facet's labels by group, names only; a group is a label itself."""
    return {lv.name: [g for g, _ in lv.genres] for lv in facet.levels}


class DryRunReq(BaseModel):
    rules: list[dict[str, Any]] | None = None  # None: the rules in prax.yaml
    pack: str | None = None  # or the rules a pack suggests (docs/packs.md)


@router.post("/domains/dry-run")
def domains_dry_run(req: DryRunReq, request: Request) -> dict[str, Any]:
    """What a set of domain rules would assign to the documents without a
    domain, written nowhere (stage Z, step 5). Without rules, the ones in
    prax.yaml (``domains:``); with ``pack``, the ones that pack suggests."""
    if req.pack is not None:
        path = packs.rules_file(req.pack)
        rules = yaml.safe_load(path.read_text(encoding="utf-8")) if path else []
    elif req.rules is not None:
        rules = req.rules
    else:
        rules = list(models.load().get("domains") or [])
    return store.domains_dry_run(_con(request), rules)


class AssignReq(BaseModel):
    ids: list[int]  # the documents, by id: never the whole library


@router.post("/domains/assign")
def domains_assign(req: AssignReq, request: Request) -> dict[str, Any]:
    """The rules in prax.yaml applied again to the named documents, over a
    set a rule gave them: what a changed rule needs for the documents it
    now places elsewhere. A set a person wrote stays. Returns the counts
    per rule, as the ``domains`` pass does."""
    rules = list(models.load().get("domains") or [])
    if not rules or not req.ids:
        return {"unmatched": 0}
    return store.assign_domains(_con(request), rules, force=True, ids=req.ids)


# ---------------------------------------------------------------- genres


@router.get("/genres")
def genres() -> dict[str, Any]:
    """What a document may be (``ontology/genres.yaml``): the levels and
    their genres, each with its line of description; and under
    ``subjects`` what it may be about (``ontology/subjects.yaml``), in the
    same shape."""
    return {**ontology.genres().as_dict(), "subjects": ontology.subjects().as_dict()}


@router.get("/documents/genre-sample")
def genre_sample(
    request: Request,
    state: str = "open",
    offset: int = 0,
    limit: Annotated[int, AtMost(store.GENRE_SAMPLE_MOST)] = 10,
) -> dict[str, Any]:
    """The documents to label on the Review page's "genre" tab (``open``),
    a model's labels to check (``check``, and ``ruled`` for those a domain
    rule placed), or the ones a person labelled, the last first
    (``labelled``)."""
    return store.genre_sample(_con(request), state=state, offset=offset, limit=limit)


@router.get("/genres/training")
def genre_training(request: Request) -> dict[str, Any]:
    """Every labelled document with the view a model reads
    (``writing.genres.view``), who labelled it and whether it is a blind
    label: what `scripts/train_labeller.py` trains and measures on."""
    from prax.writing import genres as gw

    rows = store.genre_training(_con(request))
    items = [
        {
            "id": r["id"],
            "view": gw.view(r["title"], r["meta"], r["text"], where=r["where"]),
            "by": r["by"],
            "blind": r["blind"],
            "g": r["g"],
            "s": r["s"],
        }
        for r in rows
    ]
    return {
        "genres": ontology.genres().labels(),
        "subjects": ontology.subjects().labels(),
        "versions": {
            "genres": ontology.genres().version,
            "subjects": ontology.subjects().version,
        },
        "items": items,
    }


class GenresReq(BaseModel):
    genres: list[str] | None = None  # None with skip false: take them back
    subjects: list[str] | None = None  # what it is about; may be none
    skip: bool = False  # the person could not place it
    by: str = "human"  # or the model that labelled it
    p: dict[str, float] | None = None  # a model's probability per label
    note: str | None = None  # a model's reason, in a line


@router.put("/doc/{doc_id}/genres")
def put_genres(doc_id: int, req: GenresReq, request: Request) -> dict[str, Any]:
    """A person's genres and subjects for a document: the gold sample of
    stage Z."""
    return store.set_genres(
        _con(request),
        doc_id,
        req.genres,
        subjects=req.subjects,
        skip=req.skip,
        by=req.by,
        p=req.p,
        note=req.note,
    )


# --------------------------------------------------------------- licence


class LicenceReq(BaseModel):
    licence: str  # an SPDX id (CC-BY-4.0, MIT) or prax's LicenseRef-…
    url: str | None = None  # the deed when none is given and one is known
    words: str | None = None  # where the person read it, in a line


@router.put("/doc/{doc_id}/licence")
def put_licence(doc_id: int, req: LicenceReq, request: Request) -> dict[str, Any]:
    """A person's licence for a document (``store.set_licence``): over
    any a source gave, which it keeps to put back when it is taken back."""
    from prax.text import licences

    con = _con(request)
    store.get_meta(con, doc_id)  # NotFound for a missing document
    got = licences.given(req.licence)
    licence = store.set_licence(
        con, doc_id, got.id, by="human", url=req.url or got.url, words=req.words
    )
    return {"licence": licence}


@router.delete("/doc/{doc_id}/licence")
def delete_licence(doc_id: int, request: Request) -> dict[str, Any]:
    """A person's licence taken back (``store.clear_licence``): the
    source's it replaced, or none, and the text read for one again."""
    con = _con(request)
    store.get_meta(con, doc_id)
    return {"licence": store.clear_licence(con, doc_id)}


# --------------------------------------------------------------- promote


class PromoteReq(BaseModel):
    reason: str | None = None
    by: str = "human"


@router.post("/doc/{doc_id}/promote")
def promote_doc(doc_id: int, req: PromoteReq, request: Request) -> dict[str, Any]:
    """Flag a document for the expensive pass (the ``promote`` work step)."""
    return store.promote(_con(request), doc_id, by=req.by, reason=req.reason)


@router.delete("/doc/{doc_id}/promote")
def unpromote_doc(doc_id: int, request: Request) -> dict[str, bool]:
    return {"removed": store.unpromote(_con(request), doc_id)}


@router.get("/doc/{doc_id}/routes")
def doc_routes(doc_id: int, request: Request) -> dict[str, Any]:
    """The document's state and the routes from it: what has been done to
    its text, figures, formulas and graph, and what can be asked for,
    with the model each step resolves to on this host and whether it
    costs money (``prax.capture.routes``). The UI's "process…" dialog."""
    return routes.routes_for(_con(request), doc_id)


class ExtractReq(BaseModel):
    by: str = "human"


@router.post("/doc/{doc_id}/extract")
def request_extraction(
    doc_id: int, req: ExtractReq, request: Request
) -> dict[str, Any]:
    """Ask for the document's graph to be read again by the extract
    step's model, before the backlog. The worker's next extract pass
    takes it, whatever its scope; the earlier reading's edges are
    retired, history kept."""
    con = _con(request)
    doc = store.get_document(con, doc_id, max_chars=0)
    if doc is None:
        raise HTTPException(404, "no such document")
    if doc.get("text_hash") is None:
        raise HTTPException(400, "no text to extract from yet")
    return store.request_extraction(con, doc_id, by=req.by)


@router.post("/doc/{doc_id}/parts")
def ask_parts(doc_id: int, req: ExtractReq, request: Request) -> dict[str, Any]:
    """Ask for the document to be read in full: after its first reading,
    the extract step reads it again part by part (``prax.graph.parts``),
    whatever the worker's scope. Asked again, it keeps its first request
    and goes on where it stopped."""
    return store.ask_parts(_con(request), doc_id, by=req.by)


@router.delete("/doc/{doc_id}/parts")
def unask_parts(doc_id: int, request: Request) -> dict[str, Any]:
    """Stop reading the document in full; what its parts wrote stays."""
    return {"stopped": store.unask_parts(_con(request), doc_id)}


@router.get("/parts")
def parts_asked(request: Request) -> dict[str, Any]:
    """The documents asked to be read in full, and how far each is."""
    return {"documents": store.parts_asked(_con(request))}


@router.post("/doc/{doc_id}/rechunk")
def rechunk_doc(doc_id: int, request: Request) -> dict[str, Any]:
    """Chunk this document's text again, with the chunker as it stands.

    Chunks are disposable: the artifact and everything else stay as they
    are, and a chunk whose text did not change keeps its id and its
    vector. One document at a time is how a chunker change is tried
    before ``prax maintain --rechunk`` puts the library through it.
    """
    con = _con(request)
    doc = store.get_document(con, doc_id, max_chars=0)
    if doc is None:
        raise HTTPException(404, "no such document")
    if doc.get("text_hash") is None:
        raise HTTPException(400, "no text to chunk yet")
    return {"chunks": store.rechunk(con, doc_id)}


class ReadingReq(BaseModel):
    extractor: str  # one of store.READINGS
    mode: str | None = (
        None  # store.MODES: vision-pages scans|all, figures captioned|all, OCR a word
    )
    by: str = "human"


@router.post("/doc/{doc_id}/reading")
def request_reading(doc_id: int, req: ReadingReq, request: Request) -> dict[str, Any]:
    """Ask for a named extractor on this document — the vision model over
    its scanned pages, a second reading of an image, OCR, Docling. A
    worker picks it up (``GET /work/parse`` hands requests out first);
    the outcome lands in ``meta.reading``."""
    from prax import parsers

    doc = store.get_document(_con(request), doc_id, max_chars=0)
    if doc is None:
        raise HTTPException(404, "no such document")
    if req.extractor not in store.READINGS:
        raise HTTPException(400, f"extractor must be one of {store.READINGS}")
    # the type only: whether the extractor's server is up is the worker's
    # business when it runs the reading (the request waits otherwise)
    if not parsers.by_name(req.extractor).accepts(doc["mime"] or ""):
        raise HTTPException(400, f"{req.extractor} does not read {doc['mime']}")
    return store.request_reading(
        _con(request), doc_id, req.extractor, mode=req.mode, by=req.by
    )


class ReadingSelection(BaseModel):
    """Which documents a bulk reading is asked for: the keywords of
    ``store.select_for_reading``, each narrowing the last. A filter is a
    field here and nowhere else in the route (structure review finding 45:
    the route listed them three times, and a filter missing from one list
    was refused)."""

    ids: list[int] | None = None
    mime: str | None = None  # a type or a prefix: application/pdf, image/
    text_source: str | None = None  # a stamp prefix: what an old extractor read
    title: str | None = None  # words the title contains
    unreadable: bool = False  # the documents nothing here could read
    thin: int | None = None  # PDFs with under this many bytes of text a page
    doctype: str | None = None  # pdf, web, video, image, text, note, page
    unpolished: bool = False  # videos with an automatic transcript not yet polished
    read_figures: bool = False  # the documents whose figures a model has read
    unread_figures: bool = False  # the documents holding a figure nobody read
    bare_captions: bool = False  # captions with no picture: the crop pass
    read_formulas: bool = False  # the same for display equations
    unread_formulas: bool = False
    maths: float | None = None  # references to numbered equations per 10k characters
    finding: str | None = None  # what the checks found: maths-as-text, ocr-layer…

    def selection(self) -> dict[str, Any]:
        """The filters as ``select_for_reading`` takes them."""
        return {name: getattr(self, name) for name in ReadingSelection.model_fields}

    def chosen(self) -> bool:
        """Whether any filter is set: a list, a word or a flag, or a
        number (0 too)."""
        return any(
            v is not None and v is not False and v != [] and v != ""
            for v in self.selection().values()
        )


class BulkReadingReq(ReadingSelection):
    # one of store.READINGS; none with ``finding``: the fix each document's
    # finding names, with its mode (an arXiv id, marker's OCR)
    extractor: str | None = None
    mode: str | None = None  # store.MODES
    limit: int | None = None
    dry_run: bool = False  # count, place nothing
    by: str = "human"


@router.post("/readings/bulk")
def request_readings(req: BulkReadingReq, request: Request) -> dict[str, Any]:
    """Ask for a named extractor over a selection at once — OCR over every
    scan nothing could read, the vision model over their pages, a re-read
    of what an old extractor produced (``text_source`` prefix), the
    figures a model has read before under a better prompt
    (``read_figures`` with ``mode=again``), a list of ids — one reading
    request per document (``POST /doc/{id}/reading``);
    what the extractor does not read is skipped and counted. The worker
    drains them like any request, and refuses a paid model. With
    ``finding`` and no ``extractor``, each document gets the reading its
    finding names (``parsers.quality.Fix``), in the mode this host gives
    it. ``dry_run`` only counts."""
    con = _con(request)
    if req.extractor is None and not req.finding:
        raise HTTPException(400, "an extractor, or a finding whose fix to ask for")
    if req.extractor is not None:
        if req.extractor not in store.READINGS:
            raise HTTPException(400, f"extractor must be one of {store.READINGS}")
        store.check_mode(req.extractor, req.mode)
    if not req.chosen():
        raise HTTPException(
            400, "a selection: " + ", ".join(ReadingSelection.model_fields)
        )
    ids = store.select_for_reading(
        con,
        **req.selection(),
        # a finding is asked for by the reading it names: the crops
        # that ran and filled nothing are not asked again. A reading
        # no check names is the asker's own choice, over all of them
        fixed_by=(
            req.extractor if req.finding and req.extractor in quality.FIXING else None
        ),
        limit=req.limit,
    )
    # the reading each document is asked for: the one named, or its fix
    unnamed = 0
    if req.extractor is not None:
        got = request_groups(
            con, {(req.extractor, req.mode): ids}, by=req.by, dry_run=req.dry_run
        )
    else:
        named = {
            d: fix for d, _, fix in store.finding_fixes(con, ids, str(req.finding))
        }
        pairs = []
        for doc_id in ids:
            fix = quality.Fix.of(named.get(doc_id))
            if fix is None:
                unnamed += 1
            else:
                pairs.append((doc_id, fix))
        got = request_fixes(con, pairs, by=req.by, dry_run=req.dry_run)
    return {
        "selected": len(ids),
        "requested": sum(got["requested"].values()),
        "skipped": unnamed + int(got["skipped"]),
        "dry_run": req.dry_run,
    }


@router.delete("/doc/{doc_id}/reading")
def cancel_reading(doc_id: int, request: Request) -> dict[str, bool]:
    return {"removed": store.cancel_reading(_con(request), doc_id)}


@router.get("/documents/quality")
def documents_quality(
    request: Request,
    check: str | None = None,
    offset: int = 0,
    limit: Annotated[int, AtMost(store.LIST_PAGE)] = 30,
) -> dict[str, Any]:
    """What the checks of a text found (stage AO, ``store.quality_page``):
    how many documents each check flags, and with ``check`` those documents
    and their evidence, the most found first. The Admin page's "text
    checks" list; ``POST /readings/bulk`` with ``finding`` asks for a
    check's fix over them."""
    return store.quality_page(_con(request), check=check, offset=offset, limit=limit)


@router.get("/readings")
def readings(request: Request, limit: Page = 50) -> dict[str, Any]:
    """Reading requests: the waiting ones (a page of them, with how many
    wait in all: a bulk re-read places thousands) and the recently
    finished."""
    con = _con(request)
    return {
        "waiting": store.count_reading_requests(con),
        "by_extractor": store.waiting_readings(con),
        "requested": store.reading_requests(con, state="requested", limit=limit),
        "recent": store.finished_readings(con, limit=limit),
        "vision": models.describe("vision"),
    }


@router.get("/promote")
def promote_view(request: Request, limit: Page = 30) -> dict[str, Any]:
    """The flagged documents with their status under the promote step's
    model, and the candidates the library keeps coming back to."""
    step = models.describe("promote")
    producer = step["runtime"]
    return {
        "step": step,
        "waiting": work.who_runs(_con(request), "promote"),
        "promoted": store.promoted_documents(_con(request), producer=producer),
        "candidates": store.promotion_candidates(_con(request), limit=limit),
    }
