# test_scraper.py

Tests for the safe fetcher in [scraper.py](../src/site_monitor/scraper.py): request format, redirects checked hop by hop, size cap, retries and backoff, error classification, concurrency, and spacing requests to one host.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_scraper.py                     # all tests (offline, about a second)
pytest tests/test_scraper.py -v                  # one line per test
pytest tests/test_scraper.py::[test_name]        # one test
pytest tests/test_scraper.py -k 429              # tests whose name contains "429"
```

No real network: a fake server (`httpx.MockTransport`) answers every request, DNS is a fake resolver, and waits are recorded instead of slept. With a fake server the fetcher uses its plain httpx backend; real runs use `curl_cffi` with a Chrome TLS fingerprint (`scraping.tls_impersonate`).

## Tests

- `test_as_request_accepts_strings_and_dicts`: a URL string and a request object both work, relative URLs resolve against the page they came from, `json` is accepted as a key, and anything else is refused.
- `test_page_shape_and_json_body`: a page has `status`, parsed `json` for JSON responses, the request's `meta`, and the request itself.
- `test_headers_cookies_and_post_body_are_sent`: method, custom headers, cookies (as a `Cookie` header) and a JSON body reach the server.
- `test_redirects_are_followed_and_rechecked`: redirects are followed and `final_url` recorded; a redirect to the cloud metadata address is refused as `access_denied`.
- `test_too_many_redirects`: a redirect loop stops at `max_redirects` and fails.
- `test_post_becomes_get_after_303`: a POST answered with 303 continues as a GET.
- `test_size_cap`: a response over `max_response_size_mb` is stopped and fails as `http_error`.
- `test_429_backs_off_using_retry_after`: two 429s with `Retry-After: 7` wait 7 seconds each, then succeed.
- `test_persistent_429_is_rate_limited`: 429 after all retries → `rate_limited`.
- `test_5xx_is_retried_twice_then_fails`: a 503 is tried 3 times in total, then fails as `http_error`.
- `test_timeout_is_retried_then_classified`: repeated timeouts → `timeout`.
- `test_status_errors` (3 cases): 401 → `auth_expired`, 403 → `access_denied`, 404 → `http_error`.
- `test_private_destination_is_never_requested`: a host that resolves to a private address is refused before any request is sent.
- `test_concurrency_is_capped`: with `max_concurrent_requests: 3`, at most 3 requests run at once.
- `test_requests_to_one_host_are_spaced`: with a 5-second per-host delay, the 2nd and 3rd requests to one host wait about 5 seconds.
- `test_delay_jitter_varies_the_gap`: with a 10-second delay and ±30% jitter, the waits between requests to one host vary (7 s, then 13 s here).
- `test_mock_transport_uses_httpx_and_adds_user_agent`: the plain httpx backend sends a Chrome user agent (the `curl_cffi` backend sends Chrome's own headers instead).
- `test_request_identity_ignores_fragment_and_distinguishes_body`: `#fragment` doesn't make a URL new; a different method or body does (used to skip duplicate pages in crawls).
