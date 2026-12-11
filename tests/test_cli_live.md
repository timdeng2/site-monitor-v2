# test_cli_live.py

The whole system, live, through the CLI's `Session` as a user would drive it: real router, DB agent, parser agent (Opus, real browser and sandbox), runner and summarizer, on chess.com. The user's answers and confirmations are scripted.

**Depends on a live website.** A failure can mean chess.com changed or is blocking automated traffic; it does not by itself mean our code is broken.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`). Needs `ANTHROPIC_API_KEY` in `.env` and podman or docker.

```bash
pytest tests/test_cli_live.py -m live -s
```

Skipped by default (`live` marker). One parser build (Opus) plus a handful of cheap calls; prints everything the CLI showed, the model usage and estimated cost per agent, and each saved usage trace. A run costs roughly $0.10–0.15, almost all of it the Opus parser build.

## Test

`test_whole_system_through_the_cli`:
1. One message with two actions ("Track … blitz and bullet ratings daily, and add a note …") builds the monitor, runs it once, then adds the note. The session runs with `debug` on: the whole message is one usage trace (kind `request`) with router, db_agent, parser_build and crawl steps and an estimated cost above zero, and its table is printed.
2. `list` shows the monitor and its successful run.
3. An older snapshot (ratings 10 lower) is planted so the next `run` sees a real change; the run's summary must come from the live summarizer, mention the ratings, and say which is blitz and which is bullet. `history` and `report` show it, and the report is followed by its usage table.
4. "What's Magnus's bullet rating on my chess monitor?" gets an answer with the rating.
5. "Delete the chess monitor" is confirmed and the monitor is removed.
