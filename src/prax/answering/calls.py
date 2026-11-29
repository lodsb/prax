"""Surf with the model's own tool calls (``steps.ask.protocol: calls``).

The line protocol (``prax.answering.surf``) holds a step to two lines: a
note of one sentence and an action, under a grammar for a local model.
The model's whole reasoning about a step fits in that note. Here each
action is a function the server offers in its ``tools`` field, the format
a model is trained to call in: it thinks as long as it needs, then calls.
The arguments are checked after the call rather than held by a grammar,
and a call that does not hold is answered with ``error: …``, which the
model reads and corrects. The steps are a conversation: the question with
step 0's search, then each call and its result with the budgets left, so
the prefix a server caches grows a step at a time. The tool definitions
stay the same through a surf for the same reason; a passage or a document
that does not exist is the action's own answer, as in the line protocol.

The actions, their handlers, the budgets and the trail are the line
protocol's (``surf.act``, ``surf.Step``); only how a step is asked and
read differs. A reply without a call is answered with a reminder, at
most ``MISSES`` times, and counts against the steps.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from typing import Any

from prax.answering import ask, surf

MISSES = 2  # replies without a call before the surf answers from what it has

SYSTEM = """\
You are looking things up in a personal research library to answer a
question. You work in steps: each tool call is one step, and its result
ends with the steps and the reading left. Every passage is numbered [n]
and stays in this conversation. When you call answer, the answer is
written from the passages you kept, by another call that sees only them.

Read on when a passage stops short of the point, search again when the
hits miss the question, walk the graph when the question is about how
things relate, and drop passages that are about something else. A
document a walk or a similar named is long and starts with a title page:
read it with the words you are after. A formula passage names the
equations next to it by number; when the question asks for an equation
the passage only introduces, read the one it names.

Think as much as helps, then call one tool. Call answer as soon as the
passages kept answer the question."""

_PASSAGE = {"type": "integer", "description": "a passage's number n, as in [n]"}


def _fn(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": list(required),
            },
        },
    }


CORE = [
    _fn(
        "search",
        "Search the library again with better words.",
        {"query": {"type": "string", "maxLength": surf.QUERY_CHARS}},
        ("query",),
    ),
    _fn(
        "read",
        "Read in a document. With passage alone: read on where that passage"
        " stopped. With passage and words: the part of its document about"
        " those words. With passage and equation: that equation of its"
        " document, by its number. With doc: a document a result named, from"
        " its start, or with words the part about them.",
        {
            "passage": _PASSAGE,
            "doc": {"type": "integer", "description": "a document id a result named"},
            "words": {"type": "string", "maxLength": surf.LOOK_CHARS},
            "equation": {"type": "string", "description": "an equation's number"},
        },
    ),
    _fn(
        "facts",
        "What the graph records about a passage's document.",
        {"passage": _PASSAGE},
        ("passage",),
    ),
    _fn(
        "walk",
        "The graph around an entity: its relations and the documents behind them.",
        {
            "entity": {"type": "string", "maxLength": 80},
            "type": {
                "type": "string",
                "description": "the sense meant, by its type, when a name has"
                " several (ingredient, organization)",
            },
        },
        ("entity",),
    ),
    _fn(
        "similar",
        "Documents like a passage's.",
        {"passage": _PASSAGE},
        ("passage",),
    ),
    _fn(
        "drop",
        "Set aside passages that do not bear on the question.",
        {"passages": {"type": "array", "items": _PASSAGE}},
        ("passages",),
    ),
    _fn(
        "answer",
        "Stop looking: the answer is written from the passages kept.",
        {},
    ),
]


def _pack_tool(name: str) -> dict[str, Any]:
    """A pack's tool: its help line as the description. A tool with a step
    grammar takes one JSON object (the maths pack's), and its arguments are
    that object; any other takes its argument as text."""
    help_text = next(
        (h for h in surf.PACK_HELP if h.startswith(f"{name}:")), f"{name}: <text>"
    )
    if name in surf.PACK_GRAMMAR:
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": "The arguments are the object of the examples.\n"
                + help_text,
                "parameters": {"type": "object", "additionalProperties": True},
            },
        }
    return _fn(
        name,
        help_text,
        {"input": {"type": "string", "maxLength": surf.TOOL_CHARS}},
        ("input",),
    )


def tools(with_packs: bool) -> list[dict[str, Any]]:
    """The functions a surf offers: the core's and, with ``with_packs``,
    the tools of the packs this host runs."""
    return CORE + ([_pack_tool(t) for t in surf.PACK_TOOLS] if with_packs else [])


def _int(args: dict[str, Any], key: str) -> int | None:
    value = args.get(key)
    if value is None or value == "":
        return None
    try:
        return int(str(value).strip().strip("[]"))
    except ValueError:
        raise ValueError(f"{key} is a number, not {value!r}") from None


def as_line(name: str, args: dict[str, Any]) -> str:
    """A call's arguments as the argument of the line protocol's action,
    which the handlers take; a ValueError says what is wrong with them."""
    if name in surf.PACK_TOOLS:
        if name in surf.PACK_GRAMMAR:
            return json.dumps(args, ensure_ascii=False)
        return str(args.get("input") or "").strip()
    if name == "search":
        query = " ".join(str(args.get("query") or "").split())
        if not query:
            raise ValueError("search takes a query")
        return query[: surf.QUERY_CHARS]
    if name == "read":
        passage, doc = _int(args, "passage"), _int(args, "doc")
        if passage is None and doc is None:
            raise ValueError("read takes a passage or a doc")
        head = f"[{passage}]" if passage is not None else f"doc {doc}"
        equation = str(args.get("equation") or "").strip().strip("()")
        words = " ".join(str(args.get("words") or "").split())[: surf.LOOK_CHARS]
        if equation and passage is not None:
            return f"{head} ({equation})"
        return f"{head} {words}".strip()
    if name in ("facts", "similar"):
        passage = _int(args, "passage")
        if passage is None:
            raise ValueError(f"{name} takes a passage")
        return f"[{passage}]"
    if name == "walk":
        entity = " ".join(str(args.get("entity") or "").split())
        if not entity:
            raise ValueError("walk takes an entity's name")
        kind = str(args.get("type") or "").strip().lower().replace(" ", "_")
        return f"{entity} ({kind})" if kind else entity
    if name == "drop":
        got = args.get("passages")
        items = got if isinstance(got, list) else [got]
        ns = [_int({"n": x}, "n") for x in items]
        if not any(n is not None for n in ns):
            raise ValueError("drop takes the numbers of passages kept")
        return " ".join(f"[{n}]" for n in ns if n is not None)
    raise ValueError(
        f"there is no tool {name!r}; they are {', '.join([*surf.DO, 'answer'])}"
    )


def _arguments(call: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """A call's function name and its arguments as an object."""
    fn = call.get("function") or {}
    raw = fn.get("arguments")
    if isinstance(raw, dict):
        return str(fn.get("name") or ""), raw
    try:
        args = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"the arguments are not JSON ({exc.msg})") from None
    if not isinstance(args, dict):
        raise ValueError("the arguments are one JSON object")  # noqa: TRY004
    return str(fn.get("name") or ""), args


def _note(reply: dict[str, Any]) -> str:
    """What the model said before its call, for the trail: its text, else
    the end of its thinking."""
    text = " ".join(str(reply.get("content") or "").split())
    if text:
        return text[: surf.NOTE_CHARS]
    thought = " ".join(str(reply.get("reasoning_content") or "").split())
    return ("…" + thought[-surf.NOTE_CHARS :]) if thought else ""


def loop(
    con: sqlite3.Connection,
    s: surf.Surf,
    answerer: ask.Answerer,
    record: Callable[[surf.Step, str, list[int], float], None],
    stop: threading.Event | None,
) -> None:
    """The steps as tool calls, until ``answer``, the budgets or ``stop``."""
    converse = answerer.converse  # type: ignore[attr-defined]
    offered = tools(s.tools)
    messages: list[dict[str, Any]] = [{"role": "user", "content": s.message()}]
    misses = 0
    while s.steps_left > 0 and s.tokens_left * 4 > surf.HIT_CHARS:
        if stop is not None and stop.is_set():
            return
        t = time.monotonic()
        try:
            reply, usage = converse(SYSTEM, messages, offered)
        except Exception as exc:  # noqa: BLE001 - answer from what was read
            record(surf.Step(len(s.steps), "error"), f"the model failed: {exc}", [], t)
            return
        s.add_usage(usage)
        note = _note(reply)
        calls = [c for c in reply.get("tool_calls") or [] if isinstance(c, dict)]
        said: dict[str, Any] = {
            "role": "assistant",
            "content": reply.get("content") or "",
        }
        if calls:
            said["tool_calls"] = calls
        messages.append(said)
        if not calls:
            s.steps_left -= 1
            misses += 1
            record(surf.Step(len(s.steps), "error", "", note), "no tool called", [], t)
            if misses >= MISSES:
                return
            messages.append(
                {
                    "role": "user",
                    "content": "Call one of the tools; call answer when the"
                    " passages kept answer the question.\n" + s.left(),
                }
            )
            continue
        for i, call in enumerate(calls):
            if s.steps_left <= 0:
                return
            s.steps_left -= 1
            n = len(s.steps)
            try:
                name, args = _arguments(call)
                if name == "answer":
                    s.log += [f"Step {n} · note: {note}", "answer", ""]
                    record(surf.Step(n, "answer", "", note), "enough read", [], t)
                    return
                arg = as_line(name, args)
            except ValueError as exc:
                name = str((call.get("function") or {}).get("name") or "error")
                result, arg = f"error: {exc}", ""
                added: list[int] = []
            else:
                result, added = surf.act(con, s, name, arg, n)
            line = f"{name}: {arg}" if arg else name
            shown = s.spend(result)
            s.log += [f"Step {n} · note: {note}", line, shown, ""]
            record(surf.Step(n, name, arg, note if i == 0 else ""), result, added, t)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": str(call.get("id") or f"call{n}"),
                    "name": name,
                    "content": f"{shown}\n\n{s.left()}",
                }
            )
