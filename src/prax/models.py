"""Which model does which step: ``prax.yaml``, the registry, the runtimes.

Every AI-assisted step (``extract``, ``ask``, ``titles``, ``vision``,
``adjudicate``) picks its model here instead of reading its own
environment variables. ``prax.yaml`` in the data directory (or
``PRAX_CONFIG``) names models and assigns them to steps::

    models:
      sonnet:    {kind: claude, model: claude-sonnet-5, effort: medium}
      server-35b: {kind: openai, base_url: http://127.0.0.1:8080/v1, model: qwen3.6-35b}
    steps:
      extract:   {model: server-35b, max_triples: 20}
      ask:       {model: server-35b}
      titles:    {model: server-35b}
      vision:    {model: sonnet}
      adjudicate: {model: none}

Three kinds: ``claude`` (the API), ``openai`` (any OpenAI-compatible
server: llama-server or vLLM on this or another machine, or a hosted
API; ``api_key_env`` names the variable holding its key), ``stub``
(tests). A local model always lives in its own server process
(``prax up`` starts it from the model's ``serve:`` block), never in the
process that runs the step:
the door stays lean and the worker stays small. Some names need no file:
any ``claude-*`` id, ``stub``, ``none``. Precedence for a step:
``PRAX_<STEP>`` in the environment (a model name or ``none``), then the
file, then the step's default. ``PRAX_<STEP>_MODEL``
swaps the Claude model id when the step resolves to Claude, as it always
did. A runtime is loaded once per process however many steps share it.

Steps build their own objects from the spec: extraction wants a JSON
schema from Claude and a grammar from llama-server, vision sends an image,
so the registry hands out a ``ModelSpec`` and, for chat-shaped work, a
``Runtime`` (``chat(system, user, ...)``) of the right kind.
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from functools import cache, lru_cache
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

from prax import config

log = logging.getLogger(__name__)

CONFIG_NAME = "prax.yaml"
KINDS = ("claude", "openai", "stub")
# every step that runs a model, and the one it runs where prax.yaml names
# none
STEP_DEFAULTS = {
    "extract": "claude-opus-5",
    "promote": "claude-sonnet-5",  # the expensive pass over flagged documents
    "ask": "none",  # the caller's own model answers unless the file says otherwise
    "titles": "none",
    "dates": "none",  # when a document was published, from its first page
    "worlddates": "none",  # when a fact holds, from the sentences that date it
    "summaries": "none",  # a summary written in another language, translated
    "vocabulary": "none",  # an entity named in another language, put into English
    "sections": "none",  # what a long document's chapters are about
    "communities": "none",  # the regions of the library named and described
    "vision": "claude-sonnet-5",
    "adjudicate": "none",
    "typing": "none",  # the model typing pass over the review queue
    "formulas": "none",  # a reading in words under each display equation
    "polish": "none",  # an automatic transcript punctuated, the fillers dropped
    "genres": "none",  # what a document is and is about (stage Z): off until chosen
}
STEPS = tuple(STEP_DEFAULTS)
DEFAULT_CTX = 8192  # what a step may assume of a server's context per slot
OPENAI_TIMEOUT = 600.0
_CLAUDE_TIMEOUT = 180.0


@dataclass(frozen=True)
class ModelSpec:
    name: str
    kind: str
    model: str | None = None  # the API's model id (claude, openai)
    base_url: str | None = None  # the server (openai)
    api_key_env: str | None = None
    repo: str | None = None  # where the file comes from (scripts/fetch_model.py)
    file: str | None = None
    n_ctx: int = DEFAULT_CTX  # the server's context per slot (openai)
    effort: str | None = None
    # how much an openai model thinks before it answers (THINKING), sent
    # with every request; None sends nothing and leaves the server's default
    thinking: str | None = None
    price: tuple[float, float] | None = None  # USD per million in, out
    # whether a call to this model costs money. A claude model does; an
    # openai one at somebody else's API does as soon as it is priced;
    # ``paid: false`` says a priced model is free after all (a server of
    # one's own, priced so the ledger can compare it with what it replaces)
    paid_: bool | None = None
    params: tuple[tuple[str, Any], ...] = field(default_factory=tuple)
    # how `prax up` starts the server for this model (openai kind, on this
    # machine): the slots, the projector, what stays in RAM (prax.host.up)
    serve: tuple[tuple[str, Any], ...] = field(default_factory=tuple)
    # whether the server holds the model to a GBNF grammar while it samples
    # (``grammar:``); None follows from the server (``takes_grammar``)
    grammar_: bool | None = None

    @property
    def server(self) -> str | None:
        """What answers an ``openai`` model, said once (review of
        2026-12-05, A5; A1 was five rules disagreeing): ``llama``, the
        llama-server ``prax up`` starts from ``serve:``; ``own``, a server
        of another command it starts (``serve.command``: Strata); ``hosted``,
        somebody's API (no ``serve:``, a key); ``external``, a server prax
        does not start and sends no key, taken as llama-server. A key on a
        server prax starts is llama-server's ``--api-key`` on a LAN address
        (``host.roles``), not a hosted API. None for any other kind."""
        if self.kind != "openai":
            return None
        if self.serve:
            return "own" if dict(self.serve).get("command") else "llama"
        return "hosted" if self.api_key_env else "external"

    @property
    def takes_grammar(self) -> bool:
        """Whether a grammar sent with a request holds the reply to it.
        llama-server does; a server of another command and a hosted API
        ignore it, and their replies are checked against it afterwards and
        sent back once (``OpenAIRuntime.chat``, plan item AW 2).
        ``grammar: true`` or ``false`` in the model's entry says otherwise."""
        if self.grammar_ is not None:
            return self.grammar_
        return self.server in ("llama", "external")

    @property
    def paid(self) -> bool:
        """Whether a call costs money: what the worker refuses without
        ``--spend``, what the budget counts, and what the UI marks."""
        if self.paid_ is not None:
            return self.paid_
        return self.kind == "claude" or bool(self.price)

    @property
    def can_think(self) -> bool:
        """Whether a request may ask this model to think. llama-server
        started by ``prax up`` thinks only when its ``serve.thinking`` says
        so (``--reasoning off`` otherwise, and no request turns it back on);
        a server of another command (Strata) takes the level per request;
        a server prax does not start thinks when its spec says it does."""
        if self.server == "llama":
            return bool(dict(self.serve).get("thinking"))
        if self.server == "own":
            return True
        return self.server is not None and self.thinking not in (None, "none")

    @property
    def runtime_name(self) -> str:
        if self.kind == "openai":
            host = urlparse(self.base_url or "").netloc or "server"
            return f"{self.model}@{host}"
        return self.model or self.name


ConfigError = config.ConfigError  # the file says something we cannot follow


class ServerNotReady(RuntimeError):
    """The model server is loading its model (llama-server answers 503
    "Loading model" for a minute or three after a start) or is not
    answering at all: the call was not wrong, it was early. A worker leaves
    the request waiting and tries later."""


# llama-server's refusal of a prompt longer than its slot (an HTTP 400)
_EXCEEDS = re.compile(
    r"request \((\d+) tokens\) exceeds the available context size \((\d+) tokens\)"
)


class ContextTooLong(RuntimeError):
    """The server's slot is smaller than the prompt, with both numbers:
    ``asked`` tokens against a ``context`` of so many. Parsed once, here,
    from llama-server's message (``of``); until 2026-11-09 extraction read
    the message and ask borrowed its private parser (structure review
    finding 50). A caller that can make its prompt shorter catches it."""

    def __init__(self, message: str, *, asked: int, context: int) -> None:
        super().__init__(message)
        self.asked = asked
        self.context = context

    @classmethod
    def of(cls, message: str) -> ContextTooLong | None:
        """The error a server message says, or None for another kind."""
        m = _EXCEEDS.search(message)
        if not m:
            return None
        return cls(message, asked=int(m.group(1)), context=int(m.group(2)))

    def keep(self, room: float = 0.85) -> float:
        """The share of a text to keep so the prompt fits, with ``room``
        of the context left over for the answer; between 0.1 and 0.9."""
        return max(0.1, min(0.9, (self.context * room) / self.asked))


# ------------------------------------------------------------------ file


def trim_guessed(text: str, *, chars: int, byts: int) -> str:
    """As much of ``text`` as a model may be given: whichever of the
    character and the UTF-8 budget runs out first.

    A character costs what its script makes it cost. 12,000 characters of
    Latin is about 3,000 tokens, of Arabic 23,834 and of Tibetan 26,255 —
    measured on 2026-09-25, when three documents failed a pass 71 times
    against a 16,384-token slot because the only budget was in
    characters. UTF-8 length is the cheap proxy that tracks it: a Latin
    character is one byte, an Arabic one two, a Tibetan one three.

    Cutting on a byte count alone would split a character, so the byte
    budget is applied by encoding, slicing and decoding what survives.

    This is the guess, and the name says so: ``trim_measured`` asks the
    server where it can count, and a step's own defaults over the two
    belong to the step (``sections.budget``). They were ``fits``,
    ``fits_for`` and ``read_for`` until 2026-09-27, three names that said
    neither which was the guess nor whose defaults they were.
    """
    out = text[:chars]
    raw = out.encode("utf-8")
    if len(raw) <= byts:
        return out
    return raw[:byts].decode("utf-8", "ignore")


def config_path() -> Path:
    return config.config_path()


def load() -> dict[str, Any]:
    """The parsed file, ``{}`` when there is none; validated shape."""
    path = config_path()
    data = config.document()
    for section in ("models", "steps"):
        if section in data and not isinstance(data[section], dict):
            raise ConfigError(f"{path}: '{section}' must be a mapping")
    for step in data.get("steps", {}):
        if step not in STEPS:
            raise ConfigError(f"{path}: unknown step {step!r}; steps are {STEPS}")
    return data


def _spec_from(name: str, raw: dict[str, Any]) -> ModelSpec:
    kind = raw.get("kind")
    if kind not in KINDS:
        raise ConfigError(f"model {name!r}: kind must be one of {KINDS}")
    known = {
        "kind",
        "model",
        "base_url",
        "repo",
        "file",
        "api_key_env",
        "n_ctx",
        "effort",
        "thinking",
        "price",
        "paid",
        "serve",
        "grammar",
    }
    if kind == "openai" and not (raw.get("base_url") and raw.get("model")):
        raise ConfigError(
            f"model {name!r}: an openai model needs 'base_url' and 'model'"
        )
    if kind == "claude" and not raw.get("model"):
        raise ConfigError(f"model {name!r}: a claude model needs 'model'")
    price = raw.get("price")
    serve = raw.get("serve") or {}
    if not isinstance(serve, dict):
        raise ConfigError(f"model {name!r}: 'serve' must be a mapping")
    if serve and kind != "openai":
        raise ConfigError(f"model {name!r}: only an openai model has a server to serve")
    return ModelSpec(
        name=name,
        kind=kind,
        model=raw.get("model"),
        base_url=raw.get("base_url"),
        api_key_env=raw.get("api_key_env"),
        repo=raw.get("repo"),
        file=raw.get("file"),
        n_ctx=int(raw.get("n_ctx", DEFAULT_CTX)),
        effort=raw.get("effort"),
        thinking=_thinking(raw.get("thinking"), f"model {name!r}"),
        price=(float(price[0]), float(price[1])) if price else None,
        paid_=None if raw.get("paid") is None else bool(raw.get("paid")),
        grammar_=None if raw.get("grammar") is None else bool(raw.get("grammar")),
        params=tuple(sorted((k, v) for k, v in raw.items() if k not in known)),
        # a list (extra, command) as a tuple: the spec keys the runtime cache
        serve=tuple(
            sorted(
                (k, tuple(v) if isinstance(v, list) else v) for k, v in serve.items()
            )
        ),
    )


THINKING = ("none", "low", "medium", "high")


def _thinking(level: Any, where: str) -> str | None:
    """A thinking level as the file gives it, checked; None when unset."""
    if level is None:
        return None
    if level is False:  # YAML reads a bare `no`/`off` as false
        return "none"
    if str(level) not in THINKING:
        raise ConfigError(f"{where}: thinking must be one of {THINKING}")
    return str(level)


def spec(name: str) -> ModelSpec | None:
    """The model behind a name: from the file, or one of the implicit
    names (``claude-*``, ``stub``); ``none`` and unknown names are None."""
    if name in ("none", ""):
        return None
    models = load().get("models", {})
    if name in models:
        return _spec_from(name, models[name] or {})
    if name == "stub":
        return ModelSpec(name="stub", kind="stub")
    if name.startswith("claude-"):
        return ModelSpec(name=name, kind="claude", model=name)
    return None


def names() -> list[str]:
    """Model names a caller may pick: the file's."""
    return list(load().get("models", {}))


# ----------------------------------------------------------------- steps


def _env_step(step: str) -> str | None:
    return os.environ.get(f"PRAX_{step.upper()}")


def resolve(step: str) -> ModelSpec | None:
    """The model for a step, or None when the step is off (``none``)."""
    if step not in STEPS:
        raise ValueError(f"step must be one of {STEPS}")
    chosen = _env_step(step)
    source = "environment"
    if chosen is None:
        chosen = (load().get("steps", {}).get(step) or {}).get("model")
        source = "prax.yaml"
    if chosen is None:
        # PRAX_<STEP>_MODEL: the legacy way of naming a Claude model for a step
        chosen = os.environ.get(f"PRAX_{step.upper()}_MODEL") or STEP_DEFAULTS[step]
        source = "default"
    if chosen == "claude":  # legacy PRAX_ASK=claude
        chosen = os.environ.get(f"PRAX_{step.upper()}_MODEL") or _claude_default(step)
    result = spec(chosen)
    if result is None and chosen not in ("none", ""):
        raise ConfigError(
            f"step {step!r}: no model named {chosen!r} ({source}); known: {names()}"
        )
    if result is not None and result.kind == "claude":
        model_id = os.environ.get(f"PRAX_{step.upper()}_MODEL")
        if model_id and model_id != result.model:
            result = ModelSpec(**{**result.__dict__, "model": model_id})
    level = (load().get("steps", {}).get(step) or {}).get("thinking")
    if result is not None and level is not None:
        # the step's level over the model's: one server, a level a step
        result = replace(result, thinking=_thinking(level, f"step {step!r}"))
    return result


def _claude_default(step: str) -> str:
    return (
        STEP_DEFAULTS[step]
        if STEP_DEFAULTS[step].startswith("claude-")
        else "claude-sonnet-5"
    )


def settings(step: str) -> dict[str, Any]:
    """The step's own settings from the file (everything but ``model``),
    with the legacy environment overrides applied."""
    out = {
        k: v
        for k, v in (load().get("steps", {}).get(step) or {}).items()
        if k != "model"
    }
    if step == "extract" and os.environ.get("PRAX_EXTRACT_EFFORT"):
        out["effort"] = os.environ["PRAX_EXTRACT_EFFORT"]
    return out


def describe(step: str) -> dict[str, Any]:
    """For a UI: what the step resolves to and what it could use."""
    try:
        chosen = resolve(step)
        error = None
    except ConfigError as exc:
        chosen, error = None, str(exc)
    return {
        "step": step,
        "model": chosen.name if chosen else "none",
        "kind": chosen.kind if chosen else None,
        "runtime": chosen.runtime_name if chosen else None,
        "models": names(),
        "config": str(config_path()) if config_path().is_file() else None,
        "error": error,
    }


def price_of(runtime_name: str) -> tuple[float, float] | None:
    """USD per million tokens for a runtime name the file prices; None when
    the file says nothing (the caller falls back to its own table)."""
    for name, raw in load().get("models", {}).items():
        s = _spec_from(name, raw or {})
        if s.runtime_name == runtime_name and s.price:
            return s.price
    return None


# -------------------------------------------------------------- runtimes


def trim_measured(
    runtime: Any, text: str, *, tokens: int, chars: int, byts: int
) -> str:
    """As much of ``text`` as fits in ``tokens``, measured if the runtime
    can measure and guessed otherwise.

    The guess (``trim_guessed``) is a byte budget, which tracks a tokenizer well
    enough for a Latin or an Arabic script and is still a guess. Where the
    server can count — llama.cpp serves ``/tokenize`` — the count is a
    fact, and the difference is the difference between a slow pass and a
    failed one: 12,000 characters of Arabic is 23,834 tokens against a
    16,384-token slot, which no byte budget was going to know
    (2026-09-25).

    Narrows by halving rather than by arithmetic, because tokens per
    character is not constant within a text either.
    """
    out = trim_guessed(text, chars=chars, byts=byts)
    for _ in range(6):
        got = measure(runtime, out)
        if got is None or got <= tokens:
            return out
        out = out[: max(1, int(len(out) * tokens / got * 0.9))]
    return out


def measure(runtime: Any, text: str) -> int | None:
    """How many tokens this runtime makes of ``text``, or None when it
    cannot say — which is not an error, only a host without the route."""
    ask = getattr(runtime, "count_tokens", None)
    if ask is None:
        return None
    with contextlib.suppress(Exception):  # a server that will not count is silent
        got = ask(text)
        if isinstance(got, int) and got >= 0:
            return got
    return None


class Runtime(Protocol):
    """What a step needs from a model: ``OpenAIRuntime`` (llama-server
    honours the grammar), ``ClaudeRuntime``, or a test double. The extractor,
    the titles and ask are written against it."""

    name: str

    def chat(
        self,
        system: str,
        user: str,
        *,
        grammar: str | None = None,
        max_tokens: int = 2000,
        temperature: float = 0.0,
        repeat_penalty: float = 1.0,
        stop: list[str] | None = None,
        record: bool = True,
        images: Sequence[tuple[str, bytes]] = (),
        check: Callable[[str], str | None] | None = None,
    ) -> tuple[str, dict[str, int]]: ...


class StubRuntime:
    """Tests: echoes a fixed line."""

    name = "stub"

    def __init__(self, reply: str = "stub\n") -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    def chat(self, system: str, user: str, **kw: Any) -> tuple[str, dict[str, int]]:
        self.calls.append({"system": system, "user": user, **kw})
        return self.reply, {"input_tokens": len(user) // 4, "output_tokens": 4}


@dataclass
class OpenAIRuntime:
    """A chat completion against an OpenAI-compatible server. llama-server
    honours ``grammar`` and ``repeat_penalty`` as extra fields; vLLM ignores
    them (its structured outputs are a different field), so use the JSON
    path there. The key, when the server wants one, comes from the variable
    named in the spec at call time and is never stored."""

    base_url: str
    model: str
    api_key_env: str | None = None
    timeout: float = OPENAI_TIMEOUT
    thinking: str | None = None  # ModelSpec.thinking
    grammar_honoured: bool = True  # ModelSpec.takes_grammar

    def count_tokens(self, text: str) -> int | None:
        """What this server makes of the text, through llama.cpp's
        ``/tokenize``. None where the server has no such route (vLLM,
        OpenAI itself), which leaves the caller with the byte budget."""
        import httpx

        root = _server_root(self.base_url)
        with contextlib.suppress(Exception):
            r = httpx.post(f"{root}/tokenize", json={"content": text}, timeout=30.0)
            if r.status_code == 200:
                got = r.json().get("tokens")
                if isinstance(got, list):
                    return len(got)
        return None

    @property
    def name(self) -> str:
        host = urlparse(self.base_url).netloc or "server"
        return f"{self.model}@{host}"

    def chat(
        self,
        system: str,
        user: str,
        *,
        grammar: str | None = None,
        max_tokens: int = 2000,
        temperature: float = 0.0,
        repeat_penalty: float = 1.0,
        stop: list[str] | None = None,
        images: Sequence[tuple[str, bytes]] = (),
        record: bool = True,
        think_tokens: int | None = None,
        check: Callable[[str], str | None] | None = None,
    ) -> tuple[str, dict[str, int]]:
        """``check`` says what the caller cannot read in a reply, in words
        for the model, or None when it can: on a server that ignores the
        grammar it is what a reply is held to in place of the whole grammar
        (the surf's parser reads a step without its note; AW 2, 2026-12-05).
        ``think_tokens`` caps a thinking model's reasoning, as in
        ``converse``. ``record=False`` keeps what a keyed server's call used out of
        the ledger's accumulator, for a caller that carries the usage home
        itself (an ``Extraction``'s), as ``ClaudeRuntime.create`` has it.
        ``images`` are ``(media type, bytes)`` pairs, the order every
        runtime takes them in (the quality review of 2026-11-11, finding
        26), sent before the
        user text as data URLs; the server needs a multimodal projector
        (llama-server ``--mmproj``) or answers about text alone."""
        content: Any = user
        if images:
            content = [
                {"type": "image_url", "image_url": {"url": _data_url(data, mt)}}
                for mt, data in images
            ] + [{"type": "text", "text": user}]
        messages = [{"role": "user", "content": content}]
        if system:
            messages.insert(0, {"role": "system", "content": system})
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if stop:
            body["stop"] = stop
        if repeat_penalty != 1.0:
            body["repeat_penalty"] = repeat_penalty
        if grammar and self.grammar_honoured:
            body["grammar"] = grammar
        message, usage = self._complete(body, record, think_tokens)
        reply = message.get("content") or ""
        if grammar and not self.grammar_honoured:
            wrong = check or (lambda text: _miss_said(grammar, text))
            reply, usage = self._mend(body, reply, usage, wrong, record, think_tokens)
        return reply.strip(), usage

    def _mend(
        self,
        body: dict[str, Any],
        reply: str,
        usage: dict[str, int],
        wrong: Callable[[str], str | None],
        record: bool,
        think_tokens: int | None,
    ) -> tuple[str, dict[str, int]]:
        """A server that ignores the grammar (``grammar_honoured`` False):
        the reply checked (``wrong``: against the grammar, or the caller's
        own check), and one that fails it sent back once with what is wrong
        (plan item AW 2). The second reply is the answer whether it passes
        or not; the step's own parser and the review queue take it from
        there."""
        miss = wrong(reply)
        FORMAT["checked"] += 1
        if miss is None:
            return reply, usage
        FORMAT["missed"] += 1
        log.info("%s: a reply off its format, sent back once (%s)", self.name, miss)
        again = {
            **body,
            "messages": [
                *body["messages"],
                {"role": "assistant", "content": reply},
                {
                    "role": "user",
                    "content": (
                        f"Your reply does not follow the required format ({miss})."
                        " Write the whole reply again, exactly in the format asked"
                        " for, and nothing else."
                    ),
                },
            ],
        }
        message, more = self._complete(again, record, think_tokens)
        second = message.get("content") or ""
        if wrong(second) is None:
            FORMAT["mended"] += 1
        return second, {k: usage.get(k, 0) + more.get(k, 0) for k in usage}

    def converse(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        max_tokens: int = 2000,
        temperature: float = 0.0,
        repeat_penalty: float = 1.0,
        think_tokens: int | None = None,
    ) -> tuple[dict[str, Any], dict[str, int]]:
        """A turn of a conversation with ``tools`` (OpenAI function
        definitions): the assistant's message as the server wrote it, its
        ``content``, ``tool_calls`` and ``reasoning_content`` when it has
        them. ``think_tokens`` caps a thinking model's reasoning where the
        server reads ``reasoning_budget_tokens`` (Strata), so the thinking
        cannot eat the call. llama-server needs ``--jinja`` for tools."""
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, *messages],
            "tools": tools,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if repeat_penalty != 1.0:
            body["repeat_penalty"] = repeat_penalty
        return self._complete(body, True, think_tokens)

    def _complete(
        self, body: dict[str, Any], record: bool, think_tokens: int | None = None
    ) -> tuple[dict[str, Any], dict[str, int]]:
        """One chat completion: the thinking level and its budget added, the
        use of a keyed server recorded, the first choice's message and the
        token counts."""
        if think_tokens and self.thinking and self.thinking != "none":
            body["reasoning_budget_tokens"] = think_tokens
        if self.thinking:
            # the OpenAI field, which Strata reads; llama-server and vLLM
            # turn a hybrid model's thinking off through its template
            body["reasoning_effort"] = self.thinking
            if self.thinking == "none":
                body["chat_template_kwargs"] = {"enable_thinking": False}
        data = post_json(
            self.base_url.rstrip("/") + "/chat/completions", body, self._key()
        )
        message: dict[str, Any] = data["choices"][0]["message"]
        u = data.get("usage") or {}
        if self.api_key_env and record:
            # a server that takes a key is a service that bills (a local
            # llama-server takes none): its use goes home like Claude's,
            # under the runtime's name, which prax.yaml prices or which costs
            # nothing; the bare model's name was priced as an unknown Claude
            from prax.ml import usage

            usage.record(
                self.name,
                {
                    "input_tokens": u.get("prompt_tokens"),
                    "output_tokens": u.get("completion_tokens"),
                },
            )
        return message, {
            "input_tokens": int(u.get("prompt_tokens", 0) or 0),
            "output_tokens": int(u.get("completion_tokens", 0) or 0),
        }

    def _key(self) -> str | None:
        return os.environ.get(self.api_key_env) if self.api_key_env else None


# what the check of a server that ignores grammars found, since the
# process started: replies checked, off their format, and mended by the
# one retry (AW 2; read by a measurement, and by the log)
FORMAT = {"checked": 0, "missed": 0, "mended": 0}


# bounded: a caller may build a grammar per request (review of 2026-12-05, A6)
@lru_cache(maxsize=64)
def _grammar(text: str) -> Any:
    from prax.text import gbnf

    try:
        return gbnf.Grammar(text)
    except gbnf.GrammarError as exc:
        log.warning("a grammar prax sends does not read: %s", exc)
        return None


def format_miss(grammar: str, reply: str) -> Any:
    """Where ``reply`` stops following ``grammar`` (a ``gbnf.Miss``), or
    None when it follows it. A reply's surrounding white space is the
    server's, so a reply that follows once its trailing line end is put
    back follows; a grammar that does not read checks nothing."""
    g = _grammar(grammar)
    if g is None:
        return None
    text = reply.strip()
    miss = g.check(text + "\n")  # one parse for a reply that follows
    if miss is None or g.follows(text):
        return None
    return miss


def _miss_said(grammar: str, reply: str) -> str | None:
    """``format_miss`` in words for the model, or None."""
    miss = format_miss(grammar, reply)
    return None if miss is None else str(miss)


def _data_url(data: bytes, media_type: str) -> str:
    return f"data:{media_type};base64,{base64.b64encode(data).decode('ascii')}"


def served(runtime: Any) -> tuple[str, str] | None:
    """(the server's URL, the model's name) of a served runtime, for a
    question asked of the server itself (``top_logprobs``); None for a
    runtime that is not one, or none."""
    base_url = getattr(runtime, "base_url", None)
    model = getattr(runtime, "model", None)
    return (str(base_url), str(model)) if base_url and model else None


def post_json(url: str, body: dict[str, Any], key: str | None) -> dict[str, Any]:
    """One POST; replaced in tests."""
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=OPENAI_TIMEOUT) as resp:
            got: dict[str, Any] = json.loads(resp.read().decode("utf-8"))
            return got
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        if exc.code == 503:  # llama-server for a minute or three after a start
            raise ServerNotReady(f"{url}: HTTP 503: {detail}") from exc
        message = f"{url}: HTTP {exc.code}: {detail}"
        raise (ContextTooLong.of(message) or RuntimeError(message)) from exc
    except urllib.error.URLError as exc:
        raise ServerNotReady(f"{url}: not answering ({exc.reason})") from exc
    except ConnectionError as exc:
        # a reset or a remote disconnect while reading the answer: the
        # server went down under the request (stopped, restarted); not
        # the prompt's fault, so not the document's error either
        raise ServerNotReady(f"{url}: connection lost ({exc})") from exc


def top_logprobs(
    base_url: str, model: str, messages: list[dict[str, str]], **extra: Any
) -> list[tuple[str, float]] | None:
    """The first answer token's alternatives with their log probabilities,
    for a one-token question (yes or no) to an OpenAI-style server: what a
    calibrated judge reads its probability from. None when the answer
    carries none. A server that is down or loading raises
    ``ServerNotReady`` (``post_json``), so a step can defer rather than
    count the silence as an answer."""
    body = {
        "model": model,
        "messages": messages,
        "max_tokens": 1,
        "temperature": 0,
        "logprobs": True,
        "top_logprobs": 10,
        **extra,
    }
    key = _server_key(base_url)
    got = post_json(base_url.rstrip("/") + "/chat/completions", body, key)
    if key:
        # a keyed server bills: its use goes home under the runtime's name,
        # as ``OpenAIRuntime.chat``'s does (the quality review of 2026-11-11,
        # finding 17)
        from prax.ml import usage

        u = got.get("usage") or {}
        host = urlparse(base_url).netloc or "server"
        usage.record(
            f"{model}@{host}",
            {
                "input_tokens": u.get("prompt_tokens"),
                "output_tokens": u.get("completion_tokens"),
            },
        )
    try:
        top = got["choices"][0]["logprobs"]["content"][0]["top_logprobs"]
        return [(str(t["token"]), float(t["logprob"])) for t in top]
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def _server_key(base_url: str) -> str | None:
    """The key a server of the file takes, from the variable its spec names
    (``api_key_env``), for a question asked of the server by its URL: the
    calibrated judges sent none, and a keyed server answered each 401 (the
    safety review of 2026-11-11)."""
    root = _server_root(base_url)
    for name in names():
        s = spec(name)
        if (
            s
            and s.kind == "openai"
            and s.base_url
            and s.api_key_env
            and _server_root(s.base_url) == root
        ):
            return os.environ.get(s.api_key_env)
    return None


# ------------------------------------------------------- server status

STATUS_TIMEOUT = 1.5  # a status call must not hold the door's request thread


def servers() -> list[ModelSpec]:
    """The ``openai`` models of the file, one per server (the same base
    URL under two names is one server)."""
    out: list[ModelSpec] = []
    seen: set[str] = set()
    for name in names():
        s = spec(name)
        if s is None or s.kind != "openai" or not s.base_url:
            continue
        root = _server_root(s.base_url)
        if root in seen:
            continue
        seen.add(root)
        out.append(s)
    return out


def _server_root(base_url: str) -> str:
    """``http://host:port`` from an OpenAI base URL (``…/v1`` stripped)."""
    root = base_url.rstrip("/")
    return root.removesuffix("/v1")


def same_server(a: str | None, b: str | None) -> bool:
    """Two base URLs that reach one server: a trailing slash and ``/v1``
    aside, as llama-server answers with or without it. The one rule; the
    worker's role lookup had its own, stricter one, so a spec without
    ``/v1`` and one with it found no role (the quality review of
    2026-11-11, finding 25)."""
    return bool(a and b) and _server_root(str(a)) == _server_root(str(b))


def get_text(url: str, timeout: float = STATUS_TIMEOUT) -> str:
    """One GET; replaced in tests."""
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        got: str = resp.read().decode("utf-8", errors="replace")
        return got


def parse_metrics(text: str) -> dict[str, float]:
    """Prometheus text as ``{name: value}``; the ``llamacpp:`` prefix
    dropped so the names read as the server documents them."""
    out: dict[str, float] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        name = parts[0].split("{", 1)[0]
        name = name.removeprefix("llamacpp:")
        try:
            out[name] = float(parts[1])
        except ValueError:
            continue
    return out


READY_FRESH = 10.0  # seconds a verdict about a server is served again
_ready: dict[str, tuple[float, dict[str, Any]]] = {}


def ready(spec: ModelSpec | None, *, fresh: float = READY_FRESH) -> dict[str, Any]:
    """Whether this model can run now, in whatever its own resource is.

    A memory figure is the wrong interface for this question. Claude has
    no VRAM and wants money, a key and a rate limit; a llama-server wants
    to be loaded and to have a slot; a GGUF in the door's own process
    wants the card. So each kind answers for itself and they share only
    the shape: ``ok``, a ``why`` when it cannot, a ``how`` to fix it, and
    a ``warn`` for the case that matters most — **it will run, badly**.

    That last one is why this exists. A thing that refuses is visible. On
    2026-09-25 the embedder could not get a device, did not refuse, fell
    back to the CPU and ran at a thirtieth of the speed for most of a
    day, which looked like a slow model rather than a full card.

    Never raises and never blocks for long: a host that cannot say
    answers ``ok`` with an empty ``why``, because not knowing is not the
    same as no.
    """
    out: dict[str, Any] = {"model": None, "ok": True, "why": "", "how": "", "warn": ""}
    if spec is None:
        return out
    out["model"] = spec.name
    now = time.monotonic()
    got = _ready.get(spec.name)
    if got is not None and now - got[0] < fresh:
        return dict(got[1])
    with contextlib.suppress(Exception):  # a verdict is never worth an exception
        if spec.kind == "openai":
            out.update(_openai_ready(spec))
        elif spec.kind == "claude":
            out.update(_claude_ready(spec))
    _ready[spec.name] = (now, dict(out))
    return out


def _openai_ready(spec: ModelSpec) -> dict[str, Any]:
    """A server answers by being reachable, loaded and not full."""
    st = server_status(spec)
    if not st.get("reachable"):
        return {
            "ok": False,
            "why": f"{st.get('url') or spec.base_url} is not answering",
            "how": "prax up --start llama-server (the model takes minutes to load)",
        }
    slots = st.get("slots")
    busy = st.get("busy_slots")
    waiting = st.get("requests_waiting")
    out: dict[str, Any] = {"ok": True, "why": "", "how": ""}
    if isinstance(slots, int) and isinstance(busy, int) and busy >= slots:
        out["warn"] = (
            f"every slot is busy ({busy} of {slots})"
            + (f" and {waiting} requests are waiting" if waiting else "")
            + ": this will queue rather than refuse"
        )
    return out


def _claude_ready(spec: ModelSpec) -> dict[str, Any]:
    """A paid model answers by having a key and money, which is a
    resource with no megabytes in it."""
    import os

    if spec.api_key_env and not os.environ.get(spec.api_key_env):
        return {
            "ok": False,
            "why": f"{spec.api_key_env} is not set in this process",
            "how": f"set {spec.api_key_env}, or point the step at a local model",
        }
    return {"ok": True, "why": "", "how": ""}


def server_status(s: ModelSpec) -> dict[str, Any]:
    """What a llama-server (or another OpenAI-shaped server) says about
    itself: its model and slots from ``/props``, and when it was started
    with ``--metrics``, the load from ``/metrics`` — tokens per second,
    busy slots, requests running and waiting, prompt tokens served from
    the cache. Unreachable is a state, not an error."""
    root = _server_root(s.base_url or "")
    out: dict[str, Any] = {
        "name": s.name,
        "model": s.model,
        "url": root,
        "reachable": False,
    }
    try:
        props = json.loads(get_text(root + "/props"))
    except Exception as exc:  # noqa: BLE001 — any failure is "not reachable"
        out["error"] = str(exc)[:120]
        return out
    out["reachable"] = True
    out["alias"] = props.get("model_alias")
    out["slots"] = props.get("total_slots")
    modalities = props.get("modalities") or {}
    out["vision"] = bool(modalities.get("vision"))
    path = str(props.get("model_path") or "")
    out["file"] = path.replace("\\", "/").rsplit("/", 1)[-1] or None
    if not props.get("endpoint_metrics"):
        out["metrics"] = None  # the server was started without --metrics
        return out
    try:
        m = parse_metrics(get_text(root + "/metrics"))
    except Exception as exc:  # noqa: BLE001
        out["metrics"] = None
        out["error"] = str(exc)[:120]
        return out
    out["metrics"] = {
        "prompt_tps": m.get("prompt_tokens_seconds"),
        "predicted_tps": m.get("predicted_tokens_seconds"),
        "busy_slots": m.get("n_busy_slots_per_decode"),
        "processing": m.get("requests_processing"),
        "deferred": m.get("requests_deferred"),
        "prompt_tokens_total": m.get("prompt_tokens_total"),
        "prompt_tokens_cached": m.get("prompt_tokens_cached_total"),
        "predicted_tokens_total": m.get("tokens_predicted_total"),
    }
    return out


@dataclass
class ClaudeRuntime:
    """Claude: every request prax makes to it is built and sent here — a
    text step's chat (titles, ask, the readings), the extractor's JSON
    schema with its prompt cached (``extraction.ClaudeExtractor``), the
    adjudicator's (``resolution.ClaudeAdjudicator``) and a picture's
    reading (``parsers.vision``). One client, with a timeout and three
    retries; what a call used is recorded for the ledger
    (``prax.ml.usage``) unless the caller carries it home in its result.
    Grammars are llama.cpp's and refused."""

    model: str
    effort: str | None = None
    client: Any = None

    @property
    def name(self) -> str:
        return self.model

    def params(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int = 2000,
        stop: list[str] | None = None,
        schema: dict[str, Any] | None = None,
        images: Sequence[tuple[str, bytes]] = (),
        cache_system: bool = False,
        effort: str | None = None,
    ) -> dict[str, Any]:
        """The request: ``schema`` a JSON schema the answer follows,
        ``images`` ``(media type, bytes)`` put before the text,
        ``cache_system`` the system prompt cached across calls (it must be
        the same text each time), ``effort`` this call's in place of the
        model's. The extractor's batch path sends the same dict."""
        from prax.ml.pricing import supports_effort

        params: dict[str, Any] = {"model": self.model, "max_tokens": max_tokens}
        if system:
            params["system"] = (
                [
                    {
                        "type": "text",
                        "text": system,
                        "cache_control": {"type": "ephemeral"},
                    }
                ]
                if cache_system
                else system
            )
        content: Any = user
        if images:
            content = [
                *(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": media_type,
                            "data": base64.b64encode(data).decode("ascii"),
                        },
                    }
                    for media_type, data in images
                ),
                {"type": "text", "text": user},
            ]
        params["messages"] = [{"role": "user", "content": content}]
        if stop:
            params["stop_sequences"] = stop
        output: dict[str, Any] = {}
        if schema is not None:
            output["format"] = {"type": "json_schema", "schema": schema}
        effort = effort or self.effort
        if effort and supports_effort(self.model):
            output["effort"] = effort
        if output:
            params["output_config"] = output
        return params

    def create(self, params: dict[str, Any], *, record: bool = True) -> Any:
        """Send a request (``params``) and return the API's message.
        ``record`` puts what it used in the ledger's accumulator; a caller
        whose result carries its usage home (an extraction, an
        adjudication) says False, or it would be counted twice."""
        if self.client is None:
            import anthropic

            self.client = anthropic.Anthropic(timeout=_CLAUDE_TIMEOUT, max_retries=3)
        response = self.client.messages.create(**params)
        if record:
            # paid: what it used goes home with the worker's next post
            # (``Pass.post``), whichever step called
            from prax.ml import usage

            usage.record(self.model, getattr(response, "usage", None))
        return response

    def chat(
        self,
        system: str,
        user: str,
        *,
        grammar: str | None = None,
        max_tokens: int = 2000,
        temperature: float = 0.0,
        repeat_penalty: float = 1.0,
        stop: list[str] | None = None,
        schema: dict[str, Any] | None = None,
        images: Sequence[tuple[str, bytes]] = (),
        cache_system: bool = False,
        effort: str | None = None,
        record: bool = True,
        check: Callable[[str], str | None] | None = None,
    ) -> tuple[str, dict[str, int]]:
        """The answer's text and what it used (``claude_usage``). ``check``
        goes with a grammar, which Claude does not take."""
        if grammar:
            raise ValueError("a grammar needs a llama.cpp runtime, not Claude")
        response = self.create(
            self.params(
                system,
                user,
                max_tokens=max_tokens,
                stop=stop,
                schema=schema,
                images=images,
                cache_system=cache_system,
                effort=effort,
            ),
            record=record,
        )
        text = "".join(
            b.text for b in response.content if getattr(b, "type", "") == "text"
        )
        return text, claude_usage(getattr(response, "usage", None))


CLAUDE_USAGE = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


def claude_usage(u: Any) -> dict[str, int]:
    """What a Claude call used, as the price table reads it: the four
    counts, the two of the prompt cache included."""
    return {k: int(getattr(u, k, 0) or 0) for k in CLAUDE_USAGE}


@cache
def _runtime(s: ModelSpec) -> Any:
    if s.kind == "openai":
        assert s.base_url is not None and s.model is not None
        return OpenAIRuntime(
            s.base_url,
            s.model,
            s.api_key_env,
            thinking=s.thinking,
            grammar_honoured=s.takes_grammar,
        )
    if s.kind == "claude":
        assert s.model is not None
        return ClaudeRuntime(s.model, effort=s.effort)
    return StubRuntime()


def runtime(s: ModelSpec) -> Any:
    """The loaded runtime for a spec, one per process and spec."""
    return _runtime(s)


def reset() -> None:
    """Tests: forget loaded runtimes."""
    _runtime.cache_clear()
