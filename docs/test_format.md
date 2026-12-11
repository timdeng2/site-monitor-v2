# Tests

About 460 tests in `tests/`. A plain `pytest` runs only the offline ones (about 380, roughly 25 seconds): no API key, network, containers or model download. The rest are opt-in through pytest markers.

Every `tests/test_*.py` has a matching `test_*.md` with its run commands and the expected result of each test. Read that for details; this page only describes the kinds of tests.

## Running

```bash
pytest                                   # offline tests
pytest -m live -s                        # real Anthropic API (costs money; -s prints answers, tokens and cost)
pytest -m container                      # real podman/docker sandbox images
pytest -m model                          # the real local embedding model (~67 MB download the first time)
pytest -m "live or container or model"   # everything opt-in (about 10 minutes, under $1)
pytest tests/test_x.py --repeat 5        # repeat each test and print a pass-rate table (for flaky live tests)
```

## Kinds of tests

### 1. Unit tests (offline)
Deterministic code checked directly, with no agents:
- storage: atomic writes, locks, corrupt files, path escapes, retention, deletes;
- change detection (keys, diffs, partial runs never remove items);
- guardrails (SSRF, error classification, repair limits);
- the fetcher (redirects, sizes, retries, 429 handling);
- the crawler and run assessment;
- network inspection and source ranking;
- the search index.

Files: `test_storage`, `test_change_detection`, `test_guardrails`, `test_scraper`, `test_runner`, `test_network_inspector`, `test_retrieval`.

### 2. Agent tests with a scripted model (offline)
The real agent code runs, but the Anthropic client is `FakeClient` (`tests/fakes.py`), which returns scripted responses in order. These check what an agent sends and does without depending on what a real model would say:
- prompts and tool lists;
- validation and retries;
- budgets and limits;
- what is saved;
- what happens on bad output.

The website is a fake fetcher (`site()` in `fakes.py`), and generated parser code runs in `LocalParseRunner` instead of a container.

Files: `test_router`, `test_db_agent`, `test_parser_agent`, `test_parser_agent_efficiency` (token and turn savings), `test_repair`, `test_summarizer`, `test_usage`.

### 3. Workflow and interface tests (offline)
Several parts together, still with fakes:
- full scenarios (create → build → first run → changes → question);
- the CLI and chat mode, with a scripted user (`ScriptedIO`);
- the scheduler's ticks;
- the MCP server, in-process and over real stdio.

Files: `test_scenarios`, `test_main`, `test_scheduler`, `test_mcp_server`.

### 4. Container tests (`-m container`)
Build and run the real sandbox images: parser code has no network and hits its limits (memory, time, read-only filesystem), and the browser discovers pages, renders them and blocks private addresses. File: `test_sandbox` (its harness tests run offline).

### 5. Live model tests (`-m live`)
Real Claude calls on fixed inputs, checking that the prompts work with the real models:
- the router classifies a set of sample messages;
- the DB agent plans and answers;
- the summarizer stays grounded.

Files: the `live`-marked tests in `test_router`, `test_db_agent`, `test_summarizer`.

### 6. Live end-to-end tests (`-m live`, often also `live_site`)
Real models, sandbox and websites:
- **parser builds** on real sites;
- **a 12-step scenario:** build, scheduled runs, queries, notes, pause, revise, delete;
- **a CLI walk-through**;
- **a real scheduler loop**;
- **a small RAG eval:** fake documents and history, with answer order checked.

Tests marked `live_site` print a summary and a warning when they fail: a real site may have changed or blocked the run, so a failure is a signal to look, not proof of a bug.

Files: `test_parser_agent_live`, `test_scenario_live`, `test_cli_live`, `test_scheduler_live`, `test_rag_live`.

### 7. Real embedding model (`-m model`)
Checks that the real fastembed model ranks by meaning and that the similarity cutoff drops unrelated text. File: `test_retrieval`.

## Conventions
- Each test gets a fresh store in a temporary folder (the `st` fixture), so real data is never touched.
- Search tests get a deterministic fake embedder unless they're marked `model`.
- Live tests print time, tokens and estimated cost through usage traces.
- When adding a test file, add its `.md` too.
