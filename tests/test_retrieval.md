# test_retrieval.py

Tests for the search layer over collected data ([retrieval.py](../src/site_monitor/retrieval.py)) and its wiring:
- the DB agent's `search` and `read_document` tools;
- indexing after monitor runs;
- the `search` and `reindex` commands.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_retrieval.py                      # offline tests (about 1 second), fake embedding model
pytest tests/test_retrieval.py -m model             # the real local model (downloads ~67 MB into data/models/ the first time)
pytest tests/test_retrieval.py::[test_name]         # one test
```

**No API calls and no network,** except the one `model` test's first download.

**Offline tests use `FakeEmbedder`** (from `tests/conftest.py`). Words hash into buckets, and a few words share a "meaning" bucket (rust/memory/safe/systems/latency; dog/cat/pet), so tests can check matches that share no words. Tests marked `model` get the real fastembed model instead.

**Fake data:** three jobs:
- Backend Engineer (Rust, Postgres, Remote);
- Flight Software Engineer (C++);
- Marketing Manager.

## Tests

### The index
- `test_sync_indexes_items_notes_and_summaries_and_only_embeds_changes`:
  - **First sync:** a snapshot, a monitor note and a run summary make 4 entries, all embedded. The item's label is its title, and its text holds its fields.
  - **Second sync:** embeds nothing and writes nothing.
  - **After a new snapshot that changes one job:** only that job is embedded again (5 embeddings in total).
- `test_vanished_item_is_remembered_with_first_and_last_seen`. With only 1 snapshot kept, the Rust job disappears from the latest snapshot. It stays in the index with:
  - `present: false`;
  - `first_seen` taken from its earlier "added" change event (Nov 20);
  - `last_seen` from the last snapshot that showed it (Dec 1).

  A normal search doesn't return it; with `include_removed` it does. After `rebuild`, it's gone, because no kept snapshot shows it.
- `test_partial_run_does_not_mark_items_gone`: an item missing from a partial snapshot stays `present`.
- `test_deleted_monitor_and_superseded_note_leave_the_index`: deleting a monitor removes its items, and superseding a note removes that note (2 entries removed). The other note stays.
- `test_a_different_model_reembeds_everything_and_no_model_keeps_vectors`:
  - Switching the embedding model embeds every entry again.
  - When the model can't load, old vectors are kept, and a new item is added without one.
  - That vector is filled in once the model is back (1 embedded).

### Search
- `test_keyword_only_search_finds_exact_words`: with embeddings off, "Postgres" finds only the Backend Engineer (BM25 rank 1, no meaning rank), and "C++ jobs" finds the C++ job (`c++` is one token). The listing ID "SF-2046" ranks its own listing above "SF-2047" (hyphenated IDs are also one token).
- `test_changes_carry_the_item_label`: `list_changes` results include the item's label (`"item": "Backend Engineer"`) next to its key. Change events store only the key, and the live eval showed the model guessing which item a change meant.
- `test_hybrid_search_finds_related_text_without_shared_words`: "memory safe language" shares no word with any job. Keyword-only search finds nothing; hybrid finds the Rust job through meaning alone (similarity ≥ 0.55).
- `test_both_lists_beat_one`. Query "rust developer":
  - the Rust job is found by keyword and by meaning, and comes first;
  - "Developer Advocate" (keyword only) and "Allocator Engineer" (meaning only) follow, with lower scores.
- `test_filters`:
  - `kinds` limits to items or notes;
  - `monitor_id` limits to one monitor;
  - `since` keeps only items first seen after the date (the C++ job, added Dec 5).

### Wiring
- `test_items_are_indexed_after_a_monitor_run_and_failures_never_break_it`: after a real monitor run (fake shop), Lamp and Desk are in the index. When indexing fails ("disk full"), the run still succeeds and a warning is logged.
- `test_read_document_returns_the_file_whole`:
  - `read_document` returns a header naming the document, then the file itself: a PDF as a `document` block, text as a text document, an image as an `image` block;
  - an unknown ID is an error result.
- `test_query_reads_the_document_then_searches`. A scripted DB agent calls `read_document` and then `search`, and answers.
  - The model received the document itself, not a summary.
  - Search results come back best match first, with `present` and `first_seen`.
  - `search`, `read_document` and `list_documents` are among its tools.
- `test_cli_search_and_reindex`:
  - `search postgres` prints `1. [item] Backend Engineer` with its BM25 rank and first-seen time;
  - `reindex` reports 2 entries;
  - a search with no matches prints "No matches."
- `test_model_and_index_are_gitignored`: `git check-ignore` matches `data/models/…` and `data/index/…`.

### Real model (`-m model`)
- `test_real_model_ranks_by_meaning`, with fastembed `bge-small-en-v1.5`:
  - "memory-safe systems language for servers" ranks the Rust job first;
  - "advertising and promotion" ranks Marketing Manager first;
  - "rust backend developer" doesn't return Marketing Manager at all (below `min_similarity`).
