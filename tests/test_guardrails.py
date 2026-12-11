import httpx
import pytest

from site_monitor import guardrails as g

PUBLIC = lambda host: ["93.184.216.34"]


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://localhost.test/", "http://10.0.0.5/admin", "http://192.168.1.1/", "http://169.254.169.254/latest/meta-data/",
                                 "http://[::1]/", "http://[fd00:ec2::254]/", "http://[::ffff:127.0.0.1]/", "http://0.0.0.0/", "http://100.64.0.1/"])
def test_non_public_addresses_are_blocked(url):
    resolver = lambda host: ["127.0.0.1"]  # used only for names, IP literals are checked directly
    with pytest.raises(g.BlockedURL): g.check_url(url, resolver)


def test_name_resolving_to_private_address_is_blocked():
    with pytest.raises(g.BlockedURL): g.check_url("https://intranet.example.com/", lambda h: ["93.184.216.34", "10.1.2.3"])


@pytest.mark.parametrize("url", ["ftp://example.com/", "file:///etc/passwd", "https:///nohost"])
def test_non_http_urls_are_blocked(url):
    with pytest.raises(g.BlockedURL): g.check_url(url, PUBLIC)


def test_public_url_passes():
    g.check_url("https://example.com/path?q=1", PUBLIC)
    g.check_url("http://93.184.216.34/", PUBLIC)


def test_unresolvable_host_is_a_network_error():
    def fail(host): raise OSError("nodename nor servname provided")
    with pytest.raises(httpx.ConnectError): g.check_url("https://nope.invalid/", fail)


@pytest.mark.parametrize("status,creds,expected", [(200, False, None), (401, False, "auth_expired"), (403, False, "access_denied"), (403, True, "auth_expired"),
                                                   (429, False, "rate_limited"), (404, False, "http_error"), (503, False, "http_error")])
def test_classify_status(status, creds, expected):
    assert g.classify_status(status, sent_credentials=creds) == expected


def test_redirect_to_login_with_credentials_is_auth_expired():
    assert g.classify_status(200, "https://acme.io/login?next=/feed", "https://acme.io/feed", sent_credentials=True) == "auth_expired"
    assert g.classify_status(200, "https://acme.io/login?next=/feed", "https://acme.io/feed", sent_credentials=False) is None


def test_classify_exception():
    assert g.classify_exception(httpx.ReadTimeout("slow")) == "timeout" and g.classify_exception(httpx.ConnectError("refused")) == "network"


def test_block_page_markers():
    assert g.looks_blocked("<h1>Access Denied</h1> Reference #18") and not g.looks_blocked("<h1>Open positions</h1>")


def test_repair_only_for_fixable_failures_and_capped_per_day():
    at = "2026-12-02T12:00:00Z"
    assert g.repair_allowed("layout_changed", [], 2, at) and g.repair_allowed("parse_error", ["2026-12-02T11:00:00Z"], 2, at)
    assert not g.repair_allowed("layout_changed", ["2026-12-02T11:00:00Z", "2026-12-02T10:00:00Z"], 2, at)
    assert g.repair_allowed("layout_changed", ["2026-11-30T11:00:00Z", "2026-11-30T10:00:00Z"], 2, at)  # older than a day
    for err in ("auth_expired", "access_denied", "rate_limited", "network", "timeout", None): assert not g.repair_allowed(err, [], 2, at)
