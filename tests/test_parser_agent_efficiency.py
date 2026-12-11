import asyncio
import base64
import json
import struct
import zlib

import pytest

from site_monitor import usage
from site_monitor.agents import parser_agent as pa
from site_monitor.agents.factory import EFFORT_BETA, _with_cache_mark
from site_monitor.agents.parser_graph import redact
from site_monitor.db import parsers
from site_monitor.db import usage as usage_db
from test_parser_agent import GOOD, SCHEMA, SITE, URL, ctx_for, finish, run, site, tool, turn

# Cheaper, faster parser builds: screenshots on request, long results in pieces, finish reusing the last test, parallel tool
# calls, medium effort with a switch to high, and a record of every turn and tool call (events, transcripts).


def png(w, h) -> str:  # a real (tiny) PNG header is all png_size reads
    def chunk(kind, data): return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IEND", b"")
    return base64.b64encode(raw).decode()


def finish_last(**kw): return tool("finish", use_last_test=True, title="Shop products", summary="API parser", requested_fields=["name", "price"], **kw)


# ---- screenshots ----

def test_screenshot_only_when_asked_and_scaled(st):
    ctx = ctx_for(st)
    content, err = asyncio.run(pa.run_tool(ctx, "inspect_page", {"url": "https://shop.io/"}))
    assert not err and len(content) == 1 and content[0]["type"] == "text"
    content, _ = asyncio.run(pa.run_tool(ctx, "inspect_page", {"url": "https://shop.io/", "screenshot": True, "screenshot_scale": 0.4}))
    assert content[1]["type"] == "image"
    content, _ = asyncio.run(pa.run_tool(ctx, "inspect_page", {"url": "https://shop.io/", "screenshot": True, "screenshot_scale": 0.05}))  # clamped
    assert ctx.sandbox.discovered == [("https://shop.io/", False, 0.65), ("https://shop.io/", True, 0.4), ("https://shop.io/", True, 0.3)]


# ---- long results in pieces ----

def test_inspect_summary_then_pieces_on_request(st):
    ctx = ctx_for(st, output_chunk_tokens=25)  # pieces of 100 characters
    content, _ = asyncio.run(pa.run_tool(ctx, "inspect_page", {"url": "https://shop.io/"}))
    r = json.loads(content[0]["text"])
    assert [s["url"] for s in r["sources"]] == [URL] and r["sources"][0]["fields"] == ["id", "n", "p"] and r["text_chars"] == 15
    assert r["first"]["ref"].endswith(":src1") and len(r["first"]["text"]) == 100 and r["first"]["text"].startswith("{\n \"url\": \"https://shop.io/api")
    more = {m["ref"].split(":")[1]: m for m in r["more"]}
    assert set(more) == {"src1", "text"}
    pieces = [r["first"]["text"]]
    for _ in range(more["src1"]["parts_left"]):
        out, err = asyncio.run(pa.run_tool(ctx, "read_more", {"ref": more["src1"]["ref"]}))
        pieces.append(json.loads(out)["text"])
    detail = json.loads("".join(pieces))  # the pieces join into the whole source detail
    assert detail["url"] == URL and detail["request_headers"] == {"x-csrf": "t"} and "Lamp" in json.dumps(detail["sample"])
    out, err = asyncio.run(pa.run_tool(ctx, "read_more", {"ref": more["src1"]["ref"]}))
    assert err and "nothing more" in out
    out, _ = asyncio.run(pa.run_tool(ctx, "read_more", {"ref": more["text"]["ref"]}))
    assert json.loads(out) == {"ref": more["text"]["ref"], "parts_left": 0, "text": "Lamp Desk Chair"}


def test_fetch_json_is_capped_and_in_pieces(st):
    big = {"products": [{"id": i, "n": "x" * 150, "extra": {f"k{j}": "v" * 150 for j in range(60)}} for i in range(5)]}
    ctx = ctx_for(st, pages={URL: big}, output_chunk_tokens=1000)
    out, err = asyncio.run(pa.run_tool(ctx, "fetch", {"request": {"url": URL}}))
    r = json.loads(out)
    assert not err and r["largest_record_list"] == {"path": "$.products", "count": 5} and len(r["first"]["text"]) == 4000
    total = len(r["first"]["text"]) + sum(len(p) for p in ctx.outputs[r["more"][0]["ref"]])
    assert total <= pa.FETCH_JSON_CHARS + 100 and len(out) < 6000  # one piece now, the rest on request


# ---- finish reuses the last test ----

def count_trials(monkeypatch):
    n = {"runs": 0}
    real = pa.trial
    async def counted(*a, **kw):
        n["runs"] += 1
        return await real(*a, **kw)
    monkeypatch.setattr(pa, "trial", counted)
    return n


def test_finish_reuses_a_passing_test_without_rerunning(st, monkeypatch):
    n = count_trials(monkeypatch)
    ctx = ctx_for(st, turn(tool("test_parser", code=GOOD, output_schema=SCHEMA)), turn(finish_last()))
    out = run(ctx)
    assert out.status == "done" and n["runs"] == 1  # the test only: the whole 2-page crawl was covered
    meta = parsers.get_parser(st, out.result["parser_id"])
    assert parsers.read_source(st, meta.parser_id) == GOOD and meta.output_schema.key_fields == ["url"]
    assert sorted(p.name for p in st.path("parsers", meta.parser_id, "v1", "fixtures").iterdir()) == ["page_1.json", "page_2.json"]


@pytest.mark.parametrize("change", ["schema", "partial_test"])
def test_finish_reruns_when_the_test_is_not_enough(st, monkeypatch, change):
    n = count_trials(monkeypatch)
    test = dict(code=GOOD, output_schema=SCHEMA, **({"max_pages": 1} if change == "partial_test" else {}))  # 1 page of 2: the crawl hit the cap
    other = {"output_schema": {**SCHEMA, "fields": SCHEMA["fields"] + [{"name": "extra"}]}} if change == "schema" else {}
    out = run(ctx_for(st, turn(tool("test_parser", **test)), turn(finish_last(**other))))
    assert out.status == "done" and n["runs"] == 2


# the IMDb live build: params declared on finish with a number default; the test had run without params, i.e. with the defaults
@pytest.mark.parametrize("test_params,finish_params,runs", [({}, None, 1), ({"limit": 10}, None, 1), ({"limit": 3}, None, 1), ({}, {"limit": 3}, 2)])
def test_finish_reuse_counts_declared_defaults(st, monkeypatch, test_params, finish_params, runs):
    n = count_trials(monkeypatch)
    spec = [{"name": "limit", "type": "integer", "default": 10, "description": "how many"}]
    out = run(ctx_for(st, turn(tool("test_parser", code=GOOD, output_schema=SCHEMA, params=test_params)), turn(finish_last(params=spec, **({"test_params": finish_params} if finish_params else {})))))
    assert out.status == "done" and n["runs"] == runs  # finish checks with the test's values unless it names others
    assert parsers.get_parser(st, out.result["parser_id"]).params[0].default == "10"  # stored as text, like CLI arguments


def test_finish_without_test_or_code_is_explained(st):
    ctx = ctx_for(st)
    out, err = asyncio.run(pa.run_tool(ctx, "finish", {"use_last_test": True, "title": "x", "summary": "y"}))
    assert err and "no test_parser run" in out
    out, err = asyncio.run(pa.run_tool(ctx, "finish", {"title": "x", "summary": "y"}))
    assert err and "give code" in out


# ---- parallel tool calls ----

def test_tool_calls_in_one_turn_run_together_and_finish_runs_last(st):
    state = {"active": 0, "peak": 0}
    real = site(SITE)
    async def slow(reqs):
        state["active"] += 1; state["peak"] = max(state["peak"], state["active"])
        await asyncio.sleep(0.05)
        state["active"] -= 1
        return await real(reqs)
    ctx = ctx_for(st, turn(finish(requested_fields=["name"]), tool("fetch", request={"url": URL}), tool("fetch", request={"url": "https://shop.io/"}),
                           tool("add_note", target="site", text="public API", category="context")))
    ctx.fetch = slow
    with usage.trace(None, "request") as live, usage.step("parser_build"): out = run(ctx)
    assert out.status == "done" and state["peak"] >= 2
    names = [e.name for e in live.events if e.kind == "tool"]
    assert names[-1] == "finish" and sorted(names[:-1]) == ["add_note", "fetch", "fetch"]


# ---- effort ----

def test_raise_effort_switches_to_high_without_restarting_the_cache(st):
    ctx = ctx_for(st, turn(tool("raise_effort", reason="pagination is odd")), turn(finish()))
    with usage.trace(None, "request") as live: out = run(ctx)
    first, second = ctx.app.client.calls
    assert out.status == "done" and first["output_config"] == {"effort": "medium"} and "raise_effort" in [t["name"] for t in first["tools"]]
    msgs = second["messages"]
    assert msgs[-1] == {"role": "system", "content": [], "output_config": {"effort": "high"}}
    assert msgs[-2]["content"][-1]["text"] == "(Effort is now high: pagination is odd.)" and msgs[-2]["content"][-1].get("cache_control") == {"type": "ephemeral"}
    assert second["extra_headers"] == {"anthropic-beta": EFFORT_BETA} and "extra_headers" not in first
    assert second["output_config"] == {"effort": "medium"} and "raise_effort" not in [t["name"] for t in second["tools"]]  # top level unchanged: the cache keeps matching
    assert [(e.kind, e.detail) for e in live.events if e.kind == "effort"] == [("effort", "pagination is odd")]


def test_rejected_finish_raises_effort_once(st):
    from test_parser_agent import BROKEN
    ctx = ctx_for(st, turn(finish(code=BROKEN)), turn(finish(code=BROKEN)), turn(finish()))
    out = run(ctx)
    systems = [[m for m in c["messages"] if m["role"] == "system"] for c in ctx.app.client.calls]
    assert out.status == "done" and [len(x) for x in systems] == [0, 1, 1]  # raised after the first rejection, not again


def test_two_failed_tests_raise_effort(st):
    from test_parser_agent import BROKEN
    ctx = ctx_for(st, turn(tool("test_parser", code=BROKEN, output_schema=SCHEMA)), turn(tool("test_parser", code=BROKEN, output_schema=SCHEMA)), turn(finish()))
    run(ctx)
    assert [any(m["role"] == "system" for m in c["messages"]) for c in ctx.app.client.calls] == [False, False, True]


def test_no_raise_when_already_high(st):
    from test_parser_agent import BROKEN
    ctx = ctx_for(st, turn(finish(code=BROKEN)), turn(finish()), effort="high")
    run(ctx)
    assert all(m["role"] != "system" for c in ctx.app.client.calls for m in c["messages"]) and "raise_effort" not in [t["name"] for t in ctx.app.client.calls[0]["tools"]]


def test_cache_mark_skips_trailing_effort_message():
    msgs = [{"role": "user", "content": [{"type": "text", "text": "a"}]}, {"role": "system", "content": [], "output_config": {"effort": "high"}}]
    marked = _with_cache_mark(msgs)
    assert marked[0]["content"][0]["cache_control"] == {"type": "ephemeral"} and marked[1] == msgs[1] and "cache_control" not in msgs[0]["content"][0]


# ---- events and transcripts ----

def test_events_record_turns_and_tools(st):
    ctx = ctx_for(st, turn(tool("inspect_page", url="https://shop.io/")), turn(tool("test_parser", code=GOOD, output_schema=SCHEMA)), turn(finish_last()))
    with usage.trace(st, "request", "watch shop.io") as live, usage.step("parser_build"): run(ctx)
    ev = [(e.kind, e.name) for e in live.trace.events]
    assert ev == [("model", "parser_agent"), ("tool", "inspect_page"), ("model", "parser_agent"), ("tool", "test_parser"), ("model", "parser_agent"), ("tool", "finish")]
    inspect_ev = live.trace.events[1]
    assert inspect_ev.result_chars > 100 and inspect_ev.result_tokens_est == inspect_ev.result_chars // 4 and live.trace.events[-1].detail == "saved"
    assert live.trace.events[0].input_tokens == 1000 and live.trace.events[0].step == "parser_build"
    lines = usage.step_breakdown(live.trace)
    assert lines[0].startswith("  parser_build: 3 turns") and "inspect_page ×1" in lines[0] and "finish ×1" in lines[0]
    saved = usage_db.get_trace(st, live.trace.trace_id)
    assert len(saved.events) == 6 and "parser_build: 3 turns" in "\n".join(usage.format_table(saved))
    assert "inspect_page" in "\n".join(usage.format_events(saved))


def test_transcript_is_saved_without_images_or_credentials(st):
    ctx = ctx_for(st, turn(tool("ask_user", kind="credential", question="Session cookie?")), turn(tool("inspect_page", url="https://shop.io/", screenshot=True)), turn(finish()))
    with usage.trace(st, "request", "x") as live: run(ctx, ask=lambda q: "sid=SECRET123")
    path = st.path("transcripts", f"{live.trace.trace_id}_build.json")
    t = json.loads(path.read_text())
    text = json.dumps(t)
    assert t["outcome"] == "done" and t["mode"] == "build" and t["parser_id"].startswith("prs_") and t["turns"] == 3
    assert "SECRET123" not in text and "[credential]" in text and "aGk=" not in text and "[image]" in text


def test_transcripts_are_capped_and_can_be_turned_off(st):
    for _ in range(3): run(ctx_for(st, turn(finish()), keep_transcripts=2))
    assert len(list(st.path("transcripts").glob("*.json"))) == 2
    run(ctx_for(st, turn(finish()), save_transcripts=False, keep_transcripts=10))
    assert len(list(st.path("transcripts").glob("*.json"))) == 2


def test_redact_reports_image_sizes():
    msgs = [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": [{"type": "text", "text": "x"}, {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png(888, 585)}}]}]},
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "", "signature": "S" * 500}]}]
    out = redact(msgs, set())
    assert out[0]["content"][0]["content"][1] == {"type": "text", "text": f"[image 888x585, ~{usage.image_tokens(888, 585)} tokens]"} and "signature" not in out[1]["content"][0]
    assert msgs[0]["content"][0]["content"][1]["type"] == "image"  # the original is untouched
    assert usage.content_size([{"type": "text", "text": "abcd" * 100}, {"type": "image", "source": {"data": png(888, 585)}}]) == (400, 100 + usage.image_tokens(888, 585))
    assert usage.image_tokens(888, 585) == 692 and abs(usage.image_tokens(3000, 1000) - usage.image_tokens(1568, 523)) <= 1  # big images are downscaled first
