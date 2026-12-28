"""Questions kept aside. A model, a prompt or a number of steps chosen on a
question set is measured too well on the same set afterwards, so the final
word comes from questions no choice was made on.

They are the folder ``aside`` in the folder of the sets (``Options.sets``),
with set files of the same names, and ``aside.yaml``: ``dates`` and
``titles`` list the documents those suites ask there. An ordinary run never
opens it, and draws none of its documents (``left_out``). ``prax bench
--confirm WHY`` opens it: every use is a line of ``uses.jsonl`` there,
written before the first question, and the report says how many there were.
Each look that is followed by a change makes the set worth less.
``scripts/make_facts.py aside`` draws the documents.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from prax import store

if TYPE_CHECKING:
    from prax.bench.suites import Options

FOLDER, LIST, USES = "aside", "aside.yaml", "uses.jsonl"


def _yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def listed(sets: Path, suite: str) -> list[int]:
    """The documents the folder ``sets`` keeps aside for a suite."""
    name = "documents" if suite == "extract" else suite
    rows = _yaml(sets / ("extract.yaml" if suite == "extract" else LIST)).get(name)
    return [int(i) for i in rows or []]


def left_out(sets: Path, suite: str) -> set[int]:
    """What an ordinary run over ``sets`` may not draw for a suite."""
    return set(listed(sets / FOLDER, suite))


def uses(sets: Path) -> list[dict[str, Any]]:
    path = sets / USES
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def opened(o: Options) -> Options:
    """The options of the run: with ``confirm``, over the folder kept aside
    and every question set in it. Without, that folder is refused."""
    if not o.confirm:
        if (o.sets / LIST).is_file():
            raise ValueError(
                f"{o.sets} is kept aside to confirm a choice, used"
                f" {len(uses(o.sets))} times: say what for with --confirm WHY"
            )
        return o
    sets = o.sets if (o.sets / LIST).is_file() else o.sets / FOLDER
    if not (sets / LIST).is_file():
        raise ValueError(
            f"no {sets / LIST}: scripts/make_facts.py aside makes the folder"
        )
    found = tuple(sorted(p.name for p in sets.glob("questions-*.yaml")))
    return replace(o, sets=sets, ask_sets=found)


def write_down(o: Options, models: list[str], suites: list[str]) -> int:
    """This use, as a line of ``uses.jsonl``; how many there are with it."""
    line = {"at": store.now(), "why": o.confirm, "models": models, "suites": suites}
    with (o.sets / USES).open("a", encoding="utf-8") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")
    return len(uses(o.sets))


def make(
    con: sqlite3.Connection,
    sets: Path,
    *,
    documents: int,
    extracted: int,
    seen: int,
    seed: int = 3,
) -> Path:
    """The folder with its documents: for dates and titles ``documents``
    each and for extraction ``extracted``, those the seed draws after the
    first ``seen`` (the ones ordinary runs asked so far)."""
    from prax.bench import suites

    where = sets / FOLDER
    if where.exists():
        raise ValueError(f"{where} is there already: move it away first")
    recorded = [int(r["id"]) for r in store.recorded_documents(con)]
    end = seen + documents
    chosen = {
        "dates": sorted(suites.drawn(recorded, end, seed)[seen:]),
        "titles": sorted(suites.drawn(recorded, end, seed + 1)[seen:]),
    }
    conf = _yaml(sets / "extract.yaml")
    reference = str(conf.get("reference") or "")
    used = {int(i) for i in conf.get("documents") or []}
    read: list[int] = []
    if reference:
        rows = store.documents_read_by(con, reference)
        order = suites.drawn(rows, len(rows), seed)[0 if used else seen :]
        read = sorted([i for i in order if i not in used][:extracted])
    where.mkdir(parents=True)
    head = "# kept aside to confirm a choice (prax.bench.aside): opened by --confirm\n"
    (where / LIST).write_text(head + yaml.safe_dump(chosen), encoding="utf-8")
    if read:
        body = yaml.safe_dump({"reference": reference, "documents": read})
        (where / "extract.yaml").write_text(head + body, encoding="utf-8")
    return where
