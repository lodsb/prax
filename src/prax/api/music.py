"""The music pack's route (plan item AZ 3): the figures whose melody holds
a query's, for the MCP tool and the web page. A read of the store, so any
door serves it; it finds what a host's notation step has read."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request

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
