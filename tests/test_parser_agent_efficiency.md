# test_parser_agent_efficiency.py

Tests for the changes that make parser builds cheaper, faster and measurable ([parser_agent.py](../src/site_monitor/agents/parser_agent.py), [parser_graph.py](../src/site_monitor/agents/parser_graph.py), [usage.py](../src/site_monitor/usage.py)). The changes are: screenshots only on request and scaled, long tool results in pieces, `finish` reusing the last test, parallel tool calls, medium effort with a switch to high, and a record of every turn and tool call (events and transcripts).

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_parser_agent_efficiency.py               # all tests (offline, about 5 seconds)
pytest tests/test_parser_agent_efficiency.py::[test_name]  # one test
```

No API calls, network or containers. The model is scripted (`FakeClient` from `tests/fakes.py`), the browser is `FakeSandbox` (it records each discover call), and the site is the fake shop.

## Tests

### Screenshots
- `test_screenshot_only_when_asked_and_scaled`: `inspect_page` returns text only by default. With `screenshot: true` it adds an image, at the requested scale (0.4); a scale below 0.3 is raised to 0.3. The default scale is 0.65.

### Long results in pieces
- `test_inspect_summary_then_pieces_on_request`: with 100-character pieces, `inspect_page` returns one summary line per source (URL, fields) and the page text length. The first piece is the top source's detail, and `more` lists the rest (`src1`, `text`). `read_more` returns the pieces in order and they join into the whole detail (URL, `x-csrf` header, sample with "Lamp"). Reading past the end says "nothing more"; the page text comes back whole in one piece.
- `test_fetch_json_is_capped_and_in_pieces`: a large JSON response comes back with its record count and a 4,000-character first piece. The rest is held for `read_more`, and the whole shape is capped at 16k characters.

### `finish` reuses the last test
- `test_finish_reuses_a_passing_test_without_rerunning`: `test_parser` then `finish` with `use_last_test` (no code) saves the tested code and schema with both pages as fixtures. Only one crawl runs: the test covered the whole crawl.
- `test_finish_reruns_when_the_test_is_not_enough` (schema, partial_test): `finish` runs its own check when the schema changed or the test stopped at its page cap (1 of 2 pages).
- `test_finish_reuse_counts_declared_defaults` (4 cases): `finish` declares a `limit` param with the number default `10` (accepted, stored as the text "10"). A test run with no params, `limit` 10 or `limit` 3 is reused (1 crawl): `finish` checks with the test's own values. When `finish` asks for other test values (`limit` 3 after a test with the defaults), it crawls again (2 crawls). This was found in the IMDb live build, where the integer default was first rejected and then the matching test was crawled again.
- `test_finish_without_test_or_code_is_explained`: `use_last_test` with no test, or no code at all, gets a clear error.

### Parallel tool calls
- `test_tool_calls_in_one_turn_run_together_and_finish_runs_last`: two `fetch` calls in one turn overlap (at least 2 at once). Although `finish` was listed first, it runs after the fetches and the note.

### Effort
- `test_raise_effort_switches_to_high_without_restarting_the_cache`: the first call runs at medium with `raise_effort` offered. After the agent calls it, the next request:
  - ends with `{"role": "system", "content": [], "output_config": {"effort": "high"}}`, after a text block "(Effort is now high: pagination is odd.)" that carries the cache breakpoint;
  - sends the `mid-conversation-output-config-2026-07-01` beta header;
  - keeps the top-level effort at medium, so the cache still matches;
  - no longer offers `raise_effort`.

  The change is recorded as an event.
- `test_rejected_finish_raises_effort_once`: after the first rejected `finish` the next request has one effort message; a second rejection doesn't add another.
- `test_two_failed_tests_raise_effort`: two failed `test_parser` runs in a row raise effort for the next turn.
- `test_no_raise_when_already_high`: with effort configured as high, there's no `raise_effort` tool and no effort message.
- `test_cache_mark_skips_trailing_effort_message`: the cache breakpoint goes on the last message with content, not on the empty effort message, and the original messages aren't changed.

### Events and transcripts
- `test_events_record_turns_and_tools`: a build inside a trace records, in order, model, `inspect_page`, model, `test_parser`, model, `finish`. Tool events carry the result size (characters, and tokens estimated at 4 characters each), `finish` is marked `saved`, and model events carry their tokens and step. The `--debug` breakdown reads "parser_build: 3 turns …" with per-tool lines, and the saved trace keeps the 6 events for `usage --detail`.
- `test_transcript_is_saved_without_images_or_credentials`: a build that asks for a session cookie and takes a screenshot writes `transcripts/<trace_id>_build.json` (outcome done, 3 turns, parser ID). The cookie value and the image data aren't in it; `[credential]` and `[image]` are.
- `test_transcripts_are_capped_and_can_be_turned_off`: with `keep_transcripts: 2`, only the newest 2 are kept; with `save_transcripts: false`, nothing is written.
- `test_redact_reports_image_sizes`: images become `[image 888x585, ~692 tokens]` and thinking signatures are dropped, without changing the original messages. Result sizes count text at 4 characters per token and images by pixels; very large images are counted after the API's downscaling.
