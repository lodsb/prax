"""The catalog (plan item AY 1): one reading of prax.yaml that says which
role serves a model, what a model is for, which models a question may be
asked of, and what the file says that cannot work."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from prax import catalog, config

HOST = """
models:
  big: {kind: openai, base_url: 'http://127.0.0.1:8085/v1', model: q35,
        serve: {path: /m/big.gguf}}
  dense: {kind: openai, base_url: 'http://127.0.0.1:8086/v1', model: q27,
          serve: {path: /m/dense.gguf}}
  trial: {kind: openai, base_url: 'http://127.0.0.1:8086', model: q27-new}
  strata: {kind: openai, base_url: 'http://127.0.0.1:8090/v1', model: flash,
           serve: {command: [strata, serve]}}
  surya: {kind: openai, base_url: 'http://127.0.0.1:8087/v1', model: surya,
          serve: {path: /m/surya.gguf}}
  rank: {kind: openai, base_url: 'http://127.0.0.1:8088/v1', model: bge,
         serve: {path: /m/bge.gguf, reranker: true}}
  sonnet: {kind: claude, model: claude-sonnet-5}
steps:
  extract: {model: big}
  ask: {model: dense}
  titles: {model: none}
  vision: {model: sonnet}
run:
  llama-server: {model: big, group: card}
  llama-server-ask: {model: dense, group: card, on_demand: true, idle_minutes: 10}
  llama-server-strata: {model: strata, group: card, on_demand: true}
  ocr-server: {model: surya}
  marker: {}
  door: {port: 8000}
"""


@pytest.fixture()
def host(data_dir: Path) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / config.CONFIG_NAME
    path.write_text(HOST, encoding="utf-8")
    return path


def test_a_model_s_role_is_the_run_entry_naming_it_or_the_server_at_its_address(
    host: Path,
) -> None:
    cat = catalog.current()
    assert cat.role_of("big") == "llama-server"
    assert cat.role_of("dense") == "llama-server-ask"
    # a model under trial on the 27B's server, without /v1: the same server
    assert cat.role_of("trial") == "llama-server-ask"
    assert cat.models_of("llama-server-ask") == ["dense", "trial"]
    assert cat.role_of("sonnet") is None and cat.role_of("claude-opus-5") is None
    assert cat.role_of_step("extract") == "llama-server"
    assert cat.role_of_step("ask@strata") == "llama-server-strata"
    assert cat.role_of_step("titles") is None
    s = cat.server_of("dense")
    assert s is not None and s.group == "card" and s.on_demand and s.idle_minutes == 10


def test_what_a_model_is_for_follows_from_its_server(host: Path) -> None:
    cat = catalog.current()
    assert cat.purpose("surya") == "ocr"
    assert cat.purpose("rank") == "rerank"  # its serve: says, though no role runs it
    assert cat.purpose("big") == cat.purpose("sonnet") == "chat"
    assert cat.answerers() == ["big", "dense", "trial", "strata", "sonnet"]
    # Strata takes a thinking level per request; llama-server only with serve.thinking
    assert cat.thinkers() == ["strata"]
    assert cat.steps_using("big") == ["extract"]
    assert cat.steps_using("sonnet") == ["vision"]


def test_what_cannot_work_is_named(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / config.CONFIG_NAME).write_text(
        "models:\n"
        "  big: {kind: openai, base_url: 'http://127.0.0.1:8085/v1', model: q,"
        " serve: {path: /m/big.gguf}}\n"
        "  lone: {kind: openai, base_url: 'http://127.0.0.1:8089/v1', model: l,"
        " serve: {path: /m/lone.gguf}}\n"
        "  ocr: {kind: openai, base_url: 'http://127.0.0.1:8087/v1', model: o,"
        " serve: {path: /m/o.gguf}}\n"
        "  broken: {kind: openai}\n"
        "steps:\n  extract: {model: lone}\n  titles: {model: ocr}\n"
        "run:\n"
        "  llama-server: {model: big}\n"
        "  llama-server-b: {model: big}\n"
        "  llama-server-c: {model: gone}\n"
        "  ocr-server: {model: ocr}\n"
        "  marker: {}\n",
        encoding="utf-8",
    )
    problems = "\n".join(catalog.current().problems)
    assert "model 'broken'" in problems  # left out, not the whole catalog
    assert "served by two roles, llama-server and llama-server-b" in problems
    assert "run.llama-server-c: no model named 'gone'" in problems
    assert "steps.extract: 'lone' has a serve: block but no role" in problems
    assert "steps.titles: 'ocr' is served for ocr" in problems


def test_the_catalog_follows_the_file(host: Path) -> None:
    first = catalog.current()
    assert catalog.current() is first  # one build per parse
    host.write_text(HOST.replace("llama-server-ask:", "llama-server-dense:"), "utf-8")
    later = time.time() + 5  # past the parser's two-second window
    os.utime(host, (later, later))
    assert catalog.current().role_of("dense") == "llama-server-dense"


def test_no_file_is_an_empty_catalog(data_dir: Path) -> None:
    cat = catalog.current()
    assert cat.servers == () and cat.role_of("big") is None
    assert cat.problems == ()
