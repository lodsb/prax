"""The videos step: what a person asked prax to fetch, one video a pass
(``prax.capture.videos``; the queue is ``store.want_videos``).

The door hands out a source to list or the next video. The worker lists
or fetches it with yt-dlp, sends the video through ``POST /ingest/html``
as the browser extension would, and posts what became of it. It runs as a
role of its own (``run: videos:``), so an hour's film never holds up the
other steps, and waits ``videos.pause_seconds`` between two videos: the
sites count (yt-dlp's wiki says about 300 videos an hour for a guest).

A site that refuses prax (429, a bot check) refuses the next video too:
the step rests an hour, twice as long each time in a row up to half a
day, and no try is counted against the video. The same when several
videos in a row fail for no reason of their own, which is what a yt-dlp
the site has outrun looks like.
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Any

from prax import config, store
from prax.capture import videos

from .base import HandOut, Pass, Step, TakeIn, ready, resting

PAUSE_SECONDS = 60.0
REST_HOURS = (1.0, 2.0, 4.0, 8.0, 12.0)
ROW_OF_FAILURES = 4  # different videos in a row: it is not the videos


class Videos(Step):
    name = "videos"

    def __init__(self) -> None:
        self.rest_until = 0.0
        self.rests = 0  # in a row
        self.failures = 0  # in a row
        self.last = 0.0

    def hand_out(self, h: HandOut) -> dict[str, Any]:
        # a source's lease is its id below zero: one table, two kinds
        source = store.next_video_source(h.con)
        if source and h.free(-source["id"]):
            h.lease([-source["id"]])
            return h.batch([{"source_id": source["id"], "url": source["url"]}])
        for v in store.next_videos(h.con, limit=5):
            if h.free(v["id"]):
                h.lease([v["id"]])
                return h.batch(
                    [
                        {
                            "video_id": v["id"],
                            "url": v["url"],
                            "title": v["title"],
                            "domains": v["domains"],
                            "tags": v["tags"],
                        }
                    ]
                )
        return h.nothing()

    def take_in(self, t: TakeIn) -> dict[str, Any]:
        sources = [r for r in t.results if r.get("source_id")]
        actions: dict[str, int] = {}

        def listed(source_id: int, r: dict[str, Any]) -> str:
            said = r.get("trouble")
            row = next(
                s for s in store.video_queue(t.con)["sources"] if s["id"] == source_id
            )
            entries = list(r.get("entries") or [])
            store.source_listed(
                t.con,
                source_id,
                found=len(entries),
                title=r.get("title"),
                error=said,
                gone=bool(r.get("gone")),
                wait_hours=r.get("wait_hours"),
            )
            if said:
                return "not listed"
            got = store.want_videos(
                t.con,
                entries,
                source_id=source_id,
                domains=row["domains"],
                tags=row["tags"],
                by=row["by"],
            )
            actions["added"] = actions.get("added", 0) + got["added"]
            actions["held"] = actions.get("held", 0) + got["held"]
            return "listed"

        def fetched(video_id: int, r: dict[str, Any]) -> str:
            doc_id = r.get("doc")
            if doc_id:
                self._replace(t.con, video_id, int(doc_id))
            return store.video_done(
                t.con,
                video_id,
                doc_id=doc_id,
                title=r.get("title"),
                note=r.get("note"),
                error=r.get("trouble"),
                gone=bool(r.get("gone")),
                wait_hours=r.get("wait_hours"),
            )

        t.release([-int(r["source_id"]) for r in sources])
        everything = t.results
        for key, apply in (("source_id", listed), ("video_id", fetched)):
            t.results = [r for r in everything if r.get(key)]
            for name, n in t.each(apply, key=key).items():
                actions[name] = actions.get(name, 0) + n
        t.out["actions"] = actions
        return t.out

    @staticmethod
    def _replace(con: Any, video_id: int, doc_id: int) -> None:
        """The copies a video asked for ``again`` had: the new one stands
        for them."""
        v = store.get_video(con, video_id)
        if not v["again"]:
            return
        for old in store.earlier_copies(con, v["site"], v["key"], doc_id):
            store.retire_document(
                con,
                old,
                reason="the video was fetched again",
                replaced_by=doc_id,
                by="videos",
            )

    # ------------------------------------------------------ the worker's half

    def run(self, p: Pass) -> str | None:
        if resting(self.name) or time.monotonic() < self.rest_until:
            return None

        def tools() -> None:
            lacks = videos.missing()
            if lacks:
                raise RuntimeError(lacks)

        not_ready = ready(self.name, tools)
        if not_ready:
            return not_ready
        pause = config.number("videos.pause_seconds", None, PAUSE_SECONDS)
        if self.last and time.monotonic() - self.last < pause:
            return None
        items = p.fetch(self.name).get("items") or []
        if not items:
            return None
        item = items[0]
        self.last = time.monotonic()
        name = str(item.get("title") or item["url"])
        p.note(f"videos: {name[:80]}")
        try:
            result, line = (
                self._list(item) if item.get("source_id") else self._fetch(p, item)
            )
            self.rests = self.failures = 0
        except videos.Trouble as exc:
            result, line = self._failed(exc, name)
        self.last = time.monotonic()
        ids = {k: item[k] for k in ("source_id", "video_id") if item.get(k)}
        rep = p.post(self.name, {"results": [{**ids, **result}]})
        if rep.get("errors"):
            return f"{line}; the door: {rep['errors'][0].get('error')}"
        got = rep.get("actions") or {}
        if item.get("source_id") and "added" in got:
            line += f", {got['added']} new, {got['held']} held already"
        return line

    @staticmethod
    def _list(item: dict[str, Any]) -> tuple[dict[str, Any], str]:
        got = videos.listing(item["url"])
        n = len(got["entries"])
        return got, f"{got['title'] or item['url']}: {n} videos"

    @staticmethod
    def _fetch(p: Pass, item: dict[str, Any]) -> tuple[dict[str, Any], str]:
        # on the disk, not in /tmp: that is RAM on many a host, and a film
        # is some hundred megabytes
        home = config.data_dir() / "videos"
        home.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=home, prefix="v-") as folder:
            got = videos.fetch(item["url"], Path(folder), listed=item.get("title"))
        doc = p.door.post_json(
            "/ingest/html",
            {
                "url": got["url"],
                "html": got["html"],
                "title": got["title"],
                "video": got["video"],
                "note": got["note"],
                "mode": "video",
                "domains": item.get("domains"),
                "tags": item.get("tags"),
                "by": "videos",
            },
        )
        line = f"{got['title'][:80]}: {got['note']} (doc {doc['doc_id']})"
        done = {"doc": doc["doc_id"], "title": got["title"], "note": got["note"]}
        return done, line

    def _failed(self, exc: videos.Trouble, name: str) -> tuple[dict[str, Any], str]:
        """What to post of a failure, and whether the step rests after it."""
        result: dict[str, Any] = {"trouble": str(exc)}
        if isinstance(exc, videos.Gone):
            result["gone"] = True
            return result, f"{name}: gone: {exc}"
        self.failures += 1
        refused = isinstance(exc, videos.Refused)
        if not refused and self.failures < ROW_OF_FAILURES:
            return result, f"{name}: {exc}"
        hours = REST_HOURS[min(self.rests, len(REST_HOURS) - 1)]
        self.rests += 1
        self.rest_until = time.monotonic() + hours * 3600
        # another video leads after the rest, in case it is this one after all
        result["wait_hours"] = hours + 1
        why = (
            "the site refused"
            if refused
            else f"{self.failures} failed in a row (uv tool upgrade yt-dlp?)"
        )
        return result, f"{name}: {exc}; {why}: resting {hours:.0f} h"


REGISTERED = {"videos": Videos()}
