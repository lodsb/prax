"""Videos fetched without a browser: a channel's list, and one video as
the document the browser extension would have made of it.

yt-dlp does the fetching (https://github.com/yt-dlp/yt-dlp), a program of
its own that this module runs and never imports: the sites change under
it, so it is upgraded on its own (``uv tool upgrade yt-dlp``), apart from
prax and its lock file. What comes back:

1. **What the site says** of the video: title, channel, date, chapters,
   which captions there are (``details``).
2. **The captions**, one track (``choose_track``): a person's before an
   automatic one, and of the automatic ones the language spoken, never a
   machine's translation (asked for every track in English, YouTube
   answered 429 to the translations, 2026-12-31). They are grouped into
   paragraphs that open with their moment (``paragraphs``).
3. **The pictures**: the video is fetched small and without sound, its key
   frames are compared, and a picture is kept where the image has settled
   and is not one of the last few (``moments``). A slide gives one
   picture, a step on it another. The video file goes with its folder.
4. **The document**: the HTML ``prax.parsers.video`` reads (``document``),
   the shape the extension sends.

Everything here runs on the worker's side of the door and opens no
database. The queue is the store's (``store.want_videos``), the pace the
``videos`` step's (``prax.steps.videos``).
"""

from __future__ import annotations

import base64
import html
import json
import re
import shutil
import subprocess
import urllib.parse
from pathlib import Path
from typing import Any

from prax import config
from prax.text.chunking import format_time

HEIGHT = 720  # the picture fetched: a slide's small print is readable at it
MAX_MB = 3000  # a video larger than this is not fetched
FETCH_SECONDS = 3600.0
ASK_SECONDS = 300.0

# the pictures: at most this many a minute and a video, the extension's cap
PER_MINUTE = 2.0
MOST = 150
FEWEST = 12
SMALL = (64, 36)  # what is compared
CHANGED = 24  # a pixel differs when a colour moved by more than this, of 255
ANOTHER = 0.05  # the share of pixels that makes another picture
MOVING = 0.1  # more than this since the last sample and to the next: a cut
LOOK_BACK = 6  # not one of the last few: a talk cuts between two cameras
SPARSE_SECONDS = 12.0  # key frames further apart than this miss slides


class Trouble(RuntimeError):
    """A video that could not be fetched this time."""


class Gone(Trouble):
    """A video nobody can fetch: private, taken down, for members."""


class Refused(Trouble):
    """The site refused prax, not the video: too many requests, a bot
    check. Every other video would be refused as well, for a while."""


# what yt-dlp prints of each, matched on its ERROR lines. Its wiki: "This
# content isn't available, try again later" is the rate limit, although it
# names the video
_REFUSED = re.compile(
    r"HTTP Error 429|Too Many Requests|not a bot|try again later|rate.?limit",
    re.IGNORECASE,
)
_GONE = re.compile(
    r"private video|video (?:is )?unavailable|has been removed|no longer available"
    r"|members.only|join this channel|account .*terminated|confirm your age"
    r"|not available in your country|copyright|requires payment"
    r"|does not exist|Unsupported URL",
    re.IGNORECASE,
)


# ------------------------------------------------------------- the program


def program() -> str | None:
    """The yt-dlp to run: ``videos.command``, else the one on the PATH, else
    where ``uv tool`` puts it (a service has no ``~/.local/bin`` on its
    PATH). None when there is none."""
    named = config.setting("videos.command", "PRAX_YT_DLP")
    if named:
        return shutil.which(str(named)) or (
            str(named) if Path(str(named)).is_file() else None
        )
    here = Path.home() / ".local" / "bin" / "yt-dlp"
    return shutil.which("yt-dlp") or (str(here) if here.is_file() else None)


def missing() -> str | None:
    """What this host lacks to fetch videos, or None."""
    if program() is None:
        return 'yt-dlp is not installed (uv tool install "yt-dlp[default]")'
    if shutil.which("ffmpeg") is None:
        return "ffmpeg is not installed"
    return None


def _run(args: list[str], *, seconds: float) -> str:
    """yt-dlp's answer on stdout, or the ``Trouble`` its errors name. The
    address goes last, after ``--``, so it is never read as an option; a
    config file of the user's is not read."""
    argv = [program() or "yt-dlp", "--ignore-config", "--no-progress"]
    if shutil.which("node"):
        argv += ["--js-runtimes", "node"]  # beside deno, its default
    try:
        out = subprocess.run(
            [*argv, *args], capture_output=True, timeout=seconds, check=False
        )
    except subprocess.TimeoutExpired as exc:
        raise Trouble(f"yt-dlp took longer than {seconds:.0f} s") from exc
    if out.returncode != 0:
        said = out.stderr.decode("utf-8", "replace")
        errors = [x[6:].strip() for x in said.splitlines() if x.startswith("ERROR:")]
        raise trouble("; ".join(errors) or said.strip()[-300:] or "yt-dlp failed")
    return out.stdout.decode("utf-8", "replace")


def trouble(said: str) -> Trouble:
    """What sort of failure yt-dlp's words are."""
    text = said[:400]
    if _REFUSED.search(said):
        return Refused(text)
    if _GONE.search(said):
        return Gone(text)
    return Trouble(text)


# -------------------------------------------------------------- the address


def video_of(url: str) -> dict[str, str] | None:
    """The one YouTube video an address names (``site``, ``key``, ``url``),
    or None: a watch page, a short link, an embedded player. A watch page
    inside a playlist is the video."""
    parts = urllib.parse.urlsplit(url.strip())
    host = re.sub(r"^(www|m|music)\.", "", parts.netloc.lower())
    key = None
    if host == "youtu.be":
        key = parts.path.strip("/").split("/")[0]
    elif host in ("youtube.com", "youtube-nocookie.com"):
        key = dict(urllib.parse.parse_qsl(parts.query)).get("v")
        if not key:
            m = re.match(r"/(?:embed|shorts|live)/([\w-]+)", parts.path)
            key = m.group(1) if m else None
    if not key or not re.fullmatch(r"[\w-]{6,20}", key):
        return None
    return {
        "site": "youtube",
        "key": key,
        "url": f"https://www.youtube.com/watch?v={key}",
    }


def is_list(url: str) -> bool:
    """Whether an address is a YouTube channel or playlist."""
    parts = urllib.parse.urlsplit(url.strip())
    host = re.sub(r"^(www|m|music)\.", "", parts.netloc.lower())
    return (
        host == "youtube.com"
        and video_of(url) is None
        and bool(re.match(r"/(@[^/]+|channel/|c/|user/|playlist)", parts.path))
    )


# ---------------------------------------------------------------- the list


def listing(url: str) -> dict[str, Any]:
    """The videos behind an address: ``title`` and ``entries`` (``site``,
    ``key``, ``url``, ``title``, ``duration``), without asking for any of
    them. A channel's own address lists its tabs; its shorts are left out,
    and so is what has not been shown yet."""
    got = json.loads(
        _run(["--flat-playlist", "-J", "--", url], seconds=ASK_SECONDS) or "{}"
    )
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    _entries(got, entries, seen, whole="/shorts" not in url)
    return {"title": got.get("title"), "entries": entries}


def _entries(
    node: dict[str, Any],
    out: list[dict[str, Any]],
    seen: set[tuple[str, str]],
    *,
    whole: bool,
) -> None:
    if node.get("_type") == "playlist":
        page = str(node.get("webpage_url") or "")
        if whole and page.rstrip("/").endswith("/shorts"):
            return
        for e in node.get("entries") or []:
            if e:
                _entries(e, out, seen, whole=whole)
        return
    site = str(node.get("extractor_key") or node.get("ie_key") or "").lower()
    key, url = str(node.get("id") or ""), node.get("webpage_url") or node.get("url")
    if not site or not key or not url or (site, key) in seen:
        return
    if node.get("live_status") in ("is_live", "is_upcoming"):
        return
    seen.add((site, key))
    out.append(
        {
            "site": site,
            "key": key,
            "url": str(url),
            "title": node.get("title"),
            "duration": int(node.get("duration") or 0) or None,
        }
    )


# --------------------------------------------------------------- one video


def fetch(url: str, folder: Path, *, listed: str | None = None) -> dict[str, Any]:
    """One video as a capture: ``html``, ``title``, ``url``, ``video`` (what
    ``POST /ingest/html`` takes) and a ``note`` of what came. ``folder`` is
    the caller's, for the files, and the caller's to remove. ``listed`` is
    the title its list gave it, in English where the channel has one: it
    stands for a title in a language this host does not expect."""
    from prax.text import language

    info = details(url, folder)
    if info.get("live_status") in ("is_live", "is_upcoming"):
        raise Trouble(f"not over yet: {info['live_status']}")
    track = choose_track(info)
    paras = paragraphs(captions(track, folder)) if track else []
    duration = int(info.get("duration") or 0)
    film = film_of(folder)
    frames = pictures(film, duration, folder)
    film.unlink(missing_ok=True)
    if not paras and not frames:
        raise Trouble("neither captions nor pictures")
    video = {
        "provider": str(info.get("extractor_key") or "").lower(),
        "id": str(info["id"]),
        "url": str(info.get("webpage_url") or url),
        "channel": info.get("channel") or info.get("uploader") or "",
        "duration": duration,
        "published": _day(info.get("release_date") or info.get("upload_date")),
        "captions": ("asr" if track["auto"] else "uploaded") if track else None,
        "language": track["language"] if track else None,
        "chapters": [
            {"t": int(c.get("start_time") or 0), "title": str(c.get("title") or "")}
            for c in info.get("chapters") or []
        ],
    }
    title = str(info.get("title") or info["id"])
    spoken = str(info.get("language") or "")
    if listed and spoken and not any(_speaks(spoken, x) for x in language.expected()):
        title = listed
    said = (
        f"transcript ({track['language']}{', automatic' if track['auto'] else ''},"
        f" {len(paras)} paragraphs)"
        if track
        else "no captions"
    )
    return {
        "url": video["url"],
        "title": title,
        "video": video,
        "note": f"{said}, {len(frames)} pictures, fetched with yt-dlp",
        "html": document(
            video, title, str(info.get("description") or ""), paras, frames
        ),
    }


def details(url: str, folder: Path) -> dict[str, Any]:
    """What the site says of the video, kept as ``info.json`` in ``folder``:
    the captions and the film are fetched from it, so the page is asked for
    once."""
    said = _run(["--no-playlist", "-J", "--", url], seconds=ASK_SECONDS)
    info = json.loads(said or "{}")
    if not isinstance(info, dict) or not info.get("id"):
        raise Trouble("yt-dlp said nothing of the video")
    (folder / "info.json").write_text(json.dumps(info), encoding="utf-8")
    return info


def _day(text: Any) -> str:
    m = re.fullmatch(r"(\d{4})(\d\d)(\d\d)", str(text or ""))
    return "-".join(m.groups()) if m else ""


# ------------------------------------------------------------ the captions


def _speaks(track: str, language: str) -> bool:
    return track.lower().split("-")[0] == language.lower().split("-")[0]


def choose_track(info: dict[str, Any]) -> dict[str, Any] | None:
    """The one caption track to read (``name``, ``auto``, ``language``): a
    person's in the library's language, in the language spoken, in one the
    host expects, or in any; else the automatic one of what was spoken
    (YouTube names it ``en-orig``; every other automatic track is a
    translation of it). None without any."""
    from prax.text import language

    spoken = str(info.get("language") or "")
    wanted = [language.canonical(), spoken, *language.expected()]
    written = [k for k in info.get("subtitles") or {} if k != "live_chat"]
    for lang in filter(None, wanted):
        for name in written:
            if _speaks(name, lang):
                return {"name": name, "auto": False, "language": name}
    if written:
        return {"name": written[0], "auto": False, "language": written[0]}
    auto = list(info.get("automatic_captions") or {})
    heard = [k for k in auto if k.endswith("-orig")]
    heard.sort(key=lambda k: not (spoken and _speaks(k, spoken)))
    if not heard and spoken:
        heard = [k for k in auto if k == spoken]
    if not heard:
        return None
    name = heard[0]
    return {"name": name, "auto": True, "language": name.removesuffix("-orig")}


def captions(track: dict[str, Any], folder: Path) -> list[dict[str, Any]]:
    """The track's lines, ``{start, end, text}`` in seconds."""
    _run(
        [
            "--load-info-json",
            str(folder / "info.json"),
            "--skip-download",
            "--write-auto-subs" if track["auto"] else "--write-subs",
            "--sub-langs",
            re.escape(track["name"]),
            "--sub-format",
            "json3/vtt",
            "-o",
            str(folder / "captions.%(ext)s"),
        ],
        seconds=ASK_SECONDS,
    )
    for path in sorted(folder.glob("captions.*")):
        text = path.read_text(encoding="utf-8", errors="replace")
        return from_json3(text) if path.suffix == ".json3" else from_vtt(text)
    raise Trouble(f"the captions ({track['name']}) did not come")


def from_json3(text: str) -> list[dict[str, Any]]:
    """YouTube's own form: events of segments, in milliseconds."""
    out = []
    for e in json.loads(text or "{}").get("events") or []:
        words = "".join(str(s.get("utf8") or "") for s in e.get("segs") or [])
        words = " ".join(words.split())
        if words:
            start = float(e.get("tStartMs") or 0) / 1000
            end = start + float(e.get("dDurationMs") or 0) / 1000
            out.append({"start": start, "end": end, "text": words})
    return out


_CUE = re.compile(r"\s*([\d:.,]+)\s+-->\s+([\d:.,]+)")


def from_vtt(text: str) -> list[dict[str, Any]]:
    """WebVTT, what every other site has: cues, their tags dropped."""

    def seconds(stamp: str) -> float:
        out = 0.0
        for part in stamp.replace(",", ".").split(":"):
            out = out * 60 + float(part or 0)
        return out

    out = []
    lines = text.replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        cue = _CUE.match(lines[i])
        i += 1
        if not cue:
            continue
        said = []
        while i < len(lines) and lines[i].strip():
            said.append(html.unescape(re.sub(r"<[^>]*>", "", lines[i])))
            i += 1
        words = " ".join(" ".join(said).split())
        if words:
            start, end = seconds(cue.group(1)), seconds(cue.group(2))
            out.append({"start": start, "end": end, "text": words})
    return out


PAUSE = 1.5  # seconds of silence that end a paragraph
LONG = 280  # characters after which a sentence's end does
LONGEST = 420


def paragraphs(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Caption lines run together as the extension runs them (``lib.js``,
    ``groupCaptions``): until a pause, a sentence's end past some length, or
    a length. A line the automatic track repeats is folded."""
    out: list[dict[str, Any]] = []
    for line in lines:
        if not out:
            out.append(dict(line))
            continue
        cur = out[-1]
        if cur["text"].endswith(line["text"]):
            continue
        ended = re.search(r"[.!?…][\"')\]]?$", cur["text"]) is not None
        if (
            line["start"] - cur["end"] > PAUSE
            or (ended and len(cur["text"]) >= LONG)
            or len(cur["text"]) + len(line["text"]) > LONGEST
        ):
            out.append(dict(line))
        else:
            cur["text"] += " " + line["text"]
            cur["end"] = max(cur["end"], line["end"])
    return [{"t": int(p["start"]), "text": p["text"]} for p in out]


# ------------------------------------------------------------ the pictures


def film_of(folder: Path) -> Path:
    """The video's picture as a file in ``folder``, without its sound where
    the site has it so: H.264 first, which ffmpeg reads fastest."""
    height = int(config.number("videos.height", None, HEIGHT))
    small = f"[height<={height}]"
    _run(
        [
            "--load-info-json",
            str(folder / "info.json"),
            "-f",
            f"bv*{small}[vcodec^=avc1]/bv*{small}/b{small}/bv*/b",
            "--max-filesize",
            f"{MAX_MB}M",
            "-o",
            str(folder / "film.%(ext)s"),
        ],
        seconds=FETCH_SECONDS,
    )
    for path in sorted(folder.glob("film.*")):
        if path.suffix != ".part":
            return path
    raise Trouble(f"the video did not come (larger than {MAX_MB} MB?)")


def _ffmpeg(args: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", *args], capture_output=True, check=False
    )


def samples(film: Path, *, every: float | None = None) -> tuple[list[float], Any]:
    """The film's key frames, small: their seconds and an array of pictures.
    A key frame is decoded alone, so an hour takes some ten seconds. With
    ``every`` the whole film is decoded and a picture taken every so many
    seconds."""
    import numpy as np

    w, h = SMALL
    fast = [] if every else ["-skip_frame", "nokey"]
    step = f"fps=1/{every}," if every else ""
    out = _ffmpeg(
        [
            *fast,
            "-i",
            str(film),
            "-an",
            "-vf",
            f"{step}scale={w}:{h}:flags=area,showinfo",
            "-fps_mode",
            "passthrough",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "-",
        ]
    )
    times = [float(t) for t in re.findall(rb"pts_time:\s*(-?[\d.]+)", out.stderr)]
    size = w * h * 3
    n = min(len(times), len(out.stdout) // size)
    if out.returncode != 0 and not n:
        said = out.stderr.decode("utf-8", "replace").strip()[-200:]
        raise Trouble(f"ffmpeg cannot read the video: {said}")
    shown = np.frombuffer(out.stdout[: n * size], np.uint8).reshape(n, h, w, 3)
    return times[:n], shown.astype(np.int16)


def moments(times: list[float], shown: Any, most: int) -> list[float]:
    """When to take a picture: where the image has settled (it is the next
    sample's too, or was the last one's) and is none of the last few kept.
    More than ``most`` and the line for another picture rises until they
    fit: a film changes all the time, a slide does not."""

    def differ(a: int, b: int) -> float:
        return float((abs(shown[a] - shown[b]).max(axis=2) > CHANGED).mean())

    n = len(times)
    steps = [differ(i, i + 1) for i in range(n - 1)]
    line = ANOTHER
    while True:
        kept: list[int] = []
        for i in range(n):
            near = steps[max(0, i - 1) : i + 1]
            if near and min(near) > MOVING:
                continue
            if all(differ(i, k) > line for k in kept[-LOOK_BACK:]):
                kept.append(i)
        if len(kept) <= most or line >= 1:
            return [times[i] for i in (kept or [0] if n else [])][:most]
        line *= 1.25


def pictures(film: Path, duration: int, folder: Path) -> list[dict[str, Any]]:
    """The film's pictures worth keeping, ``{t, jpeg}`` in order."""
    times, shown = samples(film)
    if len(times) < 2 or (times[-1] - times[0]) / (len(times) - 1) > SPARSE_SECONDS:
        times, shown = samples(film, every=4)
    minutes = (duration or (times[-1] if times else 0)) / 60
    most = max(FEWEST, min(MOST, round(minutes * PER_MINUTE)))
    out = []
    for t in moments(times, shown, most):
        got = _ffmpeg(
            ["-ss", f"{max(0.0, t):.3f}", "-i", str(film), "-frames:v", "1"]
            + ["-q:v", "4", "-f", "image2pipe", "-c:v", "mjpeg", "-"]
        )
        if got.stdout:
            out.append({"t": int(t), "jpeg": got.stdout})
    return out


# ------------------------------------------------------------ the document


def document(
    video: dict[str, Any],
    title: str,
    description: str,
    paras: list[dict[str, Any]],
    frames: list[dict[str, Any]],
) -> str:
    """The HTML ``prax.parsers.video`` reads, as the extension writes it
    (``lib.js``, ``videoHtml``): a picture stands before the first paragraph
    at or after its moment, with that paragraph's opening words."""
    e = html.escape
    url = str(video.get("url") or "")
    sep = "&" if "?" in url else "?"
    body: list[str] = []
    left = list(frames)

    def picture(f: dict[str, Any], near: dict[str, Any] | None) -> None:
        words = " ".join(near["text"].split()[:12]) if near else "frame"
        src = base64.b64encode(f["jpeg"]).decode("ascii")
        body.append(
            f'<figure data-t="{f["t"]}"><img src="data:image/jpeg;base64,{src}" alt="">'
            f"<figcaption>{format_time(f['t'])} — {e(words)}</figcaption></figure>"
        )

    for p in paras:
        while left and left[0]["t"] <= p["t"]:
            picture(left.pop(0), p)
        body.append(
            f'<p data-t="{p["t"]}"><a href="{e(url)}{e(sep)}t={p["t"]}s">'
            f"{format_time(p['t'])}</a> {e(p['text'])}</p>"
        )
    for f in left:
        picture(f, paras[-1] if paras else None)
    about = "\n".join(
        f"<p>{e(x.strip())}</p>" for x in description.splitlines() if x.strip()
    )
    byline = [video.get("channel"), video.get("published")]
    if video.get("duration"):
        byline.append(format_time(int(video["duration"])))
    said = e(json.dumps(video, ensure_ascii=False))
    line = e(" · ".join(str(b) for b in byline if b))
    parts = [
        "<!doctype html>",
        f'<html><head><meta charset="utf-8"><title>{e(title)}</title>',
        f'<meta name="prax-video" content="{said}">',
        '<meta name="generator" content="prax videos"></head>',
        f'<body><article class="prax-video">\n<h1>{e(title)}</h1>',
        f'<p class="byline">{line} · <a href="{e(url)}">{e(url)}</a></p>',
        *([f'<section class="description">\n{about}\n</section>'] if about else []),
        '<section class="transcript">',
        *body,
        "</section>\n</article></body></html>\n",
    ]
    return "\n".join(parts)
