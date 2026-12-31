"""Videos fetched without a browser (``prax.capture.videos``): ask for a
video, a playlist or a channel, see the queue, try again or give up. The
``videos`` role does the fetching (``run: videos:``)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from prax import config, store
from prax.capture import inbox, videos

from ._base import AtMost, _con

router = APIRouter()


def runs_here() -> bool:
    """Whether this host's ``prax up`` keeps the ``videos`` role: without it
    a request would wait for ever."""
    return "videos" in (config.setting("run") or {})


class VideosReq(BaseModel):
    url: str
    domains: list[str] | None = None
    tags: list[str] | None = None
    follow: bool = False  # a list: look for new videos every day
    again: bool = False  # a video held already: fetch it anew, replacing it
    by: str | None = "human"


@router.post("/videos")
def ask(req: VideosReq, request: Request) -> dict[str, Any]:
    """Ask for a video, or for everything on a channel or playlist. A video
    held already is answered with its document (``doc_id``) unless
    ``again``. 409 when no role of this host fetches videos: the browser
    extension then captures the page itself."""
    con = _con(request)
    inbox.check_url(req.url)
    if not runs_here():
        raise HTTPException(409, "no videos role on this host (run: videos: {})")
    given: dict[str, Any] = {"domains": req.domains, "tags": req.tags, "by": req.by}
    one = videos.video_of(req.url)
    if one is not None:
        got = store.want_videos(con, [one], again=req.again, **given)
        return {"kind": "video", **got}
    if not videos.is_list(req.url):
        raise HTTPException(400, "not a YouTube video, playlist or channel")
    source = store.add_video_source(con, req.url.strip(), follow=req.follow, **given)
    return {"kind": "list", "source": source}


@router.get("/videos")
def queue(
    request: Request,
    state: str | None = None,
    limit: Annotated[int, AtMost(store.LIST_PAGE)] = 20,
) -> dict[str, Any]:
    """How far the queue is: a count a state, the channels and playlists
    with theirs, and the latest videos (of one ``state``)."""
    if state not in (None, "waiting", "done", "failed", "dropped"):
        raise HTTPException(400, "state is waiting, done, failed or dropped")
    return {
        **store.video_queue(_con(request), state=state, limit=limit),
        "runs_here": runs_here(),
    }


class VideosChange(BaseModel):
    action: str  # retry | drop
    video_id: int | None = None
    source_id: int | None = None


@router.post("/videos/change")
def change(req: VideosChange, request: Request) -> dict[str, Any]:
    """Try again what failed, or give up what waits: one video, one list,
    or all of them."""
    n = store.change_videos(
        _con(request), req.action, video_id=req.video_id, source_id=req.source_id
    )
    return {"changed": n}
