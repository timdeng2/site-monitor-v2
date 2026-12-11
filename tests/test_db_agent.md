# test_db_agent.py

Tests for the DB agent ([db_agent.py](../src/site_monitor/agents/db_agent.py), [db_graph.py](../src/site_monitor/agents/db_graph.py)): finding the record a request refers to, the per-intent handlers and their outcomes, stateless delete confirmation, and the read-only query loop.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_db_agent.py                    # all offline tests (live tests are skipped by default)
pytest tests/test_db_agent.py -v                 # same, one line per test
pytest tests/test_db_agent.py -m live            # only the live tests (real API calls, needs ANTHROPIC_API_KEY in .env)
pytest tests/test_db_agent.py -m "live or not live"   # everything

pytest tests/test_db_agent.py::[test_name]       # one test
pytest tests/test_db_agent.py -k delete          # tests whose name contains "delete"
pytest tests/test_db_agent.py -m live -k ambiguous    # one live test

# repeat to catch flaky live results (option defined in tests/conftest.py)
pytest tests/test_db_agent.py -m live --repeat 3      # every live test 3 times, then a pass-rate table
```

Offline tests use a fake API client with scripted replies and a temporary data folder; they cost nothing. Many also check that **no** model call was made when none should be needed. Live tests send a real request through the router (Haiku) and then the DB agent (Sonnet): 6 tests, about 30 seconds and a few cents.

## Offline tests

### Output formats
- `test_output_schemas_fit_api_limits` (2 cases): the `Pick` and `Plan` formats list every key as required and use no unions, so the API accepts them.

### Create
- `test_create_monitor_without_schedule_or_parsers_needs_no_model`: no schedule and no existing parsers → `BUILD_PARSER` with the default schedule, `first_run` set, and zero model calls.
- `test_create_monitor_converts_schedule`: "every Friday at 8am" is converted by Sonnet (`plan_monitor` task) and stored with the original text.
- `test_invalid_cron_is_retried_then_blocked`: an invalid cron is sent back once with the error; a second invalid one gives `BLOCKED` and no monitor is created.
- `test_create_monitor_reuses_a_built_parser`: when the model picks an existing built parser, the monitor is linked to it with the chosen fields → `REUSE_PARSER`, `first_run` set.
- `test_reuse_with_fields_the_parser_lacks_falls_back_to_build`: a reuse pick asking for fields the parser doesn't have is ignored → `BUILD_PARSER`.
- `test_create_monitor_attachments_become_guidance`: attached files are stored as guidance documents for the site and their IDs go in the parser job with the instructions.
- `test_create_parser_reuse_returns_run_command`: a one-off request an existing parser already covers → `REUSE_PARSER` with the `run.py` command.
- `test_create_parser_without_candidates_builds`: no parsers on the site → `BUILD_PARSER` with no monitor and zero model calls.

### Finding records
- `test_reference_by_id_needs_no_model`: an ID anywhere in the reference is looked up directly.
- `test_unknown_id_is_not_found_without_model`: an ID that doesn't exist → `NOT_FOUND`, no model call.
- `test_no_records_is_not_found_without_model`: nothing of that kind stored → `NOT_FOUND`, no model call.
- `test_host_with_one_match_needs_no_model`: a reference like `www.acme.io` with exactly one matching monitor is resolved directly.
- `test_description_is_resolved_by_the_model`: "the job board one" is sent with the candidate list (`pick_record` task) and the chosen monitor is updated.
- `test_ambiguous_returns_candidates`: the model says ambiguous → `AMBIGUOUS` with the candidates; nothing is deleted.
- `test_model_saying_none_is_not_found`: the model says none match → `NOT_FOUND`.
- `test_made_up_id_from_model_becomes_ambiguous`: an ID not in the candidate list is never used; the result is `AMBIGUOUS`.

### Update
- `test_update_schedule_moves_next_run`: a new schedule is converted and `next_run_at` changes.
- `test_objective_change_the_parser_cannot_serve_needs_revision`: model says the parser no longer fits → `REVISE_PARSER` with a job naming the new objective.
- `test_objective_change_the_parser_still_serves_is_done`: model says it still fits → `DONE`.
- `test_update_to_another_site_is_blocked`: moving a monitor to another domain → `BLOCKED` with the reason.

### Delete
- `test_delete_monitor_needs_confirmation_then_needs_no_model`: first call → `NEEDS_CONFIRMATION` with a summary and nothing deleted; the confirmed second call (`confirm_request` + `confirmed=True`) deletes with zero model calls.
- `test_delete_parser_in_use_is_blocked_before_confirmation`: a parser a monitor uses → `BLOCKED` straight away.
- `test_delete_document_flow`: confirmation summary names the file; the confirmed call deletes it.

### Run, notes, documents, revise
- `test_run_monitor_without_parser_is_blocked`: a monitor with no parser yet can't run.
- `test_run_checks_and_merges_params`: saved monitor params and per-run params are merged; a missing required param or an unknown param → `BLOCKED`.
- `test_add_note_to_parser_records_version`: a note on a parser gets its current version and category.
- `test_ingest_document_for_site_by_name`: "the acme site" is resolved and the document is linked to it.
- `test_revise_parser_hands_off_job`: `REVISE_PARSER` with the user's request and instructions in the job.
- `test_incomplete_request_is_not_handled`: a router output still waiting on the user → `BLOCKED`.

### Query
- `test_query_uses_tools_then_answers`: tool calls are run and their results sent back; a bad ID comes back as an error result, not a crash; the final text → `ANSWER`.
- `test_query_stops_after_step_limit`: a model that never stops calling tools → `BLOCKED` after `max_graph_steps`.

## Live tests (`-m live`)
- `test_live_create_monitor_with_schedule`: "every Friday at 8am" ends up as cron `0 8 * * 5`; outcome `BUILD_PARSER`.
- `test_live_monitor_reuses_matching_parser`: with a built job-postings parser on acme.io, a new job monitor reuses it → `REUSE_PARSER`.
- `test_live_picks_record_from_description`: "pause the job postings monitor" pauses the right one of two monitors.
- `test_live_ambiguous_reference`: "delete the acme monitor" with two acme monitors → `AMBIGUOUS`, nothing deleted.
- `test_live_reference_to_missing_record`: "delete my amazon price monitor" with only an acme monitor → `NOT_FOUND`.
- `test_live_query_answer`: "which of my monitors are paused?" answers with the paused monitor's ID.
