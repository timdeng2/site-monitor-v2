# test_mcp_server.py

Tests for the MCP server ([mcp_server.py](../src/site_monitor/mcp_server.py)), which lets external clients (Claude Code, Claude Desktop, other agents) use:
- **web discovery:** `inspect_page`, `fetch`, `find_in_page`, `read_more`;
- **runs:** `run_now`, `report`, `list_monitors`.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_mcp_server.py                 # all tests (offline, about 4 seconds)
pytest tests/test_mcp_server.py::[test_name]    # one test
```

**No API calls, network or containers.**
- **Client:** most tests connect the SDK's `Client` to the server in-process.
- **Fakes:**
  - `FakeSandbox` stands in for the browser and records each discover call;
  - the fake shop stands in for the website;
  - `LocalParseRunner` runs the parser.
- **Address checks:** fake hostnames skip DNS, but IP literals still go through the real address check.
- **The last test** spawns the real server process over stdio.

## Tests

### Tool list
- `test_lists_exactly_the_exposed_tools`:
  - exactly 7 tools: `inspect_page`, `fetch`, `find_in_page`, `read_more`, `list_monitors`, `run_now`, `report`;
  - none of the parser-building tools (`test_parser`, `finish`, `ask_user`, …);
  - `inspect_page` requires only `url` and offers `looking_for`;
  - `run_now` requires `id`, and its description warns that it records a snapshot;
  - every tool has a description.

### Web discovery
- `test_inspect_page_summary_pieces_and_no_site_records`. With 100-character pieces, `inspect_page` on the shop with `looking_for` "product names and prices":
  - returns text only, no screenshot;
  - lists the shop's API first with relevance ≥ 1;
  - returns the first piece.
  - `read_more` with the first `more` ref returns the next piece, so the session keeps pieces between calls.
  - The browser was called once (no screenshot, scale 0.65), and **no site record was created**.
- `test_inspect_page_screenshot_is_mcp_image_content`: with `screenshot: true` and scale 0.4, the result includes one MCP image (`image/png`), and the browser got scale 0.4.
- `test_find_in_page_uses_the_fetched_html`: after `fetch` of the shop page, `find_in_page` "Desk" returns selectors (`li.p`).
- `test_fetch_json_and_block_cooldown`:
  - `fetch` of the shop API reports the largest record list (`$.products`, 2);
  - `fetch` of a page saying "Access denied … Are you a human?" is marked `blocked`;
  - the next `fetch` to that host is refused as an MCP error mentioning the cooldown, without contacting it.
- `test_private_addresses_are_refused`: `inspect_page` on `http://127.0.0.1:8080/admin` is an MCP error ("non-public address"), and the browser was never started.

### Monitors
- `test_run_now_report_and_list_monitors`. On a shop monitor:
  - `list_monitors` lists its ID;
  - `run_now` returns the same text as `site-monitor run` ("Run run_…: success, 2 items …", with a summary);
  - the run saved a snapshot and a `manual_run` usage trace;
  - `report` for the last hour returns "Report since …" with a summary.
- `test_errors_are_mcp_errors`: all of these are MCP errors with a clear message:
  - an unknown monitor ID;
  - an ID that isn't a monitor or parser;
  - an unreadable `since`;
  - an unknown `read_more` ref.
- `test_report_with_nothing_new_needs_no_model`: `report` on an empty store says "No changes" with no model call.

### Real transport
- `test_stdio_server_starts_and_lists_tools`: spawns `python -m site_monitor.mcp_server` (with a scratch data folder), connects over stdio, and lists the same 7 tools. This shows the protocol on stdout is clean.
