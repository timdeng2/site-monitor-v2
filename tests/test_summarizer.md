# test_summarizer.py

Tests for the summarizer ([summarizer.py](../src/site_monitor/agents/summarizer.py)): the digest code builds from stored runs, changes and snapshots; the check that every number in a summary comes from that digest; the model call with one retry and a plain fallback; and storing the summary on the run record.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_summarizer.py                  # offline tests (no API calls)
pytest tests/test_summarizer.py -m live -s       # 6 live cases: Haiku on fixed digests, no websites (under a cent)
pytest tests/test_summarizer.py -m live --repeat 3   # check consistency
```

The summarizer reads only stored records, so it needs no websites: offline tests use a fake model; live tests send hand-written digests to the real model and check the wording.

## Offline tests

- `test_run_digest_has_labels_and_before_after_values`: a run's digest names items by their label (e.g. "Lamp"), gives `[before, after]` for changed fields (price 19.99 → 17.5), the values of added items, and the label of removed items (taken from the earlier snapshot).
- `test_items_sharing_a_label_keep_their_keys`: two items labelled "magnuscarlsen" keep their keys (`magnuscarlsen | blitz`), so the summary can tell them apart.
- `test_label_falls_back_to_key_and_long_text_is_clipped`: items without a title/name use their key; long text is cut.
- `test_digest_is_capped`: 150 changes → 100 in the digest plus `more_changes: 50`.
- `test_failed_run_is_news_without_changes`: a failed run (no changes) still needs a summary, with its error type.
- `test_period_digest_groups_monitors_and_lists_problem_runs`: a period report groups changes per monitor and lists failed runs.
- `test_numbers_must_come_from_the_digest`: numbers from the records and before/after differences pass; small counts pass; thousands separators are handled; parts of timestamps justify whole numbers (dates, times) but not decimals; numbers inside IDs and URLs never count.
- `test_no_news_needs_no_model`: nothing changed and nothing failed → "No changes" with no model call.
- `test_grounded_summary_is_used`: a summary whose numbers all check out is used as written.
- `test_invented_number_is_retried_then_falls_back`: an invented price is sent back once; a corrected answer is used; a second invented answer falls back to a plain listing ("Lamp: price 19.99 → 17.5").
- `test_model_error_falls_back`: if the model call fails, the plain listing (including the failure) is used.
- `test_summarize_run_stores_summary_on_the_run`: the summary is saved on the run record.
- `test_repair_is_described`: successful, failed and skipped repairs are described in plain words for the digest.

## Live tests (`-m live`)

`test_live_summaries` (6 cases), each must come from the model (grounded) and pass a wording check:
- `rating change`: mentions both 3344 and 3351 and "blitz".
- `new items`: names both new job postings.
- `real removal`: says the posting was removed.
- `failed run`: reports the failure (blocked) in `failures` and never claims anything was removed.
- `partial run`: says the run was incomplete.
- `many changes`: mentions the total (45) or how many were left out (42).
