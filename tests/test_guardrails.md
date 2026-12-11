# test_guardrails.py

Tests for [guardrails.py](../src/site_monitor/guardrails.py): the URL check that blocks local and private addresses, turning HTTP statuses and exceptions into `error_type`s, block-page detection, and the repair cap.

## How to run

Run from the project root with the venv active (`source .venv/bin/activate`).

```bash
pytest tests/test_guardrails.py                  # all tests (offline, under a second)
pytest tests/test_guardrails.py -v               # one line per test
pytest tests/test_guardrails.py::[test_name]     # one test
pytest tests/test_guardrails.py -k blocked       # tests whose name contains "blocked"
```

No network: DNS lookups are replaced by fake resolvers.

## Tests

- `test_non_public_addresses_are_blocked` (10 cases): loopback, private ranges, the cloud metadata address, IPv6 loopback, IPv6 private (`fd00:ec2::254`), IPv4-mapped IPv6, `0.0.0.0`, carrier-grade NAT, and a name that resolves to loopback are all refused.
- `test_name_resolving_to_private_address_is_blocked`: if any of a host's addresses is private, the URL is refused.
- `test_non_http_urls_are_blocked` (3 cases): `ftp://`, `file://` and a URL with no host are refused.
- `test_public_url_passes`: a public name and a public IP are allowed.
- `test_unresolvable_host_is_a_network_error`: a DNS failure becomes a network error, not a block.
- `test_classify_status` (7 cases): 200 is fine; 401 → `auth_expired`; 403 → `access_denied`, or `auth_expired` when credentials were sent; 429 → `rate_limited`; 404 and 503 → `http_error`.
- `test_redirect_to_login_with_credentials_is_auth_expired`: ending up on a login page after sending cookies means the session expired; without credentials it does not.
- `test_classify_exception`: timeouts → `timeout`, connection failures → `network`.
- `test_block_page_markers`: "Access Denied" pages are recognized; normal pages are not.
- `test_repair_only_for_fixable_failures_and_capped_per_day`: repair is allowed for `layout_changed` and `parse_error` up to 2 attempts in 24 hours (older attempts don't count), and never for auth, access, rate-limit, network or timeout failures.
