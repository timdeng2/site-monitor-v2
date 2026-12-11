# test_parser_agent.py

Tests for the parser agent: its tools and job setup ([parser_agent.py](../src/site_monitor/agents/parser_agent.py)), the LangGraph loop with limits and the `ask_user` pause ([parser_graph.py](../src/site_monitor/agents/parser_graph.py)), and carrying out a DB agent result ([workflows.py](../src/site_monitor/workflows.py)).

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_parser_agent.py                # all tests (offline, about 5 seconds)
pytest tests/test_parser_agent.py -v             # one line per test
pytest tests/test_parser_agent.py::[test_name]   # one test
pytest tests/test_parser_agent.py -k finish      # tests whose name contains "finish"
```

No API calls, no network and no containers. The model is a fake client that plays back scripted turns (tool calls and text) and records every request it receives; the browser is a fake that returns a small shop page with a JSON API; fetching goes to a fake website; parser code runs through the local harness. Each test uses a temporary data folder.

A real end-to-end build is not part of this file because it costs money (Opus). To try one, see the live check described in the step 6 notes: router → DB agent → parser agent → first run on a real site.

## Tests

### Full jobs
- `test_build_inspects_tests_notes_and_saves`: a scripted build inspects the page, tests code, adds a note and finishes. The parser is saved as v1 with its code, fixture pages and `run.py`; the note lands on the parser tagged v1; the monitor is linked with the chosen `requested_fields`. The first request carries the site's guidance document as a document block and the task text; Opus is called with adaptive thinking and all its tools; the `inspect_page` result reaches the model as text only (no screenshot unless asked for; the browser was called with `screenshot=False` and scale 0.65); the conversation end is marked for prompt caching.
- `test_rejected_finish_is_explained_and_can_be_fixed`: a `finish` whose code fails is rejected with the reason (here a `KeyError` from the parser); the corrected `finish` is accepted.
- `test_too_many_rejections_fail_the_job`: after `max_attempts` rejected finishes the job fails and nothing is saved.
- `test_finish_rejects_schema_and_requested_field_problems`: an invalid output schema and `requested_fields` missing from the schema are both rejected with clear messages.

### Asking the user
- `test_ask_user_pauses_and_resumes`: `ask_user` pauses the graph and returns the question; answering resumes it, and the model receives "The user answered: …".
- `test_run_job_uses_the_ask_callback`: `run_job` passes each question to a callback and continues with its answer.
- `test_question_limit`: questions beyond `max_user_questions` are refused with a message and the job continues.

### Revise and repair
- `test_repair_has_no_ask_user_and_saves_a_repair_version`: a repair job doesn't offer `ask_user` (and refuses it if called), includes the failure and the current source in the task, and saves v2 marked as a repair.
- `test_revision_must_keep_fields_monitors_use`: a revision that drops a field a monitor relies on is rejected.

### Limits
- `test_turn_limit`: the job fails after `max_graph_steps` turns.
- `test_token_budget`: the job fails once billable tokens pass `max_tokens_per_job`.
- `test_agent_that_stops_talking_is_nudged_then_fails`: a reply with no tool call gets one nudge; a second one ends the job with the model's explanation.

### Individual tools
- `test_test_parser_reports_counts_samples_and_pagination`: `test_parser` reports status, valid item count, items per page (pagination followed) and converted sample values; an invalid schema is reported.
- `test_fetch_shows_json_shape_or_html`: JSON responses come back with the record list and pagination hints; HTML comes back as its first piece and is cached for `find_in_page`.
- `test_fetch_block_starts_cooldown`: a 403 starts a block cooldown and the next fetch to that host is refused.
- `test_find_in_page_returns_item_container`: visible text gives the repeating item container and the selector inside it.
- `test_add_note_for_a_new_parser_waits_until_finish`: parser notes during a build are held until the parser exists; site notes are saved immediately.
- `test_tools_list_matches_handlers`: the 9 tools, in order (including `read_more` and `raise_effort`).

### DB agent result → parser agent → first run
- `test_follow_up_builds_then_runs_the_new_monitor`: a `BUILD_PARSER` result with `first_run` builds the parser and immediately runs the monitor once, recording its starting snapshot (3 items, no change events).
