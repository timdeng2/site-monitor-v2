# test_router.py

Tests for the router ([router.py](../src/site_monitor/agents/router.py)): the flat output model, per-intent validation, and the retry loop.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_router.py                    # all offline tests (live tests are skipped by default)
pytest tests/test_router.py -v                 # same, one line per test
pytest tests/test_router.py -m live            # only the live tests (real API calls, needs ANTHROPIC_API_KEY in .env)
pytest tests/test_router.py -m "live or not live"   # everything

pytest tests/test_router.py::[test_name]                                # one test
pytest tests/test_router.py -k invalid                                  # tests whose name/ID contains "invalid"
pytest "tests/test_router.py::test_valid_outputs_pass[run now]"         # one parametrized case (quote the brackets)
pytest tests/test_router.py -m live -k RUN_NOW                          # one live intent
pytest tests/test_router.py --collect-only -q                           # list test IDs without running

# repeat to catch flaky live results (option defined in tests/conftest.py)
pytest tests/test_router.py -m live --repeat 5                          # every live test 5 times, then a pass-rate table
pytest tests/test_router.py -m live -k messy --repeat 5                 # only the messy prompts, 5 times
pytest tests/test_router.py -m live -k "irrelevant_vs or multiple" --repeat 3   # borderline + multi-action, 3 times
```

Offline tests use a fake API client and cost nothing. Live tests call Claude Haiku: 27 calls, about 50 seconds and a few cents for the full set (multiply by `--repeat`).

With `--repeat N` > 1, a "pass rate over N runs" table prints at the end, sorted worst first: `OK` passed every run, `FLAKY` passed some, `FAIL` passed none. Failure details for individual runs appear above it as usual (test IDs get a `runK` tag).

## Valid outputs — `test_valid_outputs_pass[...]`

Each case is a correct router output; expected result: `validate()` returns no errors.

- `create monitor` — url, objective, and schedule filled.
- `update monitor` — monitor_ref plus a `changes` entry (`enabled: false`).
- `update via attachment` — monitor_ref plus only an attachment, no `changes`.
- `delete monitor` — monitor_ref only.
- `create parser` — url and objective, no schedule.
- `revise parser` — parser_ref and request.
- `delete parser` — parser_ref only.
- `run now` — target_ref plus a one-run param (`location=Seattle`).
- `add note` — target_ref, note_text, and category `caution`.
- `query` — question plus an optional monitor_ref.
- `ingest document` — document_path, site_ref, and kind `guidance`.
- `delete document` — document_ref only.
- `clarification` — url missing but listed in `missing_fields` with a question.
- `irrelevant` — IRRELEVANT with only a clarification_question.
- `with instructions` — CREATE_PARSER carrying a build hint in `instructions`.
- `with other requests` — CREATE_PARSER with two follow-up actions in `other_requests`.

## Invalid outputs — `test_invalid_outputs_are_caught[...]`

Each case is a router mistake; expected result: `validate()` returns an error containing the listed text.

- `required field silently empty` — CREATE_MONITOR with no url and url not in missing_fields → "requires 'url'".
- `field from another intent` — DELETE_MONITOR carrying a document_path → "'document_path' does not belong".
- `missing_fields without a question` — missing_fields set but no clarification_question → "clarification_question must ask".
- `unknown missing field` — QUERY listing `url` as missing → "'url', which is not a field".
- `update with nothing to change` — UPDATE_MONITOR with no changes or attachments → "at least one entry".
- `empty changes object` — UPDATE_MONITOR with `changes: {}` → "at least one entry".
- `whitespace-only value` — parser_ref of spaces counts as empty → "requires 'parser_ref'".
- `irrelevant without explanation` — IRRELEVANT with no clarification_question → "IRRELEVANT needs a clarification_question".
- `irrelevant with content` — IRRELEVANT carrying a url → "'url' does not belong".
- `instructions on wrong intent` — DELETE_MONITOR with instructions → "'instructions' does not belong".
- `blank other request` — an empty string in other_requests → "blank entries".
- `asks for an optional field` — `schedule` listed in missing_fields for CREATE_MONITOR → "'schedule' is optional" (a default schedule is used, so the router must not ask).

## Intent required — `test_intent_is_always_required`

- Building an output with no intent, or `intent=""`, raises a Pydantic `ValidationError`. Expected: `""` is no longer a valid intent.

## Schema limits — `test_schema_fits_api_limits`

The API compiles the output schema into a grammar and rejects ones that are too costly (400 error).
- Nullable/union parameters must be ≤ 16. Unset fields use `""` / `[]` instead of `None`, so the schema has 1. Expected: count ≤ 16.
- Every key must be required (optional keys caused "Schema is too complex" after ~2.5 min of retries). Expected: `required` lists every property, in `RouterOutput` and `MonitorChanges`. Python defaults still let code and tests omit fields.

## Handoff — `test_complete_vs_needs_user`

- A full CREATE_MONITOR, and one with other_requests, are `is_complete` (ready for the DB agent).
- Clarification and IRRELEVANT outputs are not complete (go back to the user).
- `params_dict()` turns `[{name, value}]` into `{"location": "Seattle"}`.

## Retry loop (fake client)

- `test_route_returns_valid_output_on_first_try` — valid first answer is returned after 1 call, sent to `claude-haiku-5-5`.
- `test_route_retries_with_the_error_fed_back` — invalid first answer triggers a 2nd call whose messages contain the bad answer and the "requires 'url'" error; the corrected answer is returned.
- `test_route_gives_up_after_max_retries` — 3 invalid answers (IRRELEVANT without explanation) → `RouterError` "after 3 attempts", exactly 3 calls.
- `test_route_retries_after_truncation` — a `max_tokens` cut-off is retried; the next valid answer is returned.
- `test_route_does_not_retry_a_refusal` — a refusal raises `LLMRefusal` after 1 call, no retry.
- `test_clarification_answer_is_sent_as_one_conversation` — request + router question + user answer are sent together as one message list, and the result is complete.

## Live tests (`-m live`, real API)

- `test_live_intents[...]` — one real request per intent (12 prompts, CREATE_MONITOR twice). Expected: the right intent, `is_complete`, and key fields copied exactly (e.g. url `acme.io/careers`, document kind `reference`, note category `caution`).
- `test_live_missing_url_asks_user` — "Monitor this site for new posts" → CREATE_MONITOR with `url` in missing_fields and a clarification_question.

### Messy prompts — `test_live_messy_prompts[...]`

Long, run-on, misspelled, or casual prompts. Expected: the right intent plus the listed check.

- `scheduled script is a monitor` — "Create a script to locate new product dropping at https://shop.example.com/new every friday morning at 8am using the cookies…" → CREATE_MONITOR (a schedule makes it a monitor), url copied, schedule filled, "cookie" in `instructions`, no other_requests.
- `scheduled script without url` — same prompt with "this url" → CREATE_MONITOR with `url` in missing_fields and a question.
- `casual one-off scraper` — "hey so i want u to make me a scraper thing… just the once" → CREATE_PARSER, url `shop.example.com/sale`.
- `hint stays one request` — "create a parser… and a good hint is that the real price is inside the span with class price-now…" → CREATE_PARSER, hint in `instructions`, no other_requests.
- `run-on pause request` — "ok so the pricing one i set up before can u make it stop for now…" → UPDATE_MONITOR with `changes.enabled = false`.
- `misspelled revise request` — "the indeed scraper i made is mising salarys…" → REVISE_PARSER, request mentions salary.
- `rambling query` — "what did my job board monitor find since monday like…" → QUERY, no other_requests.

### Several actions — `test_live_multiple_actions_create_first[...]`

Expected: CREATE_PARSER is routed first, and `other_requests` holds exactly two entries, one to run and one to add a note.

- `create, run, note` — written in that order.
- `note, run, then create` — written in reverse ("…but before all that make me a parser…"); the router must still put create first.

### Irrelevant vs. borderline — `test_live_irrelevant_vs_borderline[...]`

Checks IRRELEVANT is used for off-topic prompts but not for tool requests that merely sound general.

- `capital of France`, `poem` → IRRELEVANT with a clarification_question.
- `capital of France from a page` (Wikipedia URL), `stored-results question` ("did anything change on my pricing tracker"), `live price lookup` ("how much does the iphone cost on apple.com right now") → anything except IRRELEVANT.
