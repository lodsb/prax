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

The report is one table, a row a suite and a column a model, the model the
step uses now first, each score with its 95% range and each other model with
a verdict (``better``, ``worse``, ``same`` or ``open``: ``prax.bench.stats``);
then each comparison, and what the answers that were not right came to. It
is printed and kept with the per-item results in ``bench/`` beside that
prax.yaml (``<stamp>.md`` and ``<stamp>.json``): document ids and scores,
never a title. ``--compare FILE...`` reads kept runs as one: parts of a
comparison run apart, or the same questions asked again. ``--confirm WHY``
asks the questions kept aside instead (``prax.bench.aside``). ``--suite
background`` stands for the nine jobs of ``prax.bench.background``.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from prax import config, models, store
from prax.bench import aside, background, card, facts, judging, stats
from prax.bench import suites as steps
from prax.bench.suites import Judged, Options, Pending, Score, Skipped

SUITES = {**steps.SUITES, **facts.SUITES, **background.SUITES}
# several suites by one name. ``background`` has to be asked for: its judge
# is most often the model the other suites compare with, and none marks itself
GROUPS = {"background": list(background.SUITES)}
ORDINARY = [name for name in SUITES if name not in background.SUITES]


def chosen(names: list[str] | None) -> list[str]:
    """The suites the names stand for, each once: ``ORDINARY`` for none."""
    if not names:
        return list(ORDINARY)
    unknown = [n for n in names if n not in SUITES and n not in GROUPS]
    if unknown:
        known = ", ".join([*SUITES, *GROUPS])
        raise ValueError(f"no suite {', '.join(unknown)}: {known}")
    return list(dict.fromkeys(s for n in names for s in GROUPS.get(n, [n])))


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
    o = aside.opened(options or Options())
    suites = chosen(suites)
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
    used = 0
    if o.confirm:
        used = aside.write_down(o, list(planned), suites)
        say(f"questions kept aside, use {used}: {o.confirm}")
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
        "used": used,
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
                        for n in range(max(1, o.repeat)):
                            scores.append(replace(run(con, spec, o), run=n))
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
    """The answers that wait for a mark or a judge, marked. Those of a marker
    that does not come up, goes away or fails its control leave
    ``scores`` and are returned, for ``save`` to keep: a run's answers cost
    hours."""
    waiting = [s for s in scores if s.waiting]
    if not waiting or not marker:
        return []
    say(f"{marker}: marks {sum(s.waiting for s in waiting)} answers")
    why: dict[str, str] = {}
    try:
        with card.hold(marker, allow_paid=allow_paid, say=say) as spec:
            facts.mark([s for s in waiting if s.pending], spec)
            why = judging.judge([s for s in waiting if s.judged], spec)
            gone = ""
    except (card.CardError, models.ServerNotReady) as exc:
        say(f"{marker}: {exc}")
        gone = str(exc)
    left = [s for s in waiting if s.waiting]
    for s in left:
        # by identity: two empty scores of a repeated suite are equal
        del scores[next(i for i, x in enumerate(scores) if x is s)]
        reason = why.get(s.suite, gone)
        skipped[f"{s.suite} of {s.model}"] = f"not marked: {reason}"
    return left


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


def compare_kept(paths: list[Path], against: str = "current") -> dict[str, Any]:
    """Kept runs as one result: what several runs asked, a suite's parts
    together and an item asked more than once counted once (``stats``)."""
    kept = [json.loads(p.read_text(encoding="utf-8")) for p in paths]
    if not kept:
        raise ValueError("name the .json files of the runs to compare")
    scores: list[Score] = []
    for one in kept:
        sets = ",".join(one["options"]["ask_sets"])
        for row in one["scores"]:
            s = Score(**row)
            for item in s.items if s.suite == "ask" else ():
                item.setdefault("set", sets)  # a run before 2026-12-28
            scores.append(s)
    # a reference drawn with another seed is another sample
    seeds = {one["options"]["seed"] for one in kept}
    if len(seeds) > 1:
        raise ValueError(f"these runs drew with different seeds: {sorted(seeds)}")
    if len({bool(one["options"].get("confirm")) for one in kept}) > 1:
        raise ValueError("some of these runs asked the questions kept aside: apart")
    suites = [n for n in SUITES if any(s.suite == n for s in scores)]
    return {
        "at": store.now(),
        "store": ", ".join(dict.fromkeys(one["store"] for one in kept)),
        "candidates": list(dict.fromkeys(s.model for s in scores)),
        "against": against,
        "baselines": baselines(suites, against),
        "options": kept[0]["options"],
        "used": max(one.get("used", 0) for one in kept),
        "scores": scores,
        "skipped": {},
        "from": [p.name for p in paths],
    }


def _percent(low: float, high: float) -> str:
    return f"{100 * low:.0f} to {100 * high:.0f}%"


def _points(share: float) -> str:
    return f"{100 * share:+.1f}"


def report(result: dict[str, Any]) -> str:
    """The run as Markdown: the table, the comparisons, what the other
    answers came to, then each run's own figures."""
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
        *(
            [f"On questions kept aside, use {result['used']}: {o['confirm']}", ""]
            if o.get("confirm")
            else []
        ),
        "| suite | " + " | ".join(names) + " |",
        "|---|" + "---|" * len(names),
    ]
    tallies = stats.tally(scores)
    compared = _compared(result, tallies)
    for suite, got in by_suite.items():
        cells = []
        for model in names:
            mine = next((x for x in got if x.model == model), None)
            t = next((t for t in tallies if (t.suite, t.model) == (suite, model)), None)
            if mine is None:
                cells.append("")
            elif t is None:  # graded by a person
                cells.append(f"{mine.value:g} of {mine.out_of:g}")
            else:
                cell = f"{t.value:.4g} of {t.total:g} ({_percent(*stats.spread(t))})"
                c = next((c for c in compared if (c.suite, c.other) == (suite, model)),
                         None)  # fmt: skip
                cells.append(f"{cell} {c.verdict}" if c else cell)
        lines.append(f"| {suite}: {got[0].primary} | " + " | ".join(cells) + " |")
    lines += _comparisons(compared) + _kinds(tallies)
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


def _compared(
    result: dict[str, Any], tallies: list[stats.Tally]
) -> list[stats.Compared]:
    """Every model against its suite's baseline, corrected together."""
    out = []
    for t in tallies:
        name = result["baselines"].get(t.suite)
        base = next((b for b in tallies if (b.suite, b.model) == (t.suite, name)), None)
        if base is not None and base is not t:
            out.append(stats.compare(base, t))
    return stats.corrected(out)


def _comparisons(compared: list[stats.Compared]) -> list[str]:
    if not compared:
        return []
    lines = [
        "",
        (
            "In points of a hundred, on the items both were asked. The chance is"
            " that of so large a difference between equal models: alone, and"
            f" corrected for the {len(compared)} comparisons here. `open`: too"
            " few items to say; the last column is how many would show"
            f" {100 * stats.CLOSE:.0f} points."
        ),
        "",
        (
            "| suite | model | against | n | difference | 95% range"
            " | alone | corrected | | items |"
        ),
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for c in compared:
        lines.append(
            f"| {c.suite} | {c.other} | {c.base} | {c.n} | {_points(c.difference)}"
            f" | {_points(c.low)} to {_points(c.high)} | {c.p:.3f} | {c.corrected:.3f}"
            f" | {c.verdict} | {c.needed if c.verdict == 'open' else ''} |"
        )
    return lines


def _kinds(tallies: list[stats.Tally]) -> list[str]:
    """What the answers came to, and an answer's seconds: the middle one
    and the one in ten that takes longest."""
    if not tallies:
        return []
    lines = [
        "",
        "| suite | model | answers | "
        + " | ".join(stats.KINDS)
        + " | s | slowest 10% |",
        "|---|---|---|" + "---|" * (len(stats.KINDS) + 2),
    ]
    for t in tallies:
        total = t.kinds.total()
        shares = " | ".join(f"{100 * t.kinds[k] / total:.0f}%" for k in stats.KINDS)
        took = sorted(t.seconds)
        times = (
            f"{took[len(took) // 2]:.1f} | {took[int(len(took) * 0.9)]:.1f}"
            if took else " | "
        )  # fmt: skip
        lines.append(f"| {t.suite} | {t.model} | {total} | {shares} | {times} |")
    return lines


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
    s = Score(**{**row, "pending": [], "judged": []})
    items = {i["q"]: i for i in s.items if "q" in i}
    s.judged = [
        Judged(items[a["item"]["q"]], a["parts"]) for a in row.get("judged") or []
    ]
    s.pending = [
        Pending(**{**p, "item": items[p["item"]["q"]]}) for p in row["pending"]
    ]
    return s


def _kept(s: Score) -> dict[str, Any]:
    kept = asdict(s)
    for text in ("pending", "judged", "controls"):  # the library's
        kept.pop(text)
    return kept
