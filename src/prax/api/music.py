"""The music pack's routes (plan item AZ 3): the figures whose melody
holds a query's, for the MCP tool and the web page, a read of the store
any door serves; and an administrator's retry of the notation step's
failed figures, on a host that runs the pack."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from prax import config, store

from ._base import _con

router = APIRouter()


@router.get("/melody")
def melody(
    request: Request,
    figure: int | None = None,
    intervals: str | None = None,
    maqam: str | None = None,
    limit: int = Query(10, ge=1, le=50),
) -> dict[str, Any]:
    """Figures by melody: like a figure chunk (``figure``, its id from a
    search hit), or holding a run of ``intervals`` in quarter tones, signed
    (``4,3,3``). Hits are best first, scored 0 to 1 by an alignment of the
    steps, in any key and at any speed. ``maqam`` keeps to the figures of
    the pieces the graph holds in that maqam."""
    from prax.packs.music import tunes

    return tunes.search(
        _con(request), figure=figure, intervals=intervals, maqam=maqam, limit=limit
    )


class RetryReq(BaseModel):
    failed: str  # the beginning of the failures to try again


@router.post("/notation/retry")
def notation_retry(req: RetryReq, request: Request) -> dict[str, Any]:
    """Hand the figures the notation step failed with these words out
    again (``store.retry_chunk_marks``): an administrator's call, for
    failures that were the reader's and not the figure's."""
    if "music" not in config.host_packs():
        raise HTTPException(
            404, "the music pack is not on this host (packs: in prax.yaml)"
        )
    from prax.packs.music import notation

    got = store.retry_chunk_marks(_con(request), key=notation.KEY, failed=req.failed)
    return {"queued": got}
