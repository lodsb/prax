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
    if a.ask_set:
        o.ask_sets = tuple(a.ask_set)
    try:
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
    where = run.save(result, text, Path(a.out) if a.out else None)
    out.say(text.split("\n## ")[0])
    out.say(f"kept in {where} (and .json beside it)")
    return 0 if result["scores"] else 1
