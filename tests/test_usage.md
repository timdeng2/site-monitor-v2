# test_usage.py

Tests for usage traces ([usage.py](../src/site_monitor/usage.py), [db/usage.py](../src/site_monitor/db/usage.py)): time, tokens and estimated cost per step for each request or run, saved to `data/usage.json` and shown with `--debug` and `site-monitor usage`.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_usage.py                       # all tests (offline, about 3 seconds)
pytest tests/test_usage.py::[test_name]          # one test
```

No API calls, network or containers. The model is scripted with fixed token counts (router 10 in / 5 out, parser agent 1000 in / 100 out) and the site is the fake shop, so token totals and costs are exact.

## Tests

### Typed requests
- `test_request_trace_has_every_step_and_links_the_run`: "watch shop.io/api …" is one trace of kind `request` with steps router, db_agent, parser_build, crawl, retrieval (the search index updated after the run, no model calls), summarizer in that order. It has the scripted token counts per step and the models used, and its total is 2 calls, 1010 in, 105 out. The estimated cost matches the rates in `settings.yaml`. The first run's ID is on the trace, and the run records the trace ID. With `debug` on, the step table (with `~cost` and `$0.0060` for the Opus build) is printed after the output.
- `test_other_requests_share_one_trace`: a message with a second action ("… then tell me a joke") stays one trace with two router calls.
- `test_no_table_without_debug`: without `debug` no table is printed, but the trace is still saved.

### Scheduled runs
- `test_scheduled_run_without_repair`: a scheduler tick on an unchanged site saves a `scheduled` trace named after the monitor, with no repair step and no model calls; the run points to it.
- `test_scheduled_run_with_repair`: after the site's layout changes, the tick's trace is `scheduled_repair` with steps crawl, repair (1 call, 1000 input tokens), rerun and retrieval, and two run IDs. The log line ends with the token total and cost, and with `debug` the table is logged too.
- `test_concurrent_traces_stay_separate`: two traces running at once in asyncio tasks, with model calls in threads, keep their own totals (1 and 3 calls).

### Timing, storage, cost
- `test_child_steps_and_waiting_are_not_counted_twice`: with a fake clock, a step's time leaves out its child step and the time spent waiting for the user. The trace total leaves out the waiting.
- `test_calls_outside_a_step_and_outside_a_trace`: a call outside any trace is ignored; a call outside a step goes to `other`.
- `test_retention_and_empty_traces`: with `keep_traces=3` only the newest three are kept; a trace with no run and no model call isn't saved.
- `test_failed_save_never_breaks_the_work`: if saving fails, a warning is logged and the work finishes normally.
- `test_cost_estimate`: `ModelPrice.cost` uses all four rates; a real agent call records its cost from `settings.yaml`; a model missing from `pricing` gets no estimate.
- `test_usage_command`: `site-monitor usage` prints totals (traces, calls, cost) grouped by kind, step and model, plus recent traces; given a trace ID it prints that trace's table; with `--detail` it also lists every event (router, parser agent turns, tools, `finish` saved) and the transcript's path.
