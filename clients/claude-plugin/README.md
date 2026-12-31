# prax for Claude Code

The library in every session. The plugin registers the `prax` MCP
server (the door's tools: search, read, ask, the graph, pages,
captures), adds a skill that says *when* an agent should reach for the
library and how to cite and write back, four commands, and a
session-end hook that keeps a project's documentation in the library.

## Install

The door must be running somewhere (`prax serve`, on this machine or on
the board) and a Python with prax installed must be reachable:

    export PRAX_PYTHON=/path/to/prax/.venv/bin/python   # Windows: I:\proj\prax\.venv\Scripts\python.exe
    export PRAX_DOOR=http://127.0.0.1:8000               # or the board
    export PRAX_TOKEN=…                                  # when the door asks for one

Set those in the environment Claude Code starts from (the user
environment on Windows, the shell profile elsewhere). Then:

    claude plugin marketplace add lodsb/prax
    claude plugin install prax@prax

From a checkout instead of GitHub (a private fork, or before a push),
the marketplace is the repository's path:

    claude plugin marketplace add /path/to/prax        # Windows: I:\proj\prax
    claude plugin install prax@prax

Restart Claude Code: plugins, MCP servers and their tools are read at
startup only, so a fresh install or an update (`claude plugin update
prax`) shows up in the next session, not the current one. Then
`/prax:scope` in any project says what the library holds for it;
`claude plugin uninstall prax` takes it out again.

## On another machine: a walkthrough

Say the door (prax's server, `prax serve`) runs on your desktop and you
want the library in Claude Code on a notebook. The notebook needs three
things: prax installed in a Python of its own, the desktop's address,
and the token. It does not
need the store, the models or a GPU; the plugin's server only passes
each tool call on to the door.

**1. Install prax on the notebook.** The base install has no models and
no OCR, so it is small:

    git clone https://github.com/lodsb/prax ~/prax
    cd ~/prax
    python3 -m venv .venv
    .venv/bin/pip install -e .
    .venv/bin/python -c "import prax.mcp_server; print('ok')"

On Windows the last two lines use `.venv\Scripts\pip` and
`.venv\Scripts\python`. If pip fails to build a package on the newest
Python (3.14 at the time of writing), make the venv with an older one:
`brew install python@3.12`, then `python3.12 -m venv .venv`.

**2. Tell Claude Code where prax and the door are.** On macOS or Linux,
in `~/.zshrc` or your shell's profile:

    export PRAX_PYTHON=~/prax/.venv/bin/python
    export PRAX_DOOR=http://<the desktop's name or address>:8000
    export PRAX_TOKEN=<the desktop's token, or one from `prax token add`>

On Windows, set the same three as user environment variables. Then
start Claude Code from a new terminal. An app started from the Dock or
the Start menu may not see a shell profile, and plugins are read at
startup only.

**3. Check the door answers from the notebook:**

    curl http://<the desktop>:8000/health

If this times out, the desktop is not listening on the network or its
firewall blocks the port: see "From another machine on the private
network" in `docs/howto.md`. If it answers 401, the token is wrong.

**4. Install the plugin** as under "Install" above, and run
`/prax:scope` in a project to see it work.

**When it fails.** Claude Code says `Failed to reconnect to
plugin:prax:prax: CONNECTION_CLOSED` when the server stopped as soon as
it started. Run what the plugin runs, by hand:

    "$PRAX_PYTHON" -m prax.mcp_server

- `No module named 'prax'`: that Python has no prax. `PRAX_PYTHON` is
  unset, so the plugin used plain `python`, or it names another
  interpreter. Do step 1, then set `PRAX_PYTHON` to that venv's python.
- It waits silently: the server is fine (stop it with Ctrl-C). Then
  Claude Code did not see your variables: start it again from a
  terminal that has them, and reconnect with `/mcp`.
- The session-end sync never runs: the hook starts `scripts/sync.sh`,
  which takes `PRAX_PYTHON`, then `py -3`, `python3` and `python`, and
  never the Microsoft Store's stub under `WindowsApps`; it says on
  stderr when it finds none. Before 0.1.1 the hook ran a bare `python`,
  on Windows often that stub, and nothing said so. An installed copy
  keeps its version's files: `/plugin update prax`, then a new session.

Once it connects, the `health` tool says the rest: the address it uses,
whether the door answers, whether your token is accepted, and whether a
worker is about. A capture with no text yet is `status`'s question.

A tool that answers `the door is not reachable` means the server runs
but the desktop does not answer: step 3.

The notebook's copy of prax may be older than the desktop's. That is
fine for the tools, since the door answers them; pull it now and then.

## What it adds

| | |
|---|---|
| MCP server `prax` | `search`, `get`, `get_chunk`, `context`, `documents`, `traverse`, `link`, `ask`, `get_page`, `write_page`, `append_page`, `ingest`, `ingest_file`, `capture_url`, `promote`, `domains`, `set_domains`, `status`, `health`, `maths`, `sync_project`, `update_section`, `move_page`, `rename_page`, `capture_urls`, `set_title`, `references`, `cited_but_missing`, `request_reading`, `why`, `changes`, `connect` |
| skill `prax` | when to reach for the library (a question about what you read or decided, a design decision in a domain it holds, "did I…", "save this"), how to read it (search, read the passage, cite `doc:<id>`), how to write back (pages, edges, captures) |
| `/prax:scope [name]` | the project's page, its documents in the library, what else bears on it — at the start |
| `/prax:research <question>` | search, read, answer with citations; offers to keep the answer as a page |
| `/prax:remember [what]` | this session's decisions and findings appended to the project's page, with edges for the facts |
| `/prax:sync [--apply] [--auto]` | the project's git-tracked `.md`/`.rst`/`.txt`/`.adoc` files into the library, keyed by remote and path: the plan first, then the sync |
| `/prax:archive [--since DATE] [--dry-run]` | the raw record: the project's Claude Code sessions (what was said, not what was run) and the agent's memory files |
| hook `SessionEnd` | runs the sync for a project whose manifest in prax says `auto_sync` (or that has an older `.prax-project` file), and the archive when that file asks for it; refreshes `.prax/graph.jsonl` where the project keeps one (docs/graph-files.md); silent otherwise |

## Opting a project in

A project's settings live in prax, not in the repository: the first
sync names the project and its ontology modules, and later ones reuse
them.

    prax sync                                   # the plan for this folder
    prax sync --apply --name synth-firmware --domain workshop --domain studio
    prax sync --apply --auto                    # and on every session's end

The MCP tool `sync_project` does the same (`dry_run`, `name`, `domains`,
`include`, `exclude`, `auto_sync`), so an agent needs no virtual
environment or shell call out of its sandbox. Only files git tracks
count, and build and vendored folders never do. A subdirectory of a
repository is a project of its own, and documents are keyed by the
remote and the path, so a checkout elsewhere finds the same ones.

An older `.prax-project` file in the project root still works: it names
the project, its modules and what to include, and opts the project into
the session-end sync by being there. A committed one does that for every
colleague too, which is why the manifest in prax replaced it.

## What was decided, and what was said

`/prax:remember` keeps what a session decided, distilled by the agent
onto the project's page. `/prax:archive` keeps what was said: each
Claude Code session as one document — the person's turns and the
assistant's prose, with tool calls, results, thinking, sub-agent side
chains and injected notifications left out — titled by the session's
own title, keyed by session id, refreshed while it grows; and the
memory files Claude Code keeps for the project, as `<name>-memory`.
Later, "what did we decide" is a read of the page and "what did we say
about the filter's tuning" is a search over the sessions.

Transcripts can carry what was pasted into them, so archiving is a
separate opt-in:

    archive: [transcripts, memory]

in `.prax-project` makes the session-end hook do it; without that line
`/prax:archive` asks before sending, and `--dry-run` only lists the
sessions.

The project's page in the library is `project-<name>`. Page slugs are
slugified — lower case, letters and digits, hyphens for the rest — so
`project/synth-firmware` and `Project Synth Firmware` both become
`project-synth-firmware`; `/prax:remember` appends to that page and
`context(slug="project-synth-firmware")` reads it.

## Notes

- Everything the agent writes is stamped `agent` (edges' producer,
  pages' author), so a session's work can be found and retired as a
  unit.
- When Claude Code is opened in the prax repository itself, the repo's
  own `.mcp.json` registers a second `prax` server with the same tools;
  disable one of them there (`/mcp`), or the agent sees each tool twice.
- The hook runs `python`; when that interpreter has no prax, `PRAX_PYTHON`
  must name one that does, or the hook says so on stderr and does
  nothing. A door that is down is a warning, never a failed session.
- The plugin packages the client side only. The door, the store and the
  models are prax's own business (`docs/howto.md`).
