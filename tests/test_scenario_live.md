# test_scenario_live.py

One live story on a real, easy site (chess.com, Magnus Carlsen's profile), run step by step with real model calls. One parser build and one revision use Opus; every other step uses the router (Haiku) and DB agent (Sonnet). Each step reports its model usage.

**Depends on a live website.** A failure can mean chess.com changed or is blocking automated traffic; it does not by itself mean our code is broken.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`). Needs `ANTHROPIC_API_KEY` in `.env` and podman or docker.

```bash
pytest tests/test_scenario_live.py -m live -s    # the whole story; -s shows each prompt, the routing, answers and usage
```

Skipped by default (`live` marker). The steps share one temporary data folder and run in order; if a step fails, later steps that need its result are skipped, so the first failure points at the broken step. Costs roughly one parser build plus one revision (Opus), plus about 20 cheap router/DB agent calls.

Every step prints its usage (calls and tokens per agent and model), and the end-of-run "live-site parser builds" section lists it per step. Each model call is also logged as it happens (`site_monitor.llm` logger).

Cron can't go below one minute, so "every 15 seconds" is stored as every minute, and step 2 drives three scheduler passes 15 seconds apart itself.

## Steps

1. `test_01_build_monitor_from_prompt`: "Track …magnuscarlsen blitz and bullet ratings every 15 seconds" → `CREATE_MONITOR` → `BUILD_PARSER`; the build finishes and the first run has two ratings above 3000.
2. `test_02_scheduler_runs_three_times_15s_apart`: three scheduled runs, all successful, no removals.
3. `test_03_query_current_blitz_rating`: the answer contains the blitz rating stored in the latest snapshot.
4. `test_04_query_last_run_and_changes`: "When did my chess monitor last run, and did anything change?" gets an answer.
5. `test_05_query_list_monitors`: "List my monitors" mentions the chess monitor.
6. `test_06_add_note`: the note lands on the monitor.
7. `test_07_pause_and_resume`: pausing disables it (and the scheduler skips it); resuming enables it.
8. `test_08_change_schedule_to_hourly`: the cron becomes hourly (fixed minute, every hour).
9. `test_09_run_now`: `RUN_NOW` → a manual run that doesn't move the schedule.
10. `test_10_unknown_monitor_is_not_found`: "Delete my amazon price monitor" → `NOT_FOUND`; nothing deleted.
11. `test_11_revise_to_track_clubs`: "Revise the chess monitor to also track the clubs this user is in" → a revision (v2) with a clubs field; the monitor keeps the new field, re-runs, returns clubs, and reports the addition as a modification.
12. `test_12_delete_with_confirmation`: `NEEDS_CONFIRMATION`, then the confirmed delete removes the monitor with no model call.
