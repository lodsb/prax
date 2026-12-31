"""Videos fetched without a browser: the address, the captions, which
pictures are kept, the document, the queue, and the step with its rests.
Nothing here reaches a site: yt-dlp's answers are written down."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from prax import store
from prax.capture import videos
from prax.client import Door
from prax.parsers import video as reader
from prax.steps.base import Pass
from prax.steps.videos import Videos

KEY = "abcdefghijk"
WATCH = f"https://www.youtube.com/watch?v={KEY}"
CHANNEL = "https://www.youtube.com/@some-talks"


@pytest.mark.parametrize(
    ("url", "key"),
    [
        (WATCH, KEY),
        (f"https://youtu.be/{KEY}?t=30", KEY),
        (f"https://m.youtube.com/watch?list=PL1&v={KEY}", KEY),
        (f"https://www.youtube.com/shorts/{KEY}", KEY),
        (CHANNEL, None),
        ("https://www.youtube.com/playlist?list=PL123", None),
        ("https://example.org/watch?v=abcdefghijk", None),
        ("https://www.youtube.com/watch?v=--exec", KEY[:0] or "--exec"),
    ],
)
def test_the_video_an_address_names(url: str, key: str | None) -> None:
    got = videos.video_of(url)
    assert (got["key"] if got else None) == key


def test_a_channel_and_a_playlist_are_lists() -> None:
    assert videos.is_list(CHANNEL + "/videos")
    assert videos.is_list("https://www.youtube.com/playlist?list=PL123")
    assert not videos.is_list(WATCH)
    assert not videos.is_list("https://www.youtube.com/feed/history")
    assert not videos.is_list("https://example.org/@some-talks")


def test_yt_dlp_is_given_the_address_last_and_never_as_an_option(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[str]] = []

    def run(argv: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"{}", b"")

    monkeypatch.setattr(videos.subprocess, "run", run)
    videos.listing("--exec=something")
    assert seen[0][-2:] == ["--", "--exec=something"]
    assert "--ignore-config" in seen[0]


@pytest.mark.parametrize(
    ("said", "kind"),
    [
        ("Unable to download: HTTP Error 429: Too Many Requests", videos.Refused),
        ("Sign in to confirm you’re not a bot.", videos.Refused),
        ("This content isn't available, try again later.", videos.Refused),
        ("[youtube] x: This video is unavailable", videos.Gone),
        ("Private video. Sign in if you've been granted access", videos.Gone),
        ("Unable to extract something", videos.Trouble),
    ],
)
def test_what_sort_of_failure_it_is(said: str, kind: type[Exception]) -> None:
    assert type(videos.trouble(said)) is kind


def _entry(key: str, **more: Any) -> dict[str, Any]:
    return {
        "_type": "url",
        "ie_key": "Youtube",
        "id": key,
        "url": f"https://www.youtube.com/watch?v={key}",
        "title": f"Talk {key}",
        "duration": 1800,
        **more,
    }


def test_a_channel_is_its_tabs_without_shorts_or_what_is_still_to_come(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def tab(name: str, *entries: dict[str, Any]) -> dict[str, Any]:
        page = f"{CHANNEL}/{name}"
        return {"_type": "playlist", "webpage_url": page, "entries": list(entries)}

    answer = {
        "_type": "playlist",
        "title": "Some talks",
        "webpage_url": CHANNEL,
        "entries": [
            tab("videos", _entry("one"), _entry("two")),
            tab("streams", _entry("two"), _entry("soon", live_status="is_upcoming")),
            tab("shorts", _entry("short")),
        ],
    }
    monkeypatch.setattr(videos, "_run", lambda args, **_: json.dumps(answer))
    got = videos.listing(CHANNEL)
    assert got["title"] == "Some talks"
    assert [e["key"] for e in got["entries"]] == ["one", "two"]
    assert got["entries"][0]["site"] == "youtube"


@pytest.mark.parametrize(
    ("info", "name", "auto"),
    [
        # a person's, in the library's language, before the one spoken
        ({"language": "ja", "subtitles": {"ja": [], "en": []}}, "en", False),
        ({"language": "fr", "subtitles": {"live_chat": [], "fr": []}}, "fr", False),
        # the automatic one of what was spoken, never a translation of it
        (
            {
                "language": "en",
                "automatic_captions": {"de": [], "en": [], "en-orig": []},
            },
            "en-orig",
            True,
        ),
        ({"automatic_captions": {"de": [], "en": []}}, None, None),
        ({}, None, None),
    ],
)
def test_which_captions_are_read(
    info: dict[str, Any], name: str | None, auto: bool | None
) -> None:
    got = videos.choose_track(info)
    assert (got["name"] if got else None, got["auto"] if got else None) == (name, auto)
    if auto and got:
        assert got["language"] == "en"


def test_captions_become_paragraphs() -> None:
    events = [
        {
            "tStartMs": 0,
            "dDurationMs": 2000,
            "segs": [{"utf8": "hello "}, {"utf8": "all"}],
        },
        {"tStartMs": 1000, "segs": [{"utf8": "\n"}]},
        {"tStartMs": 2000, "dDurationMs": 1000, "segs": [{"utf8": "all"}]},
        {"tStartMs": 2500, "dDurationMs": 1000, "segs": [{"utf8": "this is"}]},
        {"tStartMs": 65000, "dDurationMs": 1000, "segs": [{"utf8": "later"}]},
    ]
    lines = videos.from_json3(json.dumps({"events": events}))
    assert videos.paragraphs(lines) == [
        {"t": 0, "text": "hello all this is"},
        {"t": 65, "text": "later"},
    ]
    vtt = "WEBVTT\n\n00:01.000 --> 00:02.500 align:start\n<v A>one &amp;\ntwo\n\n"
    vtt += "1\n01:00:00.000 --> 01:00:01.000\nthree\n"
    assert videos.from_vtt(vtt) == [
        {"start": 1.0, "end": 2.5, "text": "one & two"},
        {"start": 3600.0, "end": 3601.0, "text": "three"},
    ]


def _shown(*greys: int) -> Any:
    np = pytest.importorskip("numpy")
    return np.stack([np.full((36, 64, 3), g, np.int16) for g in greys])


def test_a_picture_is_kept_where_the_image_settled_and_is_new() -> None:
    # two slides, a cut caught halfway (200), and the first slide again
    shown = _shown(0, 0, 0, 200, 100, 100, 0, 0)
    assert videos.moments([float(i) for i in range(8)], shown, 10) == [0.0, 4.0]
    # a film that changes all the time is held to its number
    changing = _shown(*[g for i in range(40) for g in (i * 6, i * 6)])
    assert len(videos.moments([float(i) for i in range(80)], changing, 5)) <= 5
    assert videos.moments([], _shown(0)[:0], 5) == []


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_the_pictures_of_a_film(tmp_path: Path) -> None:
    pytest.importorskip("numpy")
    film = Path(__file__).parent / "fixtures" / "video" / "bars.webm"
    got = videos.pictures(film, 0, tmp_path)
    assert got and all(f["jpeg"].startswith(b"\xff\xd8") for f in got)


def test_the_document_is_what_the_parser_reads() -> None:
    about = {
        "provider": "youtube",
        "id": KEY,
        "url": WATCH,
        "channel": "Some <talks>",
        "duration": 90,
        "published": "2026-01-02",
        "chapters": [{"t": 0, "title": "Intro"}, {"t": 60, "title": "The end"}],
    }
    page = videos.document(
        about,
        'On "delay" & more',
        "What it is about.\n\nAnd <b>who</b>",
        [{"t": 0, "text": "good morning"}, {"t": 61, "text": "a < b"}],
        [{"t": 5, "jpeg": b"\xff\xd8one"}, {"t": 80, "jpeg": b"\xff\xd8two"}],
    )
    data = page.encode()
    assert reader.is_transcript(data)
    text = reader.parse(data)
    assert text.startswith('# On "delay" & more')
    assert "Some <talks> · 2026-01-02 · 1:30" in text
    assert "And <b>who</b>" in text
    assert "[0:00] good morning" in text and "[1:01] a < b" in text
    assert text.index("Intro") < text.index("good morning") < text.index("The end")
    assert "![0:05 — a < b](" in text and "![1:20 — a < b](" in text


# --------------------------------------------------------------- the queue


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[TestClient]:
    host = tmp_path / "prax.yaml"
    host.write_text("run:\n  videos: {}\nvideos: {pause_seconds: 0}\n", "utf-8")
    monkeypatch.setenv("PRAX_CONFIG", str(host))
    monkeypatch.setattr(videos, "missing", lambda: None)
    from prax.api import app

    with TestClient(app) as c:
        yield c


def _capture(key: str, words: str = "about delay lines") -> dict[str, Any]:
    url = f"https://www.youtube.com/watch?v={key}"
    about = {"provider": "youtube", "id": key, "url": url, "duration": 60}
    return {
        "url": url,
        "title": f"Talk {key}",
        "video": about,
        "note": "transcript",
        "html": videos.document(
            about, f"Talk {key}", "", [{"t": 0, "text": f"{key} {words}"}], []
        ),
    }


def _pass(client: TestClient, step: Videos) -> str | None:
    step.last = 0.0
    return step.run(Pass(Door("http://door", client=client)))


def test_a_channel_goes_through_the_queue_into_the_library(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = [
        {"site": "youtube", "key": k, "url": f"u{k}", "title": k, "duration": 60}
        for k in ("first11", "second1", "third11")
    ]
    monkeypatch.setattr(
        videos, "listing", lambda url: {"title": "T", "entries": entries}
    )

    def fetch(url: str, folder: Path, *, listed: str | None) -> dict[str, Any]:
        assert folder.is_dir() and listed
        if listed == "second1":
            raise videos.Gone("Private video")
        return _capture(str(listed))

    monkeypatch.setattr(videos, "fetch", fetch)
    got = client.post("/videos", json={"url": CHANNEL, "tags": ["talks"]}).json()
    assert got["kind"] == "list"
    step = Videos()
    said = [_pass(client, step) for _ in range(5)]
    assert said[0] is not None and "3 videos, 3 new" in said[0]
    assert said[4] is None
    q = client.get("/videos").json()
    assert q["counts"] == {"done": 2, "failed": 1}
    assert q["sources"][0]["title"] == "T" and q["sources"][0]["found"] == 3
    docs = [v["doc_id"] for v in q["videos"] if v["state"] == "done"]
    doc = client.get(f"/get/{docs[0]}").json()
    assert doc["meta"]["video"]["provider"] == "youtube"
    assert doc["meta"]["tags"] == ["talks"]
    assert doc["meta"]["capture"]["by"] == "videos"
    # the folder of a film goes with it
    assert not list((store.config.data_dir() / "videos").iterdir())
    # asked for again: held, and the list read again adds nothing
    held = client.post("/videos", json={"url": "https://youtu.be/first11"}).json()
    assert held["held"] == 1 and held["doc_id"] in docs
    client.post("/videos", json={"url": CHANNEL})
    line = _pass(client, step)
    assert line is not None and "0 new" in line
    # what failed is tried again when a person says so
    assert client.post("/videos/change", json={"action": "retry"}).json() == {
        "changed": 1
    }


def test_a_video_fetched_again_replaces_the_copy_held(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    words = iter(["what the browser saw", "every slide of it, and all that was said"])
    monkeypatch.setattr(
        videos, "fetch", lambda url, folder, listed: _capture(KEY, next(words))
    )
    step = Videos()
    client.post("/videos", json={"url": WATCH})
    _pass(client, step)
    old = client.get("/videos").json()["videos"][0]["doc_id"]
    assert client.post("/videos", json={"url": WATCH}).json()["held"] == 1
    client.post("/videos", json={"url": WATCH, "again": True})
    _pass(client, step)
    new = client.get("/videos").json()["videos"][0]["doc_id"]
    assert new != old
    assert client.get(f"/get/{old}").json()["meta"]["retired"]["of"] == new


def test_a_refusal_rests_the_step_and_costs_the_video_no_try(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(url: str, folder: Path, *, listed: str | None) -> dict[str, Any]:
        raise videos.Refused("HTTP Error 429")

    monkeypatch.setattr(videos, "fetch", refused)
    client.post("/videos", json={"url": WATCH})
    step = Videos()
    line = _pass(client, step)
    assert line is not None and "resting 1 h" in line
    row = client.get("/videos").json()["videos"][0]
    assert (row["state"], row["tries"]) == ("waiting", 0)
    assert row["next_at"] > store.now()
    assert _pass(client, step) is None  # not even asked of the door
    step.rest_until = 0.0
    client.post("/videos/change", json={"action": "retry"})
    line = _pass(client, step)
    assert line is not None and "resting 2 h" in line


def test_failures_in_a_row_are_not_the_videos(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(url: str, folder: Path, *, listed: str | None) -> dict[str, Any]:
        raise videos.Trouble("Unable to extract something")

    monkeypatch.setattr(videos, "fetch", broken)
    for i in range(4):
        client.post("/videos", json={"url": f"https://youtu.be/number{i}"})
    step = Videos()
    lines = [_pass(client, step) for _ in range(4)]
    assert "resting" not in str(lines[:3])
    assert "uv tool upgrade yt-dlp" in str(lines[3]) and "resting 1 h" in str(lines[3])
    assert sorted(v["tries"] for v in client.get("/videos").json()["videos"]) == [
        0,
        1,
        1,
        1,
    ]


def test_a_video_is_given_up_after_its_tries(client: TestClient) -> None:
    con = store.connect()
    got = store.want_videos(con, [{"site": "youtube", "key": KEY, "url": WATCH}])
    states = [
        store.video_done(con, got["ids"][0], error="no")
        for _ in range(store.VIDEO_TRIES)
    ]
    assert states == ["waiting"] * (store.VIDEO_TRIES - 1) + ["failed"]
    assert store.next_videos(con) == []


def test_one_asked_for_by_itself_goes_before_a_list(client: TestClient) -> None:
    con = store.connect()
    source = store.add_video_source(con, CHANNEL)
    listed = [{"site": "youtube", "key": f"listed{i}", "url": "l"} for i in range(2)]
    store.want_videos(con, listed, source_id=source["id"])
    store.want_videos(con, [{"site": "youtube", "key": KEY, "url": WATCH}])
    got = [v["key"] for v in store.next_videos(con, limit=5)]
    assert got == [KEY, "listed0", "listed1"]


# --------------------------------------------- its pictures, after all else


@pytest.fixture
def talk(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> int:
    """A talk with one slide on a host whose vision model has a role of its
    own, up and answering."""
    from prax import models, work
    from prax.capture import pipeline

    local = models.ModelSpec(
        name="eyes", kind="openai", base_url="http://127.0.0.1:1/v1", model="v"
    )
    monkeypatch.setattr(models, "resolve", lambda s: local if s == "vision" else None)
    monkeypatch.setattr(models, "ready", lambda spec: {"ok": True})
    monkeypatch.setattr(pipeline, "free", lambda step: step == "vision")
    monkeypatch.setattr(
        work,
        "role_work",
        lambda: {"llama-server-eyes": ("figures",), "marker": ("marker",)},
    )
    for table in (work._now, work._wanted, work._worked, work._asks):
        table.clear()
    c = _capture(KEY)
    png = b"\xff\xd8\xff\xe0 a slide"
    c["html"] = videos.document(
        c["video"], "Talk", "", [{"t": 0, "text": "said"}], [{"t": 5, "jpeg": png}]
    )
    body = {k: c[k] for k in ("url", "html", "title", "video")}
    return int(
        client.post("/ingest/html", json={**body, "mode": "video"}).json()["doc_id"]
    )


def _offered(client: TestClient) -> list[int]:
    items = client.get("/work/parse", params={"scope": "all"}).json()["items"]
    from prax.steps import leases

    leases.release("parse", [i["doc_id"] for i in items])
    return [i["doc_id"] for i in items]


def test_a_talks_slides_are_read_when_nothing_else_waits(
    client: TestClient, talk: int
) -> None:
    from prax import work

    con = store.connect()
    assert store.later_readings(con) == {"figures": [talk]}
    assert _offered(client) == [talk]
    demand = client.get("/work/demand", params={"plan": "true"}).json()
    assert demand["roles"]["llama-server-eyes"] == 1 and demand["readings"] == {}
    row = demand["plan"]["groups"][0]
    assert (row["later"], row["decision"]) == (True, "next")

    # another role has work: nothing of it is offered, or asks for the card
    work._worked["llama-server"] = work.time.monotonic()
    assert _offered(client) == []
    demand = client.get("/work/demand", params={"plan": "true"}).json()
    assert demand["roles"]["llama-server-eyes"] == 0
    assert demand["plan"]["groups"][0]["decision"] == "waits"
    work._worked["llama-server"] -= work.LATER_QUIET
    assert _offered(client) == [talk]
    # an ask holds the card, and a person's word opens it
    with work.asking():
        assert _offered(client) == []
        work.do_now("llama-server-eyes", "figures")
        assert _offered(client) == [talk]


def test_a_slide_being_read_keeps_the_card_until_it_is_done(
    client: TestClient, talk: int
) -> None:
    from prax import work
    from prax.steps import leases

    assert client.get("/work/parse").json()["items"][0]["doc_id"] == talk
    work._worked["llama-server"] = work.time.monotonic()
    demand = client.get("/work/demand").json()
    assert demand["roles"]["llama-server-eyes"] == 1
    leases.release("parse", [talk])
    assert client.get("/work/demand").json()["roles"]["llama-server-eyes"] == 0


def test_other_readings_go_before_the_slides_and_alone(
    client: TestClient, talk: int
) -> None:
    con = store.connect()
    c = _capture("another1")
    c["html"] = videos.document(
        c["video"], "B", "", [{"t": 0, "text": "b"}], [{"t": 1, "jpeg": b"\xff\xd8b"}]
    )
    body = {k: c[k] for k in ("url", "html", "title", "video")}
    other = client.post("/ingest/html", json={**body, "mode": "video"}).json()["doc_id"]
    assert _offered(client) == [talk]  # one at a time, the oldest first
    # someone asks for one: it stands with the rest, and goes first, alone
    store.request_reading(con, other, "figures", by="human")
    assert _offered(client) == [other]
    assert store.later_readings(con) == {"figures": [talk]}
    assert store.pending_readings(con, other)[0]["by"] == "human"


def test_a_list_given_up_is_not_listed_again(client: TestClient) -> None:
    con = store.connect()
    source = store.add_video_source(con, CHANNEL, follow=True)
    entries = [{"site": "youtube", "key": f"video{i}", "url": "u"} for i in range(3)]
    store.want_videos(con, entries, source_id=source["id"])
    body = {"action": "drop", "source_id": source["id"]}
    assert client.post("/videos/change", json=body).json() == {"changed": 3}
    assert store.next_videos(con) == [] and store.next_video_source(con) is None


def test_the_door_refuses_what_it_cannot_fetch(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert (
        client.post("/videos", json={"url": "https://example.org/x"}).status_code == 400
    )
    assert client.post("/videos", json={"url": "file:///etc/passwd"}).status_code == 400
    assert client.get("/videos", params={"state": "odd"}).status_code == 400
    assert client.post("/videos/change", json={"action": "odd"}).status_code == 400
    other = tmp_path / "other.yaml"
    other.write_text("run:\n  door: {}\n", "utf-8")
    monkeypatch.setenv("PRAX_CONFIG", str(other))
    assert client.post("/videos", json={"url": WATCH}).status_code == 409


def test_the_role_is_a_worker_of_one_step() -> None:
    from prax.host import roles

    got = {r.name: r for r in roles.roles({"door": {}, "worker": {}, "videos": {}})}
    argv = got["videos"].argv
    assert argv[argv.index("--steps") + 1] == "videos"
    assert got["videos"].after == "door"
    assert list(got) == ["door", "worker", "videos"]


def test_the_command_asks_and_says_how_far_it_is(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from prax_cli import library, main

    def prax(*words: str) -> str:
        a = main.build_parser().parse_args(["videos", *words])
        assert library.videos(Door("http://door", client=client), a) == 0
        return capsys.readouterr().out

    assert "no videos asked for yet" in prax()
    assert "in the queue" in prax(WATCH)
    monkeypatch.setattr(videos, "fetch", lambda url, folder, listed: _capture(KEY))
    assert "1 waiting" in prax()
    _pass(client, Videos())
    said = prax()
    assert "1 done" in said and f"Talk {KEY}" in said
    assert "held already, doc" in prax(WATCH)
    assert "listed next" in prax("--follow", CHANNEL)
    assert "not listed yet, followed" in prax()
    assert prax("--failed").count("done") == 1
    assert "0 videos" in prax("--retry")
    assert "0 videos dropped" in prax("--drop-list", "1")
