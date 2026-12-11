import asyncio
import json

import pytest

from site_monitor import runner
from site_monitor.agents.factory import load_settings
from site_monitor.db import history, monitors, parsers, sites
from site_monitor.db.models import OutputField, OutputSchema, ParserParam, Schedule
from site_monitor.runner import Crawl, RunLocked, Spec, assess, crawl, run_parser
from site_monitor.sandbox import LocalParseRunner
from site_monitor.scraper import as_request
from fakes import site

SCHEMA = OutputSchema(fields=[OutputField(name="name"), OutputField(name="price", type="number"), OutputField(name="url", type="url")], key_fields=["url"])

# JSON API with pagination: each page lists items and the URL of the next page
API_PARSER = '''
def start_urls(params): return ["https://shop.io/api?page=1&cat=" + params.get("cat", "all")]
def parse(page, params):
    d = page["json"]
    return {"items": d["items"], "follow": [d["next"]] if d.get("next") else []}
'''

# HTML crawler that follows every link it finds (for duplicate and off-site tests)
LINK_PARSER = '''
import re
def start_urls(params): return ["https://a.io/"]
def parse(page, params):
    return {"items": [], "follow": re.findall(r'href="([^"]+)"', page["text"])}
'''


def item(n, price=None): return {"name": f"item {n}", "price": price or n * 10, "url": f"https://shop.io/p/{n}"}


def shop(pages=2, per=2, prices=None, cat="all"):
    out = {}
    for p in range(1, pages + 1):
        nxt = f"https://shop.io/api?page={p + 1}&cat={cat}" if p < pages else None
        out[f"https://shop.io/api?page={p}&cat={cat}"] = {"items": [item(i, (prices or {}).get(i)) for i in range((p - 1) * per + 1, p * per + 1)], "next": nxt}
    return out


# fake website: url → JSON object, HTML string, or an int status code; anything else 404s
def do_crawl(code, pages, allowed=("shop.io",), max_pages=50, offsite=2, params=None, seen=None) -> Crawl:
    return asyncio.run(crawl(Spec(code, "site_00000001", list(allowed)), params or {}, LocalParseRunner().parse_job, site(pages, seen), max_pages, offsite))


@pytest.fixture
def settings(): return load_settings()


def built(st, code=API_PARSER, params=()):
    p = parsers.create_parser(st, "shop.io", "Shop", "all products", SCHEMA, params=list(params))
    return parsers.add_version(st, p.parser_id, code, "parser_agent")


def run(settings, st, pages, **kw): return asyncio.run(run_parser(settings, st, sandbox=LocalParseRunner(), fetch=site(pages), **kw))


# ---- crawl ----

def test_crawl_follows_pagination_and_passes_params():
    c = do_crawl(API_PARSER, shop(pages=3, cat="toys"), params={"cat": "toys"})
    assert [i["name"] for i in c.items] == [f"item {n}" for n in range(1, 7)] and len(c.pages) == 3 and c.page_items == [2, 2, 2] and not c.hit_page_cap


def test_crawl_skips_duplicate_pages():
    seen = []
    pages = {"https://a.io/": '<a href="/x">x</a><a href="/y">y</a>', "https://a.io/x": '<a href="/">home</a><a href="/y#top">y</a>', "https://a.io/y": '<a href="/x">x</a>'}
    c = do_crawl(LINK_PARSER, pages, allowed=["a.io"], seen=seen)
    assert sorted(seen) == ["https://a.io/", "https://a.io/x", "https://a.io/y"] and not c.fetch_errors


def test_crawl_offsite_depth_limit():
    seen = []
    pages = {"https://a.io/": '<a href="https://b.io/">b</a>', "https://b.io/": '<a href="https://c.io/">c</a><a href="https://b.io/more">more</a>',
             "https://b.io/more": "", "https://c.io/": '<a href="https://d.io/">d</a><a href="https://a.io/back">back</a>', "https://a.io/back": '<a href="https://e.io/">e</a>', "https://e.io/": ""}
    c = do_crawl(LINK_PARSER, pages, allowed=["a.io"], seen=seen)
    # a.io is the parser's own site (depth 0). b.io/ is depth 1; b.io/more and c.io/ are depth 2 (every off-site link adds 1); d.io would be 3, so it is dropped
    assert "https://b.io/" in seen and "https://d.io/" not in seen and c.dropped_offsite >= 1
    assert "https://a.io/back" in seen and "https://e.io/" in seen  # back on the original site resets the depth


def test_crawl_page_cap():
    c = do_crawl(API_PARSER, shop(pages=5), max_pages=3)
    assert len(c.pages) == 3 and c.hit_page_cap


def test_crawl_records_fetch_and_parse_errors():
    pages = shop(pages=2)
    pages["https://shop.io/api?page=2&cat=all"] = 503
    c = do_crawl(API_PARSER, pages)
    assert len(c.pages) == 1 and c.fetch_errors[0][1] == "http_error"
    bad = do_crawl(API_PARSER, {"https://shop.io/api?page=1&cat=all": "<html>not json</html>"})
    assert bad.parse_errors and "TypeError" in bad.parse_errors[0] and bad.page_items == [0]


def test_crawl_start_error():
    c = do_crawl("def start_urls(p): raise ValueError('no')\ndef parse(pg, p): return {}", {})
    assert "no" in c.start_error and not c.pages


def test_relative_follow_urls_resolve_against_the_page():
    pages = {"https://a.io/list/": '<a href="item/1">1</a>', "https://a.io/list/item/1": ""}
    seen = []
    do_crawl(LINK_PARSER.replace('"https://a.io/"', '"https://a.io/list/"'), pages, allowed=["a.io"], seen=seen)
    assert "https://a.io/list/item/1" in seen


# ---- assess ----

def page(text="ok"): return {"url": "https://shop.io/", "text": text}


def test_assess_success_partial_and_cap():
    assert assess(Crawl(items=[item(1)], pages=[page()], page_items=[1]), SCHEMA, False).status == "success"
    assert assess(Crawl(items=[item(1)], pages=[page()], page_items=[1], hit_page_cap=True), SCHEMA, False).status == "partial"
    v = assess(Crawl(items=[item(1)], pages=[page()], page_items=[1], fetch_errors=[("u", "http_error", "503")]), SCHEMA, False)
    assert v.status == "partial" and "failed to load" in v.message


def test_assess_failures():
    assert assess(Crawl(start_error="boom"), SCHEMA, False).error_type == "parse_error"
    assert assess(Crawl(fetch_errors=[("u", "auth_expired", "401")]), SCHEMA, True).error_type == "auth_expired"
    assert assess(Crawl(), SCHEMA, False).message == "start_urls returned no requests"
    assert assess(Crawl(pages=[page("<h1>Access Denied</h1>")], page_items=[0]), SCHEMA, True).error_type == "access_denied"
    assert assess(Crawl(pages=[page()], page_items=[0]), SCHEMA, True).error_type == "layout_changed"
    assert assess(Crawl(items=[{"name": "x", "url": "not-a-url"}], pages=[page()], page_items=[1]), SCHEMA, False).error_type == "validation_error"
    empty = assess(Crawl(items=[{"name": "x", "url": None}], pages=[page()], page_items=[1]), SCHEMA, False)
    assert empty.error_type == "validation_error" and "1 had an empty key field" in empty.message
    half_bad = [item(1)] + [{"name": "x", "url": "relative"}] * 2
    assert assess(Crawl(items=half_bad, pages=[page()], page_items=[3]), SCHEMA, False).error_type == "layout_changed"


def test_assess_empty_first_run_is_success():
    assert assess(Crawl(pages=[page()], page_items=[0]), SCHEMA, False).status == "success"


# ---- recorded runs ----

def test_monitor_runs_detect_changes(settings, st):
    p = built(st)
    m = monitors.create_monitor(st, "shop.io", "products", Schedule(cron="0 9 * * *", text="daily"), parser_id=p.parser_id)
    first = run(settings, st, shop(), parser_id=p.parser_id, monitor_id=m.monitor_id)
    assert first.run.status == "success" and first.changes == [] and first.run.items_found == 4 and first.run.pages_fetched == 2
    second = run(settings, st, shop(pages=3, prices={1: 99}), parser_id=p.parser_id, monitor_id=m.monitor_id)
    kinds = sorted((c.change_type, c.item_key) for c in second.changes)
    assert kinds == [("added", "https://shop.io/p/5"), ("added", "https://shop.io/p/6"), ("modified", "https://shop.io/p/1")]
    after = monitors.get_monitor(st, m.monitor_id)
    assert after.last_success_at and after.next_run_at == m.next_run_at  # manual runs don't move the schedule


def test_monitor_snapshots_keep_only_requested_fields(settings, st):
    p = built(st)
    m = monitors.create_monitor(st, "shop.io", "names", Schedule(cron="0 9 * * *", text="daily"), parser_id=p.parser_id, requested_fields=["name"])
    run(settings, st, shop(), parser_id=p.parser_id, monitor_id=m.monitor_id)
    second = run(settings, st, shop(prices={1: 99}), parser_id=p.parser_id, monitor_id=m.monitor_id)
    assert set(history.latest_snapshot(st, m.monitor_id).items[0].data) == {"name", "url"} and second.changes == []  # a price change is not this monitor's business
    assert set(run(settings, st, shop(), parser_id=p.parser_id).items[0]) == {"name", "price", "url"}  # one-off runs keep every field


def test_failed_run_keeps_history_and_counts_as_attempt(settings, st):
    p = built(st)
    m = monitors.create_monitor(st, "shop.io", "products", Schedule(cron="0 9 * * *", text="daily"), parser_id=p.parser_id)
    run(settings, st, shop(), parser_id=p.parser_id, monitor_id=m.monitor_id)
    ok_at = monitors.get_monitor(st, m.monitor_id).last_success_at
    res = run(settings, st, {"https://shop.io/api?page=1&cat=all": {"items": [], "next": None}}, parser_id=p.parser_id, monitor_id=m.monitor_id, trigger="scheduled")
    after = monitors.get_monitor(st, m.monitor_id)
    assert res.run.status == "failed" and res.run.error_type == "layout_changed" and res.changes == []
    assert after.last_success_at == ok_at and after.last_run_at
    assert after.next_run_at == monitors.next_run("0 9 * * *", st.timezone, after.last_run_at)  # scheduled runs recompute the next run from this one
    assert len(history.list_snapshots(st, m.monitor_id)) == 1  # failed runs save no snapshot


def test_partial_run_does_not_remove_items(settings, st):
    p = built(st)
    m = monitors.create_monitor(st, "shop.io", "products", Schedule(cron="0 9 * * *", text="daily"), parser_id=p.parser_id)
    run(settings, st, shop(pages=2), parser_id=p.parser_id, monitor_id=m.monitor_id)
    broken = shop(pages=2)
    broken["https://shop.io/api?page=2&cat=all"] = 503
    res = run(settings, st, broken, parser_id=p.parser_id, monitor_id=m.monitor_id)
    assert res.run.status == "partial" and res.changes == []


def test_blocked_run_marks_site(settings, st):
    p = built(st)
    res = run(settings, st, {"https://shop.io/api?page=1&cat=all": 403}, parser_id=p.parser_id)
    assert res.run.error_type == "access_denied" and sites.get_site(st, p.site_id).status == "access_denied"
    run(settings, st, shop(), parser_id=p.parser_id)
    assert sites.get_site(st, p.site_id).status == "ok"


def test_one_off_run_writes_output(settings, st):
    p = built(st)
    res = run(settings, st, shop(), parser_id=p.parser_id)
    saved = json.loads(res.output_path.read_text())
    assert res.output_path == st.path("outputs", p.parser_id, res.run.run_id, "results.json") and len(saved["items"]) == 4 and saved["status"] == "success"
    assert parsers.get_parser(st, p.parser_id).last_run_at


def test_params_merge_defaults_monitor_and_given(settings, st):
    p = built(st, params=[ParserParam(name="cat", default="all"), ParserParam(name="sort", default="new")])
    m = monitors.create_monitor(st, "shop.io", "toys", Schedule(cron="0 9 * * *", text="daily"), parser_id=p.parser_id, params={"cat": "toys"})
    res = run(settings, st, shop(cat="books"), parser_id=p.parser_id, monitor_id=m.monitor_id, params={"cat": "books"})
    assert res.run.params == {"cat": "books", "sort": "new"} and res.run.items_found == 4
    assert runner.resolve_params(p, {"cat": "toys"}, {}) == {"cat": "toys", "sort": "new"}


def test_monitor_lock_prevents_overlap(st):
    with runner.monitor_lock(st, "mon_00000001"):
        with pytest.raises(RunLocked):
            with runner.monitor_lock(st, "mon_00000001"): pass
    with runner.monitor_lock(st, "mon_00000001"): pass  # released


def test_unbuilt_parser_cannot_run(settings, st):
    p = parsers.create_parser(st, "shop.io", "Shop", "x", SCHEMA)
    with pytest.raises(Exception, match="no tested version"): run(settings, st, {}, parser_id=p.parser_id)


# ---- browser mode and warm-up cookies ----

class FakeBrowser(LocalParseRunner):
    def __init__(self, pages): self.pages, self.calls = pages, []

    async def browser_fetch(self, requests, site_id, engine=None, allow_private=False):
        self.calls.append([r["url"] for r in requests])
        return [dict(self.pages[r["url"]], url=r["url"], final_url=r["url"], request=r, meta=r.get("meta", {}), json_calls=[]) for r in requests]


def test_browser_mode_uses_the_browser_sandbox(settings, monkeypatch):
    monkeypatch.setattr(runner.guardrails, "acheck_url", lambda url, resolver=None: asyncio.sleep(0))
    fake = FakeBrowser({"https://shop.io/api?page=1&cat=all": {"status": 200, "headers": {}, "text": "", "json": {"items": [item(1)], "next": None}, "cookies": [{"name": "c"}]}})
    spec = Spec(API_PARSER, "site_00000001", ["shop.io"], fetch_mode="browser")
    c = asyncio.run(runner.crawl_spec(settings, spec, {}, sandbox=fake))
    assert fake.calls == [["https://shop.io/api?page=1&cat=all"]] and c.items == [item(1)] and "cookies" not in c.pages[0]


def test_warmup_cookies_attach_to_matching_hosts():
    jar = [{"name": "cf_clearance", "value": "abc", "domain": ".shop.io"}, {"name": "other", "value": "x", "domain": "elsewhere.io"}]
    reqs = runner.with_cookies([as_request("https://www.shop.io/a"), as_request({"url": "https://shop.io/b", "cookies": {"cf_clearance": "mine"}}), as_request("https://x.io/")], jar)
    assert reqs[0].cookies == {"cf_clearance": "abc"} and reqs[1].cookies == {"cf_clearance": "mine"} and reqs[2].cookies == {}


# ---- run.py ----

def test_run_py_is_written_and_cli_runs(settings, st, monkeypatch, capsys):
    p = built(st, params=[ParserParam(name="cat", default="all", description="category")])
    assert 'cli("' + p.parser_id + '"' in st.path("parsers", p.parser_id, "run.py").read_text()
    monkeypatch.setenv("SITE_MONITOR_DATA_DIR", str(st.root))
    real = runner.run_parser
    monkeypatch.setattr(runner, "run_parser", lambda *a, **kw: real(*a, sandbox=LocalParseRunner(), fetch=site(shop(cat="toys")), **kw))
    assert runner.cli(p.parser_id, ["--cat", "toys", "--json"]) == 0
    out = capsys.readouterr()
    assert len(json.loads(out.out)) == 4 and "success: 4 items from 2 page(s)" in out.err
