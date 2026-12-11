# test_storage.py

Tests for the file-storage layer in [db/](../src/site_monitor/db/): `storage.py` (JSON files, locking, safe paths), `models.py` (record validation), and the record functions in `sites.py`, `monitors.py`, `parsers.py`, `history.py`, `notes.py` and `documents.py`.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_storage.py                     # all storage tests (offline, about 5 seconds)
pytest tests/test_storage.py -v                  # same, one line per test
pytest tests/test_storage.py::[test_name]        # one test
pytest tests/test_storage.py -k notes            # tests whose name/ID contains "notes"
pytest tests/test_storage.py -k "delete or lock" # several groups
pytest "tests/test_storage.py::test_site_host_normalization[jobs.acme.io-jobs.acme.io]"   # one parametrized case (quote the brackets)
pytest tests/test_storage.py --collect-only -q   # list test IDs without running
```

No API calls and no network. Every test works in its own temporary `data/` and `attachments/` folder, so your real data is never touched. The test storage uses small limits (keep 3 runs, 2 snapshots, 3 notes of at most 40 characters, 10 KB documents) so the limits are easy to hit. A `clock` fixture makes timestamps advance one second per call so ordering tests don't need to sleep.

## Tests

### Storage core
- `test_ids_have_prefix_and_8_hex`: new IDs look like `mon_1a2b3c4d`; wrong prefixes, short IDs, non-hex IDs and unknown prefixes are rejected.
- `test_timestamps_are_utc_z`: `now()` is UTC ending in `Z`; other formats fail to parse.
- `test_missing_and_empty_files_mean_no_items`: a missing or empty collection file reads as an empty list.
- `test_write_then_read_round_trip`: records written come back equal, and the lock file is gone afterwards.
- `test_corrupt_file_is_reported_not_overwritten`: invalid JSON raises `CorruptFileError` and the file is left as it was.
- `test_wrong_file_shape_or_version_is_rejected` (3 cases): a missing `schema_version`, an unsupported version, or a bare list raises `StorageError`.
- `test_paths_cannot_escape_data_or_attachments` (3 cases): `..`, absolute paths and nested `..` are refused for both `data/` and `attachments/`.
- `test_unknown_collection_is_rejected`: only the five known collection files can be loaded.
- `test_failed_transaction_does_not_save`: an exception inside a transaction leaves the file unchanged.
- `test_stale_lock_is_cleared`: a lock file older than the stale limit is removed and the write succeeds.
- `test_held_lock_times_out`: a fresh lock held by someone else makes a write fail with `LockTimeout`.
- `test_concurrent_writers_lose_no_updates`: 4 processes × 25 increments give exactly 100, with no temp or lock files left.
- `test_storage_from_settings`: `Storage.from_settings` picks up the data folder, retention and timezone from `settings.yaml`.

### Models
- `test_invalid_records_are_rejected` (12 cases): wrong ID prefix, bad timestamp, unknown field, invalid cron, key field not in fields, no key fields, duplicate field names, unknown current version, failed run without `error_type`, site-scoped document without a site, general document with a site, unknown note category.
- `test_assignment_is_validated`: setting a field to an invalid value on an existing record fails.
- `test_every_collection_round_trips`: one record of each collection type writes and reads back equal.

### Sites
- `test_site_host_normalization` (5 cases): `www.` is removed, case and ports are ignored, other subdomains stay separate.
- `test_normalize_url_adds_scheme_and_path`: `https://` and `/` are added, the host is lowercased, the `#fragment` is dropped, the query is kept.
- `test_non_http_urls_are_rejected` (3 cases): `ftp://`, `file://` and URLs with no host raise `StorageError`.
- `test_www_and_http_variants_share_one_site`: `www.acme.io` and `http://acme.io` are one site; `jobs.acme.io` is another.

### Monitors
- `test_next_run_uses_configured_timezone`: "Fridays 8am" is 13:00 UTC in New York and 08:00 UTC in UTC.
- `test_create_monitor_links_site_and_schedules`: a new monitor gets its site, a future `next_run_at`, and no parser yet.
- `test_update_monitor_rules`: objective, URL on the same site, schedule and parser can change; a URL on another site, an uneditable field, another site's parser, or an unknown monitor fails.
- `test_manual_run_keeps_schedule_scheduled_run_moves_it`: a failed manual run sets only `last_run_at`; a successful scheduled run also sets `last_success_at` and moves `next_run_at` to the following Friday.
- `test_due_monitors_need_parser_enabled_and_due`: a monitor is due only once it has a parser, is enabled, and its time has come.

### Parsers
- `test_parser_defaults_and_files`: `allowed_domains` defaults to the site host; `meta.json`, `v1/parser.py` and the fixture file exist.
- `test_versions_and_rollback`: a new version becomes current, old versions stay readable, rollback works, unknown versions fail.
- `test_unbuilt_parser_has_no_source`: a parser with no accepted version has no source to read.
- `test_fixture_names_cannot_be_paths`: a fixture name like `../evil.py` is refused.
- `test_bad_parser_id_is_rejected`: a path-like ID is refused; an unknown ID raises `NotFound`.

### History
- `test_finish_run_sets_outcome`: a run starts as `running`; finishing as `failed` needs an `error_type`; duration is set and the error message is cut to 500 characters.
- `test_run_retention_keeps_newest_per_owner`: only the newest 3 runs per monitor are kept; a one-off run of the same parser is counted separately.
- `test_running_runs_are_not_pruned`: a run that is still `running` is never removed by retention.
- `test_snapshot_retention_and_latest_complete`: only the newest 2 snapshots are kept; the latest complete one can be found separately; file names contain no `:`.
- `test_no_snapshot_yet`: a monitor with no snapshots returns `None` and an empty list.
- `test_changes_are_filtered_and_newest_first`: changes filter by monitor and date and come back newest first; adding an empty list does nothing.

### Notes
- `test_notes_on_site_monitor_and_parser`: notes can be added to a site, monitor and parser, keeping category and parser version.
- `test_superseded_notes_are_kept_but_hidden`: a superseded note is hidden by default but still stored; a bad index fails.
- `test_note_limits`: notes that are too long, blank, or over the per-record cap are refused.
- `test_notes_need_a_site_monitor_or_parser`: notes on a run ID are refused; notes on an unknown monitor raise `NotFound`.

### Documents
- `test_documents_are_stored_unchanged` (4 cases): Markdown, PDF, PNG and JPEG files are copied byte for byte, with the right media type and send-as kind (`text`, `pdf`, `image`), and nothing else is written.
- `test_site_document_links_the_site`: a document added with a site URL is site-scoped and creates or reuses that site.
- `test_unsupported_or_large_documents_are_refused` (2 cases): a `.docx` and a file over the size limit are refused and leave nothing behind.
- `test_missing_source_file_is_refused`: a path that is not a file is refused.

### Deletes
- `test_delete_document_removes_files_and_unused_site`: the document's metadata and folder are removed, and its site goes too when nothing else uses it.
- `test_parser_in_use_cannot_be_deleted`: deleting a parser a monitor still uses raises `InUse` and keeps the parser.
- `test_delete_cascade`: deleting a monitor removes its snapshots but keeps its runs; the site stays while the parser uses it; deleting the parser then removes the parser folder and the site.
