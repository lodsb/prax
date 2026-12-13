# What a document's `meta` holds

`documents.meta` is a JSON object, open on purpose: a new source adds
keys there before it earns a column (CLAUDE.md, Conventions). This is
the catalogue of its top-level keys. `store.DocumentMeta` declares the
same keys with the shape of each value, and `tests/test_meta_keys.py`
holds the two lists equal.

A key the code writes and the declaration does not name fails the test
that wrote it: the root `conftest.py` sets `store.checks.strict_meta`,
and `store.check_meta` refuses it at the three places a meta is written
(`register`, `set_meta`, `_put_meta`), and in the `json_set` calls a
test scans. On a host the key is kept and logged once
(`meta key 'x' is undeclared`). A nested object's own keys are its
writer's; the comment names who that is.

`store.get_meta` returns a `DocumentMeta`, so mypy checks a reader's
literal keys and the type of what it reads. The writers (`set_meta`,
`_put_meta`, `register`) take `store.MetaLike`, the declared shape or a
plain dict. A key read through a variable is a `Final` or a `Literal`.
A row read in SQL is decoded with `store.meta_of`.

A change to a document's meta is `store.update_meta(con, doc_id, change,
keys=...)`: it reads the meta, hands it to `change` (which changes it in
place or returns the meta to keep), sets `keys` over it, and writes it
back under the one write lock, refreshing the document field when it
changed. `change` must not call the store. A `get_meta` followed by a
`set_meta` is two transactions, and a write that lands between them is
lost; `set_meta` is for an importer that replaces the whole object.
Inside the store a write function changes meta with `_put_meta`, which
also sets the columns that change with it (`sensitivity`, `title`).

A step that read a document and kept nothing marks it with
`store.step_tried(con, doc_id, step, run, why)`: `meta.<step>_tried`,
`{run, why, at}`, for the steps in `store.TRIED_STEPS` (genres,
published, summary, titles). The step's own result and a new text
(`index_text`) clear the mark.

Which documents a step reads again is said once, in `store.STAMPS`: a
step's record (`photo`, `transcript`, `faces`, `place`, `world_dates`, `sections`,
`quality`, `markup`, `private`, or its `_tried` mark) and whether it
carries the hash of the text it read (a new text is read again), the
version of its reading (an older one is read again), or both. Three more
shapes: a string version read again when it is any other (`exact`: the
private rules' stamp), the original's hash rather than the text's
(`on_original`: the markup pass), and a mark that the text was read
(`read_mark`). Extraction is the one step outside it: its version is the
composed version of each document's domain subset, which its query
computes (`select_for_extraction`). Every due query and count of the
waiting is built from it (`_due`, and `_of_this_text` for "read from the
text it holds now"); `tests/test_step_stamps.py` fails on such a test
written by hand. A new step names its record there.

To add a key: declare it in `store.DocumentMeta` with its shape and
writer, and add its row here.


## Where it came from: the importer or capture, at register

| key | shape | what, and who writes it |
|---|---|---|
| `source` | `str` | zotero, capture, drop, feed, github, project, claude, citations, reference (a file prax does not hold, AQ)… |
| `origin` | `dict[str, Any]` | a drop folder's host and path |
| `capture` | `dict[str, Any]` | the extension's at, session, by, note, mode |
| `requested_url` | `str` | the URL asked for, where the capture landed elsewhere |
| `previous_capture` | `int` | the document this capture of the same URL follows |
| `recaptured` | `list[dict[str, Any]]` | later captures folded into this one |
| `parser` | `str` | the parser a document names for itself (video) |
| `video` | `dict[str, Any]` | the player: provider, id, url, chapters, captions… |
| `polished` | `bool` | an automatic transcript punctuated (the polish reading) |
| `zotero` | `dict[str, Any]` | the Zotero item and attachment, importers.zotero |
| `fields` | `dict[str, Any]` | Zotero's item fields, as Zotero names them |
| `creators` | `list[dict[str, Any]]` | Zotero's creators |
| `collections` | `list[str]` | Zotero's collection paths |
| `date` | `str \| None` | the record's date as written (Zotero) |
| `abstract` | `str \| None` | the record's abstract |
| `doi` | `str \| None` | a printed or recorded DOI (Zotero, a capture's paper) |
| `arxiv` | `str` | an arXiv id |
| `paper` | `dict[str, Any]` | the extension's paper: journal, date, pdf_url |
| `project` | `dict[str, Any]` | a project's sync: key, name, path, version; a journal entry's or a register question's `entry` (its key); a question's `question` (`state`, `since`, `asked`, `section`); an entry's earlier text `was` (its key) and `later` (the next text's id) |
| `tags` | `list[str]` | a capture's, an importer's, a person's |
| `citations` | `dict[str, Any]` | importers.citations: OpenAlex's record |

## An importer's own block, under its source's name (importers.feed)

| key | shape | what, and who writes it |
|---|---|---|
| `github` | `dict[str, Any]` | importers.github: the repository |
| `claude` | `dict[str, Any]` | importers.claude: a Claude project's document |
| `chat` | `dict[str, Any]` | importers.chats: a conversation |
| `links` | `dict[str, Any]` | importers.links: a link list's entry |

## The text: parsers.queue, store.index_text

| key | shape | what, and who writes it |
|---|---|---|
| `text_source` | `str \| None` | the parser and its version that wrote the text |
| `parse_history` | `list[dict[str, Any]]` | earlier parses (bounded) |
| `pages` | `int` | the original's page count, at parse |
| `ocr` | `dict[str, Any]` | an OCR reading's pages and progress |
| `reading` | `dict[str, Any]` | the last reading that finished (readings queue) |
| `lang` | `str` | ISO 639-1, prax.text.language |
| `quality` | `dict[str, Any]` | what the checks of the text found (parsers.quality) |
| `profile` | `dict[str, Any]` | a PDF original's profile for the checks, with the original's hash and `pdf.PROFILE_VERSION`, so a new version of the checks reads no original (`quality.assess`) |
| `markup` | `dict[str, Any]` | the schema.org pass: hash, facts, type, genre |
| `pieces` | `dict[str, Any]` | the titles pass (`prax.packs.music.pieces`): v, text, read, titles, and figures (the refs of the read figures under each work's name) |
| `references` | `dict[str, Any]` | the references pass: entries, links |
| `private` | `dict[str, Any]` | the rules' cues for "personal?" (stage V) |
| `sensitivity` | `dict[str, Any]` | a person's or a rule's decision: state, by, at; a group's decision adds run and before, the column and meta its undo puts back (`store.set_sensitivity`) |
| `photo` | `dict[str, Any]` | v, by, at, camera, lens, gps, size, thumb, preview |
| `transcript` | `dict[str, Any]` | v, by, at, duration, speech_s, sung_s, music_s, segments, doubtful, error: a recording's reading (the transcribe step) |
| `taken` | `dict[str, Any]` | when it was taken: date, precision, by |
| `place` | `dict[str, Any]` | v, by, at, name, region, country, cc, km, id; or none |
| `faces` | `dict[str, Any]` | v, by, at, n, from, width, height |

## What it is: the domains, the genres (stage Z)

| key | shape | what, and who writes it |
|---|---|---|
| `domains` | `list[str]` | the modules it is read against (invariant 9) |
| `domains_by` | `str` | a person, a rule, the labeller |
| `genres` | `list[dict[str, Any]]` | labels with p (ontology/genres.yaml) |
| `subjects` | `list[dict[str, Any]]` | labels with p (ontology/subjects.yaml) |
| `genres_at` | `str` | when they were given |
| `genres_by` | `str` | human, claude, the labeller |
| `genres_run` | `str` | the labeller's or the step's batch |
| `genres_model` | `dict[str, Any]` | a model's labels a person's save replaced |
| `genres_note` | `str` | a person's note on the genre tab |
| `genres_skip` | `str` | a person skipped it on the genre tab |
| `genres_tried` | `dict[str, Any]` | the genres step could not |

## What the model steps wrote

| key | shape | what, and who writes it |
|---|---|---|
| `title_source` | `str` | what gave the title: the record, the titles step, a person |
| `title_run` | `str \| None` | the titles step's batch |
| `title_confidence` | `str \| None` | the titles step's own |
| `title_history` | `list[dict[str, Any]]` | the titles it replaced |
| `titles_tried` | `dict[str, Any]` | the titles step found none better |
| `summary` | `str` | the summary the document field indexes |
| `summaries` | `dict[str, str]` | every summary there is, by language |
| `summary_lang` | `str` | the language ``summary`` is in |
| `summary_source` | `str` | what wrote it: an extraction, the summaries step |
| `summary_run` | `str \| None` | that step's batch |
| `summary_tried` | `dict[str, Any]` | the summaries step could not |
| `sections` | `dict[str, Any]` | a long document's chapter summaries |
| `published` | `dict[str, Any]` | date, precision, by, words, confidence |
| `published_tried` | `dict[str, Any]` | the dates step found no date |
| `licence` | `dict[str, Any]` | under what licence it is offered: id (SPDX), by (`store.LICENCE_BY`), url, words, at, run |
| `licence_read` | `dict[str, Any]` | the `licences` pass read this text for a licence line: text_hash, v |
| `arxiv_record` | `dict[str, Any]` | arXiv's OAI record was read for its licence (`prax import citations --source arxiv`): at, found, licence |
| `extraction` | `dict[str, Any]` | the last reading of the graph, its stamp |
| `extraction_history` | `list[dict[str, Any]]` | earlier readings' stamps |
| `extraction_stale` | `dict[str, Any]` | the text read is replaced, or asked again |
| `extraction_error` | `dict[str, Any]` | the last reading failed: who, under what |
| `promote` | `dict[str, Any]` | flagged for the expensive pass |
| `parts` | `dict[str, Any]` | read in full (`prax.graph.parts`): asked, plan (ranges, text_hash, version), done, failed, counts |
| `world_dates` | `dict[str, Any]` | the worlddates step's stamp |

## Its life: retired, superseded, stale

| key | shape | what, and who writes it |
|---|---|---|
| `retired` | `dict[str, Any]` | at, reason, of, by, run |
| `status` | `dict[str, Any]` | a project note's own status line |

## A page (pages are documents too)

| key | shape | what, and who writes it |
|---|---|---|
| `page` | `dict[str, Any]` | slug, kind, revision, author; `parent` (a page's document id) and `parent_by` (`store.set_page_parent`); `split`, a list of the splits the page was the index of, each `{revision, from (the text hash split), level, by, at, children}` (`store.split_page`) |
| `asks` | `dict[str, Any]` | a page's ask blocks by id |
| `briefing` | `dict[str, Any]` | a briefing page's window and documents |
| `question` | `dict[str, Any]` | a question page's question |

## What a writer of meta takes: the declared shape, or a plain dict a

| key | shape | what, and who writes it |
|---|---|---|

## Caller built (an importer's, a test's)

| key | shape | what, and who writes it |
|---|---|---|
