# test_network_inspector.py

Tests for [network_inspector.py](../src/site_monitor/network_inspector.py): ranking the JSON a page loads (API calls and data embedded in the HTML), trimming it into a compact summary for the parser agent, and the block cooldown.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_network_inspector.py           # all tests (offline, about a second)
pytest tests/test_network_inspector.py -v        # one line per test
pytest tests/test_network_inspector.py::[test_name]   # one test
pytest tests/test_network_inspector.py -k rank   # tests whose name contains "rank"
```

No network and no containers: the browser is replaced by a fake that returns a scripted page. The real browser path is covered by the container tests in `test_sandbox.py`.

## Tests

### Trimming
- `test_shape_sample_keeps_structure_and_caps_lists_and_strings`: lists keep their first 3 entries plus a "… N more" marker, long strings are cut with their length noted, and the structure is unchanged.
- `test_clip_json`: JSON longer than the limit is cut and labelled.

### Ranking
- `test_record_lists_beat_option_lists_and_string_lists`: 10 real records outrank a 127-item `{label, value}` filter list and a long list of strings (v2's failure case).
- `test_same_site_calls_rank_above_bigger_third_party_ones`: the site's own 10-item jobs API outranks a bigger 74-item list from another domain.
- `test_noise_hosts_are_dropped`: calls to known consent and analytics hosts (cookielaw.org, google-analytics) are dropped even when they hold record lists (v2's OneTrust case).
- `test_relevant_source_outranks_bigger_unrelated_list`: for "blitz and bullet ratings" the request words are `{blitz, bullet, rating}`; a chess stats object with no record list (relevance 3) outranks a 40-item menu. Without the request words the stats object isn't offered at all.
- `test_third_party_data_api_is_still_offered`: when the only data comes from another domain (e.g. a Greenhouse jobs API behind a careers page), it is still offered, marked `same_site: false`.
- `test_query_overlap_breaks_ties`: between two equal candidates, the one sharing the page's query parameters (e.g. `city=San Diego`) wins.
- `test_base_domain`: `www.jobs.acme.io` → `acme.io`; `shop.acme.co.uk` → `acme.co.uk`.
- `test_pagination_hints`: keys like `total`, `page` and `next_cursor` are reported to help the agent spot pagination.

### Embedded data
- `test_embedded_data_is_found`: `__NEXT_DATA__`, `window.__INITIAL_STATE__` and JSON-LD blocks are extracted, and RSS/Atom feed links are resolved to absolute URLs.
- `test_summary_ranks_embedded_data_and_trims_output`: embedded job data outranks a tiny flags API; the summary gives the record path and field names, the whole page text (the parser agent hands it over in pieces), cookie *names* only (never values), JSON-LD types, other hosts seen (analytics excluded and counted in `noise_calls_dropped`), and the screenshot.
- `test_api_candidate_includes_what_is_needed_to_replay_it`: a POST API call keeps its method, request body and headers so the agent can replay it, plus pagination hints.

### Inspect and block cooldown
- `test_block_page_starts_a_cooldown`: a blocked page (403 / "Access Denied") starts a cooldown for that host; the next inspect of the same host is refused without contacting the site; other hosts are unaffected.
- `test_browser_failure_is_reported`: a browser error comes back as `{"error": ...}`.
- `test_private_urls_are_refused_before_the_browser_starts`: a local address is refused before any container starts.

### find_in_page
- `test_find_in_html_gives_selectors_and_item_container`: text inside a list item gives its CSS selector and XPath, its attributes, and the repeating item container (`ul.jobs > li.job`, 5 items) with the selector inside each item (`a`).
- `test_find_in_html_ignores_scripts_and_handles_missing_text`: matching is case-insensitive, text inside `<script>` is ignored, and missing text or empty HTML returns nothing.
