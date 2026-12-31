"""The host's models and the roles serving them, read once from prax.yaml
(plan item AY 1).

``models:`` says what a model is, ``steps:`` which model a step runs and
``run:`` which servers ``prax up`` keeps; the questions that join them
were answered in several places, each from the raw sections, and the
answers disagreed (a model served for OCR offered as an answerer, an ask
holding the default model's role). They are answered here:

- the role serving a model (``role_of``: the ``run:`` entry naming it, or
  the server at its address), and the models a role answers for;
- what a model is for (``purpose``): ``chat``, ``rerank`` or ``ocr``;
- the models a question may be asked of (``answerers``) and asked to
  think (``thinkers``);
- the steps that run a model (``steps_using``);
- what the file says that cannot work (``problems``), for a log.

``current()`` builds a catalog once per parse of the file
(``config.document`` hands out the same mapping until the file changes).
The role names' rules (``ROLES``, ``is_chat``, ``ordered``) live here too,
since a model's role is named by them; ``prax.host.roles`` builds the
roles' command lines from the same names.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from prax import config, models

# the start order; the stop order is the reverse. A reranker is a second
# llama-server with a cross-encoder (serve: {reranker: true} on its model);
# marker is marker's own server, the PDF-to-LaTeX reading (howto 3h), and
# ocr-server the llama-server of its OCR model, its companion; videos is a
# second worker that does one step, fetching the videos asked for
ROLES = ("llama-server", "reranker", "ocr-server", "marker", "door", "worker", "videos")
# a second chat server is ``llama-server-<name>`` (stage AK's split: the
# 27B for ask beside the 35B for the bulk passes, one card between them)
_CHAT = re.compile(r"^llama-server-[a-z0-9][a-z0-9-]*$")
# what a model is for, by the role serving it
PURPOSES = ("chat", "rerank", "ocr")
_PURPOSE_OF_ROLE = {"reranker": "rerank", "ocr-server": "ocr"}


def is_chat(name: str) -> bool:
    """Whether ``name`` is a chat server's role: ``llama-server`` or one
    of the further ones, ``llama-server-<name>``."""
    return name == "llama-server" or bool(_CHAT.match(name))


def ordered(names: Iterable[str]) -> list[str]:
    """``run:``'s roles in start order: the further chat servers right
    after ``llama-server``, by name."""
    names = list(names)
    extra = sorted(n for n in names if is_chat(n) and n != "llama-server")
    out: list[str] = []
    for name in ROLES:
        if name in names:
            out.append(name)
        if name == "llama-server":
            out += extra
    return out


def serves_a_model(role: str) -> bool:
    """Whether a role is a model's server: a chat server, the reranker,
    marker's OCR server."""
    return is_chat(role) or role in _PURPOSE_OF_ROLE


@dataclass(frozen=True)
class Server:
    """A role of ``run:`` that serves a model."""

    role: str
    model: str  # the models: entry it starts
    purpose: str  # one of PURPOSES
    base_url: str | None = None
    group: str | None = None
    on_demand: bool = False
    idle_minutes: float = 0.0


@dataclass(frozen=True)
class Catalog:
    specs: Mapping[str, models.ModelSpec]  # the file's models: by name
    servers: tuple[Server, ...]
    problems: tuple[str, ...] = field(default=())

    def spec(self, name: str) -> models.ModelSpec | None:
        """A model by name: the file's, or an implicit one (``claude-*``)."""
        return self.specs.get(name) or models.spec(name)

    def server_of(self, model: str | models.ModelSpec | None) -> Server | None:
        """The server answering for a model: the ``run:`` entry naming it,
        else the one at its address (a model under trial on a server
        started for another, stage AK). None when no role here serves it."""
        spec = self.spec(model) if isinstance(model, str) else model
        if spec is None:
            return None
        for s in self.servers:
            if s.model == spec.name:
                return s
        for s in self.servers:
            if models.same_server(s.base_url, spec.base_url):
                return s
        return None

    def role_of(self, model: str | models.ModelSpec | None) -> str | None:
        s = self.server_of(model)
        return s.role if s else None

    def models_of(self, role: str) -> list[str]:
        """The models a role answers for: the one it starts and any other
        at its address."""
        return [n for n in self.specs if self.role_of(n) == role]

    def purpose(self, model: str) -> str:
        """What a model is for: its server's purpose here; a reranker by
        its ``serve:``; any other (an API, a server elsewhere) chat."""
        s = self.server_of(model)
        if s is not None:
            return s.purpose
        spec = self.spec(model)
        if spec is not None and dict(spec.serve).get("reranker"):
            return "rerank"
        return "chat"

    def answerers(self) -> list[str]:
        """The file's models a question may be asked of."""
        return [n for n in self.specs if self.purpose(n) == "chat"]

    def thinkers(self) -> list[str]:
        """The answerers a question may ask to think."""
        return [n for n in self.answerers() if self.specs[n].can_think]

    def steps_using(self, model: str) -> list[str]:
        """The steps that run a model now (a step whose model does not
        resolve is left out; ``problems`` names it)."""
        out = []
        for step in models.STEPS:
            with contextlib.suppress(config.ConfigError):
                got = models.resolve(step)
                if got is not None and got.name == model:
                    out.append(step)
        return out

    def role_of_step(self, step: str) -> str | None:
        """The role serving a step's model (``step@model``: that model's)."""
        step, _, named = step.partition("@")
        with contextlib.suppress(config.ConfigError, ValueError):
            spec = self.spec(named) if named else models.resolve(step)
            return self.role_of(spec)
        return None


def build(document: Mapping[str, Any]) -> Catalog:
    """A catalog of a parsed prax.yaml. A model entry that does not build
    is left out and named in ``problems``, as is a step whose model no
    role here can serve, a model two roles serve, and a ``run:`` entry
    naming a model the file lacks."""
    problems: list[str] = []
    specs: dict[str, models.ModelSpec] = {}
    for name, raw in (document.get("models") or {}).items():
        try:
            specs[name] = models._spec_from(name, raw or {})
        except config.ConfigError as exc:
            problems.append(str(exc))
    run = document.get("run") or {}
    servers: list[Server] = []
    if isinstance(run, Mapping):
        for role in ordered(str(r) for r in run):
            opts = run.get(role) or {}
            if not serves_a_model(role) or not isinstance(opts, Mapping):
                continue
            named = opts.get("model")
            if not named:
                continue
            spec = specs.get(str(named))
            if spec is None:
                problems.append(f"run.{role}: no model named {named!r}")
                continue
            servers.append(
                Server(
                    role=role,
                    model=spec.name,
                    purpose=_PURPOSE_OF_ROLE.get(role, "chat"),
                    base_url=spec.base_url,
                    group=opts.get("group"),
                    on_demand=bool(opts.get("on_demand", False)),
                    idle_minutes=float(opts.get("idle_minutes") or 0),
                )
            )
    seen: dict[str, str] = {}
    for s in servers:
        if s.model in seen:
            problems.append(
                f"model {s.model!r} is served by two roles,"
                f" {seen[s.model]} and {s.role}"
            )
        seen.setdefault(s.model, s.role)
    cat = Catalog(specs, tuple(servers))
    for step, opts in (document.get("steps") or {}).items():
        named = (opts or {}).get("model") if isinstance(opts, Mapping) else None
        spec = specs.get(str(named)) if named else None
        if spec is None or not spec.serve:
            continue  # an API, a server elsewhere, none: no role to look for
        if cat.server_of(spec) is None:
            problems.append(
                f"steps.{step}: {spec.name!r} has a serve: block but no role of"
                " run: serves it; its work waits for nothing"
            )
        elif cat.purpose(spec.name) != "chat":
            problems.append(
                f"steps.{step}: {spec.name!r} is served for"
                f" {cat.purpose(spec.name)}, not to answer a step"
            )
    return Catalog(specs, tuple(servers), tuple(problems))


# the last catalog and the parsed file it was built from
_built: tuple[dict[str, Any], Catalog] | None = None


def current() -> Catalog:
    """The catalog of prax.yaml as it is now: built again only when the
    file was parsed again."""
    global _built
    doc = config.document()
    if _built is None or _built[0] is not doc:
        _built = (doc, build(doc))
    return _built[1]
