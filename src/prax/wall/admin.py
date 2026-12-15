"""Where this machine sets the administrator's token, and changing it there.

The token is one secret in several places: the environment a service
manager gives ``prax up``, the one a terminal gives the command and the MCP
server, and ``door.token`` for a host with neither
(``prax.host.roles.environment``). ``find`` lists the files that set it and
``change`` writes a new one to all of them or to none. Neither reaches a
process that runs already: it keeps the token it started with.

The places looked in: ``environment.d/*.conf`` and ``prax/*.env`` under the
user's configuration directory, and ``up.env`` and ``door.token`` in the
data directory. A token set anywhere else (a shell's profile, a Windows
user variable) is not found, and ``change`` refuses rather than leave that
place with the old one.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

# the assignment as a shell or a systemd environment file writes it; a
# comment after the value stays
_LINE = re.compile(
    r"""^(?P<head>[ \t]*(?:export[ \t]+)?PRAX_TOKEN=)"""
    r"""(?P<value>"[^"\r\n]*"|'[^'\r\n]*'|[^\s"']+)""",
    re.MULTILINE,
)


@dataclass(frozen=True)
class Place:
    """One file that sets the token, and the token it sets."""

    path: Path
    token: str
    bare: bool = False  # the whole file is the token (``door.token``)


def _config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def _read(path: Path) -> str:
    with open(path, encoding="utf-8", newline="") as f:  # its line ends kept
        return f.read()


def find(data_dir: Path) -> list[Place]:
    """The files on this machine that set the token. A file that sets it
    twice counts with its last, which is the one that holds."""
    home = _config_home()
    files = [
        *sorted((home / "environment.d").glob("*.conf")),
        *sorted((home / "prax").glob("*.env")),
        data_dir / "up.env",
    ]
    places = []
    for path in files:
        if path.is_file() and (found := list(_LINE.finditer(_read(path)))):
            places.append(Place(path, found[-1]["value"].strip("\"'")))
    bare = data_dir / "door.token"
    if bare.is_file() and (token := _read(bare).strip()):
        places.append(Place(bare, token, bare=True))
    return places


def _stage(path: Path, text: str, mode: int) -> Path:
    """``text`` in a file beside ``path``, ready to take its place."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.chmod(name, mode)
    return Path(name)


def change(data_dir: Path) -> tuple[str, list[Path]]:
    """Make a token and write it to every file that sets one; the token and
    the files. With none set anywhere it goes to ``door.token``. Every new
    file is written before the first replaces the old, so a directory that
    cannot be written changes nothing. ``ValueError`` when the environment
    has a token that no file found here sets."""
    places = find(data_dir)
    here = os.environ.get("PRAX_TOKEN")
    if here and not places:
        raise ValueError(
            "PRAX_TOKEN is set in this environment, but by no file prax knows"
            " (environment.d, ~/.config/prax, the data directory): change it"
            " where it is set"
        )
    new = secrets.token_urlsafe(32)
    if not places:
        places = [Place(data_dir / "door.token", "", bare=True)]
    staged: list[tuple[Path, Path]] = []
    try:
        for p in places:
            path = p.path.resolve()  # a link stays a link
            text = (
                f"{new}\n"
                if p.bare
                else _LINE.sub(lambda m: m["head"] + new, _read(path))
            )
            mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
            staged.append((_stage(path, text, mode), path))
        for ready, path in staged:
            os.replace(ready, path)
    finally:
        for ready, _ in staged:
            ready.unlink(missing_ok=True)
    return new, [p.path for p in places]


def reload_user_manager(paths: list[Path]) -> bool | None:
    """Have systemd's user manager read ``environment.d`` again, so a unit
    it starts from now on gets the new token. None when none of ``paths``
    is there or the host has no systemd; else whether it did."""
    if not any(p.parent.name == "environment.d" for p in paths):
        return None
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        return None
    done = subprocess.run(
        [systemctl, "--user", "daemon-reload"], capture_output=True, check=False
    )
    return done.returncode == 0
