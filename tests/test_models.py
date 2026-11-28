"""prax.yaml and the model registry: names, precedence, runtimes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from prax import models

YAML = """
models:
  sonnet: {kind: claude, model: claude-sonnet-5, effort: low}
  tiny: {kind: openai, base_url: http://127.0.0.1:1/v1, model: tiny, n_ctx: 4096}
  server:
    kind: openai
    base_url: http://gpu-box:8080/v1
    model: qwen-32b
    price: [0.5, 1.5]
steps:
  extract: {model: sonnet, max_triples: 12}
  ask: {model: server}
  titles: {model: tiny}
"""


@pytest.fixture()
def cfg(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    p = data_dir / models.CONFIG_NAME
    p.write_text(YAML, encoding="utf-8")
    for var in (
        "PRAX_EXTRACT",
        "PRAX_EXTRACT_MODEL",
        "PRAX_ASK",
        "PRAX_ASK_MODEL",
        "PRAX_TITLES",
        "PRAX_VISION",
        "PRAX_VISION_MODEL",
        "PRAX_ADJUDICATE",
        "PRAX_CONFIG",
    ):
        monkeypatch.delenv(var, raising=False)
    models.reset()
    return p


def test_file_names_and_steps(cfg: Path) -> None:
    assert models.names() == ["sonnet", "tiny", "server"]
    s = models.resolve("extract")
    assert s is not None and s.kind == "claude" and s.model == "claude-sonnet-5"
    assert s.effort == "low" and models.settings("extract") == {"max_triples": 12}
    a = models.resolve("ask")
    assert (
        a is not None
        and a.kind == "openai"
        and a.runtime_name == "qwen-32b@gpu-box:8080"
    )
    t = models.resolve("titles")
    assert t is not None and t.kind == "openai" and t.runtime_name == "tiny@127.0.0.1:1"
    assert t.n_ctx == 4096
    assert models.resolve("vision").model == "claude-sonnet-5"  # the default
    assert models.resolve("adjudicate") is None
    assert models.price_of("qwen-32b@gpu-box:8080") == (0.5, 1.5)
    assert models.price_of("claude-sonnet-5") is None


def test_environment_overrides_the_file(
    cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRAX_EXTRACT", "stub")
    assert models.resolve("extract").kind == "stub"
    monkeypatch.setenv("PRAX_EXTRACT", "tiny")
    assert models.resolve("extract").kind == "openai"
    monkeypatch.setenv("PRAX_EXTRACT", "none")
    assert models.resolve("extract") is None
    monkeypatch.setenv("PRAX_EXTRACT", "nope")
    with pytest.raises(models.ConfigError, match="no model named 'nope'"):
        models.resolve("extract")
    monkeypatch.delenv("PRAX_EXTRACT")
    # the legacy model id swap applies to a Claude step
    monkeypatch.setenv("PRAX_EXTRACT_MODEL", "claude-opus-5")
    assert models.resolve("extract").model == "claude-opus-5"
    monkeypatch.setenv("PRAX_EXTRACT_EFFORT", "high")
    assert models.settings("extract")["effort"] == "high"


def test_implicit_names_without_a_file(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("PRAX_ASK", "PRAX_EXTRACT", "PRAX_EXTRACT_MODEL"):
        monkeypatch.delenv(var, raising=False)
    assert models.load() == {}
    assert models.resolve("extract").model == "claude-opus-5"
    assert models.resolve("ask") is None  # nobody answers unless the file says
    assert models.resolve("titles") is None
    assert models.names() == []
    monkeypatch.setenv("PRAX_ASK", "claude")  # legacy spelling
    assert models.resolve("ask").model == "claude-sonnet-5"
    monkeypatch.setenv("PRAX_ASK_MODEL", "claude-opus-5")
    assert models.resolve("ask").model == "claude-opus-5"
    assert models.spec("claude-haiku-4-5").kind == "claude"
    assert models.spec("nothing") is None


def test_bad_files_are_refused(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    p = data_dir / models.CONFIG_NAME
    p.write_text("steps: {frobnicate: {model: x}}", encoding="utf-8")
    with pytest.raises(models.ConfigError, match="unknown step"):
        models.load()
    p.write_text("models: {bad: {kind: openai, model: m}}", encoding="utf-8")
    with pytest.raises(models.ConfigError, match="needs 'base_url'"):
        models.spec("bad")
    p.write_text("models: {bad: {kind: laser}}", encoding="utf-8")
    with pytest.raises(models.ConfigError, match="kind must be"):
        models.spec("bad")
    monkeypatch.setenv("PRAX_CONFIG", str(data_dir / "elsewhere.yaml"))
    assert models.load() == {}


def test_openai_runtime_posts_and_parses(
    cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def fake_post(url: str, body: dict[str, Any], key: str | None) -> dict[str, Any]:
        seen.update(url=url, body=body, key=key)
        return {
            "choices": [{"message": {"content": "  a title\n"}}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 3},
        }

    monkeypatch.setattr(models, "post_json", fake_post)
    monkeypatch.setenv("GPU_KEY", "secret")
    rt = models.OpenAIRuntime(
        "http://gpu-box:8080/v1/", "qwen-32b", api_key_env="GPU_KEY"
    )
    text, usage = rt.chat(
        "sys", "user", max_tokens=50, stop=["\n"], grammar="root ::= x"
    )
    assert text == "a title" and usage == {"input_tokens": 40, "output_tokens": 3}
    assert seen["url"] == "http://gpu-box:8080/v1/chat/completions"
    assert seen["key"] == "secret" and seen["body"]["stop"] == ["\n"]
    assert seen["body"]["grammar"] == "root ::= x" and seen["body"]["max_tokens"] == 50
    assert rt.name == "qwen-32b@gpu-box:8080"


def test_runtimes_are_shared(cfg: Path) -> None:
    s = models.resolve("ask")
    assert models.runtime(s) is models.runtime(s)
    assert isinstance(models.runtime(s), models.OpenAIRuntime)
    assert isinstance(models.runtime(models.spec("stub")), models.StubRuntime)
    assert isinstance(models.runtime(models.spec("sonnet")), models.ClaudeRuntime)


def test_claude_runtime_refuses_grammars() -> None:
    rt = models.ClaudeRuntime("claude-sonnet-5")
    with pytest.raises(ValueError, match="grammar"):
        rt.chat("s", "u", grammar="root ::= x")


def test_describe(cfg: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = models.describe("ask")
    assert d["model"] == "server" and d["kind"] == "openai" and "server" in d["models"]
    assert d["config"] == str(cfg) and d["error"] is None
    monkeypatch.setenv("PRAX_ASK", "ghost")
    assert "ghost" in models.describe("ask")["error"]


def test_an_image_rides_along_as_a_data_url(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_post(url: str, body: dict[str, Any], key: str | None) -> dict[str, Any]:
        seen.update(body=body)
        return {"choices": [{"message": {"content": "a photo"}}], "usage": {}}

    monkeypatch.setattr(models, "post_json", fake_post)
    rt = models.OpenAIRuntime("http://gpu-box:8080/v1", "qwen-vl")
    text, _ = rt.chat("", "describe", images=[("image/png", b"\x89PNG....")])
    assert text == "a photo"
    messages = seen["body"]["messages"]
    assert [m["role"] for m in messages] == ["user"]  # no empty system turn
    image, prompt = messages[0]["content"]
    assert image["type"] == "image_url"
    assert image["image_url"]["url"] == "data:image/png;base64,iVBORy4uLi4="
    assert prompt == {"type": "text", "text": "describe"}


METRICS = """\
# HELP llamacpp:prompt_tokens_total Number of prompt tokens processed.
# TYPE llamacpp:prompt_tokens_total counter
llamacpp:prompt_tokens_total 12345
llamacpp:prompt_tokens_cached_total 9000
llamacpp:tokens_predicted_total 678
llamacpp:prompt_tokens_seconds 1500.5
llamacpp:predicted_tokens_seconds 92.25
llamacpp:requests_processing 2
llamacpp:requests_deferred 0
llamacpp:n_busy_slots_per_decode 2
"""


def test_server_status_reads_props_and_metrics(
    cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = {
        "http://gpu-box:8080/props": (
            '{"model_alias": "local-server", "total_slots": 3,'
            ' "endpoint_metrics": true, "modalities": {"vision": true},'
            ' "model_path": "C:\\\\models\\\\q.gguf"}'
        ),
        "http://gpu-box:8080/metrics": METRICS,
    }

    def fake_get(url: str, timeout: float = 1.0) -> str:
        if url not in pages:
            raise OSError("connection refused")
        return pages[url]

    monkeypatch.setattr(models, "get_text", fake_get)
    servers = models.servers()
    assert [s.name for s in servers] == ["tiny", "server"]  # one per base URL
    up = models.server_status(models.spec("server"))
    assert up["reachable"] and up["slots"] == 3 and up["vision"] is True
    assert up["file"] == "q.gguf" and up["alias"] == "local-server"
    assert up["metrics"]["prompt_tps"] == 1500.5
    assert up["metrics"]["busy_slots"] == 2
    assert up["metrics"]["prompt_tokens_cached"] == 9000
    assert up["metrics"]["processing"] == 2 and up["metrics"]["deferred"] == 0
    assert up["metrics"]["predicted_tokens_total"] == 678
    down = models.server_status(models.spec("tiny"))
    assert down == {
        "name": "tiny",
        "model": "tiny",
        "url": "http://127.0.0.1:1",
        "reachable": False,
        "error": "connection refused",
    }
    # started without --metrics: reachable, no load figures
    pages["http://gpu-box:8080/props"] = '{"total_slots": 1, "endpoint_metrics": false}'
    quiet = models.server_status(models.spec("server"))
    assert quiet["reachable"] and quiet["metrics"] is None and quiet["vision"] is False


def test_post_json_tells_a_server_not_ready_from_a_bad_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 503 (llama-server loading), a refused connection and a reset while
    the answer is read (the server stopped under the request) are
    ServerNotReady — the worker defers those; any other HTTP error is the
    request's own and stays a RuntimeError."""
    import io
    import urllib.error
    import urllib.request

    def urlopen_raising(exc: BaseException):  # type: ignore[no-untyped-def]
        def fake(req, timeout=None):  # type: ignore[no-untyped-def]
            raise exc

        return fake

    cases = [
        urllib.error.HTTPError("u", 503, "Loading", {}, io.BytesIO(b"Loading model")),
        urllib.error.URLError(ConnectionRefusedError("refused")),
        ConnectionResetError("forcibly closed"),
    ]
    for exc in cases:
        monkeypatch.setattr(urllib.request, "urlopen", urlopen_raising(exc))
        with pytest.raises(models.ServerNotReady):
            models.post_json("http://127.0.0.1:1/v1/chat/completions", {}, None)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        urlopen_raising(
            urllib.error.HTTPError("u", 400, "Bad", {}, io.BytesIO(b"bad grammar"))
        ),
    )
    with pytest.raises(RuntimeError, match="HTTP 400"):
        models.post_json("http://127.0.0.1:1/v1/chat/completions", {}, None)


def test_a_yes_or_no_question_reads_the_first_tokens_alternatives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``top_logprobs``: one token asked for, its alternatives read; a
    server that is down raises ServerNotReady for the caller to defer, and
    the two judges that ask (genres, resolution) do what they each do."""
    from prax.graph import resolution
    from prax.writing import genres

    seen: dict[str, Any] = {}

    def answers(url: str, body: dict[str, Any], key: str | None) -> dict[str, Any]:
        seen.update(url=url, body=body)
        top = [{"token": "yes", "logprob": -0.1}, {"token": "no", "logprob": -2.4}]
        return {"choices": [{"logprobs": {"content": [{"top_logprobs": top}]}}]}

    monkeypatch.setattr(models, "post_json", answers)
    got = models.top_logprobs("http://gpu/v1/", "q", [{"role": "user", "content": "?"}])
    assert got == [("yes", -0.1), ("no", -2.4)]
    assert seen["url"] == "http://gpu/v1/chat/completions"
    assert seen["body"]["max_tokens"] == 1 and seen["body"]["top_logprobs"] == 10
    assert genres.ask("http://gpu/v1", "q", "a text", "a paper?") > 0.8
    assert seen["body"]["cache_prompt"] is True

    def down(url: str, body: dict[str, Any], key: str | None) -> dict[str, Any]:
        raise models.ServerNotReady("not answering")

    monkeypatch.setattr(models, "post_json", down)
    with pytest.raises(models.ServerNotReady):
        genres.ask("http://gpu/v1", "q", "a text", "a paper?")
    judge = resolution.LocalAdjudicator(base_url="http://gpu/v1", model="q")
    pair = resolution.Candidate(1, 2, "a", "b", "tool", "likely", 0.9)
    assert judge.probability(pair) is None  # left, and asked again


def test_a_keyed_server_is_charged_by_its_own_name(
    cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server that takes a key records its use under the runtime's name,
    which ``prax.yaml`` prices or which costs nothing; under the bare model
    name a free llama-server with a key was charged at Opus rates and held
    the paid steps (the safety review of 2026-11-11)."""
    from prax.ml import pricing, usage

    monkeypatch.setattr(
        models,
        "post_json",
        lambda url, body, key: {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0},
        },
    )
    monkeypatch.setenv("GPU_KEY", "secret")
    # priced in the file (0.5 a million in), and a server of one's own
    for url, cost in (("http://gpu-box:8080/v1", 0.5), ("http://lan-box:8080/v1", 0)):
        usage.clear()
        rt = models.OpenAIRuntime(url, "qwen-32b", "GPU_KEY")
        rt.chat("", "hello")
        got = usage.take()
        assert list(got) == [rt.name]
        assert pricing.cost_usd(rt.name, got[rt.name]) == cost


def test_a_judge_asks_a_keyed_server_with_its_key(
    cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``top_logprobs`` (the calibrated judges) sends the key of the server
    it asks, as ``chat`` does; it sent none, and a keyed server answered
    every question 401 (the safety review of 2026-11-11)."""
    cfg.write_text(
        YAML.replace(
            "    price: [0.5, 1.5]\n",
            "    price: [0.5, 1.5]\n    api_key_env: GPU_KEY\n",
        ),
        encoding="utf-8",
    )
    models.load()
    keys: list[str | None] = []

    def fake_post(url: str, body: dict[str, Any], key: str | None) -> dict[str, Any]:
        keys.append(key)
        top = [{"token": "yes", "logprob": -0.1}]
        return {"choices": [{"logprobs": {"content": [{"top_logprobs": top}]}}]}

    monkeypatch.setattr(models, "post_json", fake_post)
    monkeypatch.setenv("GPU_KEY", "secret")
    msg = [{"role": "user", "content": "?"}]
    assert models.top_logprobs("http://gpu-box:8080/v1", "qwen-32b", msg)
    models.top_logprobs("http://127.0.0.1:1/v1", "tiny", msg)
    assert keys == ["secret", None]


def test_a_judges_calls_to_a_keyed_server_reach_the_ledger(
    cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``top_logprobs`` sent a keyed server its key and recorded nothing,
    and the adjudicator asks from a pool whose threads' bags no post took:
    a priced judge's spending never reached the ledger or the budget (the
    quality review of 2026-11-11, finding 17). Both now land in the bag of
    the thread that asked, under the runtime's name, as ``chat``'s do."""
    from prax.graph import resolution
    from prax.ml import usage

    cfg.write_text(
        YAML.replace(
            "    price: [0.5, 1.5]\n",
            "    price: [0.5, 1.5]\n    api_key_env: GPU_KEY\n",
        ),
        encoding="utf-8",
    )
    models.load()

    def fake_post(url: str, body: dict[str, Any], key: str | None) -> dict[str, Any]:
        top = [{"token": "yes", "logprob": -0.01}]
        return {
            "choices": [{"logprobs": {"content": [{"top_logprobs": top}]}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 1},
        }

    monkeypatch.setattr(models, "post_json", fake_post)
    monkeypatch.setenv("GPU_KEY", "secret")
    usage.clear()
    judge = resolution.LocalAdjudicator(
        base_url="http://gpu-box:8080/v1", model="qwen-32b", slots=3
    )
    pairs = [
        resolution.Candidate(1, i, "a", "b", "tool", "likely", 0.9) for i in range(2, 6)
    ]
    assert judge.decide(pairs) == [True] * 4
    assert usage.take() == {
        "qwen-32b@gpu-box:8080": {"input_tokens": 480, "output_tokens": 4}
    }
    # a server that takes no key is one's own, and bills nothing
    models.top_logprobs(
        "http://127.0.0.1:1/v1", "tiny", [{"role": "user", "content": "?"}]
    )
    assert usage.take() == {}


def test_an_extraction_on_a_keyed_server_is_charged_once(
    cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 19 of the 2026-11-11 quality review: the local extractor's
    usage goes home in its ``Extraction`` only, not also through the
    runtime's accumulator, which made the door charge it twice."""
    from prax.graph import extraction
    from prax.ml import usage

    def fake_post(url: str, body: dict[str, Any], key: str | None) -> dict[str, Any]:
        return {
            "choices": [{"message": {"content": ""}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 200},
        }

    monkeypatch.setattr(models, "post_json", fake_post)
    monkeypatch.setenv("GPU_KEY", "secret")
    rt = models.OpenAIRuntime("http://gpu-box:8080/v1", "m", api_key_env="GPU_KEY")
    usage.clear()
    got = extraction.LocalExtractor(rt).extract(
        extraction.DocumentInput(1, "A note", "", "Some words. " * 20)
    )
    assert got.usage["input_tokens"] == 1000
    assert usage.take() == {}
    # a call that does not carry its usage itself still records it
    rt.chat("s", "u")
    assert usage.take() == {
        "m@gpu-box:8080": {"input_tokens": 1000, "output_tokens": 200}
    }


def test_one_rule_says_two_addresses_are_one_server() -> None:
    """Finding 25 of the 2026-11-11 quality review: the worker's role
    lookup kept a stricter rule than the models' own, so a spec with
    ``/v1`` and one without found no role."""
    assert models.same_server("http://h:8080/v1", "http://h:8080/")
    assert models.same_server("http://h:8080", "http://h:8080/v1/")
    assert not models.same_server("http://h:8080", "http://h:8081")
    assert not models.same_server(None, "http://h:8080")


THINKING = """
models:
  big: {kind: openai, base_url: http://box:8080/v1, model: big, thinking: none}
  plain: {kind: openai, base_url: http://box:8091/v1, model: plain}
steps:
  extract: {model: big}
  ask: {model: big, thinking: high}
  titles: {model: plain}
"""


def test_thinking_is_the_models_unless_the_step_says(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / models.CONFIG_NAME).write_text(THINKING, encoding="utf-8")
    models.reset()
    for var in ("PRAX_EXTRACT", "PRAX_ASK", "PRAX_TITLES"):
        monkeypatch.delenv(var, raising=False)
    extract, ask, titles = (models.resolve(s) for s in ("extract", "ask", "titles"))
    assert extract and ask and titles
    assert (extract.thinking, ask.thinking, titles.thinking) == ("none", "high", None)
    # one server, two runtimes: each sends its own level
    assert models.runtime(extract) is not models.runtime(ask)
    assert models.runtime(extract).thinking == "none"


def test_thinking_reaches_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[dict[str, Any]] = []

    def fake_post(url: str, body: dict[str, Any], key: str | None) -> dict[str, Any]:
        bodies.append(body)
        return {"choices": [{"message": {"content": "x"}}], "usage": {}}

    monkeypatch.setattr(models, "post_json", fake_post)
    for level in ("none", "high", None):
        models.OpenAIRuntime("http://box/v1", "m", thinking=level).chat("s", "u")
    off, high, unset = bodies
    assert off["reasoning_effort"] == "none"
    assert off["chat_template_kwargs"] == {"enable_thinking": False}
    assert high["reasoning_effort"] == "high" and "chat_template_kwargs" not in high
    # a model that says nothing sends nothing: a hosted API may refuse the fields
    assert "reasoning_effort" not in unset and "chat_template_kwargs" not in unset


def test_an_unknown_thinking_level_is_refused(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / models.CONFIG_NAME).write_text(
        THINKING.replace("thinking: high", "thinking: lots"), encoding="utf-8"
    )
    monkeypatch.delenv("PRAX_ASK", raising=False)
    models.reset()
    with pytest.raises(models.ConfigError, match="thinking"):
        models.resolve("ask")
