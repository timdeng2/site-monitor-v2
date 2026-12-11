# Architecture

## 1. The big picture

```mermaid
flowchart TB
    user([User in terminal]) -->|plain language| main[main.py<br/>CLI / chat]
    user -->|plain commands: run, list, report, search| main
    ext([External MCP client<br/>Claude Code / Desktop]) -->|stdio| mcp[mcp_server.py]

    main --> router[Router<br/>Haiku]
    router -->|RouterOutput| db[DB agent<br/>Sonnet<br/>db_graph.py]
    db -->|DbResult| wf[workflows.follow_up]
    wf -->|BUILD / REVISE| pa[Parser agent<br/>Opus<br/>parser_graph.py]
    wf -->|RUN / first run| runm[workflows.run_monitor]
    sched[scheduler.py] -->|due monitors| runm
    mcp -->|run_now| runm
    mcp -->|inspect_page, fetch, ...| tools[parser-agent discovery tools]

    runm --> runner[runner.py<br/>crawl + validate]
    runner --> sandbox[(sandbox containers<br/>parse: no network<br/>browser: discover/fetch)]
    runner --> scraper[scraper.py<br/>safe http fetch]
    runner --> cd[change_detection.py]
    runm -->|layout_changed / parse_error| pa
    runm --> summ[Summarizer<br/>Haiku]
    runm -->|after success| rag[retrieval.py<br/>search index]

    pa --> tools
    tools --> sandbox
    tools --> scraper

    db <-->|read / write via code| store[(db/ storage API<br/>data/ + attachments/)]
    pa -->|save accepted version| store
    runner -->|runs, snapshots, changes| store
    rag --> store
    db -->|search tool| rag
    usage[usage.py traces] -.records every step.- main
```

Three paths share one runtime:
- **Requests** go router → DB agent → follow-up.
- **Routine runs** (scheduler, `site-monitor run`, MCP `run_now`) call `workflows.run_monitor` directly, with no router or DB-agent model calls.
- **Repairs** happen only when a run fails in a fixable way.

## 2. Agents and their tools

| Agent | Model | How it's called | Tools |
|---|---|---|---|
| **Router** | Haiku 5.5, low effort | One structured-output call (`RouterOutput`), up to 2 retries on invalid output | None. It returns an intent (`CREATE_MONITOR`, `UPDATE_MONITOR`, `DELETE_MONITOR`, `CREATE_PARSER`, `REVISE_PARSER`, `DELETE_PARSER`, `RUN_NOW`, `ADD_NOTE`, `QUERY`, `INGEST_DOCUMENT`, `DELETE_DOCUMENT`, `IRRELEVANT`), fields, `instructions`, and ordered `other_requests`. |
| **DB agent** | Sonnet 5.5, low effort | Structured-output judgments, plus a bounded tool loop for `QUERY` | **Judgments (no tools):** `pick_record` (which record a description means), `plan_monitor` / `plan_update` (cron, reuse, requested fields), `plan_parser` (reuse or build). **Read-only `QUERY` tools (12):** `list_monitors`, `get_monitor`, `list_parsers`, `get_parser`, `list_sites`, `get_site`, `list_runs`, `list_changes`, `latest_items`, `list_documents`, `read_document`, `search`. It has no write tools; code does every write. |
| **Parser agent** | Opus 5.5, medium effort (can raise to high) | LangGraph tool loop, streaming, adaptive thinking, prompt caching | `inspect_page`, `fetch`, `find_in_page`, `read_more`, `test_parser`, `ask_user` (build and revise only), `add_note`, `raise_effort`, `finish` |
| **Summarizer** | Haiku 5.5, low effort | One structured-output call (`SummaryOut`), numbers checked, one retry, then a plain listing written by code | None |
| **MCP clients** (external) | Any | MCP over stdio | `inspect_page`, `fetch`, `find_in_page`, `read_more`, `list_monitors`, `run_now`, `report` |

Parser-agent tools in brief:
- **`inspect_page`:** opens the page in the sandboxed browser and returns ranked JSON sources, pagination hints and page text in pieces. A screenshot only when asked for.
- **`fetch`:** one http or browser request. Returns the record list, pagination and shape, or the HTML.
- **`find_in_page`:** CSS selectors and the repeating container around some visible text.
- **`read_more`:** the next piece of a long result.
- **`test_parser`:** a real crawl of up to 10 pages; nothing is saved.
- **`ask_user`:** a clarifying or credential question. It pauses the job with a LangGraph `interrupt()`.
- **`add_note`:** a note on the job's site, parser or monitors.
- **`raise_effort`:** switches to high effort (once).
- **`finish`:** validates the parser and saves it as a new version, or returns the reasons it was rejected.

## 3. A request, step by step

```mermaid
sequenceDiagram
    actor U as User
    participant M as main.py
    participant R as Router
    participant D as DB agent
    participant W as workflows
    participant P as Parser agent
    participant S as storage
    U->>M: "Watch acme.io/jobs daily for backend roles"
    M->>R: message (+ answers to its questions)
    R-->>M: CREATE_MONITOR {url, objective, schedule, fields}
    M->>D: handle(RouterOutput)
    D->>S: find site, existing parsers
    D->>D: plan_monitor → cron, reuse?
    D->>S: create site + monitor (code)
    D-->>M: BUILD_PARSER {site_id, monitor_id, objective, fields}
    M->>W: follow_up(result)
    W->>P: build job
    P-->>U: ask_user (optional)
    P->>S: save accepted version, link monitor
    W->>W: first run → starting snapshot (no "added" events)
    W-->>M: run result
    M-->>U: "Created mon_…; first run: 14 items"
```

`other_requests` from the same message (for example, "…and run it now") run next in order, each with the previous step's result as context.

## 4. DB agent graph (`db_graph.py`)

```mermaid
flowchart LR
    start((START)) --> resolve
    resolve{resolve<br/>reference} -->|NOT_FOUND / AMBIGUOUS<br/>/ needs confirmation| endn((END))
    resolve -->|intent = QUERY| query
    resolve -->|any other intent| act
    act[act<br/>HANDLERS by intent] --> endn
    query[query<br/>bounded tool loop] --> endn
```

- **`resolve`:** an ID or URL is looked up directly. Otherwise code builds a short candidate list and the model picks (`pick_record`). If there are no records of that type, the result is `NOT_FOUND` with no model call.
- **`act`:** one handler per intent: `create_monitor`, `update_monitor`, `create_parser`, `revise_parser`, `run_now`, `add_note`, `ingest_document`, and the deletes. A delete first returns `NEEDS_CONFIRMATION`; the CLI asks y/n and calls again with `confirmed=True`, which needs no model call.
- **`query`:** up to `max_graph_steps` turns with the 12 read-only tools, then an `ANSWER`.

How the DB agent touches `data/`:

```mermaid
flowchart LR
    model[Sonnet<br/>judgments + read tools] -->|tool calls| tools[db_agent.run_tool<br/>validated args, capped lists]
    tools --> api[db/ API<br/>sites, monitors, parsers,<br/>history, notes, documents]
    handlers[db_graph handlers<br/>code only] -->|create / update / delete| api
    api -->|lock + atomic write| files[(data/*.json<br/>data/parsers/<br/>data/history/<br/>attachments/)]
    tools --> idx[retrieval.search] --> index[(data/index/)]
```

The model never gets a file path or a write tool. Every write goes through a handler after validation, under `data/.lock` with write-temp-then-replace.

## 5. Parser agent graph (`parser_graph.py`)

```mermaid
flowchart LR
    s((START)) --> model[model<br/>Opus call]
    model -->|tool calls| tools[tools<br/>run in parallel,<br/>finish last]
    model -->|no tool call:<br/>one nudge| model
    model -->|done / failed / budget| e((END))
    tools -->|ask_user| ask[ask<br/>interrupt → user answers]
    ask --> model
    tools --> model
    tools -->|finish accepted| e
```

**Budgets**, checked every turn:
- rejected finishes (`max_attempts`);
- turns (`max_graph_steps`);
- billable tokens (`max_tokens_per_job`);
- working time (`timeout_seconds`), not counting time spent waiting for the user.

**Escalation and records:**
- Effort switches to high after `raise_effort`, a rejected finish, or two failed tests in a row.
- Every job can save a transcript to `data/transcripts/`.

## 6. What the parser agent receives

```mermaid
flowchart TB
    subgraph first[First message]
      docs[Guidance documents, whole<br/>PDF document blocks, images, text<br/>prompt-cached]
      task[TASK build / revise / repair<br/>URL, objective, requested fields,<br/>user instructions, requested change]
      fail[Repair only: the error, first parse/fetch error,<br/>item count + 2 example items from last good snapshot]
      cur[Revise/repair: parser meta, schema, params,<br/>fields monitors rely on, current source]
      notes[Notes: site, parser, every monitor using it]
      lim[Limits: pages, off-site depth,<br/>attempts, turns, questions]
    end
    skill[System prompt: config/skills/parser_builder.md] --> opus[Opus]
    first --> opus
    opus -->|tool results in ~1k-token pieces| opus
```

The DB agent hands over only IDs and short text (`BUILD_PARSER {site_id, monitor_id, objective, requested_fields, instructions}`). Code assembles everything else from storage. Nothing is summarized by another model.

The parser it writes is pure code: `start_urls(params)` and `parse(page, params) -> {items, follow}`. It never fetches; the runtime does all fetching, with SSRF checks, domain limits and page limits.

## 7. A monitor run

```mermaid
flowchart TB
    trig[scheduler / run command / MCP run_now] --> lock[per-monitor lock]
    lock --> crawl[runner.crawl<br/>start_urls → fetch → parse in container<br/>level by level, ≤ max_pages]
    crawl --> assess{assess}
    assess -->|success| diff[change_detection<br/>vs last good snapshot]
    assess -->|partial| diffp[diff without removals]
    assess -->|failed| cls{error type}
    cls -->|layout_changed / parse_error /<br/>validation_error, under daily cap| repair[Parser agent repair<br/>new version → re-run]
    cls -->|access, auth, network,<br/>timeout, sandbox| rec[record failure only]
    diff --> save[(run, snapshot, change events)]
    diffp --> save
    save --> summ[Summarizer → Run.summary]
    save --> sync[retrieval.sync<br/>best-effort]
```
