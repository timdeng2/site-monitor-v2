# test_repair.py

Tests for automatic parser repair ([workflows.py](../src/site_monitor/workflows.py): `run_monitor`, `failure_report`): when a monitor run fails in a way a new parser version could fix, the parser agent repairs it (in repair mode, no questions, capped per day) and the monitor runs again.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_repair.py                      # all tests (offline, about 3 seconds)
pytest tests/test_repair.py -v                   # one line per test
pytest tests/test_repair.py::[test_name]         # one test
```

No API calls, network or containers: the model is the scripted fake client from `test_parser_agent.py`, the website is a fake shop API, and parser code runs through the local harness. The scenario: the shop renames its product field from `n` to `title`, so the saved parser fails on every page until it is repaired.

## Tests

- `test_successful_run_needs_no_repair`: a run that works makes no model calls.
- `test_layout_change_is_repaired_and_rerun`: after a good baseline run, the field rename makes the run fail (`parse_error`); the repair agent saves v2 (marked as a repair), the monitor runs again successfully, and the only change reported is the genuinely new item (compared with the pre-failure snapshot). One repair attempt is recorded. The repair task includes the error and a sample of the last good output, and offers no `ask_user`.
- `test_failed_repair_keeps_the_old_version`: when the repair agent can't produce a working version, v1 stays current and the run stays failed.
- `test_repair_job_crash_is_reported_not_raised`: if the repair job itself crashes (e.g. the model API errors), the failed run is still returned and the repair is reported as failed, rather than the exception escaping.
- `test_access_and_network_failures_are_never_repaired` (3 cases): `access_denied` (403), `auth_expired` (401) and `http_error` (503) are reported, never repaired, and no model is called.
- `test_daily_repair_cap`: with 2 attempts already in the last 24 hours, no further repair runs.
- `test_repair_can_be_turned_off`: `repair=False` reports the failure without repairing.
- `test_failure_report_includes_the_last_good_output`: the text given to the repair agent starts with the error type, includes the parser's own error (here a `KeyError`), and shows how many items the last good run found with an example.
