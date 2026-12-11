import asyncio
import json

import httpx
import pytest

from site_monitor.agents.factory import load_settings
from site_monitor.scraper import Fetcher, Request, as_request

PUBLIC = lambda host: ["93.184.216.34"]


def settings(**scraping):
    s = load_settings()
    return s.model_copy(update={"scraping": s.scraping.model_copy(update={"per_host_delay_seconds": 0, "delay_jitter": 0, **scraping})})


# runs `fetch_many` against a fake server; handler(request) -> httpx.Response
def run(handler, reqs, sleeps=None, resolver=PUBLIC, **scraping):
    async def go():
        async def fake_sleep(s): sleeps.append(s) if sleeps is not None else None
        async with Fetcher(settings(**scraping), transport=httpx.MockTransport(handler), resolver=resolver, sleep=fake_sleep) as f:
            return await f.fetch_many([as_request(r) for r in reqs])
    return asyncio.run(go())


def test_as_request_accepts_strings_and_dicts():
    assert as_request("https://a.io/x").method == "GET"
    r = as_request({"url": "/api", "method": "POST", "json": {"q": 1}, "meta": {"kind": "list"}}, base_url="https://a.io/jobs")
    assert r.url == "https://a.io/api" and r.json_body == {"q": 1} and r.meta == {"kind": "list"}
    with pytest.raises(ValueError): as_request(42)


def test_page_shape_and_json_body():
    res = run(lambda req: httpx.Response(200, json={"jobs": [1, 2]}), [{"url": "https://a.io/api", "meta": {"k": 1}}])[0]
    assert res.ok and res.page["json"] == {"jobs": [1, 2]} and res.page["status"] == 200 and res.page["meta"] == {"k": 1} and res.page["request"]["url"] == "https://a.io/api"


def test_headers_cookies_and_post_body_are_sent():
    seen = {}
    def handler(req):
        seen.update(method=req.method, cookie=req.headers.get("cookie"), auth=req.headers.get("x-token"), body=req.content)
        return httpx.Response(200, text="ok")
    run(handler, [{"url": "https://a.io/api", "method": "POST", "headers": {"x-token": "t"}, "cookies": {"sid": "abc"}, "json": {"q": 1}}])
    assert seen["method"] == "POST" and seen["cookie"] == "sid=abc" and seen["auth"] == "t" and json.loads(seen["body"]) == {"q": 1}


def test_redirects_are_followed_and_rechecked():
    def handler(req):
        if req.url.path == "/start": return httpx.Response(302, headers={"location": "/end"})
        return httpx.Response(200, text="done")
    res = run(handler, ["https://a.io/start"])[0]
    assert res.ok and res.page["final_url"] == "https://a.io/end"
    res = run(lambda req: httpx.Response(302, headers={"location": "http://169.254.169.254/latest"}), ["https://a.io/start"])[0]
    assert res.error_type == "access_denied" and "URL guard" in res.error


def test_too_many_redirects():
    res = run(lambda req: httpx.Response(302, headers={"location": "/again"}), ["https://a.io/start"], max_redirects=2)[0]
    assert not res.ok and res.error_type == "network"


def test_post_becomes_get_after_303():
    methods = []
    def handler(req):
        methods.append(req.method)
        return httpx.Response(303, headers={"location": "/result"}) if req.url.path == "/form" else httpx.Response(200)
    run(handler, [{"url": "https://a.io/form", "method": "POST", "data": {"a": "1"}}])
    assert methods == ["POST", "GET"]


def test_size_cap():
    res = run(lambda req: httpx.Response(200, content=b"x" * 3_000_000), ["https://a.io/big"], max_response_size_mb=1)[0]
    assert res.error_type == "http_error" and "larger than" in res.error


def test_429_backs_off_using_retry_after():
    calls, sleeps = [], []
    def handler(req):
        calls.append(1)
        return httpx.Response(429, headers={"retry-after": "7"}) if len(calls) < 3 else httpx.Response(200)
    assert run(handler, ["https://a.io/x"], sleeps)[0].ok and sleeps == [7, 7] and len(calls) == 3


def test_persistent_429_is_rate_limited():
    assert run(lambda req: httpx.Response(429), ["https://a.io/x"], [])[0].error_type == "rate_limited"


def test_5xx_is_retried_twice_then_fails():
    calls = []
    def handler(req):
        calls.append(1)
        return httpx.Response(503)
    res = run(handler, ["https://a.io/x"], [])[0]
    assert res.error_type == "http_error" and len(calls) == 3


def test_timeout_is_retried_then_classified():
    def handler(req): raise httpx.ReadTimeout("slow", request=req)
    assert run(handler, ["https://a.io/x"], [])[0].error_type == "timeout"


@pytest.mark.parametrize("status,expected", [(401, "auth_expired"), (403, "access_denied"), (404, "http_error")])
def test_status_errors(status, expected):
    assert run(lambda req: httpx.Response(status), ["https://a.io/x"])[0].error_type == expected


def test_private_destination_is_never_requested():
    called = []
    res = run(lambda req: called.append(1) or httpx.Response(200), ["https://intranet.acme.io/"], resolver=lambda h: ["10.0.0.1"])[0]
    assert res.error_type == "access_denied" and called == []


def test_concurrency_is_capped():
    active, peak = [0], [0]
    async def handler(req):
        active[0] += 1; peak[0] = max(peak[0], active[0])
        await asyncio.sleep(0.01)
        active[0] -= 1
        return httpx.Response(200)
    run(handler, [f"https://h{i}.io/" for i in range(10)], max_concurrent_requests=3)
    assert peak[0] == 3


def test_requests_to_one_host_are_spaced():
    sleeps = []
    run(lambda req: httpx.Response(200), [f"https://a.io/{i}" for i in range(3)], sleeps, per_host_delay_seconds=5)
    assert len(sleeps) == 2 and all(4 < s <= 5 for s in sleeps)


def test_delay_jitter_varies_the_gap():
    async def go():
        sleeps, picks = [], iter([0.7, 1.3, 1.0])  # one draw per request
        async def fake_sleep(x): sleeps.append(x)
        f = Fetcher(settings(per_host_delay_seconds=10, delay_jitter=0.3), transport=httpx.MockTransport(lambda r: httpx.Response(200)), resolver=PUBLIC, sleep=fake_sleep,
                    rand=lambda a, b: next(picks))
        async with f: await f.fetch_many([as_request(f"https://a.io/{i}") for i in range(3)])
        return sleeps
    sleeps = asyncio.run(go())
    assert len(sleeps) == 2 and 6 < sleeps[0] <= 7 and 12 < sleeps[1] <= 13  # 10s × 0.7, then 10s × 1.3


def test_mock_transport_uses_httpx_and_adds_user_agent():
    seen = []
    run(lambda req: seen.append(req.headers.get("user-agent")) or httpx.Response(200), ["https://a.io/"])
    assert seen and "Chrome" in seen[0]


def test_request_identity_ignores_fragment_and_distinguishes_body():
    a, b = Request(url="https://a.io/x#top"), Request(url="https://a.io/x")
    assert a.identity() == b.identity() != Request(url="https://a.io/x", method="POST", json_body={"p": 2}).identity()
