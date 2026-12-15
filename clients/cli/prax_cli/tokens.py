"""`prax token`: the named API tokens beside the administrator's (stage U).

A named token sees only the modules it is given and, unless told, no
document marked or suspected personal. A reader reads; a contributor also
adds to the library and changes it (migration 58). The secret is printed
once, when the token is made, and is kept nowhere: the door stores its
hash. ``admin`` is the administrator's own, which no door holds: the files
of this machine that set it (``prax.wall.admin``)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from prax.client import Door

from . import out

ACTIONS = ("add", "list", "role", "remove", "admin")


def _admin(a: Any) -> int:
    """Where the administrator's token is set here; ``--new`` changes it."""
    from prax import config
    from prax.wall import admin, strength

    data_dir = Path(a.data_dir).resolve() if a.data_dir else config.data_dir()
    if not a.new:
        places = admin.find(data_dir)
        here = os.environ.get("PRAX_TOKEN")
        for p in places:
            out.say(f"{p.path}   {len(p.token)} characters")
        if not places:
            out.say(
                "PRAX_TOKEN is set in this environment, by no file prax knows"
                if here
                else "no admin token is set here: the door admits this machine only"
            )
        if len({p.token for p in places}) > 1:
            out.warn("these files do not hold the same token")
        elif here and places and here != places[0].token:
            out.warn("this terminal has another token: open a new one")
        for weak in sorted({w for p in places if (w := strength.weakness(p.token))}):
            out.warn(weak)
        out.hint("  prax token admin --new makes a new one and writes it there")
        return 0
    try:
        new, paths = admin.change(data_dir)
    except ValueError as exc:
        out.fail(str(exc))
        return 2
    except OSError as exc:  # not the door's: main reads one as "no door"
        out.fail(
            f"a token file could not be written: {exc}",
            "prax token admin shows what each file holds now",
        )
        return 1
    reloaded = admin.reload_user_manager(paths)
    out.say("a new admin token, written to:")
    for path in paths:
        out.say(f"  {path}")
    print(new)
    if reloaded is False:
        out.warn(
            "systemd did not read it again: run systemctl --user daemon-reload"
            " before the restart"
        )
    where = f" --data-dir {a.data_dir}" if a.data_dir else ""
    out.say("The door keeps the old one until prax up starts again. Next:")
    out.say(
        f"  1. prax up{where} --stop; systemd, where it runs prax up, starts it"
        " again. Elsewhere start it from a new terminal."
    )
    out.say("  2. Open a new terminal, and start Claude Code again from it.")
    out.say(
        "  3. Enter it in the web page (Settings, Access), the browser"
        " extension and every other machine that uses this door."
    )
    return 0


def token(door: Door, a: Any) -> int:
    if a.action == "admin":
        return _admin(a)
    if a.new:
        out.fail("--new is for the administrator's token", "prax token admin --new")
        return 2
    if a.action == "list":
        rows = door.get_json("/tokens")["tokens"]
        if a.json:
            print(json.dumps(rows, indent=1))
            return 0
        if not rows:
            out.say("no named tokens: only the administrator's (PRAX_TOKEN)")
            return 0
        for r in rows:
            sees = ", ".join(r["domains"]) if r["domains"] else "every module"
            personal = "personal too" if r["personal"] else "no personal documents"
            out.say(
                f"{out.bold(r['name'])}   {r['role']} · {sees} · {personal}"
                + out.dim(f" · made {r['created_at']}")
            )
        return 0
    if not a.name:
        out.fail("which token?", f"prax token {a.action} NAME")
        return 2
    if a.action == "remove":
        door.delete_json(f"/tokens/{a.name}")
        out.say(f"removed {a.name}: its secret opens nothing any more")
        return 0
    if a.action == "role":
        if a.role is None:
            out.fail(
                "which role?", f"prax token role {a.name} --role reader|contributor"
            )
            return 2
        door.put_json(f"/tokens/{a.name}", {"role": a.role})
        out.say(f"{a.name} is a {a.role} now; its secret stays the same")
        return 0
    got = door.post_json(
        "/tokens",
        {
            "name": a.name,
            "domains": a.domain or None,
            "personal": a.personal,
            "role": a.role or "reader",
        },
    )
    if a.json:
        print(json.dumps(got, indent=1))
        return 0
    out.say(
        f"token {out.bold(got['name'])} made, a {a.role or 'reader'}."
        " Its secret, shown this once:"
    )
    print(got["secret"])
    out.say(
        out.dim(
            "Give it to the client as PRAX_TOKEN (the MCP server: in its env)."
            " Lost, it cannot be shown again: remove the token and make another."
        )
    )
    return 0
