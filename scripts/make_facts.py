#!/usr/bin/env python3
"""Make ``facts.yaml``, the question set of ``prax bench``'s suites ``reads``,
``quote`` and ``again`` (``prax.bench.making``).

From a library's own documents, on a copy of its store (the set holds its
text: keep it on the host):

    PRAX_DATA_DIR=~/prax-copy PRAX_CONFIG=~/prax-data/prax.yaml \\
        python scripts/make_facts.py library tests/eval/facts.yaml \\
        --writer server-a --sifter server-b --questions 300

From the public GraphRAG-Bench (MIT, github.com/GraphRAG-Bench): put its
``medical.json`` and ``medical_questions.json`` (or ``novel*.json``) in a folder and
give an empty directory for the store:

    PRAX_DATA_DIR=~/bench-medical \\
        python scripts/make_facts.py graphrag ~/bench-medical/sets/facts.yaml \\
        --files ~/graphrag-bench --part medical
    PRAX_DATA_DIR=~/bench-medical prax bench server-a --against none \\
        --sets ~/bench-medical/sets --suite reads quote --marker server-b
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from prax import config, store
from prax.bench import card, making


def main() -> int:
    p = argparse.ArgumentParser(description="make the facts.yaml of prax bench")
    sub = p.add_subparsers(dest="what", required=True)
    s = sub.add_parser("library", help="questions from this library's documents")
    s.add_argument("out", type=Path)
    s.add_argument("--writer", required=True, help="the model that writes them")
    s.add_argument("--sifter", required=True, help="another, that checks them")
    s.add_argument("--questions", type=int, default=300)
    s.add_argument("--lang", default="en", help="of the documents (en)")
    s.add_argument("--seed", type=int, default=3)
    s.add_argument("--allow-paid", action="store_true")
    s = sub.add_parser("graphrag", help="a store and a set from GraphRAG-Bench")
    s.add_argument("out", type=Path)
    s.add_argument("--files", type=Path, required=True, help="where its files are")
    s.add_argument("--part", choices=("medical", "novel"), default="medical")
    a = p.parse_args()
    if a.out.exists():
        p.error(f"{a.out} is there already: move it away first")
    if config.data_dir().resolve() == card.host_dir().resolve() and a.what == "library":
        p.error("this is the live store: give a copy (PRAX_DATA_DIR=<copy>)")
    con = store.connect()
    store.init_db(con)
    try:
        if a.what == "library":
            made = making.write(
                con, a.writer, a.sifter, a.questions, lang=a.lang, seed=a.seed,
                allow_paid=a.allow_paid,
            )  # fmt: skip
            making.save(a.out, made, f"written by {a.writer}, sifted by {a.sifter}")
        else:
            made = making.graphrag(con, a.files, a.part)
            making.save(a.out, made, f"GraphRAG-Bench, {a.part}")
    except (ValueError, card.CardError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"{len(made)} questions in {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
