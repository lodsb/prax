"""The versioned ontology: which entity and relation types the graph accepts.

``ontology/`` (repo root, or ``ontology.dir`` in prax.yaml) holds one YAML file per
module: ``core.yaml`` with the types every domain shares (person,
organization, document, place, event, work, concept, tool) and one file
per domain, ``research.yaml`` today, a ``family.yaml`` or ``production.yaml``
tomorrow. ``store.link`` validates every edge against the composed
ontology, so misfits never enter the graph (CLAUDE.md invariant 9).

A module file::

    module: research
    version: 5
    requires: [core]
    entity_types:
      author: {parent: person, description: ...}
      paper: {parent: document, description: ...}
    relation_types:
      advised_by: {domain: [author], range: [author], description: ...}
    type_aliases: {technique: method}          # what a model may call it
    relation_aliases:
      supervised_by: advised_by
      mentioned_in: {to: mentions, reversed: true}   # said the other way round

Rules of composition: type and relation names are unique across modules
(the loader refuses a collision); a subtype is accepted wherever its
parent is allowed, so ``affiliated_with`` declared on ``person`` holds for
``author``; a module may only use types of the modules it requires. The
composed version is the modules' versions joined, ``core1+research5``,
stamped on edges and extraction stamps; bumping one module changes the
string, which re-selects documents the way a bump always did.
``for_domains`` narrows the ontology to the core plus named modules, the
prompt a document of that domain gets. A single file without ``module:``
is still accepted as one module with a plain version (tests, small
experiments).
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from prax import config
from prax.text import evidence
from prax.text.names import Spellings, normalize

CORE = "core"
# A domain filter's prefix for a module without the modules built on it
# (``Ontology.within``): ``only:craft`` leaves kitchen and workshop out
ONLY = "only:"
# The store's own kinds of document. A page is written here and a project
# is declared here; neither is ever the extractor reaching for a general
# type, so neither is proposed as one nor folded into its parent.
SELF_KINDS = frozenset({"page", "project"})


@dataclass(frozen=True)
class EntityType:
    name: str
    module: str
    parent: str | None = None
    description: str = ""
    # how the type's names behave, "proper" or "common"; empty inherits
    # from the parent, and a root that says nothing is proper (see
    # ``Ontology.naming``)
    naming: str = ""
    # the same type in a standard vocabulary ("schema:Person",
    # "skos:Concept"): what the type is called where other systems and
    # models know it; it changes what validates in no way (stage AN)
    same_as: tuple[str, ...] = ()


NAMINGS = ("proper", "common")


@dataclass(frozen=True)
class Relation:
    name: str
    domain: frozenset[str] = frozenset()  # empty = unconstrained
    range: frozenset[str] = frozenset()
    description: str = ""
    module: str = CORE
    # what follows from the relation (stage AN): the rule pass derives the
    # closure of a transitive one and the converse of a symmetric one;
    # a functional one (one value a subject) is a constraint whose breach
    # is a finding, never an edge; ``inverse_of`` names the relation that
    # says the same the other way round. None of it changes what
    # validates, so none of it bumps a version
    transitive: bool = False
    symmetric: bool = False
    functional: bool = False
    inverse_of: str = ""
    # a chain of two relations it follows from (OWL's property chain):
    # ``("~depicts", "recorded_at")`` says a person a picture depicts
    # attended the event the picture was recorded at; ``~`` walks a
    # relation backwards
    chain: tuple[str, ...] = ()
    # how a fact of it lasts: "state" (holds for a while: an affiliation),
    # "event" (happens once: a publication), "eternal" (holds as long as
    # the things do: authorship); empty says nothing
    kind: str = ""
    same_as: tuple[str, ...] = ()  # in schema.org, SKOS, PROV-O, Dublin Core
    # how strongly a fact of it connects its two ends, for a path
    # (``prax.graph.paths``): "strong" (a paper cites another, a recipe
    # calls for an ingredient), "weak" (one mentions the other), empty
    # for between
    strength: str = ""


RELATION_KINDS = ("state", "event", "eternal")
RELATION_STRENGTHS = ("strong", "weak")


@dataclass(frozen=True)
class Module:
    name: str
    version: str
    requires: tuple[str, ...]
    types: dict[str, EntityType]
    relations: dict[str, Relation]
    type_aliases: dict[str, str]
    relation_aliases: dict[str, str]
    # the aliases that name the relation the other way round: ``X
    # mentioned_in Y`` is ``Y mentions X``; the ends are swapped with it
    reversed_aliases: frozenset[str] = frozenset()
    # what the document being extracted may be in this module (a paper;
    # a manual, datasheet, schematic or article); empty: a plain document
    self_types: tuple[str, ...] = ()
    # read only where a document's domain set names it (or a module built
    # on it): a document with no set is read against the others alone
    # (``Ontology.for_domains``). A module for one field's own words (music,
    # sound) that every other document would otherwise be read against
    opt_in: bool = False
    # what the module is for, in a line or two: what a client is told that
    # has to choose a document's domains (``GET /domains``)
    description: str = ""


@dataclass(frozen=True)
class Ontology:
    version: str
    modules: dict[str, Module] = field(default_factory=dict)
    types: dict[str, EntityType] = field(default_factory=dict)
    relations: dict[str, Relation] = field(default_factory=dict)
    type_aliases: dict[str, str] = field(default_factory=dict)
    relation_aliases: dict[str, str] = field(default_factory=dict)
    reversed_aliases: frozenset[str] = frozenset()
    self_types: tuple[str, ...] = ()
    # composed subsets by domain set (``for_domains`` is asked per document)
    _subsets: dict[frozenset[str], Ontology] = field(
        default_factory=dict, repr=False, compare=False
    )

    @property
    def entity_types(self) -> frozenset[str]:
        return frozenset(self.types)

    @property
    def relation_types(self) -> frozenset[str]:
        return frozenset(self.relations)

    def describe(self, name: str) -> str:
        t = self.types.get(name)
        return t.description if t else ""

    def parent(self, name: str) -> str | None:
        t = self.types.get(name)
        return t.parent if t else None

    def ancestors(self, name: str) -> list[str]:
        """The type and its parents, nearest first."""
        out = []
        seen: set[str] = set()
        cur: str | None = name
        while cur and cur not in seen and cur in self.types:
            out.append(cur)
            seen.add(cur)
            cur = self.types[cur].parent
        return out

    def is_a(self, name: str, ancestor: str) -> bool:
        return ancestor in self.ancestors(name)

    def naming(self, name: str) -> str:
        """Whether the type's names are ``proper`` or ``common``.

        A proper name belongs to one particular thing — a person, a
        publisher, a product, a title — and is the same string in every
        language: *Clara Schumann* is not translated, and neither is
        *Einführung in die Softwaretechnik*. A common name is the name of
        a kind of thing, which every language has its own word for:
        *Olivenöl* and *olive oil* are one ingredient, *Virtualisierung*
        and *virtualization* one concept.

        The nearest declaration wins, so a subtype may differ from its
        parent in either direction: a ``dish`` is a ``work`` whose name
        translates, a ``standard`` is a ``concept`` whose name does not.
        A type that says nothing and inherits nothing is proper, because
        translating a name that should not be translated is the worse
        mistake of the two.
        """
        for n in self.ancestors(name):
            declared = self.types[n].naming
            if declared:
                return declared
        return "proper"

    @property
    def common_types(self) -> frozenset[str]:
        """The types whose names are a kind of thing, not a particular
        one: what a vocabulary may be standardized across languages."""
        return frozenset(n for n in self.types if self.naming(n) == "common")

    def canonical_type(self, name: str) -> str:
        """A type a model named, as this ontology spells it (aliases)."""
        return self.type_aliases.get(name, name)

    def canonical_relation(self, name: str) -> str:
        return self.relation_aliases.get(name, name)

    def is_reversed(self, name: str) -> bool:
        """Whether a relation a model named runs the other way round from
        the canonical one (``mentioned_in`` for ``mentions``): the caller
        swaps the ends when it takes the canonical name."""
        return name in self.reversed_aliases

    def _allowed(self, allowed: frozenset[str], t: str) -> bool:
        return not allowed or any(a in allowed for a in self.ancestors(t))

    def check_edge(self, src_type: str, rel: str, dst_type: str) -> None:
        """Raise ``ValueError`` unless the edge fits this ontology: a subtype
        passes wherever its parent is allowed."""
        for t in (src_type, dst_type):
            if t not in self.types:
                raise ValueError(
                    f"unknown entity type {t!r} (ontology {self.version} has"
                    f" {sorted(self.types)})"
                )
        r = self.relations.get(rel)
        if r is None:
            raise ValueError(
                f"unknown relation {rel!r} (ontology {self.version} has"
                f" {sorted(self.relations)})"
            )
        if not self._allowed(r.domain, src_type):
            raise ValueError(f"{rel!r} does not accept src type {src_type!r}")
        if not self._allowed(r.range, dst_type):
            raise ValueError(f"{rel!r} does not accept dst type {dst_type!r}")

    def check_names(
        self, src: str, src_type: str, rel: str, dst: str, dst_type: str
    ) -> None:
        """Raise ``ValueError`` when the names say the edge is wrong though
        its types fit: a ``part_of`` the wrong way round, or one that holds
        neither way (``part_of_suspect``), or a ``specializes`` whose
        target only names the source's own type (``names_own_type``). The
        writers call it beside ``check_edge``, so a suspect takes the
        misfit's way to a person."""
        if rel == "specializes" and self.names_own_type(src_type, dst):
            raise ValueError(
                f"specializes names its own type: {dst!r} is what a"
                f" {src_type} is, not a broader one"
            )
        if rel != "part_of":
            return
        said = part_of_suspect(self, src, src_type, dst, dst_type)
        if said:
            raise ValueError(f"part_of {said[0]}: {said[1]}")

    def names_own_type(self, type_name: str, name: str) -> bool:
        """Whether ``name`` is only a word for ``type_name`` or one of its
        parents: the type spelled out, or one of the lexicon's
        ``own_words`` for it ("jins Rast specializes jins", "Dorian
        specializes musical mode"; 10 of 117 facts on ten maqam papers,
        2026-12-10). It says nothing the type does not, so it is no
        broader kind. An alias is not enough: many name a narrower kind (a
        cadence is a chord progression, a synth a device). Accents, case and
        punctuation do not count (``text.names.normalize``): "maqām" is
        "maqam" (2026-12-12)."""
        plain = normalize(name.replace("_", " "), plural=False)
        for article in ("the ", "a ", "an "):
            plain = plain.removeprefix(article)
        forms = {plain, plain.removesuffix("s")}
        own = self.ancestors(type_name)
        listed = lexicon().section("own_words") or {}
        words = {t.replace("_", " ") for t in own}
        for t in own:
            words |= {normalize(str(w), plural=False) for w in listed.get(t) or ()}
        return bool(forms & words)

    def within(self, domain: str) -> frozenset[str]:
        """The modules whose documents are also documents of ``domain``:
        the module and every module built on it. A kitchen document is
        read against craft as well, so it is a craft document too; a
        filter by craft that took only craft's own listed 27 of the 130.
        ``only:craft`` (``ONLY``) is the module alone, for a person who
        wants craft without the recipes built on it."""
        if domain.startswith(ONLY) or domain not in self.modules:
            return frozenset({domain.removeprefix(ONLY)})
        return frozenset(
            m.name for m in self.modules.values() if domain in _closure(m, self.modules)
        )

    def domains_of(self, type_name: str) -> frozenset[str] | None:
        """The domains a thing of this type can be found in: the module
        that declares the type and every module built on it (`material`
        is craft's, so craft, kitchen and workshop). None for a core type,
        or one no module declares, which is everywhere.

        What a search uses to keep a word the graph added to a query
        where its sense lives: `apple` reached through the ingredient is
        a word for recipes, not for the Logic manuals, which name the
        organization.
        """
        home = next(
            (m.name for m in self.modules.values() if type_name in m.types), None
        )
        if home is None or home == CORE:
            return None
        return frozenset(
            m.name for m in self.modules.values() if home in _closure(m, self.modules)
        )

    def for_domains(self, domains: list[str] | set[str] | None) -> Ontology:
        """The core plus the named modules (and what they require): the
        ontology a document of those domains is extracted against. None
        or an empty set is every module that is not ``opt_in`` nor built on
        one, which is the whole ontology while none is."""
        if not domains:
            if not any(m.opt_in for m in self.modules.values()):
                return self
            return self._undomained()
        key = frozenset(d for d in domains if d in self.modules)
        if key not in self._subsets:
            wanted: set[str] = {CORE}
            stack = list(key)
            while stack:
                m = stack.pop()
                if m in wanted:
                    continue
                wanted.add(m)
                stack.extend(self.modules[m].requires)
            self._subsets[key] = compose(
                [self.modules[m] for m in self.modules if m in wanted]
            )
        return self._subsets[key]

    def _undomained(self) -> Ontology:
        """Every module whose closure holds no ``opt_in`` one, cached under
        the empty key (no domain set asks for nothing by name)."""
        key: frozenset[str] = frozenset()
        if key not in self._subsets:
            opt_in = {n for n, m in self.modules.items() if m.opt_in}
            self._subsets[key] = compose(
                [
                    m
                    for m in self.modules.values()
                    if not (_closure(m, self.modules) & opt_in)
                ]
            )
        return self._subsets[key]


def _names(section: Any, what: str) -> dict[str, dict[str, Any]]:
    """Normalize a list-or-mapping section to ``{name: attrs}``."""
    if section is None:
        return {}
    if isinstance(section, dict):
        return {str(k): dict(v or {}) for k, v in section.items()}
    if isinstance(section, list):
        out: dict[str, dict[str, Any]] = {}
        for entry in section:
            if isinstance(entry, str):
                out[entry] = {}
            elif isinstance(entry, dict) and len(entry) == 1:
                ((k, v),) = entry.items()
                out[str(k)] = dict(v or {})
            else:
                raise ValueError(f"bad {what} entry: {entry!r}")
        return out
    raise ValueError(f"{what} must be a list or mapping")


def _naming(type_name: str, value: Any) -> str:
    """A type's declared ``naming``, checked. Absent inherits."""
    if value is None:
        return ""
    got = str(value).strip().lower()
    if got not in NAMINGS:
        raise ValueError(
            f"entity type {type_name!r}: naming is {got!r}, one of {', '.join(NAMINGS)}"
        )
    return got


def _same_as(name: str, value: Any) -> tuple[str, ...]:
    """A ``same_as`` entry: one ``prefix:Term`` or a list of them."""
    if value is None:
        return ()
    items = [value] if isinstance(value, str) else list(value)
    for item in items:
        if not isinstance(item, str) or ":" not in item:
            raise ValueError(f"{name!r}: same_as is prefix:Term, not {item!r}")
    return tuple(items)


def lint(types: dict[str, EntityType], relations: dict[str, Relation]) -> list[str]:
    """What contradicts itself in the composed ontology (stage AN): a
    relation transitive and functional at once (its closure would give a
    subject several values), symmetric between types it cannot hold the
    other way round, an ``inverse_of`` that names nothing or is not
    mutual, a ``chain`` that is not two known relations, an unknown
    ``kind``, a subtype cycle."""
    out = [m for r in relations.values() for m in _relation_faults(r, relations)]
    for t in types.values():
        seen = {t.name}
        parent = t.parent
        while parent:
            if parent in seen:
                out.append(f"entity type {t.name!r} is in a subtype cycle")
                break
            seen.add(parent)
            parent = types[parent].parent if parent in types else None
    return out


def _relation_faults(r: Relation, relations: dict[str, Relation]) -> list[str]:
    """What one relation says that contradicts itself or the others."""
    out: list[str] = []
    if r.transitive and r.functional:
        out.append(f"relation {r.name!r} is transitive and functional")
    if r.symmetric and r.domain and r.range and r.domain != r.range:
        out.append(f"relation {r.name!r} is symmetric but its domain is not its range")
    if r.inverse_of:
        out += _inverse_faults(r, relations)
    if r.chain:
        steps = [s.removeprefix("~") for s in r.chain]
        if len(steps) != 2:
            out.append(f"relation {r.name!r}: a chain is two relations")
        for s in steps:
            if s not in relations:
                out.append(f"relation {r.name!r}: chain names {s!r}, unknown")
            elif s == r.name:
                out.append(f"relation {r.name!r}: a chain through itself")
    if r.kind and r.kind not in RELATION_KINDS:
        out.append(f"relation {r.name!r}: kind {r.kind!r}, one of {RELATION_KINDS}")
    if r.strength and r.strength not in RELATION_STRENGTHS:
        out.append(
            f"relation {r.name!r}: strength {r.strength!r}, one of {RELATION_STRENGTHS}"
        )
    return out


def _inverse_faults(r: Relation, relations: dict[str, Relation]) -> list[str]:
    other = relations.get(r.inverse_of)
    if other is None:
        return [f"relation {r.name!r}: inverse_of {r.inverse_of!r} is unknown"]
    if other.inverse_of and other.inverse_of != r.name:
        said = f"inverse_of {r.inverse_of!r}, which says {other.inverse_of!r}"
        return [f"relation {r.name!r}: {said}"]
    if r.symmetric:
        return [f"relation {r.name!r} is symmetric and has an inverse"]
    return []


def parse_module(text: str, *, name: str | None = None) -> Module:
    """One module file. Without ``module:`` the file is a module named
    ``name`` (default ``main``) that requires nothing."""
    data = yaml.safe_load(text) or {}
    if "version" not in data:
        raise ValueError("ontology module has no version")
    mod = str(data.get("module") or name or "main")
    types = {
        n: EntityType(
            name=n,
            module=mod,
            parent=str(a["parent"]) if a.get("parent") else None,
            description=str(a.get("description") or "").strip(),
            naming=_naming(n, a.get("naming")),
            same_as=_same_as(n, a.get("same_as")),
        )
        for n, a in _names(data.get("entity_types"), "entity_types").items()
    }
    relations = {
        n: Relation(
            name=n,
            domain=frozenset(a.get("domain") or []),
            range=frozenset(a.get("range") or []),
            description=str(a.get("description") or "").strip(),
            module=mod,
            transitive=bool(a.get("transitive", False)),
            symmetric=bool(a.get("symmetric", False)),
            functional=bool(a.get("functional", False)),
            inverse_of=str(a.get("inverse_of") or ""),
            chain=tuple(str(s) for s in (a.get("chain") or [])),
            kind=str(a.get("kind") or ""),
            strength=str(a.get("strength") or ""),
            same_as=_same_as(n, a.get("same_as")),
        )
        for n, a in _names(data.get("relation_types"), "relation_types").items()
    }
    relation_aliases: dict[str, str] = {}
    reversed_aliases: set[str] = set()
    for k, v in (data.get("relation_aliases") or {}).items():
        # a plain name, or {to: name, reversed: true} for one said the
        # other way round (X mentioned_in Y is Y mentions X)
        if isinstance(v, dict):
            if "to" not in v or set(v) - {"to", "reversed"}:
                raise ValueError(
                    f"relation alias {k!r}: expected a name or {{to, reversed}}"
                )
            relation_aliases[str(k)] = str(v["to"])
            if v.get("reversed"):
                reversed_aliases.add(str(k))
        else:
            relation_aliases[str(k)] = str(v)
    return Module(
        name=mod,
        version=str(data["version"]),
        requires=tuple(str(r) for r in (data.get("requires") or [])),
        types=types,
        relations=relations,
        type_aliases={
            str(k): str(v) for k, v in (data.get("type_aliases") or {}).items()
        },
        relation_aliases=relation_aliases,
        reversed_aliases=frozenset(reversed_aliases),
        self_types=tuple(str(t) for t in (data.get("self_types") or [])),
        opt_in=_flag(data.get("opt_in", False), f"module {mod!r}: opt_in"),
        description=str(data.get("description") or "").strip(),
    )


def _flag(value: Any, what: str) -> bool:
    """A yes or no in a module file, refusing any other word."""
    if not isinstance(value, bool):
        raise ValueError(f"{what} is true or false, not {value!r}")  # noqa: TRY004 (a module's fault)
    return value


def _declare(
    into: dict[str, Any], what: str, module: str, found: dict[str, Any]
) -> None:
    """One module's types or relations into the composed set; a name two
    modules declare is refused."""
    for n, x in found.items():
        if n in into:
            raise ValueError(
                f"{what} {n!r} is declared by both {into[n].module!r} and {module!r}"
            )
        into[n] = x


def _check_references(
    types: dict[str, EntityType], relations: dict[str, Relation]
) -> None:
    """Every parent and every relation's domain and range name a type."""
    for t in types.values():
        if t.parent and t.parent not in types:
            raise ValueError(f"type {t.name!r} has unknown parent {t.parent!r}")
    for r in relations.values():
        for side, names in (("domain", r.domain), ("range", r.range)):
            unknown = set(names) - set(types)
            if unknown:
                raise ValueError(
                    f"relation {r.name!r} {side} names unknown types {unknown}"
                )


def _aliases(
    what: str,
    aliases: dict[str, str],
    declared: dict[str, Any],
    visible: set[str],
    into: dict[str, str],
) -> list[str]:
    """One module's aliases of types or relations into the composed set.

    An alias may not shadow a name its own module or a required module
    declares. When two independent modules meet (research and studio both
    loaded) and one's alias names the other's declared name, the declared
    name wins and the alias is left out. Returns the aliases taken."""
    taken = []
    for alias, target in aliases.items():
        if target not in declared or (
            alias in declared and declared[alias].module in visible
        ):
            raise ValueError(f"{what} alias {alias!r} -> {target!r} is not valid")
        if alias not in declared:
            into[alias] = target
            taken.append(alias)
    return taken


def _version(modules: list[Module]) -> str:
    """The modules' versions joined, core first (``core8+research9``); a
    single unnamed module keeps its plain version."""
    if len(modules) == 1 and modules[0].name == "main":
        return modules[0].version
    ordered = sorted(modules, key=lambda m: (m.name != CORE, m.name))
    return "+".join(f"{m.name}{m.version}" for m in ordered)


def compose(modules: list[Module]) -> Ontology:
    """Merge modules into one ontology, checking names, parents, domains
    and requirements."""
    by_name = {m.name: m for m in modules}
    types: dict[str, EntityType] = {}
    relations: dict[str, Relation] = {}
    for m in modules:
        for req in m.requires:
            if req not in by_name:
                raise ValueError(
                    f"module {m.name!r} requires {req!r}, which is not loaded"
                )
        _declare(types, "entity type", m.name, m.types)
        _declare(relations, "relation", m.name, m.relations)
    _check_references(types, relations)
    problems = lint(types, relations)
    if problems:
        raise ValueError("the ontology contradicts itself: " + "; ".join(problems))
    type_aliases: dict[str, str] = {}
    relation_aliases: dict[str, str] = {}
    reversed_aliases: set[str] = set()
    for m in modules:
        visible = _closure(m, by_name)
        _aliases("type", m.type_aliases, types, visible, type_aliases)
        taken = _aliases(
            "relation", m.relation_aliases, relations, visible, relation_aliases
        )
        reversed_aliases |= {a for a in taken if a in m.reversed_aliases}
    self_types: list[str] = []
    for m in modules:
        for own in m.self_types:
            if own not in types:
                raise ValueError(f"module {m.name!r}: self type {own!r} is unknown")
            if own not in self_types:
                self_types.append(own)
    return Ontology(
        version=_version(modules),
        modules={m.name: m for m in modules},
        types=types,
        relations=relations,
        type_aliases=type_aliases,
        relation_aliases=relation_aliases,
        reversed_aliases=frozenset(reversed_aliases),
        self_types=tuple(self_types),
    )


def _closure(m: Module, by_name: dict[str, Module]) -> set[str]:
    """The module and everything it requires, transitively."""
    seen: set[str] = set()
    stack = [m.name]
    while stack:
        n = stack.pop()
        if n in seen or n not in by_name:
            continue
        seen.add(n)
        stack.extend(by_name[n].requires)
    return seen


def parse(text: str) -> Ontology:
    """A single file as a whole ontology (the legacy form)."""
    return compose([parse_module(text)])


LEXICON = "lexicon"  # a file beside the modules that is not one of them
SAMENESS = "sameness"  # nor is this one: what "the same thing" means
GENRES = "genres"  # nor this: what a document is (stage Z)
SUBJECTS = "subjects"  # nor this: what a document is about, in a person's words
# the ask of genres.yaml's `reading` that is the prompt's own, written in
# `prax.graph.extraction` (`PAPER_ASK` there): what a paper is asked
DEFAULT_ASK = "default"
BESIDE = (LEXICON, SAMENESS, GENRES, SUBJECTS)


def load_dir(directory: Path, extra: Iterable[Path] = ()) -> Ontology:
    """The modules of ``directory``, and the module files ``extra`` names
    (the packs', docs/packs.md), composed in the order of their names as
    one directory's were."""
    # the lexicon is words *about* the types, not types: composed as a
    # module it would join the version string, and every document would
    # look unread against the new version
    files = sorted(
        [f for f in directory.glob("*.yaml") if f.stem not in BESIDE] + list(extra),
        key=lambda f: f.name,
    )
    texts = [(f.stem, f.read_text(encoding="utf-8")) for f in files]
    # and a file that does not say it is one is not a module either. A
    # door started before a file beside the modules was written knew no
    # name for it, read it as a module, and stamped 883 edges with
    # "+genres1" or "+subjects1" (2026-09-29); a module names itself
    texts = [(stem, text) for stem, text in texts if _is_module(text)]
    if not texts:
        raise ValueError(f"no ontology modules in {directory}")
    return compose([parse_module(text, name=stem) for stem, text in texts])


def _is_module(text: str) -> bool:
    """Whether a YAML file in the ontology directory is a module: it
    names itself (``module:``) or declares types or relations."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return True  # a broken module is an error to see, not a file to skip
    return isinstance(data, dict) and any(
        k in data for k in ("module", "entity_types", "relation_types")
    )


@dataclass(frozen=True)
class Lexicon:
    """The words that say what a name is, and that a name is not one.

    Data beside the types they are about (``ontology/lexicon.yaml``)
    rather than regular expressions in the module that reads them, so a
    cue can be added, versioned and measured like anything else the
    ontology holds. It changes what a typing rule guesses about a misfit,
    never what the ontology accepts, so it bumps no module version.
    """

    version: str = "0"
    # (stems, whole words): a stem matches from the start of a word on, a
    # word must be the whole one — "mit" is MIT and not Smith
    organization: tuple[tuple[str, ...], tuple[str, ...]] = ((), ())
    top_organization: tuple[tuple[str, ...], tuple[str, ...]] = ((), ())
    by_type: tuple[tuple[str, tuple[str, ...]], ...] = ()  # ordered: first wins
    exact: frozenset[str] = frozenset()
    vague_start: tuple[str, ...] = ()
    never_start: tuple[str, ...] = ()
    # a number a text refers by, and how a citation joins its surnames
    # (``reference_name``)
    referred_by: tuple[str, ...] = ()
    cited_after: tuple[str, ...] = ()
    cited_with: tuple[str, ...] = ()
    # which end of a part_of is the part (``part_of_suspect``)
    part: tuple[tuple[str, ...], tuple[str, ...]] = ((), ())
    numbered: tuple[str, ...] = ()
    whole: tuple[tuple[str, ...], tuple[str, ...]] = ((), ())
    generic: frozenset[str] = frozenset()
    # what a "venue" name says it is instead: publisher, company,
    # institution, none (``not_a_venue``)
    not_a_venue: tuple[tuple[str, tuple[tuple[str, ...], tuple[str, ...]]], ...] = ()
    ranks: tuple[tuple[int, tuple[tuple[str, ...], tuple[str, ...]]], ...] = ()
    # every other section, the core file's and the packs' (a pack's
    # ``lexicon.yaml``: research's venue words, craft's ingredient words),
    # as JSON so the lexicon stays hashable; read with ``section``
    more: str = "{}"

    def section(self, name: str) -> Any:
        """A section the fields above do not hold, None when no file has
        it."""
        return _sections(self.more).get(name)

    def type_of(self, name: str) -> str | None:
        """The type a name's own words say it is, or None."""
        low = name.lower()
        for etype, cues in self.by_type:
            if any(cue in low for cue in cues):
                return etype
        return None


# the sections the Lexicon's own fields hold
_LEXICON_FIELDS = (
    "version",
    "organization",
    "top_organization",
    "by_type",
    "not_a_name",
    "part_of",
    "not_a_venue",
)


@functools.lru_cache(maxsize=8)
def _sections(more: str) -> dict[str, Any]:
    out: dict[str, Any] = json.loads(more)
    return out


def parse_lexicon(text: str, packs: Iterable[str] = ()) -> Lexicon:
    """The core lexicon, and the packs' sections beside it. A section is
    one file's: two files that both hold one are refused, as two modules
    declaring one name are."""
    data = yaml.safe_load(text) or {}
    more = {k: v for k, v in data.items() if k not in _LEXICON_FIELDS}
    for extra in packs:
        for k, v in (yaml.safe_load(extra) or {}).items():
            if k in _LEXICON_FIELDS or k in more:
                raise ValueError(f"lexicon section {k!r} is declared twice")
            more[k] = v
    words = data.get("not_a_name") or {}
    parts = data.get("part_of") or {}

    def seq(section: Any) -> tuple[str, ...]:
        return tuple(str(x) for x in (section or []))

    def cues(section: Any) -> tuple[tuple[str, ...], tuple[str, ...]]:
        section = section or {}
        return seq(section.get("stems")), seq(section.get("words"))

    return Lexicon(
        version=str(data.get("version") or "0"),
        organization=cues(data.get("organization")),
        top_organization=cues(data.get("top_organization")),
        by_type=tuple((str(k), seq(v)) for k, v in (data.get("by_type") or {}).items()),
        exact=frozenset(str(x).lower() for x in (words.get("exact") or [])),
        vague_start=seq(words.get("vague_start")),
        never_start=seq(words.get("never_start")),
        referred_by=seq(words.get("referred_by")),
        cited_after=seq(words.get("cited_after")),
        cited_with=seq(words.get("cited_with")),
        part=cues(parts.get("part")),
        numbered=seq(parts.get("numbered")),
        whole=cues(parts.get("whole")),
        generic=frozenset(str(x).lower() for x in (parts.get("generic") or [])),
        not_a_venue=tuple(
            (str(k), cues(v)) for k, v in (data.get("not_a_venue") or {}).items()
        ),
        ranks=tuple(
            sorted((int(k), cues(v)) for k, v in (parts.get("ranks") or {}).items())
        ),
        more=json.dumps(more, sort_keys=True, ensure_ascii=False),
    )


def cue_pattern(cues: tuple[tuple[str, ...], tuple[str, ...]]) -> re.Pattern[str]:
    """A lexicon section as one pattern: a stem matches from the start of
    a word on, a whole word must be the whole word. Longest first, so
    "inc." wins over "inc". The edges are "no word character there", not
    ``\\b``, so a cue that begins or ends in punctuation ("corp.", "& sons")
    matches too (the review of 2026-10-04)."""
    stems, words = cues
    parts = [rf"(?<!\w){re.escape(w)}" for w in sorted(stems, key=len, reverse=True)]
    parts += [
        rf"(?<!\w){re.escape(w)}(?!\w)" for w in sorted(words, key=len, reverse=True)
    ]
    return re.compile("|".join(parts) or r"(?!x)x", re.IGNORECASE)


@functools.lru_cache(maxsize=4)
def _direction_cues(
    lex: Lexicon,
) -> tuple[re.Pattern[str], re.Pattern[str], list[tuple[int, re.Pattern[str]]]]:
    part = cue_pattern(lex.part)
    if lex.numbered:
        words = "|".join(
            re.escape(w) for w in sorted(lex.numbered, key=len, reverse=True)
        )
        # a number or a roman numeral after the word: "Teil 1", "Vol. IV"
        numbered = re.compile(
            rf"\b(?:{words})(?:\s|\b)\s*(?:\d|[ivxlc]+\b)", re.IGNORECASE
        )
        part = re.compile(f"{part.pattern}|{numbered.pattern}", re.IGNORECASE)
    return part, cue_pattern(lex.whole), [(r, cue_pattern(c)) for r, c in lex.ranks]


_DIGIT = re.compile(r"\d")
HEAD_CHARS = 30  # where a name says what it is
_FOLD = re.compile(r"[\W_]+")


def _words(name: str) -> list[str]:
    """The content words of a name: four letters or more."""
    return [w for w in _FOLD.sub(" ", name.lower()).split() if len(w) >= 4]


def _folded(name: str) -> str:
    return " " + " ".join(_FOLD.sub(" ", name.lower()).split()) + " "


# A number a text refers by is never a name: a bare one or a run of them
# ("12", "3, 4"), a reference, figure, table, equation, section or chapter
# number ("[12]", "fig. 3", "Abb. 3"), and surnames around a bracketed
# reference ("Smith et al. [12]"); the words are the lexicon's
_NUMBERS = re.compile(r"^\W*\d+(\W+\d+)*\W*$")
_BRACKETED = re.compile(r"\[\s*\d+(?:\s*[,–-]\s*\d+)*\s*\]")
# a surname as a citation prints it: a capital, then letters, an
# apostrophe or a hyphen ("O'Neil", "Müller-Lyer")
_SURNAME = re.compile(r"^[^\W\d_][\w'’-]*$")


@functools.lru_cache(maxsize=8)
def _numbered(words: tuple[str, ...]) -> re.Pattern[str]:
    """ "Fig. 3", "Abb. (4)", "Tabelle 2-3": a word of ``words`` and a
    number after it, the word's full stop optional."""
    alts = "|".join(
        re.escape(w.rstrip(".")) + r"\.?"
        for w in sorted({w.rstrip(".") for w in words}, key=len, reverse=True)
    )
    return re.compile(
        r"^(?:\[|\()?\s*(?:" + (alts or r"(?!)") + r")"
        r"\s*\(?\d{1,4}(?:\s*[-–,]\s*\d{1,4})?\)?\s*(?:\]|\))?$",
        re.IGNORECASE,
    )


def _cited_as(rest: str, after: tuple[str, ...], joins: tuple[str, ...]) -> bool:
    """Whether what stands beside a bracketed number is surnames as a
    citation prints them: one with a word of ``after`` ("Smith et al."),
    two or three joined by ``joins`` ("Smith and Jones"), or nothing."""
    text = " ".join(rest.replace(",", " ").split())
    if not text:
        return True
    low = text.lower()
    tail = next(
        (
            t
            for t in sorted(after, key=len, reverse=True)
            if low == t.lower() or low.endswith(" " + t.lower())
        ),
        None,
    )
    if tail is not None:
        text = text[: len(text) - len(tail)].strip()
    split = (
        r"\s+(?:" + "|".join(re.escape(j) for j in joins) + r")\s+" if joins else "$^"
    )
    parts = [p for p in re.split(split, text, flags=re.IGNORECASE) if p]
    if not parts or not all(_SURNAME.match(p) and p[0].isupper() for p in parts):
        return False
    return (tail is not None and len(parts) == 1) or 2 <= len(parts) <= 3


def reference_name(name: str, lex: Lexicon | None = None) -> bool:
    """Whether a name is only a number the text refers by. Extraction drops
    such an end, the review rules on it and the heal pass lists the ones
    written before. Until 2026-11-09 each had a pattern of its own, so "Fig.
    3" was written by extraction and then listed by heal (structure review
    finding 24). The words a number follows are the lexicon's
    (``not_a_name.referred_by``), in the library's languages, where they
    were English in code (quality review 2026-11-11, finding 10). Surnames
    around a bracketed reference ("Smith et al. [12]", "Hochreiter and
    Schmidhuber [7]") are a citation where a title belongs; a short title
    with its number ("BERT [4]", "Long Short-Term Memory [7]") is a name,
    which a count of three words dropped (finding 9). ``lex`` is the
    lexicon a caller in a loop holds: ``lexicon()`` stats its files."""
    plain = name.strip()
    if _NUMBERS.match(plain):
        return True
    lex = lex or lexicon()
    if _numbered(lex.referred_by).match(plain):
        return True
    if not _BRACKETED.search(plain):
        return False
    return _cited_as(_BRACKETED.sub(" ", plain), lex.cited_after, lex.cited_with)


def part_of_suspect(
    onto: Ontology, src: str, src_type: str, dst: str, dst_type: str
) -> tuple[str, str] | None:
    """Whether ``src part_of dst`` looks wrong from its names: ``(verdict,
    reason)`` or None. ``reversed``: the destination is the part, by
    structure (the source is the higher organization, or the destination
    is the source's name and a number more or its exam). ``misfit``: what
    holds neither way round (a university part of a project, a paper part
    of a publisher, anything part of "course"). ``doubtful``: a cue says so
    (the destination names a part and the source does not, or the source
    names a whole), which a topic in an exercise sheet also does. The cues
    are the lexicon's ``part_of`` section. Every verdict keeps the triple
    out of the graph for a person and out of the rule pass's premises; only
    ``reversed`` and ``misfit`` are ever mended without one looking, and
    only by ``prax heal --check backwards-part-of --apply``."""
    lex = lexicon()
    part, whole, ranks = _direction_cues(lex)
    sheet = cue_pattern(lex.part)  # the part words without the numbered ones
    plain = " ".join(dst.lower().split())
    for article in ("the ", "a ", "an "):
        plain = plain.removeprefix(article)
    if plain in lex.generic:
        return "misfit", f"{dst!r} is a kind of thing, not one"

    def rank(name: str) -> int:
        return max((r for r, pat in ranks if pat.search(name)), default=0)

    org = "organization"
    src_org = src_type in onto.types and onto.is_a(src_type, org)
    dst_org = dst_type in onto.types and onto.is_a(dst_type, org)
    rs, rd = rank(src), rank(dst)
    ps, pd = bool(part.search(src)), bool(part.search(dst))
    ws, wd = bool(whole.search(src)), bool(whole.search(dst))
    fs, fd = _folded(src), _folded(dst)
    if len(fs) > 3 and fs in fd:
        extra = fd.replace(fs, " ")
        # "Klausur zur Vorlesung X" is the exam of the course X
        if sheet.search(extra):
            return "reversed", f"{dst!r} is a part of {src!r} by its name"
        # "Chapter 32- The Laplace Transform" is the chapter itself
        if _DIGIT.search(extra) and not part.search(extra):
            return "reversed", f"{dst!r} is {src!r} and a number more"
        return None
    if rs and rd:
        if rs > rd:
            return "reversed", f"{src!r} ranks above {dst!r} as an organization"
        return None
    # the institution leads the name: a document's title that only
    # mentions one near its end ("… Referat, TU München") says nothing
    if rank(src[:HEAD_CHARS]) >= 3 and not rd and not dst_org:
        return "misfit", f"{src!r} is an institution, part of no {dst_type}"
    if src_org and not dst_org:
        return "misfit", f"an organization is part of no {dst_type}"
    if dst_org and not src_org and onto.is_a(src_type, "document"):
        return "misfit", f"a {src_type} is part of no organization"
    # what the cues say is a guess, for a person: a topic is in an exercise
    # sheet as often as a course is wrongly said to be. "Journal X, Vol. 4"
    # names a part and a whole, and an article is in it; a section shares
    # words with the chapter it is in
    shared = set(_words(src)) & set(_words(dst))
    if pd and not ps and not wd and not shared:
        return "doubtful", f"{dst!r} names a part and {src!r} does not"
    # a project may hold proceedings or a series
    if ws and not wd and not ps and dst_type != "project":
        return "doubtful", f"{src!r} names a whole and {dst!r} does not"
    return None


@dataclass(frozen=True)
class Case:
    """One kind of pair, as the rule states it, with its examples."""

    text: str
    examples: tuple[tuple[str, str], ...] = ()

    def said(self) -> str:
        if not self.examples:
            return self.text
        pairs = ", ".join(f'"{a}" and "{b}"' for a, b in self.examples)
        return f"{self.text} ({pairs})"


@dataclass(frozen=True)
class Sameness:
    """What "the same thing" means for a likely pair: the cases that are
    one thing and those that are two, for every pair, and a module's own
    cases for the pairs of its types (``ontology/sameness.yaml``). Every
    judge is given the same text: the local model, the paid one, and the
    person on the Review page."""

    version: str = "0"
    same: tuple[Case, ...] = ()
    different: tuple[Case, ...] = ()
    # module -> (its same cases, its different cases)
    modules: tuple[tuple[str, tuple[Case, ...], tuple[Case, ...]], ...] = ()

    def cases(self, modules: Iterable[str] = ()) -> tuple[list[Case], list[Case]]:
        """The same and the different cases for pairs of these modules."""
        wanted = set(modules)
        same, different = list(self.same), list(self.different)
        for name, s, d in self.modules:
            if name in wanted:
                same += s
                different += d
        return same, different

    def rule(self, modules: Iterable[str] = ()) -> str:
        """The rule as two lines of a question to a model."""
        same, different = self.cases(modules)
        return (
            "The same thing: " + "; ".join(c.said() for c in same) + ".\n"
            "Different things: " + "; ".join(c.said() for c in different) + ".\n"
        )

    def as_dict(self) -> dict[str, Any]:
        """The whole rule for a reader: the Review page shows it."""

        def cases(cs: tuple[Case, ...]) -> list[dict[str, Any]]:
            return [
                {"case": c.text, "examples": [list(e) for e in c.examples]} for c in cs
            ]

        return {
            "version": self.version,
            "same": cases(self.same),
            "different": cases(self.different),
            "modules": {
                name: {"same": cases(s), "different": cases(d)}
                for name, s, d in self.modules
            },
        }


def parse_sameness(text: str) -> Sameness:
    data = yaml.safe_load(text) or {}

    def cases(section: Any) -> tuple[Case, ...]:
        return tuple(
            Case(
                str(c["case"]),
                tuple((str(e[0]), str(e[1])) for e in c.get("examples") or []),
            )
            for c in section or []
        )

    return Sameness(
        version=str(data.get("version") or "0"),
        same=cases(data.get("same")),
        different=cases(data.get("different")),
        modules=tuple(
            (str(name), cases((m or {}).get("same")), cases((m or {}).get("different")))
            for name, m in (data.get("modules") or {}).items()
        ),
    )


@dataclass(frozen=True)
class Level:
    """A level of a facet and the labels under it, each with its line of
    description: for the genres, what a text does and the forms it takes;
    for the subjects, a field and the subjects in it."""

    name: str
    description: str
    genres: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Facet:
    """A vocabulary a document is labelled with, in two levels: what it is
    (``ontology/genres.yaml``) or what it is about
    (``ontology/subjects.yaml``). The labels a person gives on the Review
    page's "genre" tab and a model gives later. A label is one under a
    level, or a level alone, for a document that fits none under it. The
    YAML names the labels under a level ``genres`` in both files."""

    version: str = "0"
    levels: tuple[Level, ...] = ()
    # a label in schema.org's words, where a type says the same thing
    same_as: tuple[tuple[str, str], ...] = ()
    # what an extraction asks of a document by its labels (genres.yaml's
    # ``reading``): the asks by name, and label -> ask in the order chosen
    asks: tuple[tuple[str, str], ...] = ()
    reading: tuple[tuple[str, str], ...] = ()

    def ask_for(self, labels: Iterable[str]) -> str | None:
        """The name of what an extraction asks of a document with these
        labels: the first of them in ``reading``'s order, None for the
        default ask (no label of the list, or one mapped to ``default``)."""
        have = set(labels)
        for label, ask in self.reading:
            if label in have:
                return None if ask == DEFAULT_ASK else ask
        return None

    def ask(self, name: str) -> str | None:
        """An ask's words, or None when the file has no such ask."""
        return dict(self.asks).get(name)

    def standard(self, label: str) -> str | None:
        """A label's schema.org type (``schema:Recipe``), or None."""
        return dict(self.same_as).get(label)

    def standards(self) -> tuple[str, ...]:
        """The schema.org types the labels name, without the prefix, in the
        order of the file."""
        bare = (
            st.split(":", 1)[-1] for _, st in self.same_as if st.startswith("schema:")
        )
        return tuple(dict.fromkeys(bare))

    def label_for(self, standard: str) -> str | None:
        """The label a schema.org type names (``Recipe`` or
        ``schema:Recipe``), the first in the file when two share it."""
        want = standard if ":" in standard else f"schema:{standard}"
        return next((lb for lb, st in self.same_as if st == want), None)

    def labels(self) -> list[str]:
        """Every label, level by level, each level before its genres."""
        out: list[str] = []
        for lv in self.levels:
            out.append(lv.name)
            out += [g for g, _ in lv.genres]
        return out

    def level_of(self, label: str) -> str | None:
        """The level a label belongs to (a level is its own), or None."""
        for lv in self.levels:
            if label == lv.name or any(label == g for g, _ in lv.genres):
                return lv.name
        return None

    def check(self, labels: Iterable[str]) -> list[str]:
        """The labels without repeats, in the vocabulary's order; a
        ValueError names the first one that is not in it."""
        known = self.labels()
        given = set()
        for label in labels:
            if label not in known:
                raise ValueError(f"unknown label {label!r}; the labels are {known}")
            given.add(label)
        return [x for x in known if x in given]

    def implied(self, labels: Iterable[str]) -> list[str]:
        """The labels with the level of each one added: a label under a
        level is that level too, as a person ticks it (2026-09-29: the
        user ticked "informational" beside "paper" throughout). In the
        vocabulary's order; a ValueError names an unknown label."""
        given = self.check(labels)
        levels = {lv for x in given if (lv := self.level_of(x))}
        return self.check([*given, *levels])

    def as_dict(self) -> dict[str, Any]:
        """The vocabulary for a reader: the Review page shows it."""
        return {
            "version": self.version,
            "levels": [
                {
                    "name": lv.name,
                    "description": lv.description,
                    "genres": [
                        {"name": g, "description": d}
                        | ({"same_as": st} if (st := self.standard(g)) else {})
                        for g, d in lv.genres
                    ],
                }
                for lv in self.levels
            ],
        }


def parse_facet(text: str, *, name: str = GENRES) -> Facet:
    data = yaml.safe_load(text) or {}
    levels: list[Level] = []
    seen: set[str] = set()
    for level, body in (data.get("levels") or {}).items():
        body = body or {}
        under = tuple(
            (str(g), str(d or "")) for g, d in (body.get("genres") or {}).items()
        )
        for label in (str(level), *(g for g, _ in under)):
            if label in seen:
                raise ValueError(f"{name}.yaml names {label!r} twice")
            seen.add(label)
        levels.append(Level(str(level), str(body.get("description") or ""), under))
    same = tuple((str(k), str(v)) for k, v in (data.get("same_as") or {}).items())
    unknown = sorted(k for k, _ in same if k not in seen)
    if unknown:
        raise ValueError(f"{name}.yaml maps labels it does not name: {unknown}")
    reading = data.get("reading") or {}
    asks = tuple(
        (str(k), " ".join(str(v).split()))
        for k, v in (reading.get("asks") or {}).items()
    )
    by_label = tuple(
        (str(k), str(v)) for k, v in (reading.get("by_label") or {}).items()
    )
    named = {DEFAULT_ASK, *(k for k, _ in asks)}
    wrong = sorted(
        {k for k, _ in by_label if k not in seen}
        | {v for _, v in by_label if v not in named}
    )
    if wrong:
        raise ValueError(f"{name}.yaml reading names what it does not hold: {wrong}")
    return Facet(
        version=str(data.get("version") or "0"),
        levels=tuple(levels),
        same_as=same,
        asks=asks,
        reading=by_label,
    )


def path() -> Path:
    return Path(config.setting("ontology.dir", "PRAX_ONTOLOGY", config.ONTOLOGY_PATH))


@functools.lru_cache(maxsize=16)
def _packed(p: Path) -> bool:
    """Whether the packs' knowledge joins ``p``: for the core directory of
    the repository. A directory a host or a test names is the whole
    ontology, as it was before packs (docs/packs.md). Kept per path: the
    two ``resolve`` calls are some 60 µs on Windows, and every look at the
    ontology asked three times."""
    return p.is_dir() and p.resolve() == config.ONTOLOGY_PATH.resolve()


def _pack_modules(p: Path) -> list[Path]:
    if not _packed(p):
        return []
    from prax import packs

    return packs.ontology_files()


def _pack_sameness(p: Path) -> list[Path]:
    if not _packed(p):
        return []
    from prax import packs

    return packs.sameness_files()


def module_files() -> dict[str, Path]:
    """Each composed module's own file, by module name: the core
    directory's and the packs'."""
    p = path()
    if not p.is_dir():
        return {}
    files = [f for f in p.glob("*.yaml") if f.stem not in BESIDE]
    return {f.stem: f for f in [*files, *_pack_modules(p)]}


def _pack_lexicons(p: Path) -> list[Path]:
    if not _packed(p):
        return []
    from prax import packs

    return packs.lexicon_files()


def _stamp(p: Path) -> tuple[Any, ...]:
    if p.is_dir():
        files = [
            *sorted(p.glob("*.yaml")),
            *_pack_modules(p),
            *_pack_sameness(p),
            *_pack_lexicons(p),
        ]
        return tuple((str(f), f.stat().st_mtime_ns) for f in files)
    return (p.name, p.stat().st_mtime_ns)


@functools.lru_cache(maxsize=4)
def _load(p: Path, stamp: tuple[Any, ...]) -> Ontology:
    if p.is_dir():
        return load_dir(p, _pack_modules(p))
    return parse(p.read_text(encoding="utf-8"))


def current() -> Ontology:
    """The ontology on disk; re-parsed only when a file changes."""
    p = path()
    return _load(p, _stamp(p))


@functools.lru_cache(maxsize=4)
def _load_lexicon(p: Path, stamp: tuple[Any, ...]) -> Lexicon:
    f = (p / f"{LEXICON}.yaml") if p.is_dir() else p.with_name(f"{LEXICON}.yaml")
    if not f.exists():
        return Lexicon()  # a host without one: the callers fall back to nothing
    return parse_lexicon(
        f.read_text(encoding="utf-8"),
        [x.read_text(encoding="utf-8") for x in _pack_lexicons(p)],
    )


def lexicon() -> Lexicon:
    """The words beside the types; re-parsed only when the file changes."""
    p = path()
    return _load_lexicon(p, _stamp(p))


def evidence_cues() -> evidence.Cues:
    """The lexicon's ``evidence`` section as ``prax.text.evidence`` takes
    it: what negates, which relations are topical, what a model's note
    says (AV, 2026-11-17), which relations' quotes must name their target
    (2026-11-26), which stand though the model was unsure when their quote
    names the target (2026-11-27)."""
    s = lexicon().section("evidence") or {}
    return evidence.Cues(
        negations=tuple(str(w) for w in s.get("negations") or ()),
        topical=frozenset(str(r) for r in s.get("topical") or ()),
        commentary=tuple(str(w) for w in s.get("commentary") or ()),
        named=frozenset(str(r) for r in s.get("named") or ()),
        sure_when_named=frozenset(str(r) for r in s.get("sure_when_named") or ()),
    )


def spellings() -> Spellings:
    """The lexicon's ``spelling`` section as ``prax.text.names`` takes it:
    British forms keyed as American ones, for resolution's variant tier
    (AV, 2026-11-17)."""
    s = lexicon().section("spelling") or {}
    endings = [(str(a), str(b)) for a, b in s.get("endings") or ()]
    endings.sort(key=lambda pair: -len(pair[0]))
    return Spellings(
        words={str(k): str(v) for k, v in (s.get("words") or {}).items()},
        endings=tuple(endings),
    )


@functools.lru_cache(maxsize=4)
def _load_sameness(p: Path, stamp: tuple[Any, ...]) -> Sameness:
    f = (p / f"{SAMENESS}.yaml") if p.is_dir() else p.with_name(f"{SAMENESS}.yaml")
    rule = parse_sameness(f.read_text(encoding="utf-8")) if f.exists() else Sameness()
    # a pack's module cases follow the general ones, pack by pack
    for extra in _pack_sameness(p):
        more = parse_sameness(extra.read_text(encoding="utf-8"))
        rule = replace(rule, modules=rule.modules + more.modules)
    return rule


def sameness() -> Sameness:
    """What "the same thing" means; re-parsed only when the file changes."""
    p = path()
    return _load_sameness(p, _stamp(p))


@functools.lru_cache(maxsize=8)
def _load_facet(p: Path, stamp: tuple[Any, ...], name: str) -> Facet:
    f = (p / f"{name}.yaml") if p.is_dir() else p.with_name(f"{name}.yaml")
    if not f.exists():
        return Facet()
    return parse_facet(f.read_text(encoding="utf-8"), name=name)


def genres() -> Facet:
    """What a document may be; re-parsed only when the file changes."""
    p = path()
    return _load_facet(p, _stamp(p), GENRES)


def subjects() -> Facet:
    """What a document may be about; re-parsed only when the file changes."""
    p = path()
    return _load_facet(p, _stamp(p), SUBJECTS)


def modules_of(etype: str) -> set[str]:
    """The modules a type belongs to: its own and its ancestors'."""
    onto = current()
    names = [etype, *onto.ancestors(etype)] if etype in onto.types else []
    return {onto.types[n].module for n in names if n in onto.types}
