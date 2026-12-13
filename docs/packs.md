# Packs

A pack is one domain of knowledge, in one package: what the domain's
things are, and what prax needs to read, keep and use them. Every domain
is a pack (the user, 2026-10-01). Some bring only knowledge: society,
kitchen, studio. Others bring code as well: maths, music.

Packs live in this repository, under `src/prax/packs/` (the user,
2026-09-30). This document is the contract. Step 1 of "The order of the
work" is built (2026-10-01): the registries, and the eight modules in
five packs. Step 2 is built too: `maths`, the sixth pack, is capability
only (a surfer tool, the `equations` step, chunk marks) and brings no
module yet.

## Two halves

A pack has a knowledge half and a capability half, and two owners turn
them on:

| half | what it holds | turned on by |
|---|---|---|
| knowledge | the ontology module(s), its cases of "the same thing", its typing cues, the domain rules it suggests, its eval questions | the library |
| capability | readers, chunk kinds, worker steps, tools for `ask` and the surfer, models, the `pyproject` extra | the host, `packs:` in `prax.yaml` |

The knowledge is the library's because every host must compose the same
ontology. The version string is stamped on every edge (invariant 9). A
door and a worker that composed different ones would stamp different
versions for one document. The capability is the host's because the
board and the desktop run different things.

## Why

A domain's parts are spread today over files and lists the core edits
by hand:

| part | where it is now |
|---|---|
| its things and relations | `ontology/<module>.yaml` |
| what "the same thing" means for its types | the `modules:` section of `ontology/sameness.yaml` |
| the words that type its entities | `by_type` in `ontology/lexicon.yaml` (stays in the core, below) |
| the rules that send documents to it | `domains:` in `prax.yaml` |
| a reader of a file type | `prax.parsers.REGISTRY` |
| a reading asked for later | `store.READINGS`, `steps.READING_STEPS` |
| a kind of chunk | `prax.text.chunking.KINDS`, `store.ASIDE_KINDS` |
| a worker step | `steps.STEPS`, `steps.WATCHED_STEPS`, `steps._HOMES` |
| a tool of the surfer | `prax.answering.surf.DO` and its grammar line |
| dependencies | an extra in `pyproject.toml` |
| models | `models:` and `steps:` in `prax.yaml` |

Maths needs most of these rows: a module, a reading, the `formula`
kind's data, a step, a tool and SymPy. It would touch eight places, and
nothing would say they belong together. A pack is the place that says
so, and the lists become registries that read it.

## What stays in the core

Only what every domain stands on:

- the machinery: the ontology loader, the rule engine
  (`store.assign_domains`), the sameness and lexicon mechanisms, the
  registries;
- `core.yaml`: person, organization, document, place, event, work,
  concept, tool, and the relations every document shares;
- `genres.yaml` and `subjects.yaml`: what any document is and what it is
  about. A rule reads them to send a document to a pack, so they belong
  to none;
- all of `lexicon.yaml`, a pack's typing cues included. `by_type` is
  ordered and the first cue that matches wins, and research's types sit
  between the core's (venue, tool, method, dataset, concept). Split by
  pack, the order would change: measured on 2026-10-01, 361 of 201,055
  names in the store would be typed differently, mostly "tool" becoming
  "method". A pack's cues move into it when the cues no longer depend on
  their order;
- the rules this library applies, in `prax.yaml`. A pack suggests rules,
  and a person takes them after a dry run (`POST /domains/dry-run`).

## The layout

```
src/prax/packs/
  __init__.py          # PACKS: the manifests, and nothing else
  society/             # knowledge only
    __init__.py        # MANIFEST
    society.yaml       # the ontology module
    sameness.yaml      # its cases of "the same thing"
    lexicon.yaml       # its words that say what a name is (sections)
    rules.yaml         # the domain rules it suggests
  maths/               # capability only, so far
    __init__.py        # MANIFEST, the tool's grammar and help
    tool.py            # the surfer's tool: the request sent to the runtime
    runtime.py         # the calculator, run under the interpreter maths.python names
    formulas.py        # the equations step's door and worker halves, the nearby note
    check.py           # the check run on a tool answer
    tests/             # its tests, beside it
```

A pack's `__init__.py` holds `MANIFEST` and imports nothing. The thin
client reads step names as cheaply as the door does (the rule of
`prax.steps`), so a pack's names must be readable without its
dependencies. The code a manifest names is imported when a step, reader
or tool is first used, as `steps._HOMES` does for the core steps.

## The manifest

A manifest with every field, as an example (the maths pack's own sets
fewer):

```python
MANIFEST = Pack(
    name="maths",
    # knowledge: always composed
    ontology=("maths.yaml",),
    sameness="sameness.yaml",
    # sections of the lexicon the core file has not: research's `venues`
    # (how a venue name says its series and edition), craft's
    # `ingredients` (per language, what of a line is not the ingredient);
    # read as `ontology.lexicon().section(name)`, a section in two files
    # refused (the quality review of 2026-10-05)
    lexicon="lexicon.yaml",
    rules="rules.yaml",
    # capability: on a host that names the pack
    extractors=("prax.packs.maths.parse:EXTRACTORS",),
    readings={"sympy": "formulas"},  # reading -> the step whose model it runs
    kinds=(),  # new chunk kinds; maths adds data to `formula`
    aside=(),  # kinds kept out of vectors and search
    steps={"sympy": "prax.packs.maths.parse"},
    # maintenance passes of its own: run after the core's by `prax maintain`
    # on a host that names the pack (the music pack's melodies and pieces)
    passes={},
    watched=(),  # steps a worker runs unasked
    tools={"maths": "prax.packs.maths.tool:surf_maths"},
    tool_help={"maths": "maths: {...}   check ..."},  # the prompt's lines
    tool_grammar={"maths": "maths ::= ..."},  # GBNF its step is written to
    answer_check="prax.packs.maths.check:check_answer",  # run on a tool answer
    answer_prompt="...",  # the words about the tools' results
    # what it keeps on a chunk's data: the kind of chunk, the key of data
    # each mark is made of, and the note a nearby equation gets
    chunk_marks={
        "check": ChunkMark(
            "formula", "latex", note="prax.packs.maths.formulas:nearby_note"
        )
    },
    extra=None,  # the pyproject extra it needs, if any
    settings="maths",  # its section in prax.yaml
)
```

`Pack` is a frozen dataclass in `prax.packs.base`. Every field but `name` is
optional. The strings are import paths or files beside the manifest,
resolved on first use.

A pack whose dependencies cannot live in prax's environment runs them in
an environment of its own, as marker does. The maths pack's SymPy needs
ANTLR 4.11, and OCR pins 4.9, so its calculator is a subprocess of the
interpreter `maths.python` names, and its `extra` is none. The real
manifest is `src/prax/packs/maths/__init__.py`.

A pack marks chunks through one generic pair of the store, named by the
mark's key alone: the manifest's `ChunkMark` (`prax.packs.base`) says
which kind of chunk the mark is kept on and which `data.<field>` it is
made of, and the store reads both from there (`packs.chunk_mark`). Its
step asks `store.chunks_to_mark(key=, version=)` for the chunks of that
kind whose `data.<key>` is missing or of another version, and posts its
marks to `store.set_chunk_marks(key=)`. Each mark may carry the `sha` of
the `data.<field>` it was made of; a chunk whose field changed since is
skipped. Both refuse a key no pack declares in `chunk_marks`, so a pack
cannot write over the core's own keys. `chunks_to_mark(words=)` hands out
only the chunks whose text matches one of those phrases, through the
full-text index. A re-read or a rechunk keeps a mark that carries its
`sha`. It puts the mark on the new chunk of the same kind whose
`data.<field>` (the `ChunkMark`'s) still holds the value the `sha` was made
of (`_carry_marks` in `store.documents.text`). An equal value under
another key carries nothing. `store.equations_near` returns the declared
marks of each equation, and the answer's bundle prints what the pack's
note function makes of them. The users:
- the maths pack's `equations` step: `data.check` of a formula, made of
  `data.latex`;
- the music pack's `notation` step: `data.notation` of a figure, made of
  `data.ref`, for the figures whose text matches the lexicon's
  `notation_words`.

A pack's tests live beside it, in `src/prax/packs/<pack>/tests/`. Bare
`pytest` collects them, the shared fixtures reach them from the
repository's root `conftest.py`, and mypy leaves them out as it does
`tests/`.

## What a host turns on

`prax.yaml` names the packs whose capability this host runs:

```yaml
packs: [maths]
maths:
  timeout_s: 5
```

`packs:` is a new section in `config.SECTIONS`. A pack named there adds
its own section name (`settings`) to the known ones, so a setting is
read as any other (`config.setting("maths.timeout_s", ...)`). A matching
`PRAX_*` variable overrides it for one run.

A pack's readers, readings, steps and tools exist on a host that names
it and on no other. The door on the board names none and serves the
chunks the desktop's worker wrote. A pack named in `packs:` whose extra
is not installed is a configuration error at start. The message names
the pack, its extra and the command that installs it.

## What the library turns on

Every pack's knowledge in the repository is composed, on every host.
Adding a pack's module is a version bump like any module's. The
documents with no domain set are read against every module, so they are
extracted again. Documents assigned to other modules are not. That was
the cost of `computing` and `society` too.

A library that leaves a domain out is not possible yet. It would need a
library setting kept in the database, not in `prax.yaml`, because both
hosts must agree. Leaving a pack out of a library that used it would be
a data migration, since its typed entities need a fallback type. It is
built when a library needs it.

## What a pack may not do

The invariants hold for a pack as for the core. Concretely:

- **No database.** A pack opens no SQLite file and brings no migration.
  Its step's door half calls `store` functions as a core step's does. A
  pack that needs to keep something keeps it in a chunk's `data` or in
  `documents.meta`. A new table is a migration of the core, argued in
  `docs/rationale.md`.
- **No new table for chunks** (rationale R13). A pack adds a kind and a
  locator shape, or data on an existing kind.
- **No code a model wrote.** A tool runs its own code in a subprocess
  with a timeout (`symbolic-maths.md`, "The pipeline", step 3). A model
  supplies arguments, never a program.
- **Nothing in the serving path past 1 GB** (invariant 7). A pack's
  models run in the worker. A pack that needs a model in the door, such
  as a text encoder for a second vector space, needs that decision
  first (below).
- **Its ontology module follows invariant 9:** unique names across
  modules, `naming:` on its types, a version bump for any growth.
- **Its rules are suggestions.** Nothing applies a pack's `rules.yaml`
  on its own.

`tests/test_invariants.py` gains two checks: no module under
`prax/packs/` opens a database (`sqlite3.connect`, `store.connect`), and
every manifest imports nothing.

## How the core finds them

Each hand-edited list becomes the core's entries plus the packs'. The
knowledge lists read every pack, the capability lists the packs this
host runs. The list stays where it is, so a caller does not move:

| registry | reads |
|---|---|
| `ontology.load_dir` | `ontology/core.yaml` and every pack's `ontology` |
| `ontology.sameness()` | the core's cases and every pack's `sameness` |
| `parsers.REGISTRY` | the core's extractors, then the packs' |
| `store.READINGS`, `steps.READING_STEPS` | the packs' `readings` |
| `chunking.KINDS`, `store.ASIDE_KINDS` | the packs' `kinds`, `aside` |
| `steps.STEPS`, `WATCHED_STEPS`, `_HOMES` | the packs' `steps`, `watched` |
| `surf.DO` and the grammar's action line | the packs' `tools` |
| `config.SECTIONS` | `packs`, and each pack's `settings` |

A pack's step name, reading name, kind or tool name may not repeat a
core one or another pack's. The registry refuses the duplicate at start.

## The existing modules

`research`, `studio`, `electronics`, `computing`, `craft`, `kitchen`,
`workshop` and `society` are in five packs (2026-10-01): `research`,
`craft` (with `kitchen` and `workshop`), `studio` (with `electronics`),
`computing` and `society`. Each holds its module files, its section of
the sameness cases, and the rules it suggests, taken from `prax.yaml`'s.
`PACKS` lists craft before studio, the order the cases stood in.

A move changes no module name or version, so no edge changed and nothing
is extracted again. A golden run checked it, with the hash seed fixed,
before and after. It compared:

- the whole composed ontology and its version string;
- the version of every subset of one or two domains (36);
- the sameness rule for every combination of up to three modules;
- the lexicon, the genres and the subjects.

All were identical.

Packs join only the repository's own `ontology/` folder. A directory a
host or a test names in `ontology.dir` is the whole ontology, as before,
so a test's own modules stay its own. `ontology.module_files()` says where
each composed module's file is (the graph export reads it), and
`POST /domains/dry-run` with `pack` tries the rules a pack suggests.

## The packs in view

**maths** (stage AD, `docs/symbolic-maths.md`), built. The surfer's
`maths` tool sends one JSON request to the calculator
(`prax.packs.maths.tool:surf_maths`), and the door serves it to the MCP
`maths` tool too (`prax.api.maths`). The watched `equations` step reads
every display formula once and writes `data.check` (`formulas.py`).
`check_answer` runs over a tool answer. An ontology module for
theorems, definitions and variables waits until the extraction measures
a need for one.

**music** (`docs/research-code-music-sound.md`). Its knowledge
(`src/prax/packs/music/`): `music.yaml`, the module sketched there,
grown by theory, jazz harmony and orchestration, and `sound.yaml`, kinds
of effect and synthesis, what is heard and why, and studio practice.
Both hold kinds, never products: a product is studio's `device`, which
`implements` a kind (research's relation). Both are `opt_in: true`: a
document is read against them only when its domain set names music or
sound (`Ontology.for_domains`), because a document with no set is read
against every other module, and these two would make that prompt
42,201 characters instead of 23,240 and every such reading due again.
Music 2 (2026-11-26, grown by the reading-in-full pilot's review queue)
holds people in music: a person `plays` an instrument, a work or
recording is `performed_by` a person or group, a person is `active_in` a
genre or tradition, and a player may be what the text names as an
example (`exemplifies`). Influence is core's `influenced_by`. A book read
against `[music]` alone has core, craft and music and no research, so
craft's `applies` is its one relation for what it teaches, and it takes
a concept since craft 2. The pack's `rules.yaml` suggests `[research, music]` and `[research,
sound]` for papers and `[studio, sound]` for the rest of music and
audio, placed before studio's. Readers for MIDI and MusicXML through music21, when the
library holds such files. A `score` kind located by part and bar. Tools
for key, chords and transposition.

**audio.** A `sound` reader (duration, Essentia's key, tempo and
loudness, tags) and a `sound` kind located by `time` and `time_end`, as
a video's chunks are. Its CLAP vectors are a second vector space: another
model, another dimension, and a text encoder in the door. That changes
invariant 1 and the fusion of search for every field, so it is decided
on its own before an audio pack asks for it.

## The order of the work

1. **The registries and the existing modules** (about two days).
   `prax.packs` gets `Pack` and `PACKS`, and the lists above read it.
   `packs:` joins the config, with the two invariant checks. The eight
   modules move into packs with their sameness cases, cues and rules.
   The tests and the unchanged version string prove nothing moved.
2. **The maths pack**, as stage AD plans it. Built: its tool, its
   step and its marks; its module waits.
3. **music**, after the library holds symbolic scores or the user sends
   them. **audio**, after the vector-space decision.
