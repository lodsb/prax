"""The MCP server is a proxy of the door: every tool is one HTTP call, the
process imports no store module, errors come back as {"error": ...}."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from prax import mcp_server, store

EXPECTED_TOOLS = {
    "search",
    "status",
    "health",
    "get",
    "get_chunk",
    "traverse",
    "changes",
    "connect",
    "link",
    "ingest",
    "ingest_file",
    "get_page",
    "write_page",
    "append_page",
    "move_page",
    "rename_page",
    "split_page",
    "ask",
    "promote",
    "domains",
    "set_domains",
    "capture_url",
    "context",
    "documents",
    "maths",
    "melody",
    "sync_project",
    "about",
    "update_section",
    "capture_urls",
    "set_title",
    "references",
    "cited_but_missing",
    "request_reading",
    "why",
    "figure",
    "page_image",
    "where",
}


@pytest.fixture(autouse=True)
def proxied(data_dir: Path) -> Iterator[TestClient]:
    """The proxy talks to a door started on this test's data directory."""
    from prax.api import app

    with TestClient(app) as client:
        mcp_server.configure(client=client, base_url="http://testserver", token="")
        yield client
    mcp_server._door = None


def _data(result: Any) -> Any:
    sc = result.structured_content
    if sc is not None:
        return sc.get("result", sc) if isinstance(sc, dict) and "result" in sc else sc
    texts = [c.text for c in result.content]
    if len(texts) == 1:
        return json.loads(texts[0])
    return [json.loads(t) for t in texts]


def call(name: str, **args: Any) -> Any:
    return _data(asyncio.run(mcp_server.mcp.call_tool(name, args)))


def test_tools_are_exposed() -> None:
    tools = asyncio.run(mcp_server.mcp.list_tools())
    assert {t.name for t in tools} == EXPECTED_TOOLS


def test_the_proxy_imports_no_store() -> None:
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, prax.mcp_server;"
                " print(sorted(m for m in sys.modules if m.startswith('prax.')))"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
        cwd=Path(__file__).resolve().parents[1],
        env={**__import__("os").environ, "PYTHONPATH": "src"},
    )
    loaded = json.loads(out.stdout.replace("'", '"'))
    assert "prax.store" not in loaded and "prax.api" not in loaded
    assert loaded == ["prax.client", "prax.mcp_server"]


def test_ingest_search_get() -> None:
    r = call("ingest", text="mcp hello world", title="m")
    assert r["created"]
    hits = call("search", query="hello")
    assert hits[0]["doc_id"] == r["doc_id"]
    doc = call("get", doc_id=r["doc_id"])
    assert doc["text"] == "mcp hello world"
    page = call("get", doc_id=r["doc_id"], offset=4, max_chars=5)
    assert page["text"] == "hello" and page["truncated"]


def test_get_and_search_are_brief(proxied: TestClient) -> None:
    """What the agent reads leaves out what only the UI reads: the meta's
    histories and the hashes of a document, the ranks and empty fields of a
    hit. The door still answers the UI in full."""
    r = proxied.post(
        "/ingest",
        json={"text": "brief tools read little", "title": "b", "meta": {"lang": "en"}},
    ).json()
    # a history only the door writes, set as its parse would
    con = proxied.app.state.con
    meta = store.get_meta(con, int(r["doc_id"]))
    meta["parse_history"] = [{"extractor": "plain/1"}]
    store.set_meta(con, int(r["doc_id"]), meta)
    full = proxied.get(f"/get/{r['doc_id']}").json()
    assert "hash" in full and "parse_history" in full["meta"]
    doc = call("get", doc_id=r["doc_id"])
    assert "hash" not in doc and "text_hash" not in doc
    assert doc["meta"] == {"lang": "en"} and doc["text"]
    hit = call("search", query="brief tools")[-1]
    assert hit["doc_id"] == r["doc_id"]
    assert not {"score", "fts_rank", "vec_rank"} & set(hit)
    assert None not in hit.values()
    ui = proxied.get("/search", params={"q": "brief tools"}).json()[-1]
    assert "score" in ui


def test_get_unknown_returns_error() -> None:
    assert "error" in call("get", doc_id=999)


def test_search_with_punctuation() -> None:
    call("ingest", text="STFT-based analysis")
    assert call("search", query="STFT-based: (what's) this?")


def test_link_and_traverse(proxied: TestClient) -> None:
    for a, b in [("A", "B"), ("B", "C"), ("C", "D")]:
        r = call(
            "link", src=a, src_type="concept", rel="extends", dst=b, dst_type="concept"
        )
        assert "edge_id" in r
    one = call("traverse", entity="A", hops=1)
    # compact for an agent: the walked end left out, the bookkeeping in why
    assert [e["dst"] for e in one["edges"]] == ["B"] and "src" not in one["edges"][0]
    assert "producer" not in one["edges"][0]
    assert one["left_out"]["edges"] == 0
    full = call("traverse", entity="A", hops=1, full=True)
    assert {(e["src"], e["dst"]) for e in full["edges"]} == {("A", "B")}
    assert full["edges"][0]["producer"] == "agent"
    record = call("why", edge_id=one["edges"][0]["edge_id"])["edge"]
    assert record["producer"] == "agent" and record["ontology_version"]
    assert {"run", "valid_from", "confidence", "source_doc"} <= set(record)
    two = call("traverse", entity="A", hops=2)
    assert [e["dst"] for e in two["edges"]] == ["B"]
    assert [n["name"] for n in two["neighbours"]] == ["C"]
    # an agent's facts come from no document, so no module's walk has them
    assert call("traverse", entity="A", domain="research")["edges"] == []


def test_link_bad_confidence_returns_error() -> None:
    r = call(
        "link",
        src="A",
        src_type="x",
        rel="r",
        dst="B",
        dst_type="x",
        confidence="GUESS",
    )
    assert "error" in r


def test_ingest_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = tmp_path / "note.md"
    f.write_text("granular synthesis from a file", encoding="utf-8")
    # outside the working directory: refused until a root allows it
    r = call("ingest_file", path=str(f))
    assert "outside the roots" in r["error"]
    monkeypatch.setenv("PRAX_INGEST_ROOTS", str(tmp_path))
    r = call("ingest_file", path=str(f))
    assert r["created"]
    doc = call("get", doc_id=r["doc_id"])
    assert doc["mime"] == "text/markdown" and doc["title"] == "note.md"
    assert call("search", query="granular")[0]["doc_id"] == r["doc_id"]


def test_sync_project_plans_then_applies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One call to the door each time: a dry run's plan, then the sync."""
    root = tmp_path / "notes"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "a.md").write_text("# A note\n\nOn filters.\n", encoding="utf-8")
    (root / "main.c").write_text("int main;\n", encoding="utf-8")
    assert "outside the roots" in call("sync_project", root=str(root))["error"]
    monkeypatch.setenv("PRAX_INGEST_ROOTS", str(tmp_path))
    args = {"root": str(root), "name": "notes"}  # call()'s own first is name
    plan = _data(asyncio.run(mcp_server.mcp.call_tool("sync_project", args)))
    assert plan["dry_run"] is True
    assert [(p["path"], p["action"]) for p in plan["plan"]] == [("docs/a.md", "add")]
    assert plan["skipped"]["not a document file"]["count"] == 1
    done = call("sync_project", root=str(root), dry_run=False)
    assert done["name"] == "notes" and done["counts"]["add"] == 1
    assert call("sync_project", root=str(root))["counts"]["unchanged"] == 1


def test_ingest_file_missing_returns_error(tmp_path: Path) -> None:
    assert "error" in call("ingest_file", path=str(tmp_path / "nope.pdf"))


def test_search_reports_kind_and_get_chunk() -> None:
    table = "Table 1: sizes\n\n| part | mm |\n|---|---|\n| bolt | 12 |\n"
    r = call("ingest", text=table, title="t")
    hits = call("search", query="bolt", kind="table")
    assert hits and hits[0]["kind"] == "table" and hits[0]["doc_id"] == r["doc_id"]
    chunk = call("get_chunk", chunk_id=hits[0]["chunk_id"])
    assert chunk["data"]["rows"] == [["bolt", "12"]]
    assert "error" in call("get_chunk", chunk_id=999_999)
    assert "error" in call("search", query="bolt", kind="audio")[0]


def test_page_tools() -> None:
    r = call("write_page", slug="fdn-notes", text="# FDN\n\nAgent text.", kind="topic")
    assert r["created"] and r["revision"] == 1
    page = call("get_page", slug="fdn-notes")
    assert page["text"].startswith("# FDN") and page["author"] == "agent"
    assert (
        call("append_page", slug="fdn-notes", section="More.", heading="Later")[
            "revision"
        ]
        == 2
    )
    assert "Later" in call("get_page", slug="fdn-notes")["text"]
    assert "error" in call("get_page", slug="missing")
    assert "error" in call("write_page", slug="x", text="t", kind="diary")


def test_domains_and_promote_as_the_agent(proxied: TestClient) -> None:
    r = call("ingest", text="a paper about reverb " * 20, title="p")
    assert call("set_domains", doc_id=r["doc_id"], domains=["research"]) == {
        "domains": ["research"],
        "reread": False,
    }
    assert proxied.get(f"/doc/{r['doc_id']}/domains").json()["domains"] == ["research"]
    p = call("promote", doc_id=r["doc_id"], reason="central")
    assert p.get("by") == "agent" or p.get("promote", {}).get("by") == "agent"
    assert "error" in call("promote", doc_id=99_999)


def test_a_client_sees_what_domains_there_are(proxied: TestClient) -> None:
    r = call("ingest", text="a paper about reverb " * 20, title="p")
    call("set_domains", doc_id=r["doc_id"], domains=["research"])
    got = call("domains")
    by = {d["name"]: d for d in got["domains"]}
    assert "core" not in by and by["music"]["opt_in"] and not by["research"]["opt_in"]
    assert by["research"]["documents"] == {"own": 1, "within": 1}
    assert (
        "paper" in by["research"]["self_types"] and "method" in by["research"]["types"]
    )
    assert "art" in got["subjects"]["arts"] and "essay" in got["genres"]["opinion"]
    # a list to choose from, not the ontology: it stays a few kilobytes
    assert len(json.dumps(got)) < 8_000
    one = call("domains", domain="society")
    assert one["relations"]["advocates"]["range"] == ["theory"]
    assert one["types"]["essay"]["description"]
    assert "there are" in call("domains", domain="astrology")["error"]


def test_documents_filter_by_label(proxied: TestClient) -> None:
    a = call("ingest", text="paint on canvas " * 20, title="a")["doc_id"]
    call("ingest", text="solder on copper " * 20, title="b")
    proxied.put(f"/doc/{a}/genres", json={"genres": ["essay"], "subjects": ["art"]})
    assert [d["doc_id"] for d in call("documents", subject="art")] == [a]
    assert [d["doc_id"] for d in call("documents", genre="essay")] == [a]
    assert call("documents", subject="law") == []


def test_ask_returns_the_bundle() -> None:
    call("ingest", text="feedback delay networks make reverberation " * 10, title="r")
    r = call("ask", question="how is reverberation made?")
    assert r["passages"] and r["answer"] is None


def test_unreachable_door_is_an_error_not_a_crash() -> None:
    mcp_server.configure(base_url="http://127.0.0.1:9", token="")
    r = call("search", query="anything")
    assert "error" in r[0] and "not reachable" in r[0]["error"]


def test_context_and_documents_are_compact() -> None:
    a = call("ingest", text="wave digital filters model circuits " * 30, title="WDF")
    b = call("ingest", text="feedback delay networks make reverb " * 30, title="FDN")
    for rel, dst, dst_type in (("cites", "FDN", "paper"), ("uses", "Faust", "tool")):
        call(
            "link",
            src="WDF",
            src_type="paper",
            rel=rel,
            dst=dst,
            dst_type=dst_type,
            source_doc=a["doc_id"],
        )
    ctx = call("context", doc_id=a["doc_id"])
    assert ctx["doc_id"] == a["doc_id"] and ctx["title"] == "WDF"
    assert set(ctx) >= {"summary", "entities", "cites", "cited_by", "similar", "notes"}
    assert [(e["name"], e["rel"]) for e in ctx["entities"]] == [("Faust", "uses")]
    assert [c["title"] for c in ctx["cites"]] == ["FDN"]
    assert "error" in call("context")
    assert "error" in call("context", slug="no-such-page")
    call("write_page", slug="Project Synth", text="# Synth\n\nA build.", kind="project")
    page = call("context", slug="project-synth")
    assert page["title"] == "Project synth" and page["page"]["slug"] == "project-synth"
    rows = call("documents", title="wdf")
    assert [r["doc_id"] for r in rows] == [a["doc_id"]]
    assert rows[0]["source"] is None and rows[0]["tags"] == []
    assert call("documents", tag="project:none") == []
    assert {r["doc_id"] for r in call("documents")} >= {a["doc_id"], b["doc_id"]}


def test_a_door_address_without_its_scheme_is_http() -> None:
    """``PRAX_DOOR=host:8000`` is ``http://host:8000``: written without the
    scheme, every call failed while the server looked connected (the
    first client's feedback, 2026-10-03)."""
    from prax.client import Door, door_url

    assert door_url("192.0.2.7:8000") == "http://192.0.2.7:8000"
    assert door_url(" https://door.example/ ") == "https://door.example"
    assert Door("localhost:8000").base_url == "http://localhost:8000"


def test_documents_say_when_they_came_and_filter_by_it(proxied: TestClient) -> None:
    """``documents`` names when each was added (it read a field the door
    never sent, so it said null) and keeps what came since a date or a
    moment; a since that is neither is refused (2026-10-03)."""
    from prax import mcp_server

    made = mcp_server.ingest("Arrived today. " * 10, title="Fresh")
    link = f"/ui/#doc/{made['doc_id']}"
    assert made["url"].endswith(link)
    assert mcp_server.get(made["doc_id"])["url"].endswith(link)
    assert mcp_server.context(doc_id=made["doc_id"])["url"].endswith(link)
    rows = mcp_server.documents(title="Fresh")
    assert rows and rows[0]["added_at"]
    day = rows[0]["added_at"][:10]
    assert mcp_server.documents(title="Fresh", since=day)
    assert mcp_server.documents(title="Fresh", since="2999-01-01") == []
    refused = mcp_server.documents(since="yesterday")
    assert "a date or a UTC moment" in refused[0]["error"]


def test_status_and_health_through_the_proxy(proxied: TestClient) -> None:
    """``status`` says where a document is; ``health`` says whether prax
    answers at all, with the address it uses, and the worker (AL, 1)."""
    from prax import mcp_server
    from prax.client import Door

    made = mcp_server.ingest("Status. " * 20, title="S")
    got = mcp_server.status([made["doc_id"]])
    assert got["documents"][0]["state"] == "indexed" and "alive" in got["worker"]
    well = mcp_server.health()
    assert well["door"] == "http://testserver" and well["reachable"]
    assert well["token"] == "accepted" and "alive" in well["worker"]

    class Refusing(Door):
        def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
            raise mcp_server.DoorError(401, "token")

    class Away(Door):
        def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
            raise OSError("connection refused")

    mcp_server._door = Refusing("door.example:8000")
    refused = mcp_server.health()
    assert (
        refused["token"] == "refused" and refused["door"] == "http://door.example:8000"
    )
    mcp_server._door = Away("door.example:8000")
    away = mcp_server.health()
    assert away["reachable"] is False and "refused" in away["error"]


def test_the_roots_default_to_the_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    """From a subfolder, a sibling subproject is in reach: the roots are the
    git repository of the working directory (the first client, O1)."""
    repo = Path(__file__).resolve().parents[1]
    monkeypatch.delenv("PRAX_INGEST_ROOTS", raising=False)
    monkeypatch.chdir(repo / "tests")
    assert mcp_server.ingest_roots() == [repo]


def test_health_tells_a_refused_token_from_a_route_not_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from prax.client import DoorError

    said = call("health")
    assert (
        said["token"] == "accepted"
        and "door_commit" in said
        and "client_commit" in said
    )
    for status, token in ((401, "refused"), (403, "accepted")):

        def answer(path: str, params: Any = None, status: int = status) -> Any:
            raise DoorError(status, "no")

        monkeypatch.setattr(mcp_server.door(), "get_json", answer)
        got = call("health")
        assert got["token"] == token
        assert ("older than the client" in got.get("error", "")) == (status == 403)


def test_a_reading_is_asked_and_the_text_is_searchable_meanwhile() -> None:
    """``request_reading`` asks a reading by name (O4); while it waits, a
    document that has its text says ``searchable`` (O3)."""
    r = call("ingest", text="a scanned thesis, read badly " * 20, title="thesis")
    asked = call("request_reading", doc_id=r["doc_id"], extractor="formulas")
    assert asked["state"] == "requested"
    bad = call("request_reading", doc_id=r["doc_id"], extractor="nonesuch")
    assert "extractor must be one of" in bad["error"]
    row = call("status", doc_ids=[r["doc_id"]])["documents"][0]
    assert row["state"] == "reading" and row["searchable"] is True


def _pdf(pages: int) -> bytes:
    import pymupdf

    doc = pymupdf.open()
    for n in range(pages):
        doc.new_page().insert_text((72, 72), f"page {n + 1} of a scan")
    return bytes(doc.tobytes())


def test_a_client_looks_at_a_page_and_a_figure(proxied: TestClient) -> None:
    """A scan's page and a figure come back as pictures the client's model
    sees (MCP image content); what has no picture says why."""
    pytest.importorskip("pymupdf")
    from prax import store
    from prax.store.base import _archive_bytes

    con = proxied.app.state.con
    scan = int(store.register(con, _pdf(2), mime="application/pdf")["doc_id"])
    args = {"doc_id": scan, "page": 2, "width": 400}
    got = asyncio.run(mcp_server.mcp.call_tool("page_image", args))
    image = got.content[0]
    assert image.type == "image" and image.mime_type == "image/png"
    assert call("page_image", doc_id=scan, page=3) == {"error": "no page 3: it has 2"}
    note = int(store.ingest_text(con, "a note " * 40, title="n")["doc_id"])
    assert "not a PDF" in call("page_image", doc_id=note, page=1)["error"]
    import pymupdf

    with pymupdf.open(stream=_pdf(1), filetype="pdf") as doc:
        png = doc[0].get_pixmap(dpi=20).tobytes("png")
    ref = _archive_bytes(png)  # a filed picture, as a scan's crop is
    line = f"![the response curve](figure:{ref})"
    text = "\n\n".join(["A chart below.", line, "More of it. " * 20])
    shown = int(store.ingest_text(con, text, title="with a figure")["doc_id"])
    got = asyncio.run(mcp_server.mcp.call_tool("figure", {"doc_id": shown, "ref": ref}))
    assert got.content[0].type == "image"
    assert got.content[0].mime_type == "image/png"
    # a figure the document's text does not show is not served under it
    assert "error" in call("figure", doc_id=note, ref=ref)


def test_where_names_a_files_places_and_keeps_its_answer_small(
    proxied: TestClient,
) -> None:
    digest = "ab" * 32
    entries = [
        {"path": f"copies/{i}.wav", "size": 10, "mtime": 0, "sha256": digest}
        for i in range(14)
    ]
    proxied.post("/places", json={"root": "nas", "entries": entries})
    got = call("where", hash=digest, limit=5)
    assert got["copies"] == 14 and len(got["places"]) == 5 and got["left_out"] == 9
    assert "error" in call("where", hash="cd" * 32)


def test_get_takes_a_pointer(proxied: TestClient) -> None:
    """``get`` by ``prax:<slug>`` (AU step 3): the page it names, and the
    pointer said back for a link meant to last."""
    con = proxied.app.state.con
    page = store.write_page(con, "pointer-notes", "# Pointer notes\n\nKept.\n")
    doc = call("get", doc_id="prax:pointer-notes")
    assert doc["id"] == page["doc_id"] and doc["pointer"] == "prax:pointer-notes"
    assert "error" in call("get", doc_id="prax:no-such-page")


def test_about_reads_a_project_register(proxied: TestClient) -> None:
    """``about`` (AU step 4): the register's questions on a subject, open
    first, by one call to the door; a project there is not is an error."""
    reg = (
        "# Open questions\n\n## Open\n\n"
        "### Is the clock stable?\n- status: open\n- test: a night's log\n\n"
        "## Answered\n\n"
        "### Does the clock drift when warm?\n- status: answered 2026-11-01\n"
        "- answer: no\n\n"
    )
    raw = reg.encode()
    got = proxied.post(
        "/projects/sync",
        json={
            "remote": "github.com/synth/clocks",
            "prefix": "",
            "name": "clocks",
            "dry_run": False,
            "files": [
                {
                    "path": "OPEN.md",
                    "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "text": reg,
                }
            ],
        },
    )
    assert got.status_code == 200, got.text
    out = call("about", project="clocks", question="what about the clock?")
    assert [q["state"] for q in out["questions"]] == ["open", "answered"]
    assert out["questions"][0]["says"] == "test: a night's log"
    assert "error" in call("about", project="no-such-project", question="x")
