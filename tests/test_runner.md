# test_runner.py

Tests for the runner ([runner.py](../src/site_monitor/runner.py)): the crawl loop (start requests → fetch → parse → follow), how a crawl is judged (success, partial or failed, and why), recorded runs for monitors and one-off parsers, browser mode, warm-up cookies, and the `run.py` entry point.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_runner.py                      # all tests (offline, about 5 seconds)
pytest tests/test_runner.py -v                   # one line per test
pytest tests/test_runner.py::[test_name]         # one test
pytest tests/test_runner.py -k assess            # tests whose name contains "assess"
```

No network and no containers. A fake website (a dict of URL → JSON, HTML or a status code) answers every request, and parser code runs through the local harness runner (the same harness as the parse container, without isolation). Recorded-run tests use a temporary data folder.

To try a real run by hand, use any built parser's entry point: `python data/parsers/<parser_id>/run.py [--<param> VALUE] [--max-pages N] [--json]`.

## Tests

### Crawl
- `test_crawl_follows_pagination_and_passes_params`: 3 API pages are followed through each page's `next` link; params reach `start_urls`; 6 items come back.
- `test_crawl_skips_duplicate_pages`: pages that link to each other (including `#fragment` variants) are each fetched once.
- `test_crawl_offsite_depth_limit`: links off the parser's own site are followed up to 2 levels and then dropped (and counted); a link back onto the original site resets the depth.
- `test_crawl_page_cap`: a 5-page listing with a 3-page limit stops at 3 and marks the cap as hit.
- `test_crawl_records_fetch_and_parse_errors`: a 503 on page 2 is recorded as a fetch error while page 1's items are kept; a page the parser can't read is recorded as a parse error.
- `test_crawl_start_error`: an exception in `start_urls` is reported and nothing is fetched.
- `test_relative_follow_urls_resolve_against_the_page`: `follow: ["item/1"]` resolves against the page it came from.

### Judging a crawl
- `test_assess_success_partial_and_cap`: a clean crawl is `success`; hitting the page cap or losing a page makes it `partial`, with the reason.
- `test_assess_failures`: a broken `start_urls` → `parse_error`; no page loaded → that page's error (e.g. `auth_expired`); no requests at all is explained; a block page with no items → `access_denied`; no items where earlier runs had some → `layout_changed`; items that all fail the schema on a first run → `validation_error`, and when all have empty keys the message says so; more than half failing the schema → `layout_changed`.
- `test_assess_empty_first_run_is_success`: a first run that finds nothing (e.g. no job postings today) is a success, not a failure.

### Recorded runs
- `test_monitor_runs_detect_changes`: the first run records 4 items with no changes; the second reports 2 added and 1 modified (a price change); a manual run doesn't move `next_run_at`.
- `test_monitor_snapshots_keep_only_requested_fields`: a monitor that asked only for `name` stores only `name` and the key field, so a price change produces no events for it; a one-off run of the same parser still returns every field.
- `test_failed_run_keeps_history_and_counts_as_attempt`: a run that suddenly finds nothing fails as `layout_changed`, saves no snapshot and no changes, keeps `last_success_at`, sets `last_run_at`, and (being scheduled) recomputes `next_run_at`.
- `test_partial_run_does_not_remove_items`: when page 2 fails, the run is `partial` and its missing items are not reported as removed.
- `test_blocked_run_marks_site`: a 403 marks the site `access_denied`; the next successful run sets it back to `ok`.
- `test_one_off_run_writes_output`: a run without a monitor writes `data/outputs/<parser_id>/<run_id>/results.json` and updates the parser's `last_run_at`.
- `test_params_merge_defaults_monitor_and_given`: parameter defaults, then the monitor's saved params, then the values given for this run, in that order of precedence; the run record keeps what was used.
- `test_monitor_lock_prevents_overlap`: a second run of the same monitor while one is in progress raises `RunLocked`; the lock is released afterwards.
- `test_unbuilt_parser_cannot_run`: a parser without a tested version can't be run.

### Browser mode and warm-up
- `test_browser_mode_uses_the_browser_sandbox`: a `browser`-mode parser fetches through the browser sandbox, and browser cookies are not left in the page given to the parser.
- `test_warmup_cookies_attach_to_matching_hosts`: cookies from a warm-up visit are added to requests for that site (including `www.`), never override cookies the parser set itself, and are not sent to other sites.

### run.py
- `test_run_py_is_written_and_cli_runs`: creating a parser writes `run.py`; running it with `--cat toys --json` prints the items as JSON and a one-line summary.
