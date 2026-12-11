# test_parser_agent_live.py

Live end-to-end parser builds from a plain prompt, against real websites. Each test sends one sentence through the router (Haiku) → DB agent (Sonnet) → parser agent (Opus, with the real browser and sandbox containers) → a real run of the saved parser, and checks the items it returns. No documents are attached; if the agent asks a question, it gets a stock "use your best judgement" answer.

**These depend on live websites.** A failure can mean the site changed its layout or data, is blocking automated traffic, or the network is down. It does not by itself mean the parser agent is broken. Failures say so, and a warning banner and stats table print at the end of the run.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`). Needs `ANTHROPIC_API_KEY` in `.env` and podman or docker.

```bash
pytest tests/test_parser_agent_live.py -m live -s        # all three builds; -s shows each prompt's result as it happens
pytest tests/test_parser_agent_live.py -m live -k imdb   # one build
pytest tests/test_parser_agent_live.py -m live -s -rA    # plus a short report line for every test
```

They are skipped by default (the `live` marker). Each build calls Opus several times, so a full run costs real money and takes several minutes; avoid `--repeat`. Each test uses a temporary data folder, so nothing is saved to your real `data/`.

At the end, a "live-site parser builds" section lists, per test: pass/fail, the agent's outcome, items found, seconds, model turns, the parser's fetch mode, and token counts (uncached input, cache writes, cache reads, output).

## Tests

- `test_ashby_job_board`: "Monitor https://jobs.ashbyhq.com/apex-technology-inc daily and tell me about new job postings" builds a monitor, and its first run finds at least 3 job postings.
- `test_chess_com_ratings`: "…chess.com/member/magnuscarlsen Track this user's chess.com blitz and bullet rating" yields two numbers above 3000.
- `test_imdb_top_tv`: "…imdb.com/chart/toptv/ Fetch the top 10 best tv shows" returns shows including "Breaking Bad".

## Removed for now
- A Best Buy search-results build ("…bestbuy.com/site/searchpage.jsp?id=pcat17071&st=poke fetch all items on this first page") ran out of its 5-minute working time after 25 turns (2026-12-05), likely bot protection. To revisit once build transcripts are saved.
