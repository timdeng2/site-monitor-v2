# test_scenarios.py

Offline end-to-end scenarios: each test tells a story over time through the whole chain (router → DB agent → parser agent → runner → scheduler → repair), with a scripted fake model, a fake shop website whose catalogue the test changes, and parser code running through the local harness. They check that the parts still work together.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_scenarios.py                   # all scenarios (offline, about 4 seconds)
pytest tests/test_scenarios.py -v                # one line per scenario
pytest tests/test_scenarios.py::[test_name]      # one scenario
```

No API calls, network or containers. The fake model has one reply queue per kind of call (router/DB agent judgments, the DB agent's query loop, the parser agent) and fails the test on any call that wasn't scripted, so each scenario also proves exactly which model calls happen.

## Scenarios

- `test_create_watch_changes_and_ask`: a prompt creates a monitor, the parser is built and the first run records a starting snapshot with no changes. Every model call is recorded in the usage trace (router and one parser-agent call) and logged. The shop then adds a product and drops a price; the next scheduled run reports one `added` and one `modified`; asking "what changed?" gets an answer from the DB agent's query loop.
- `test_layout_change_repair_keeps_history`: the shop renames a field; the scheduled run fails, repair saves v2, the re-run succeeds and reports only the genuinely new product; the run history reads success → failed → success.
- `test_failures_do_not_cause_false_removals_or_repairs`: a bot wall (403) marks the site `access_denied` with no repair; an expired session (401) is `auth_expired`; an empty catalogue looks like breakage, the repair fails, and nothing is removed: no change events, and the snapshot still holds the original items.
- `test_one_off_parser_lifecycle`: a prompt builds a one-off parser; running it writes `results.json`; a revision adds a `sku` field (v2); rolling back to v1 restores v1's schema, so its runs no longer include `sku`.
- `test_manage_monitor_by_prompt`: by prompt, add a note, pause the monitor (the scheduler then skips it), run it now (a manual run that doesn't move the schedule), get `NOT_FOUND` for "my amazon monitor", and delete with confirmation.
- `test_monitor_revision_extends_requested_fields_and_reruns`: "also track each product's sku" changes the monitor's objective; the DB agent decides the parser needs revising; v2 adds `sku`, the monitor's `requested_fields` gain `sku`, the monitor re-runs right away, and each item shows as `modified` in `sku` only.
