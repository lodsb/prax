"""Entity resolution and edge invalidation: normalization, the two tiers,
merges as canonical pointers, traversal over canonical ids."""

from __future__ import annotations

import sqlite3

import pytest

from prax import store
from prax.errors import NotFound
from prax.graph import resolution
from prax.ml import embeddings

E = store.Edge


@pytest.fixture(autouse=True)
def hash_embedder(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PRAX_EMBED", "hash")
    embeddings._build.cache_clear()
    yield
    embeddings._build.cache_clear()


def test_normalize_and_initials() -> None:
    n = resolution.normalize
    assert n("Julius O. Smith III") == n("julius o smith") == "julius o smith"
    assert n("Fettweis, Alfred", plural=False) == "fettweis alfred"
    assert n("Wave Digital Filters") == n("wave digital filter")
    assert n("Févotte") == "fevotte"
    # the Arabic script's letter forms and article, Turkish dotless i
    assert n("الموسيقى العربية") == n("موسيقي عربيه") == "موسيقي عربيه"
    assert n("أحمد", plural=False) == n("احمد", plural=False)
    assert n("الله", plural=False) == "الله"  # too short to be an article
    assert n("Karcığar") == n("Karcigar") == "karcigar"
    assert n("El Paso") == "el paso"  # a Latin "el" is kept
    assert n("گرد") != n("کرد")  # gaf and kaf are two sounds
    assert resolution.initials_form("J. O. Smith") == ("j", "o", "smith")
    assert resolution.initials_form("Julius O. Smith") == ("j", "o", "smith")
    assert resolution.initials_form("Smith") is None
    assert resolution._is_initials_only("J. O. Smith")
    assert not resolution._is_initials_only("Julius O. Smith")


def _graph(con: sqlite3.Connection) -> None:
    store.link(con, E("Paper A", "paper", "authored_by", "Julius O. Smith", "author"))
    store.link(con, E("Paper B", "paper", "authored_by", "J. O. Smith", "author"))
    store.link(
        con, E("Paper C", "paper", "authored_by", "julius o smith iii", "author")
    )
    store.link(con, E("Paper D", "paper", "authored_by", "Jane Doe", "author"))
    store.link(con, E("Paper A", "paper", "about", "wave digital filters", "concept"))
    store.link(con, E("Paper B", "paper", "about", "Wave Digital Filter", "concept"))
    store.link(con, E("Paper D", "paper", "about", "reverberation", "concept"))


def test_sure_tier_merges_and_traverse_follows(con: sqlite3.Connection) -> None:
    _graph(con)
    plan = resolution.plan(con, likely=False)
    pairs = {(c.drop_name, c.keep_name) for c in plan.sure}
    # normalized equality: the two wave-digital-filter spellings, the iii author
    assert ("Wave Digital Filter", "wave digital filters") in pairs or (
        "wave digital filters",
        "Wave Digital Filter",
    ) in pairs
    assert ("julius o smith iii", "Julius O. Smith") in pairs
    # initials form: J. O. Smith is an abbreviation of Julius O. Smith
    assert ("J. O. Smith", "Julius O. Smith") in pairs
    assert not any("Jane" in a or "Jane" in b for a, b in pairs)
    assert plan.likely == []
    report = resolution.apply(con, plan)
    assert report.merged_sure == 3
    # traversal from any alias sees the merged node's edges under one name
    for name in ("Julius O. Smith", "J. O. Smith", "julius o smith iii"):
        edges = store.traverse(con, name, hops=1)
        papers = {e["src"] for e in edges if e["rel"] == "authored_by"}
        assert papers == {"Paper A", "Paper B", "Paper C"}
        assert {e["dst"] for e in edges if e["rel"] == "authored_by"} == {
            "Julius O. Smith"
        }
    # the concept merge: both papers reach the survivor
    wdf = store.traverse(con, "Wave Digital Filter", hops=1)
    assert {e["src"] for e in wdf} == {"Paper A", "Paper B"}
    # lookups hide merged aliases; the raw edges keep their alias ids
    assert [e["name"] for e in store.find_entities(con, "smith")] == ["Julius O. Smith"]
    assert con.execute("SELECT count(*) FROM edges").fetchone()[0] == 7
    # idempotent
    assert resolution.plan(con, likely=False).sure == []


def test_two_arabic_spellings_of_a_name_are_one(con: sqlite3.Connection) -> None:
    store.link(con, E("Paper A", "paper", "authored_by", "مصطفى", "author"))
    store.link(con, E("Paper B", "paper", "authored_by", "مصطفي", "author"))
    store.link(con, E("Paper A", "paper", "about", "المقامات", "concept"))
    store.link(con, E("Paper B", "paper", "about", "مقامات", "concept"))
    plan = resolution.plan(con, likely=False)
    assert {frozenset((c.keep_name, c.drop_name)) for c in plan.sure} == {
        frozenset(("مصطفى", "مصطفي")),
        frozenset(("المقامات", "مقامات")),
    }


def test_merge_rules(con: sqlite3.Connection) -> None:
    _graph(con)
    a = con.execute("SELECT id FROM entities WHERE name = 'Paper A'").fetchone()[0]
    smith = con.execute(
        "SELECT id FROM entities WHERE name = 'Julius O. Smith'"
    ).fetchone()[0]
    jos = con.execute("SELECT id FROM entities WHERE name = 'J. O. Smith'").fetchone()[
        0
    ]
    with pytest.raises(ValueError, match="different types"):
        store.merge_entities(con, a, smith)
    with pytest.raises(ValueError, match="itself"):
        store.merge_entities(con, smith, smith)
    store.merge_entities(con, jos, smith)
    with pytest.raises(ValueError, match="cycle"):
        store.merge_entities(con, smith, jos)
    # chains flatten: merging X into an alias lands on the survivor
    iii = con.execute(
        "SELECT id FROM entities WHERE name = 'julius o smith iii'"
    ).fetchone()[0]
    store.merge_entities(con, iii, jos)
    assert store.canonical_entity(con, iii) == smith
    with pytest.raises(NotFound):
        store.merge_entities(con, 999, smith)


def test_one_answer_to_which_entity(con: sqlite3.Connection) -> None:
    """The canonical id, the alias group and the name lookup have one owner
    each: any row of a group answers with the same survivor and the same
    group, a read follows a folded name to it, and link keeps writing to
    the row it names."""
    _graph(con)
    ids = {
        str(r[0]): int(r[1])
        for r in con.execute("SELECT name, id FROM entities WHERE type = 'author'")
    }
    smith, jos, iii = (
        ids["Julius O. Smith"],
        ids["J. O. Smith"],
        ids["julius o smith iii"],
    )
    store.merge_entities(con, jos, smith)
    store.merge_entities(con, iii, smith)
    group = sorted([smith, jos, iii])
    for row in group:
        assert store.alias_group(con, row) == (smith, group)
    assert store.with_aliases(con, [smith]) == set(group)
    assert store.with_aliases(con, [jos]) == {jos}  # a fold holds nothing
    with pytest.raises(store.NotFound):
        store.alias_group(con, 999)
    # a read follows the folded name to its survivor ...
    assert store.entity_answering(con, "J. O. Smith", "author") == smith
    assert store.entity_answering(con, "J. O. Smith", "concept") is None
    # ... and a link written under it lands on the row it names
    store.link(con, E("Paper E", "paper", "authored_by", "J. O. Smith", "author"))
    assert (
        con.execute(
            "SELECT count(*) FROM edges e JOIN entities d ON d.id = e.dst"
            " WHERE d.id = ? AND e.valid_to IS NULL",
            (jos,),
        ).fetchone()[0]
        == 2
    )
    # a label only one unmerged entity carries answers for it
    store.add_label(con, smith, "Smith, Julius")
    assert store.entity_answering(con, "smith, julius", "author") == smith


def test_concept_method_twins_merge_into_the_method(con: sqlite3.Connection) -> None:
    store.link(con, E("P", "paper", "about", "empirical mode decomposition", "concept"))
    store.link(con, E("Q", "paper", "uses", "Empirical Mode Decomposition", "method"))
    store.link(con, E("Q", "paper", "about", "timbre", "concept"))
    plan = resolution.plan(con, likely=False)
    assert plan.sure == []
    assert [(c.drop_name, c.keep_name) for c in plan.twins] == [
        ("empirical mode decomposition", "Empirical Mode Decomposition")
    ]
    with pytest.raises(ValueError, match="different types"):
        store.merge_entities(con, plan.twins[0].drop, plan.twins[0].keep)
    assert resolution.apply(con, plan).merged_twins == 0  # only when asked
    report = resolution.apply(con, plan, twins=True)
    assert report.merged_twins == 1
    edges = store.traverse(con, "Empirical Mode Decomposition", hops=1)
    assert {(e["src"], e["rel"]) for e in edges} == {("P", "about"), ("Q", "uses")}
    assert [e["name"] for e in store.find_entities(con, "mode decomposition")] == [
        "Empirical Mode Decomposition"
    ]
    assert resolution.plan(con, likely=False).twins == []


def _likely_computed(con: sqlite3.Connection, etype: str, threshold: float) -> int:
    """What a worker's resolve step does for one type, without the door:
    embed the names, find the close pairs, leave them in the store."""
    emb = embeddings.current()
    assert emb is not None
    pairs = resolution.likely_pairs(
        store.entity_names(con, etype), emb, threshold=threshold
    )
    return store.replace_entity_candidates(con, etype, pairs, producer="test")


def test_likely_tier_needs_an_adjudicator(con: sqlite3.Connection) -> None:
    store.link(con, E("P", "paper", "about", "granular synthesis", "concept"))
    store.link(con, E("Q", "paper", "about", "granular synthesis method", "concept"))
    store.link(con, E("R", "paper", "about", "room acoustics", "concept"))
    # nothing likely until a worker has computed the pairs
    assert resolution.plan(con).likely == []
    # the hash embedder scores shared words; 0.8 stands in for bge's 0.92
    assert _likely_computed(con, "concept", 0.8) >= 1
    plan = resolution.plan(con)
    assert plan.sure == []
    assert [c.drop_name for c in plan.likely] and all(
        c.type == "concept" for c in plan.likely
    )
    assert resolution.apply(con, plan).declined == len(plan.likely)  # default: no
    accept_all = resolution.StubAdjudicator(threshold=0.0)
    report = resolution.apply(con, plan, adjudicator=accept_all)
    assert report.merged_likely >= 1
    # merged: the pair is moot and leaves the plan without being recomputed
    assert resolution.plan(con).likely == []


def test_a_decline_is_recorded_and_survives_the_next_computation(
    con: sqlite3.Connection,
) -> None:
    """The adjudicator's no cost money: the pair is marked decided, leaves
    the plan, and the next week's computation of its type keeps the
    mark instead of asking again. The default adjudicator's no is only
    'nobody asked' and marks nothing."""
    store.link(con, E("P", "paper", "about", "spatial audio", "concept"))
    store.link(con, E("Q", "paper", "about", "spatial audio coding", "concept"))
    store.link(con, E("R", "paper", "about", "musical sound synthesis", "concept"))
    store.link(con, E("S", "paper", "about", "musical sound", "concept"))
    assert _likely_computed(con, "concept", 0.7) >= 2
    plan = resolution.plan(con)
    assert len(plan.likely) >= 2
    resolution.apply(con, plan)  # nobody asked: nothing recorded
    assert len(resolution.plan(con).likely) == len(plan.likely)

    class Judge:  # says yes to the plural, no to the coding
        name = "judge"

        def decide(self, cands):
            return ["musical" in c.keep_name for c in cands]

    report = resolution.apply(con, plan, adjudicator=Judge())
    assert report.merged_likely == 1 and report.declined >= 1
    assert resolution.plan(con).likely == []  # decided either way
    decided = con.execute(
        "SELECT decided, decided_by FROM entity_candidates WHERE decided IS NOT NULL"
    ).fetchall()
    assert decided and all(r["decided_by"] == "judge" for r in decided)
    # the type computed again: the decided pair keeps its mark
    assert _likely_computed(con, "concept", 0.7) >= 1
    assert resolution.plan(con).likely == []
    assert con.execute(
        "SELECT count(*) FROM entity_candidates WHERE decided = 'different'"
    ).fetchone()[0] == len(decided)


def test_an_answer_lands_on_the_pair_it_names() -> None:
    """The adjudicator answered forty pairs as a list by position, padded
    short lists with False, and so could put an answer on the wrong pair
    (docs/eval/confidence-2026-09-28.md). An answer now names its pair;
    one missing, out of range or contradicted is no answer."""
    import json

    text = json.dumps(
        {
            "answers": [
                {"pair": 3, "same": True},
                {"pair": 1, "same": False},
                {"pair": 4, "same": True},
                {"pair": 4, "same": False},
                {"pair": 9, "same": True},
            ]
        }
    )
    assert resolution.answers_by_number(text, 5) == [False, None, True, None, None]


def test_no_answer_is_neither_a_merge_nor_a_decline(
    con: sqlite3.Connection,
) -> None:
    store.link(con, E("P", "paper", "about", "spatial audio", "concept"))
    store.link(con, E("Q", "paper", "about", "spatial audio coding", "concept"))
    assert _likely_computed(con, "concept", 0.7) >= 1
    plan = resolution.plan(con)

    class Silent:
        name = "silent"

        def decide(self, cands):
            return [None for _ in cands]

    report = resolution.apply(con, plan, adjudicator=Silent())
    assert report.merged_likely == 0 and report.declined == 0
    assert len(resolution.plan(con).likely) == len(plan.likely)  # asked again


def test_likely_pairs_are_the_close_names_a_block_at_a_time() -> None:
    """The worker's computation: every pair at or above the threshold,
    the smaller id first, highest first, the same whatever the block —
    thirty thousand names must not want the square."""
    emb = embeddings.current()
    assert emb is not None
    names = [
        (10, "granular synthesis"),
        (7, "granular synthesis method"),
        (3, "room acoustics"),
        (12, "room acoustic"),
        (5, "wave digital filters"),
    ]
    whole = resolution.likely_pairs(names, emb, threshold=0.8)
    blocked = resolution.likely_pairs(names, emb, threshold=0.8, block=2)
    assert whole == blocked and whole
    assert all(a < b for a, b, _ in whole)
    assert [s for _, _, s in whole] == sorted((s for _, _, s in whole), reverse=True)
    assert (7, 10) in {(a, b) for a, b, _ in whole}
    assert (5, 10) not in {(a, b) for a, b, _ in whole}
    assert resolution.likely_pairs(names[:1], emb) == []


def test_correct_edge_ends_states_and_records_in_one_write(
    con: sqlite3.Connection,
) -> None:
    """Correcting an edge is one act (structure review finding 4): the old
    edge ended under the run, the new one stated from its document, and
    which corrects which recorded, so ``restore_run`` undoes it whole."""
    doc = store.ingest_text(con, "evidence text", title="d")["doc_id"]
    old = store.link(
        con,
        E("claim one", "claim", "supports", "claim two", "claim"),
        source_doc=doc,
        evidence="first result",
        world_from="2019",
    )
    new = store.correct_edge(
        con,
        old,
        E("claim one", "claim", "contradicts", "claim two", "claim"),
        run="fix-1",
        producer="test",
        evidence="later result",
    )
    assert new is not None
    rows = store.traverse(con, "claim one", hops=1)
    assert [r["edge_id"] for r in rows] == [new]
    assert rows[0]["evidence"] == "later result"
    stated = con.execute(
        "SELECT source_doc, world_from, run, confidence FROM edges WHERE id = ?", (new,)
    ).fetchone()
    assert tuple(stated) == (doc, "2019", "fix-1", "INFERRED")
    assert store.corrections_of(con, old)["corrected_by"] == {
        "edge_id": new,
        "run": "fix-1",
    }
    # ended already: nothing to correct, and nothing written
    assert (
        store.correct_edge(
            con, old, E("claim one", "claim", "refines", "claim two", "claim"), run="x"
        )
        is None
    )
    # a refused correction leaves the old edge as it was
    with pytest.raises(ValueError):
        store.correct_edge(
            con,
            new,
            E("claim one", "claim", "authored_by", "claim two", "claim"),
            run="y",
        )
    assert (
        con.execute("SELECT valid_to FROM edges WHERE id = ?", (new,)).fetchone()[0]
        is None
    )
    # the run undone: the correction ended, the old fact stated again
    assert store.restore_run(con, "fix-1") == {"retired": 1, "restated": 1}
    assert [r["rel"] for r in store.traverse(con, "claim one", hops=1)] == ["supports"]
    with pytest.raises(NotFound):
        store.invalidate_edge(con, old)  # already ended
    restated = store.traverse(con, "claim one", hops=1)[0]["edge_id"]
    assert store.invalidate_edge(con, restated) is None
    assert store.traverse(con, "claim one", hops=1) == []


def test_shared_initials_between_two_full_names_is_not_merged(
    con: sqlite3.Connection,
) -> None:
    store.link(con, E("A", "paper", "authored_by", "Julius O. Smith", "author"))
    store.link(con, E("B", "paper", "authored_by", "Jane O. Smith", "author"))
    store.link(con, E("C", "paper", "authored_by", "J. O. Smith", "author"))
    plan = resolution.plan(con, likely=False)
    assert plan.sure == []  # J. O. Smith could be either: left for a person


def test_papers_and_claims_are_never_likely_candidates(
    con: sqlite3.Connection,
) -> None:
    store.link(
        con, E("Lecture 5 Neural Networks Part 4", "paper", "about", "nn", "concept")
    )
    store.link(
        con, E("Lecture 5 Neural Networks Part 2", "paper", "about", "nn", "concept")
    )
    # even computed, a paper is never a likely candidate: the type is refused
    emb = embeddings.current()
    pairs = resolution.likely_pairs(
        store.entity_names(con, "paper"), emb, threshold=0.5
    )
    assert pairs  # the names are close
    store.replace_entity_candidates(con, "paper", pairs, producer="test")
    plan = resolution.plan(con)
    assert plan.sure == [] and plan.likely == []


def test_a_person_who_is_an_author_is_one_entity(con: sqlite3.Connection) -> None:
    """One name under a type and its subtype: the ontology says an author
    is a person and a paper is a document, so the general side is the
    extractor reaching for the safe word. The specific side survives."""
    doc = store.ingest_text(con, "a paper about reverb " * 30, title="P")["doc_id"]
    for src, st, rel, dst, dt in (
        ("A Study of Reverb", "paper", "authored_by", "Ann Author", "author"),
        ("A Study of Reverb", "document", "mentions", "Ann Author", "person"),
    ):
        store.link(
            con,
            store.Edge(src, st, rel, dst, dt),
            source_doc=doc,
            producer="test",
            run="r1",
        )
    plan = resolution.plan(con, likely=False)
    folds = {(c.drop_name, c.keep_name, c.type) for c in plan.subtypes}
    assert ("Ann Author", "Ann Author", "person→author") in folds
    assert ("A Study of Reverb", "A Study of Reverb", "document→paper") in folds
    assert not plan.sure  # the names are equal, the types are not
    report = resolution.apply(con, plan, subtypes=True)
    assert report.merged_subtypes == 2
    # and the graph now has one of each, under the type that says more
    names = {
        (r["name"], r["type"])
        for r in con.execute(
            "SELECT name, type FROM entities WHERE canonical_id IS NULL"
        )
    }
    assert ("Ann Author", "author") in names and ("Ann Author", "person") not in names
    assert ("A Study of Reverb", "paper") in names
    assert resolution.plan(con, likely=False).subtypes == []  # idempotent


def test_a_page_of_my_own_is_never_folded_into_a_paper(
    con: sqlite3.Connection,
) -> None:
    """`page` and `project` are the store's kinds, not the extractor's
    guess, so a note that shares a title with a paper stays itself."""
    doc = store.ingest_text(con, "reverb notes " * 40, title="Reverb notes")["doc_id"]
    store.link(
        con,
        store.Edge("Reverb notes", "page", "annotates", "A Study", "paper"),
        source_doc=doc,
        producer="test",
        run="r1",
    )
    store.link(
        con,
        store.Edge("Reverb notes", "document", "mentions", "reverb", "concept"),
        source_doc=doc,
        producer="test",
        run="r1",
    )
    assert resolution.plan(con, likely=False).subtypes == []


def test_a_merge_leaves_a_label_and_can_be_undone(con: sqlite3.Connection) -> None:
    """A merge is a claim like an edge: it says who decided and in which
    pass, the folded name stays as a label with the language it is in,
    and a round of merging can be taken back whole (docs/normalization.md
    — until migration 20 neither was true)."""
    doc = store.ingest_text(con, "a paper about reverb " * 30, title="P")["doc_id"]
    for name, etype in (("Olivenöl", "ingredient"), ("olive oil", "ingredient")):
        store.link(
            con,
            store.Edge("A Recipe", "recipe", "calls_for", name, etype),
            source_doc=doc,
            producer="test",
            run="r1",
        )
    ids = {
        r["name"]: r["id"]
        for r in con.execute("SELECT id, name FROM entities WHERE type = 'ingredient'")
    }
    store.merge_entities(
        con,
        ids["Olivenöl"],
        ids["olive oil"],
        producer="resolution",
        run="resolve-test",
        confidence="INFERRED",
    )
    labels = store.entity_labels(con, ids["olive oil"])
    # its own name and the one it absorbed: every entity carries a
    # preferred label of its own since migration 23
    assert {x["label"] for x in labels} == {"olive oil", "Olivenöl"}
    got = next(x for x in labels if x["label"] == "Olivenöl")
    assert got["lang"] is None or got["lang"] == "de"  # a word alone may not say
    assert got["producer"] == "resolution" and got["run"] == "resolve-test"
    assert got["from_entity"] == ids["Olivenöl"]
    # the German name now reaches the English entity
    assert store.entities_by_label(con, "Olivenöl") == [ids["olive oil"]]

    # and the round can be taken back
    assert store.unmerge_run(con, "resolve-test") == 1
    back = con.execute(
        "SELECT canonical_id FROM entities WHERE id = ?", (ids["Olivenöl"],)
    ).fetchone()
    assert back[0] is None
    # what the run wrote is gone; the entity's own name is not
    assert [x["label"] for x in store.entity_labels(con, ids["olive oil"])] == [
        "olive oil"
    ]
    assert store.unmerge_run(con, "resolve-test") == 0  # idempotent


def test_a_label_can_be_added_by_hand(con: sqlite3.Connection) -> None:
    """What a dictionary import or a person writes: a name in a language,
    with who said so."""
    doc = store.ingest_text(con, "a paper about reverb " * 30, title="P")["doc_id"]
    store.link(
        con,
        store.Edge("A Recipe", "recipe", "calls_for", "celeriac", "ingredient"),
        source_doc=doc,
        producer="test",
        run="r1",
    )
    entity = con.execute("SELECT id FROM entities WHERE name = 'celeriac'").fetchone()[
        0
    ]
    assert (
        store.add_label(
            con,
            entity,
            "Knollensellerie",
            lang="de",
            kind="pref",
            producer="dictionary:kitchen",
            confidence="EXTRACTED",
        )
        == 1
    )
    assert store.add_label(con, entity, "Knollensellerie", lang="de") == 0  # once
    german = store.entity_labels(con, entity, lang="de")
    # `lang` asks for that language and the labels nobody has placed, so
    # the entity's own name is in the answer too
    assert {x["label"] for x in german} == {"Knollensellerie", "celeriac"}
    assert next(x for x in german if x["label"] == "Knollensellerie")["kind"] == "pref"
    assert store.entities_by_label(con, "knollensellerie") == [entity]


def test_the_sameness_rule_is_data_beside_the_modules() -> None:
    """What "the same thing" means lives in ontology/sameness.yaml, one copy
    for every judge; a module's cases join for its own types, and the file
    stays out of the ontology's version like the lexicon."""
    from prax.graph import ontology

    rule = ontology.parse_sameness(
        """
version: 3
same:
  - case: a product and a version of it
    examples: [[Ableton Live, Ableton Live 7]]
different:
  - case: a task and a tool that does it
modules:
  kitchen:
    different:
      - case: a dish and a variant of it
        examples: [[Lasagne, vegane Lasagne]]
"""
    )
    plain = rule.rule()
    assert plain == (
        'The same thing: a product and a version of it ("Ableton Live" and'
        ' "Ableton Live 7").\nDifferent things: a task and a tool that does it.\n'
    )
    assert "Lasagne" not in plain
    assert '("Lasagne" and "vegane Lasagne")' in rule.rule(["kitchen"])
    assert rule.as_dict()["modules"]["kitchen"]["different"][0]["examples"] == [
        ["Lasagne", "vegane Lasagne"]
    ]
    # the file in the repository: out of the version, and asked with
    assert "sameness" not in ontology.current().version
    assert "sameness" not in ontology.current().modules
    assert ontology.sameness().same
    assert "Ableton Live 7" in resolution.local_prompt("tool", "a", "b")
    assert "Lasagne" in resolution.same_rule(["recipe"])
    assert "Lasagne" not in resolution.same_rule(["method"])


def test_names_written_nearly_alike_are_proposed_but_not_other_editions() -> None:
    """``names.near_pairs``: 3-gram Jaccard over normalized names, and
    never two names whose numbers differ (on the library, 2026-10-03,
    the 17th and the 20th ISMIR were 0.91 alike)."""
    from prax.text import names

    got = names.near_pairs(
        [
            (1, "Generalised stochastic Petri net"),
            (2, "generalised stochastic petri nets"),
            (
                3,
                "17th International Society for Music Information Retrieval Conference",
            ),
            (
                4,
                "20th International Society for Music Information Retrieval Conference",
            ),
            (5, "a heuristic EI design framework"),
            (6, "heuristic EI design framework"),
            (7, "Onsets"),
            (8, "Onset"),  # equal once normalized: the sure tier's, not this
        ]
    )
    assert {(a, b) for a, b, _ in got} == {(1, 2), (5, 6)}
    assert all(j >= names.NEAR_JACCARD for *_, j in got)
    assert names.same_numbers("Part 2 of 2", "Part 2 of 2")
    assert not names.same_numbers("Lecture 5 Part 2", "Lecture 5 Part 4")


def test_a_yes_that_reaches_far_waits_for_a_person(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The adjudicator's yes on a pair whose merge would move many facts,
    or touch what a page says, is held (``store.merge_risk``): not merged,
    out of the automatic list, first on the Review page with the reason."""
    store.link(con, E("P", "paper", "about", "granular synthesis", "concept"))
    store.link(con, E("Q", "paper", "about", "granular synthesis method", "concept"))
    store.link(con, E("R", "paper", "about", "room acoustics", "concept"))
    store.link(con, E("S", "paper", "about", "room acoustic", "concept"))
    assert _likely_computed(con, "concept", 0.6) >= 1
    plan = resolution.plan(con)
    granular = next(c for c in plan.likely if "granular" in c.keep_name)
    monkeypatch.setattr(
        store,
        "merge_risk",
        lambda con_, keep, drop: (
            "entity carries many live edges" if keep == granular.keep else None
        ),
    )
    report = resolution.apply(
        con,
        resolution.Plan(likely=[granular]),
        adjudicator=resolution.StubAdjudicator(0.0),
    )
    assert report.held == 1 and report.merged_likely == 0
    assert all("granular" not in r["a_name"] for r in store.entity_candidates(con))
    page = store.candidates_page(con)
    assert page["items"][0]["held"].startswith("held:")


def test_merge_risk_says_hubs_and_pages(
    con: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(3):
        store.link(con, E(f"P{i}", "paper", "about", "spectral flux", "concept"))
    store.link(con, E("Q", "paper", "about", "spectral fluxes", "concept"))
    flux = store.entity_names(con, "concept")
    ids = {n: i for i, n in flux}
    assert store.merge_risk(con, ids["spectral flux"], ids["spectral fluxes"]) is None
    from prax.store.graph import decisions

    hub = decisions.HUB_EDGES
    monkeypatch.setattr(decisions, "HUB_EDGES", 3)
    why = store.merge_risk(con, ids["spectral flux"], ids["spectral fluxes"])
    assert why is not None and "3 live edges" in why
    monkeypatch.setattr(decisions, "HUB_EDGES", hub)
    # a page that says something about it
    page = store.write_page(con, "flux-notes", "# Flux\n\nNotes.", title="Flux notes")
    store.link(
        con,
        E("Flux notes", "page", "about", "spectral fluxes", "concept"),
        source_doc=page["doc_id"],
    )
    assert store.merge_risk(con, ids["spectral flux"], ids["spectral fluxes"]) == (
        "a page says something about it"
    )


def test_a_persons_decisions_like_a_pair_can_come_before_it() -> None:
    """The precedents of a pair (measured 2026-10-06, not the nightly
    judge's default): of its type first, then the most alike names, never
    the pair itself."""
    P = resolution.Precedent
    decided = [
        P("venue", "ICMC 2012", "ICMC", False),  # the pair itself
        P("venue", "ICMC 2010", "ICMC", False),
        P("venue", "NIME 2010", "NIME2010", True),
        P("concept", "ICMC 2011", "ICMC", True),  # alike, another type
    ]
    got = resolution.precedents_for("venue", "ICMC 2012", "ICMC", decided, k=2)
    assert [(p.a, p.b) for p in got] == [
        ("ICMC 2010", "ICMC"),
        ("NIME 2010", "NIME2010"),
    ]
    prompt = resolution.local_prompt("venue", "ICMC 2012", "ICMC", got)
    assert '[venue] "ICMC 2010"  vs  "ICMC": no' in prompt
    assert prompt.rstrip().endswith('[venue] "ICMC 2012"  vs  "ICMC"')
    assert "decided these pairs before" not in resolution.local_prompt(
        "venue", "a", "b"
    )


def test_a_general_entity_finds_its_subtype_by_the_names_it_answers_to(
    con: sqlite3.Connection,
) -> None:
    """The kitchen's leftovers of 2026-10-18: the ingredient ``onion`` was
    folded into ``onions``, then a recipe's ``made_of`` wrote the material
    ``onion``. The material is that ingredient, found through the label
    ``onion`` the fold left. A proper name's labels find nothing: the
    maker ``Olimex`` answering to a board's name is no reason to fold the
    organization of that name into it."""
    doc = int(store.ingest_text(con, "a soup " * 30, title="Soup")["doc_id"])
    for src, st, rel, dst, dt in (
        ("onion soup", "dish", "calls_for", "onions", "ingredient"),
        ("leek soup", "dish", "calls_for", "onion", "ingredient"),
        ("corn chowder", "dish", "made_of", "onion", "material"),
        ("A13 board", "device", "developed_by", "Olimex", "manufacturer"),
        ("A13 module", "device", "developed_by", "Olimex A13", "manufacturer"),
        ("A13 kit", "device", "developed_by", "Olimex A13", "organization"),
    ):
        store.link(
            con,
            store.Edge(src, st, rel, dst, dt),
            source_doc=doc,
            producer="t",
            run="r",
        )

    def ent(name: str, etype: str) -> int:
        return int(
            con.execute(
                "SELECT id FROM entities WHERE name = ? AND type = ?", (name, etype)
            ).fetchone()[0]
        )

    onion = ent("onion", "ingredient")
    store.merge_entities(con, onion, ent("onions", "ingredient"))
    store.merge_entities(
        con, ent("Olimex A13", "manufacturer"), ent("Olimex", "manufacturer")
    )
    plan = resolution.plan(con, likely=False)
    folds = {(c.drop_name, c.keep_name, c.type) for c in plan.subtypes}
    assert folds == {("onion", "onions", "material→ingredient")}
    resolution.apply(con, plan, subtypes=True)
    assert con.execute(
        "SELECT canonical_id FROM entities WHERE name = 'onion' AND type = 'material'"
    ).fetchone()[0] == ent("onions", "ingredient")
