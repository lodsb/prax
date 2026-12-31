# Using prax from scripts, agents and other tools

Everything in prax goes through one HTTP service, the door. The web UI,
the `prax` command, the browser extension and the MCP server are all
clients of it, and so is anything you write. There is no second API and
no way in through the database file.

This page is the practical side: the shapes of the calls, a few working
recipes, and the contracts a tool can rely on. What the endpoints
return in detail is in `docs/ui.md`. The reasoning is in
`docs/architecture.md`.

## Pointing at a door

    export PRAX_DOOR=http://127.0.0.1:8000     # or the board on your network
    export PRAX_TOKEN=…                        # when the door asks for one

The `prax` command takes `--door` and `--token` too, so one shell can
talk to the laptop's store and the next to the one in the hall
cupboard. A door on loopback without a token answers loopback only.
Over a network it wants `Authorization: Bearer …`.

## From a shell

Every command that reads prints JSON with `--json`, so the library is a
few lines of shell away from anything:

    # the ten documents a query finds, as a table
    prax search --json "wave digital filter" -n 10 \
      | jq -r '.[] | [.doc_id, .title] | @tsv'

    # what the papers about one method cite, counted
    curl -s -H "Authorization: Bearer $PRAX_TOKEN" \
      "$PRAX_DOOR/traverse?entity=antiderivative+antialiasing&hops=1" \
      | jq -r '.[] | select(.source_doc) | .source_doc' | sort -u \
      | while read -r id; do
          curl -s -H "Authorization: Bearer $PRAX_TOKEN" \
            "$PRAX_DOOR/doc/$id/context" | jq -r '.cites[]?.title'
        done | sort | uniq -c | sort -rn | head

    # what came in today
    curl -s -H "Authorization: Bearer $PRAX_TOKEN" \
      "$PRAX_DOOR/documents?limit=50" \
      | jq -r --arg day "$(date +%Y-%m-%d)" \
          '.items[] | select(.added_at | startswith($day)) | .title'

    # has anything changed since the last run?
    curl -s -H "Authorization: Bearer $PRAX_TOKEN" "$PRAX_DOOR/changes"

`GET /changes` returns a stamp that moves whenever the store did. Keep
the last one in a file, and a cron job can work only when there is
work. The UI polls exactly this.

## The endpoints a tool wants

| Call | What it gives |
|---|---|
| `GET /search?q=…&limit=&doctype=&domain=&kind=&published_since=&published_before=&include_stale=` | compact hits: document id, chunk id, title, a snippet, which side found it, and `published` (the document's date, as precise as its source) where it has one. Stopwords and the entries of reference lists are left aside; `kind=reference` searches those on purpose. A `published_` filter (`2019`, `2019-07`, `2019-07-03`) leaves undated documents out. A document no longer current carries `stale` (state, since, `replaced_by`) and ranks a few places lower, unless `include_stale`. With `brief` (what an agent asks for) each passage hit has `cite`: `#doc/N?chunk=M&find=…`, the words chosen by the door from the passage so that the link survives a re-chunk |
| `GET /get/{id}?offset=&max_chars=` | one document as a window, with `text_len` so you can page. A retired document that another replaced carries `current`: `{doc_id, title, hops}`, the end of the chain of replacements (`store.current_of`), so a link to a note two syncs old still finds the note |
| `GET /chunk/{id}`, `GET /doc/{id}/chunks` | one addressable region, or all of a document's: text, kind, heading path, page, and `data`. `data` holds a table's grid, a figure's reference, an equation's LaTeX, or a reference entry's number, surnames, year and title, with `cited` (the library document it cites, the score, how) once matched |
| `GET /doc/{id}/references` | a paper's reference list, an entry each: number, title, authors, year, DOI or arXiv id as printed, and `in_library` (the document it cites) or `links` (doi.org, arxiv.org) |
| `POST /references/missing {doc_ids \| tag \| project \| page, limit}` | what a set of papers cites that the library lacks, ranked by how many cite it, each with `cited_by` and `links` |
| `POST /doc/{id}/reading {extractor, mode}` | a reading asked for by name: `pymupdf4llm-ocr`, `vision-pages`, `marker`, `docling`, `formulas`… (the `request_reading` tool) |
| `GET /doc/{id}/context` | what places a document: summary, entities, citations both ways, `linked` (its edges to and from other documents, `out` and `in`: links, supersedes, invalidates), similar documents, its pages and projects |
| `GET /traverse?entity=…&hops=1&as_of=` | the graph around a name: `edges`, every edge with its evidence and producer, and `support` (how many documents state the same fact) where it is more than one. `as_of` (a date or a UTC moment) walks what the graph held then. `entity=doc:N` walks from a library document. `compact=true` leaves each edge's bookkeeping (producer, run, ontology version, record time) to `GET /edge/{id}/why`, whose `edge` holds it, and leaves out the end that is the entity walked: about half the size, and the MCP tool's default. `entity` in the answer is the name walked, and `resolved_from` the name asked where they differ ("physical modelling" walks `physical modeling`). An edge whose source says when the fact holds in the world carries `world_from`/`world_to` and their precision |
| `GET /traverse?entity=…&hops=2` | and `neighbours`, the ideas those documents are also about, ranked by how many say so, with `left_out` |
| `GET /graph/connect?a=&b=` | how two things are connected: the best sound paths, each hop with its relation, the documents behind it, one of them and its quote; `relations`, `max_hops`, `as_of`, `weak` |
| `GET /graph/changes?since=&until=&entity=&rel=&domain=&world=&corrections=` | what changed in a period: on record time the facts prax came to hold and stopped holding (re-readings left out), with `world=true` what began and ended in the world as the sources state; counts by relation and the newest facts. A repair's corrections are counted as `corrected` and listed only with `corrections=true` |
| `GET /edge/{id}/why` | what a derived (`rule:…`, INFERRED) edge follows from: the stated facts of its chain (`premises`). Also the facts it disagrees with (`conflicts`), the edge that corrects it (`corrected_by`) or those it corrects (`corrects`), and where its quote stood in its text and whether it stands there still (`place`, `store.evidence_place`) |
| `GET /entities?q=` | names, types, how connected each is |
| `POST /ask {question, steps, stream}` | passages and graph facts, and an answer with citations when the host has a model (`docs/ask.md`) |
| `POST /questions {result, options}` | keep an ask's result as a standing question: a page asked again when the library learns something about it |
| `GET /questions` | each standing question with what is new for it: the question pages first, then the ask blocks of other pages as `slug#id`. A row carries `held` when a hand edited the block's interior and `asking` while the pass has it in hand |
| `POST /questions/run {slug, force, briefing, release}` | ask again what is due, as a job. `slug` may name a page or a block. `release` answers a held block anew. `briefing` writes the day's page after |
| `GET /page/{slug}` | the page with its text, revisions, `lifecycle` (`stale` when a document it links, annotates or synthesizes is no longer current, with `stale_sources` naming each and its replacement; else `active`) and `blocks`: each ask block with its state, and `asking` naming the blocks the pass is answering right now (`asking_page` for a question page). An ask block is `<!-- prax:ask id=q1 "…" -->` … `<!-- /prax:ask id=q1 -->` in any page's text (`docs/ask.md`, "Ask blocks") |
| `PUT /page/{slug}/section {heading, text}` | the body under one heading replaced, or the section added when the page has none (`section`: replaced or added): a status an agent keeps current. A person's section is a 409 unless `force`; one holding an ask block a 400 |
| `PUT /page/{slug}`, `POST /page/{slug}/append` | a Markdown page, or a section appended to one. A page saved with a block not yet answered starts the pass for it and answers `job` |
| `POST /ingest`, `/ingest/file`, `/ingest/url` | text, a file, or a URL for the door to fetch; `POST /ingest` and `PUT /page/{slug}` take `sensitivity: personal`, behind the wall from the start |
| `POST /ingest/url` refused by the site | a 401/403/429, a bot check or a certificate the server cannot verify is kept for the browser extension: 202 `{queued_for_extension, request, error}`, not a 502 |
| `GET /captures/requests?state=waiting`, `POST /captures/requests/{id} {doc_id \| error \| drop}` | what the extension fetches with the person's session, and what became of it: the document (which then takes the request's title and domains), a failed try (failed for good after three), or given up |
| `POST /ingest/urls {items: [{url, title, domains}]}` | up to 20 URLs fetched at once, `results` one per URL in order: the capture, or `error` with its `status`; one failure never fails the others |
| `PUT /doc/{id}/title {title, by}` | a document's title, the old one kept in `meta.title_history` and its entity following |
| `POST /projects/sync {files, remote, prefix, name, domains, include, exclude, auto_sync, dry_run}` | a project's documents, as `prax.client.project_files` reads them from a working copy: the plan (each path add, refresh, unchanged, moved or skip and why; what is gone) and, with `dry_run: false`, the sync. Keyed by the git remote and the path; the settings are kept in prax after the first sync. A changed file is a new document (its id is its bytes); the one before is retired with `meta.retired.of` naming it, and `GET /get` of the old id says `current`. The administrator's token only |
| `GET /projects?remote=&prefix=` | every project's manifest, or the one of a working copy (what the session-end hook asks) |
| `POST /link` | one edge, with its evidence and your name as producer. Either end may be `doc:N`, a library document, which brings its own name and type (`supersedes`, `invalidates`, `links_to` between two documents); `evidence` is a quote, and a chunk id in its place is refused. `world_from`/`world_to` (a date, or `unknown` for an end nobody dates) say when the fact holds in the world. An edge is never changed or deleted afterwards: a correction ends it and links anew |
| `GET /documents?tag=&domain=&doctype=&published_since=&published_before=` | the library filtered, newest first |
| `POST /maths {op, a, b, notation, args}` | one operation of the maths pack's calculator; a 404 on a host whose `packs:` does not name `maths` |
| `GET /melody?figure=&intervals=&limit=` | the figures of notation whose tune holds a figure's (`figure`, a chunk id) or a run of intervals in quarter tones (`4,3,3`; 64 at most), best first with a `score` from 0 to 1; only figures the music pack's `notation` step has read |
| `GET /stats`, `GET /jobs`, `GET /changes` | what the store holds, what is running, whether anything moved |

Responses are small on purpose: snippets and ids, never whole
documents. A model's context stays cheap, and a script pages through
what it needs.

## From an agent

An agent gets everything above and nothing more. There is no second
API and no privileged path. `prax.mcp_server` puts the same door in
front of any MCP client as tools. Reading: `search`, `get`,
`get_chunk`, `context`, `documents`, `references`, `cited_but_missing`,
`melody` (figures of notation by their tune), `status` and `health`. The graph: `traverse`, `connect`, `changes`,
`why` and `link`. Asking: `ask`, `maths` and `about` (a project's
open questions on a subject). Pages: `get_page`,
`write_page`, `append_page`, `update_section`, `move_page` and
`rename_page`. Bringing documents
in: `ingest`, `ingest_file`, `capture_url`, `capture_urls` and
`sync_project`. Filing: `domains` lists the ontology modules a document
can be read against, each with what it is for and how many documents it
holds, and the genre and subject labels `documents` filters by
(`GET /domains`, and `GET /domains/{name}` for one module's types and
relations); `set_domains` chooses. Asking for work: `promote`, `set_title`
and `request_reading`. Two answer with a picture: `figure` (a figure
line's image) and `page_image` (a page of the original PDF, for a scan
read by OCR). `EXPECTED_TOOLS` in `tests/test_mcp.py` is the list. It is
a proxy: one HTTP call per tool, no logic of its own. The door's handlers are the whole contract, and an
agent can do nothing a script could not. Two tools read the agent's
machine rather than the door. `ingest_file(path)` uploads a local file,
and `sync_project(root)` sends a working copy's tracked notes. Both
read under the server's working directory only, or under the roots
`PRAX_INGEST_ROOTS` names (paths separated by the OS path separator). A page in the library can ask the model for a file; the
roots say what it may have.

    PRAX_DOOR=http://127.0.0.1:8000 PRAX_TOKEN=… python -m prax.mcp_server

Two things make an agent's work safe to keep beside your own:

- **Everything is addressable.** Document ids, chunk ids with character
  ranges, entity names, page slugs. An answer can point at the lines it
  came from.
- **Everything written carries its producer.** An edge says which
  model or person wrote it, from which document, under which ontology
  version, with the sentence it was read from. A whole run can be
  retired later without touching anyone else's work. A model never
  overwrites a person's page; it appends.

The ontology is the schema a workflow can trust. It is typed,
versioned, stamped on every edge, and written by hand in
`ontology/core.yaml` and the packs' modules
(`src/prax/packs/<pack>/*.yaml`, `docs/packs.md`). Every recipe `calls_for` its ingredients and every
build is `made_with` its parts, so a shopping list for three recipes
is a traversal, not a prompt.

A worked example: `clients/claude-plugin/` packages the MCP server for
Claude Code with a skill and a few commands
(`docs/claude-workflow.md`). Nothing in the library depends on it. Any
MCP client, or plain HTTP, reaches the same tools.

## Adding a source

An importer is a reader that yields items: either a document of its
own with a key and a version, or a link for the door to fetch.
`prax.importers.feed.run` sends them through the door and skips what
the library already holds. The GitHub, chat-export and links importers
are one file each. `docs/sources.md` lists what exists and what would
fit.

The drop folder takes anything a parser can read. A subfolder names
the ontology module to read it against. The browser extension posts
what a browser can see, including pages behind a login, as a
self-contained snapshot.

## What you can rely on

- **One writer.** The door is the only process that writes; every
  client is HTTP. Nothing you run can corrupt the store by racing it.
- **The originals are never derived.** They sit in `archive/` under
  their SHA-256. Everything else is a model's or a parser's work over
  them: text, chunks, vectors, edges, summaries, figure readings. It is
  kept so it need not be repeated, and it can be made again from the
  originals alone.
- **Formats you can leave with.** One SQLite file, a folder of
  originals named by hash, Markdown pages, YAML ontology modules.
- **Nothing is spent without being asked.** A worker refuses a paid
  model unless the command said so. The door only ever asks for
  readings a local model can do.
