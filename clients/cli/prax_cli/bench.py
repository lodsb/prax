"""``prax bench``: models measured on the steps they could serve
(``prax.bench``)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import out


def bench(a: Any) -> int:
    from prax.bench import run
    from prax.bench.suites import Options

    o = Options(seed=a.seed, sets=Path(a.sets))
    if a.sample:
        o.sample = a.sample
    if a.figures:
        o.figures = a.figures
    if a.schematics:
        o.schematics = a.schematics
    if a.questions:
        o.questions = a.questions
    if a.again:
        o.again = a.again
    if a.absent:
        o.absent = a.absent
    o.marker = a.marker
    o.confirm = a.confirm or ""
    if a.jobs:
        o.jobs = a.jobs
    if a.repeat:
        o.repeat = a.repeat
    if a.ask_set:
        o.ask_sets = tuple(a.ask_set)
    try:
        if a.mark:
            if not a.marker:
                out.fail("--mark needs --marker MODEL")
                return 2
            result = run.mark_kept(
                Path(a.mark), a.marker, allow_paid=a.allow_paid, say=out.say
            )
        elif a.compare:
            result = run.compare_kept([Path(f) for f in a.compare], a.against)
        elif not a.models:
            out.fail("name a model of prax.yaml, --mark FILE or --compare FILE...")
            return 2
        else:
            result = run.bench(
                a.models,
                suites=a.suite,
                against=a.against,
                options=o,
                allow_paid=a.allow_paid,
                say=out.say,
            )
    except ValueError as exc:
        out.fail(str(exc))
        return 2
    text = run.report(result)
    if a.compare and not a.out:
        out.say(text)  # nothing new to keep: the runs are kept already
        return 0
    where = run.save(result, text, Path(a.out) if a.out else None)
    out.say(text.split("\n## ")[0])
    out.say(f"kept in {where} (and .json beside it)")
    if result.get("unmarked"):
        left = run.unmarked_file(where)
        out.say(f"answers without a mark: prax bench --mark {left} --marker MODEL")
    return 0 if result["scores"] else 1
