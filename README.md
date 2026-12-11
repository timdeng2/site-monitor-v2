# Site Monitor

The goal of this project is a terminal tool that watches websites for you at low costs. Feed it a URL and what you care about ("tell me when the pricing changes", "find new job postings"). It builds a scraper for that site once, runs it on a schedule, and tells you what changed. 

## Setup

You need Python 3.12+, podman or docker (generated code and the browser run in containers), and an Anthropic API key.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env        # then set ANTHROPIC_API_KEY
```

## Usage

```bash
site-monitor                           # chat mode: type requests in plain language (/help for commands)
site-monitor ask "…"                   # one request in plain language
site-monitor list                      # monitors, parsers and documents
site-monitor run <id> [--param k=v]    # run a monitor or parser now
site-monitor history <id>              # recent runs
site-monitor changes [id] --since 7d   # change events
site-monitor report [id] --since 24h   # a short summary of changes and failures
site-monitor ingest-doc resume.pdf     # store a document (PDF, text or image)
site-monitor search "rust remote"      # search collected items, notes and summaries (no model)
site-monitor usage [trc_id]            # time, tokens and estimated cost of past work
site-monitor scheduler                 # run due monitors on their schedules (foreground)
site-monitor mcp                       # serve tools to MCP clients over stdio
```

Add `--debug` to see time, tokens and cost per step, or `-v` to see each model call.

## Examples

```text
> watch https://jobs.example.com for new backend roles in Seattle, every morning at 8
  Created monitor mon_3f9a1c2e; building a parser… first run: 14 items (starting point)
> track [user]'s blitz and bullet ratings on chess.com daily
> also track his number of clubs  
  ← revises the parser, re-runs the monitor
> create a script to retrieve all products on https://shop.example.com/sale
> are there any restaurant scraped off Yelp's July recommended list that sells items similar to ones from my recipes pdf?  
  ← reads your stored recipe list, searches collected scraped items
> pause / delete monitor [monitor_id]
```

## How it works

```text
your request → Router → DB agent → (Parser agent) → saved parser → scheduled runs → change detection → Summarizer
```

- **Router** (Haiku): turns your message into a structured intent, such as create monitor, run now, query or add note. It asks you when something is missing.
- **DB agent** (Sonnet): finds the monitor or parser you mean, converts schedules to cron, decides whether an existing parser can be reused, and answers questions about stored data. Code does every write; the model only makes judgments.
- **Parser agent** (Opus): inspects the site in a sandboxed browser, prefers JSON APIs over HTML scraping, writes a parser, tests it on real pages, and saves only a version that passes. It may ask you questions while building (for example, for a login cookie). It also repairs broken parsers.
- **Summarizer** (Haiku): turns change events and failures into a short report. Every number it writes must appear in the data.

Ordinary checks run the saved parser and compare its results with the last good run. A failed or partial crawl never counts as "everything was removed".

**Search (small RAG):** collected items (including ones that later disappeared), notes and run summaries are indexed with keyword (BM25) plus local-embedding search. Only the DB agent uses it, for questions like "ever", "first" and "mentions". Your documents aren't indexed; agents read them whole.

**MCP:** `site-monitor mcp` exposes the web-discovery tools (`inspect_page`, `fetch`, `find_in_page`, `read_more`) and `list_monitors`, `run_now` and `report` to external AI clients. `.mcp.json` registers it for Claude Code.

## What it can and can't do

**It can:**
- monitor static pages, JSON APIs, paginated listings and JavaScript-rendered pages
- detect added, modified and removed items, and repair parsers when layouts change
- use cookies or logins you give it, handle simple bot checks with a real browser, and back off from blocks
- answer questions over collected history and your own documents
- report time, tokens and estimated cost for every request and run

**It can't (yet):**
- reliably get past strong anti-bot protection (CAPTCHAs, aggressive fingerprinting)
- refresh expired logins by itself; it will ask for a fresh value
- maintain conversation history. Treat each prompt as an individual request. This is done in order to keep costs low, and based on the assumption that conversational queries are unnecessary 

*See [docs/](docs/): [structure](docs/structure.md), [architecture](docs/architecture.md), [tests](docs/test_format.md) and [known issues](docs/fixes.md).
