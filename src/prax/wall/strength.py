"""How strong the administrator's token is. The door has no lock-out, and
a LAN or a tailnet is a network, so a short token can be guessed there.

``weakness`` is the one check. The door says it in its log at start, the
supervisor in its status (``prax up --status``), and ``GET /session`` to
the administrator, which the web page shows in its settings and on the
Admin page. It reads nothing of prax, so the supervisor can call it
without the door's packages.
"""

from __future__ import annotations

SHORT = 24  # characters; a token shorter than this is guessable


def weakness(secret: str | None) -> str | None:
    """What is wrong with ``secret`` as the administrator's token, or None.
    No token is not weak: the door then admits loopback clients only."""
    if not secret or len(secret) >= SHORT:
        return None
    return (
        f"the admin token (PRAX_TOKEN) is {len(secret)} characters, and a"
        " network can guess that: use a long random one"
        " (python -c 'import secrets; print(secrets.token_urlsafe(32))')"
    )
