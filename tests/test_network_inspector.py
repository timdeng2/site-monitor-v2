import asyncio
import json

import pytest

from site_monitor import network_inspector as ni
from site_monitor.agents.factory import load_settings

JOBS = [{"id": i, "title": f"Job {i}", "teamId": "t1", "location": "SF"} for i in range(10)]
OPTIONS = [{"label": f"City {i}", "value": f"City {i}"} for i in range(127)]  # v2: a filter dropdown that outranked real postings
CONSENT = [{"id": i, "name": f"cookie {i}", "host": "x", "category": "ads"} for i in range(74)]  # v2: OneTrust cookie catalog


def call(url, body, method="GET", **kw): return {"url": url, "method": method, "status": 200, "body": body, "request_headers": {"x-csrf-token": "abc"}, "request_body": None, **kw}


# ---- truncation ----

def test_shape_sample_keeps_structure_and_caps_lists_and_strings():
    out = ni.shape_sample({"jobs": JOBS, "note": "x" * 500, "n": 3})
    assert len(out["jobs"]) == 4 and out["jobs"][-1] == "… 7 more" and out["jobs"][0] == JOBS[0] and out["note"].endswith("(500 chars)") and out["n"] == 3


def test_clip_json():
    assert ni.clip_json({"a": 1}, 100) == '{"a": 1}' and "truncated" in ni.clip_json({"a": "x" * 500}, 50)


# ---- ranking ----

def test_record_lists_beat_option_lists_and_string_lists():
    score, arr, path = ni.find_largest_array({"filters": {"city": OPTIONS}, "tags": ["a"] * 500, "data": {"postings": JOBS}})
    assert score == 10 and path == "$.data.postings" and arr is JOBS


def test_same_site_calls_rank_above_bigger_third_party_ones():
    ranked = ni.rank_candidates([{"source": "api", "kind": "xhr/fetch", **call("https://cdn.partner.io/consent.json", {"cookies": CONSENT})},
                                 {"source": "api", "kind": "xhr/fetch", **call("https://api.acme.io/jobs", {"jobs": JOBS})}], "https://www.acme.io/careers")
    assert [c["url"] for c in ranked] == ["https://api.acme.io/jobs", "https://cdn.partner.io/consent.json"] and ranked[0]["same_site"]


def test_noise_hosts_are_dropped():
    ranked = ni.rank_candidates([{"source": "api", "kind": "xhr/fetch", **call("https://cdn.cookielaw.org/consent.json", {"cookies": CONSENT})},
                                 {"source": "api", "kind": "xhr/fetch", **call("https://www.google-analytics.com/g/collect", {"events": JOBS})},
                                 {"source": "api", "kind": "xhr/fetch", **call("https://api.acme.io/jobs", {"jobs": JOBS})}], "https://www.acme.io/careers")
    assert [c["url"] for c in ranked] == ["https://api.acme.io/jobs"]


def test_relevant_source_outranks_bigger_unrelated_list():
    stats = {"chess_blitz": {"last": {"rating": 3344}}, "chess_bullet": {"last": {"rating": 3282}}}  # no record list at all
    menu = {"menu": [{"id": i, "label": f"m{i}", "href": f"/m{i}"} for i in range(40)]}
    cands = [{"source": "api", "kind": "xhr/fetch", **call("https://www.chess.com/callback/menu", menu)}, {"source": "api", "kind": "xhr/fetch", **call("https://www.chess.com/callback/stats", stats)}]
    words = ni.request_words("Track https://www.chess.com/member/magnuscarlsen blitz and bullet ratings daily")
    assert words == {"blitz", "bullet", "rating"}
    ranked = ni.rank_candidates(cands, "https://www.chess.com/member/magnuscarlsen", words)
    assert [c["url"].rsplit("/", 1)[1] for c in ranked] == ["stats", "menu"] and ranked[0]["relevance"] == 3 and ranked[0]["item_count"] == 0
    assert [c["url"].rsplit("/", 1)[1] for c in ni.rank_candidates(cands, "https://www.chess.com/member/magnuscarlsen")] == ["menu"]  # without the request, a stats object has no records


def test_third_party_data_api_is_still_offered():
    ranked = ni.rank_candidates([{"source": "api", "kind": "xhr/fetch", **call("https://boards-api.greenhouse.io/v1/boards/acme/jobs", {"jobs": JOBS})}], "https://acme.io/careers")
    assert ranked and not ranked[0]["same_site"]


def test_query_overlap_breaks_ties():
    page = "https://jobs.acme.io/search?city=San+Diego&level=entry"
    ranked = ni.rank_candidates([{"source": "api", "kind": "xhr/fetch", **call("https://jobs.acme.io/api/similar?id=4", {"jobs": JOBS})},
                                 {"source": "api", "kind": "xhr/fetch", **call("https://jobs.acme.io/api/search?city=San+Diego&level=entry", {"jobs": JOBS})}], page)
    assert ranked[0]["url"].endswith("level=entry")


def test_base_domain():
    assert ni.base_domain("www.jobs.acme.io") == "acme.io" and ni.base_domain("shop.acme.co.uk") == "acme.co.uk"


def test_pagination_hints():
    assert ni.pagination_hints({"meta": {"total": 120, "page": 1, "next_cursor": None}, "items": []}) == {"total": 120, "page": 1, "next_cursor": None}


# ---- embedded data ----

HTML = f"""<html><head>
<link rel="alternate" type="application/rss+xml" href="/feed.xml?x=1&amp;y=2">
<script type="application/ld+json">{json.dumps({"@context": "https://schema.org", "@graph": [{"@type": "JobPosting", "title": "Job 1"}, {"@type": "Organization"}]})}</script>
<script id="__NEXT_DATA__" type="application/json">{json.dumps({"props": {"pageProps": {"jobs": JOBS}}})}</script>
<script>window.__INITIAL_STATE__ = {json.dumps({"cart": {"items": JOBS[:3]}})};</script>
</head><body>hi</body></html>"""


def test_embedded_data_is_found():
    emb = ni.embedded_data(HTML, "https://acme.io/careers")
    kinds = {c["kind"] for c in emb["candidates"]}
    assert kinds == {"__NEXT_DATA__", "window.__INITIAL_STATE__", "json-ld"} and emb["feeds"] == [{"type": "rss", "url": "https://acme.io/feed.xml?x=1&y=2"}]


def test_summary_ranks_embedded_data_and_trims_output():
    discovered = {"final_url": "https://acme.io/careers", "status": 200, "html": HTML, "text": "Open roles " * 1000, "cookies": [{"name": "sid", "value": "secret"}],
                  "json_calls": [call("https://api.acme.io/flags", {"flags": ["a", "b"]}), call("https://www.google-analytics.com/collect", {"ok": True})], "screenshot_png_b64": "PNG"}
    s = ni.summarize(discovered, "https://acme.io/careers")
    top = s["candidates"][0]
    assert top["source"] == "__NEXT_DATA__" and top["item_count"] == 10 and top["array_path"] == "$.props.pageProps.jobs" and top["record_fields"] == ["id", "location", "teamId", "title"]
    assert len(s["text"]) == 11000 and s["cookies"] == ["sid"] and "secret" not in json.dumps(s) and s["json_ld_types"] == ["JobPosting", "Organization"]
    assert s["noise_calls_dropped"] == 1 and "www.google-analytics.com" not in s["other_json_hosts"] and not s["blocked"] and s["screenshot_png_b64"] == "PNG"


def test_api_candidate_includes_what_is_needed_to_replay_it():
    discovered = {"final_url": "https://acme.io/jobs", "html": "", "text": "", "json_calls": [call("https://acme.io/graphql", {"data": {"jobs": JOBS}, "total": 10}, method="POST",
                                                                                               request_body='{"query": "{ jobs { id } }"}')]}
    top = ni.summarize(discovered, "https://acme.io/jobs")["candidates"][0]
    assert top["method"] == "POST" and top["request_body"].startswith('{"query"') and top["request_headers"] == {"x-csrf-token": "abc"} and top["pagination_hints"] == {"total": 10}


# ---- inspect + block cooldown ----

class FakeBrowser:
    def __init__(self, result): self.result, self.calls = result, 0

    async def discover(self, url, site_id, actions=None, screenshot=False, engine=None, screenshot_scale=1.0):
        self.calls += 1
        return self.result


def test_block_page_starts_a_cooldown(st, monkeypatch):
    monkeypatch.setattr(ni.guardrails, "acheck_url", lambda url, resolver=None: asyncio.sleep(0))
    fake = FakeBrowser({"ok": True, "final_url": "https://tesla.io/careers", "status": 403, "html": "", "text": "Access Denied", "json_calls": []})
    first = asyncio.run(ni.inspect(load_settings(), st, "https://tesla.io/careers", "site_00000001", fake))
    assert first["blocked"] and first["cooldown_until"]
    second = asyncio.run(ni.inspect(load_settings(), st, "https://tesla.io/other", "site_00000001", fake))
    assert "block cooldown" in second["error"] and fake.calls == 1  # the site was not contacted again
    assert ni.cooldown_until(st, "https://other.io/") is None


def test_browser_failure_is_reported(st, monkeypatch):
    monkeypatch.setattr(ni.guardrails, "acheck_url", lambda url, resolver=None: asyncio.sleep(0))
    out = asyncio.run(ni.inspect(load_settings(), st, "https://acme.io/", "site_00000001", FakeBrowser({"ok": False, "error": "timeout"})))
    assert out == {"error": "timeout"}


def test_private_urls_are_refused_before_the_browser_starts(st):
    fake = FakeBrowser({"ok": True})
    with pytest.raises(Exception, match="non-public"): asyncio.run(ni.inspect(load_settings(), st, "http://127.0.0.1:8080/", "site_00000001", fake))
    assert fake.calls == 0


# ---- find_in_page ----

LIST = '<html><body><div id="main"><ul class="jobs">' + "".join(f'<li class="job"><a href="/j/{i}" title="Job {i}">Job {i}</a><span class="loc">SF</span></li>' for i in range(5)) + "</ul></div><script>var x = 'Job 3';</script></body></html>"


def test_find_in_html_gives_selectors_and_item_container():
    hit = ni.find_in_html(LIST, "job 3")[0]
    assert hit["css"] == "div#main > ul.jobs > li.job:nth-of-type(4) > a" and hit["xpath"].endswith("li[4]/a") and hit["attributes"]["href"] == "/j/3"
    assert hit["item_container"] == {**hit["item_container"], "css": "div#main > ul.jobs > li.job", "count": 5, "child_css": "a"}


def test_find_in_html_ignores_scripts_and_handles_missing_text():
    assert len(ni.find_in_html(LIST, "Job 3")) == 1 and ni.find_in_html(LIST, "Astronaut") == [] and ni.find_in_html("", "x") == []
