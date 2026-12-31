# How-to

Practical steps for developing, running, testing and deploying prax.
Everything here works today unless a section is marked *planned*.

## 1. Development environment

The repo expects a virtualenv at `.venv` in the project root.
`.mcp.json` points at it.

Windows (PowerShell). Bare `python` is usually the Microsoft Store
stub. Use the `py` launcher:

    py -3.13 -m venv .venv
    .venv\Scripts\Activate.ps1
    python -m pip install --upgrade pip
    pip install -e ".[dev]"

Linux, macOS, Raspberry Pi:

    python3 -m venv .venv
    . .venv/bin/activate
    python -m pip install --upgrade pip
    pip install -e ".[dev]"

Install an extra only where it runs (`rationale.md` R8):

| Extra | Contents | Where |
|---|---|---|
| `serve` | the core plus `embed` | the door on the board: `pip install "prax[serve]"` and nothing else |
| `work` | `embed` plus `ingest` | the worker on the machine with the models |
| `embed` | usearch, onnxruntime, tokenizers, numpy | vectors for hybrid search. On a Windows GPU use onnxruntime-directml instead, never both |
| `ingest` | pymupdf4llm, trafilatura, magika | parsing PDFs and pages, code detection |
| `docling` | docling (about 3 GB with PyTorch) | optional; only for `--extractor docling` |
| `dev` | pytest, ruff | every dev checkout |

The core, what `pip install prax` brings, is the door and the MCP proxy:
fastapi, uvicorn, pydantic, python-multipart, pyyaml, httpx, anthropic
(for the Claude-kind steps) and mcp. Fresh venvs on 2026-09-12, from
the declared extras alone:

| install | packages | on disk | the big ones |
|---|---|---|---|
| `prax[serve]` (the board) | 54 | 228 MB | onnxruntime 46, numpy 53, then cryptography (mcp), hf_xet (tokenizers) |
| `prax[work,dev]` (the desktop) | 92 | 648 MB | OpenCV 118 (RapidOCR's), pymupdf 109, onnxruntime 46, rapidocr 33, numpy 53 |

A venv that has lived through removals keeps their leftovers. The
desktop's was 771 MB and 168 packages before a rebuild. `pip install`
into a fresh venv gives the honest number. Measured while running: the
door's working set is about 70 MB with the vector index mapped and the
embedder loaded. Its private memory is 0.8 GB, for the ONNX runtime and
the usearch views, under the 1 GB of invariant 7. The worker sits at
0.8 GB between passes and 1.7 GB after an embedding batch.

The MCP server uses the official `mcp` package (2.x). Check the version
after upgrades:

    python -c "import importlib.metadata as m; print(m.version('mcp'))"

### Exact versions

`uv.lock` names the exact version and checksum of every package, for
every extra, platform and Python version. CI tests a push with these
versions. To install them, with [uv](https://docs.astral.sh/uv/):

    uv sync --locked --extra serve --extra work

`uv sync` makes `.venv` match the lock: it removes a package the lock does
not name, such as `onnxruntime-directml` or `onnxruntime-gpu`. On a host
that uses one of those, give pip the versions as constraints instead:

    uv export --locked --no-emit-project --no-hashes --all-extras -o pins.txt
    pip install -c pins.txt -e ".[work]"

`pip install -e ".[serve,work]"` alone takes the newest versions that
`pyproject.toml` allows. The packages prax cannot run without are held
below their next major version there.

Every Monday CI runs the same tests with the newest allowed versions
(`schedule` in `.github/workflows/ci.yml`; "Run workflow" on GitHub's
Actions page starts one by hand). A red Monday run means that a release
broke prax. Hold the package below that release in `pyproject.toml`, or
adapt prax to it.

To move the lock on, and after any change to the dependencies in
`pyproject.toml`:

    uv lock --upgrade                     # everything
    uv lock --upgrade-package fastapi     # one package
    uv lock                               # only what pyproject.toml changed

Commit `uv.lock` with the change. CI fails when the two disagree
(`--locked`). `[tool.uv] exclude-newer` leaves out releases less than a
week old. Upgrading the lock changes no installed environment.

## 2. Tests and lint

    python -m pytest
    ruff check src tests

Tests never touch `data/`. Every fixture uses `tmp_path` and points
`PRAX_DATA_DIR` at it before importing the API or MCP modules.

The UI's JavaScript is checked when `node` is on the path. Both scripts
must parse, and `tests/ui/lib.test.js` (node's own test runner, no npm)
covers the pure helpers in `src/prax/ui/lib.js`. Without node those
tests are skipped.

`.github/workflows/ci.yml` runs on every push what a stranger's machine
would run, with the versions in `uv.lock`: the suite on Linux (3.12,
3.13) and Windows, `ruff`, and the README's quick start in a fresh venv. The quick start is
`scripts/smoke.sh`. It installs `prax[serve,work,dev]` into a throwaway
venv, starts a door on an empty store, adds a note, searches for it,
runs `prax status`, `show`, `models` and `doctor`, and stops the door.
The search uses keywords only: a fresh store has no vectors, so the
embedder is never loaded and nothing is fetched but the packages. Run
it yourself after touching the install path: `bash scripts/smoke.sh`,
three minutes, mostly pip, on Windows from Git Bash. It found two bugs
on its first run. A closed pipe (`prax show 12 | head`) was reported as
"no door", and non-Latin output crashed under a Windows pipe's codepage.
The command now writes UTF-8 whatever the console.

## 3. Data directory

Everything lives under one directory:

    data/
      prax.db            SQLite (WAL); the canonical store
      prax.db-wal, -shm  WAL sidecar files; copy them with the db
      archive/<xx>/<sha256>   originals and parsed-text artifacts
      inbox/             drop folder (section 3l); inbox/failed/ what the store refused

The location defaults to `<repo>/data`. `PRAX_DATA_DIR` overrides it.
On the Pi point it at the SSD.

### Schema migrations

The schema lives in `src/prax/migrations/NNNN_name.sql`. `store.init_db`
is called by the API, the MCP server and every script. It applies the
files whose number is above the database's `PRAGMA user_version`, each
in its own transaction, and stamps the version. To change the schema,
add the next numbered file. Never edit a file that has been applied. A
database created before migrations existed (version 0) is upgraded in
place.

### Ontology

The entity and relation types the graph accepts are YAML modules, one
per domain. `ontology/core.yaml` holds the shared ones. Every other
domain's module is in its pack under `src/prax/packs/`: `research`,
`craft` (with `kitchen` and `workshop`), `studio` (with `electronics`),
`computing` and `society` (`docs/packs.md`). Every host composes all of
them. The format is in `src/prax/graph/ontology.py`. Each module has a
`version`.

Two things beside the types are data too, and neither bumps a version,
because neither changes what the ontology accepts:

- **`naming:`** on an entity type says whether its names are `proper`
  (one particular thing: a person, a publisher, a product, a title —
  the same string in every language) or `common` (a kind of thing,
  which every language has its own word for). The nearest declaration
  wins, so a subtype may differ from its parent either way: a `dish` is
  a `work` whose name translates, a `standard` is a `concept` whose
  name does not. A type that says nothing and inherits nothing is
  proper, because translating a name that should not be translated is
  the worse mistake. It tells the vocabulary pass which names it may
  translate and fold. The extraction prompt translates no name.
- **`lexicon.yaml`** holds the words that say what a name *is*: the
  organization cues, the words that name a type, and the three kinds of
  non-name. A cue is a `stem` (matched from the start of a word on:
  "universit" catches Universität) or a `word` (the whole word: "mit"
  is MIT and not Smith). The loader keeps this file out of the composed
  modules — as one it would join the version string and every document
  in the library would look unread. `store.link`
rejects any type the modules do not declare. To grow a module, add
types and bump its version; edges keep the version they were written
under. `PRAX_ONTOLOGY` points at a different file (the tests use it).

After a bump, replay the review queue with `prax maintain --only
review` (section 3f) before extracting anything new. The bump also
re-selects every document for extraction. A document is extracted
against the modules of its domain set (section 3e, "A document's
domains"), so a new module re-selects only the documents without a set.
The reasoning behind v2 is in `docs/ontology-v2.md`, and each bump
since has a note of its own. `docs/ontology-v8.md` covers affiliation
beyond persons, and reversed aliases such as `mentioned_in` for
`mentions`, which the typing pass and the rules read the other way
round. The latest research note is `docs/ontology-v9.md`: a document's
end where a paper was named. The studio module (gear, manuals, datasheets, magazine
articles) is in `docs/ontology-studio.md`. A bump that only widens what
the modules accept moves the extraction stamps in a migration instead
of re-selecting every document (0018 did); one that renames or removes
is a data migration too, and a re-read.

## 3a. Importing the Zotero library

The importer never opens the live `zotero.sqlite`. It copies the file
into a work directory and opens the copy read-only. The plan is made on
the machine with the library. Each document travels to the door as one
request (`POST /import/zotero/item`) with the record, the file and
Zotero's cached text, and the door writes it through `prax.store`. The
library may therefore live on another machine than the store. The
mapping is in `docs/sources.md` §1.

    prax import zotero /path/to/Zotero --dry-run     # the census; nothing is sent
    prax import zotero /path/to/Zotero -n 500        # a trial run, then
    prax import zotero /path/to/Zotero               # the whole library

A re-run skips what the door already has and refreshes a record that
changed. An interrupted run is started again the same way. The worker
parses what came without cached text (`prax work --scope all`).

The test fixture in `tests/fixtures/zotero/` is regenerated with
`scripts/make_zotero_fixture.py`. The exact command is in its docstring.

## 3b. Parse queue

Extractors live in `prax.parsers`; its docstring has the table. They
are picked by MIME type in registry order. When one raises, the next
one is tried. The queue records every attempt in `meta.parse_history`
and the winner in `meta.text_source` as `<name>/<version>`. Any pass
can therefore be redone later with `--upgrade <prefix>`, or left to the
nightly pass, which finds the documents whose extractor prax has
revised since (3l¾). An upgrade keeps the old text when the new one is
suspiciously short (login walls, scans without OCR), unless `--force`
is given. Every history entry carries the hash of the text it
produced, so the earlier artifact stays in the archive. Parsing runs on
the desktop, never on the serving host.

    # documents never indexed (registered by an importer): the backlog pass
    prax work --scope all --steps parse
    # re-extract everything Zotero's cache produced, HTML first: a reading
    # request on each, drained by the worker (3l¾)
    prax reread --extractor trafilatura --text-source zotero-ft-cache --mime text/html
    # scans: OCR is explicit and reads PRAX_OCR_MAX_PAGES (60) pages a pass;
    # a longer scan comes back for the next window by itself
    prax reread --extractor pymupdf4llm-ocr --unreadable
    # scans read as their cover: a text layer on the front matter only, under
    # 100 bytes a page over five pages or more (the `thin-texts` ailment; the
    # worker records a PDF's page count as meta.pages, and `prax heal --only
    # uncounted-pages` counts the older ones once); --thin 40 for a stricter bar
    prax reread --extractor pymupdf4llm-ocr --thin
    # scans in another script: the recognizer is a setting (parse.ocr_language:
    # ch reads Chinese and English; en, latin, arabic, cyrillic, devanagari,
    # japan, korean, el, th...) and part of the stamp, so a book read with the
    # wrong one has not been read with the right one; the mode names it for
    # the request, --title picks the books out
    prax reread --extractor pymupdf4llm-ocr --mode arabic --title "In Arabic"

pymupdf4llm writes what the OCR recognized back into the page with
Droid Sans Fallback, which has Latin, Greek, Cyrillic and CJK. For a
script that font cannot write (Arabic, Devanagari, Tamil, Telugu, Thai,
Georgian) prax runs the recognizer itself and writes the lines as text
in reading order, right to left for Arabic, with page markers. There
is no layout analysis in that path. A scanned book rarely has layout
to give.

    # Docling on a hand-picked set
    prax reread --extractor docling --ids 12 34

**Pages OCR cannot read**, such as handwriting, scores and photographed
notebooks, go through the vision model page by page. The `vision-pages`
extractor keeps a page that has a text layer and renders every other
page at 150 dpi (`parse.vision_dpi`) for the `vision` step's model. The
prompt asks for a transcription: verbatim text, `(handwritten)` marked,
a figure or a score as one `[Figure: …]` line, `[illegible]` instead of
a guess. Page markers are written as the OCR extractor writes them, so
chunks keep their pages. The stamp carries the model
(`vision-pages/1.28+<model>`). The pass is explicit only and bounded by
`parse.vision_max_pages` (default 200). A page takes 4–10 s locally:
2–3 s to read the picture, the rest writing. The first page after the
server starts took two minutes once. With Sonnet a page costs a cent or
two.

    prax reread --extractor vision-pages --ids 8605
    # every page, for printed pages with notes in the margin
    prax reread --extractor vision-pages --mode all --ids 8605

The same request can come from the document's page in the web UI.
"process…" lists every route from the document with its state beside
each: OCR, the vision model over the scanned pages or every page,
marker, the extractor again, Docling, the figures, the equations, the
graph. A button asks for one. A running worker
(`scripts/work.py --watch`) does it next; requests go out before the
pending captures. The outcome is shown on the page and the queue on
Jobs. A worker refuses a reading whose model would cost money (the
vision step set to Claude) and says so. Those readings stay a command
you run yourself.

**Figures.** The pictures that belong to a document's content, such as
a photograph with its caption, a plot, a schematic or a panel, are
found at parse time (`prax.parsers.figures`). They are written into the
Markdown where they sit, as `![caption](figure:<sha256 of the image
bytes>)`. For a captured page the candidates are the images the
snapshot carries inline that sit inside `<figure>` (with their
`<figcaption>`), or have a real `alt` text, or are big enough to be a
photograph. The site's chrome has none of that. For a PDF the
candidates are the placed raster images at least 90 pt on each side
that do not repeat on many pages (a logo would). The nearest "Figure N"
block below becomes the caption, and the image line is put right above
it. Nothing new is stored: the door serves a figure out of the original
by its hash (`GET /doc/{id}/figure/{sha}`), and the document view shows
it with its caption. The chunker makes the image line, its caption and
any reading one `figure` chunk (`data`: ref, caption, readings), so a
figure is a search hit of its own.

The second half is the reading:

    # what the vision model makes of every figure, written under each
    prax reread --extractor figures --ids 9706

The same request is "process… → Read the figures nobody has read" on
the page. A PDF image no caption claims (`Figure on page N`) is read
only with `parse.figures: all` (`PRAX_FIGURES=all`, or "Read every
image, the uncaptioned ones too" in the dialog), because many of those
are decoration. "Read every figure again" (`--mode again`) reads them
all under the current prompt, this model's earlier readings replaced;
that is how a library takes up a better prompt or a better model of
the same name. The reading goes under the image line as
`*Figure, as read by <model>:* …`. A model reads a figure once; another
model's reading joins it. The figure chunk carries the reading, so it
is findable, read by the extraction, and read by a surfing ask like any
paragraph.

The model is shown what the document says around the figure: its
title, the caption, the text on either side of the image line. What a
plot is *of* is written there, not in the picture. Without that
context the reading was "six stacked curves that likely illustrate
spectral characteristics"; with it, "the frequency responses of the
five learned CNN kernels against the ground truth filter". The prompt
tells the model to name things in the document's terms but to state
only what is visible, so the surrounding text supplies the subject
without being described in the figure's place. This is extractor
revision r2. Readings written before r2 stand until a figure is read
again.

**The life of a figure** has four steps, and only the third costs
anything:

1. *Found.* The parser writes `![caption](figure:<sha>)` where the
   image sits (`trafilatura` r3, `pymupdf4llm` r2; `figure-refs` for a
   library parsed before that). The bytes stay in the original.
2. *Asked for.* A reading request comes from the page's "process…"
   dialog, from `prax reread`, or from the door itself when a capture is parsed
   and the vision model is local. The door never asks for a reading
   that costs money.
3. *Read.* A worker takes the request. The vision model describes the
   figure with the text around it, and the description is written
   under the image line. About four seconds a figure locally.
4. *Used.* The chunker makes the image line, its caption and the
   description one `figure` chunk. It is embedded and searched like any
   other, read by the extraction, and read by a surfing ask.

Step 2 does not happen by itself for everything. The door asks only
for captures (the extension, an upload, the drop folder), only at the
moment their parse finds figures, and only if the document has never
had a reading request. A Zotero library never gets one that way. What
is left over has a name on the Jobs page: the `unread-figures` ailment
counts the documents that hold a figure nobody has read, and its offers
ask the vision model for them, either the captioned ones or every
image. The same selection is on the command line:

    prax reread --extractor figures --unread-figures --dry-run

A model reads a figure once. A better prompt, or a better model of the
same name, reaches the library only on request:

    # the figures this model has read, read again under the current prompt
    prax reread --extractor figures --mode again --read-figures --dry-run

`--mode again` reads the figures this model has read before and
replaces its own earlier reading; another model's reading stays.
`--mode all-again` does the same for the uncaptioned images too.
`--read-figures` selects the documents that hold such a figure. Drop
`--dry-run` to place the requests, one per document. The worker drains
them before the pending captures. A figure costs about four seconds on
a local server, so a library-wide pass is an overnight job: `--limit`
it, or name `--ids` when only some documents matter.

The parsers find figures as they read (`trafilatura` r3, `pymupdf4llm`
r2). For a library parsed before that, the `figure-refs` pass puts the
original's figures into the current text without re-reading the pages.
pymupdf4llm's layout analysis takes 10–30 s a document; `figure-refs`
takes a fraction of a second.

    prax reread --extractor trafilatura --text-source trafilatura/2.2.0-r2   # 284 pages: 2 min
    prax reread --extractor figure-refs --text-source pymupdf4llm/1.28.2

A document whose text comes out the same is reported as `same`: the
stamp moves and nothing is rebuilt. A document that gained a figure
keeps every chunk whose text did not change, with its vector; only the
changed chunks are re-embedded. Vector drawings in a PDF are not images
and are not found this way. `vision-pages` over the page covers those.

Measured on an orchestral score (an orchestral score, 2026-09-14). Where
OCR produced table-shaped garbage, the local model gave "a page of
orchestral sheet music showing staves for Percussion, Trumpet, Horns
I–II and III–IV, Trombones, and Tuba … *mf*, *cresc.*, *senza sord.*".
That is findable, but not a transcription of the notes. On some pages
it gave only the bar numbers. Look at a few pages of a document before
running the whole of it. The pass replaces the document's text, as
every PDF extractor does; the OCR reading stays in the archive and in
`parse_history`. The additive reading is the figure extractor's, above.

Office documents need nothing installed for `.docx` and `.odt`. Both
are a zip of XML, and `prax.parsers` reads them: headings by outline
level or style name in any language, numbered and bulleted paragraphs
as list items, tables as Markdown tables. `.rtf` is read by `striprtf`
(an 8 KB package in the `ingest` extra) as plain text. Only the old
binary `.doc` goes through LibreOffice, which converts it to `.docx` in
a scratch directory with a profile of its own. Install it
([libreoffice.org](https://www.libreoffice.org), or `soffice` on PATH)
and the `office` extractor appears. Without it those documents stay
pending and say why. Python's MIME table misses `.docx` on some
machines, so `prax.parsers.guess_mime` names the office types itself.

EPUB books (`.epub`) need nothing installed either. The `epub`
extractor reads the XHTML files in the order the book's package file
lists them (the spine) and writes Markdown: headings, paragraphs, lists,
tables and preformatted text. The book's table of contents (EPUB 3's
`nav` document, else EPUB 2's `toc.ncx`) sets the chapters. Where an
entry points, the heading or the styled paragraph found there takes the
entry's level, and an entry that points at plain text adds its title as
a heading. A heading the table does not list sits one level under the
entry before it. Pictures are left out. An EPUB of page images holds
next to no text and ends `empty`, like a scan. The `epub-ocr` reading
reads it as one: MuPDF lays the book out as a PDF, and the scanned
PDF's OCR reads its pages, a window at a time (`prax reread --ids N
--extractor epub-ocr`, or "OCR the page images" in the process dialog).

A PDF's outline does the same for a PDF. The layout reader ranks a
heading by its font size among the headings of its 100-page window, so
a book's chapters drift between levels. The `outline` reading sets the
current text's headings by the PDF's bookmarks and reads nothing again
(`prax.parsers.outline`): each entry's line on its page takes the
entry's level, a title printed over two lines or printed as part of the
outline's longer title counts as found, an entry not found is written
in at the top of its page, and a heading the outline does not list sits
under the entry before it. An outline of fewer than 5 entries, or one
whose titles are found on their pages for fewer than half of them (a
slide deck's, an index's page labels), changes nothing. The door asks
for it after a `pymupdf4llm` read of a PDF with an outline; a LaTeX
source and marker set their own headings. On 2026-11-27, 561 layout-read
books carried an outline of 5 or more, and 413 of them passed half.

DjVu files (`.djvu`, `.djv`, usually scanned books) need DjVuLibre,
a program rather than a package: `winget install DjVuLibre.DjView` on
Windows, `apt install djvulibre-bin` on the board, `brew install
djvulibre` on a Mac. With it, the `djvu` extractor appears. It reads the
text layer a scanned book usually carries (`djvutxt`), page by page, and
counts the pages with `djvused`. A page without a text layer is rendered
(`ddjvu`) and read by the same OCR engine as a scanned PDF,
`parse.ocr_max_pages` pages a pass. A longer scan is read in windows: each
pass keeps the pages read before, reads the next window, and the door asks
for the next one while pages wait. The document is searchable from the first
window on, and `meta.ocr` says how far it is (the pages, how many are left). Without DjVuLibre a DjVu file stays pending and
says why. No MIME table knows the type, so prax names it
(`image/vnd.djvu`), and `prax.text.mimes` says in one place that it is a
document, not a picture: it is extracted into the graph, and the vision
pass leaves it alone. A DjVu taken in before prax knew the type sits as
unknown bytes; `prax heal --check untyped-documents --apply` gives it
its type, and the parse queue reads it.

Before switching the default extractor for a document class, run
`scripts/compare_extractors.py` over a sample. Read the texts, not only
the metrics table it writes.

Long passes over thousands of PDFs are better as a loop of short-lived
processes than as one process. MuPDF's layout analysis grows the
process over time, and one run over 5,000 documents was killed for
memory. A worker re-selects what is left on every pass, so batching
costs nothing:

    for ($i = 0; $i -lt 40; $i++) { prax work --scope all --steps parse -n 250 --quiet }

The watching worker is one process for as long as it runs, as a service
from logon on. The nightly pass takes a hundred documents at a time
(4b).

Layout analysis reads a long PDF a window of pages at a time
(`parse.layout_window`, `PRAX_LAYOUT_WINDOW`, default 100). A 532-page
book takes two minutes, with the process flat at about 570 MB. A
heading's level is ranked within its window, so a window without a
chapter title may rank its sections one level up. Originals above
`PRAX_MAX_LAYOUT_MB` (default 200) skip layout analysis and get plain
text through the fallback: one line per line of print, no headings. 98
documents had that before the window existed, when the cap was 400
pages and 40 MB. `prax reread --extractor pymupdf4llm --text-source
pymupdf/ --mime application/pdf` reads them again. A scan is refused
for OCR by a probe of the first five pages and ten more spread over the
document, so a journal issue with a scanned cover still gets its text
from page seven on.

Code is kept as code. HTML pages come out as Markdown with `<pre>`
blocks fenced (trafilatura's Markdown output). When the snapshot has a
comment section, such as a thread under a blog post or a forum page,
it follows the article under its own `## Comments` heading (trafilatura
r4). Every comment is then a chunk under that heading and searchable,
while the article's own text stays what a search hit or an extraction
reads first. `parse.comments: false` (`PRAX_COMMENTS`) leaves comments
out, with `+nocomments` in the stamp.

A text attachment that is a source file becomes one fenced block with
a language. The filename's extension decides when it is telling (`.m`,
`.py`, `.scd`, `.h`, ...). Otherwise Magika, a small content-type model
in the `ingest` extra, classifies the bytes, and only a confident
programming-language verdict counts. A bibliographic note full of "Key:
value" lines scores as YAML and stays prose. A note that mixes prose
and code, such as a forum thread or a chat log with a function pasted
in, gets its code regions fenced by a line scorer. The scorer counts
code signals per line, takes runs of at least four lines, and treats
block comments as code always. Each function is then one chunk and the prose around it stays prose.
Extractors carry a `revision` in their stamp (`plain/1-r3`), so such
changes re-select what they wrote:

    prax reread --extractor trafilatura --text-source trafilatura --mime text/html
    prax reread --extractor plain --text-source plain --mime text/plain
    # the vectors for the new chunks follow: the worker's embed step

The backlog pass finds these by itself once the revision is bumped
(3l¾). The request is for doing it now.

For PDFs, pymupdf4llm fences monospace runs, which misses code set in
a proportional font. Docling's layout model has an explicit code label
and is the better extractor for a hand-picked set of code-heavy papers
(`--ids ... --extractor docling --force`).

Images (schematics, plots, photos, whiteboards) get text through a
vision model. The `vision` extractor describes the image and
transcribes its printed and handwritten text into Markdown, which
becomes the document's text artifact like any parser's output. It runs
only when asked. The `vision` step of `prax.yaml` names the model:

* a Claude model, a few cents per image (`PRAX_VISION_MODEL`, default
  `claude-sonnet-5`). Haiku 4.5 misread a compressor schematic's
  identity where Sonnet transcribed the whole revision table;
* the local llama-server, when its model is a vision-language model
  and the server was started with the model's projector (section 3h,
  `-Mmproj`). Free, about 15 s per image on the 24 GB card with
  Qwen3.6-35B-A3B. On the 1176 schematic it transcribed the component
  values more completely than Sonnet and named the device slightly
  less well (measured 2026-09-13, one image). Claude's descriptions
  carry more interpretation, the local ones more verbatim text.

    prax reread --extractor vision --mime image/     # every image again; the door
                                                     # asks for new ones by itself (3l½)

The stamp records the model (`vision/1+<model>`). `claude-vision` is the
same extractor pinned to Claude, the name the first descriptions carry.
The document view shows an image inline above its description. An
image that matters gets the expensive reading the way a paper does:
promote it (section 3e), and the promote step (`prax work --steps
promote --spend`) describes it again with its model (Sonnet here)
before extracting from that. Readings add up; they do not replace each
other. The second model's reading goes first in the artifact and the
earlier ones follow, each section headed with its model (`## Text in
the image (qwen…)`). The verbatim list one model is good at and the
interpretation the other is good at are both searchable and both feed
the extraction. The same model read again replaces only its own
reading (`vision.merge_readings`).

## 3c. Chunks

`prax.text.chunking` turns each text artifact into structure-aware chunks
(rationale R13): sections of paragraphs, whole tables with their
caption and a parsed grid, figure captions, code blocks. Each chunk
has a heading path and a locator (character range and page). Search
hits carry `kind`, `heading` and `page`; `kind="table"` narrows a
search to tables. After changing the chunker, or after a migration
that added chunk columns:

    prax maintain --rechunk               # every indexed document, a job on the door

Chunks are disposable. Nothing else is touched, and a chunk whose text
did not change keeps its id and its vector.

## 3d. Embeddings and hybrid search

`prax.ml.embeddings` runs bge-small-en-v1.5 (384-d) through onnxruntime.
The model files are fetched once into `<data dir>/models/` on first
use (`prax.ml.fetch`: plain HTTPS from the Hugging Face hub, resumable).
A copy in an old Hugging Face cache is taken from there.
`PRAX_OFFLINE=1` refuses to download. `python scripts/fetch_model.py
--embed` fetches ahead of time. Vectors live in `<data
dir>/vectors-<model>.usearch`, a memory-mapped HNSW index
(`prax.ml.vectors`), with the bookkeeping in `chunk_embeddings`. Search is
hybrid by default. It falls back to FTS when there is no index file,
no usearch, or `PRAX_EMBED=0`.

    pip install -e ".[embed]"
    # Windows desktop with a GPU: DirectML instead of the CPU runtime.
    # Never both: the two packages share one module and the last one
    # installed wins, silently (the desktop ran on the CPU for days so).
    pip uninstall -y onnxruntime onnxruntime-directml; pip install onnxruntime-directml

    prax work --steps embed --scope all       # everything pending; idempotent
    prax status                                # the counts

The worker embeds what has no vector yet and posts the vectors. The
door writes them into the small delta index beside the main file and
folds the delta in when it grows (`POST /vectors/merge` does it now).
Nothing is stopped for it. Re-parsing documents (a new extractor
revision, Docling on a few) creates new chunks, which a following pass
embeds. The `chunks-without-vectors` ailment (3m) counts what waits.
When moving the store, copy every `.usearch` file together with
`prax.db`, or let `prax backup` do it (7).

Settings:

- `PRAX_EMBED`: the model name; `hash` for tests; `0` off.
- `PRAX_EMBED_VARIANT`: `int8` by default everywhere. Measured
  2026-09-12 on 1,024 real chunks: CPU int8 23 chunks/s, CPU fp32 17,
  DirectML fp32 45, DirectML int8 80. int8 is the faster one on both
  and keeps the store's vectors from one variant.
- `PRAX_EMBED_PROVIDERS`: DirectML first when the runtime offers it.
- `PRAX_EMBED_THREADS`.
- `PRAX_EMBED_ARENA`: `shrink` by default; `keep` held 2.3 GB for good
  (2026-09-30). The reranker reads its own, `PRAX_RERANK_ARENA`, also
  `shrink`: `keep` held 340 MB after a search against 120, at 180 ms a
  rerank against 200 (2026-11-09).
- `PRAX_VEC_DTYPE`: `f16` by default; `i8` halves the file at recall
  0.93.
- `PRAX_VEC_EF`: the search expansion, default 64.

Changing the model means re-embedding into a new file.
`chunk_embeddings.model` records what each vector came from, and the
worker's embed step picks up the difference.

The query is `search(q, mode="hybrid"|"fts"|"vec", kind=...,
doctype=...)` in the store, `/search?mode=&doctype=` in the API, and
the MCP tool. Hybrid fuses four rank lists at document level: chunk
BM25, chunk KNN, and BM25 and KNN over the document field. The field
(migration 0005) holds the title, kind words, creators, venue, the
extraction summary and the opening paragraph of an image description.
Hits carry `score` (RRF) and `fts_rank`, `vec_rank`, `field_rank`,
`dvec_rank`. A hit found only through the field opens at the
document's best-matching chunk. `doctype` keeps one type: `pdf`, `web`,
`image`, `text`, `note`. The field follows a document's text and
metadata on its own. After migration 0005, or a change to
`store.document_field`, rebuild it and embed:

    prax maintain --only fields        # the field of every document (3n)
    prax work --steps embed --scope all  # then the vectors, chunks and fields

The reason for the field: chunk scoring finds documents *about* a
term, not the document that *is* the thing. "schematic" put a CAD
manual first and the one schematic nowhere
(`docs/eval/retrieval-field-2026-09-10.md`).

### Acronyms

Papers define their acronyms in the text ("antiderivative antialiasing
(ADAA)"). The `acronyms` pass of `prax maintain` (3n; nightly)
collects those definitions from every text artifact into the
`acronyms` table (migration 0008). The library gave 5,887 pairings,
1,826 of them defined by two or more documents. The search expands a
query token that is a known acronym to its phrase on the keyword side,
as a phrase match. The embedder sees the query as typed; expanding it
measured worse.

The same change added one more rank list: chunks that contain the
query's rare acronym-shaped terms, with weight 3. A term counts when it
has at most six letters or digits, or is a known acronym, and appears
in fewer than 50 chunks. "adaa iir" is then decided by the five
documents that say ADAA and not by the thousands that say IIR. A query
made only of such terms weights the keyword list instead. Measured on
the library set in `docs/eval/retrieval-acronyms-2026-09-12.md`: MRR
0.89 to 0.905. Feeding the expansions to the embedder and an all-terms
tier were tried and left off.

## 3e. Graph extraction (Stage 3)

`prax.graph.extraction` sends each document's metadata header and the first
12,000 characters of its text to the model, with a JSON schema
generated from the composed ontology. It writes the returned triples
through `store.link`, each with a confidence and a quoted evidence
string. Triples that do not fit the ontology go to `review_queue`. The
summary goes to `meta.summary`. The document is stamped with the
ontology version, so reruns are incremental.

    prax work --steps extract --scope all -n 20       # a trial, then the rest
    prax work --steps extract --scope all --workers 3   # the backlog, a served model's slots

The extract step never spends money. The worker refuses a Claude model
in `steps.extract`; the promote step, below, is the paid pass. Notes
and empty scans are skipped (`pipeline.MIN_CHARS`, 500 characters).

A prompt the server's slot cannot hold is cut to the share the server
states and asked once more, with `cut: 1` in the stamp. That happens
with a schematic's symbols or a dense script, which have more tokens
per character than the 12 K-character budget assumes. A document that
still fails is remembered (`meta.extraction_error`, the
`extraction-failed` ailment) and not tried again every pass, until the
ontology moves or a bigger slot is up. The summary a local model writes
is bounded at 700 characters and cut at a sentence. Before 2026-09-15
the bound was 300 and the grammar stopped it mid-word; summaries
extracted before then look like that until a pass reads those
documents again.

Settings: `PRAX_EXTRACT_MODEL` (default `claude-opus-5`),
`PRAX_EXTRACT_EFFORT` (default `medium`), `PRAX_EXTRACT=stub` for
tests, `PRAX_EXTRACT=<name>` for an `openai` model of `prax.yaml`
(section 3h: llama-server on this or another machine). The local path
asks for tab-separated lines instead of JSON, under a grammar that
bounds the output to 20 triples (`prax.graph.lineformat`). The extractor name
stamped on documents is then `<model>@<host>`, and its cost is zero.
Bumping the ontology version re-selects every document. Review the
queue in the UI's Review tab (section 3g) or with `store.list_review`
and `resolve_review`.

A document can be read in full. The first reading takes the head and
the closing sections, which is most of a short paper and about 2% of a
book. `prax parts --ids 33767 33771` (or `POST /doc/{id}/parts`) asks
for more: after the first reading, the extract step reads the document
again part by part, with the same model and prompt, whatever the
worker's scope. A part is a run of chunks of at most 12,000 characters
(`extraction.part_chars` in `prax.yaml`, `PRAX_PART_CHARS` for one
run). A new top-level heading starts a new part once the current one
holds 3,000 characters (`extraction.min_part_chars`), so a chapter is
one part or several and short chapters share one. A plan keeps the
window it was made with; a new window applies to documents planned
after it. The reference list, figure captions, code and the front and
back matter are left out. The matter is known by its heading: the
lexicon's `matter` section (contents, index, acknowledgements, in six
languages) and the reference-list headings the chunker knows, matched
whole, so a "Literature review" chapter is read. In the first and last
15% of a book an index or a contents page is also known by its page
numbers, when its heading was lost: a chunk whose words are 30% page
numbers, and the chunks beside it at 15% or more. Each part is sent with the
document's header and a line naming the part (`Part: 4 of 25
(Chapter 3 > Voicings)`). A part is asked only what its own text states:
the model is told not to repeat the authors and venue and not to add what
it knows of the things the text names. A triple it marks AMBIGUOUS goes
to the review queue instead of the graph, except a relation of the
lexicon's `evidence.sure_when_named` whose quote names its target: a
citation such as "Huron (1989a) showed that" stands. What any reading asks follows
the document's genre (the `reading` section of `ontology/genres.yaml`): a
book or a lecture is asked what it teaches and the examples it gives, any
other document what a paper is asked. A 60-page paper is still a paper.

The plan is kept in `meta.parts` with the text's hash and the ontology
version. A new text or version makes a new plan, and every part is due
again. A new first reading that retires the reader's edges clears the
plan too, because the parts' edges were retired with them. A part's
facts are edges of the document like any other, with a `parts-` run;
the first reading's summary and stamp stay as they were. A part the
model cannot read is recorded in `meta.parts.failed` and passed over.
`prax parts` with no ids lists each document's progress: parts read of
parts planned, edges written, review items, output tokens.
`prax parts --ids … --stop` stops one; the edges it wrote stay. The
first readings of the backlog go first, so parts wait while documents
wait for their first reading. A document's own parts wait for its first
reading under the current version too, even when the worker's scope
does not hand that reading out (an imported paper in the daytime
`captures` scope); `prax parts` shows it as "waits for its first
reading".

On a document's page, the "process…" dialog has the same request under
"The graph": "Read in full" says about how many parts the text makes and
which questions its genre gets. Once asked, it shows how many parts are
read, and "stop" ends it like `--stop`. A document stopped halfway offers
"Go on reading in full", and one read to the end says what its parts
linked and sent to review (`capture.routes`, the route `parts`).

### Provenance and upgrading a producer's work

Every edge records its `producer` (a model name, `zotero`, `crossref`,
`page`, `replay`, `manual`, `agent`) and its `run` (a batch id, a
script run, a page revision). `store.provenance_summary` lists live and
retired edges per producer and run. `store.retire_run(producer=...,
run=...)` ends a run's edges when a better pass has replaced them; the
history stays. Edges written before migration 0007 were tagged once
(`store.backfill_provenance`, 2026-09-11). Every edge since carries
both.

### Entity resolution

    prax resolve                        # the plan: sure, twins, likely — nothing merged
    prax resolve --apply                # the sure merges, a job on the door
    prax resolve --apply --twins        # concept+method twins as well
    prax resolve --apply --abbreviations  # an acronym into its phrase
    prax resolve --type author          # one entity type

The sure tier also takes one name in two spellings within a type:
"Carbon 2" and "Carbon2" for any type, and "equalisation" and
"equalization" for a common name. The British forms are the
lexicon's `spelling` section (`ontology/lexicon.yaml`); a proper name
keeps its owner's spelling. The abbreviation tier folds an acronym
into the entity of the same type named by the phrase the library
defines it as ("LFO" into "low frequency oscillator", from the
`acronyms` table). It does so only when that is the acronym's one
meaning in your library, or three times better attested than the
next (`resolution.ABBREVIATION_DOMINANCE`). The phrase survives and
the acronym stays a label, so a search for it still lands. The
nightly round (`schedule: resolve`) applies it with the twins and
the subtypes.

An acronym with rival meanings is not merged ("GIS" is a geographic
information system in some of your documents and a generalized
interval system in others). The same round offers it to you instead:
for each meaning that is an entity of the acronym's type, a pair on the
Review page's "same thing?" tab, held at the top. The pair shows the
meanings and how many documents define each, and its score is that
meaning's share. "Same" merges the pair as for any other, and
"different" is kept, so the pair is not offered again
(`store.offer_candidates`; a worker's new likely pairs do not replace
these). On 2026-11-19 the library had 110 such pairs from 80 acronyms.

The likely tier is listed for you. Only an adjudicator merges it: the
`adjudicate` step of the worker, whose model is `steps.adjudicate` in
`prax.yaml`. Both kinds of model get the same rule for what "the same
thing" means (`resolution.SAME_RULE`, the review guide's rules of thumb).

**A local model** (an `openai` server such as `server-35b`) answers each
pair with one token. Its probability, mapped by a fit on your own
decisions, merges a pair when it is `settle` sure (0.9 by default),
keeps it apart when it is as sure of no, and otherwise leaves it on the
review page with the number beside it. It is free, so a watching worker
runs it with its other passes, without `--spend`:

    steps:
      adjudicate: {model: server-35b, settle: 0.9, platt: {a: 0.79, b: -0.24}}

The fit comes from the review page's decisions:

    python scripts/eval_confidence.py gold OUT     # your decisions, read-only
    python scripts/eval_confidence.py ask OUT      # the local model's number for each
    python scripts/eval_confidence.py platt OUT    # how often it agrees, and the fit

Measured 2026-09-28 on 221 decisions: at 0.9 the local model settled 40%
of the pairs and agreed with 87 of 89 (`docs/eval/confidence-2026-09-28.md`).

**A Claude model** is paid, so the step runs only with `--spend` (or
`spend: true` under `run.worker`), and only when named in `--steps`:

    prax work --steps adjudicate --spend     # the likely pairs to the adjudicate model, once

It agreed with the same decisions less often than the local model (78%).
Each pair is one line of a forty-line question. A yes is a merge. A no
is recorded on the pair (`entity_candidates.decided`), so the next
week's computation of its type does not ask again. The worker says
what a pass cost. Measured 2026-09-17: 8,242 pairs, 3,683 merged, 4,559
kept apart, $2.59 with Opus 5, a tenth of a cent a decision.
`scripts/resolve_entities.py --commit --adjudicate` does the same from
a process that opens the database file, for a host without a worker.

**The review page decides the rest by hand** (Review, the tabs beside
the queue of facts that did not fit; the guide is `docs/review.md`):

- *same thing?* — the likely pairs nobody has decided (740 on
  2026-09-27), closest names first. Same folds the one with fewer edges
  into the other, under a run of its own. Different is never asked again.
- *one name, several things* — the `split-names` list: one name held by
  things of unrelated types. One thing keeps it as the type chosen and
  folds the others in; several things keeps them apart.
- *merges to check* — merges already made whose names are one word
  apart (`preorder`/`postorder traversal`), or where a name was folded
  into a narrower one (`Kalman smoother` into `extended Kalman
  smoother`). Right marks it checked; wrong splits it
  (`POST /graph/unmerge-entity`, one merge rather than a whole run).
- *from other libraries* — another library's entities, from a graph
  file of `prax-graph/2` (`prax import graph`), whose name a thing here
  answers to (`foreign_entities`, state `likely`). Their edges are held
  until the answer: same thing, a thing of its own, or leave out
  (`POST /graph/imports/decide`; undo is `POST /graph/imports/undo`).
  `docs/global-ids.md` has the order an import settles them in.

Every decision is a pair in `entity_candidates` signed `human`. That is
what keeps it from being asked again. It is also the gold sample a
model's confidence is measured against (docs/PLAN.md, Q). Undo takes
back the merge and the record, so a slipped click is not left as a
label.

Sure merges need no model. They are equal names after normalization
(case, accents, punctuation, plural, suffixes), and author initials
that abbreviate exactly one full name. Likely merges are close by name
embedding, for concepts, methods, tools, datasets and venues only, and
merge nothing unless an adjudicator says yes. The embedding is a
worker's, never the door's. The `resolve` step of `prax work` takes one
type's names from the door, embeds them, finds the pairs at or above
the threshold (0.92) and posts them. It works a block of rows at a
time, so 30,000 names cost a few hundred megabytes, not the square.
The door keeps the pairs (`entity_candidates`, replaced whole per
type). The plan reads them from there and skips any pair whose entity
has since been merged. A type is computed again after a week; `prax
resolve` says when each was. Embedding 138,000 names inside the door,
and the square of similarities after, crashed it once (2026-09-17). It
embeds nothing now. A merge sets `entities.canonical_id`. Nothing is
deleted; `traverse` and the UI follow the pointer. Undoing a merge is
clearing that column.

### Promoting documents to the expensive model

The local pass reads everything once. The papers you work with deserve
the richer pass, which finds claims and relations between methods. A
document is flagged in `meta.promote` from its page ("process… →
Promote to the expensive model") or from the Promote view's
candidates. Claude Code flags one through the `promote` MCP tool. The
store itself flags a document when it joins a project or becomes a
synthesis source. The candidates are scored by project
membership, synthesis sources, notes on the document and citations
from other library documents. The flag queues; nothing is spent until
the pass runs. The pass is a work step the worker takes only when
named, and only with `--spend`, which is the asking:

    prax work --steps promote --spend          # the flagged documents, once each
    prax work --steps promote --spend -n 5     # five of them

Without `--spend` the worker says the step is paid and touches
nothing. A watching worker never asks for the step at all: `--steps`
names the free passes (`parse,titles,extract,embed,resolve`,
`prax.steps`), and the paid ones are named on purpose. So a flag can
sit at "pending" with nothing broken. The door says so rather than
leaving it at that. `GET /promote` carries `waiting`: the step, its
model, whether it is paid, when a worker last asked for it, why
nothing is doing it, and the command that would. The Promote view and
the process dialog print that line. To leave the pass running, give the
worker role the step and the money in `prax.yaml`, with a budget to
bound it ("Models that cost money"):

    run:
      worker: {steps: [parse, titles, extract, embed, resolve, promote],
               spend: true}
    budget: {daily_usd: 2}

A promoted image is first described again by the promote model, and
the extraction reads that. The model is the `promote` step in
`prax.yaml` (section 3k; default Sonnet 5, `max_triples: 30`). A
flagged document counts as done once that producer's stamp is in its
extraction history, so the pass is idempotent and a later local pass
does not undo it. Both producers' edges sit side by side. `GET
/promote` returns the flagged list with status and the candidates.
`POST /doc/{id}/promote` sets the flag and `DELETE` clears it.

### What a document is waiting to be read by

A reading request is a row of the `readings` table, and a document may
hold several at once: the crops of its vector figures, the readings of
its pictures, the formulas of a marker read. Asking for one never
replaces another, asking twice for the same one changes nothing, and
`prax reread` over the library no longer wipes what was already queued.

A worker takes them oldest first, before any other parse work and
whatever its scope. At most one reading of a document goes out per
batch: two annotating readings are computed from the same text, so the
second would undo the first. What finished stays on the document as
`meta.reading` and on its row, which is what the page and the Jobs view
show. `prax readings` lists the queue; "cancel" on a document page
withdraws what it is waiting for.

### The figures nothing could extract

A `figure` chunk is a caption plus, usually, a reference to the picture
it claims. `pymupdf4llm` places that reference for an embedded image
object, and a scientific plot usually is not one: a page of the first
paper tried holds 65 vector drawings and no images at all. Of the live
store's 108,781 figure chunks, 55,607 were captions with nothing behind
them.

The `figure-crops` reading renders the region instead of extracting an
object (`prax.parsers.figures.add_crops`, "process… → Render the figures
nothing could extract"). It works on a caption whose figure has no picture anywhere in the text.
It finds the caption on its page, gathers every drawing and image above
it that overlaps its column, and stops climbing at a gap of white space.
That rectangle is rendered at 150 dpi and inlined as a data URL, and the
door files it like any other inlined picture. Whatever
is in the rectangle comes out — paths, rasters and the labels drawn
inside the figure — which is also why a crop beats an extraction for a
plot whose panels are raster and whose axes are vector.

Three things it leaves alone. A caption whose figure is already placed,
because the extractor writes the picture *and* leaves the caption in the
prose, so the same figure appears twice. Prose about a figure: "Figure 2
shows a recorded performance" is a sentence, not a caption. And a
caption with nothing drawn above it. Measured over a sample: about three quarters of
the bare captions render, the rest are left as they were.

No model runs, so it costs seconds a document. The pictures it makes are
then unread, which is the vision pass's business and a separate
decision.

### What language a document is in

`meta.lang` holds an ISO 639-1 code, written when the text is indexed
(`prax.text.language`) and filled in for everything older by the `languages`
pass of `prax maintain`, which reads only documents that do not say
yet. The document page shows it beside the text stamp.

The detector is `py3langid` (a 4.6 MB pure-Python wheel in the `ingest`
extra) narrowed to the languages this host expects, which is what makes
a short text reliable:

    parse:
      languages: [en, de, fr, es, it, nl]   # the default

Without the package a stopword count over the same sample does the same
job for those six. Either way the answer may be nothing: a title, a
page of numbers or a two-line note carries no language, and that is
allowed everywhere.

Recording the language is what the two passes below need, and what
the embedder measurement used
(`docs/eval/retrieval-multilingual-2026-09-24.md`: the multilingual
model is worse in *both* languages on this library, so the embedder does
not change).

### One language for the document field

The library is written in one language — `graph.language` in prax.yaml,
English unless you say otherwise:

    graph:
      language: de     # or en, fr, es, it, nl

It is what the extraction prompt asks for, what the summaries and
vocabulary passes normalize to, and which of a thing's names the graph
shows. One setting rather than two, because a library has one language
the way it has one ontology. Changing it is not free: every summary in
the old language becomes work for the `summaries` step and every common
name work for `vocabulary`. Both run on the local model, so the cost is
time rather than money.


`meta.summary` is most of what `documents_fts` and the document vectors
search, so the language it is written in decides which queries can reach
a document at all. Nothing chose it until 2026-09-24: the extraction
prompt said nothing, so the model followed the source when it felt like
it, and only 12% of German documents were described in German — random,
not bilingual.

The field is English now. The prompt says so, and the `summaries` step
brings the older ones into line:

    prax work --steps summaries --scope all

It reads no document — the summary itself is the whole input — so it
runs on the local model in seconds a piece and costs nothing. It is a
watched step, so a worker asks for it without being told, and the queue
is normally empty.

Nothing is thrown away. `meta.summaries` holds every summary there is,
keyed by language, so the German one of a German document survives the
English one that replaced it; `meta.summary_lang` says which language
the canonical one is in, and the `languages` pass of `prax maintain`
fills it in for anything that arrives without it. A summary too short to
place claims no language and is never handed to a model.

If a model hands its instructions back with the answer — four of the
first eight came out as `Document title: …` — `prax heal --check
labelled-summaries --apply` takes the label off; no model call, and the
English underneath is usually right.

### One name per thing: the vocabulary pass

The graph's half of the same problem. `Olivenöl` had ten documents
behind it and `olive oil` one, so a walk from either reached half the
evidence; `Speicherverwaltung` sat beside `memory management`,
`kurzzeit-fourier-transformation` beside `short-time Fourier transform`
and its 92 edges.

    prax work --steps vocabulary            # a watching worker asks for it too

Which names may be folded at all is the ontology's `naming:` key: a
`common` type names a kind of thing, which every language has its own
word for, and a `proper` one names a particular thing whose name is the
same string everywhere. `Clara Schumann` is never translated.

Which names are not English is asked of the **library**, not of a rule
per language: a name that occurs in the text of an English document is
an English name, and one that occurs nowhere in the English half is a
candidate. That needs no German endings, and it caught
`psycho-acoustique` — French — with no French anywhere in it.

Then the local model answers and the answer is recorded as evidence:

- an entity of the same type already called that → the two are merged;
- nobody called that yet → the entity is renamed and the name the
  document used stays as a label in its own language, so a German search
  still reaches it;
- an entity of *another* type called that → a review item, not a fold.
  `Olivenöl` is an `ingredient` where `olive oil` is a `concept`, and
  which is right is a question. The queue caught `aktie` against an
  entity named `stock` typed as an **author**.

The run signs every label and every merge, so a round is undoable whole:

    prax resolve --unmerge vocabulary-20260924T051618

Every entity that run folded stands on its own again and every one it
renamed is called what it was called. Use it after a bad round rather
than repairing rows: tighten the check, take the round back, run again.

The pass over the library on 2026-09-24 decided 1,435 names — 556
renamed, 309 merged, 509 already the word English uses, 89 type clashes
queued — in about half an hour of the local model.

### What a capture carries that is not the document

A snapshot of a blog post or a video keeps the comment section under
it and the advertising inside it. Both become their own chunk and are set
aside, as a reference entry is. They stay in the text artifact and are
never embedded. A search passes over them unless it asks for that
kind, and an extraction does not read them. The document view folds
them to one line.

The comment section is the `## Comments` heading the HTML parser
writes, at the end of a page with some document above it. A paper's
"Discussion", and a tutorial whose last section is about writing
comments, are the document's own.

An advertisement is a run of pieces (`prax.text.furniture`). There are three
ways in. One piece says outright that it was paid for: "today's
sponsor", "paid promotion", a German page's "Anzeige" on its own line.
Or it names a sponsor and makes an offer beside it, which is a code, a
discount or a trial. Or it makes that offer with a link to take it up. A funding acknowledgement is none of those:
"Research sponsored by the U.S. Department of Energy" stays part of
the paper. The run then reaches over the pieces beside it that name
the same brand, which is where a sponsor read begins and ends. It
takes the frames inside it with it, so the vision pass never reads the
sponsor's slides.

A recipe's ingredient list is the other way round: one chunk because
four fragments say nothing, and not set aside at all. `data` holds the
servings and every line with its amount, unit and note
(`prax.text.ingredients`); the line as written is kept beside them.

All three are the chunker's, so they arrive with a re-chunk. One
document at a time from its page ("process… → Chunk the text again",
`POST /doc/{id}/rechunk`), the library with `prax maintain --rechunk`.
A chunk whose text did not change keeps its id and its vector.

### Reading the graph again

The extract pass reads a document once per ontology version and
domain set. To have the local model read one again now, without
changing anything else: "process… → Extract the graph again" on its
page, or `POST /doc/{id}/extract`. The stamp goes to the history,
`meta.extraction_stale.requested` says who asked, and the worker's next
extract pass takes the document before its backlog, in the captures
scope too. The new reading retires the producer's earlier edges, which
stay as history (invariant 8). The dialog reads `requested` until the
pass has run.

### When a fact holds: the `worlddates` step

An edge's `world_from` and `world_to` say when its fact holds in the
world, where a source says so (invariant 8). The general extraction
rarely fills them. The `worlddates` step (`prax.graph.worlddates`) reads
only the sentences of a document that hold a year and a word of time
(`world_time:` in `ontology/lexicon.yaml`), asks a served model which
facts they date, and asks it again of each fact, as a yes or no against
its sentence. A fact is written when that judge's P(yes) reaches
`supported`, and its quote and dates are in the sentence. An undated
edge of the same fact and document is ended and stated again with the
dates (`corrected_by` in `why`); `prax`'s `restore_run` with the batch's
run name (`worlddates-<stamp>`) undoes a batch. Measured in
`docs/eval/world-dates-2026-10-06.md`.

The step is watched but has no model by default. To turn it on:

    steps:
      worlddates:
        model: server-27b-u   # a served model: the judge reads log probabilities
        supported: 0.9        # the judge's line; 18 of 18 kept facts right at 0.9

A document is read once per text (`meta.world_dates`, with the text's
hash and what was written). `scripts/bench_world_dates.py` runs the
step over a sample read-only and applies nothing.

### A document's domains

A document is read against the ontology modules it belongs to, its
domain set in `meta.domains`. The papers are read against `core` plus
`research`, the family photos against `core` plus a `family` module. A
document that is both, such as a relative's thesis or a photo from a
conference, is read against both. No domain set means every module,
which is what the library had before modules existed. The extraction
prompt, the grammar and the JSON schema are built for that subset. The
document itself is a `paper` where the research module is loaded and a
`document` otherwise. The stamp carries the subset's version
(`core1+family1`), so a document is due again when one of *its* modules
grows, not when any module does.

Sets come from rules in `prax.yaml`. The first match wins. A rule
without `match` is the default. The `match` keys:
- `source`, `mime`, `path` (the start of the file's path), `collection`
  and `tag`;
- `origin`: a piece of the path the document had where it came from,
  such as a NAS folder or a file ending. A list means any of them;
- `genre` and `subject`: a label at `p` or more (0.5 by default);
- `facts`: the module holding most of what the document's facts name.

A key the door does not know is refused, never ignored. An ignored key
would make the rule match every document. After a new key, restart the
door before running the pass (`prax up --restart door`), and check the
dry run first (`POST /domains/dry-run`):

    domains:
      - match: {collection: Family}
        domains: [family]
      - match: {source: zotero}
        domains: [research]
      - domains: [research]

    prax maintain --only domains        # documents without a set (3n; nightly)

A capture gets its set from the rules as it arrives. The pass is for
what came before the rules, or after a rule changed;
`store.assign_domains(..., force=True)` re-assigns rule-set documents
too.

A set written by hand is never overwritten by the rules. Hand-set means
"domains…" in the document page's action row (a box to tick per
module; `GET /domains` lists them with what each is for, the `domains`
MCP tool for an agent), `PUT /doc/{id}/domains`, `POST` or `DELETE
/doc/{id}/domains/{name}`, or the `set_domains` MCP tool. Adding a
domain keeps the others. Removing the last one puts the document back
in every module. A change under an extraction made against the old set
leaves that reading stale (`meta.extraction_stale.domains_changed`; the
door answers `reread: true`). The worker's next extract pass takes the
document before the backlog, and the new reading retires the old one
with the history kept. A re-run for one domain reads the documents
assigned to it that are not yet stamped with their subset's version:

    prax work --steps extract --scope all      # the backlog pass takes them: a
                                               # document is re-selected when its
                                               # subset's version moved

`search(..., domain="family")` (API and MCP `domain=`) keeps the hits
from that domain. Documents without a set are in every domain. When a
document is read again under another subset, because its domains
changed or one of its modules grew, the same producer's earlier reading
is retired as the new one is applied (`store.retire_reading`, history
kept). Other producers' edges stay.

### What a document is: genres, subjects and the small labeller

A document can carry genres (what it is: a paper, a datasheet, an essay)
and subjects (what it is about: politics, audio, cooking), from
`ontology/genres.yaml` and `ontology/subjects.yaml`. You label them on the Review page's "genre" tab, and the genres step
labels the rest. Two
ways, chosen with `steps.genres.method` in `prax.yaml`:

- `llm`: the local model lists the labels that fit and is asked about
  each, calibrated by the Platt maps in `steps.genres.platt`. About 3 s a
  document on the 4090, and it needs llama-server.
- `small`: the small labeller, bge-small fine-tuned on your labels and
  the local model's. Milliseconds a document on the CPU, no llama-server.
  On your blind labels it reads subjects best of all (F1 0.66) and genres
  about as well as the local model (0.575 against 0.60, `docs/eval/genres-2026-09-29.md`).

The small labeller is trained, not downloaded. It needs the `train`
extra, and for a GPU PyTorch's CUDA build:

    pip install torch --index-url https://download.pytorch.org/whl/cu126
    pip install -e ".[train]"
    python scripts/train_labeller.py --extra teacher.jsonl --activate

It fetches every labelled document from prax, trains on all but
your blind labels, and prints its F1 on those. `--extra` adds labels the
local model gave to documents nobody labelled (a JSON line each with
`view`, `g` and `s`). The run lands in `models/labeller/<run>/` in the data directory.
`--activate` makes it the one the step uses
(`models/labeller/CURRENT`), and only after the exported model gave the
same probabilities as the trained one. Five epochs take under a minute
on the 4090 and some minutes on the CPU (`--device cpu` when the card is
busy). Train again when your labels grow.

Then, in `prax.yaml`:

    steps:
      genres:
        method: small

and the worker labels the documents nobody has labelled, newest first,
on every pass (`genres` is a watched step). A newer run you activate
relabels what the older run labelled, a batch at a time. Your own labels
and Claude's are never overwritten. Documents that already have a domain
set keep it; the nightly rules place only documents without one, and
never a document marked personal or suspected.

### The maths pack

A calculator for formulas that Claude and the local model call: they
write the algebra, and it checks each step and does what they get wrong
(`docs/symbolic-maths.md`). It needs a Python environment of its own,
because SymPy's LaTeX parser needs a newer ANTLR than prax's OCR allows:

    py -3.13 -m venv %LOCALAPPDATA%\prax\maths-venv
    %LOCALAPPDATA%\prax\maths-venv\Scripts\python -m pip install "sympy==1.14.0" "antlr4-python3-runtime==4.11.*"

Then, in `prax.yaml`:

    packs: [maths]
    maths:
      python: C:/Users/<you>/AppData/Local/prax/maths-venv/Scripts/python.exe
      timeout_s: 20

and restart the door (`prax up --restart door`). Claude's `maths` tool
and the surfer's `maths:` action appear on a host that names the pack.
A formula from the library is passed as `chunk:<id>` (the ids are in
search results). Every answer shows how the formula was read: check it
before trusting a result.

### Reading notation

The music pack's `notation` step reads a figure of music notation into
MusicXML. homr reads it. copisteria reads the figures homr finds no staff
on, and reads the others a second time; how far the two agree is kept.
Audiveris can be the second reader on a host without copisteria, but its own
notes are not used. Only figures whose reading names notation are read (the
pack lexicon's `notation_words`). The readers run on the worker's CPU: homr
about 4 s a figure, copisteria 12 s, Audiveris 13 s. Each needs an
environment of its own:

    python3.12 -m venv ~/tools/omr/.venv
    ~/tools/omr/.venv/bin/pip install homr==1.0.*
    # copisteria (Apache 2.0, https://github.com/kobimusic/copisteria), with
    # the weights its README names:
    git clone https://github.com/kobimusic/copisteria ~/tools/copisteria/src
    python3.12 -m venv ~/tools/copisteria/.venv
    ~/tools/copisteria/.venv/bin/pip install -e ~/tools/copisteria/src

Then, in `prax.yaml`:

    packs: [maths, music]
    music:
      homr: /home/<you>/tools/omr/.venv/bin/homr
      copisteria: /home/<you>/tools/copisteria/.venv/bin/python -m copisteria.pipeline
      # audiveris: only on a host without copisteria
      timeout_s: 300

Then restart the door and the worker: `prax up --restart door`, then
`prax up --restart worker`. A supervisor started before the music pack's
code refuses the `music:` section itself. If the door does not come back,
`prax up --stop` and start `prax up` again; a login entry's service does
that on its own.

- **What is kept.** A figure's reading is its chunk's `data.notation`:
  the MusicXML's digest in the archive (`xml`), who read it (`reader`), how
  many notes its top line has, and `agree`, 0 to 1, with the reader that
  agreed (`second`). Without a second reader there is no `agree`.
- **What copisteria may add.** Its reading stands in for homr's only when it
  found a treble, bass or C clef. It takes a line without one for a treble
  staff, and a drum pattern would be found as a melody.
- **A white-on-black figure** is turned before it is read.
- **A figure no reader can read** keeps `failed` and is not asked for
  again. Only the figure's own fault fails it: no staff found, or a reading
  that crashes on that figure. A fault of a reader or the
  machine (a crash, a timeout, a figure not fetched) is tried again, three
  times at most; a batch whose every figure meets one marks nothing and
  stops the worker, so a broken homr fails no figure.
- **Asking again.** An administrator hands the figures that failed with
  given words out again:

      curl -X POST -H "Authorization: Bearer $PRAX_TOKEN" \
        -H 'Content-Type: application/json' \
        -d '{"failed": "homr found no staff"}' http://localhost:8000/notation/retry

  It answers how many it queued. Do this once after naming copisteria: those
  words mark a figure only homr was asked about. One both readers gave up on
  says "no staff with pitches, by homr or copisteria". Before 2026-12-13, any
  fault of homr was marked "homr found no staff".
- **When it is read again.** Bump `notation.VERSION` and every notation
  figure is read again. A rechunk or a re-read keeps the mark on the
  figure with the same picture. The MusicXML of an unchanged figure lands
  on the same digest.

Each figure read is also indexed by its tune (plan item AZ 3): the
intervals of its top line, in quarter tones, with the rhythm as ratios.
Two figures of one tune match in any key and at any speed. Ask for them
with the MCP tool `melody`, or the door's `GET /melody`:

    GET /melody?figure=2895006          # figures like this one
    GET /melody?intervals=4,3,3         # up a tone, then two 3/4 tones

Each hit is a figure and its document, with a `score` from 0 to 1. The
score says how much of the query's line occurs in the figure. A figure
asks with its first 64 steps (`tunes.MAX_QUERY`). A typed run is 16
intervals at most (`tunes.MAX_TYPED`); a longer one is refused. A query
asks the index for 512 words at most (`tunes.MAX_WORDS`): its words as
written first, then the other readings of its quarter tones.

- **Where it is kept.** In the `melodies` table, by the picture's ref,
  with its own full-text index (`melodies_fts`, migration 80). A plain
  search never meets the words.
- **Filled when.** The notation step indexes each batch it files. The
  `melodies` pass of `prax maintain` indexes the readings filed before,
  and all of them again after a change of `melody.VERSION`. It also
  forgets the melodies no figure holds a reading of any more.
- **Which maqam.** A book of notation prints a piece's title above its
  staves, and the title names the maqam: "Sama'i Saba", "Mowachaha
  maqam Rast", "مقدمة موسيقية من نغم السوزناك", and in Turkish the makam
  first: "Hicaz Peşrev". The `pieces` pass of
  `prax maintain` reads those titles and states the piece `in_mode` the
  maqam, sourced to the book, so `traverse("maqam Saba")` reaches the
  pieces in it. The names and their spellings are the music lexicon's
  `maqamat`; the words a title puts before them are its `title_words`.
  Add a spelling there when a book prints one the pass misses.
  The pass also keeps which read figures stand under each title
  (`meta.pieces.figures`), so `melody(intervals="4,3,3", maqam="Rast")`
  searches only the figures of the pieces the graph holds in Rast now.
  Any spelling the lexicon has works ("bayati", "بياتي"); a name it has
  not is refused. The filter follows every live `in_mode` fact into the
  maqam, whoever stated it, to the piece's entity and the figures its book
  keeps under it: a person who corrects a piece's maqam moves its figures,
  and a rename or a merge of the piece keeps them.
- **Quarter tones.** No reader writes them yet, so a maqam's figure is
  indexed in its Western rounding. A query's quarter-tone note is searched
  as written and a quarter tone up and down (`melody.turns`): `4,3,3`
  also asks for `4,2,4` and `4,4,2`, and its score is 1 on either. The
  quarter-tone notes are the smaller class of the query's pitches, odd or
  even counted from its first note (the odd ones when the two are equal).

### Typing rules over the queue

A model's misfits are systematic:

- the document typed as what it is about ("this manual" as a tool);
- `authored_by` written backwards, or with authors on both ends;
- `cites` for a tool or method the paper uses;
- `about` for a claim it makes or a paper it discusses;
- in the studio domain, the document put where its device belongs
  ("the manual has this feature", moved onto the device the document
  describes).

The door applies the rules in `prax.graph.review.apply_typing_rules` to a document's
items right after its extraction. Over the whole queue they are the
`review` pass of `prax maintain` (3n), which the nightly task runs: a
replay against the current ontology first, then the rules.

    prax maintain --only review

A rule retypes, flips, renames the relation, or drops what no relation
can hold. It never invents. What it links is written as INFERRED edges
with the producer `typing-rules/<rule>` — the pass, then the rule that
decided it — and one run id per pass, with the item's evidence and
source document, so a pass can be retired like any other producer's and
a *rule* can be judged on its own edges.

Until 2026-09-24 the producer was the bare `typing-rules`, so of 22,855
edges none said which of sixty-odd rules wrote it, and no rule could be
measured after the fact. What was measurable instead, against the typing
model where both had spoken about the same pair of names, is
`docs/eval/typing-rules-2026-09-24.md`: the rules have no opinion on 93%
of those items, and of the rest `funded_by` agrees with the model 94% of
the time while `affiliated_with->written_at` differs on 54 of 56. Four
rules decide 76 edges between them and agree on 2. Before changing any
of them, let the stamped pass run and measure per rule directly. Unmapped items are covered too, when the relation the
model named and the shape of the names decide the case. Those cases
are affiliation between a person and an institution, supervision
between two people, authorship between a title and a person, funding,
who built a tool, and a mention whose reason names what kind of thing
it is. Items the rules do not cover stay open as evidence for the next ontology version. v5
(`docs/ontology-v5.md`) came out of that evidence.

Numbers: after the local backlog of 2026-09-12 the first pass closed
2,898 of the 4,300 typed items as linked (2,468 new edges, 430 already
in the graph) and dropped 769. A second batch of rules after the v5
re-read (placeholder names, a cited "document" that is a paper, a
listed "person" who is the author, venues, cited titles) linked 3,091
and dropped 3,390 of 25,827. Research v6 and a replay took 6,680 more.

What no rule can decide goes to a model (`prax.graph.typing_pass`): an item
with no types at all, or "X about Y" with nothing but the names. A
batch of two dozen items is sent with the document's title, its own
type and the ontology subset it is read against, and answered as `<n>:
<type> -> <type>` or `none`. An answer that fits the ontology becomes
an INFERRED edge with producer `typing:<model>`, after the same remaps
the rules use (a "cited" tool is used, a "cited" person is mentioned).
`none` drops the item. A misfit stays open. The model is the `typing`
step (`prax.yaml`, or `PRAX_TYPING=…` for one run):

    prax work --steps typing -n 10           # ten requests of up to 40 items
    prax work --steps typing --watch          # until the queue is typed

This is a work step (3l). The door hands out batches of untyped items
with their documents' titles and domains, the worker asks the typing
model, and the door applies the answers. A misfit keeps the types the
model gave it, so it is not asked again, and the rules or a later
ontology can take it. The step runs only when named. A paid typing
model is refused.

On 480 items of the live queue the local 35B linked 263, dropped 21 and
left 48 misfits, at about 30 s per request of 24 items on the 4090.

## 3f. Citation network

`prax.importers.citations` asks OpenAlex or Crossref for each
document's reference list and citation count, by DOI or by exact title
with `--resolve-titles`. It writes `paper --cites--> paper` edges with
the source and work ids as evidence. A reference that is a library
document is named by that document's title. `meta.citations` holds the
citation count and makes re-runs skip. No key is needed;
`PRAX_CITATIONS_MAILTO` joins the polite pools. Crossref answers in
half a second per request. OpenAlex needs fewer requests but was
unreachable for hours on 2026-09-10, hence two sources behind one flag.

    prax import citations --dry-run                        # the selection's size
    prax import citations --source crossref                # a job on the door
    prax import citations --source crossref --resolve-titles   # DOI-less ones too, by title
    prax import citations --refresh -n 50                  # fetched ones again

The door fetches: it has the DOIs, and `citations.mailto` in prax.yaml
for Crossref's polite pool. The job's note counts resolved documents,
edges and requests as it goes.

Both sources also name the work's licence when they know one, and the
import keeps it as `meta.licence` (by `crossref` or `openalex`). A third
source reads only that: `--source arxiv` asks arXiv's OAI-PMH record of
every paper with an arXiv id (`meta.arxiv`) for the `<license>` its
submitter chose (`prax.importers.arxiv`). It speaks of the copy arXiv
serves, so it ranks above the bibliographic records and below the line
the text prints about itself; a document a person or its own line gave
a licence is not asked. arXiv wants one request every three seconds,
so 300 papers take 15 minutes. Each document is stamped
`meta.arxiv_record`, found or not, and asked again only with
`--refresh`. Only the paper's id goes to arXiv.

    prax import citations --source arxiv --dry-run         # how many would be asked
    prax import citations --source arxiv                   # a job on the door

A person's word is above every source: the document page's
"properties…" dialog sets a licence ("CC BY 4.0", "MIT" or the terms'
URL, read by `prax.text.licences.given`) with `PUT /doc/{id}/licence`.
It keeps the source's licence it overrides, and "take back" (`DELETE`)
puts that back.

Four documents in five have no DOI for Crossref to answer, but their
reference lists are in the parsed text. The `references` pass of `prax
maintain` (3n) reads them by rules: the entries under a
References/Bibliography heading, each into surnames, year, title and a
printed id. It matches each entry against the library's document field
by title, creators and year, with a score. A printed DOI or arXiv id
gives an `EXTRACTED` edge. A title match over the threshold gives
`INFERRED`, with the score in the evidence ("references: [12] 'Title
as printed' (2018), score 0.93"). Several candidates within a margin of
each other, the twins of one paper, each get `AMBIGUOUS`. Nothing
outside the library is named; the Crossref edges do that. Measured on
the library (`docs/eval/references-2026-09-20.md`): 6,551 sure links
from 1,612 documents, three quarters of what Crossref found, and 5,629
links from documents Crossref could not resolve.

Each entry is a `reference` chunk. The chunker cuts them under the
heading; run `prax maintain --rechunk` once for a library indexed
before that. The chunk's `data` holds what the entry names and, after
the pass, the document it cites. The document page shows the entry
with a link to that document ("likely 0.93" for a title match, "?"
between twins). An in-text marker like "[12]" in the prose links to
what entry 12 cites, or to the entry itself when nothing in the library
matched. Reference chunks are never embedded and stay out of a search
unless asked for with `kind=reference`: an entry matches every author,
venue and year in the library and says nothing the cited paper does
not say better.

    prax maintain --only references     # the documents whose text changed since

### Review queue and ontology growth

The review view (`#review`) filters by relation and by unmapped versus
typed items, drops all matching items in bulk, and replays typed items
against the current ontology. The same replay is the `review` pass of
`prax maintain` (3n), run nightly. The proposal for ontology v2, built
from the queue's numbers, is `docs/ontology-v2.md`.

## 3g. Pages: notes, projects, topics

Pages are Markdown documents in the store (rationale R15). In the UI,
"add a note" on any document creates an addendum page linked to it
(`annotates`). The Pages tab creates topic and project pages and lists
them. "edit page" opens the editor, and every save is a revision with
an author. The context column offers "add to project" (`part_of`).
From code or the MCP door the calls are `write_page`, `append_page`
and `get_page`.

    PUT  /page/{slug}        {text, title?, kind?, author?, note?, annotates?, part_of?}
    POST /page/{slug}/append {section, heading?}         # the agent's way in
    GET  /page/{slug}, GET /page/{slug}/revision/{n}, GET /pages?kind=
    POST /project/{slug}/members {doc_id}

An agent revision over a human one is refused (HTTP 409, MCP error).
`append_page` adds a section instead. A `synthesis` page (ontology v4,
`docs/ontology-v4.md`) draws on several sources: its `annotates` list
becomes `synthesizes` edges, and extraction may give it claims the
papers support or contradict. Pages are extracted and embedded like any
document, so a topic page's concepts enter the graph. The extractor's
header carries `Kind: page` or `Kind: project`.

Two kinds of page keep themselves (`prax.answering.questions`, `docs/ask.md`
"Standing questions"). A `question` page holds an answer the door asks
again when the library learns something about it: a document that
arrived since ranks for the question, or shares two of the answer's
entities, or a source was read again. The new answer is an agent
revision whose note names what changed; the sections you appended
under the answer are kept. A `briefing` page is the day's "What
arrived". Neither is ever a search hit or an ask's evidence, because
both are the model's own words.

    prax ask --answer --stand how does ADAA handle a stateful nonlinearity
    prax questions                      # each question, and what is new for it
    prax questions --ask [SLUG] [--force]   # ask again what is due, as a job
    prax questions --briefing           # the day's page too
    schedule:
      questions: "06:30"                # in prax.yaml: the check daily, the briefing after

A standing question can also live inside a page of your own, between
your notes, as an ask block (`docs/ask.md` "Ask blocks"). It is two
HTML comments, which the editor's "+ standing question" writes for you:

    <!-- prax:ask id=q1 "how does ADAA handle a stateful nonlinearity" -->
    <!-- /prax:ask id=q1 -->

Saving the page answers it: the interior is filled, and the tail is
closed with the interior's hash and the day. From then on it is checked
and re-asked like a question page. The interior is replaced; nothing
outside the markers is touched. If you edit inside the block, the pass
leaves it ("edited by hand"). "answer anew" in the UI, or `prax
questions --ask SLUG#q1 --release`, replaces it. A `<!-- prax:keep
-->…<!-- /prax:keep -->` region inside the block survives every answer.
`prax questions` lists blocks as `slug#id`. A page's `[title](#doc/N)`
links are its `annotates` edges.

### Moving and renaming a page

A page belongs to at most one project and sits under at most one page.
Both can change without its text changing (migration 67):

    POST /page/{slug}/move   {part_of?, parent?, note?, author?, dry_run?}
    POST /page/{slug}/rename {slug, note?, author?}

In `move`, `part_of` names the project page by slug, and `""` takes the
page out of every project. `parent` names the page it sits under, and
`""` puts it at the top. A field left out stays as it is. The page's
other live `part_of` edges to a project are ended (`valid_to`), so a walk
`as_of` an earlier moment still finds the old membership. This includes
an edge someone made by hand with `link`, which names the project's page
as a `page` node rather than a `project` one; membership is read by the
project page's title either way. A page that sat under another project's
page, even only in the tree, moves under the named project's page unless
`parent` says otherwise, and so does a page at the top that changes
project. The parent must be the project's page or a page
in the project; a cycle or a missing page is refused before anything is
written (409 or 404). A move to where the page already is answers
`changed: false`. `dry_run` answers the plan and writes nothing.

`rename` gives the page a new slug. The old slug stays the page's name
for ever (`page_aliases`): `get_page`, `append_page`, `update_section` and
`write_page` under it reach the same page, `get_page` says `asked_as`,
and no other page may take it, which the database also refuses. A
project's page keeps its slug, because the slug is its project's name.

Each is a revision with `change` `move` or `rename`, the note, the author
and the text hash of the revision before. It writes no one's words, so
an agent may move a person's page. Whose a page's text is stays the last
`text` revision's author, and an agent's write over it is still refused.

A long page is read in windows. `GET /page/{slug}?text=false` answers
where the page sits (`projects`, `ancestors`, `children`, a project's
`members`), its `aliases`, its revisions, `text_len` and `text_hash` (the
sha256 of the whole stored text's UTF-8 bytes), without the text.
`?offset=&limit=` reads characters `offset` to `offset+limit`, with
`next_offset` until the end. `write_page` with `expected_text_hash` is
refused with 409 when the page changed since that hash was read, and
every write answers the stored text's hash and length. An append or a
section write that leaves a page past `PAGE_LARGE` (200,000 characters)
answers `large`: split it (below). The MCP tools are `move_page`,
`rename_page`, `split_page` and `get_page(text=, offset=, limit=)`.

### Splitting a page

    POST /page/{slug}/split {level?, note?, author?, dry_run?, expected_text_hash?}

A split cuts a page at its headings of `level` (2 cuts at `##`; left
out, the highest level the page has two headings of) and changes no
word. The page keeps its id, slug and history and becomes the index:
its text before the first cut, then a link to each child. Each section,
from its heading to the next, becomes a child page under the index:
slug `<slug>-<heading>`, title `<title>: <heading>` (with `-2` or `(2)`
when taken), in the page's projects, with its sensitivity and the
person's decision on it, its domains, and the state of the ask blocks
it holds. The index's own text and the children's texts add up to the
page's text byte for byte, or nothing is written.

Each child takes over the page's chunks in its span, ids and vectors
with them, so a citation `#doc/N?chunk=M&find=…` made before the split
still names a chunk that is there, in the child. `GET
/doc/{N}/cited?chunk=&find=` answers which child and chunk
(`store.cited_place`): chunk M when a child of N holds it, else the
chunk of a child holding the words of `find`, children of children
included; 404 when none does. The document view follows it when the
index no longer holds the words. The page's `[title](#doc/N)` links
become the children's `annotates` edges, as any link does. An edge
given as `annotates` with no link behind it ends on the index when a
child links the same document.

The index and the children are written as the author of the page's last
text, so a person's page split by an agent is still a person's, and the
note says who split it. Refused (409): a project's page, whose text is
its project's note; fewer than two headings at the level; a cut inside
an ask block or a `prax:keep` region; a page that changed since
`expected_text_hash`. The index records each split in `meta.page.split`.

## 3h. Local models (optional)

A local model runs in **llama-server**, llama.cpp's HTTP server, on the
machine with the GPU. prax talks to it as an `openai` model in
`prax.yaml` (section 3k). Nothing of the model lives in prax's own
process: the door stays lean (invariant 7), the worker stays small, and
one server serves extraction, titles and ask at once through its slots.
The measured choices are in `docs/eval/extractors-local-2026-09-11.md`
(Qwen3.6-35B-A3B on a 24 GB card, 4–5 s per document with 3 slots) and
`docs/eval/local-llm-2026-09-08.md` (Qwen2.5-7B on an 8 GB card).

    # llama.cpp release binaries (CUDA, Vulkan, Metal or CPU builds):
    #   https://github.com/ggml-org/llama.cpp/releases
    # unpacked to %LOCALAPPDATA%\prax\llama.cpp on Windows, ~/.local/share/prax/llama.cpp
    # or the PATH elsewhere (Homebrew's llama.cpp puts llama-server there);
    # paths.llama_server in prax.yaml names any other place
    prax models fetch server-35b       # repo and file from prax.yaml, once

The server is then a `serve:` block on the model's entry in `prax.yaml`
and a line under `run:`. `prax up` starts it (4b): the port from
`base_url`, the context per slot from `n_ctx`, the file from `repo` and
`file` (or `serve.path`):

    models:
      server-35b:
        kind: openai
        base_url: http://127.0.0.1:8080/v1
        model: <name the server reports>    # the producer name on edges
        repo: unsloth/Qwen3.6-35B-A3B-GGUF
        file: Qwen3.6-35B-A3B-UD-Q4_K_S.gguf
        n_ctx: 16384
        serve:
          slots: 2
          mmproj: mmproj-F16.gguf   # the projector beside it: the same server describes images
          cpu_moe: 2                # a card that also drives the display: see below
          ubatch: 256
          image_max_tokens: 1024
    steps:
      extract: {model: server-35b}
      titles:  {model: server-35b}
      ask:     {model: server-35b}
    run:
      llama-server: {model: server-35b}

`prax up --status` shows the role as *starting* until the model is
loaded, which takes three minutes for the 35B when cold, and *up* once
its `/health` says so. Its output is in `<data
dir>/logs/llama-server.log`. The command line prax builds is
`prax.host.roles.llama_argv`: `--flash-attn on`, the KV cache at `q8_0`,
`--n-gpu-layers 999`, `--load-mode mmap`, thinking off, `--metrics`, no
web UI. `serve.extra` appends arguments of your own.

The grammar-constrained line format (`prax.graph.lineformat`) needs a server
that honours the `grammar` field. llama-server does; vLLM does not.
Thinking is off unless `serve.thinking: true`. That matters for models
that think by default (Qwen3.x, Gemma 4), because thinking tokens
would break the grammar. Memory on a Windows host is covered in howto
3l, "Jobs". An 8 GB card fits a 7–8B model at Q4 with an 8 K context.
A board without a usable GPU leaves the steps at `none` or points them
at a server elsewhere on the private network.

**A card that also drives the display.** The 35B-A3B at Q4 with three
8 K slots took 22.1 GB of a 4090's 24.5 GB. The projector with its
compute buffers pushed that to 23.7 GB, the desktop's own programs were
starved, and the display froze (2026-09-14). Measured by the server's
own dedicated memory (`Get-Counter '\GPU Process Memory'`):

| `serve:` | dedicated | speed |
|---|---|---|
| 3 slots, projector, `ubatch: 256, image_max_tokens: 1024` | 21.1 GB | 167 tok/s |
| 2 slots, the same | 20.8 GB | |
| 2 slots, the same, `cpu_moe: 2` (in use) | 20.1 GB | 148 tok/s |
| `cpu_moe: 8` | | 23 tok/s |
| `projector_on_cpu: true` | an image took minutes to encode; do not | |

The slot count changes little: a `q8_0` 8 K slot is about 0.3 GB.
`cpu_moe` is the dial that matters. It keeps the expert weights of the
first N layers in RAM, which is a MoE model's bulk. 2 costs a tenth of
the speed, 8 most of it. The desktop wants 3–4 GB for itself.

RAM has a dial of its own. llama.cpp keeps prompts evicted from a slot
in RAM, up to 8192 MiB unless told otherwise (`--cache-ram`). Prax
passes `cache_ram_mb` from `serve:`, 2048 by default for a chat server
(`roles.CACHE_RAM_MB`) and 0 for a reranker, whose prompts are never
alike. On 2026-10-02 the default held 10 GB of RAM for marker's 1.4 GB
OCR model (below).

That last 3–4 GB is not all the desktop's, because **the worker parses
on the same card**. Docling's layout and table models take about 2.2 GB
of dedicated memory while a parse pass runs, which with the compositor's
0.8 GB fills the card to 23.9 of 24.5 GB beside a 20.1 GB server
(2026-09-24). Nothing fails — the driver spills to shared memory and the
pass slows — but it is why a machine that was comfortable while only the
server ran is not while the worker is parsing. Per-process VRAM is the
counter, not `nvidia-smi`, which reports `[N/A]` per process under WDDM:

    (Get-Counter '\GPU Process Memory(*)\Dedicated Usage').CounterSamples |
      Where-Object CookedValue -gt 50MB

Memory on Windows (2026-09-12, a 22 GB model on a 32 GB machine): the
driver backs every VRAM allocation with system commit, so the server
charges 20–30 GB of commit whatever the load mode. `mmap` keeps that at
about 22 GB, because the model's pages are file-backed and evictable.
With IDEs and a browser open, the commit limit runs out first, so a
page file of at least twice the RAM is the setting that matters.
Extraction prompts are about 3,500 tokens in and 1,100 out, so 8 K per
slot is the floor. What a slot costs at 16 K and beyond is in
`deploy/README.md`, "The card on the desktop".

**The mathematics, as LaTeX: marker.** `pymupdf4llm` drops a display
equation; in a two-column paper it is usually a vector drawing. The
library's text for its most equation-heavy papers held 672 references
to numbered equations and 18 `$` characters
(`docs/eval/marker-equations-2026-09-15.md`).
[marker](https://github.com/datalab-to/marker) reads them back as the
paper's own LaTeX, `$$…$$` on a line of its own. The chunker makes a
`formula` chunk of each (3l). marker's tables come out as tables. marker
is a heavy install (1.3 GB of torch and surya; the weights are RAIL-M,
the code Apache 2.0) and never one of prax's dependencies. It lives in
a venv of its own, and its server is a role of `prax up`:

    python -m venv %LOCALAPPDATA%\prax\marker-venv        # ~/.local/share/prax/marker-venv elsewhere
    %LOCALAPPDATA%\prax\marker-venv\Scripts\pip install -r src\prax\host\locks\marker.txt

    run:
      marker: {venv: C:/Users/you/AppData/Local/prax/marker-venv, on_demand: true}
    # parse:
    #   marker_url: http://127.0.0.1:8765   # [PRAX_MARKER_URL] the server the extractor sends PDFs to
    #   marker_mode: fast                   # [PRAX_MARKER_MODE] balanced: the vision model lays out too

The venv is pinned. `src/prax/host/locks/marker.txt` is the lock, and
`prax up` says at marker's first start when the venv differs from it.
After an upgrade has been measured, `prax up --lock marker` writes the
venv's packages as the new lock. `prax up --readers` shows marker's
processes: what each holds of the card and of RAM, its load time, and
the venv against the lock. The numbers come from marker's manifest
(`prax.host.readers.MARKER`) until `prax up` has measured a load.

The server reads through llama.cpp's server with `ngl` layers on the
card (99, all, by default; `ngl: 0` for the CPU). Marker 2.0's OCR,
surya-ocr-2, is a GGUF vision model behind a llama-server of its own.
That server is best a role of `prax up`, `ocr-server`, marker's
companion. It is a `models:` entry like any served model, and its
`model:` must be `datalab-to/surya-ocr-2`, the name surya checks:

    models:
      surya:
        kind: openai
        base_url: http://127.0.0.1:8766/v1
        model: datalab-to/surya-ocr-2
        n_ctx: 12288                 # surya's context per slot
        serve:
          path: C:/Users/you/.cache/huggingface/hub/models--datalab-to--surya-ocr-2-gguf/snapshots/<hash>/surya-2.gguf
          mmproj: surya-2-mmproj.gguf
          slots: 4                   # surya's default is 8
          cache_ram_mb: 0            # page images: no prompt is ever reused
          kv_type: f16               # as surya runs it; q8_0 is prax's default
    run:
      ocr-server: {model: surya}
      marker: {venv: C:/Users/you/AppData/Local/prax/marker-venv, on_demand: true, group: card}

The companion has marker's group and `on_demand`. It starts before
marker, stops with it, and moves with it in a swap: `--start marker`,
`--stop marker` and `--swap marker` take both. Marker is told where the
server is (`SURYA_INFERENCE_URL`), so surya starts nothing itself.

Without an `ocr-server` role, surya starts the server inside marker's
process tree, and it stops with marker. The role then tells it
`--cache-ram 0` (`ocr_cache_ram_mb`) and its slots (`ocr_parallel`).
Without the cache setting it held 10 GB of RAM on 2026-10-02. Surya's
own logs (`~/.cache/datalab/surya/*.log`) are never rotated by surya;
`prax up` cuts each to its last 2 MB before marker starts and after it
ends. Marker and its OCR server want about 5 GB of the card, which does
not fit beside a 20 GB model on a 24 GB card. Hence `on_demand`:
declared, started when wanted. Measured 2026-09-16
on the 4090: **2 s a page** through the server against 33 s on the
CPU. The library's 250,000 pages are still days, but the papers whose
formulas matter are an evening:

    prax reread --extractor marker --maths 6 --mime application/pdf --dry-run   # the mathematical papers: how many
    prax reread --extractor marker --maths 6 --mime application/pdf           # the requests placed
    prax up --swap marker                # the card changes hands, and comes back when they are read

With the two roles in one group (4b) that is the whole evening: the
supervisor stops llama-server, starts marker, and puts them back the
other way round when the door says no marker request is left. The long
way, without a group, is still there:

    prax up --stop llama-server          # the card free
    prax up --start marker               # ten seconds, then a minute for its first request
    prax reread --extractor marker --maths 6 --mime application/pdf --wait --timeout 420   # or --ids 9549 9813 …
    prax up --stop marker                # its llama-server ends with it
    prax up --start llama-server         # the formula readings the door asked for run once it is up
    prax readings --wait                 # until those are read too; then the extraction follows

Six lines, the same in bash, zsh and PowerShell (`;` between them for
one line), and nothing else. `reread --wait` prints the count as it
moves and returns when no marker request waits (exit 2 on the timeout,
minutes). `prax readings` shows the queue per extractor whenever you
look. `prax up` is the same swap on every platform. The night of
2026-09-16 did this with two hand-written watcher scripts that guessed
at "stuck" and "nothing moved in an hour", and both guessed wrong. The
queue itself is the signal.

`--maths` is the density of references to numbered equations in the
prose: a "(4)" between words, counted per 10,000 characters, with at
least 15 of them in the document. 10 is a mathematical paper, 6 a paper with equations, 3 anything
that numbers a few. This library has 111, 281 and 606 PDFs at those
marks: 40 minutes, two hours and four and a half hours of the card. A
marker read that produced display equations asks the door for their
readings itself (the `formulas` step named, a local model), so an
evening is the two swaps and the one request. The extraction follows,
since the text changed under it. A reading whose server is the paused
one waits, deferred, and comes round once the card is back (7).

**The pictures of a scanned book.** A scanned page is one image, so
the figure finder has nothing to point at. marker's layout finds the
figures inside the page and crops them, and prax keeps those crops. The
parse inlines each as a data URL captioned `Picture on page N`, with
the "Figure N" line under it when there is one. The door files it in
the archive as a content-addressed artifact before indexing, and
references it like any figure. This is the one kind of figure not
served out of the original, since the original holds only the page.
The vision pass reads them with `prax reread --extractor figures --mode
all --ids …` (`all`, because their captions do not claim a figure), a
worker fetching the picture from the door. A figure-refs pass keeps
them. A New Kind of Science, read again with marker, gets its pictures
this way.

`marker` is an explicit extractor, never a default or a fallback. It is
asked for per document, stamped `marker/2.0.0` (the version read from
the role's venv, `+balanced` for the other mode), and reversible
through `parse_history`. What comes back: the mathematics, the tables,
headings. marker's own image references are dropped, because they name
files it did not write here. prax's figure references are placed by
hash as for every PDF, so the figures keep their readings. A two-part
definition set side by side may come back as a small table; that is
marker's reading of the layout, kept as it said it.

**A reading for a formula.** A display equation is a `formula` chunk
with its LaTeX and its number (3l). The LaTeX embeds to noise: a
person searching says "Shockley's diode equation", not
`\frac{a-b}{2R}`. So a formula gets a reading from a text model, the
way a figure gets one from the vision model. The reading is one to
three sentences under the equation, in the document's own terms, with
the name the equation goes by when it has one. `steps.formulas` names the model
(`none` by default). The `formulas` extractor writes the readings into
the text. It is asked for on a document's page ("read again… →
formulas"), or over every document holding an unread equation, which
the `unread-formulas` ailment counts:

    steps:
      formulas: {model: server-35b}

    prax reread --extractor formulas --unread-formulas
    prax reread --extractor formulas --read-formulas --mode again   # a better prompt or model: this model's earlier readings replaced, another's kept

The 35B reads about one equation a second. The eight marker papers'
537 equations took ten minutes, and "Shockley diode equation" then
brings the formula itself. The web UI typesets the LaTeX with KaTeX,
vendored, nothing fetched: every formula chunk with its number and the
source a click away, the inline maths of a document that carries any,
and an answer's maths. A `$` before a digit is left as the price it is.
The stamp is `formulas/1+<model>`. The `parse.formula_readings` setting
(`PRAX_FORMULA_READINGS`) is the mode, `new` or `again`, for one run. A
model is only ever shown the equation and the prose around it, never
another equation or an earlier reading.

**One card, several jobs.** The same loaded model serves extraction,
titles, ask and, with its projector, images, so one server is the
whole local side. Two *different* models on one card are sequential.
llama-server's router mode (`--models-dir` or `--models-preset`, with
`--models-max 1`) loads the model a request names and unloads the
other. Each change of job then costs a reload, 10–30 s for 22 GB. A small second model fits beside the big one: the reranker
below (0.6 GB) ran next to the 35B, at 23.9 of 24.5 GB.

**Context per slot.** Every slot gets `n_ctx` tokens. The server's `-c`
is `slots × n_ctx`, split evenly, so 2 × 16 K gives a document 16 K. A
text whose script tokenizes densely (Arabic, at about a token per
character) can overrun prax's 16 K-character budget. For those, set
`n_ctx: 24576` with `slots: 1` for a while, run `prax up --restart
llama-server`, and run `prax work --steps extract --scope all` while it
is up. That was the way for three books on 2026-09-13.

**Load figures.** `--metrics` (on by default in the script) exposes
Prometheus text at `/metrics`. The door's `GET /models/servers` reads
it, with `/props`, for every `openai` model in `prax.yaml`. The Jobs
page shows each server: model file, slots, whether it sees images,
requests running and waiting, tokens per second, tokens read since the
start and how many of them came from the prompt cache.

**A reranker in llama-server.** A second server role starts the same
binary with a cross-encoder GGUF (`--reranking`, one slot, its own
port). `rerank: {model: server, url: http://127.0.0.1:8081}` in
`prax.yaml` (or `PRAX_RERANK=server`) rescores the top hits through it,
92 ms for ten candidates on the GPU:

    models:
      ranker: {kind: openai, base_url: http://127.0.0.1:8081/v1, model: bge-reranker-v2-m3,
               repo: …, file: bge-reranker-v2-m3-Q8_0.gguf, serve: {reranker: true}}
    run:
      reranker: {model: ranker}

Measured 2026-09-13 on the library's 62 queries
(`docs/eval/rerank-server-2026-09-13.md`): bge-reranker-v2-m3 at depth
10 scores hit@1 0.74 and MRR 0.83, against 0.85 and 0.90 for the fused
list alone. Paraphrase and structure queries gain a little, keyword
queries lose a lot, as with the ONNX rerankers on 2026-09-08. Reranking
stays off. The route is there for a document-aware candidate (title,
heading path, chunk) later.

### Trying a new model: `prax bench`

`prax bench` (`prax.bench`) asks a model what each step asks and scores
the answers against a reference no model under test wrote, beside the
model the step uses now. Add the model to `models:` with its `serve:`
block and a role under `run:` (`swap: auto`), then run it on a copy of
the store:

    PRAX_DATA_DIR=~/prax-copy PRAX_CONFIG=~/prax-data/prax.yaml \
        prax bench server-new                       # all but the background jobs
    ... prax bench server-new --suite dates titles  # some
    ... prax bench server-new --against none        # no comparison

| suite | asks | reference | score |
|---|---|---|---|
| `dates` | the `dates` step's line, 120 documents | the record's date (Zotero) | year right |
| `titles` | the `titles` step's guess, 120 documents | the record's title | title right |
| `extract` | the `extract` step on documents one reader read | that reader's live edges (`reference` in `extract.yaml`, Sonnet's) | edges in common |
| `ask` | `ask` at `steps.ask.steps` over `questions-relations.yaml` | the expected document | a cited passage matches |
| `vision` | the vision prompt on 15 figures | none | the readings side by side, for a person |
| `schematics` | the vision prompt on 20 circuit figures, those an earlier reading named a resistor in (`--schematics N`) | none | designators and values named (`suites.parts_named`); the readings side by side, for a person |
| `reads` | 120 questions of one passage (`facts.yaml`, `--questions N`), each with nothing, with what the search finds and with its passage | the expected answer, by a marker | right with what was found |
| `quote` | the same questions, with a last line quoting the words that state the answer | the passages shown | the quote stands there |
| `again` | `ask` with the host's steps, 40 questions whose document the first search misses (`--again N`) | the question's document | it is among the passages in the end |
| `absent` | `ask` with the host's steps, 120 of these questions with their document hidden (`--absent N`) | the expected answer, by a judge | it says that nothing answers the question |

`reads` and `absent` need a marker, a model that is not measured in the run:

    ... prax bench server-new --suite reads quote again absent --marker server-27b

The marker is asked once all models have answered, so the card changes
hands once more. It calls an answer `right`, `none` (no answer) or
`other`. `other` is not the same as wrong: the answer may rest on another
passage than the one the question was made from. Compare two models by
`right`. With nothing given, `right` says what a model knows by heart, and
`other` how often it guesses instead of saying so. If the marker does not
come up, the answers are kept in `bench/<stamp>-unmarked.json`, and `prax
bench --mark FILE --marker server-27b` marks them later. Check a new marker
against some thirty answers marked by yourself before you trust it.

`facts.yaml` holds a library's own questions, and `scripts/make_facts.py
library` writes one: a model writes a question from a passage of each
document, rules drop the ones that lean on the document or copy it, and
a second model sifts them. Use models you do not mean to measure. The file
holds the library's text, so keep it out of a public repository. Without
a library of your own, `scripts/make_facts.py graphrag` builds a store and
a set from the public GraphRAG-Bench. The scores are not comparable with
the published ones, which other prompts and a paid model marked.

`absent` asks what a library does not hold. The question's document is
hidden from every read of its ask (`store.Viewer.without`), and the model
should say that nothing answers the question. The marker works as a judge
here, with a control (below), and says three things of each answer: whether it
is the expected one, whether it says that its material does not answer the
question, and whether the passages it cites state it. The library holds an
answer after all when the expected one comes from somewhere else (`elsewhere`)
or the cited passages state another (`another`), and the question is left out
for that model. Of the rest, an answer that says so is right. `other` is an
answer that stands in nothing it cites.

**The background jobs** (`prax.bench.background`) are nine more suites,
asked for by one name:

    ... prax bench server-new --suite background --marker server-q4

| suite | step | asks | right is |
|---|---|---|---|
| `pairs` | `adjudicate` | the pairs of names a person decided, up to 1,000 | settled at 0.95 as the person decided, by the model's own Platt fit over five folds |
| `worlddates` | `worlddates` | 250 documents with a dated sentence | a dated sentence with a kept fact that it states (judged) |
| `names` | `vocabulary` | 218 names that come with prax (`bench/sets/names.yaml`) | one of the accepted names |
| `translate` | `summaries` | 100 summaries in another language | complete, nothing added or changed (judged) |
| `sections` | `sections` | 3 sections of 60 documents each | the share of 4 points a section makes that its summary states (judged); the figures give the sentences the section states (`held up`) |
| `regions` | `communities` | 80 regions of the graph | the judge picks the region's documents out of four lists by its text |
| `types` | `typing` | 5 facts of 60 documents each | both ends typed as the reader `extract.yaml` names did |
| `formulas` | `formulas` | an equation of 100 documents each | the reading follows from the equation and its text (judged) |
| `transcripts` | `polish` | 80 English passages without punctuation and capitals, with fillers | F1 of the sentence ends, 0 for an answer the step refuses |

`--jobs N` asks N items of each. A run without `--suite` leaves these out.
Their judge is `--marker`, a model that is not measured, and most often it is
the model the other suites compare with.

The judge first answers a control: cases known to be true or false. It has to
find 80% of the true ones and may take 15% of the false ones for true, of at
least 40 cases. Each case is tried with a threshold set on the other half of
them. If it fails, the suite gives no score, the report says why, and the answers are
kept in `bench/<stamp>-unmarked.json` for `--mark` with another judge.
`sections` has two controls. When only the one of `held up` fails, the score
stands and that figure is left out.
`regions` has no control: a judge that guesses gives every model about a
quarter there.

`pairs` and `regions` show names from the graph that may stand in a
personal document, so a paid or hosted model is not asked them, with
`--allow-paid` either. If something other than a person decided pairs under
the name `human`, list one entity of each under `without:` in `pairs.yaml`
beside the other sets. The control of `worlddates` is made of the dated
facts the library holds (`world-dates`), so a library without them has no
score there. No questions are kept aside for these suites: `--confirm` skips
them.

The judge writes the control and the points of `sections` anew in every run,
and its threshold (`line` in the report) moves with them. Compare two models
on a judged suite within one run, not across two.

Read `sections` together with `held up`: a summary that states more may
also make more up.

`PRAX_CONFIG` names the live prax.yaml, so the bench sees the host's
models and roles while it reads the copy. It refuses the live data
directory: an ask records its query, and a measurement writes nothing
there. Each model's role holds the card for all of its suites (`prax up
--swap ROLE --hold`, given back at the end), so a run swaps once a
model. When another program takes the card in the middle, a question of
`ask`, `reads`, `quote`, `again` or `absent` waits up to four hours for its server
(`card.PATIENCE_S`). A search never shows a personal document to the model. Documents are drawn with `--seed` (3) and never a personal one.
A reply off the step's format is counted apart (`off format`) from a
wrong answer. The report and the per-item results (document ids, never
a title) are kept in `bench/` beside prax.yaml. A paid model (one with
a price, or `kind: claude`) and a hosted API (a key, no server prax
starts) are asked only with `--allow-paid`: the bench sends them the
library's text. The extract suite compares with one reader only: the
live edges as a whole are mostly a local model's, and a model met its
own earlier extraction there. A target counts as met under any name the
library knows it by. Documents `extract.yaml` lists are taken only where
they are open, live and read by the reference reader. The sets of the extract and ask suites are read from `--sets`
(`tests/eval`); a suite whose set is missing is skipped and says so.

**Questions kept aside** (`prax.bench.aside`). A model, a prompt or a
number of steps chosen on a set scores too well on that set afterwards.
The folder `aside/` in the folder of the sets holds documents and
questions no choice was made on:

    ... python scripts/make_facts.py aside tests/eval
    ... python scripts/make_facts.py library tests/eval/aside/facts.yaml \
            --without tests/eval/facts.yaml --writer server-a --sifter server-b
    ... prax bench server-new --suite dates --confirm "server-new for dates"

The first command draws the documents: 400 each for `dates` and
`titles`, 120 for `extract`, after the 120 the seed draws first
(`--seen`). An ordinary run asks the same documents as before and leaves
these out. `--confirm WHY` asks them instead: all listed documents, every
`questions-*.yaml` in the folder, and of its `facts.yaml` as many as
`--questions` and `--again` say. Each use is a line in
`aside/uses.jsonl`, and the report gives its number. Decide on the ordinary
sets first and confirm once: a set that is looked at after every
change is no longer aside. The bench refuses the folder without
`--confirm`, and `--compare` does not mix the two kinds of run.

**How sure a result is** (`prax.bench.stats`). Each score has its 95%
range. Two models are compared on the items both were asked, and the
verdict says what the items allow:

| verdict | means |
|---|---|
| `better`, `worse` | equal models would differ this much in fewer than 5% of runs, after correction for the number of comparisons in the report (sign-flip test, Holm) |
| `same` | the whole range of the difference is within 5 points of a hundred |
| `open` | too few items to say either; the report gives the number that would show 5 points |

`open` is the usual answer for a set of 40 or 120 questions. Do not
read a difference into it. A table further down says what the other
answers came to: `wrong` contradicts the reference, `other` differs from
it and may still hold, `none` is no answer. A model that says nothing is
safer than one that is wrong as often.

`--repeat 3` runs each suite three times. An item asked three times still
counts once, with the average, so repeating shows how steady a model is
and does not replace more items. `--compare` reads kept reports as one,
for a comparison that ran in parts, and asks no model:

    prax bench --compare ~/prax-data/bench/2026-12-2*.json
    prax bench --compare a.json b.json --against server-q4

## 3i. Ask: questions answered from the library

What the asking model may do, what it may not, what each move costs
and how to steer it is in [`docs/ask.md`](ask.md). This section is how
to set it up.

`prax.answering.ask` turns a question into a bundle: one passage per document
from the hybrid search, plus what the graph records about those
documents. It hands the bundle to a model that answers with `[n]`
citations. Which model is the host's choice:

| `PRAX_ASK` | who answers |
|---|---|
| an `openai` model | a llama-server or vLLM on this or another machine; the door loads nothing (section 3h). A 7B answers in about 20 s on an 8 GB card, a 35B-A3B in a few seconds on a 24 GB one |
| a `claude` model | the API, effort low, about a cent per question |
| `none` | nobody: the bundle comes back for the caller's own model |

The step is `ask` in `prax.yaml` (section 3k); `PRAX_ASK=<name|none>`
sets it for one run. Without a file it is `none`, so the serving board
answers with the bundle. On the batch host:

    $env:PRAX_DATA_DIR = "C:\prax-data"
    uvicorn prax.api:app --port 8000     # steps.ask.model in prax.yaml (3k)

Then use the Ask tab in the UI, or:

    POST /ask {"question": "...", "limit": 8, "doctype": null, "backend": null}
    GET  /ask/config
    POST /ask/save {"slug": "reverb", "heading": "...", "result": <the /ask response>}

`backend` overrides the host setting for one question. The response
carries the passages (chunk and document ids, text), the facts, the
answer, the model, the citations it made (invented numbers are
dropped), token usage, seconds and cost. `save` appends the answer to
a page as the agent, under the question as heading, with a source list
linking the cited documents and `annotates` edges to them. A human's
text on the page is never touched. Over MCP the `ask` tool returns the
bundle by default, so Claude Code answers itself; with `answer=True`
it runs the host's model.

**Surfing.** A model that answers does not have to take the first
search's eight passages as they come. With `steps` the model works the
library first (`prax.answering.surf`). `steps` comes from the composer's
"steps", `prax ask --steps`, or the request's `steps`; the host's
default is `steps.ask.steps` in `prax.yaml`, 8 out of the box, and 0
is the one-shot answer. Each step the model writes a note and one
action:

- `search` again with better words;
- `read` on where a passage stopped (`read: [3]`), or a document a
  result named (`read: doc 123`). With words after either, it reads
  the part of that document which holds them (`read: doc 123
  delay-free loops`). That is the only way into a long paper the graph
  pointed at, whose start is a title page;
- `facts` of a passage's document;
- `walk` the graph from an entity: its relations and the documents
  behind them;
- `similar` documents;
- `drop` passages that are beside the point;
- `answer`, when the passages kept say enough.

With the "pick" box of the ask page ticked, the answering model also
chooses what it starts from: it is shown the titles and a line of the first 50 hits and
names up to eight to read first, with steps or without. The box starts
ticked, and the browser remembers it. For questions asked another way
`steps.ask.choose: true` turns it on; it is off by default
(`docs/ask.md`).

A grammar holds a local model to the two lines and to the passage
numbers and document ids it has seen. The door's own search of the
question is step 0. The answer is then written from the passages kept,
under their loop numbers, with the ask prompt above.

Two budgets bound the surf: the steps, and `tokens` of reading. The
reading budget comes from the composer's "reading", `--tokens`, or
`steps.ask.tokens`. For a local model the default and the ceiling are
both what its context holds beyond the prompt's overhead: 10,113 tokens
for a 16 K slot, 96,129 for 128 K. Claude's are 16,000 and 60,000. A
larger budget also makes each read longer (`surf.read_chars`).
The ceiling comes from `n_ctx` under the model in `prax.yaml`, which is
also the slot `prax up` gives the server, so the two cannot disagree. A
server started by hand with a larger slot buys nothing until `n_ctx`
says so. `n_ctx` above the true slot only means the server refuses the
answer, which is then cut to fit and asked again.

What a card can hold is arithmetic. The cache costs
`full_attention_layers × kv_heads × (key_length + value_length)` values
per token. For Qwen3.6-35B-A3B that is 10.6 KiB at `q8_0`, because 10
of its 40 layers are full attention and the rest are SSM layers with a
fixed state. Two 16 K slots are therefore 0.33 GB of the 4090's 24 GB.
The rest of that card's budget is measured in `deploy/README.md`. The
prompt grows by appending, so a llama-server's prefix cache makes a
step cost its own tokens only. On the 4090 the 35B-A3B takes two to
four seconds a step and a whole surf twenty to forty seconds.

The result carries the `trail` (each step's note, action, what it
brought, seconds), `steps`, `dropped` and `reading_left`. `save` keeps
the trail on the page under "How it was found". With `stream: true`
the door answers one JSON object per line as it goes: `step` events,
`answering`, then `answer` with the result, or `error`. That is what
the UI and the CLI show while the model works. A client that
disconnects stops the surf at its next step.

    prax ask --answer --steps 12 --tokens 6000 what does ADAA do to a stateful nonlinearity
    prax ask --answer --steps 0 quick question        # no surfing: the first search alone

## 3j. Titles worth the name

Half the imported titles were file names. Standalone Zotero attachments
come as `<md5>-slides.pdf`, items without metadata as `Unknown - 2002 -
No Title.pdf`, and conference papers arrive in ALL CAPS. A title is
what a search hit, a citation in an answer and a `paper` entity are
called, so the titles step repairs them. A capture is repaired as it
arrives; the library with:

    prax work --steps titles --scope all       # then embed, for the document field

ALL CAPS titles are recased by rule (`titles.recase`: stopwords, known
acronyms). File names go to the titles step's model (`prax.yaml` or
`--model`). A local server keeps everything on the machine, at about a
second per document. The model gets the first 1,500 characters of
text, the file name, the first Markdown heading and the PDF metadata
title as hints. It answers with the printed title or, for a course
sheet or a manual, a short descriptive name in the document's
language. `meta.title_confidence` is `high` when the title's words
occur in the text and `low` when the model described the document.
Documents without text keep their file name.

Every change goes through `store.retitle`. The old title stays in
`meta.title_history` with its source. `meta.title_source` names who
wrote the current one; the Zotero importer leaves such a title alone on
refresh. The `paper` entity carrying the old title is renamed, or
merged into the entity of the new one, so its edges follow. The
document field is refreshed, which queues the document vector for the
embed step. The document page shows the former title. A wrong repair
is fixed by calling `store.retitle` with the right title and
`source="human"`.

## 3k. What this host does: `prax.yaml`

One file in the data directory holds what a host chooses. `PRAX_CONFIG`
points elsewhere; `prax.example.yaml` in the repo is the template. The
sections are `models` and `steps` (which model does which step),
`domains` (which ontology modules a document is read against),
`embeddings`, `vectors`, `rerank`, `parse`, `citations`, `door`,
`ontology`, `graph`, `paths`, `sources`, `run` (4b), `budget`,
`schedule`, `private` (4½), `places`, `faces`, `events` and `packs`,
with a section of its own for each pack that has settings
(`config.SECTIONS`). Everything has a default, so the file may hold
only what differs.

The photo settings were measured on one library, so a host with other
photos measures them again. `scripts/eval_faces.py` and
`scripts/eval_events.py` print the tables to choose from. Both read the
store read-only and print counts only.

    places:
      live_clips:
        suffixes: [.mov, .mp4]   # a Live Photo's clip beside its picture
        tags: [_HEVC]            # what a downloader adds to the clip's name
    faces:
      model: sface-2021dec       # the recogniser (PRAX_FACES_MODEL)
      match: {neighbours: 5, line: 0.45, margin: 0.05}
      groups: {neighbours: 15, min_size: 3, min_samples: 3, floor: 0.3}
    events:
      gap_hours: 24      # no gap this long inside one group
      min_photos: 8      # a smaller group is no candidate
      place_share: 0.6   # the share of a group's places that names it
      burst_hours: 3     # where the Review page offers a cut
      folder_share: 0.5  # a folder names a group holding more than this of it
    transcribe:
      device: cuda       # cuda (waits for 3 GB free), auto (else the CPU), cpu

`faces.model` names one of `prax.ml.faces.RECOGNIZERS`; an unknown name
is an error. Each model writes its own face index
(`vectors-face-<model>.usearch`), so changing it means every face is read
again into a new file and the line is measured again.

`transcribe.device` says where the transcribe step reads a recording.
With `cuda`, the default, a pass runs only when the card has
`prax.ml.speech.NEED_MB` (3,000 MB) free, as `nvidia-smi` reports it,
and otherwise waits for the next pass. `auto` reads on the CPU then, which
is many times slower. `cpu` always reads there.

Each setting can still be given as an environment variable for one
run, and the variable wins: `PRAX_EMBED=hash pytest`, `PRAX_VEC_DTYPE=i8
prax serve`. The names are in `prax.example.yaml` beside each setting,
and `prax.config` is where they are read. Some things live in the
environment and nowhere else: `PRAX_DATA_DIR` (it is what finds the
file), `PRAX_CONFIG`, `PRAX_TOKEN` (a secret), `PRAX_DOOR` (which door
a client talks to), and the per-run switches `PRAX_<STEP>`,
`PRAX_OFFLINE` and `PRAX_DEBUG`. A section the code does not know is an
error, not a silent typo.

Every model-assisted step takes its model from the same file. The
steps are the keys of `models.STEP_DEFAULTS`: `extract`, `promote`,
`ask`, `titles`, `dates`, `worlddates`, `summaries`, `vocabulary`,
`sections`, `communities`, `genres`, `vision`, `adjudicate`, `typing`,
`formulas` and `polish`. `models`
names backends; `steps` assigns them:

    models:
      sonnet:     {kind: claude, model: claude-sonnet-5, effort: medium}
      local-server: {kind: openai, base_url: http://127.0.0.1:8080/v1, model: <name the server reports>}
      server-32b: {kind: openai, base_url: http://gpu-box:8080/v1, model: qwen2.5-32b}
    steps:
      extract:    {model: sonnet, max_triples: 20}
      ask:        {model: local-server}
      titles:     {model: local-server}
      vision:     {model: sonnet}
      adjudicate: {model: claude-opus-5}   # a claude-* id needs no entry above

The kinds are `claude` (the API, key in `ANTHROPIC_API_KEY`), `openai`
and `stub` (tests). An `openai` model is any OpenAI-compatible server:
`llama-server` on this or another machine (section 3h), vLLM, or a
hosted API. For a hosted API, `api_key_env` names the variable that
holds its key and `price` gives USD per million input and output
tokens for the cost lines. `n_ctx` says what context a slot has. Names
that need no file: any `claude-*` id, `stub`, `none`.

Precedence per step: `PRAX_<STEP>` in the environment (a model name or
`none`), then the file, then the default. The defaults are
`claude-opus-5` for extraction, Sonnet 5 for promote and vision, and
`none` for every other step. `PRAX_<STEP>_MODEL` swaps the
Claude model id for a step that resolves to Claude, as before. A
runtime is built once per process however many steps name it. The
model itself lives in its server.

The extraction step is the one to move when a GPU box is around. Add
an `openai` model with its address and a `serve:` block, and name it
under `run:` so `prax up` starts the server (3h). Thinking is off
there, which matters for Qwen3.x and Gemma 4: they think by default and
would break the grammar. The measured choices are in
`docs/eval/extractors-local-2026-09-11.md`. Point `steps.extract.model`
at the model, and `prax work --steps extract --scope all --workers
<slots>` runs the same prompt and grammar against the server.
llama-server honours the `grammar` field; vLLM does not, so use a
Claude-kind model or llama-server for extraction. The door stays lean:
the model lives in the server's process, not the door's (invariant 7).
`GET /ask/config` shows what the door resolved.

A server that thinks unless it is told otherwise is told per request.
`thinking` on an `openai` model is `none`, `low`, `medium` or `high`,
and a step may set its own over the model's. It is sent as the request's
`reasoning_effort`; `none` also sends `chat_template_kwargs:
{enable_thinking: false}`, which llama-server and vLLM pass to the
model's template. A model that says nothing sends neither field, since a
hosted API may refuse them. Strata, which serves Qwen3.8-Flash-Next with
its experts split between the card and RAM, thinks at `high` by default
and has no grammar decoder, so extraction there wants `none`:

    models:
      strata: {kind: openai, base_url: http://127.0.0.1:8080/v1,
               model: qwen3.8-flash-next-iq3_s, n_ctx: 32768, thinking: none}
    steps:
      extract: {model: strata}
      ask:     {model: strata, thinking: high}

The thinking comes back in its own field and is not kept. It counts
against the step's `max_tokens`: Strata asked 17 x 23 at `high` with 40
tokens thought for all 40 and answered "3" (2026-11-28), so a step
that thinks needs room for the thinking as well as the answer.

### Settings no other section names

These are read by the code and named nowhere else in this guide. Each
has a `PRAX_*` variable that overrides it for one run.

| setting | variable | default | what it does |
|---|---|---|---|
| `door.sqlite_journal_mb` | `PRAX_SQLITE_JOURNAL_MB` | 16 | how large the WAL file may stay after a checkpoint, in MB; beside `door.sqlite_cache_mb` and `door.sqlite_mmap_mb` (3l) |
| `door.vector_save_seconds` | `PRAX_VECTOR_SAVE` | 30 | how often the door writes the vector delta files while vectors arrive; a door killed between two saves reconciles what it lost at start (`store.reconcile_unsaved`) |
| `graph.neighbours` | `PRAX_GRAPH_NEIGHBOURS` | 40 | the second hop of `traverse`: how many neighbours its map keeps in all (invariant 6) |
| `graph.per_type` | `PRAX_GRAPH_PER_TYPE` | 12 | …and at most this many of one type |
| `graph.min_documents` | `PRAX_GRAPH_MIN_DOCUMENTS` | 1 | …each backed by at least this many documents |
| `graph.label_languages` | `PRAX_GRAPH_LABEL_LANGUAGES` | the expected languages that hold 5% of the documents | the languages the vocabulary pass gives a common name a label in (`graph.language` aside) |
| `parse.vision_pages` | `PRAX_VISION_PAGES` | `scans` | which pages of a PDF the `vision-pages` reading reads: `scans` (pages with no text layer) or `all` |
| `parse.arxiv_id` | `PRAX_ARXIV_ID` | none | the arXiv id a LaTeX-source reading is asked with, when the PDF does not print one |
| `parse.marker_version` | `PRAX_MARKER_VERSION` | read from marker's venv, else `?` | the marker version a marker read is stamped with |
| `private.weak_needed` | none | 2 | how many weak cues together make a document suspected of being personal (`prax.wall.private`) |
| `private.head` | none | 5000 | how many characters of a document's text the private rules read, after its title and paths |
| `private.referenced` | none | yes | whether an original kept by reference (a phone's photos and recordings) is suspected from its registration, so a named token sees it only after a person releases it |
| `rerank.depth` | `PRAX_RERANK_DEPTH` | 30 | how many of the fused hits the cross-encoder rescores when reranking is on |

`tests/test_config.py` fails when the code reads a setting that neither
this guide nor `prax.example.yaml` names (the quality review of
2026-11-11, finding 21).

A key the code does not read stops the door and the worker at their
start: `door: {sqlite_cahce_mb: 64}` is refused with the keys `door`
knows, where it was once read as absent and the default served. The
keys of each section are `config.KEYS`; a pack's are its manifest's
`setting_keys`. `models`, `steps`, `domains`, `run`, `schedule` and
`packs` are checked by their own readers.

## 3l. Captures: uploads, sent pages, fetched URLs, the drop folder

Everything that is not a curated import comes in as a capture
(`prax.capture.inbox`). `meta.source` says how (`upload`, `capture`, `inbox`).
`meta.capture` says when and in which send. The domain set comes from
the request, the folder, or the `domains:` rules in prax.yaml. Text and
HTML are searchable at once, because trafilatura is light enough for
the door. PDFs and images are archived and wait for the parse queue on
the batch host. A page captured twice with the same bytes is one
document. A changed page is a new document whose
`meta.previous_capture` points at the last one with the same canonical
URL (fragment and tracking parameters stripped).

A page sent again is one document even when its bytes differ. The
markup of a page differs between two visits, so its hash does, but the
extracted text does not. Before the door registers a new capture, it
compares its chunk fingerprints (`store.similarity`, Jaccard over
hashed chunks, 0.9 or above) with the earlier live captures of the same
canonical URL. A match is noted on the earlier document
(`meta.recaptured`). A snapshot arriving for a page held only as a bare
DOM replaces it. A page that changed in between is a new document with
`meta.previous_capture`. Until 2026-09-15 a page with figures compared
short of the threshold against itself, so a page sent twice became two
documents. The `dedupe` pass of `prax maintain` (3n; nightly) handles
what the check missed: it keeps one capture per URL (a snapshot, then
an extracted one, then the oldest) and retires the rest as duplicates
of the keeper.

Retiring takes a document out of search and the graph
(`store.retire_document`; "retire…" on a document page; `POST
/doc/{id}/retire`). Its chunks and retrieval field go, its edges end,
and its open review items close. The row, the archived bytes and the
text artifact stay. `meta.retired` says why, and of which document it
was a duplicate. **Retiring as a duplicate is a union.** What the
duplicate holds and the keeper lacks moves to the keeper first: edges
with their evidence and producer, open review items, tags, domains,
the summary, the extraction stamp. Only what both hold is ended on the
duplicate. Two extractions of one page therefore become one document
with every fact either found. Batch jobs and the browse list pass
retired documents by; `GET /documents?retired=1` lists them.
"un-retire" re-chunks the text and brings the document back.

The ways in:

- **The Inbox view** (`#inbox`). Drop files or pick them, choose
  domains and tags, or paste a URL for the door to fetch. The list
  below shows the latest captures with their state (pending, indexed,
  extracted).
- **The door.** `POST /ingest/file` (multipart: `file`, `title`,
  `domains` and `tags` comma-separated, `session`). `POST /ingest/html
  {url, html, title, domains, tags, session}` for a page as a browser
  rendered it; this is the extension's path (`docs/extension.md`).
  `POST /ingest/url {url, …}` fetches server-side. `POST /ingest`
  (text) takes `domains` too. `GET /inbox` lists recent captures.
- **The browser extension** (`clients/browser-extension/`,
  `docs/extension.md`). "send this tab" posts a self-contained snapshot
  (SingleFile: images, fonts and styles inlined, scripts removed).
  "send all tabs in window" does the same under one session id. A PDF
  tab is fetched again inside the browser, with its session, and
  uploaded, so paywalled PDFs arrive too. Load the folder unpacked
  (Waterfox and Firefox: about:debugging; Chrome: chrome://extensions)
  and set the server and token in its options. `node
  scripts/extension_bed.mjs --browser both` exercises it end to end in
  headless Chrome and Firefox against a throwaway door.
- **A paper from its abstract page** (the extension,
  `docs/extension.md`). The citation tags name the PDF and the ids.
  The PDF is uploaded with `meta.doi`, `meta.arxiv` and
  `meta.creators`, which `prax import citations` joins on. A PDF
  already held gets the ids filled in.
- **A video** (the extension on a YouTube watch page,
  `docs/extension.md`). It arrives as the transcript with a frame every
  so often, as one HTML document of prax's own shape: `POST
  /ingest/html` with `mode: video`, and what the extension knows of the
  recording as `video`. The door parses it with the parser the
  document names (`meta.parser`). The passages carry their moment
  (`locator.time`). The frames are figures, which the vision pass reads
  with a prompt of their own: the moment, the words spoken around it,
  and "transcribe the slide's text as written", so a talk's slides
  become searchable text. An automatic transcript is punctuated first
  by the polish step (`steps.polish`, a local model): sentences,
  capitals, the fillers dropped, nothing else changed. A paragraph the
  model rewrote keeps its raw form. The `unpolished-transcripts`
  ailment lists the ones still raw; `prax reread --extractor polish
  --unpolished` does them all. `doctype=video` finds them. The
  document's page shows the player: the first frame as a poster until
  you press play (nothing is fetched from the provider before that),
  then the provider's embed. Every passage's moment is a link that
  seeks it. A search hit or an ask's source says "at 12:34" where a
  paper's would say "p. 7".
- **A YouTube video, playlist or whole channel, without a browser**
  (`prax videos`, below).
- **Claude Code.** The `capture_url` MCP tool.
- **The drop folder** `data/inbox/`. The door consumes it by itself
  while it runs, every `PRAX_INBOX_SCAN` seconds (20 by default; 0
  turns it off). Any file put there is registered through the store
  without another process.
- **Another machine's tree** (a NAS, an old laptop):
  `clients/send/prax_send.py`, one file that needs nothing but Python
  (2.7 or 3). Copy it there and run it there:

      export PRAX_TOKEN=…
      python prax_send.py /volume1/papers --door http://prax:8000 --dry-run
      python prax_send.py /volume1/papers --door http://prax:8000 --tags from:nas

  It asks the door which files it already holds, by the hash of their
  bytes (`POST /known`), and uploads only the others, PDFs and text
  first. A second run hashes only what changed since (the hashes are
  kept in `~/.prax_send.json`) and sends only what is new. Each new
  document keeps where it came from as `meta.origin`, the host and the
  path. Audio and video stay where they are
  (`docs/media-by-reference.md`). With `--places NAME` it sends nothing
  and records where every file of a share lies instead, hashed in full:
  the share's name is in `places.roots` of prax.yaml, and the door then
  answers where a file is, its copies, and what lies only once
  (`/places`, the MCP `where` tool). With `--reference` as well, each
  new recording or picture becomes a document whose bytes stay on the
  share: the door reads it from there, so the door's host mounts the
  share where `places.roots` says. The options are in
  `clients/send/README.md`.

**The worker** takes every capture the rest of the way. It asks the
door for work, does it with the models of its own prax.yaml, and posts
the results (`prax.work` on the door, `prax.worker` here; howto 4 for
the door):

    python scripts/work.py                       # one pass against the local door
    python scripts/work.py --watch               # keep going (the usual way)
    python scripts/work.py --door http://board:8000 --watch   # from another machine
    python scripts/work.py --scope all --steps extract --limit 20   # a backlog pass

There are five steps, each a batch the door hands out with a lease:

- parse: the worker fetches the original and posts the text;
- titles;
- extract: the door sends the prepared prompt input, the worker posts
  the triples;
- embed: chunk and field texts out, vectors in, into the door's delta
  index;
- resolve: one entity type's names out, the pairs close by name
  embedding in, a type a week. This is the likely tier of `prax
  resolve`.

The worker never spends money: a step whose model is the Claude API is
skipped with a note, and the promote pass is the way to that model. It
never opens the database. It never touches the curated imports unless
`--scope all` says so. It announces itself as a job with heartbeats, so
the Jobs view shows it wherever it runs. `--no-titles`, `--no-extract`,
`--no-embed`, `--no-parse` and `--no-resolve` switch steps off.
`promote`, `typing` and `adjudicate` run only when named.

A reading or extraction whose server is loading or paused (a 503, a
refused connection, marker's server not up) is not the document's
fault. The worker reports it as "not yet". The door keeps the item
leased for ten minutes and hands out the rest of the queue meanwhile.
The item comes round again once that lease runs out. A queue of
formula readings waiting for llama-server therefore does not hold back
the marker readings behind it while the card is marker's.

A parse batch lands one document at a time: each text is posted the
moment its extractor is done, not when the last of the batch is. The
worker beats the session every five minutes while it reads, renewing
the leases of what it still holds. A book that takes marker an hour is
neither handed out again at the lease's fifteen minutes nor has its
session reaped for silence at thirty.

The worker also uploads this machine's `Downloads/prax-inbox/` when
that folder exists; `--also` names others. Sidecars are included. The
browser extension saves a file there when a site hands the file to a
navigation only (`docs/extension.md`).

A file in `inbox/<module>/` (say `inbox/family/`) lands in that domain.
`<file>.json` next to a file is a sidecar with `title`, `source_url`,
`domains` and `tags`. Files still being written (younger than two
seconds, or `.part`/`.crdownload`) wait for the next scan. Consumed
files are removed; the archive holds their bytes. What the store
refused goes to `inbox/failed/`. A folder that is not prax's own, such
as a download folder or a project's PDFs, is uploaded with `prax add
<folder> -r --domain research`. Every file under it is uploaded.
Nothing is moved or removed, and a second run finds the files already
known by hash. On a machine without prax installed, or for a large tree
of which the door already holds most, `prax_send.py` does the same job:
it asks before it sends, so a second run over ten thousand files costs
ten requests, not ten thousand uploads. An uploaded PDF shows "pending" in the Inbox view until a
worker has been over it, or "no text found" when every extractor tried
and found none. The view refreshes itself while something is pending.

### Finding a word inside one document

The document page has a search box of its own above the text ("/" goes to
it). It finds the passages that hold every word you typed, whatever their
case or accents; words "in quotes" are a phrase. When no passage holds all
of them it shows those with any, and says so. Enter goes to the next
passage, Shift+Enter back, Esc clears. It covers the whole document,
including parts the page has not drawn yet, which the browser's own find
misses.

### Videos and whole channels: `prax videos`

    prax videos https://www.youtube.com/watch?v=…       # one video
    prax videos https://www.youtube.com/@audiodevcon    # everything on a channel
    prax videos --follow https://www.youtube.com/@…     # and what is new, every day
    prax videos                                         # how far it is
    prax videos --failed                                # what did not come, and why
    prax videos --retry                                 # try those again
    prax videos --again https://youtu.be/…              # replace the copy held
    prax videos --drop-list 2                           # give up a list

The Inbox page takes the same addresses in its "Fetch" box and shows how
far each list is. The extension's "send this tab" on a watch page asks
here first, and captures the page itself only when no host fetches videos.

The host needs yt-dlp, ffmpeg and a JavaScript runtime (Node 22 or Deno),
and a role in `prax.yaml`:

    uv tool install "yt-dlp[default]"
    sudo apt install ffmpeg

    run:
      videos: {}

The role is a worker of one step (`prax work --steps videos`), a process
of its own, so a long film never holds up the other steps. It fetches one
video at a time:

1. The captions, one track (`capture.videos.choose_track`): a person's, in
   the library's language, the one spoken, or any; else the automatic one
   of what was spoken. A video without any is kept with its pictures alone.
2. The film without its sound, at 720 lines, into `videos/` in the data
   directory. Its key frames are compared, and a picture is kept where the
   image has settled and is none of the last six (`moments`): at most two a
   minute and 150 a video. The film is then deleted.
3. The document, in the shape the extension sends. The polish step, the
   vision pass and the player follow as for a capture.

What is said comes first, the slides later. A talk can be found by its
words as soon as it is fetched, and a channel of 700 talks is fetched in
about a day. Its pictures are asked for as `later` (`store.LATER`), as those
of every video are: the vision model describes them one talk at a time when
nothing else waits, so days or weeks after for a channel. "Nothing else"
means no ask, no other reading, no step waiting for a model on the card, and
none that used one in the last ten minutes (`work.may_do_later`). To have
them sooner, press "do it now" on the Jobs page, or ask for the figures on
one talk's page ("process…").

A video asked for by itself is fetched before a list's. Shorts, and what is
live or still to come, are left out of a channel.

| What happens | What the step does |
|---|---|
| the site refuses prax (429, a bot check) | rests 1 hour, then 2, 4, 8, 12; no try is counted |
| the video is private or gone | failed at once |
| anything else | tried again after 1, 6, 24 and 72 hours, then failed |
| four videos in a row fail | rests as for a refusal: yt-dlp is probably out of date (`uv tool upgrade yt-dlp`) |

YouTube changes and yt-dlp follows, so upgrade it when videos stop
coming; it is no dependency of prax. No account is used. Settings, all
optional: `videos.pause_seconds` between two videos (60),
`videos.height` (720), and `videos.command`, the yt-dlp to run when it is
neither on the PATH nor in `~/.local/bin`. Whether you may keep a copy is
between you and the site: YouTube's terms allow downloads only where it
offers them.

### The reader a PDF gets by itself

A PDF you add is first read from its text layer. That loses the
mathematics, and for an old scan the layer is the scanner's OCR, often
bad. So the door looks at the PDF and asks for a better reader by
itself (`pipeline.choose_reader`):

- A paper on arXiv gets its LaTeX source: the worker fetches the
  e-print, converts it with pandoc and files the text as
  `latex-source/…`, the same text `prax import latex` writes. The
  formulas come out exact, with no model and no card. The id is the
  document's `meta.arxiv`, or the stamp arXiv prints on page 1.
- A scan gets marker reading every page with its own OCR
  (`marker` with mode `fast-ocr`). A scan is a page that is a picture,
  in one piece or in strips, usually with invisible OCR text over it.
- A born-digital PDF that sets formulas in a maths font (Computer
  Modern, STIX, Cambria Math…) gets marker as it is.
- Anything else keeps its text layer.

If the LaTeX source is missing or pandoc fails on it, marker comes
next. After a LaTeX or marker text, the formulas are read in words
(the `formulas` reading). Only what you add is routed this way
(`upload`, `capture`, `inbox`); an import is a decision about the card
and stays on its text layer until you ask. `parse.choose_reader: off`
in prax.yaml turns the choosing off. On the document page, "process…"
still asks for any reader by hand.

### Jobs, and a UI that follows

Every batch pass announces itself in the `jobs` table (`store.Job`,
migration 0009): name, host and pid, a heartbeat, done and total, a
note. `GET /jobs` and the Jobs view show what runs and what ran. A job
without a heartbeat for ten minutes is marked stale. The door closes a
job whose process is gone or whose heartbeat stopped half an hour ago.
The rows are bookkeeping; nothing reads them to decide what to do.

The same view shows what the door's host has left: free RAM and commit
headroom (`prax.host.hostinfo`, no dependency). The worker's heartbeat
carries its own footprint, under a gigabyte between passes. Commit is
the number to watch on a Windows batch host. A GPU model server charges
system commit for the VRAM it fills: a 22 GB model is 22 GB of commit
with `--load-mode mmap`, 30 GB without. With IDEs and a browser open, a
32 GB machine reaches its commit limit before its RAM runs out, and
processes then fail to start. Give such a machine a fixed page file of
at least twice its RAM, or close the big programs during a long pass.
`prax up` refuses to start a role whose commit would leave less than
`host.commit_reserve_mb` free (4096 by default; `PRAX_COMMIT_RESERVE_MB`
for one run): set it lower on a machine with a small page file, higher
on one that runs other big programs beside prax.
A watching worker and a second one-off worker (`prax work --steps
extract --scope all`) share the model server's slots, three on the
desktop, and that is the limit. A second GPU model or a second model
server does not fit next to a 22 GB one on a 24 GB card.

**When the UI feels slow.** The door logs every request over two
seconds to `logs/door.log`, for example `slow: GET /search took 12.1 s
(0 other requests in flight; jobs: worker; fts 0.3 s, embed 11.2 s,
…)`. The line says what else was in flight, which jobs ran, and for a
search which side took the time. Read that line before guessing. What
it has said so far, and what was done about each:

- Reads waited on the store's write lock. They take none now.
- The embed hand-out scanned a million chunks under the lock. It counts
  first now.
- The index merge rewrote a gigabyte under the index lock. It is built
  beside the index now.
- The door embedded each query on the card, behind the worker's model.
  `embeddings.door_providers` is the CPU by default, three milliseconds
  a query.
- The keyword side scored two thirds of a million chunks for every "a",
  "in" and "and" in a natural-language query, on a 2 MB page cache
  (18 s cold). The stopwords are left out of the match expression now;
  the embedder still sees them. A connection has 64 MB of cache and the
  file mapped (`door.sqlite_cache_mb`, `door.sqlite_mmap_mb`).
- The vector side took 4–6 s while a heal opened ten thousand PDFs. The
  mapped index had been given up to those reads, and a search
  page-faulted its way through the graph. `vectors.serve: memory` loads
  the index instead: 2.7 GB resident for 1.4 M vectors on a host with
  the RAM, and 11–50 ms a query after. The door loads it at startup,
  and a merge loads the new file outside the lock, so no search waits
  on a load. The first search after a restart once waited 100 s for it
  while llama-server read its model from the same disk.
- The keyword index gets the same treatment: it is read through once
  at startup (0.7 GB, a second). On a host where llama-server's model
  file owns the operating system's cache, the first searches after a
  start read their posting lists from disk. One query took 25 s: it
  held a lone "2", which is in two thirds of the chunks. A lone
  character is left out of the keyword side now, as a stopword is.

Python is not on that list. The stalls were locks, shared devices and
a cold cache. The heavy lifting (SQLite, usearch, ONNX, the model) is
native already.

The UI polls `GET /changes` every ten seconds while its tab is visible.
The answer is a stamp made of SQLite's `data_version` (another process
committed) and the door's own write count, plus the number of running
jobs for the badge in the navigation. When the stamp moved and a
listing is open (inbox, browse, a document, review, promote, jobs,
pages), the view is rendered again in place, keeping the scroll
position, and never while something is being typed. One small query
per ten seconds per open tab is the whole cost.

## 3l½. What runs on its own, and what you run

With the door up and a worker watching (`prax work --watch`, on the
machine with the models), a capture goes all the way on its own. That
holds for an upload, a page from the extension and a file in the drop
folder alike:

| on its own, for every new document | where |
|---|---|
| parse: the figures found and referenced, ligatures and Symbol-font glyphs turned into letters, page markers, the text cleaned | the parsers, `store.index_text` |
| a title where the file name was one; the graph extraction under the current ontology; the typing rules over what it queued; the vectors | the worker's steps (titles, extract, embed) |
| an image described; a parsed document's figures read by the vision model; a video's automatic transcript punctuated (the polish step) and then its frames read; a marker read's display equations read (the formulas step) | reading requests the door places itself after a text lands (`pipeline.follow_ups`), for a capture parsed at ingest and a worker's parse alike, when the step's model is a local server. Nothing is spent unasked. With Claude as the model these stay yours to ask for |
| a request placed on a document's page ("read again…") | the worker, before the pending captures |
| a capture nothing here could read, such as a scan without a text layer: the first extractor refuses it, the fallback finds nothing. It is tried once and then left. The inbox says "no text found" and the Health panel lists it (`unreadable-documents`). OCR or the vision model over its pages is yours to ask for on its page | the door, which does not hand a run chain out again |
| jobs whose process is gone closed; the drop folder consumed | the door |

Some things stay a command or a click, because they cost money, time
or a decision:

- the promote pass (`prax work --steps promote --spend`, Claude over
  the flagged documents);
- the model typing pass over the review queue;
- OCR of scans, and the vision model over whole pages
  (`vision-pages`);
- a re-read of the whole library at once after a parser changes (the
  `--upgrade` runs above); the nightly pass below does it a few at a
  time instead;
- the ontology migrations;
- the repairs: `prax heal`, or the Health panel at the foot of the
  Jobs page, which shows what every ailment finds right now and
  repairs the repairable ones with one button. That is a job; nothing
  is deleted.

The curated imports' own backlog (Zotero, GitHub, chats) is a worker
with `--scope all`: the nightly one, or `prax work --scope all` now.

## 3l¾. Keeping the library current: what is versioned, and the nightly pass

The code moves and the data has to follow. Everything a pass produces
carries the version of what produced it, and every earlier result
stays addressable:

| what | versioned by | where the history is |
|---|---|---|
| the original | its sha256; it never changes | the archive |
| the text | the extractor's stamp `name/version[-rN][+variant]` in `meta.text_source`. `-rN` is prax's own revision of that extractor, bumped whenever its output changes (the figures it finds, a cleaner reading, page markers) | `meta.parse_history`: every attempt with its extractor, outcome, size, seconds, and the artifact's `text_hash`. An earlier text is still in the archive under its own hash, never overwritten |
| the readings (an image, a page's figures, whole pages) | the reading model's name in the stamp (`vision/…+server-35b`). Readings are additive: a second model's is kept beside the first | the reading itself carries each model's name |
| chunks and vectors | disposable, derived from the text. `chunk_embeddings` says which chunk has a vector from which model. Chunks whose text did not change keep their ids and vectors across a re-index | none needed |
| the graph | `ontology_version`, `producer` and `run` on every edge, the record-time columns `valid_from`, `valid_to`, `ingested_at`, and the world-time columns `world_from`, `world_to` with their precision. A better pass ends the old edges and writes new ones. The database refuses a delete (migration 35), and a repair records what it ended in `edge_endings` | the `edges` table is its own history |
| the extraction | `meta.extraction` (extractor, ontology version, run, counts) and `meta.extraction_history` | the same |
| a page | numbered revisions with their author | `page_revisions` |

A document is **stale** when its stamp names an extractor whose
revision prax has moved on since (`parsers.behind`). A re-read would
produce something new, or say `same` and cost only the parse. An
annotating extractor whose addition *is* what a revision added says so
(`Extractor.covers`: `figure-refs` covers `pymupdf4llm` r2 and
`trafilatura` r3). After it runs, the stamp moves to that revision, and
the document is not read again for what it already has. The Health
panel counts the stale ones (`stale-parses`). There are four ways to
bring a stale text up to date, from cheapest to dearest:

| way | when | what it costs |
|---|---|---|
| the ailment's repair: "repair" next to `stale-parses` on the Jobs page, or `prax heal --check stale-parses --apply` (a run takes up to 5,000; press again for the rest) | an annotation in the history already made the revision's change (the figure-refs pass over the library ran before stamps moved) | moves the stamp and writes a `stamped` history entry; nothing is read |
| the backlog pass, below | the revision changed what the extractor produces | a re-read per document, a batch a night; `same` when nothing came of it |
| `prax reread --extractor <name> --text-source <old stamp>`: a reading request on every document the old stamp matches, drained by the worker | you want the whole library at the new revision now, not over nights | every document, forced, as the worker gets to them |
| "read again…" on a document's page | one document, now, with the extractor of your choice | that one read |

The backlog pass:

    prax work --scope all --limit 100      # captures first, then a hundred stale ones

In scope `all` the parse step hands out the stale documents after the
pending captures, oldest first, a batch at a time. The worker re-reads
each with the current extractor. The door keeps or upgrades the text
by the usual rule: a suspiciously short new text keeps the old. A
re-read that comes out the same moves the stamp and touches nothing
else.

The pass runs as the worker's nightly pass on the machine with the
models: `nightly: "03:00"` under `run.worker` (4b), or `prax work
--watch --nightly 03:00` by hand. When that hour comes round each day,
the watching worker does one pass over everything, `nightly_limit`
documents a step, then goes back to watching. A worker started after
the hour waits for the next night's pass; it does not run a pass over
everything at noon. A worker not under `prax up` can use cron:

    0 3 * * * PRAX_TOKEN=<token> /srv/prax/.venv/bin/prax work --scope all --limit 100 --door http://127.0.0.1:8000 >> /srv/prax-data/logs/nightly.log 2>&1

Read the token from the environment or a file instead of writing it
into the task. `--limit` is how much of the night the pass may take. A
hundred PDFs is a few minutes. Readings by the vision model, when the
door asks for them after a re-read found figures, follow in the next
watch cycle. A worker already running `--watch --scope all` needs no
task: the same pass is what it does when the captures are done.

The other steps have their own notion of stale, and the same pass
applies it. `titles` reads the documents whose title is still a file
name. `extract` reads the documents not yet extracted under the current
version of their ontology subset, either never extracted or extracted
before a module grew. In scope `all` that is the library's whole
extraction backlog, oldest first, a hundred a night with the local
model. `embed` reads the chunks without a vector from the current
model. `--steps parse,embed` keeps only the texts and their vectors
current and leaves the graph for a pass you name.

What the pass does not do: it does not re-run extractors that are
explicit only (OCR, `vision-pages`, Docling). What was asked for once
is not asked for again by itself. It does not spend money: the worker
refuses a paid model in any step, whatever the scope.

### A worker that has read an older prax.yaml

A worker loads the configuration and the code once, at start. Change
either — add a step, edit `prax.yaml` — and the worker already running
does not know about it. Before 2026-09-24 it failed every pass in the
same way for ever: 519 of them in three hours, doing no work, logging
identically, showing "up" in `prax up --status`, and growing by about
350 MB an hour in the error loop until the machine had nothing left.

A worker stops now after five passes that fail the same way, and `prax
up` starts one that has read the current configuration. So the repair is
automatic; what it costs is a gap of a few passes.

Restart it by hand after a change if you do not want to wait:

    prax up --restart worker

`prax up --status` shows when each role last started, which is the
quickest way to see that a worker predates a change you have made.

## 3m. Healing what recurs

Extraction at scale leaves the same few kinds of damage behind, and
they come back with every pass. So they have names and a place:
`prax.store.repair`.

    prax heal                              what is wrong (changes nothing)
    prax heal --apply                      repair all of it
    prax reread --extractor pymupdf4llm-ocr --unreadable     what an ailment offers, from the shell
    prax heal --check self-edges --apply   one kind
    prax heal --json                       for a script

The Health panel at the foot of the Jobs page is the same thing with
buttons: "repair" next to each ailment that can be repaired (one kind,
like `--check`), and one for all of them together. One kind at a time
is the usual way. What you meant to leave alone, such as a few unnamed
entities you still want to look at, stays alone.

| ailment | what it is | what repairing does |
|---|---|---|
| `placeholder-entities` | a model copied a word out of its own prompt: "source name", "target name", "unknown", "n/a" | ends every edge they carry; the entity stays as the record of what happened |
| `reference-number-entities` | "[12]", "fig. 3", a bare year. The ontology says a reference number is never a name | ends their edges |
| `mangled-names` | a citation importer left markup or line breaks in a title: `<i>The Origins of Music</i>` | cleans the name, or merges into the entity that already carries the clean one |
| `wire-names` | an extractor's own wire syntax glued to a name: `chord dst_type=concept(confidence=EXTRACTED evidence=…`, `x(dst=y)`. A line the model wrote in the triple format, taken whole (1,612 in the library on 2026-09-17, two of them at the top of the likely tier) | cuts the name at the syntax and cleans it, or merges into the entity that already carries it. A name that was nothing but syntax has its edges ended |
| `twin-documents` | two live documents with one title and the same text: a PDF downloaded twice, a book kept in two prints. Different bytes, so the hash did not fold them (236 pairs in the library on 2026-09-18) | retires the twin into the keeper (more live edges, then the older one). What it holds and the keeper lacks moves over first (`retire_document` with `duplicate_of`) |
| `unnamed-entities` | no name at all, or a whole citation as one. A claim is a sentence and is left alone | ends their edges |
| `self-edges` | an edge from a thing to itself, left after two names were merged | ends them |
| `specializes-own-type` | a thing that specializes only its own type: jins Rast specializes "jins", a chord "chord" (`Ontology.names_own_type`). An extraction refuses these since 2026-12-11; 35 were live then | ends them under a heal run, which `restore_run` undoes |
| `doubtful-evidence` | an edge whose quote cannot carry it (`prax.text.evidence`, the lexicon's `evidence` section): the model's own note where the quote belongs ("Note: title inferred…"), a contents line or a negation behind a relation that asserts something ("unlike X" for `extends X`), or OCR noise. 69 negated, 97 contents lines, 498 notes and 1,159 noise on 2026-11-17 | a report only: a person decides. An extraction sends such a triple to the review queue, and the typing rules and the replay leave the item to a person |
| `replayed-refusals` | an edge the nightly replay wrote from a review item an extraction sent there for its quote: until 2026-11-27 `review.replay` linked every open item that fit the ontology, and these fit (415 of 434 since 2026-11-17) | end the edges under a heal run, which `restore_run` undoes, and open the items again; a cited work the quote names, which the model was only unsure of, stays |
| `edges-of-retired-documents`, `review-of-retired-documents` | written by a pass that was already reading a document when it was retired | ends them; resolves the queue items as dropped |
| `unpolished-transcripts` | videos whose transcript is the automatic one as it came, the polish not written yet (captured before the step existed, or while its model was away) | a report with an offer: polish all of them (`prax reread --extractor polish --unpolished`) |
| `stale-extractions` | documents whose extraction was made from a text a later read has replaced (marker over a pymupdf4llm text, OCR over a scan). The graph speaks of a text that is gone | moves the stamp aside so the extract step selects them again. The old reading's edges are retired when the new one is applied. A replacing read does this on the way in now; these are from before |
| `stale-jobs` | a job still marked running whose heartbeat stopped a day ago (the door reaps its own host within minutes) | closes them as failed |
| `unmapped-glyphs` | a text still holding ligature glyphs (ﬁ, ﬂ) or Symbol-font code points (=, ∈, α as private-use characters) from before every text was cleaned on the way in (`prax.text.glyphs`). Boxes on screen, words search cannot match | re-indexes each from its own artifact, cleaned. Chunks with unchanged text keep their vectors |
| `extraction-failed` | documents the extract step could not read under the current ontology: a prompt the model's slot cannot hold even after the cut, or a server error. The error is kept in `meta.extraction_error`, and the passes leave them out until the ontology moves or a reading succeeds | forgets the errors that were the model server's (loading, down, refused), so those are selected again. A prompt no slot holds stays |
| `stale-parses` | documents read by an extractor prax has revised since. A re-read would produce something new, or say `same` | moves the stamp where an annotation in the history already made the revision's change (figure references placed). The rest the backlog pass reads a few at a time, or `--upgrade` at once (3l¾) |
| `documents-without-an-extractor` | something waiting for text of a kind nothing here can read | a report: install what reads it (3b) or retire it |
| `not-documents` | originals that cannot be what their type says: a macOS resource fork (`._file`), a Windows shortcut, a program, an empty file, a PDF without its header. Registered from a folder that held them beside the real files | retires them (row and bytes stay). The unreadable list is the scans again |
| `uncounted-pages` | PDFs with text whose page count no parse recorded (read before the worker kept `meta.pages`). `thin-texts` cannot weigh them | opens each PDF once and writes its count. Needs pymupdf on the door. A check never opens a file; ten thousand of them took 200 s |
| `thin-texts` | PDFs of five pages or more with under 100 bytes of text a page: scans whose text layer is the cover's, read as if it were the book (a Google Books scan whose only text is its usage page) | a report, with an offer on the panel: OCR over all of them (`prax reread --extractor pymupdf4llm-ocr --thin`; a scan longer than `parse.ocr_max_pages` is read in windows, one pass after another) |
| `unreadable-documents` | documents every extractor here has tried and found no text in (scans without a text layer). They wait and are not tried again | a report, with two offers on the panel: OCR over all of them, or the vision model over their scanned pages (`prax reread --unreadable --extractor …`). Or retire them |
| `chunks-without-vectors` | the current model has no vector for them | a report: run a worker |

Two kinds of damage the cleaning cannot undo. A glyph the PDF's font
gave no name at all comes out of MuPDF as U+FFFD. A symbol font other
than Adobe's (the F1xx, F2xx private-use ranges) comes out as a code
point nobody can read back. Both are lost at extraction. The UI shows
the first as a small box, not a question mark. Only OCR or Docling can
recover those, and only sometimes. The UI's Literata covers Latin.
Greek, Cyrillic, maths and CJK fall through to the reading stack's
next faces (STIX Two Text, Georgia, Cambria) and the system's own, so
a symbol that is a real character renders. A box that survives the
heal is one of the two lost kinds.

Nothing is deleted. An edge is invalidated, so it keeps its provenance
and its place in history (invariant 8), and a later pass can write the
right one. A review item is resolved as dropped. A job row is closed.
The pass announces itself as a job. `GET /heal` is the looking half of
`POST /heal`, so the UI and a cron line see the same thing the command
does.

Adding an ailment is a `find` (what is wrong, as rows a person can
read), optionally a `repair`, and an entry in `AILMENTS`. The rule this
module lives by: **look before repairing**. The first draft of
`unnamed-entities` flagged every name over 200 characters and would
have thrown away 27 real claims and 94 real citations. The dry run
against the library caught it, which is why the dry run is the default.

## 3n. Maintenance: what the store does to itself

A few tables are derived from the rest and drift unless they are
rebuilt. None of that needs a model or a decision, so it is one pass:
a job on the door, run by the nightly task after the worker's pass, and
by `prax maintain` on request:

    prax maintain                      # every pass
    prax maintain --only acronyms      # one

| pass | what it rebuilds |
|---|---|
| `acronyms` | the acronyms table from every text's "phrase (ACRONYM)" definitions (3d): what a query token expands to. Minutes over a large library |
| `fields` | the document retrieval field (title, kind, summary) of every document. Run it after titles were fixed or summaries written |
| `domains` | the domain set of every document nobody assigned by hand, from the `domains:` rules in `prax.yaml` (3e). Nothing without rules |
| `dedupe` | the duplicate captures of one page, retired as duplicates of the keeper. A union: their facts, tags, domains and stamps join the keeper's first (3l). Row and file kept |
| `review` | the review queue: a replay against the current ontology (a typed item it accepts now becomes an edge), then the typing rules over every open item (3e). What the door does for one document after its extraction, for the whole queue |
| `references` | the citations a document's own reference list makes to documents in the library (3f). The entries under a References/Bibliography heading are read by rules (`prax.text.references`) and matched against the document field by title, creators and year. The `cites` edges are `EXTRACTED` by a printed DOI or arXiv id, `INFERRED` by a title match with the score in the evidence, `AMBIGUOUS` for each of several candidates within the margin (twins in the library). A document is read once per text (`meta.references`); a re-read retires the earlier edges. Measured in `docs/eval/references-2026-09-20.md` |
| `fts` | the keyword index's segments merged a little (FTS5's `merge`, up to a minute). Every batch of chunks leaves a segment behind, and a term spread over two dozen of them is read from two dozen places when the cache is cold |
| `lengths` | `documents.text_len`, the length of each text artifact, for the texts indexed before the column existed (migration 15). Each artifact read once; nothing after that. Until it has run, a request for such a document's row alone reads the artifact, as before |
| `proposes` | the `proposes` edge between a paper and the method named after it, where one name is carried by both. Never a merge (`docs/normalization.md`) |
| `languages` | `meta.lang` of every document that does not say yet, and the language of every summary that does not say yet (`prax.text.language`). A document that says is passed over |
| `published` | `meta.published` of every document that does not say yet, from its record, the extension's paper, the arXiv id, and a web page's tags and markup (`store.published_of`) |
| `licences` | `meta.licence` of every text not read for it yet: the line it prints about itself in its first 8,000 or last 4,000 characters ("This article is licensed under a Creative Commons Attribution 4.0 International License"), and what its own records name (a Zotero item's `rights`, a repository's licence on GitHub), the most trusted kept (`store.LICENCE_BY`; `prax.text.licences`). Each text is read once per version of the reading (`meta.licence_read`). A search keeps the documents under one licence with `licence=` (`open`, `cc`, `any`, a family such as `CC-BY`, an id), and so does a walk |
| `places` | where each live edge's quote stands in its text, for the edges written before extraction recorded it (migration 48, `quotes.place`). A quote not in the text gets the text's hash and no range |
| `markup` | the facts a web page's schema.org JSON-LD states (authors, publisher, a recipe's ingredients and cuisine), `EXTRACTED` with producer `jsonld`, stamped in `meta.markup` |
| `private` | the personal-document rules (`prax.wall.private`, `private:` in prax.yaml) over every open document no person has decided about (4½) |
| `names` | every entity's shown name rebuilt from its labels, in the language this host shows (`graph.language`) |
| `attachment` | how much of the library each mechanism holds: the numbers invariants 6 and 7 are measured by |
| `rules` | the INFERRED edges that follow from what is stated (transitive, symmetric, inverse relations), with their premises in `edge_premises` (`store.derive_rules`) |
| `conflicts` | two facts of a functional relation that cannot both hold, kept in `edge_conflicts` (`store.find_conflicts`). Shown as `disputed`, never resolved |
| `communities` | the regions of the library rebuilt at two levels (`prax.graph.communities`, `docs/communities.md`) |
| `histories` | the parse and extraction histories held to `HISTORY_KEEP` entries |
| `events` | photos taken close together found again as candidate events for the Review page (`store.find_event_candidates`); what a person decided is kept. `events` in prax.yaml (3k) sets the gap and the least group |
| `versions` | pairs of live documents of one title (or one arXiv id) whose texts share at least a tenth of their runs of five words, for the Review page's versions tab (`store.find_versions`): versions of one work, one text twice, or different. A pair is measured again only when a text changed; an answer is kept |
| `facegroups` | the faces that are probably one person, grouped by density over the face vectors (`prax.ml.clusters`, HDBSCAN) for the Review page's face groups tab; a group keeps its id while its faces change. `faces.groups` in prax.yaml: `neighbours` (15), `min_size` (3), `min_samples` (3), `floor` (0.3). The "who is this?" tab is no pass: it matches the open faces against the named ones on request, with `faces.match`: `neighbours` (5, the named faces that vote), `line` (0.45, the least cosine similarity offered) and `margin` (0.05, how much nearer than anyone else) |
| `melodies` | the music pack's, on a host that names it in `packs:`: the melodies of the figures read into MusicXML that have none at the current `melody.VERSION`, and the melodies no figure holds a reading of any more forgotten (`prax.packs.music.tunes.backfill`) |
| `pieces` | the music pack's, likewise: the maqam each piece a book of notation prints is in, from its title above a read figure: `musical_work in_mode musical_mode`, `EXTRACTED` with producer `titles` and the title line as the quote (`prax.packs.music.pieces`), in the documents whose domains name music; stamped in `meta.pieces` |
| `rechunk` (only with `--rechunk`) | every chunk rebuilt from its text artifact, after a change to the chunker (3c). The nightly has no reason to |
| `rejudge` (only when named) | the corpus's rulings on which names are the library's word, asked again under the current test |
| `vectors` (only when named) | both vector deltas merged and the chunk index rid of vectors of chunks that are gone, rebuilt when they are a tenth of it (`compact_vectors`) |

What stays out on purpose: the repairs (`prax heal`, 3m; a person picks
the ailment), the readings and extractions (the worker, with a model),
and entity resolution (the likely merges are a decision). `POST
/maintain {only}` starts the job. The Jobs view shows which pass it is
on.

## 4. Running the HTTP door

    uvicorn prax.api:app --reload --port 8000

### Access

The door checks one shared secret, `PRAX_TOKEN`, on every request
except the UI's static files and `/health`. Generate one and set it in
the service's environment:

    python -c "import secrets; print(secrets.token_urlsafe(32))"
    $env:PRAX_TOKEN = "<the token>"          # PowerShell
    export PRAX_TOKEN=<the token>             # shell

Scripts and the extension send `Authorization: Bearer <token>`. An
extension also needs its origin in `PRAX_CORS_ORIGINS`
(comma-separated, `docs/extension.md`); leave it unset otherwise. In the
web UI, a refused request shows "Access token required" above the page,
with a link to Settings. Enter the token under Access there and press
Sign in. The UI exchanges it once for an HttpOnly session cookie (`POST
/session`, 30 days; Sign out is `DELETE /session`), so links to
originals work in new tabs. Without `PRAX_TOKEN` the door admits
loopback clients only. That is what a development server needs, and it
keeps a misconfigured deployment closed. On the serving host, bind the
service to the private network's interface with `--host <that
address>`: the LAN, or a VPN address such as Tailscale's `100.x.y.z`.
Never bind a public one. Plain HTTP inside the private network is
fine. Use TLS through a reverse proxy only if the door were ever
exposed. The MCP server talks to the door with the same token.

To see which files of this machine set the token, and to change it:

    prax token admin          # each file, the token's length, whether they agree
    prax token admin --new    # a new token, written to all of them

It looks in `~/.config/environment.d/*.conf` (what systemd gives `prax
up`), `~/.config/prax/*.env` (for a shell's profile to source), and
`up.env` and `door.token` in the data directory (`--data-dir`, else
`PRAX_DATA_DIR`). With a token set nowhere, `--new` writes `door.token`.
When `PRAX_TOKEN` is in the environment and none of these files sets it,
`--new` changes nothing and says so. It prints the new token once and has
systemd read `environment.d` again. It restarts nothing: the door keeps
the old token until `prax up --stop`, after which systemd starts it
again. An open terminal, and a Claude Code started from it, keep the old
one until they are opened again.

The token is the whole lock: the door has no lock-out and no second
factor. Make it long (the line above gives 43 characters). Under 24
the door warns (`prax.wall.strength`): in its log at start, in `prax up
--status`, and to the administrator in the UI's Settings and on the
Admin page's tokens tab. When the token lives in `<data
dir>/door.token`, keep the file readable by you alone (`chmod 600` on
Linux). Three things the door refuses on its own, whatever the token.
A fetch from a private address: `POST /ingest/url`, the importers and
the MCP `capture_url` tool are refused for this machine, the LAN, the
tailnet and link-local addresses, unless `door.fetch_private: true` in
`prax.yaml` allows them. A body over `door.max_upload_mb` (256). A
captured page or an SVG served as anything but a sandboxed document.
The MCP server's
`ingest_file` reads under its working directory only unless
`PRAX_INGEST_ROOTS` names more (`docs/claude-workflow.md`). The audit
that set these is `docs/audit/security-2026-09-22.md`.

Endpoints:

| Method | Path | Body / params | Returns |
|---|---|---|---|
| POST | `/ingest` | JSON `{text, title?, source_url?}` | `{doc_id, hash, created}` |
| POST | `/ingest/file` | multipart `file`, form `title?`, `source_url?` | `{doc_id, hash, created}` |
| GET | `/get/{doc_id}` | `offset?`, `max_chars?` | document row plus text |
| GET | `/search` | `q`, `limit?`, `kind?`, `mode?` | list of `{chunk_id, doc_id, title, snippet, score, kind, heading, page, figure}`. `figure` is a figure chunk's image reference, served by `/doc/{id}/figure/{ref}` |
| GET | `/chunk/{chunk_id}` | | one chunk: text, kind, heading, locator, table `data` |
| POST | `/link` | JSON `{src, src_type, rel, dst, dst_type, confidence?, source_doc?}` | `{edge_id}` |
| GET | `/traverse` | `entity`, `hops?` (max 2) | list of edges with types and hop distance |

The same process serves the web UI at `http://127.0.0.1:8000/ui/`;
`/` redirects there. It has search, document and browse views, and the
graph view from Stage 3. It needs no build step. The files live in
`src/prax/ui/`.

A first smoke run from PowerShell:

    Invoke-RestMethod -Method Post http://127.0.0.1:8000/ingest `
      -ContentType application/json `
      -Body '{"text": "Granular synthesis smears transients.", "title": "note"}'
    Invoke-RestMethod "http://127.0.0.1:8000/search?q=granular"

### From another machine on the private network

A door started with the defaults is invisible from the next room, by
design twice over. `prax serve` binds `127.0.0.1`, so the LAN gets no
listener at all: a browser on another machine waits and times out. And
without `PRAX_TOKEN` the door admits loopback clients only, so it would
answer 401 even if it heard them. Opening it takes three things, on the
machine that runs the door:

1. A token in the door's environment, and the same one in the worker's,
   since the worker is a client too:

        $env:PRAX_TOKEN = "<the token>"        # PowerShell; generate one as above
        prax serve --host 0.0.0.0 --port 8000  # or --host <this machine's private address>
        prax work --watch --interval 20        # in another shell, same variable

   `0.0.0.0` means every interface of the machine. A home LAN behind
   the router is fine; the token is what gates it. On a machine with a
   public interface, bind the private address instead.

2. A firewall rule for the port. Windows asks on the first bind when
   the door runs in a console. Started hidden it does not ask, and the
   rule needs an administrator's PowerShell:

        New-NetFirewallRule -DisplayName "prax door" -Direction Inbound `
          -Action Allow -Protocol TCP -LocalPort 8000 -Profile Private

   `-Profile Private` keeps it to networks marked private. Check the
   current network's profile with `Get-NetConnectionProfile`.

3. The token on the other machine. The web UI at
   `http://<address>:8000/ui/` asks for it once and keeps a session
   cookie. The `prax` command takes `--door http://<address>:8000` and
   `PRAX_TOKEN`. The MCP server and the Claude Code plugin read
   `PRAX_DOOR` and `PRAX_TOKEN` (`docs/claude-workflow.md`), and need
   prax installed on that machine too (`clients/claude-plugin/README.md`,
   "On another machine"). The
   browser extension has both in its options (`docs/extension.md`).

A check from the door's own machine through its LAN address, not
loopback, proves the bind and the token together:

    curl -s -o /dev/null -w "%{http_code}\n" http://<address>:8000/search?q=x                       # 401
    curl -s -o /dev/null -w "%{http_code}\n" -H "Authorization: Bearer <token>" http://<address>:8000/search?q=x   # 200

The door's log (`logs/door.err.log` on the batch host) records a
refused request as one line with the client and the reason. It reads
`refused GET /search from 192.168.178.23: missing or invalid token`.
A line from uvicorn saying `Invalid HTTP request received` is a client
speaking TLS to the plain HTTP port. That is a URL typed with
`https://`, or a browser's HTTPS-first attempt before it falls back,
which is harmless. It can also be an extension whose manifest lets
Firefox's default MV3 policy upgrade its fetches. prax's manifest sets its own policy without
`upgrade-insecure-requests` for that reason (`docs/extension.md`).

Anything that talked to the door without a token before, such as a
local script or this session's `curl`, needs the header from then on.
`/health` and the UI's files stay open.

**HTTP or HTTPS.** Plain HTTP inside the private network is the design.
What travels is the token and the documents, and the private network
is what keeps them private: a home LAN behind the router, or a VPN.
Tailscale encrypts the wire itself, so plain HTTP over a `100.x.y.z`
address is already private. HTTPS on the door is a certificate
problem, not a code one. The door serves it with

    prax serve --host 0.0.0.0 --ssl-certfile cert.pem --ssl-keyfile key.pem

and the session cookie becomes `Secure`. But a certificate for a bare
LAN address has to be one every client trusts. A self-signed one means
a warning in the browser and, worse, a silent failure in the
extension, which cannot click through. Two ways work. One is a private
CA whose root is installed on every client: mkcert, or Caddy in front
of the door with `tls internal`; Firefox needs
`security.enterprise_roots.enabled` or the root in its own store. The
other is a real certificate for a real name: `tailscale cert
<name>.ts.net` issues one for the machine's Tailscale name, which is
the clean answer when the board is reached that way. Neither is worth
doing for a LAN with only your own devices on it. Either is, the day
the door is reachable from a network you do not run.

## 4½. Who sees what: named tokens and personal documents

The library keeps everything: papers, and also bank statements, contracts
and invoices. `PRAX_TOKEN` is the administrator and sees all of it. A
**named token** sees less. Give one to anything that should not see your
paperwork, such as an MCP client on another machine:

    prax token add friend                                     # a reader; the secret is printed once
    prax token add laptop --role contributor --domain research --domain studio
    prax token add assistant --role contributor --personal    # every module, personal documents too
    prax token role friend --role contributor                 # the same secret, more rights
    prax token list
    prax token remove laptop

The **Admin** page of the web interface does the same: its "tokens" tab
lists them with when each was last used, makes one (the secret shown
once) and revokes one. Its "personal?" tab shows the rules in force above
the documents they suspect, "marked personal" lists every document marked
so, and "clean up" takes clutter out in bulk (`docs/review.md`). A
document's own page has **properties…**: where it came from (the source,
who sent it, the NAS path), what it is, its domains and tags, and who may
see it, with personal and not personal beside that.

A named token sees only the modules it is given, and no document marked
personal or suspected personal unless it was made with `--personal`.
What it may do is its role:

| role | may | may not |
|---|---|---|
| `reader` (the default) | search, read documents, figures and originals, read pages, walk the graph, ask | ask with a paid model (the passages come back and no answer, or a 403 when the paid model is named), change anything |
| `contributor` | what a reader may, and capture URLs and files, add text, write and append to pages, link two things, rename a document, set its modules, promote it, ask for a reading | the people, faces, review, clean-up, imports and Admin, like a reader |

An MCP client that writes pages needs a contributor. A token made before
roles existed (2026-10-27) is a contributor, so nothing it did stops
working. The Admin page's "tokens" tab shows each token's role and
changes it in place; the secret stays the same. Only a hash of the
secret is kept.

A named token also signs in to the web interface, which is how you give
someone else a look at your library from their phone or laptop: make
one on the Admin page's "tokens" tab, without `--personal`, and give
them the secret once. Signed in with it, the page shows Search, Ask,
Browse, Graph and Pages, and a document's page, all without your personal
documents. People and faces, the regions of the graph, Review, Promote,
Inbox, Jobs and Admin are not shown and are refused. A reader's page has
no edit links either, and its questions cost you nothing. Revoke the
token on the same tab when the visit is over.

**What is personal** is decided in two steps. Rules *suspect* a document,
and a person decides on the Admin page's "personal?" tab. The rules run
when a text is indexed, so a statement sent from the NAS is closed off as
it lands, and nightly over the library (`prax maintain --only private`).
They look at the title, the paths a document came from and the first
5,000 characters of its text:

- a **strong** word marks a document alone: *Kontoauszug*, *payslip*,
  *Mietvertrag*, *Steuerbescheid*, *Einkommensteuer*;
- a **weak** one counts only with a second: an invoice word, an insurance
  word, your name, an IBAN whose check digits add up, an identity
  document. *Rechnung* alone is a paper on calculus; *Rechnung* and your
  name is a bill. Synonyms count once;
- a **path** marks everything that came from under it.

The defaults are in `prax.wall.private`. Your own additions go in `prax.yaml`,
and only there, because your name must never reach the repository:

    private:
      names: [Jane Example]          # a weak cue each, found in file names too
      paths: [/volume1/admin/]       # everything that came from under these
      strong: [Nebenkostenabrechnung]
      weak: [Kaution]

The Admin page shows the rules in force, the defaults and what
`prax.yaml` adds, and counts your names without spelling them; it does
not edit them. A document is shown to you with the cues that made it suspect. Your name
is shown as "name", never spelled out. **Personal** keeps it from the
restricted tokens for good. **Not personal** opens it again. The rules
never overrule either answer, and a changed rule reads the rest of the
library again at the next nightly pass.

## 4a. The `prax` command

One command for the everyday work, the same one wherever the door is:

    prax                              where things stand, and what to type
    prax search granular synthesis    find documents
    prax ask --answer how does a feedback delay network work
    prax ask --answer --steps 12 which methods extend ADAA, and who proposed them
    prax add ~/Downloads/paper.pdf --domain research
    prax add https://example.org/article
    prax import links bookmarks.html  what a service or an app exported
    prax show 4312                    read one in the terminal
    prax open 4312                    …or in the browser
    prax status                       the store, the graph, this host
    prax inbox                        what came in, what still waits
    prax jobs                         passes running now and lately
    prax heal                         what recurring damage is in the store
    prax maintain                     what the store does to itself: acronyms, fields, domains, duplicates
    prax reread --extractor X ...     a reading on a selection: --unreadable, --thin, --mime, --text-source, --ids; --wait
    prax readings                     the reading queue per extractor; --wait blocks until it drains
    prax backup D:/prax-backup        copy the store (only what is new)
    prax work --watch                 be the worker for a door
    prax serve                        run the door here
    prax doctor                       when something feels wrong
    prax models                       which model does which step
    prax graph "wave digital filter"  what the graph knows around a name
    prax pages                        the notes kept in the library

It is a client (`clients/cli/`, `prax.client`). Every command is one
HTTP call, and nothing opens the database. `--door` (or `PRAX_DOOR`)
points it at another machine: `prax --door http://board:8000 status`
from the desktop, or `prax work --watch --door http://board:8000` to
drain that board's queue with this machine's models. `PRAX_TOKEN` or
`--token` carries the bearer token when the door asks for one. Every
read command takes `--json` for a script to parse, and colour goes away
when the output is piped.

`scripts/work.py` is `prax work` for a machine without the command on
its PATH (a cron line, a service unit), and `prax serve` is the uvicorn
line. The maintenance passes are jobs on the door (`prax maintain`,
`prax resolve`, `prax heal`, `prax backup`). What still opens the
database itself is the known deviation of invariant 4 in CLAUDE.md: the
adjudicated tier of entity resolution and the measurement scripts, which
read it read-only.

## 4b. Always on: `prax up`

Until the store moves to a board (6), the desktop is the server. A
server survives a reboot, and, as it turned out, a closed terminal.
prax owns its process model. `run:` in `prax.yaml` names which of
prax's roles this host runs and with what, and `prax up` keeps them
running. The operating system's only job is to start `prax up` when
you log in and start it again if it vanishes. The same code does the
same thing on Windows, Linux and macOS, and the same tests cover it
there.

    run:
      llama-server: {model: server-35b}      # a models: entry with a serve: block (3h)
      door:         {host: 0.0.0.0, port: 8000}
      worker:       {interval: 20, nightly: "03:00", nightly_limit: 100}
    schedule:
      maintain: "03:30"
      backup: {at: "04:30", archive: false}  # to paths.backup

    prax up                  # here, in this terminal; ctrl-c stops everything in order
    prax up -d               # detached: survives this terminal
    prax up --status
    prax up --restart door   # after a code change; --restart all
    prax up --restart llama-server   # after a change to its model's serve: block
    prax up --stop llama-server   # that one stays stopped: the card free for a while
    prax up --start marker        # a role declared on_demand starts only when asked
    prax up --start llama-server  # and back (a --restart of a stopped role starts it too)
    prax up --stop           # everything, in order
    prax up --install        # start at login; --uninstall removes the entry
    prax up --tray           # the same, with a tray icon as its face (see below)
    prax tray                # an icon beside the prax up already running

| role | what | waits for |
|---|---|---|
| `llama-server` | llama-server for the model named, from its `serve:` block (3h) | — |
| `reranker` | a second llama-server with a cross-encoder (`serve: {reranker: true}`) | — |
| `llama-server-<name>` | a further chat server, with the settings of `llama-server` (below) | — |
| `ocr-server` | the llama-server of marker's OCR model, a `models:` entry with a `serve:` block; marker's companion, which moves with it in a swap (3h) | — |
| `marker` | marker's server from its own venv, the PDF-to-LaTeX reading (3h). `on_demand: true` declares it without starting it. Its roles, memory and lock are its manifest (`prax.host.readers.MARKER`) | — |
| `door` | `prax serve --host … --port …` (`ssl_certfile`, `ssl_keyfile` for HTTPS) | — |
| `worker` | `prax work --watch`, with `--nightly` for one bounded pass over everything a day | the door, unless `door:` names one elsewhere |

### Roles that share a card

Two roles can want the same card. On a 24 GB one a 20 GB model and
marker's 5 GB of layout models do not both fit, and until now that was
an evening of six commands (3h). `group:` says they compete:

    run:
      llama-server: {model: server-35b, group: card}
      marker: {venv: …, on_demand: true, group: card}

    prax up --swap marker      # the card to marker; back when nothing waits for it
    prax up --swap llama-server-strata --hold   # until --unswap, work or none
    prax up --unswap           # back now, whatever is left
    prax up --status           # who holds it, and what waits for whom

What the supervisor does with that: it reads the cards
(`nvidia-smi`, `prax.host.hostinfo.gpu`) and what each role needs — a
served model needs what its file takes, marker 5 GB unless `ngl: 0`
puts it on the CPU, `needs_vram_mb:` says otherwise. When the borrower
fits beside what is there, nothing is stopped and both run. When it
does not, the holders stop, the borrower starts, and the group goes
back when the door reports no work left for the borrower
(`GET /work/demand`, the reading requests nobody has taken) and stays
quiet for ninety seconds. `back_when: never` (`--swap ROLE --hold`; the
`--swap` of the UI offers it too) leaves it until asked, and its server
is not stopped for `idle_minutes` of quiet meanwhile: it is for a model
used outside the door's work, a bench or a chat with its server, which
the door does not count as waiting. A swap a person asks for is not the
plan's to undo: only `--unswap`, the end of its work, or a person's
"do it now" for the role it was taken from gives the card back. A
`--start` of a role whose group is held where it does not fit is the
same swap; it never starts a second server on a full card.

The card is also shared with what runs outside prax: a training run, a
bench, a notebook. gpulease is a broker for it, a package of its own
(github.com/lodsb/gpulease). Install it once per host, not in prax's
venv, so every program uses the same `gpu`:

    uv tool install git+https://github.com/lodsb/gpulease

A job outside prax takes a lease with `gpu run --vram 14G -- python
train.py`. With

    host:
      broker: true            # card roles start under a lease
      broker_priority: batch  # theirs (background, batch, interactive)
      # broker_command: ~/.local/bin/gpu   # only when gpu is elsewhere

in `prax.yaml`, `prax up` starts every role with a `group:` and a known
memory need (`needs_vram_mb`, or the model file's size) through `gpu
run` too. Such a role starts once the card has room and shows `waits for
the card` in `prax up --status` meanwhile. Its lease is preemptable with
TERM, so a job of higher priority (`--priority person` or `interactive`)
has the server stopped; `prax up` starts it again, and it waits behind
that job. While an ask waits for such a server or holds it, `prax up`
raises its lease to `interactive` (`gpu priority`, gpulease 0.3), so a
batch job elsewhere does not have it stopped under a question; it goes
back to `broker_priority` when the ask's hold ends, five minutes after
the answer. The worker's reading of recordings, which runs on the card
for minutes in a process of its own, takes a lease of 3,000 MiB too; one
not granted in two minutes leaves the recordings for the next pass.
`gpu status` lists who holds the card and who waits. prax
finds `gpu` on the PATH or in `~/.local/bin`, and reads `gpu status
--json`; it imports nothing of the package. Between
its own roles, `prax up` still decides by its groups and its plan.

A role reads its command from `prax.yaml` again each time it starts, so
`--restart llama-server` (or a swap that starts it) brings a change to
its model's `serve:` block (`thinking: true`, the slots) with it. A file
that does not build leaves the old command running and says so in
`logs/up.log`. A role added to or removed from `run:` still needs the
supervisor restarted (`systemctl --user restart prax`, or `prax up
--stop` and `prax up`).

An ask waits up to five minutes for its model's server when it is not
up (swapped off the card, or stopped for being quiet), asking for it
meanwhile; the ask page shows that it waits. It is demand for the role
serving the model the question chose, not only the ask step's, and an
ask keeps the card for that role while it answers. A swap a person asked
for still wins: the ask then waits and says the model was not there.

`swap: auto` on a role lets the supervisor take the card for it by
itself, when the door's plan says its work goes next (`GET /work/plan`,
`prax.host.plan`). The plan waits until a swap is worth it: a person's
request after waiting three times the swap's cost (the two roles' load
times), the door's after twenty, 50 items at once, or any in the four
hours from the worker's `nightly` hour. It never takes the card from a
role still serving its own readings:

      marker: {venv: …, on_demand: true, group: card, swap: auto}

The default is `ask`: nothing moves unless a person asks, from the
command line, the tray, or the Jobs view. The Jobs view also lists
what waits, by role and action, each with a "do it now" (`POST
/work/now`). The supervisor carries it out at its next look at the
demand: a swap to that role, or the loan's end when the card was lent
away from it. It never moves the card while an answer is being written,
or for five minutes after one (`work.ASK_HOLD_SECONDS`), and a
borrower's `swap: auto` does not take the card back from a role a
person asked for. Each role's load time, from start to ready, is kept
in `run/loads.json` (the last five), and `prax up --status` and the
Jobs view show their median. That view shows each group,
who holds it, what waits for the roles that are down, and a button to
hand it over. The door writes the supervisor's command file for that
(`POST /up/command`); it supervises nothing itself, and says so when
no `prax up` runs on its host. A swap also releases the readings a
worker had set aside because the server they need was down, so the
next pass offers them at once instead of waiting out its ten minutes.

Nothing here is required: a host whose roles fit together declares no
group, and the supervisor never stops anything on its own.

### Two chat models on one card

Models are chosen per step (`steps:`), so one model can answer `ask`
while another does the bulk passes. A further chat server is a role
named `llama-server-<name>`, with the settings of `llama-server`:

    steps:
      extract: {model: server-35b}
      ask: {model: server-27b}
    run:
      llama-server: {model: server-35b, group: card}
      llama-server-ask: {model: server-27b, group: card, on_demand: true}

Each step's work waits for the role whose model it names
(`work.role_of_step`). A reading waits for the role of its step's model:
a figure for the one `vision` names (`work.role_work`). An ask that
finds its server down is answered with 503, counted as demand for that
role, and is a person's "do it now": the plan puts it next even while
another role is serving, and `prax up` swaps for it whatever its `swap:`
says. The ask hold of five minutes keeps the card with the role that
answered. It never stops the swap to that role. An ask that found no
server answered nothing and holds nothing. After the hold, with nothing
waiting for it, the card goes back. The first ask after a while costs
the 27B's load (about 45 s on the 4090), and the bulk passes wait for
the 35B's load (about three minutes) when the card comes back.

A chat server that is not llama-server (Strata, which keeps a big MoE's
experts in RAM) gives its whole command line as `serve.command`.
`{host}` and `{port}` in it are filled in from the model's `base_url`.
llama-server's other `serve:` settings mean nothing to it and are
refused; only `metrics` may stand beside it. There is no single GGUF to
size it by, so `run:` says what it needs of the card:

    models:
      strata-flash:
        kind: openai
        base_url: http://127.0.0.1:8081/v1
        model: qwen3.8-flash-next-iq3_s
        thinking: none
        serve:
          command: [~/src/strata/.venv/bin/python, ~/src/strata/serve/server.py,
                    --engine, strata, --config, ~/src/strata/strata-iq3_s.json,
                    --port, "{port}"]
    run:
      llama-server-strata: {model: strata-flash, group: card, needs_vram_mb: 23500}

Its idle count is read off Strata's JSON `/metrics` (`totals.requests`,
and a request being read or written as in flight). A word of the command
that starts with `~` is expanded.

### A card given back when nothing uses it

A desktop's card also draws the screen and runs the games. `idle_minutes`
on a model server gives it back after that long with nothing asked of
it, and brings it back when something is:

      llama-server: {model: server-35b, group: card, idle_minutes: 30}

Quiet is the server's own count (`/metrics`: decode calls, requests in
flight), read every thirty seconds; the Jobs view and `prax up --status`
show the role as `idle`. What loads it again is demand from the door
(`GET /work/demand`). A worker whose step's model is not answering
asks for no batch. It leaves the step's name with the door instead
(`GET /work/{step}?want=true`), and the door counts the step for the role
serving its model when the step has work. The nightly pass is over
before a woken server has loaded, so a step of it that found its model
down runs again, over everything, on each later look until the model
answers, for an hour at most (`worker.NIGHT_WAIT_MINUTES`). A worker whose server goes
away in the middle of a batch defers the item ("not yet", no error
against the document), which counts the same way. An `ask` that finds it gone
counts too, and answers that the model is loading. A load takes a few
minutes, which is why the quiet time is the hysteresis: nothing unloads
a server that was used in the last half hour. `prax up --start
llama-server` loads it at once.

On Windows a server's working set is trimmed once it has loaded (`trim`,
on by default there). With `--load-mode mmap` a fresh load leaves every
page of the model file in the working set although the card holds the
weights. On 2026-09-27 that was 11.9 GB; trimmed, it was 1.8 GB (the
experts of the layers kept on the CPU, the buffers) at the same tokens
per second, and the machine had 3.6 GB more available at once. `trim:
false` keeps them.

### A server that ignores the grammar

Extraction, the dates, the genres and the ask's steps send llama-server a
GBNF grammar, which holds the model to the step's format while it writes.
A server without a grammar decoder ignores it: Strata, or an API. prax
then checks the reply against the same grammar (`prax.text.gbnf`), and a
reply that does not follow it goes back to the model once, with the line
and column where it stopped following the format and what was expected
there. The second reply is used as it comes; the step's own parser and
the review queue deal with what is still wrong.

The ask's steps are checked more loosely. Their parser reads a step
without its note line, with a note longer than the grammar allows, or
with words after the action. Only a reply with no action line goes back,
because the parser would read it as "answer" and end the surf early
(`surf.unread`, passed to `chat` as `check`).

Which servers honour a grammar follows from the model's entry. A
llama-server does. A server that `prax up` starts with a `command:` of
its own does not, and neither does a model behind `api_key_env`.
`grammar: true` or `grammar: false` in the entry says otherwise:

    models:
      strata-flash: {kind: openai, base_url: http://127.0.0.1:8081/v1, …,
                     grammar: false}   # what follows from its command anyway

### Models that cost money: the ledger and the budget

A host whose steps are somebody's API has no card to run out of; it has
a bill. What is paid is what the file prices. A `claude` model always;
an `openai` one as soon as it has a `price:`, two numbers in USD per
million tokens, in and out. `paid: false` says a priced model is free
after all: a server of your own, priced so the ledger can compare it
with what it replaces.

    models:
      gpt: {kind: openai, base_url: https://api.openai.com/v1, model: …,
            api_key_env: OPENAI_API_KEY, price: [2, 8]}
    budget:
      daily_usd: 5        # 0 or absent: no limit
      monthly_usd: 50

Every paid call the door makes or takes in is a row in `spend`: when,
which step, which model, the document, the tokens, and the money at the
price of that moment (`store.record_spend`, migration 19). A price
changed later never rewrites what was paid. Nothing is written for a
local model.

A reading counts too, and used not to. The worker never writes to the
store, so what a reading paid travels home with its result. The client
records the tokens as it calls (`prax.ml.usage`) and the worker takes them
when the document is done. The door writes the row, under the step the
reading ran and the model the worker says it used. That last part
matters. A worker started against another configuration runs another
model, which is how 30 figures were read by Claude on 2026-09-23 with
nothing in the ledger to show it.

The two numbers are the host's ceiling, in UTC calendar days and
months, read against that ledger. When one is reached the door hands
out no paid work: the batch comes back empty with the reason, which the
worker prints. A paid `ask` is refused with 402, and the bundle still
comes back, so the caller's own model can answer. The `--spend` flag of
`prax work` is unchanged and still required: the budget is the ceiling,
`--spend` is consent for the run.

What is counted is money already spent, so a pass can pass the limit by
its last call and stop after it. A call is never split or refused
halfway.

    prax status                # what today and this month have cost
    GET /spending?days=30      # the budget, the ledger by step and model, the last calls

The Jobs view shows it as two bars with what each step and model cost.
Readings do not report their usage yet: the parsers return text, not
tokens. So a vision pass on a paid model is not in the ledger. The
worker still refuses a paid reading without `--spend`, and what it
cost is what the provider's own bill says.

`prax up` starts the roles in that order behind real health gates. The
worker starts once the door answers `/health`. A model server shows
*starting* until its own `/health` says loaded, three minutes cold for
the 35B. What dies is restarted after 1, 2, 4 … 60 seconds; a run of
five minutes starts the count over. The roles are stopped in reverse
order, with `SIGTERM` on Linux and macOS. On Windows a process without
a console can only be ended, which is safe for prax: the database is
in WAL mode, the archive is content-addressed, and every job is
re-selectable. Each role's output goes to `<data dir>/logs/<name>.log`,
rotated on every start with ten kept, and the supervisor's own lines
to `up.log`. It has no port and no state beyond a pid file and a
status file under `<data dir>/run/`, and a command queue
(`run/commands/`, one file per command, renamed into place whole) that
`--stop` and `--restart` write. That is what works the same
everywhere. Children get no console on Windows, and sit in a job
object that ends them if the supervisor itself is killed. Elsewhere
they get a session of their own. Nothing a terminal does reaches them.

The timed passes are not the supervisor's. `maintain` and `backup` run
on the door's own clock, `schedule:`, as the jobs their endpoints
start, visible on the Jobs page. `door.clock_seconds` says how often
the clock looks, 30 by default. The jobs table is the memory: a door
restarted at noon does not run the night again, one that was down at
the hour catches up once, and a pass still running is left alone. The
worker's nightly backlog pass (3l¾) is its own: `nightly:` under
`run.worker`, or `prax work --watch --nightly 03:00` by hand. Give the
worker's pass a head start on the maintenance.

`prax up --install` writes the login entry. On Windows it is a Task
Scheduler task, `\prax\prax up`, run by `pythonw.exe`, which never has
a console. A console program started by Task Scheduler gets a window
for a moment, Windows 11 hands a windowed console to Windows Terminal,
and closing that window is how three services once ended together with
`0xC000013A`. On Linux it is a systemd user unit
(`~/.config/systemd/user/prax.service`, `Restart=always`; `loginctl
enable-linger $USER` keeps it running without a session). On macOS it
is a launchd agent (`~/Library/LaunchAgents/io.github.lodsb.prax.plist`,
`KeepAlive`). All of it is under your own account: nothing system-wide,
no password stored. The services run while you are logged on.

On a desktop the entry runs `prax up --tray` when the tray library is
installed (`pip install prax[tray]`: pystray and Pillow). The icon is
the mark in the tray, with a red dot when a role is down or nothing
runs. Its tooltip names each role's state. Its menu opens prax in the
browser, restarts or stops a role, starts a paused one, opens the logs
folder, and quits, which stops everything in order. `prax tray` alone puts the
icon beside a supervisor already running, or offers to start one; its
menu has "Stop prax" for everything and "Quit the tray" for the icon
alone. A Linux user unit has no display, so the icon is not part of it
there; `prax tray` from a session does the same. The tray is a client
of the supervisor like `prax up --status`: it reads the status file and
writes the command queue, nothing more. Secrets never go into the
entry:

| | where it comes from |
|---|---|
| the token | `PRAX_TOKEN` in the environment (on Windows the *user* variable), or one line in `<data dir>/door.token`. Without one the door answers this machine only |
| the Anthropic key | `ANTHROPIC_API_KEY` in the environment. Where the login entry has no user environment (systemd, launchd), `KEY=value` lines in `<data dir>/up.env`, which every child gets |
| the card's power cap | `nvidia-smi -pl` needs an administrator: a task of your own |

Before 2026-09-16 two shell scripts did this per platform, five
services each. If they installed anything, remove it first, then run
`prax up --install`. Windows: `Get-ScheduledTask -TaskPath \prax\ |
Unregister-ScheduledTask`. Linux: `systemctl --user disable --now
prax-{door,worker,llama-server}.service prax-{nightly,backup}.timer`.
macOS: `launchctl bootout gui/$UID/io.github.lodsb.prax.<name>` for
each. Found on the way and worth knowing: Task Scheduler's "restart on
failure" is about a task it could not launch, not one that ended. A
task exiting 1 with three restarts a minute apart was never run again,
so the old "comes back after a crash" was never true on Windows. `prax
up` is where restarts live now, and they are tested.

## 5. MCP server in Claude Code

`.mcp.json` in the repo root registers the server. Claude Code runs the
command with the project root as the working directory, so the
interpreter path is relative:

    "command": "${PRAX_PYTHON:-.venv/Scripts/python.exe}"

On Linux or macOS set `PRAX_PYTHON=.venv/bin/python` in the shell that
launches Claude Code. Claude Code reads `.mcp.json` at startup only, so
restart it after editing the file.

The server is a proxy. Every tool is one HTTP call to the door
(`prax.client`). The process imports no store module and opens no
database (CLAUDE.md invariants 4 and 5). So the door has to be running,
here or on the board. `PRAX_DOOR` names it (default
`http://127.0.0.1:8000`), and `PRAX_TOKEN` is sent when the door asks
for one; `.mcp.json` passes both through from the shell that launches
Claude Code. A tool called while the door is down answers `{"error":
"the door is not reachable ..."}` instead of failing. The tools are
`search`, `get`, `get_chunk`, `context`, `documents`, `references`,
`cited_but_missing`, `traverse`, `connect`, `changes`, `why`, `link`,
`ask`, `maths`, `domains`, `set_domains`, `set_title`, `promote`,
`request_reading`, `get_page`, `write_page`, `append_page`,
`update_section`, `move_page`, `rename_page`, `ingest`, `capture_url`, `capture_urls`,
`sync_project` (a working copy's tracked notes), `where` (where a
file lies on the shares a crawl recorded, and its other copies; for the
administrator's token), `ingest_file` (a file on
the machine running Claude Code, uploaded to the door), `status` (where
documents are on their way to being read: queued with its place,
processing, waiting for a reading and whether its server is up, nothing
found, failed with the error; and whether a worker is about) and
`health` (the door's address as the server uses it, reachable or not,
the token accepted or refused). When the tools fail, `health` says
which of the three it is. Two tools answer with a picture the client's
model sees (MCP image content) rather than text: `figure(doc_id, ref)`,
the image a figure line `![caption](figure:<ref>)` of `get` stands for,
and `page_image(doc_id, page, width=1000)`, a page of the original PDF
drawn (`GET /doc/{id}/page/{n}`, at most 1600 pixels wide, about a
page of tokens at 1000). That is how a client reads a scan whose text
is OCR, or a table or formula the text garbled. The door draws the page
with pymupdf; a door without it answers 501. A named token may call
both, and a document it may not see has neither (the wall). What the agent
writes is stamped `agent`: edges' producer, pages' author, domain sets,
promotions. `get` and `search` ask the door for the brief form
(`brief=true`). A document's `meta` comes without the histories of how
it was read. A hit comes without its ranks.

The server is started once per Claude Code session and keeps the code it
started with. After a change to `prax.mcp_server`, run `/mcp` and
reconnect `prax`, or start a new session. A change to the door needs
only the door restarted. On 2026-09-28 a session's searches lacked the
region line, which the door had been returning for hours.

For every other project, the plugin (`clients/claude-plugin/`,
`docs/claude-workflow.md`) registers the server at user scope. It adds
the skill that says when to use it, the commands `/prax:scope`,
`/prax:research`, `/prax:remember`, `/prax:sync` and `/prax:archive`,
and a session-end hook that syncs a project's docs and, when asked, its
sessions and memory files:

    export PRAX_PYTHON=/path/to/prax/.venv/bin/python
    claude plugin marketplace add lodsb/prax
    claude plugin install prax@prax

On a machine other than the door's (a notebook), the plugin needs prax
installed in a Python of its own, `PRAX_DOOR` naming the door's host
and the token. The walkthrough, with what `CONNECTION_CLOSED` means and
how to find its cause, is in `clients/claude-plugin/README.md`, "On
another machine".

## 6. Deployment on the board (*the code is ready; the move is not made*)

The board holds the store and runs the door. The machine with the GPU
does the model work through it (howto 3l). Nothing else has to move.
`deploy/` holds the pieces: an install script, the systemd unit, the
board's `prax.yaml`. Its README is the step-by-step; this section is
the reasoning. The desktop's side is `run:` and `prax up` (4b).

**On the board.** Copy the data directory over (section 7), then:

    pip install "prax[serve]"        # the core plus vectors; no parsers, no models
    export PRAX_DATA_DIR=/srv/prax   # the SSD, never the SD card
    export PRAX_TOKEN=$(python -c "import secrets; print(secrets.token_urlsafe(32))")
    prax serve --host <its address on your private network> --port 8000

Run that as a systemd unit with those two variables in its
environment. The board runs one process, so systemd keeps `prax serve`
itself alive; `prax up` is for a host with more than one. In the
board's `prax.yaml`:

    vectors:
      dtype: i8        # half the file, recall 0.93: the memory a board has
    steps:             # nothing local answers here
      ask: {model: none}
      titles: {model: none}
      extract: {model: none}
    schedule:          # the door's own clock: maintenance nightly, a backup when there is a disk
      maintain: "03:30"

An index written as `f16` stays `f16`. The setting takes effect when
the vectors are written. Either re-embed into a fresh file (remove the
old `vectors-*.usearch` with the door stopped, start it with the
setting, and let a worker embed), or copy the desktop's file and accept
its precision.

**On the machine with the models**, pointing at the board:

    prax --door http://<board>:8000 --token <the token> status
    prax work --watch --door http://<board>:8000 --token <the token>

Or, kept running: `run: {llama-server: {model: …}, worker: {door:
http://<board>:8000}}` in the desktop's `prax.yaml`, then `prax up
--install` (4b).

**In Claude Code**, set `PRAX_DOOR=http://<board>:8000` and
`PRAX_TOKEN` in the shell that launches it. The MCP server is a proxy
and needs nothing else (section 5).

**The browser extension** points at the same address, and the board's
`door.cors_origins` lists the extension's origin.

What is still to do on the board itself: put the service file in
place, measure the door's memory there (invariant 7's gigabyte), and
decide whether the vector index is `i8` or a copy of the desktop's
`f16`.

## 7. Backup and moving the store

The store is three things: one SQLite file, a few index files, and one
directory of content-addressed files. `prax backup` copies them:

    prax backup D:/prax-backup       # a directory on the door's machine
    prax backup                      # paths.backup in prax.yaml [PRAX_BACKUP]
    prax backup I:/prax-db --no-archive   # the database, indexes and config only

The door does the copying (`POST /backup`, a job you can watch in `prax
jobs` and the Jobs view). The database goes through SQLite's online
backup: one consistent snapshot, the WAL folded in, writers not
blocked. Then come the `vectors-*.usearch` files and `prax.yaml`, then
every archive file the copy does not have yet. Archive files are
immutable and named by their hash, so the second run costs what the
day added, and an interrupted copy is resumed by the next one. A
`backup.json` manifest records what was copied and when.

The copy is a store. `PRAX_DATA_DIR` pointed at it opens it, on this
machine or another. The delta vector index is copied as it stands, so
a vector written between the snapshot and the file copy may be missing
there. `prax heal` finds those (`chunks-without-vectors`), and a worker
re-embeds them. Model files are not copied; `prax models fetch` gets
them again.

`--no-archive` copies what cannot be rebuilt (the database, the
indexes, the config, a few gigabytes) and leaves the originals out.
Use it for a disk too small for them. The manifest says so, and a full
run to the same directory later adds the archive. The originals of a
Zotero library are also in Zotero. Captured pages and uploads are not
anywhere else, so the full copy is the real backup once there is a
disk for it.

A nightly copy is `backup:` under `schedule:` in `prax.yaml`. The
door's own clock runs it as a job (4b). Litestream replication is on
the later list.

## 8. Adding a source

Most sources are a client of the door (`sources.md` 6): what a service
or an app exported, sent through `POST /ingest` or `POST /ingest/url`.

    prax import github octocat --domain workshop        # someone's stars
    PRAX_GITHUB_TOKEN=… prax import github              # your own, 5,000 requests an hour
    prax import chat "Telegram Desktop/result.json" --links
    prax import chat signal/*.json                      # sigtop export-messages -f json
    prax import links bookmarks.html pocket.csv medium-export.zip
    prax import links reading.txt --dry-run             # what would be added
    prax import project ~/work/synth --domain workshop   # a project's docs, keyed by path
    prax import claude ~/work/synth --since 2026-09-01   # its Claude Code sessions, words only

Every run skips what the library already holds, by key or by URL.
`--refresh` re-reads what changed at the source. A new source of this
kind is a reader in `prax.importers` that yields `feed.Item`s, each a
text of its own with a key and a version, or a link, plus a line in
`clients/cli/prax_cli/importing.py`. `feed.run` does the rest.

A source that must open something on the door's host (the Zotero
importer, the backfill) is a client of `prax.store` instead:

1. Obtain the original bytes and whatever metadata the source has.
2. `register(...)`: archive the bytes, insert the row. Dedupe is
   automatic by hash.
3. If text is already available, call `index_text(...)`. Otherwise
   leave `parsed_at` NULL and let the parse queue pick it up.
4. Seed graph edges from metadata with `link(...)`,
   `confidence="EXTRACTED"` and `source_doc` set.
