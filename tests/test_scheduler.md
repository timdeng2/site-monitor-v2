# test_scheduler.py

Tests for the scheduler ([scheduler.py](../src/site_monitor/scheduler.py)): finding due monitors, running them through `workflows.run_monitor` (so repair applies), concurrency, isolation of failures, and log lines.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_scheduler.py                   # all tests (offline, about 2 seconds)
pytest tests/test_scheduler.py -v                # one line per test
pytest tests/test_scheduler.py::[test_name]      # one test
```

No API calls, network or containers: it reuses the fake model, fake shop website and local harness from `test_parser_agent.py` and `test_repair.py`.

Running the scheduler for real:

```bash
python -m site_monitor.scheduler                 # foreground loop, checks every 60 s; Ctrl+C to stop
python -m site_monitor.scheduler --once          # run whatever is due now, then exit (e.g. from cron)
python -m site_monitor.scheduler --interval 30 --log-file logs/scheduler.log
```

Log times are shown in `scheduler.timezone`, the same zone as the "next run" times.

## Tests

- `test_runs_only_due_enabled_monitors_with_parsers`: of a due monitor, a paused one and one without a parser, only the due one runs (as a `scheduled` run); nothing runs before anything is due.
- `test_scheduled_run_moves_next_run_even_when_it_fails`: a failed scheduled run still moves `next_run_at` to the next scheduled time, so a broken site isn't retried every minute.
- `test_one_crashing_monitor_does_not_stop_the_others`: an unexpected exception in one monitor is logged and recorded; the other monitor still runs.
- `test_monitor_already_running_is_skipped`: a monitor whose run is already in progress (lock held) is skipped and left due for the next tick.
- `test_concurrency_limit`: with `max_concurrent_jobs: 2`, at most 2 of 5 due monitors run at once.
- `test_log_lines`: each run logs a line with the monitor, status, item count, changes and duration.
- `test_describe_failures_and_repairs`: a failed run's log text names the error type and that the repair failed.
- `test_loop_once_runs_one_pass`: `loop(once=True)` runs due monitors once and returns.
- `test_next_due_message`: the idle message names the next monitor and its time, or says there is nothing scheduled.
