-- Videos to fetch without a browser (prax.capture.videos, the `videos`
-- step and role): a person asks for a video, a playlist or a channel, and
-- the role fetches one at a time with yt-dlp. The browser extension plays
-- the page and draws what the player shows, which an advertisement or an
-- ad blocker breaks halfway (26 of the 43 videos captured until
-- 2026-12-31 hold frames from the seek bar's small previews).
--
-- A source is an address that names many: listed once, or again while
-- `follow` is set. A video is one row for good, by its site and its id
-- there, so a list read twice asks for nothing twice.
CREATE TABLE video_sources (
    id         INTEGER PRIMARY KEY,
    url        TEXT NOT NULL UNIQUE,
    title      TEXT,
    domains    TEXT,            -- JSON list, given to every video of it
    tags       TEXT,            -- JSON list
    by         TEXT,
    follow     INTEGER NOT NULL DEFAULT 0,
    state      TEXT NOT NULL DEFAULT 'waiting'
               CHECK (state IN ('waiting', 'listed', 'failed')),
    tries      INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    found      INTEGER,         -- videos on its last list
    asked_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    listed_at  TEXT,
    next_at    TEXT             -- not before this moment
);

CREATE TABLE videos (
    id         INTEGER PRIMARY KEY,
    site       TEXT NOT NULL,   -- youtube, instagram: yt-dlp's extractor
    key        TEXT NOT NULL,   -- the video's id there
    url        TEXT NOT NULL,
    title      TEXT,
    duration   INTEGER,         -- seconds, as the list says
    source_id  INTEGER REFERENCES video_sources(id),
    domains    TEXT,
    tags       TEXT,
    by         TEXT,
    again      INTEGER NOT NULL DEFAULT 0,  -- replaces the copy held
    state      TEXT NOT NULL DEFAULT 'waiting'
               CHECK (state IN ('waiting', 'done', 'failed', 'dropped')),
    tries      INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    note       TEXT,            -- what came: captions, frames
    doc_id     INTEGER REFERENCES documents(id),
    asked_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    next_at    TEXT,
    done_at    TEXT,
    UNIQUE (site, key)
);

CREATE INDEX idx_videos_waiting ON videos (id) WHERE state = 'waiting';
