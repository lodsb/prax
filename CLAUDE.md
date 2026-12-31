# prax — personal research knowledge base

Successor to the "zoetrope" external-disk store. A self-hosted
knowledge base (PDFs and web snapshots) with hybrid search, a small
knowledge graph, and a Claude/MCP agent interface. It runs on a
Raspberry Pi or N100 home server reachable over a private network (the
LAN, any VPN; Tailscale is one example). Sources: a Zotero library,
browser tabs sent from an extension, a drop folder (`docs/sources.md`).

## Architecture invariants (do not violate without updating this file)

Each says what kind of thing it is, because that decides what can catch a
breach. **checked**: a test in the suite fails (`tests/test_invariants.py`).
**enforced**: the code path makes it true, so breaking it means changing
that path. **measured**: only a number says, and a number nobody takes is
a wish — invariant 6 was breached for months because "keep responses
small" is not a property of the code, and `traverse` answered 3.4 MB with
no test that could have failed. **chosen**: a standing decision with a
revisit threshold, under "Decision thresholds" below.

1. **SQLite is the canonical store.** *(chosen)* One database file
   (`data/prax.db`). It holds FTS5 for BM25 and a plain `edges` table
   for the graph. `chunk_embeddings` is the record of which chunk has a
   vector from which model. `documents_fts` plus `document_embeddings`
   hold the document-level retrieval field (title, kind, summary).
   `pages` and `page_revisions` hold the wiki pages, which are
   documents too. WAL mode is always on. The vectors themselves live in
   two usearch HNSW files per model next to the database:
   `data/vectors-<model>.usearch` keyed by chunk id and
   `data/vectors-doc-<model>.usearch` keyed by document id, and the
   faces' in `data/vectors-face-<model>.usearch` keyed by face id (128
   numbers, plan item AT; `faces.vector_model` is its record). The serving
   path memory-maps them. Each has a small writable delta file beside
   it (`…delta.usearch`) that takes new vectors. A merge folds the delta
   into the main file: the merged file is built beside it outside the
   index lock and swapped in under it. Nothing else lives outside
   SQLite. No Postgres, no Neo4j, no server databases.
2. **Files are content-addressed.** *(enforced, partly checked)* Originals (PDFs, HTML snapshots)
   live at `data/archive/<sha256[:2]>/<sha256>`, or at a place: a root
   named in `prax.yaml` (`places.roots`, mapped per host) and a path in
   it, recorded with the file's hash in the `places` table (migration
   49, plan item AQ, `docs/media-by-reference.md`). A referenced
   original (`documents.held` 0: a recording or a picture a crawl with
   `--reference` saw, `places.reference`) is never copied into the
   archive, so no backup holds it.
   `store.original_file` is the one answer to where an original is read
   from. The hash is also the document's global id, what it is called in
   another library; an entity and a page carry a minted one, `gid`
   (migration 64, plan item AP, `docs/global-ids.md`), and an edge's is
   computed from its document's hash, relation and ends. The database stores metadata and the hash only. Never store blobs in SQLite. The document
   hash is the sha256 of the **original bytes**, never of extracted
   text. Parsed text is its own content-addressed artifact
   (`documents.text_hash`). Chunks are a disposable index derived from
   it and may be rebuilt at any time.
3. **One door.** *(checked)* All mutations, and every read of prax's tables, go through `prax.store`, which the
   FastAPI app in `prax.api` uses. Capture inboxes, importers, cron jobs
   and the MCP server are all clients of that layer. No module writes to
   SQLite directly except `prax.store`, and none reads it either: a
   question about the library is a store read (the Zotero importer
   reads Zotero's copy, not these tables). Ingest is two steps: `register`
   archives the original and inserts the row; `index_text` stores the
   text artifact, chunks it and indexes it in FTS. Parsers call
   `index_text`. `ingest_text` composes both for plain text. The store
   is a package of ten modules, in this order: `base`, `documents`,
   `retrieval`, `graph`, `pages`, `jobs`, `summary`, `repair`,
   `maintain`, `backup`. Its `__init__` re-exports every public name,
   so a caller outside the store writes `store.<name>` and never imports a
   submodule; a part's private helpers (`_serialized`, `rows_in`) stay in
   the package that holds them (`store.base._serialized`). Inside
   the package, a module imports only from the ones before it in that
   order. At the top of a module the store imports only what is below
   it (config, `errors`, the packs' manifests, `text`, `ml`,
   `graph.ontology`); a
   pass that needs a
   step's logic calls up inside a function (`tests/test_invariants.py`).
   A module past two thousand lines becomes a package of parts
   with an `ORDER` of its own, a part importing only from the parts
   before it: `base` (common, locks, endings, nodes, wall, indexes,
   schema, tokens), `documents` (meta, places, text, library, domains,
   genres, readings, photos, recordings, reads), `graph` (edges, decisions, labels, languages, lookups,
   context, views, communities, traversal, rules, paths, geo, events, people, naming, faces, versions, pictures, imports, citations, schemaorg), `retrieval` (knobs, compounds, query, legs,
   vectors, fusion, similar, faces), `pages` (texts, pointers, tree, reads,
   writes, moves, splits, projects) and `repair` (common, graph, documents, cleanup, ailments). A switch a test turns is an attribute of a package's
   one settings object (`retrieval.knobs`), read at call time: a flag
   set on the package would not reach the part that reads it.
4. **Single writer.** *(enforced)* The service process, the door, is the only
   writer. The recurring passes (parse, titles, extract, embed, and the
   likely tier of entity resolution) are done by workers. A worker
   fetches work and posts results through the door (each step is one
   object in `prax.steps`, its door half and its worker half together;
   `prax.work` is the protocol they share, `prax.worker` the worker,
   `scripts/work.py` runs it) and never opens the database. The door consumes its own drop
   folder and holds the vector delta indexes. Inside the door, reads
   use a connection per request thread and never take the store's lock
   (`store.base._reading`: a WAL snapshot and the busy-retry only). Writes
   go one at a time behind the lock (`store.base._serialized`). The one
   shared connection, which serves the change stamp, has a lock of its
   own. The index views and deltas are behind `_INDEX_LOCK` for the
   milliseconds a search or an add takes. The MCP server is a proxy of
   the door too (invariant 5). The maintenance passes are jobs on the
   door: `prax maintain`, `prax resolve`, `prax import citations`,
   `prax heal`, `prax backup`. The importers are clients (`prax import`,
   one request per document). *Known deviation:* the adjudicated tier
   of entity resolution (`resolve_entities.py --adjudicate`) and the
   measurement scripts (`eval_retrieval.py`, `eval_references.py`,
   `eval_confidence.py`, `eval_genres.py`, `eval_regions.py`, `eval_latex.py`,
   `eval_paths.py`, `eval_venues.py`, `eval_swaps.py`, `eval_dates.py`,
   `eval_followups.py` (through `prax.store`, so on a copy only),
   `eval_quality.py`, `eval_faces.py`, `eval_events.py`, `eval_melody.py`,
   `bench_world_dates.py`,
   `compare_extractors.py`, `bench_extractor.py`,
   `make_zotero_fixture.py`, `prax bench` (`prax.bench`, through `prax.store`
   on a copy only: it refuses the supervisor's data directory),
   `make_facts.py` (its question sets, on a copy too), and
   `check_private.py`, the pre-commit guard
   against the owner's private data; the eval scripts and the guard
   read-only)
   still open the file.
   WAL, a 30 s busy timeout and a retry with rollback in
   `store.base._serialized` are the safety net for those, not a mechanism to
   rely on.
5. **The MCP server is a thin proxy.** *(checked)* `prax.mcp_server` exposes tools
   that each make one HTTP call to the door (`prax.client`, `PRAX_DOOR`,
   `PRAX_TOKEN`). It imports no store module, opens no database and
   contains no business logic. The door's handlers are the contract.
6. **Agent-shaped endpoints.** *(measured)* `search` returns compact snippets and
   ids, never full documents (for an agent, each passage hit also carries
   `cite`, a link with words of it no other passage holds: some 45 bytes on
   a hit of about 300, measured 2026-10-04); asked with `regions`, it opens with the
   region of the library its hits live in, a few dozen bytes
   (`store.regions_of`). `get` fetches one record fully but accepts
   an offset and a character limit. `traverse` expands 1–2 hops, and the
   two are not the same kind of answer: `edges` is the first hop, every
   fact the entity carries with its evidence, and `neighbours` is the
   second, a ranked map of what the documents around it are also about —
   never landing on a document, ranked by how many documents separately
   say so, capped per type, with `left_out` counting what did not fit
   (`graph:` in prax.yaml; `docs/eval/traverse-neighbourhood-2026-09-25.md`
   measured why: 3.4 MB to 76 KB). A name is not an identity: one that
   reaches several things (apple the ingredient and the company, a paper
   and the concept it is named after) walks one, the one of `type` or
   else the most connected, and `senses` names them all (`store.senses`).
   `community` names the region of the library the entity is in, and the
   part of it (`docs/communities.md`): a few dozen bytes.
   `connect` answers how two things are connected with the two or three
   best paths, each hop with its relation, documents and quote, about
   2 KB; only sound ones (`paths.SOUND`), and "no sound connection" when
   there is none (`store.connect_entities`, stage AM).
   Keep
   responses small; Claude's context is the scarce resource.
7. **Pi-class hardware target.** *(measured)* No dependency that needs more than
   1 GB of resident RAM in the serving path. Parsing (Docling) and
   embedding run as batch jobs, never inline in a request.
8. **Graph edges are evidence, not truth.** *(enforced)* Every edge carries
   `confidence` (EXTRACTED, INFERRED or AMBIGUOUS), `source_doc`,
   `ontology_version`, `producer` and `run` (which model, importer or
   person wrote it, in which batch or pass; a model's producer names the
   version of its prompt after it, `/prompt1`, `extraction.PROMPT_VERSION`),
   and two times. Record
   time is `valid_from` and `valid_to` (and `ingested_at`): when prax wrote the edge and
   when a later reading ended it (`store.held_at` says which edges were
   held at a moment; `traverse(as_of=)`; `store.changes` what was
   written and ended in a period, the edges' half `graph.edges._changed_between`). World time is `world_from` and
   `world_to` with their precision (migration 36): when the fact holds
   in the world, as its source states it, and only where it does;
   migration 47's triggers hold a date and its precision together.
   The `worlddates` step reads them from the sentences that date a fact,
   each judged against its sentence (`prax.graph.worlddates`). A walk at a
   world date keeps what holds then and the undated facts
   (`store.held_in_world`; `traverse(world_at=)`, `connect(world_at=)`).
   An undated fact says when its document appeared (`stated`, in
   `traverse`), which is not when it holds. Its quote keeps where it
   stood: its range in the text artifact it was read from and that
   text's hash (migration 48), written once, so a re-read says whether
   it still stands there (`store.evidence_place`, in `why`). A quote
   looked for and not found may be placed once in that same text by a
   later matcher (`quotes.VERSION`, `evidence_looked`, migration 71). A
   quote that cannot carry its fact (a model's note, a contents line, a
   negation; `prax.text.evidence`) goes to the review queue, not the graph.
   Enrichment invalidates edges by setting `valid_to`; it never deletes
   them, and the database refuses a delete or a change to an edge's
   fact (migration 35's triggers).
   An edge is one reader's assertion; a fact is what the live edges
   state, a relation between two canonical entities, derived under the
   current entity resolution and never stored (`docs/one-edge-per-fact.md`).
   A writer asks whether its own source states a fact already
   (`store.find_edges` with `source_doc`, under any name of its things),
   so a second document's statement is its own edge, and a read that lists
   facts lists each once with its sources (`store.graph.edges.as_facts`).
   Provenance is a column on the fact, never an edge in the graph.
   Upgrading a producer's work is `retire_run` plus a new pass. A repair
   that ends edges records them (`edge_endings`, migration 44), so
   `restore_run` undoes it whole: its own edges ended, what it ended
   stated again as new edges, and what held an ended edge's id (a live
   derivation's premise, an open conflict, a face's answer, an import's
   held edge) moved onto the new one. A retirement is undone the same
   way: `retire_document` ends its edges under `meta.retired.run` and
   `unretire_document` states them again. `unmerge_run` ends the edges
   its round wrote. A repair that ends an edge and writes its correction says
   which corrects which (`edge_endings.corrected_by`, migration 46;
   `why` shows it both ways).
9. **The ontology is small, versioned and modular.** *(enforced)* Entity and
   relation types live in YAML modules, one per domain: `core.yaml` in
   `ontology/`, and every domain's module in its pack
   (`src/prax/packs/<pack>/`, `docs/packs.md`), composed on every host.
   `core.yaml` holds the shared types (person, organization, document,
   place, event, work, concept, tool) and the relations every kind of
   document and organization shares (`authored_by`, `published_by`,
   `part_of`, `located_in`, `affiliated_with`, `developed_by`), and
   what one document says of another (`links_to`, `supersedes`,
   `invalidates`; core 4, 2026-10-04), and where a picture was taken
   (`taken_in`, from its GPS position; core 5, 2026-10-26) and the event
   a person grouped it into (`recorded_at`; core 6, the same day), and the
   person a picture shows and the event a person was at (`depicts`,
   `attended`; core 7, 2026-10-27), and the work a document is a version
   of (`example_of`; core 8, 2026-10-28, plan item AS). A bump that only adds what a
   module accepts moves the extraction stamps by migration (18, 26, 39)
   instead of making every document due again.
   `research.yaml` holds papers, methods, claims and pages.
   `studio.yaml` holds gear and its manuals, datasheets, schematics and
   articles, with `electronics.yaml` (what a circuit is made of: a
   schematic's parts, what kind of part each is, its package) on top of
   it. `craft.yaml` holds what making shares, with `kitchen.yaml`
   (recipes) and `workshop.yaml` (builds) on top of it.
   `computing.yaml` holds software on top of studio: a program is a
   device and a library a component, so studio's relations hold for
   them. `society.yaml` holds theories, polities, laws and essays, and
   no rule assigns it yet. A family module comes later. `prax.graph.ontology` loads and composes the modules. Names
   are unique across modules. A subtype passes wherever its parent is
   allowed. A module's `description` says what it is for, which is what a
   client that files a document chooses by (`GET /domains`, the MCP tool
   `domains`). Aliases map what a model says to the canonical name and
   never shadow a declared one. A module's `self_types` say what the
   document being extracted may be. The composed version
   (`core9+computing2+craft2+electronics1+kitchen2+music4+research11+society2+sound2+studio6+workshop2`) is what
   `store.link` validates against and stamps on every edge. The plain
   numbers of the single file before the modules ("0" to "5") were restated
   as the research module's (migration 72). A module may be `opt_in`:
   read only where a document's domain set names it (the music pack's
   `music.yaml` and `sound.yaml`). A document
   carries its domain set in `meta.domains`, the modules it is read
   against; none means every module that is not `opt_in` nor built on
   one (`Ontology.for_domains(None)`, the version without `music4` and
   `sound2`). It is extracted against that
   subset and stamped with the subset's version (`core1+family1`).
   A relation says what follows from it (`transitive`, `symmetric`,
   `functional`, `inverse_of`, `kind`, and `chain`, two relations it
   follows from: `attended` is `[~depicts, recorded_at]`) and a type or relation its
   standard names (`same_as`: `schema:author`, `skos:Concept`); none of
   it bumps a version, and `ontology.lint` refuses a contradiction at
   load. The rule pass (`store.derive_rules`) writes INFERRED edges with
   their premises (`edge_premises`) in the nightly `prax maintain`, and
   stands on and derives no fact its names doubt (`Ontology.check_names`: a
   backwards `part_of`, a `specializes` of its own type; stage AN). A chain may stand on
   two premises of one document of any sensitivity, and its fact is then
   sourced to that document, so the wall hides it with the document. Two facts of a
   functional relation that cannot both hold are kept beside the edges
   (`edge_conflicts`, the `conflicts` pass), shown as `disputed` by
   `traverse` and listed by `why`; no fact is ended for it.
   A type says with `naming:` whether its names are `proper` (one
   particular thing: a person, a publisher, a product, a title, the same
   string in every language) or `common` (a kind of thing, which every
   language has its own word for). The nearest declaration wins, so a
   subtype may differ from its parent either way, and a type that says
   nothing and inherits nothing is proper. It tells the vocabulary pass
   which entities it may translate and fold across languages; it says how
   names behave rather than what types exist, so it bumps no version and
   re-extracts nothing.
   The words that say what a name *is* — which terms mean an
   organization, which name a type, which are not names at all, which
   end of a `part_of` is the part (`ontology.part_of_suspect`) — are
   `ontology/lexicon.yaml` beside the modules, not patterns in the
   module that reads them. A cue is a stem or a whole word, it changes
   what a typing rule guesses and never what the ontology accepts, and
   the loader keeps the file out of the composed modules so it cannot
   join the version string. A pack adds sections of its own in its
   `lexicon.yaml` (research's venue words, craft's ingredient words per
   language; `ontology.lexicon().section`), and a relation says in its
   module how strongly it connects for a path (`strength:`).
   What "the same thing" means for two entities is
   `ontology/sameness.yaml` beside it, in the same way: the cases that are
   one thing and those that are two; a module's own cases for its types
   are in its pack (`sameness.yaml` beside the module). Every judge of a likely pair is given it (the local model, the
   paid one, and the Review page, `GET /graph/sameness`), and a change to
   its wording is measured again (`steps.adjudicate.platt`).
   What a document *is* is `ontology/genres.yaml`, the third file beside
   them, also out of the version string. It holds levels (what a text
   does: informational, instructional, opinion…) and the genres under
   them (paper, datasheet, essay…). What it is *about*, in a person's
   words, is `ontology/subjects.yaml` in the same shape (society:
   philosophy, politics, sociology…; technology: audio, electronics…),
   no label in both files. `ontology.genres()` and `ontology.subjects()`
   load them as a `Facet`. The `reading` section of `genres.yaml` says
   what an extraction asks of a document by its labels: a book or a
   lecture what it teaches (`teaching`), anything else a paper's questions
   (`extraction.PAPER_ASK`); `extraction.asks_of`, and a change to an ask
   is a new `extraction.PROMPT_VERSION`. A person's labels come from the Review page's
   "genre" tab (`store.set_genres`, `store.genre_sample`) and are kept
   as `meta.genres` and `meta.subjects` with `genres_by: human`. They
   are the gold sample stage Z of `docs/PLAN.md` measures against. A
   label brings its level (`Facet.implied`: "paper" is "informational"
   too). A model may label first (`by: claude`, a probability per label);
   a person's save keeps the model's as `meta.genres_model`.
   Growing a module is its version bump. Renaming or removing a type is
   a data migration. Extraction emits triples only against the current
   version; misfits go to a review queue, not into the graph.
10. **Importers never write to their source.** *(checked)* The Zotero importer
    works on a copy of `zotero.sqlite` opened read-only. Nothing in prax
    modifies a Zotero library, a browser profile, or the old zoetrope
    disk.

## Decision thresholds (revisit design only past these)

- Vector query latency or index size on the serving host becomes a
  problem. The usearch file is memory-mapped; f16 is 784 MB at 855 K
  vectors. The answer is the int8 index first (`PRAX_VEC_DTYPE=i8`,
  half the size, recall 0.93), then LanceDB. Everything else stays.
- A walk turns slow: from one of the ten most connected entities, warm,
  past 50 ms for one hop or 500 ms for two. `prax heal` measures it
  (`slow-graph-walks`, `store.repair.SLOW_WALK_MS`). On 2026-09-30, at
  160,571 entities, one hop took 3–41 ms and two hops 34–276 ms. The
  count of entities was the line until then, and it was passed with the
  walks fast. The answer is an index for the query the walk spends its
  time in first, then the derived path index (`prax.graph.paths`, stage
  AM), not a second store. It is held in memory as arrays and rebuilt
  when the edges change: 1.2 s and some 31 MB at 197,000 facts. Past
  ten times that, or a build past ten seconds, it moves to a file
  beside the database in the vector files' pattern (memory-mapped, a
  delta, a merge). Kùzu, named here until 2026-10-03, was archived upstream on
  2025-10-10; an embedded graph engine is chosen only for a need neither
  index carries, and then.
- SQLite write contention across capture sources. The answer is the
  single writer queue, not a new database.
- One archive folder passes 10,000 files (`data/archive/<sha256[:2]>/`;
  56,976 files in 256 folders, 177–263 each, on 2026-09-27). The answer
  is a second level, `<sha256[:2]>/<sha256[2:4]>/`, moved once. More
  levels cost inodes rather than saving them: every folder is one.

The full reasoning behind each decision is in `docs/rationale.md`. The
system as built, with the life of a document and of a query and a
"where to touch what" table, is in `docs/architecture.md`.

## Retrieval design

Search is hybrid. FTS5 (BM25) and vector search run over chunks, and
BM25 and vector search run over the document field (what a document
*is*: title, kind, summary). The lists are fused at document level with
Reciprocal Rank Fusion. `doctype` filters by document type. A query
token the library defines as an acronym is expanded to its phrase on
the keyword side; the `acronyms` table is built from "phrase (ACRONYM)"
in the texts. The query's rare acronym-shaped terms get a rank list of
their own (measured in `docs/eval/retrieval-acronyms-2026-09-12.md`).
A word the graph adds to a query (through an entity's label) is
searched only where the thing it names lives: its type's domains and
the domains of the documents that say something about it. It is merged
with the plain words by BM25 score, not given a list of its own, so it
adds no vote (`store.retrieval.expand_query_senses`; `Apfelkuchen` -> `apple`
the ingredient, not the Logic manuals). A rare query word (under 50 documents) also
matches the other forms of it the library uses, a plural or inflection
ending added or taken off, and only forms in the word's own range
(`compounds.forms`; taco and tacos). A question for one of the small
domains (kitchen, studio, workshop, craft; research is nearly the whole
library) is recognised by its own candidates: when three of the best
thirty fused hits are in one, and they hold every word of the question
between them, that domain's hits get one more vote in the fusion. It is
a preference and never a filter (`DOMAIN_PRIOR`; "apple cake" against
"Apple Loops"). A document that is no longer current (its own status
says retired, superseded, invalid, retracted or deprecated, `meta.status`, which a
project's sync reads from the note; or a live `supersedes`/`invalidates`
edge reaches it) carries `stale` with the date and what replaced it, and
moves `STALE_SHIFT` places down: also a preference, `include_stale`
keeps the plain order, and `ask` tells the answering model
(`store.staleness`). An older version of a work (`example_of`, plan
item AS) is stale by its work's later one, read from the decided
versions and not written as `supersedes`: two versions of one title are
one node. A search folds it under the later version when both come up
(`versions` on the hit; `store.later_versions`).
An optional cross-encoder rerank (bge-reranker-v2-m3) runs over the
fused top-N; benchmark it on the target hardware before enabling it by
default. A figure of music notation is also found by its tune (`GET /melody`, the
`melody` tool; plan item AZ 3): its top line's intervals and rhythm as
words in an index of their own (`melodies_fts`, migration 80), kept by
the picture's ref and out of a plain search (`prax.packs.music.tunes`);
`maqam=` keeps it to the figures of the pieces the graph holds in that
maqam now (`pieces.figures_in`).
Graph traversal expands entry-point hits 1–2 hops. Complement
queries ("what is NOT connected") and weighted multi-hop scoring are
explicit SQL tools, never retrieval. User-supplied search strings are
never passed to FTS5 MATCH raw; `prax.store` builds the match
expression.

`ask` (`prax.answering.ask`) is the same search plus generation. A bounded bundle
(one passage per document, plus the graph's facts about it) goes to a
model chosen per host (`PRAX_ASK`: a local GGUF, Claude, or none, in
which case the caller's model answers). Answers cite passage numbers,
which are resolved to chunk ids, and are kept on pages. A synthesis
page `synthesizes` its sources and may argue claims (ontology v4). v5
adds organizations (affiliation, funding, who built a tool) and the
weak `mentions` relation, both grown from the review queue's evidence.
With steps the model surfs before it answers (`prax.answering.surf`): a bounded
loop of the door's own reads (search again, read on or into a document
by words, facts, walk, similar, drop) under a per-step grammar for
local models, or as the model's own tool calls (`steps.ask.protocol:
calls`, `prax.answering.calls`). Two budgets, steps and tokens of reading, are clamped to
the model's context. The trail is streamed and kept with the answer.
Nothing in the loop writes. What that model may and may not do is the
reference `docs/ask.md`.

## Conventions

- The layout (the engineering pass of 2026-09-28). The top of `prax`
  holds the foundations and the protocol the invariants name: `config`,
  `models`, `catalog`, `client`, `work`, `worker`, `mcp_server`, `evaluation`
  for the scripts, and `errors`: `NotFound`, the miss a caller is meant
  to see (`store.NotFound`). The door answers it 404 and a `ValueError`
  400 in one place (`prax.api`); a route catches only to mean another
  code, and a plain `KeyError` is a bug and a 500. `packs` holds every domain (2026-10-01,
  `docs/packs.md`): each pack's manifest is data that the config, the
  step names and the store may read, and its code loads when used. Everything else lives in a package that says what it
  is about: `store`, `api`, `steps`, `parsers` (its extractors in parts by
  what they read, with an `ORDER`) and `importers` as before, and `text` (the shapes of text: markup, chunks, a page's
  regions, language, what a model wrapped its answer in; it imports
  nothing of prax at module level, `tests/test_invariants.py`), `graph`
  (the ontology, extraction, review, resolution and its calibration,
  vocabulary, communities, graph files), `writing` (titles, summaries,
  sections), `answering` (ask, surf, questions), `ml` (the embedder,
  reranker and vector index, model files, pricing, budget, usage),
  `capture` (the inbox, drop folders, the pipeline, a document's routes),
  `host` (`prax up`, autostart, the tray, the door's clock, the machine's
  memory), `wall` (tokens and what is personal) and `bench` (models
  measured on the steps they could serve: `prax bench`). A new module goes
  into the package whose sentence it fits, and a package's `__init__`
  re-exports nothing: a caller writes `from prax.text import markup`.
- gpulease, the card's broker (plan item AY 3), is its own repository
  (github.com/lodsb/gpulease): leases on one GPU for any process on the
  host (`gpu run`, `with lease(...)`), installed once per host so every
  program shares one `gpu` and one lease table. prax imports none of it
  and is its client through the command line only: with `host.broker`,
  `prax up` starts a card role under `gpu run` and reads `gpu status
  --json` (`prax.host.lease`; the command is `host.broker_command`, else
  `gpu` on the PATH, else `~/.local/bin/gpu`).
- Python 3.11 or later, `pyproject.toml` with uv or pip, `pytest` for
  tests. The dev environment is a `.venv` in the repo root
  (`docs/howto.md`). A change to the dependencies is a change of
  `pyproject.toml` and `uv.lock` together (`uv lock`): CI tests a push
  with the locked versions, and every Monday with the newest allowed.
- Type hints everywhere; `ruff` clean and `mypy` clean (its default mode,
  `[tool.mypy]` in pyproject; strict mode is later, file by file).
- Schema changes are numbered migrations in `src/prax/migrations/`
  (`NNNN_name.sql`, contiguous), applied by `store.init_db` and tracked
  in `PRAGMA user_version`. Never edit an applied migration; add a new
  one. Document-level extensibility lives in `documents.meta` (JSON).
  A new source adds keys there before it earns a column, and declares
  each in `store.DocumentMeta` with its shape and writer (`docs/meta.md`):
  an undeclared key fails the test that writes it, and a host logs it.
- Chunks are addressable regions: `kind`, `locator` (character range
  plus page; `chunk.text == artifact[start:end]` always), `heading`
  path, table `data`. Chunking lives in `prax.text.chunking`, and chunks are
  disposable: change the chunker, then run `prax maintain --rechunk`.
  New media add a kind and a locator shape, never a new table for
  chunks (rationale R13), and only when the region is stored or located
  differently. What a figure is *of* belongs in `data`, not in a kind
  of its own.
- A figure is a line in the text, `![caption](figure:<sha256>)`, and a
  `figure` chunk with the reference, caption and readings in `data`.
  Its bytes are served out of the original by hash, never stored again.
  The one exception is a picture no object in the original holds. A
  scanned page is one (marker's crop, `figures.FILED` in its caption).
  A figure drawn with vector paths is another, and is not an image
  object at all: the `figure-crops` reading renders the region above its
  caption (`figures.add_crops`). Both are filed as their own
  content-addressed artifact. A parse inlines the picture as a data URL
  and the door files it before indexing (`figures.file_inline`).
- A display equation alone on its line is a `formula` chunk with its
  LaTeX, the number the prose refers to it by, and any readings in
  `data`. Inline maths stays in the text chunk around it.
- What a captured page carries that is not the document is set aside
  like a reference. Its comment section is one `comment` chunk, from
  the `## Comments` heading the HTML parser writes at the end of a page
  of some size. Its advertising is an `ad` chunk per run
  (`prax.text.furniture`: a sponsor's mark with an offer beside it, reaching
  over the pieces that name the same brand). Both stay in the artifact,
  out of the vectors, out of a search unless asked for by kind, out of
  what an extraction reads, and folded in the document view.
- A recipe's ingredient list is one `ingredients` chunk, from its
  "Zutaten" or "Ingredients" heading to the last of its lists, with the
  servings and every line's amount, unit and note in `data`
  (`prax.text.ingredients`). Not set aside: an ingredient is what a search
  for one should find. The line as written is always kept, so a later
  pass can answer "the same for six people".
- An entry of a reference list (under a References/Bibliography
  heading) is a `reference` chunk. Its `data` holds what it names
  (number, surnames, year, title, a printed id; `prax.text.references`) and,
  once the `references` pass of `prax maintain` has matched it, the
  library document it cites (`data.cited`). The links are kept on the
  document as `meta.references.links`, so a rechunk puts them back.
  Reference chunks are never embedded and stay out of a search unless
  asked for by kind (`store.ASIDE_KINDS`).
- An ask block of a page is a standing question between `<!-- prax:ask
  id=q1 "…" -->` and `<!-- /prax:ask id=q1 -->`. `prax.text.blocks` is the
  grammar: the tail's hash of the door's text, `held` when a hand was
  in the interior, `prax:keep` regions carried over. The block is one
  `ask` chunk from head to tail, set aside like a reference, so an
  answer is never its own evidence. The pass fills interiors by id
  (`store.fill_blocks`) and touches nothing outside the markers. A
  page's `[title](#doc/N)` links are its `annotates` edges, retired
  when the link goes.
- A video is a capture like a page (`prax.parsers.video`): the
  extension's transcript-with-frames HTML, `meta.video` for the player
  the UI shows, `meta.parser` naming the parser. The frames are
  figures, read by the vision pass like any. A re-index keeps the
  chunks whose text did not change, and their vectors.
- A video asked for by its address is fetched by the `videos` role
  (`prax.steps.videos`, a worker of that one step; `prax.capture.videos`),
  not by a browser: yt-dlp, run as a program and never imported, gives the
  captions and the film, whose settled pictures are kept and whose file is
  deleted. The queue is the `videos` and `video_sources` tables (migration
  81), one row a video for good. A site's refusal rests the step and costs
  the video no try. The words come first: a video's pictures are asked for
  as `store.LATER`, behind all other work, and the card goes to them only
  when nothing else waits (`work.may_do_later`, `host.plan`). No account's
  cookies are ever used.
- A recording's text is its transcript (the `transcribe` step,
  `prax.ml.speech`, AQ stage 4): timed lines in the video's shape, so a
  passage carries its moment. Only speech and singing are read for
  words; music is one line with its length (`[1:10] (music, 2:14)`), a
  sung line is marked `(sung)` and a doubtful one `(?)`
  (`prax.text.markup`). What was heard is `meta.transcript`. A recording
  is read on the host only, in a child process a batch, and on the card
  only when it has room: never by a paid model or an API, as a face.
- A face is a region of its picture, not of a text, so it is a row of
  the `faces` table (migration 53), not a chunk kind: a chunk is
  disposable and derived from the text (invariant 2), and a face's id
  must outlive a rechunk, because its vector and what a person says of
  it (plan item AT) are keyed by it. The `faces` step (`prax.ml.faces`,
  YuNet on the worker's CPU) finds them in the photos step's preview:
  a box and five landmarks as fractions of the upright picture, and
  the score. A later reading ends the earlier faces (`gone_at`) and
  never deletes them; what a person said of a face moves to the new face
  whose box covers it (`SAME_FACE_IOU`), and an answer whose face was not
  found again stays, with its `depicts`, for its undo. The `facevectors` step aligns each face as OpenCV's
  recogniser does and gives it the host's recogniser's numbers
  (`faces.model`, one of `prax.ml.faces.RECOGNIZERS`, SFace's 128 by
  default; `store.face_model`; the face index of that model, invariant 1) and a small crop filed in the archive; `similar_faces` is
  the nearest-neighbour search over them. The `facegroups` pass of `prax
  maintain` groups them by density (`prax.ml.clusters`, HDBSCAN over each
  face's nearest faces in other pictures, a pure module) into candidates
  that are probably one person (`face_groups`, migration 55), replaced on
  every run, a group keeping the id of the old one it overlaps most; a
  name is a fact about a face, never about a group. A person names faces
  on the Review page (graph part `naming`, `face_names`, migration 56):
  a person, and each picture then `depicts` them (EXTRACTED, producer
  `human`, sourced to the picture), or `not_face`, or `nobody`. One live
  answer a face; a new answer or an undo ends the old one and the
  `depicts` edge no answer holds up any more. A picture with a named face
  is `suspected` unless a person decided about it, and hidden from a
  named token without `--personal` even then (`store.hidden_documents`):
  who a face is goes no further. An open face is offered
  as the person most of its nearest named faces are (`prax.ml.matching`,
  `store.face_matches`, the "who is this?" tab, `faces.match` in
  prax.yaml), computed on request and never written: a person confirms it,
  or says "not them" (`face_refusals`, migration 57), and that face is not
  offered as them again. A picture's page lists its faces under it, numbered
  as their boxes are, each named, judged or taken back there
  (`store.picture_faces`, `GET /doc/{id}/faces`). A person's page renames
  them (`store.rename_person`: the old name a `was` label) and folds another
  entity into them (`store.merge_people`), each under a run `unmerge_run`
  takes back; a face is named as an entity, and the face reads show its
  canonical one. Faces are biometric:
  never to a paid model or an API, and no named token's route.
- Embeddings are 384-dimensional (bge-small-class ONNX). Vectors are
  keyed by chunk id in the usearch file. Changing the model means
  re-embedding into a new file. Another dimension means a new file and
  `VEC_DIM`.
- Which documents a step reads again is said once: the step names its
  record in `store.STAMPS` (the record's text hash, its version, an
  exact string version, the original's hash, or a `_tried` mark), and
  every due query is built from it (`_due`, `docs/meta.md`). Two
  exceptions: extraction's per-subset version, and a document read in
  full (`meta.parts.plan`: the text's hash and that version, checked by
  `graph.parts.prepared` when its next part is handed out).
- A reading is a row of the `readings` queue, not a field on the
  document. A document may wait for several at once: the crops of its
  vector figures, the readings of its pictures, the formulas of a marker
  read. Asking for one never replaces another. The hand-out serves
  them oldest first and at most one a document a batch, because two
  annotating readings are computed from the same text. `meta.reading` is
  the last reading that finished, which is what a page shows.
- What a host chooses is configuration, not code. It lives in
  `prax.yaml` in the data directory, read through `prax.models` for the
  models and steps (`resolve(step)`, `runtime(spec)`) and `prax.config`
  for the rest (`setting`, `number`, `words`, and `flag` for a yes or
  no that refuses any other word, by dotted path:
  `embeddings`, `vectors`, `rerank`, `parse`, `citations`, `door`,
  `ontology`, `paths`). A module never invents an environment variable
  of its own. It names a setting, and the matching `PRAX_*` variable
  overrides it for one run. A key no reader names is refused at
  start (`config.KEYS`, `config.check`). Environment-only: the data directory, the
  config path, the token, the door's address, and the per-run switches.
  Which role serves a model, what a model is for (chat, rerank, ocr), which
  models a question may be asked of and which may think are answered once,
  by `prax.catalog` (`catalog.current()`, plan item AY), never again from
  the raw `models:` and `run:` sections; it also names what the file says
  that cannot work (`problems`), which `prax up` logs.
- A worker holds the configuration and the code it started with. It
  stops after five passes that fail the same way, so `prax up` starts
  one that has read the current `prax.yaml` — a worker that predates a
  change otherwise fails identically for ever, doing no work and
  growing (519 passes in three hours, 2026-09-24).
- What a host *runs* is configuration too. `run:` names which of
  prax's roles (llama-server, a reranker, the door, the worker, `videos`) this
  host keeps alive, and `prax up` (`prax.host.up`) keeps them so. The
  operating system's only job is one login entry that starts `prax up`
  (`prax.host.autostart`). On a desktop the tray icon of `prax.host.tray` goes
  with it: an optional extra and a client of the supervisor's status
  and command files, never a second supervisor. The timed passes are
  the door's own clock (`schedule:`, `prax.host.schedule`) and the worker's
  `nightly` hour, never a cron or scheduler entry per pass. No shell
  script derives the process model a second time. A reader that runs
  as processes of its own (marker) declares them in its manifest
  (`prax.host.readers`): its roles and what each holds of the card and
  of RAM, the companions that move with it in a swap (marker's
  `ocr-server`), its venv's lock (`prax/host/locks/`) and the logs it
  writes itself, which `prax up` trims. A further chat server is
  `llama-server-<name>`, and a step's work waits for the role serving
  its model.
- The format prax writes into a text is `prax.text.markup`, which both emits
  a mark and matches it: the page mark, a figure line and its inlined
  form, a reading, a heading, a table separator, a display formula and
  its number, the `## Figures` and `## Comments` sections, a
  `[title](#doc/N)` link. A module that reads the format imports it and
  never writes the pattern again; it imports nothing of prax itself.
- What a model wrapped its answer in is `prax.text.answers` — a fence, a
  preamble, a label the message used, quotes, a chat token. What a
  *good* answer looks like stays with the caller that asked.
- A long document says what its parts are about: `meta.sections`,
  one summary per top-level heading region over a few thousand
  characters, written by the `sections` step and stamped with the text
  artifact they were read from, so a re-parse makes them stale rather
  than wrong. They reach a search through the document field, capped —
  a book of ninety chapters would otherwise put thirty thousand
  characters in one FTS row. Not chunks: a chunk's text *is* its region
  of the artifact, and a generated sentence is not.
- A document says what language it is in: `meta.lang`, an ISO 639-1
  code written by `prax.text.language` when the text is indexed, and filled
  in for older documents by the `languages` pass of `prax maintain`.
  The detector is `py3langid` narrowed to the languages the host
  expects (`parse.languages`), with a stopword count as the fallback
  where it is not installed. It says nothing rather than guess, so a
  missing `lang` is always allowed.
- A document says when it was published: `meta.published`, its date as
  precise as its source (`2019`, `2019-07`, `2019-07-03`), the
  precision, and what said so (`by`), chosen by `store.published_of`
  from the most trusted source that says it: a person, the record
  (Zotero's `meta.date`), the extension's paper, a page's citation
  tags, its schema.org markup, the arXiv id, a page's generic tags
  (`prax.text.dates`, the JSON-LD found by `prax.text.schemaorg`), and
  last the `dates` step: a model reads the
  first page and answers with the date and the words that state it,
  kept only when those words are on the page and hold the year
  (`writing.dates.checked`), with the words and a confidence. Written at
  capture, by the `published` pass of `prax maintain` and by that step;
  a source never replaces a more trusted one, and a person's date is
  never replaced. Search hits, `get`
  and `ask`'s passages show it, and search and `documents` filter by it;
  an undated document is left out of a filtered search. It says when the
  document appeared, not when a fact in it holds (AL step 5 of the plan).
- A document says under what licence it is offered: `meta.licence`, an
  SPDX id (`CC-BY-4.0`) with its URL and where it was read (`by`), chosen
  from the most trusted source that names one (`store.LICENCE_BY`): a
  person, the line the text prints about itself in its head or tail
  (`prax.text.licences.printed`, the `licences` pass of `prax maintain`),
  arXiv's record, the document's own record, GitHub, Crossref and OpenAlex
  (the citation import). A search hit carries it, and `licence=` (`open`,
  `cc`, a family, an id) filters a search and narrows a walk to what a
  reader may reuse.
- What a web page says about itself in schema.org JSON-LD is read
  without a model (`prax.text.schemaorg`): its own work, never the site
  around it, and the full recipes it holds. The `markup` pass of `prax
  maintain` files it as EXTRACTED facts with producer `jsonld` (authors,
  publisher with its date, a recipe's ingredients and cuisine), stamped
  with the original's hash in `meta.markup`, which also suggests the
  genre a page's type names (`same_as:` in `genres.yaml`).
- An entity's names are `entity_labels`, which is what a thing is
  called; `entities.name` is a cache of the preferred one in the
  language this host shows (`graph.language`), rebuilt by the `names`
  pass of `prax maintain`. Every entity carries a label of its own name
  (migrations 23 and 24), so the cache can always be rebuilt from the
  labels, and `store.graph._refresh_name` records the name it replaces before
  replacing it — a name this design drops is one nothing can put back.
  One preferred name per language (migration 22 holds it) and any number
  of alternatives, which is the shape SKOS gives a concept. A label carries its language, the producer, the run
  and, when it is what the entity used to be called, `was` — so
  `store.unmerge_run` puts a renamed entity's name back as well as
  undoing its merges. A merge is stamped on the entity it folds
  (`merged_by`, `merged_run`, migration 25), because the label it also
  writes is skipped when the survivor already answers to that name. `store.link` lands on the entity that answers to a
  name when none carries it, so a rename does not start the split over.
  `entities.name` is still the identity; making it a display label is
  `docs/stratification.md` step 5, to be done whole. Which document a node
  of a document type is lives on the entity (`entities.doc_id`, migration
  69): kept when an edge first reaches it (`store.base._claim_node`) and
  read back by `store.node_document`, so nothing goes from a node to its
  document by a title. `document_node` is the other way, and a page's node
  is a `project` for a project page and a `page` for any other.
- The library is written in one language, `graph.language` (English by
  default, `prax.text.language.canonical`): its summaries, the common names in
  its graph, and what the graph shows. One setting rather than two,
  because a library has one language the way it has one ontology. The
  extraction prompt, the summaries pass, the vocabulary pass and the
  sections pass all read it, so a French library normalizes to French.
  Changing it is not free: every summary in the old language becomes
  work for the `summaries` step.
- The document field is written in that language. `meta.summary`
  is the summary it indexes, `meta.summaries` holds every summary there
  is keyed by language, so the German summary of a German document is
  kept rather than replaced by the English one, and `meta.summary_lang`
  says which language the canonical one is in (absent when the summary
  is too short to place). The extraction prompt asks for the summary in
  that language, and the `summaries` step (`prax.writing.summaries`) translates
  the ones written before it said so, with the local model and no
  document read.
- A name is written as the document prints it, and translated once, in
  one place. The extraction prompt translates no name; the watched
  `vocabulary` step (`prax.graph.vocabulary`) puts a `naming: common` name
  into the library's language and keeps the printed word as a label in
  the document's language, which is what a query in that language
  crosses on (`Apfel` -> `apple`). Nothing translates a `proper` name.
  From 2026-09-24 to -26 the prompt translated common names itself and
  the printed word was lost, and a local model asked to write both names
  on one line wrote neither (`docs/eval/apfelkuchen-2026-09-26.md`); a
  model that translates anyway can still hand the word over in an
  optional field (`src_as`/`dst_as`, the JSON entity's `as`), which
  `store.keep_printed` keeps.
  The same step also works the other way: a common name of up to three
  words that the library's own documents use gets the word a reader of
  each `graph.label_languages` language would search for (by default,
  the expected languages that hold 5% of the documents), as an
  alternative label (`store.unlabelled_names`, `store.label_in_language`).
  That is the bridge when no document in that language has printed the
  word (`Apfelkuchen` -> `apfel` -> `apple`).
- The wall (stage U): the library keeps everything, and a named token
  (`prax token add`, the `tokens` table, only a secret's sha256 kept)
  sees only what it is given: the modules it names, and no document whose
  `sensitivity` is `suspected` or `personal`, nor a picture with a named
  face, unless `--personal` (`store.personal_sql`, the one test of
  personal every read, count and rule uses).
  `PRAX_TOKEN` is the administrator and sees all. The filter is in the
  store, keyed by `store.VIEWER` (a context variable the door sets for a
  named token's request and copies into any thread it starts): a read
  that takes a document or a chunk is `@_guards`ed (hidden: as if absent),
  a read of many rows filters them (`hidden_documents`, `@_scrubbed`), a
  search sets hidden documents aside before fusion, the walk drops their
  edges (and a rule-derived edge any of whose premises is hidden,
  `store.hidden_by_premise`), a count or a cost counts only what is
  seen, and a write to one answers as for a missing document. A named
  token has a role (`tokens.role`, migration 58): a `reader` (the
  default) may call only `auth.READER_ROUTES`, the reads of the MCP
  tools and of the web page's search, document, pages, ask and graph
  walks, and its ask answers with no paid model (`api.ask`); a
  `contributor` may also call `auth.CONTRIBUTOR_ROUTES`, the captures,
  page writes, links, titles, modules and readings. A named token signs
  in to the web page too (`POST /session`; `GET /session` tells the page
  its role and which views to show). Neither reaches the people, faces,
  regions, review or admin routes. `tests/test_wall.py` walks every one
  of them and fails when one is added without a case. A new read that takes a document id is guarded
  the same way, or it is a leak. What is personal (stage V) is suspected
  by rules and decided by a person: `prax.wall.private` (defaults) plus
  `private:` in prax.yaml (the owner's names and private paths, which
  live there and never in the repository), run by `store.suspect` when a
  text is indexed and by the `private` pass of `prax maintain`. A rule
  only ever sets `suspected` on an open document no person has decided
  about (`meta.sensitivity.by == "human"`), and keeps its cues in
  `meta.private`; the Admin page's "personal?" tab is the person's
  answer (`GET /documents/suspected`, `PUT /doc/{id}/sensitivity`).
- Timestamps are UTC ISO-8601 strings to the second with `Z`, from
  `store.now()` (`_NOW` in SQL). One shape, so they sort as moments.
- Tests must not touch `data/`. Use tmp_path fixtures and set
  `PRAX_DATA_DIR` before importing `prax.api`.
- Commit at the end of each green stage; do not commit failing tests.

## Visual design

The mark, the theme tokens and the UI's ornament rules are in
`docs/design/BRIEF.md` (the brief), `docs/design/assets/` (the mark in
three reductions, the static per-theme files), and `snippets/` and
`css/` (the shapes the UI copies). Themes are four custom properties,
ground, tone, key and colour, that switch the page and the inlined
logo together. Do not add a per-theme logo asset. Ornament may cost
space, never a click: nothing decorative is a control. The UI keeps the
mark inline in `src/prax/ui/index.html`: the medium file at masthead
size, the solid one as favicon. The six themes are `[data-prax-theme]`
blocks in `style.css`. KaTeX is vendored under
`src/prax/ui/vendor/katex/` (MIT), for the mathematics and nothing
else. The two faces are vendored under `src/prax/ui/vendor/fonts/`
(OFL).

## Roadmap

See `docs/PLAN.md` for what is next; `docs/log.md` is the record of what
was done, with the reasoning and the measurements under each night.
Both, `docs/eval/` and the library's eval sets in `tests/eval/` (all but
the fixture's `queries.yaml`), are the owner's working notes: on the host
and in a private repository whose working tree is this one (the local
alias `git pn`), never in this public one (`.gitignore`, and
`scripts/check_private.py` refuses one added with `-f`). Commit them with
`git pn` beside the code's commit. Work
one stage per session. Write tests before wiring the MCP layer.
Reviewing code is two reviews: safety and correctness (the invariants,
the wall, bugs) first, then quality with the project's skill
`.claude/skills/code-review` (hygiene, extensibility against the plan,
independence from the owner's library, generality, performance on the
target), in quick mode inline or in full mode as a workflow.
Background research and rationale: `docs/rationale.md` (decisions) and
`docs/research.md` (raw survey).
