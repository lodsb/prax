"""Paths and settings.

``PRAX_DATA_DIR`` says where the store is; it is read at call time, not
import time, so tests point every module at a temporary directory by
setting the variable before the first store call. Everything else a host
chooses lives in ``prax.yaml`` in that directory (``PRAX_CONFIG`` names
another file): which model does which step (``prax.models``), which
modules a document is read against (``domains``), and the sections read
here — the embedder, the vector index, the reranker, parsing, citations
and the door itself.

A setting may still be given as an environment variable for one run
(``PRAX_EMBED=hash pytest``); the variable wins over the file. What
belongs in the environment and nowhere else: ``PRAX_DATA_DIR``,
``PRAX_CONFIG``, ``PRAX_TOKEN`` (a secret), ``PRAX_DOOR`` (which door a
client talks to), and the per-run switches ``PRAX_<STEP>``,
``PRAX_OFFLINE`` and ``PRAX_DEBUG``.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import time
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from prax import packs

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
ONTOLOGY_PATH = REPO_ROOT / "ontology"  # a directory of module files
CONFIG_NAME = "prax.yaml"
SECTIONS = (
    "models",  # named models (prax.models)
    "steps",  # which model does which step (prax.models)
    "domains",  # rules giving documents their ontology modules
    "embeddings",  # model, variant, providers, threads, arena
    "vectors",  # dtype, ef
    "rerank",  # model, variant, providers
    "parse",  # ocr_max_pages, max_layout_mb, layout_window
    "citations",  # mailto
    "door",  # cors_origins, inbox_scan_seconds, clock_seconds, fetch_private,
    # max_upload_mb
    "ontology",  # dir
    "graph",  # language: which of a thing's names this host shows
    "extraction",  # standard_names, world_dates: what the extract prompt asks;
    # part_chars, min_part_chars: the parts of a document read in full
    "paths",  # models (where fetched model files go), backup, llama_server
    "sources",  # what the importers need: github user and token
    "run",  # what `prax up` keeps alive on this host (prax.host.up)
    "host",  # commit_reserve_mb: what a role's start must leave free; broker:
    # a card role's server takes a lease of gpulease, broker_command: its gpu
    # command when not on the PATH (prax.host.lease)
    "budget",  # daily_usd, monthly_usd: what the paid steps may spend (prax.ml.budget)
    "schedule",  # the door's clock: maintain and backup (prax.host.schedule)
    "private",  # what looks personal (prax.wall.private); the owner's names
    "packs",  # the packs whose capability this host runs (docs/packs.md)
    "places",  # roots: each named share and where this host mounts it
    "faces",  # match (line, margin, neighbours), groups: measured per library
    "events",  # gap_hours, min_photos, ...: how photos are grouped into events
    "transcribe",  # device: where a recording is read (prax.ml.speech)
    "videos",  # command, height, pause_seconds: videos asked for (prax.capture.videos)
) + packs.setting_sections()  # and each pack's own section


class ConfigError(ValueError):
    """prax.yaml says something the code cannot follow."""


def data_dir() -> Path:
    return Path(os.environ.get("PRAX_DATA_DIR", REPO_ROOT / "data"))


def db_path() -> Path:
    return data_dir() / "prax.db"


def archive_dir() -> Path:
    return data_dir() / "archive"


def config_path() -> Path:
    return Path(os.environ.get("PRAX_CONFIG") or data_dir() / CONFIG_NAME)


# the last file parsed: its path, its (mtime, size) when read, its bytes, its data
_parsed: tuple[Path, tuple[int, int] | None, bytes, dict[str, Any]] | None = None


def document() -> dict[str, Any]:
    """``prax.yaml`` parsed, ``{}`` when there is none. The file is read on
    every call, so a person editing it sees the change at the next pass;
    it is parsed again only when its bytes changed. A search asked the
    file three or four things, and PyYAML's parse of a page is
    milliseconds on a desktop and tens of them on the board. The bytes are
    read again only when the file's time or size moved: a pass over every
    summary asked for a setting 14,758 times, and opening the file each
    time was two of its three seconds (2026-10-11)."""
    global _parsed
    path = config_path()
    try:
        st = path.stat()
    except OSError:
        return {}
    if not path.is_file():
        return {}
    seen = (st.st_mtime_ns, st.st_size)
    # a file changed in the last two seconds is read anyway: two writes in
    # one tick of the file system's clock may leave the same time and size
    # (git's "racily clean")
    settled = time.time_ns() - st.st_mtime_ns > 2_000_000_000
    if settled and _parsed is not None and _parsed[0] == path and _parsed[1] == seen:
        return _parsed[3]
    raw = path.read_bytes()
    # the stamp of a read inside the window is never trusted again: a second
    # write in the same tick would leave it standing (the review of
    # 2026-10-18); the first read after the window keeps one
    stamp = seen if settled else None
    if _parsed is not None and _parsed[0] == path and _parsed[2] == raw:
        _parsed = (path, stamp, raw, _parsed[3])
        return _parsed[3]
    data = yaml.safe_load(raw.decode("utf-8")) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a mapping at the top")
    unknown = [k for k in data if k not in SECTIONS]
    if unknown:
        raise ConfigError(
            f"{path}: unknown section{'s' if len(unknown) > 1 else ''}"
            f" {', '.join(sorted(unknown))}; known: {', '.join(SECTIONS)}"
        )
    _parsed = (path, stamp, raw, data)
    return data


# What one call asks of a setting for itself (``overriding``): a reading
# asked for "every page" says so for its extractor alone. A context
# variable, so two readings in two threads never see each other's; an
# environment variable set for one call was the whole process's.
_OVERRIDES: ContextVar[dict[str, str] | None] = ContextVar(
    "prax_overrides", default=None
)


@contextlib.contextmanager
def overriding(env: str, value: str) -> Iterator[None]:
    """``with config.overriding("PRAX_VISION_PAGES", "all"):`` — the
    setting behind that variable reads ``value`` in this thread until the
    block ends, above the environment and prax.yaml."""
    token = _OVERRIDES.set({**(_OVERRIDES.get() or {}), env: value})
    try:
        yield
    finally:
        _OVERRIDES.reset(token)


def setting(dotted: str, env: str | None = None, default: Any = None) -> Any:
    """One setting: what the call is overriding (``overriding``), then the
    environment variable when it is set (one run), then ``prax.yaml`` by
    dotted path (``embeddings.variant``), then the default."""
    if env:
        raw = (_OVERRIDES.get() or {}).get(env) or os.environ.get(env)
        if raw not in (None, ""):
            return raw
    node: Any = document()
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return default if node is None else node


def number(dotted: str, env: str | None = None, default: float = 0.0) -> float:
    value = setting(dotted, env, default)
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{dotted}: {value!r} is not a number") from exc


def whole(dotted: str, env: str | None = None, default: int = 0) -> int:
    return int(number(dotted, env, default))


YES = ("1", "true", "yes", "on")
NO = ("0", "false", "no", "off")


def flag(dotted: str, env: str | None = None, default: bool = False) -> bool:
    """A switch: a YAML bool, or one of the words of ``YES`` and ``NO``
    (what an environment variable carries). Anything else is refused:
    until 2026-11-09 each switch read its own words, four taking an
    unknown one as off and three as on, so a typo meant the opposite at
    half of them (structure review findings 44 and 54)."""
    value = setting(dotted, env, default)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    word = str(value).strip().lower()
    if word in YES:
        return True
    if word in NO:
        return False
    raise ConfigError(f"{dotted}: {value!r} is not on or off ({'/'.join(YES + NO)})")


@dataclass(frozen=True)
class Switch:
    dotted: str
    env: str | None
    default: bool


# every switch the code reads (``flag``), read once by ``check`` when the
# door, ``prax up`` and a worker start; a test holds it to the code's calls
SWITCHES = (
    Switch("door.fetch_private", "PRAX_FETCH_PRIVATE", False),
    Switch("parse.choose_reader", "PRAX_CHOOSE_READER", True),
    Switch("parse.comments", "PRAX_COMMENTS", True),
    Switch("parse.ocr_gpu", "PRAX_OCR_GPU", False),
    Switch("host.broker", "PRAX_BROKER", False),
    Switch("extraction.standard_names", "PRAX_EXTRACT_STANDARD", False),
    Switch("extraction.world_dates", "PRAX_EXTRACT_DATES", False),
    Switch("private.referenced", None, True),
    Switch("steps.ask.choose", "PRAX_ASK_CHOOSE", False),
)


# The keys a section of prax.yaml may hold, for every section whose keys
# the code reads one by one by dotted path; a key under a nested one
# (``faces.match.line``) is written with its dots. A key named here may
# hold anything below it (``places.roots`` names a host's shares). The
# sections left out have a grammar their reader checks: ``models`` and
# ``steps`` (prax.models), ``domains``, ``run`` (prax.host.roles),
# ``schedule`` (prax.host.schedule) and ``packs``, a list. A test holds
# the table to the code's reads (the quality review of 2026-11-11,
# finding 21: a mistyped key was read as absent, and its default served
# without a word).
_SESSION = ("providers", "threads", "arena")  # prax.ml.sessions, per section
KEYS: dict[str, frozenset[str]] = {
    section: frozenset(keys)
    for section, keys in {
        "embeddings": ("model", "variant", "door_providers", *_SESSION),
        "vectors": ("dtype", "ef", "serve"),
        "rerank": ("model", "variant", "url", "depth", *_SESSION),
        "parse": (
            "arxiv_id",
            "choose_reader",
            "comments",
            "figures",
            "formula_readings",
            "languages",
            "layout_window",
            "marker_mode",
            "marker_url",
            "marker_version",
            "max_layout_mb",
            "ocr_gpu",
            "ocr_language",
            "ocr_max_pages",
            "vision_dpi",
            "vision_max_pages",
            "vision_pages",
        ),
        "citations": ("mailto",),
        "door": (
            "clock_seconds",
            "cors_origins",
            "fetch_private",
            "inbox_scan_seconds",
            "max_upload_mb",
            "sqlite_cache_mb",
            "sqlite_journal_mb",
            "sqlite_mmap_mb",
            "vector_save_seconds",
        ),
        "ontology": ("dir",),
        "graph": (
            "edges",
            "label_languages",
            "language",
            "min_documents",
            "neighbours",
            "per_type",
        ),
        "extraction": ("min_part_chars", "part_chars", "standard_names", "world_dates"),
        "paths": ("backup", "llama_server", "models"),
        "sources": ("github.token", "github.user"),
        "host": ("broker", "broker_command", "broker_priority", "commit_reserve_mb"),
        "budget": ("daily_usd", "monthly_usd"),
        "private": (
            "head",
            "names",
            "paths",
            "referenced",
            "strong",
            "weak",
            "weak_needed",
        ),
        "places": ("live_clips.suffixes", "live_clips.tags", "reference", "roots"),
        "faces": (
            "groups.floor",
            "groups.min_samples",
            "groups.min_size",
            "groups.neighbours",
            "match.line",
            "match.margin",
            "match.neighbours",
            "model",
        ),
        "transcribe": ("device",),
        "videos": ("command", "height", "pause_seconds"),
        "events": (
            "burst_hours",
            "folder_share",
            "gap_hours",
            "min_photos",
            "place_share",
        ),
        **{p.settings: p.setting_keys for p in packs.PACKS if p.settings},
    }.items()
}


def unknown_keys(data: dict[str, Any] | None = None) -> list[str]:
    """Every key of ``prax.yaml`` (or ``data``) under a section of ``KEYS``
    that the table does not name, dotted (``door.sqlite_cahce_mb``)."""

    def walk(section: str, node: Any, prefix: str) -> Iterator[str]:
        if not isinstance(node, dict):
            return
        known = KEYS[section]
        for key, value in node.items():
            path = f"{prefix}{key}"
            if path in known:
                continue
            if isinstance(value, dict) and any(k.startswith(f"{path}.") for k in known):
                yield from walk(section, value, f"{path}.")
            else:
                yield f"{section}.{path}"

    doc = document() if data is None else data
    return [
        key
        for section in sorted(KEYS)
        if section in doc
        for key in walk(section, doc[section], "")
    ]


def check() -> None:
    """Every switch read once and every key of a known section named; a
    ``ConfigError`` naming each bad one. A mistyped switch was found only
    when a parse read it, and failed the batch or every document it
    touched (the quality review of 2026-11-11, findings 20 and 37); a
    mistyped key was never found (finding 21)."""
    bad = []
    for s in SWITCHES:
        try:
            flag(s.dotted, s.env, s.default)
        except ConfigError as exc:
            bad.append(str(exc))
    for key in unknown_keys():
        section = key.split(".", 1)[0]
        bad.append(
            f"{key} is not a setting; {section} knows"
            f" {', '.join(sorted(KEYS[section]))}"
        )
    if bad:
        raise ConfigError("; ".join(bad))


def host_packs() -> list[str]:
    """The packs whose capability this host runs (``packs:``,
    docs/packs.md); ``PRAX_PACKS`` overrides it for one run."""
    return words("packs", "PRAX_PACKS")


def split_command(raw: object, posix: bool = os.name != "nt") -> list[str] | None:
    """A command setting as its argv, or None for none: a YAML list as it
    is, a string split as its platform's shell would, so a Windows path
    keeps its backslashes (a quoted word loses its quotes). One reader for
    every command a host names (``music.homr``, ``host.broker_command``):
    POSIX ``shlex`` made ``C:\\homr\\homr.exe`` ``C:homrhomr.exe``."""
    if not raw:
        return None
    if isinstance(raw, (list, tuple)):
        return [str(w) for w in raw]
    if posix:
        return shlex.split(str(raw))
    return [w.strip('"') for w in shlex.split(str(raw), posix=False)]


def command(dotted: str, env: str | None = None) -> list[str] | None:
    """A command setting (``split_command``), by dotted path."""
    return split_command(setting(dotted, env, None))


def words(
    dotted: str, env: str | None = None, default: tuple[str, ...] = ()
) -> list[str]:
    """A list setting: a YAML list, or a comma-separated string (which is
    what an environment variable can carry)."""
    value = setting(dotted, env, None)
    if value is None:
        return list(default)
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(part).strip() for part in value if str(part).strip()]
    raise ConfigError(f"{dotted}: expected a list or a comma-separated string")
