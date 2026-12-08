"""The GBNF recogniser (``prax.text.gbnf``, plan item AW 2): it agrees with
llama.cpp on the subset prax's grammars use, says where a text stops
following one, and reads every grammar prax sends."""

from __future__ import annotations

import time
from typing import Any

import pytest

from prax.graph import lineformat, ontology, worlddates
from prax.text import gbnf


def test_literals_classes_groups_and_counts() -> None:
    g = gbnf.Grammar(
        'root ::= "id=" [0-9]{2,3} ("-" [a-z]+)? tail\n'
        'tail ::= "\\n" | "\\t" [^\\n]* "\\n"  # a comment\n'
    )
    assert g.follows("id=12\n")
    assert g.follows("id=123-abc\tanything here\n")
    assert not g.follows("id=1\n")  # too few digits
    assert not g.follows("id=1234\n")  # too many
    assert not g.follows("id=12-\n")  # + needs one
    assert not g.follows("id=12")  # the line's end is part of it


def test_escapes_and_a_rule_over_lines() -> None:
    g = gbnf.Grammar(
        'root ::= "\\"" ch* "\\"" |\n'
        '  "\\x41\\u00e9" (\n'
        '    "x" | "y"\n'
        "  )\n"
        'ch ::= [^"\\\\]\n'
    )
    assert g.follows('"plain text"')
    assert g.follows("Aéy")
    assert not g.follows('"a"b"')


def test_a_miss_says_where_and_what_was_expected() -> None:
    g = gbnf.Grammar(
        'root ::= line{1,3}\nline ::= "triple\\tsrc=" name "\\trel=" rel "\\n"\n'
        'rel ::= "uses" | "part_of"\nname ::= [^\\t\\n]{1,20}\n'
    )
    assert g.check("triple\tsrc=a\trel=uses\n") is None
    miss = g.check("triple\tsrc=a\trel=uses\ntriple\tsrc=b\trel=likes\n")
    assert miss is not None
    assert (miss.line, miss.column) == (2, 18)
    assert "'part_of'" in miss.expected and "'uses'" in miss.expected
    assert "line 2, column 18" in str(miss) and "'likes" in str(miss)
    miss = g.check("triple\tsrc=a\trel=uses")
    assert miss is not None and "'\\n'" in miss.expected and miss.found == "the end"


def test_a_text_that_goes_on_past_the_grammar_is_told_where_it_should_end() -> None:
    g = gbnf.Grammar("root ::= [a-c]{2,3}")
    miss = g.check("abcd")
    assert miss is not None and miss.column == 4 and miss.expected == (gbnf.END,)
    assert "expected the end" in str(miss)
    g = gbnf.Grammar(worlddates.grammar(ontology.current()))
    miss = g.check("none\n\nNone of the sentences dates a fact.\n")
    assert miss is not None and (miss.line, miss.column) == (2, 1)


def test_a_word_off_the_list_is_shown_the_whole_alternatives() -> None:
    g = gbnf.Grammar('root ::= "rel=" ("calls" | "cites" | "uses") "\\n"\n')
    miss = g.check("rel=claims\n")
    assert miss is not None and miss.column == 5
    assert set(miss.expected) == {"'calls'", "'cites'", "'uses'"}


def test_an_undefined_rule_and_a_broken_grammar_are_refused() -> None:
    with pytest.raises(gbnf.GrammarError, match="nothing"):
        gbnf.Grammar("root ::= nothing\n")
    with pytest.raises(gbnf.GrammarError, match="not closed"):
        gbnf.Grammar('root ::= "open\n')
    with pytest.raises(gbnf.GrammarError, match="no rule root"):
        gbnf.Grammar('start ::= "x"\n')


def test_the_extraction_grammar_reads_and_bounds_its_lines() -> None:
    onto = ontology.current()
    g = gbnf.Grammar(lineformat.grammar(onto, max_triples=3))
    rel = min(onto.relations)
    etype = min(onto.entity_types)
    line = (
        f"triple\tsrc=A\tsrc_type={etype}\trel={rel}\tdst=B\tdst_type={etype}"
        "\tconfidence=EXTRACTED\tevidence=A uses B\tfrom=2019-07\n"
    )
    good = "summary\tTwo sentences.\n" + line
    assert g.follows(good)
    assert g.follows(good + line + line)
    assert not g.follows(good + line + line + line)  # four triples
    miss = g.check(good.replace(f"rel={rel}", "rel=likes"))
    assert miss is not None and miss.line == 2


def test_the_dated_facts_grammar_and_none() -> None:
    g = gbnf.Grammar(worlddates.grammar(ontology.current()))
    assert g.follows("none\n")
    assert not g.follows("none")


def test_a_long_reply_is_checked_quickly() -> None:
    """Every way a rule can end is kept per position, so a reply of
    thousands of characters under bounded runs stays linear."""
    onto = ontology.current()
    g = gbnf.Grammar(lineformat.grammar(onto))
    rel = min(onto.relations)
    etype = min(onto.entity_types)
    line = (
        f"triple\tsrc={'n' * 150}\tsrc_type={etype}\trel={rel}\tdst={'m' * 150}"
        f"\tdst_type={etype}\tconfidence=INFERRED\tevidence={'e' * 250}\n"
    )
    text = "summary\t" + "s" * 600 + "\n" + line * 20
    began = time.perf_counter()
    assert g.follows(text)
    assert time.perf_counter() - began < 2.0


def test_the_surf_grammar_with_the_maths_tool_reads() -> None:
    from prax.answering import surf
    from prax.packs.maths import GRAMMAR

    s = surf.Surf("q", "q", [], None, 8, 4, 4000, docs={7: "A paper"})
    rules = surf.grammar(s)
    if "maths ::=" not in rules:  # the host's packs: the fragment alone
        rules = rules.replace("action ::= ", "action ::= maths | ", 1)
        rules += "\n" + GRAMMAR.strip()
    g = gbnf.Grammar(rules)
    assert g.follows("note: look for it\nsearch: hilbert transformer\n")
    assert g.follows("note: read it\nread: doc 7 the filter\n")
    assert not g.follows("note: read it\nread: doc 8\n")  # not a document seen
    assert g.follows(
        'note: check\nmaths: {"op": "solve", "formula": "a*x = b", "var": "x"}\n'
    )
    assert not g.follows('note: check\nmaths: {"op": "guess", "formula": "x"}\n')


# the runtime: a server that ignores the grammar is checked and asked again

GRAMMAR = 'root ::= "answer: " ("yes" | "no") "\\n"\n'


def _runtime(replies: list[str], honoured: bool) -> tuple[Any, list[dict[str, Any]]]:
    from prax import models

    sent: list[dict[str, Any]] = []
    rt = models.OpenAIRuntime("http://127.0.0.1:9/v1", "m", grammar_honoured=honoured)

    def complete(
        body: dict[str, Any], record: bool, think_tokens: int | None = None
    ) -> tuple[dict[str, Any], dict[str, int]]:
        sent.append(body)
        return {"content": replies.pop(0)}, {"input_tokens": 10, "output_tokens": 2}

    rt._complete = complete  # type: ignore[method-assign]
    return rt, sent


def test_a_reply_off_its_format_goes_back_once_with_where() -> None:
    from prax import models

    before = dict(models.FORMAT)
    rt, sent = _runtime(["Answer: maybe", "answer: no"], honoured=False)
    text, usage = rt.chat("s", "u", grammar=GRAMMAR)
    assert text == "answer: no"
    assert usage == {"input_tokens": 20, "output_tokens": 4}
    assert [len(b["messages"]) for b in sent] == [2, 4]
    assert "grammar" not in sent[0]  # a server that ignores it is not sent it
    back = sent[1]["messages"][-1]["content"]
    assert "line 1, column 1" in back and "'answer: '" in back
    assert sent[1]["messages"][-2] == {"role": "assistant", "content": "Answer: maybe"}
    got = {k: models.FORMAT[k] - before[k] for k in before}
    assert got == {"checked": 1, "missed": 1, "mended": 1}


def test_a_reply_that_follows_and_a_server_that_holds_go_once() -> None:
    rt, sent = _runtime(["answer: yes"], honoured=False)
    assert rt.chat("s", "u", grammar=GRAMMAR)[0] == "answer: yes"  # its \\n stripped
    assert len(sent) == 1
    rt, sent = _runtime(["anything"], honoured=True)
    assert rt.chat("s", "u", grammar=GRAMMAR)[0] == "anything"
    assert len(sent) == 1 and sent[0]["grammar"] == GRAMMAR


def test_which_servers_take_a_grammar() -> None:
    from prax import models

    def spec(**raw: Any) -> Any:
        return models._spec_from(
            "m", {"kind": "openai", "base_url": "u", "model": "m", **raw}
        )

    assert spec().takes_grammar  # a server prax does not start: llama-server's
    assert spec(serve={"path": "x.gguf"}).takes_grammar
    assert not spec(serve={"command": ["strata"]}).takes_grammar
    assert not spec(api_key_env="KEY").takes_grammar  # a hosted API
    # a llama-server prax starts on a LAN address, behind --api-key
    assert spec(serve={"path": "x.gguf"}, api_key_env="KEY").takes_grammar
    assert spec(serve={"command": ["strata"]}, grammar=True).takes_grammar
    assert not spec(grammar=False).takes_grammar
    assert models.runtime(spec(serve={"command": ["s"]})).grammar_honoured is False
    # the one answer the grammar, thinking and prax up's roles all read
    assert [
        spec(**raw).server
        for raw in (
            {"serve": {"path": "x.gguf"}, "api_key_env": "KEY"},
            {"serve": {"command": ["strata"]}},
            {"api_key_env": "KEY"},
            {},
        )
    ] == ["llama", "own", "hosted", "external"]
    assert models._spec_from("c", {"kind": "claude", "model": "x"}).server is None


def test_a_caller_s_own_check_takes_the_grammar_s_place() -> None:
    """The surf's parser reads a step without its note: only a reply it
    cannot read (no action line) goes back, not every miss of the grammar."""
    from prax import models
    from prax.answering import surf

    before = dict(models.FORMAT)
    rt, sent = _runtime(["read: [2]\nand then some"], honoured=False)
    assert rt.chat("s", "u", grammar=GRAMMAR, check=surf.unread)[0].startswith("read")
    assert len(sent) == 1
    rt, sent = _runtime(["note: thinking it over", "note: ok\nsearch: x"], False)
    assert rt.chat("s", "u", grammar=GRAMMAR, check=surf.unread)[0].endswith("x")
    back = sent[1]["messages"][-1]["content"]
    assert "no action line" in back and "search: …" in back
    got = {k: models.FORMAT[k] - before[k] for k in before}
    assert got == {"checked": 2, "missed": 1, "mended": 1}


def test_a_reply_is_parsed_once_when_it_follows_and_twice_when_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from prax import models

    parses: list[str] = []
    real = gbnf.Grammar.check

    def counted(self: gbnf.Grammar, text: str) -> Any:
        parses.append(text)
        return real(self, text)

    monkeypatch.setattr(gbnf.Grammar, "check", counted)
    assert models.format_miss(GRAMMAR, "answer: yes") is None
    assert len(parses) == 1
    parses.clear()
    miss = models.format_miss(GRAMMAR, "answer: perhaps")
    assert miss is not None and len(parses) == 2  # was three (review A6)
    assert models._grammar.cache_info().maxsize == 64
