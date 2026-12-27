"""``prax bench``: models measured on the steps they could serve, beside the
model each step uses now, on a copy of the store.

    PRAX_DATA_DIR=~/prax-copy prax bench server-q4
    PRAX_DATA_DIR=~/prax-copy prax bench server-q4 --suite dates titles
    PRAX_DATA_DIR=~/prax-copy prax bench server-q4 strata-flash --against none

The models are run one after the other, every suite of one model while its
role holds the card (``prax.bench.card``), so a run swaps once a model. The
store is a copy (``PRAX_DATA_DIR``): an ask records its query, and the live
store is no place for a measurement to write; the bench refuses the
supervisor's own data directory. The models and their roles are those of
the prax.yaml in force (``PRAX_CONFIG``, the live one by default).

The report is one table, a row a suite and a column a model, with the
model the step uses now first and a verdict beside each other model:
``better`` or ``worse`` by more than ``CLOSE`` of the items (at least two),
else ``close``. It is printed and kept with the per-item results in
``bench/`` beside that prax.yaml (``<stamp>.md`` and ``<stamp>.json``):
document ids and scores, never a title.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from prax import config, models, store
from prax.bench import card, facts
from prax.bench import suites as steps
from prax.bench.suites import Options, Pending, Score, Skipped

SUITES = {**steps.SUITES, **facts.SUITES}

CLOSE = 0.05  # a difference of fewer items than this share is noise


def verdict(current: Score | None, other: Score) -> str:
    """How ``other`` compares with the step's model on the suite's score."""
    if current is None or current.n == 0 or other.n == 0:
        return ""
    margin = max(2.0, CLOSE * max(current.out_of, other.out_of))
    diff = other.value - current.value
    if diff > margin:
        return "better"
    if diff < -margin:
        return "worse"
    return "close"


def baselines(suites: list[str], against: str) -> dict[str, str | None]:
    """Suite -> the model the others are compared with: the step's model
    now (``against: current``), one named model, or none."""
    out: dict[str, str | None] = {}
    for name in suites:
        if against == "current":
            spec = models.resolve(SUITES[name][1])
            out[name] = spec.name if spec is not None else None
        else:
            out[name] = None if against == "none" else against
    return out


def plan(
    candidates: list[str], suites: list[str], against: str
) -> dict[str, list[str]]:
    """Model -> the suites it runs, in the order the models run: each
    suite's baseline (``baselines``) first, then the candidates."""
    out: dict[str, list[str]] = {}
    for name, base in baselines(suites, against).items():
        for model in ([base] if base else []) + candidates:
            if name not in out.setdefault(model, []):
                out[model].append(name)
    return out


def bench(
    candidates: list[str],
    *,
    suites: list[str] | None = None,
    against: str = "current",
    options: Options | None = None,
    allow_paid: bool = False,
    say: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Run the plan; the results by suite and model, and what was skipped."""
    o = options or Options()
    suites = suites or list(SUITES)
    unknown = [s for s in suites if s not in SUITES]
    if unknown:
        raise ValueError(f"no suite {', '.join(unknown)}: {', '.join(SUITES)}")
    here = config.data_dir().resolve()
    if here == card.host_dir().resolve():
        raise ValueError(
            f"{here} is the live store: measure on a copy (PRAX_DATA_DIR=<copy>)"
        )
    planned = plan(candidates, suites, against)
    if o.marker:
        _marker_stands_apart(o.marker, list(planned))
    con = store.connect()
    store.init_db(con)
    # no suite shows a model a personal document, whatever its search finds
    held = store.VIEWER.set(store.Viewer("bench"))
    try:
        scores, skipped = _run(con, planned, o, allow_paid, say)
    finally:
        store.VIEWER.reset(held)
    unmarked = _mark(scores, skipped, o.marker, allow_paid, say)
    return {
        "at": store.now(),
        "store": str(here),
        "candidates": candidates,
        "against": against,
        "baselines": baselines(suites, against),
        "options": {**asdict(o), "sets": str(o.sets)},
        "scores": scores,
        "skipped": skipped,
        "unmarked": unmarked,
    }


def _marker_stands_apart(marker: str, measured: list[str]) -> None:
    """A model does not mark its own answers, under another name either."""
    spec = models.spec(marker)
    if spec is None:
        raise ValueError(f"no model {marker!r} in prax.yaml to mark the answers")
    for name in measured:
        other = models.spec(name)
        same = other is not None and other.model and other.model == spec.model
        if name == marker or same:
            raise ValueError(
                f"{marker} is measured in this run ({name}) and cannot mark it:"
                " name another --marker"
            )


def _run(
    con: sqlite3.Connection,
    planned: dict[str, list[str]],
    o: Options,
    allow_paid: bool,
    say: Callable[[str], None],
) -> tuple[list[Score], dict[str, str]]:
    """Each model's suites while it holds the card."""
    scores: list[Score] = []
    skipped: dict[str, str] = {}
    for model, names in planned.items():
        try:
            with card.hold(model, allow_paid=allow_paid, say=say) as spec:
                for name in names:
                    if name in skipped:
                        continue
                    run = SUITES[name][0]
                    say(f"{model}: {name}")
                    try:
                        scores.append(run(con, spec, o))
                    except Skipped as why:
                        skipped[name] = str(why)
                        say(f"{name}: skipped, {why}")
        except card.CardError as exc:
            skipped[f"{model}"] = str(exc)
            say(f"{model}: {exc}")
    return scores, skipped


def _mark(
    scores: list[Score],
    skipped: dict[str, str],
    marker: str | None,
    allow_paid: bool,
    say: Callable[[str], None],
) -> list[Score]:
    """The answers that wait for a mark, marked. Those of a marker that
    does not come up or goes away leave ``scores`` and are returned, for
    ``save`` to keep: a run's answers cost hours."""
    waiting = [s for s in scores if s.pending]
    if not waiting or not marker:
        return []
    say(f"{marker}: marks {sum(len(s.pending) for s in waiting)} answers")
    try:
        with card.hold(marker, allow_paid=allow_paid, say=say) as spec:
            facts.mark(waiting, spec)
    except (card.CardError, models.ServerNotReady) as exc:
        say(f"{marker}: {exc}")
        left = [s for s in waiting if s.pending]
        for s in left:
            scores.remove(s)
            skipped[f"{s.suite} of {s.model}"] = f"not marked: {exc}"
        return left
    return []


def mark_kept(
    path: Path,
    marker: str,
    *,
    allow_paid: bool = False,
    say: Callable[[str], None] = print,
) -> dict[str, Any]:
    """The run whose unmarked answers ``path`` keeps (``save``), marked now:
    a result as ``bench`` gives one."""
    result: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    scores = [_read(row) for row in result["unmarked"]]
    _marker_stands_apart(marker, [s.model for s in scores])
    for s in scores:
        s.note = f"by {marker}"
    result["options"]["marker"] = marker
    result["skipped"] = {}
    result["scores"] = scores
    result["unmarked"] = _mark(scores, result["skipped"], marker, allow_paid, say)
    return result


def report(result: dict[str, Any]) -> str:
    """The run as Markdown: the table, then each suite's figures per model."""
    scores: list[Score] = result["scores"]
    by_suite: dict[str, list[Score]] = {}
    for s in scores:
        by_suite.setdefault(s.suite, []).append(s)
    names = list(dict.fromkeys(s.model for s in scores))
    o = result["options"]
    lines = [
        f"# prax bench {result['at']}",
        "",
        (
            f"{', '.join(result['candidates'])} against {result['against']};"
            f" seed {o['seed']}, store {result['store']}"
        ),
        "",
        "| suite | " + " | ".join(names) + " |",
        "|---|" + "---|" * len(names),
    ]
    for suite, got in by_suite.items():
        base = result["baselines"].get(suite)
        current = next((x for x in got if x.model == base), None)
        cells = []
        for model in names:
            mine = next((x for x in got if x.model == model), None)
            if mine is None:
                cells.append("")
                continue
            cell = f"{mine.value:g} of {mine.out_of:g}"
            if mine is not current:
                v = verdict(current, mine)
                cell += f" ({v})" if v else ""
            cells.append(cell)
        lines.append(f"| {suite}: {got[0].primary} | " + " | ".join(cells) + " |")
    lines += ["", "| suite | model | n | seconds | off format | figures |"]
    lines.append("|---|---|---|---|---|---|")
    for s in scores:
        figures = ", ".join(f"{k} {v:g}" for k, v in s.metrics.items())
        lines.append(
            f"| {s.suite} | {s.model} | {s.n} | {s.seconds:.0f} | {s.off_format}"
            f" | {figures}{'; ' + s.note if s.note else ''} |"
        )
    for what, why in result["skipped"].items():
        lines.append(f"\nskipped {what}: {why}")
    for suite in ("vision", "schematics"):
        lines += _readings(suite, [s for s in scores if s.suite == suite])
    return "\n".join(lines) + "\n"


def _readings(suite: str, readings: list[Score]) -> list[str]:
    """A figure suite's readings side by side, for a person to grade."""
    lines: list[str] = []
    if readings:
        lines += ["", f"## {suite}: the figures, for a person to grade", ""]
        figs = list(
            dict.fromkeys((i["doc"], i["figure"]) for s in readings for i in s.items)
        )
        for doc, ref in figs:
            lines += [f"### doc {doc}, figure {ref[:12]}", ""]
            for s in readings:
                item = next(
                    (i for i in s.items if (i["doc"], i["figure"]) == (doc, ref)), {}
                )
                body = item.get("reading") or item.get("error") or "(not read)"
                lines += [f"**{s.model}**", "", body.strip(), ""]
    return lines


def save(result: dict[str, Any], text: str, out: Path | None = None) -> Path:
    """The report and the per-item results, in ``bench/`` beside prax.yaml."""
    where = out or card.host_dir() / "bench"
    where.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d-%H%M%S")
    (where / f"{stamp}.md").write_text(text, encoding="utf-8")
    data = {**result, "scores": [_kept(s) for s in result["scores"]]}
    unmarked = data.pop("unmarked", None)
    if unmarked:
        # with the answers: the library's text, on this host only
        whole = {**data, "scores": [], "unmarked": [asdict(s) for s in unmarked]}
        unmarked_file(where / f"{stamp}.md").write_text(
            json.dumps(whole, ensure_ascii=False), encoding="utf-8"
        )
    (where / f"{stamp}.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    return where / f"{stamp}.md"


def unmarked_file(report: Path) -> Path:
    """Where ``save`` keeps the answers of a run nobody marked."""
    return report.with_name(f"{report.stem}-unmarked.json")


def _read(row: dict[str, Any]) -> Score:
    """A score as ``save`` wrote it, its waiting answers on its items again."""
    s = Score(**{**row, "pending": []})
    items = {i["q"]: i for i in s.items}
    s.pending = [
        Pending(**{**p, "item": items[p["item"]["q"]]}) for p in row["pending"]
    ]
    return s


def _kept(s: Score) -> dict[str, Any]:
    kept = asdict(s)
    kept.pop("pending")  # the library's text
    return kept
