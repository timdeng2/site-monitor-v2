# test_change_detection.py

Tests for [change_detection.py](../src/site_monitor/change_detection.py): cleaning extracted items against the parser's output schema, building item keys, comparing a run with earlier snapshots, and saving snapshots and change events.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_change_detection.py            # all tests (offline, under a second)
pytest tests/test_change_detection.py -v         # one line per test
pytest tests/test_change_detection.py::[test_name]   # one test
pytest tests/test_change_detection.py -k diff    # tests whose name contains "diff"
```

No network and no API calls. The `record` tests use a temporary data folder.

## Tests

### Normalize
- `test_normalize_keeps_schema_fields_and_cleans_text`: extra fields are dropped, whitespace is collapsed, `"1,200.50"` becomes `1200.5` for a number field, missing fields become `null`, and the key comes from `key_fields`.
- `test_normalize_drops_duplicates_empty_keys_and_invalid_items`: a repeated key, an empty key, a relative URL in a `url` field, a non-boolean in a `boolean` field and a non-object are dropped and counted separately.
- `test_url_fields_resolve_dot_segments`: `url` fields resolve `../` segments, so the same page written two ways gets one key.
- `test_composite_keys`: several key fields are joined (`"Austin | Dev"`), so items that differ in any key field stay separate.

### Diff
- `test_first_run_reports_nothing`: with no earlier snapshot, nothing is reported (the first run is the starting point).
- `test_added_modified_removed`: a new item is `added`, a changed price is `modified` with `changed_fields == ["price"]`, and a missing item is `removed`.
- `test_unchanged_run_reports_nothing`: the same items in a different order produce no events.
- `test_partial_run_never_removes`: an incomplete run reports no removals, even if most items are missing.
- `test_items_missing_from_a_partial_snapshot_are_not_reported_as_added`: items absent from a partial previous snapshot but present in the last complete one are not reported as new.
- `test_newest_snapshot_wins_for_modifications`: a change already seen in the newest (partial) snapshot is not reported again.

### Record
- `test_record_saves_snapshot_and_changes`: the first run saves a snapshot with no changes; the second saves `added` and `removed` events tied to its run and becomes the latest snapshot.
- `test_failed_crawl_with_no_items_cannot_mass_remove`: an incomplete run with no items produces no removals.
