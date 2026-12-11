# Project structure

## Root

| File | What it is |
|---|---|
| `pyproject.toml` | Package metadata, dependencies, the `site-monitor` command, and pytest markers (`live`, `container`, `model`, `live_site`). Offline tests run by default. |
| `.mcp.json` | Registers the MCP server for Claude Code in this project. |

## `config/`

| File | What it is |
|---|---|
| `settings.yaml` | Every limit and setting: models and effort per agent, retries, token and time budgets, scraping limits, retention, search, pricing (for cost estimates), paths and timezone. |
| `skills/router.md` | System prompt for the router: intents, fields and when to ask. |
| `skills/db_agent.md` | System prompt for the DB agent: picking records, plans (cron, reuse) and choosing query tools. |
| `skills/parser_builder.md` | System prompt for the parser agent: the parser contract, discovery order (APIs first), testing and notes. |
| `skills/summarizer.md` | System prompt for the summarizer: grounded, short change and failure reports. |

## `sandbox/` (container images, rebuilt automatically when these files change)

| File | What it is |
|---|---|
| `parse.Dockerfile` | Python-slim image with `parsel`/`lxml` for running generated parser code with no network. |
| `harness.py` | Runs inside the parse container: reads a batch of pages, calls the parser's `start_urls`/`parse`, and returns items and follow requests. |
| `browser.Dockerfile` | Browser image (rebrowser-playwright or zendriver, with Chrome). |
| `browser.py` | Runs inside the browser container: `discover` (rendered HTML, text, XHR/JSON calls, cookies, optional screenshot and actions) and `fetch`. |

## `src/site_monitor/` (runtime)

| File | What it is |
|---|---|
| `main.py` | CLI and chat mode. Runs the request flow (router → DB agent → follow-up) and prints runs, reports and usage. |
| `workflows.py` | Carries out DB-agent results: builds or revises parsers, runs monitors (with bounded repair) and the first run. |
| `runner.py` | Runs a saved parser: level-by-level crawl, validation, failure classification, snapshots and change events, monitor locks, one-off outputs. |
| `scraper.py` | Safe fetching: http (httpx, or curl_cffi with a Chrome TLS fingerprint), size, redirect and retry limits. |
| `sandbox.py` | Starts the parse and browser containers (podman or docker) with resource limits. `LocalParseRunner` is for tests only. |
| `guardrails.py` | SSRF checks, block-page detection, error classification and repair eligibility. |
| `network_inspector.py` | Finds and ranks a page's JSON data sources (XHR, embedded state, JSON-LD); block-page cooldowns. |
| `change_detection.py` | Normalizes items, builds stable keys, and diffs snapshots into added, modified and removed. |
| `scheduler.py` | Foreground loop that runs due monitors, a few at a time. |
| `retrieval.py` | The search index over collected items, notes and run summaries (BM25 plus local embeddings). |
| `mcp_server.py` | MCP server (stdio) exposing web discovery, `list_monitors`, `run_now` and `report`. |
| `usage.py` | Usage traces: time, tokens, cost and events per step of each request or run. |

## `src/site_monitor/agents/`

| File | What it is |
|---|---|
| `factory.py` | Settings loading, the `App` (shared Anthropic client) and `AgentLLM` (one agent's model calls, cost and logging). |
| `router.py` | Classifies a message into a validated `RouterOutput` (intent, fields, follow-up requests). |
| `db_agent.py` | DB-agent models, prompts, read-only query tools, and the `handle()` entry point. |
| `db_graph.py` | The DB agent's LangGraph: resolve → act or query; one handler per intent. |
| `parser_agent.py` | Parser-agent job setup (the first message, guidance documents, notes) and its 9 tools. |
| `parser_graph.py` | The parser agent's LangGraph loop (model → tools → ask), with budgets and transcripts. |
| `summarizer.py` | Builds a bounded digest of runs and changes, gets a grounded summary, checks its numbers. |

## `src/site_monitor/db/` (file storage API over `data/` and `attachments/`)

| File | What it is |
|---|---|
| `storage.py` | JSON read/write, atomic writes, the write lock, safe paths, IDs and timestamps. |
| `models.py` | Pydantic schemas for every record: site, monitor, parser meta, run, change, snapshot, document, note, trace. |
| `sites.py` | Site records (one per host) and URL normalization. |
| `monitors.py` | Monitor CRUD, schedules and next-run times. |
| `parsers.py` | Parser `meta.json`, accepted versions with fixtures, rollback, `run.py` and delete rules. |
| `history.py` | Runs, snapshots and change events, with retention. |
| `notes.py` | Append-only notes on sites, monitors and parsers. |
| `documents.py` | Stores documents unchanged in `attachments/` and turns them into Claude content blocks. |
| `usage.py` | Saves usage traces and parser-agent transcripts. |

## `data/` (created at runtime, gitignored)

All of it is written through the `db/` API. Each JSON file is `{"schema_version": 1, "items": [...]}`, and a missing file means no items.

| Path | What it holds |
|---|---|
| `sites.json` | One record per website (host, canonical URL, status such as `ok` or `access_denied`, notes). |
| `monitors.json` | One record per monitor: objective, URL, parser and params, requested fields, schedule (cron + your text), enabled, last, next and success times, notes. |
| `runs.json` | Every run of a monitor or one-off parser: status, error type, item count, parser version, params, duration, trace ID and summary. |
| `changes.json` | Change events (`added`, `modified`, `removed`) with item key, changed fields and run ID. |
| `documents.json` | Metadata for stored documents (the files themselves are in `attachments/`). |
| `usage.json` | Usage traces: time, tokens, cost and events per request or run (`site-monitor usage`). |
| `cooldowns.json` | Hosts that served a block page, with when their cooldown ends. |
| `parsers/<prs_id>/` | One generated parser: `meta.json` (title, objective, URL, schema, params, fetch mode, current version, notes), `run.py` (a fixed entry point for running it by hand), and one `vN/` per accepted version with `parser.py` and the `fixtures/` pages it was tested on. |
| `history/<mon_id>/` | A monitor's recent snapshots (normalized items), one JSON file per successful run. |
| `outputs/<prs_id>/<run_id>/results.json` | Results of one-off parser runs (monitors save snapshots instead). |
| `transcripts/` | The full conversation of recent parser-agent builds, revisions and repairs, for debugging (images become size notes, credentials are redacted). The newest 20 are kept. |
| `index/` | The search index (`chunks.json` + vectors). Rebuild it with `site-monitor reindex`. |
| `models/` | The local embedding model (about 67 MB), downloaded on first search. |
| `locks/`, `.lock` | A lock file per running monitor, and the global write lock. |

## `tests/`

- `tests/conftest.py` has the shared `st` fixture, the fake embedder and `--repeat`. `tests/fakes.py` has the fake Anthropic client and fake website.
- Each `tests/test_*.py` has a `test_*.md` that describes it (see [test_format.md](test_format.md)).
