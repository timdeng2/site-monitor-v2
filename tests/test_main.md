# test_main.py

Tests for the command-line interface ([main.py](../src/site_monitor/main.py)): plain-language requests (with the router's questions, choosing between ambiguous records, delete confirmation, several actions in one message, and the parser agent's questions) and the plain commands.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_main.py                        # all tests (offline, about 3 seconds)
pytest tests/test_main.py::[test_name]           # one test
```

No API calls, network or containers. The user is scripted (`ScriptedIO`: answers, y/n confirmations, menu choices, and every line printed is captured); the model is the scripted client from `test_scenarios.py`; the website is the fake shop.

Using the CLI for real:

```bash
site-monitor                                     # chat mode: type requests; /list /run /history /changes /report /usage /help; exit to quit
site-monitor ask "monitor acme.io/careers daily for new backend jobs"
site-monitor list | run <id> [--param k=v] | history <id> | changes [id] [--since 7d] | report [id] [--since 24h]
site-monitor ingest-doc notes.pdf --site acme.io --kind guidance
site-monitor delete <id>
site-monitor scheduler [--once]
site-monitor -v ask "..."                        # also print each model call (model, tokens, time)
site-monitor --debug ask "..."                   # after the request, print time, tokens and estimated cost per step
site-monitor usage [trc_id] [--since 7d]         # totals of past requests and runs by kind, step and model
```

## Tests

### Plain-language requests
- `test_create_monitor_builds_and_shows_first_run`: a request builds the parser, reports it, and shows the first run.
- `test_router_question_is_asked_and_answered`: a missing URL makes the router ask; the answer is added to the conversation and the request proceeds.
- `test_cancelled_question_stops`: an empty answer cancels; nothing is created.
- `test_irrelevant_request_gets_an_explanation`: an off-topic request gets the router's explanation and nothing else happens.
- `test_ambiguous_reference_lets_the_user_choose`: two matching monitors → a numbered menu; the chosen one is paused, the other untouched.
- `test_delete_asks_for_confirmation` (yes, no): deletes only after "yes"; "no" leaves everything in place.
- `test_other_requests_full_flow`: "watch … and note …" runs the create first, then the note, with the first step's result passed along as context.
- `test_parser_agent_questions_go_to_the_user`: the parser agent's credential question reaches the user, asked without echo.

### Plain commands
- `test_list_run_history_changes_report`: `list` shows the monitor, last run and parser run command; `run` after a new product shows the summary; `history` shows it on the run; `changes` lists the added item; `report` prints a summary.
- `test_ingest_and_delete_commands`: a document is stored, then deleted after confirmation.
- `test_errors_are_reported_not_raised`: unknown IDs give messages, not crashes.
- `test_parse_since`: `2026-12-01` and `24h` are understood.
- `test_main_entry_lists`: `site-monitor list` runs from the entry point.
