import asyncio
import itertools
import json
from types import SimpleNamespace

import pytest

from site_monitor import network_inspector as ni
from site_monitor.agents.db_agent import DbResult, ParserJob
from site_monitor.agents.factory import App, load_settings
from site_monitor.agents.parser_agent import JobContext, TOOLS, make_context, run_tool
from site_monitor.agents.parser_graph import ParserGraph, run_job
from site_monitor.db import documents, monitors, notes, parsers, sites
from site_monitor.db.models import OutputSchema, Schedule
from site_monitor.sandbox import LocalParseRunner
from site_monitor.workflows import follow_up
from fakes import FakeClient, site

URL = "https://shop.io/api?page=1"
SCHEMA = {"fields": [{"name": "name"}, {"name": "price", "type": "number"}, {"name": "url", "type": "url"}], "key_fields": ["url"]}
GOOD = '''
def start_urls(params): return ["https://shop.io/api?page=1"]
def parse(page, params):
    d = page["json"]
    return {"items": [{"name": p["n"], "price": p["p"], "url": "https://shop.io/p/" + str(p["id"])} for p in d["products"]], "follow": [d["next"]] if d.get("next") else []}
'''
BROKEN = GOOD.replace('p["n"]', 'p["title"]')  # wrong key: every page fails to parse
SITE = {URL: {"products": [{"id": 1, "n": "Lamp", "p": "19.99"}, {"id": 2, "n": "Desk", "p": "120"}], "next": "https://shop.io/api?page=2"},
        "https://shop.io/api?page=2": {"products": [{"id": 3, "n": "Chair", "p": "45"}], "next": None},
        "https://shop.io/": '<html><body><ul class="list"><li class="p"><a href="/p/1">Lamp</a></li><li class="p"><a href="/p/2">Desk</a></li><li class="p"><a href="/p/3">Chair</a></li></ul></body></html>'}


# ---- fake model: scripted turns, recorded requests ----

_ids = itertools.count()
def tool(name, **inp): return {"type": "tool_use", "id": f"tu_{next(_ids)}", "name": name, "input": inp}
def say(text): return {"type": "text", "text": text}
def turn(*blocks, tokens=1000):
    stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
    return SimpleNamespace(content=list(blocks), stop_reason=stop, stop_details=None, usage=SimpleNamespace(input_tokens=tokens, output_tokens=100, cache_read_input_tokens=0, cache_creation_input_tokens=0))


class FakeSandbox(LocalParseRunner):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.discovered = []  # (url, screenshot, scale) per discover call

    async def discover(self, url, site_id, actions=None, screenshot=False, engine=None, screenshot_scale=1.0):
        self.discovered.append((url, screenshot, screenshot_scale))
        return {"ok": True, "final_url": url, "status": 200, "html": SITE["https://shop.io/"], "text": "Lamp Desk Chair",
                "json_calls": [{"url": URL, "method": "GET", "status": 200, "body": SITE[URL], "request_headers": {"x-csrf": "t"}, "request_body": None}],
                "screenshot_png_b64": "aGk=" if screenshot else None}


def last_user(call: dict) -> dict: return next(m for m in reversed(call["messages"]) if m["role"] == "user")


@pytest.fixture(autouse=True)
def no_dns(monkeypatch): monkeypatch.setattr(ni.guardrails, "acheck_url", lambda url, resolver=None: asyncio.sleep(0))


def settings(**agent):
    s = load_settings()
    return s.model_copy(update={"agents": s.agents.model_copy(update={"parser_agent": s.agents.parser_agent.model_copy(update=agent)})})


def ctx_for(st, *turns, mode="build", monitor=True, pages=SITE, job_kw=None, **agent) -> JobContext:
    app = App(settings(**agent), client=FakeClient(*turns))
    s = sites.get_or_create_site(st, "shop.io")
    mid = monitors.create_monitor(st, "shop.io/api", "all products", Schedule(cron="0 9 * * *", text="daily")).monitor_id if monitor else None
    job = ParserJob(site_id=s.site_id, url="https://shop.io/", monitor_id=mid, objective="all products with prices", **(job_kw or {}))
    return make_context(app, st, job, mode, sandbox=FakeSandbox(), fetch=site(pages))


def finish(code=GOOD, **kw): return tool("finish", **{"code": code, "title": "Shop products", "output_schema": SCHEMA, "summary": "API parser", "usage": "python run.py", **kw})


def run(ctx, ask=None): return asyncio.run(run_job(ctx, ask))


# ---- full jobs ----

def test_build_inspects_tests_notes_and_saves(st, tmp_path):
    (tmp_path / "hint.md").write_text("Prices are in the `p` field.")
    documents.ingest_document(st, str(tmp_path / "hint.md"), "guidance", site_url="shop.io")
    ctx = ctx_for(st, turn(tool("inspect_page", url="https://shop.io/")), turn(tool("test_parser", code=GOOD, output_schema=SCHEMA)),
                  turn(tool("add_note", target="parser", text="uses the public products API", category="context"), finish(requested_fields=["name", "price"])))
    out = run(ctx)
    assert out.status == "done" and out.result["items_found"] == 3 and out.steps == 3
    meta = parsers.get_parser(st, out.result["parser_id"])
    assert meta.current_version == 1 and meta.versions[0].author == "parser_agent" and meta.allowed_domains == ["shop.io"]
    vdir = st.path("parsers", meta.parser_id, "v1")
    assert (vdir / "parser.py").read_text() == GOOD and sorted(p.name for p in (vdir / "fixtures").iterdir()) == ["page_1.json", "page_2.json"]
    assert st.path("parsers", meta.parser_id, "run.py").exists()
    assert [(n.text, n.parser_version) for n in notes.get_notes(st, meta.parser_id)] == [("uses the public products API", 1)]
    m = monitors.get_monitor(st, ctx.job.monitor_id)
    assert m.parser_id == meta.parser_id and m.requested_fields == ["name", "price"]
    calls = ctx.app.client.calls
    first = calls[0]["messages"][0]["content"]
    assert first[0]["type"] == "document" and "Prices are in the" in first[0]["source"]["data"] and "TASK: build a parser" in first[-1]["text"]
    assert calls[0]["model"] == "claude-opus-5-5" and calls[0]["thinking"] == {"type": "adaptive"} and "ask_user" in [t["name"] for t in calls[0]["tools"]]
    inspect_result = calls[1]["messages"][2]["content"][0]["content"]
    assert len(inspect_result) == 1 and "shop.io/api" in inspect_result[0]["text"] and "Lamp" in inspect_result[0]["text"]  # no screenshot unless asked for
    assert ctx.sandbox.discovered == [("https://shop.io/", False, 0.65)]
    assert calls[1]["messages"][-1]["content"][-1].get("cache_control") == {"type": "ephemeral"}


def test_rejected_finish_is_explained_and_can_be_fixed(st):
    ctx = ctx_for(st, turn(finish(code=BROKEN)), turn(finish()))
    out = run(ctx)
    rejection = last_user(ctx.app.client.calls[1])["content"][0]
    assert out.status == "done" and rejection.get("is_error") and "rejected" in rejection["content"] and "KeyError" in rejection["content"]


def test_too_many_rejections_fail_the_job(st):
    out = run(ctx_for(st, *[turn(finish(code=BROKEN))] * 2, max_attempts=2))
    assert out.status == "failed" and "rejected 2 times" in out.error and parsers.list_parsers(st) == []


def test_finish_rejects_schema_and_requested_field_problems(st):
    bad_schema = dict(SCHEMA, key_fields=["sku"])
    ctx = ctx_for(st, turn(tool("finish", code=GOOD, title="x", output_schema=bad_schema, summary="s")), turn(finish(requested_fields=["colour"])), turn(finish()))
    out = run(ctx)
    msgs = ctx.app.client.calls[2]["messages"]
    assert out.status == "done" and "invalid output_schema" in msgs[2]["content"][0]["content"] and "requested_fields not in the schema" in msgs[4]["content"][0]["content"]


# ---- asking the user ----

def test_ask_user_pauses_and_resumes(st):
    ctx = ctx_for(st, turn(say("Which category?"), tool("ask_user", kind="clarify", question="Which category should I track?")), turn(finish()))
    g = ParserGraph(ctx)
    first = asyncio.run(g.start())
    assert first.status == "question" and first.question == {"kind": "clarify", "question": "Which category should I track?"}
    done = asyncio.run(g.answer("lamps only"))
    reply = ctx.app.client.calls[1]["messages"][-1]["content"][0]
    assert done.status == "done" and reply["content"] == "The user answered: lamps only" and ctx.questions_asked == 1


def test_run_job_uses_the_ask_callback(st):
    asked = []
    ctx = ctx_for(st, turn(tool("ask_user", kind="credential", question="Session cookie?")), turn(finish()))
    out = run(ctx, ask=lambda q: asked.append(q) or "sid=abc")
    assert out.status == "done" and asked == [{"kind": "credential", "question": "Session cookie?"}]


def test_question_limit(st):
    ctx = ctx_for(st, turn(tool("ask_user", kind="clarify", question="q1")), turn(tool("ask_user", kind="clarify", question="q2")), turn(finish()), max_user_questions=1)
    out = run(ctx, ask=lambda q: "a")
    assert out.status == "done" and "question limit reached" in ctx.app.client.calls[2]["messages"][-1]["content"][0]["content"]


# ---- revise and repair ----

def built(st, ctx):
    p = parsers.create_parser(st, "shop.io", "Shop", "all products", OutputSchema.model_validate(SCHEMA))
    p = parsers.add_version(st, p.parser_id, BROKEN, "parser_agent")
    monitors.update_monitor(st, ctx.job.monitor_id, parser_id=p.parser_id, requested_fields=["price"])
    return p


def test_repair_has_no_ask_user_and_saves_a_repair_version(st):
    ctx = ctx_for(st, turn(tool("ask_user", kind="clarify", question="?")), turn(finish()), mode="repair")
    p = built(st, ctx)
    ctx = make_context(ctx.app, st, ctx.job.model_copy(update={"parser_id": p.parser_id}), "repair", sandbox=ctx.sandbox, failure="layout_changed: no items", fetch=ctx.fetch)
    out = run(ctx)
    calls = ctx.app.client.calls
    assert "ask_user" not in [t["name"] for t in calls[0]["tools"]] and "not available during repair" in calls[1]["messages"][-1]["content"][0]["content"]
    assert "Failure to fix" in calls[0]["messages"][0]["content"][-1]["text"] and "Current source" in calls[0]["messages"][0]["content"][-1]["text"]
    meta = parsers.get_parser(st, p.parser_id)
    assert out.status == "done" and meta.current_version == 2 and meta.versions[-1].author == "repair"


def test_revision_must_keep_fields_monitors_use(st):
    ctx = ctx_for(st, turn(finish(code=GOOD.replace('"price": p["p"], ', ""), output_schema={"fields": [{"name": "name"}, {"name": "url", "type": "url"}], "key_fields": ["url"]})), turn(finish()), mode="revise")
    p = built(st, ctx)
    ctx = make_context(ctx.app, st, ctx.job.model_copy(update={"parser_id": p.parser_id, "request": "drop the price"}), "revise", sandbox=ctx.sandbox, fetch=ctx.fetch)
    out = run(ctx)
    assert out.status == "done" and "drops: ['price']" in last_user(ctx.app.client.calls[1])["content"][0]["content"]


# ---- limits ----

def test_turn_limit(st):
    out = run(ctx_for(st, *[turn(tool("test_parser", code=GOOD, output_schema=SCHEMA))] * 3, max_graph_steps=3))
    assert out.status == "failed" and "after 3 turns" in out.error


def test_token_budget(st):
    out = run(ctx_for(st, turn(tool("test_parser", code=GOOD, output_schema=SCHEMA), tokens=90_000), turn(finish()), max_tokens_per_job=50_000))
    assert out.status == "failed" and "tokens" in out.error


def test_agent_that_stops_talking_is_nudged_then_fails(st):
    ctx = ctx_for(st, turn(say("I think I'm done.")), turn(say("The site has no products.")))
    out = run(ctx)
    assert out.status == "failed" and "no products" in out.error and "Keep going" in ctx.app.client.calls[1]["messages"][-1]["content"][0]["text"]


# ---- individual tools ----

def call(ctx, name, **args): return asyncio.run(run_tool(ctx, name, args))


def test_test_parser_reports_counts_samples_and_pagination(st):
    out, err = call(ctx_for(st), "test_parser", code=GOOD, output_schema=SCHEMA)
    r = json.loads(out)
    assert not err and r["status"] == "success" and r["items_valid"] == 3 and r["items_per_page"] == [2, 1] and r["sample_items"][0]["price"] == 19.99
    bad, err = call(ctx_for(st), "test_parser", code=GOOD, output_schema={"fields": [], "key_fields": []})
    assert err and "invalid output_schema" in bad


def test_fetch_shows_json_shape_or_html(st):
    ctx = ctx_for(st)
    out, err = call(ctx, "fetch", request={"url": URL})
    r = json.loads(out)
    assert not err and r["largest_record_list"] == {"path": "$.products", "count": 2} and r["pagination_hints"] == {"next": "https://shop.io/api?page=2"}
    out, _ = call(ctx, "fetch", request={"url": "https://shop.io/"})
    assert '<ul class="list">' in json.loads(out)["first"]["text"] and "https://shop.io/" in ctx.html_cache


def test_fetch_block_starts_cooldown(st):
    ctx = ctx_for(st, pages={"https://shop.io/": 403})
    out, err = call(ctx, "fetch", request={"url": "https://shop.io/"})
    again, err2 = call(ctx, "fetch", request={"url": "https://shop.io/other"})
    assert err and "access_denied" in out and err2 and "cooldown" in again


def test_find_in_page_returns_item_container(st):
    ctx = ctx_for(st)
    out, err = call(ctx, "find_in_page", url="https://shop.io/", text="Desk")
    hit = json.loads(out)[0]
    assert not err and hit["item_container"]["css"] == "ul.list > li.p" and hit["item_container"]["count"] == 3 and hit["item_container"]["child_css"] == "a"


def test_add_note_for_a_new_parser_waits_until_finish(st):
    ctx = ctx_for(st)
    msg, err = call(ctx, "add_note", target="parser", text="fragile", category="caution")
    assert not err and "when you finish" in msg and ctx.pending_parser_notes == [("fragile", "caution")]
    _, err = call(ctx, "add_note", target="site", text="has a public API")
    assert not err and notes.get_notes(st, ctx.job.site_id)[0].text == "has a public API"


def test_tools_list_matches_handlers():
    assert [t["name"] for t in TOOLS] == ["inspect_page", "fetch", "find_in_page", "read_more", "test_parser", "ask_user", "add_note", "raise_effort", "finish"]


# ---- DB agent result → parser agent → first run ----

def test_follow_up_builds_then_runs_the_new_monitor(st):
    ctx = ctx_for(st, turn(finish()))
    result = DbResult(outcome="BUILD_PARSER", message="", site_id=ctx.job.site_id, monitor_id=ctx.job.monitor_id, job=ctx.job, first_run=True)
    outcome, run_res = asyncio.run(follow_up(ctx.app, st, result, sandbox=ctx.sandbox, fetch=ctx.fetch))
    assert outcome.status == "done" and run_res.run.status == "success" and run_res.run.items_found == 3 and run_res.changes == []
    assert monitors.get_monitor(st, ctx.job.monitor_id).last_success_at
