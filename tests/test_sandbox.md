# test_sandbox.py

Tests for the sandbox: the parse harness ([sandbox/harness.py](../sandbox/harness.py)) that runs parser code, the container runner ([sandbox.py](../src/site_monitor/sandbox.py)), and the browser script ([sandbox/browser.py](../sandbox/browser.py)) used for discovery and browser-mode fetches.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_sandbox.py                     # offline harness tests only (container tests are skipped by default)
pytest tests/test_sandbox.py -m container        # only the container tests (needs podman or docker)
pytest tests/test_sandbox.py -m container -k "not browser"   # parse-container tests only (fast, about 6 seconds)
pytest tests/test_sandbox.py -m container -k zendriver       # browser tests for one engine
pytest tests/test_sandbox.py::[test_name]        # one test
```

The first container run builds the images: the parse image takes about 10 seconds, and the browser image downloads about 2 GB and takes several minutes. Images are rebuilt automatically when their Dockerfile or script changes. Browser tests start a small local website on your machine (a job list loaded from a JSON API, plus a "Load more" button) and reach it from the container through `host.containers.internal` (podman) or `host.docker.internal` (docker).

## Offline tests (harness)
- `test_start_returns_requests_with_params`: `start_urls` receives the params and can return URL strings and request objects.
- `test_parse_returns_items_and_follow_per_page`: one result per page, each with its items and follow requests.
- `test_one_bad_page_does_not_stop_the_others`: an exception on one page is reported for that page; the next page still parses.
- `test_broken_code_is_reported` (3 cases): a missing `start_urls`, a syntax error, and an error at import time come back as `ok: false` with the reason.
- `test_bad_parse_output_is_reported_per_page` (3 cases): returning a list, non-list `items`, or a follow entry that isn't a request is reported clearly.
- `test_bad_start_request_is_reported`: a start request without a `url` is reported.
- `test_local_runner_keeps_stdout_clean`: the parser's own `print()` output doesn't corrupt the JSON result.
- `test_image_hash_is_stable`: the rebuild check gives the same hash for unchanged files and different hashes for the two images.

## Container tests (`-m container`)
- `test_container_runs_parser`: parser code runs in the parse image and returns items.
- `test_container_has_no_network`: a network call inside the parse container fails ("Network is unreachable").
- `test_container_filesystem_is_read_only_except_tmp`: writing to `/tmp` works; writing anywhere else fails.
- `test_container_memory_limit`: allocating 400 MB with a 128 MB limit kills the container, reported as a `SandboxError`.
- `test_container_timeout`: an endless loop is stopped after the timeout (`SandboxTimeout`) and the container is killed.
- `test_browser_discover_captures_api_calls_and_actions` (rebrowser, zendriver): the page's GET API call is captured; clicking "Load more" triggers a POST that is captured with its request body; the visible text includes the loaded items; a screenshot is returned.
- `test_browser_screenshot_is_scaled` (rebrowser, zendriver): with `screenshot_scale=0.5` the screenshot is half the full width and height (within a pixel) and smaller in bytes.
- `test_browser_fetch_renders_pages` (rebrowser, zendriver): a GET is rendered as HTML (with the JSON calls it made and the request's `meta`); a POST request returns its JSON.
- `test_browser_blocks_private_addresses` (rebrowser, zendriver): without the test-only `allow_private` flag, a local address is refused.
- `test_browser_guard_blocks_calls_the_page_makes` (rebrowser, zendriver × guard on/off): a page served from an allowed host calls the same server by its private IP address. With the guard on, the call is blocked inside the browser and never reaches the server; the guard-off control run proves the call does reach it otherwise.
