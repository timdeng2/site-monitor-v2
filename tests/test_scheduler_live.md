# test_scheduler_live.py

A live scheduler check on real websites: builds three monitors from plain prompts (Ashby jobs, chess.com ratings, IMDb top TV), then runs three scheduler passes 30 seconds apart, each running all three monitors exactly as scheduled runs would (including repair if a run fails in a fixable way).

**Depends on live websites.** A failure can mean a site changed, is blocking automated traffic, or the network is down; it does not by itself mean the scheduler or parser agent is broken. Failures say so, and the "live-site parser builds" summary prints at the end.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`). Needs `ANTHROPIC_API_KEY` in `.env` and podman or docker.

```bash
pytest tests/test_scheduler_live.py -m live -s   # builds 3 parsers (Opus), then 3 rounds × 3 monitors
```

Skipped by default (`live` marker). It costs about as much as `test_parser_agent_live.py` (three Opus builds) and takes several minutes: the builds, plus 2 × 30 seconds between rounds, plus the runs. Uses a temporary data folder.

Cron's smallest step is one minute, so the test calls the scheduler's `tick()` directly with a far-future time, which treats every monitor as due; everything else (concurrency, locks, run records, snapshots, change detection, repair) is the real scheduled path. IMDb's prompt creates a one-off parser, so the test attaches a monitor to it.

## Test

- `test_scheduler_runs_three_live_monitors_three_times`: all 9 runs succeed; every round meets each site's check (Ashby ≥ 3 jobs, chess.com two ratings above 3000, IMDb includes "Breaking Bad"); item counts stay the same across rounds; rounds 2 and 3 report no `removed` events (keys are stable). Prints items per round for each monitor and the scheduler's log lines.
