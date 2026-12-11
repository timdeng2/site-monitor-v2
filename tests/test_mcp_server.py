import asyncio
import json
import sys
from urllib.parse import urlsplit

import pytest
from mcp import Client, StdioServerParameters

from site_monitor import guardrails
from site_monitor.agents.factory import App
from site_monitor.db import history, sites
from site_monitor.db import usage as usage_db
from site_monitor.mcp_server import build_server
from test_parser_agent import SITE, FakeClient, FakeSandbox, settings, site
from test_repair import OLD_SITE, setup_monitor

TOOLS = {"inspect_page", "fetch", "find_in_page", "read_more", "list_monitors", "run_now", "report"}
BLOCKED = "<html><body><h1>Access denied</h1><p>Are you a human?</p></body></html>"


# fake hostnames skip DNS; IP literals still go through the real address check (that is what the SSRF test needs)
@pytest.fixture(autouse=True)
def no_dns(monkeypatch):
    real = guardrails.acheck_url
    async def check(url, resolver=None):
        if guardrails._is_ip(urlsplit(url).hostname or ""): await real(url)
    monkeypatch.setattr(guardrails, "acheck_url", check)


def server(st, pages=None, chunk_tokens=None, **kw):
    s = settings(**({"output_chunk_tokens": chunk_tokens} if chunk_tokens else {}))
    sb = FakeSandbox()
    return build_server(App(s, client=FakeClient()), st, sandbox=sb, fetch=site({**SITE, **(pages or {})})), sb


def call(srv, name, args=None):
    async def go():
        async with Client(srv) as c: return await c.call_tool(name, args or {})
    return asyncio.run(go())


def text(result) -> str: return "\n".join(b.text for b in result.content if b.type == "text")


# ---- the tool list ----

def test_lists_exactly_the_exposed_tools(st):
    srv, _ = server(st)
    async def go():
        async with Client(srv) as c: return (await c.list_tools()).tools
    tools = {t.name: t for t in asyncio.run(go())}
    assert set(tools) == TOOLS  # parser-building tools (test_parser, finish, ask_user, ...) stay internal
    assert tools["inspect_page"].input_schema["required"] == ["url"] and "looking_for" in tools["inspect_page"].input_schema["properties"]
    assert tools["run_now"].input_schema["required"] == ["id"] and "snapshot" in tools["run_now"].description
    assert all(t.description for t in tools.values())


# ---- web discovery ----

def test_inspect_page_summary_pieces_and_no_site_records(st):
    srv, sb = server(st, chunk_tokens=25)
    async def go():
        async with Client(srv) as c:
            first = await c.call_tool("inspect_page", {"url": "https://shop.io/", "looking_for": "product names and prices"})
            ref = json.loads(text(first))["more"][0]["ref"]
            return first, await c.call_tool("read_more", {"ref": ref})
    first, more = asyncio.run(go())
    body = json.loads(text(first))
    assert not first.is_error and [b.type for b in first.content] == ["text"]  # no screenshot unless asked for
    assert body["sources"][0]["url"] == "https://shop.io/api?page=1" and body["sources"][0]["relevance"] >= 1 and body["first"]["piece"].startswith("1 of")
    assert not more.is_error and json.loads(text(more))["ref"] == body["more"][0]["ref"]  # the session keeps the pieces between calls
    assert sb.discovered == [("https://shop.io/", False, 0.65)] and sites.list_sites(st) == []  # browsing creates no records


def test_inspect_page_screenshot_is_mcp_image_content(st):
    srv, sb = server(st)
    res = call(srv, "inspect_page", {"url": "https://shop.io/", "screenshot": True, "screenshot_scale": 0.4})
    img = [b for b in res.content if b.type == "image"]
    assert len(img) == 1 and img[0].data == "aGk=" and img[0].mime_type == "image/png" and sb.discovered[0] == ("https://shop.io/", True, 0.4)


def test_find_in_page_uses_the_fetched_html(st):
    srv, _ = server(st)
    async def go():
        async with Client(srv) as c:
            await c.call_tool("fetch", {"request": "https://shop.io/"})
            return await c.call_tool("find_in_page", {"url": "https://shop.io/", "text": "Desk"})
    res = asyncio.run(go())
    assert not res.is_error and "li.p" in text(res)


def test_fetch_json_and_block_cooldown(st):
    srv, _ = server(st, pages={"https://wall.io/": BLOCKED})
    data = json.loads(text(call(srv, "fetch", {"request": "https://shop.io/api?page=1"})))
    assert data["largest_record_list"] == {"path": "$.products", "count": 2}
    async def go():
        async with Client(srv) as c: return await c.call_tool("fetch", {"request": "https://wall.io/"}), await c.call_tool("fetch", {"request": {"url": "https://wall.io/x"}})
    blocked, again = asyncio.run(go())
    assert json.loads(text(blocked))["blocked"] is True
    assert again.is_error and "cooldown" in text(again)  # the host is not contacted again


def test_private_addresses_are_refused(st):
    srv, sb = server(st)
    res = call(srv, "inspect_page", {"url": "http://127.0.0.1:8080/admin"})
    assert res.is_error and "non-public address" in text(res) and sb.discovered == []


# ---- monitors ----

def test_run_now_report_and_list_monitors(st):
    _, m = setup_monitor(st)
    srv, _ = server(st, pages=OLD_SITE)
    listed = json.loads(text(call(srv, "list_monitors")))
    assert [x["monitor_id"] for x in listed] == [m.monitor_id]
    out = text(call(srv, "run_now", {"id": m.monitor_id}))
    assert out.startswith("Run run_") and "success, 2 items" in out and "Summary:" in out
    assert history.latest_snapshot(st, m.monitor_id) is not None and usage_db.list_traces(st)[0].kind == "manual_run"
    rep = text(call(srv, "report", {"monitor_id": m.monitor_id, "since": "1h"}))
    assert rep.startswith("Report since") and "Summary:" in rep


def test_errors_are_mcp_errors(st):
    srv, _ = server(st)
    for name, args, want in (("run_now", {"id": "mon_00000000"}, "no monitor"), ("run_now", {"id": "hello"}, "not a monitor"), ("report", {"since": "yesterday-ish"}, ""),
                             ("read_more", {"ref": "o9:text"}, "nothing more")):
        res = call(srv, name, args)
        assert res.is_error and want in text(res), (name, text(res))


def test_report_with_nothing_new_needs_no_model(st):
    srv, _ = server(st)
    assert "No changes" in text(call(srv, "report", {"since": "24h"}))


# ---- the real stdio transport: spawn the server, list its tools (no network) ----

def test_stdio_server_starts_and_lists_tools(tmp_path):
    params = StdioServerParameters(command=sys.executable, args=["-m", "site_monitor.mcp_server"], env={"SITE_MONITOR_DATA_DIR": str(tmp_path / "data")})
    async def go():
        async with Client(params) as c: return {t.name for t in (await c.list_tools()).tools}
    assert asyncio.run(go()) == TOOLS
