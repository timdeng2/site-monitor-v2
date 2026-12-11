import asyncio
import logging
from types import SimpleNamespace

import pytest

from site_monitor import main as cli
from site_monitor import scheduler, usage
from site_monitor.agents.factory import App, CallRecord, ModelPrice
from site_monitor.db import history
from site_monitor.db import usage as usage_db
from site_monitor.db.storage import Storage
from site_monitor.sandbox import LocalParseRunner
from site_monitor.agents.router import RouterOutput as O
from test_main import build, w  # noqa: F401  (w is a fixture)
from test_parser_agent import FakeClient, finish, settings, site, turn
from test_repair import FIXED, NEW_SITE, OLD_SITE, go, setup_monitor

LATER = "2099-01-01T00:00:00Z"


def rec(model="claude-opus-5-5", i=100, o=10, cost=0.0): return CallRecord("parser_agent", model, i, 0, 0, o, 0.1, "end_turn", cost)


def steps(t): return {s.name: s for s in t.steps}


# ---- a typed request: router → DB agent → parser agent → first run → summarizer ----

def test_request_trace_has_every_step_and_links_the_run(w):
    w.s.debug = True
    build(w)
    [t] = usage_db.list_traces(w.st)
    by = steps(t)
    assert t.kind == "request" and t.request == "watch shop.io/api for new products"
    assert list(by) == ["router", "db_agent", "parser_build", "crawl", "retrieval", "summarizer"]  # retrieval: the search index is updated after the run
    assert (by["router"].calls, by["router"].input_tokens, by["router"].output_tokens, by["router"].models) == (1, 10, 5, ["claude-haiku-5-5"])
    assert (by["parser_build"].calls, by["parser_build"].input_tokens, by["parser_build"].output_tokens, by["parser_build"].models) == (1, 1000, 100, ["claude-opus-5-5"])
    assert by["crawl"].calls == 0 and by["crawl"].seconds >= 0 and by["summarizer"].calls == 0  # first run: "No changes" needs no model
    assert (t.total.calls, t.total.input_tokens, t.total.output_tokens) == (2, 1010, 105)
    assert t.total.cost_usd == pytest.approx((10 * 0.10 + 5 * 0.50 + 1000 * 4.00 + 100 * 20.00) / 1e6)
    run = history.list_runs(w.st)[0]
    assert t.run_ids == [run.run_id] and run.trace_id == t.trace_id
    table = w.io.text.split("Usage (request")[1]
    assert "parser_build" in table and "~cost" in table and "$0.0060" in table and "total" in table  # --debug prints the table after the run's output


def test_other_requests_share_one_trace(w):
    w.client.script(parse=[O(intent="CREATE_MONITOR", url="shop.io/api", objective="all products", other_requests=["tell me a joke"]),
                           O(intent="IRRELEVANT", clarification_question="I can monitor websites and build scrapers.")],
                    stream=[turn(finish(requested_fields=["name", "price"]))])
    w.s.handle_text("watch shop.io/api for new products, then tell me a joke")
    traces = usage_db.list_traces(w.st)
    assert len(traces) == 1 and steps(traces[0])["router"].calls == 2  # the follow-up action's router call joins the first trace


def test_no_table_without_debug(w):
    build(w)
    assert "Usage (" not in w.io.text and len(usage_db.list_traces(w.st)) == 1  # still recorded


# ---- scheduled runs ----

def test_scheduled_run_without_repair(tmp_path):
    st = Storage(tmp_path / "data", tmp_path / "attachments")
    _, m = setup_monitor(st)
    app = App(settings(), client=FakeClient())
    asyncio.run(scheduler.tick(app, st, at=LATER, sandbox=LocalParseRunner(), fetch=site(OLD_SITE)))
    [t] = usage_db.list_traces(st)
    assert t.kind == "scheduled" and t.request == m.monitor_id and "repair" not in steps(t) and t.total.calls == 0
    assert history.list_runs(st, monitor_id=m.monitor_id)[0].trace_id == t.trace_id


def test_scheduled_run_with_repair(tmp_path, caplog):
    st = Storage(tmp_path / "data", tmp_path / "attachments")
    _, m = setup_monitor(st)
    go(App(settings(), client=FakeClient()), st, m, OLD_SITE)  # baseline outside any trace: not recorded
    assert usage_db.list_traces(st) == []
    app = App(settings(), client=FakeClient(turn(finish(code=FIXED))))
    with caplog.at_level(logging.INFO, logger="site_monitor.scheduler"):
        asyncio.run(scheduler.tick(app, st, at=LATER, sandbox=LocalParseRunner(), fetch=site(NEW_SITE), debug=True))
    [t] = usage_db.list_traces(st)
    by = steps(t)
    assert t.kind == "scheduled_repair" and ["crawl", "repair", "rerun", "retrieval"] == [n for n in by if n != "summarizer"]
    assert (by["repair"].calls, by["repair"].input_tokens, by["crawl"].calls, by["rerun"].calls) == (1, 1000, 0, 0) and len(t.run_ids) == 2
    log = caplog.text
    assert "tokens in=1000" in log and "~$" in log and f"{m.monitor_id} Usage (scheduled_repair" in log  # one-line total, plus the table with --debug


def test_concurrent_traces_stay_separate():
    async def job(n):
        with usage.trace(None, "scheduled", f"m{n}") as live:
            with usage.step("repair"):
                for _ in range(n): await asyncio.to_thread(usage.record_call, rec(i=100))  # model calls run in threads, like the real agents
                await asyncio.sleep(0.01)
        return live.trace
    async def both(): return await asyncio.gather(job(1), job(3))
    a, b = asyncio.run(both())
    assert (a.total.calls, a.total.input_tokens) == (1, 100) and (b.total.calls, b.total.input_tokens) == (3, 300)
    assert usage.current() is None


# ---- timing, storage, cost ----

def test_child_steps_and_waiting_are_not_counted_twice(monkeypatch):
    clock = iter(range(0, 1000))
    monkeypatch.setattr(usage.time, "monotonic", lambda: next(clock))
    with usage.trace(None, "request") as live:         # t=0
        with usage.step("parser_build"):               # 1
            with usage.waiting(): pass                 # 2..3: 1s waiting for the user
            with usage.step("crawl"): pass             # 4..5: 1s in a child step
        # parser_build closes at 6: 5s elapsed - 1s waiting - 1s child = 3s
    by = steps(live.trace)
    assert by["parser_build"].seconds == 3 and by["crawl"].seconds == 1 and live.trace.waited_seconds == 1
    assert live.trace.total.seconds == 6  # wall time 7 - 1s waiting


def test_calls_outside_a_step_and_outside_a_trace():
    usage.record_call(rec())  # no trace: ignored
    with usage.trace(None, "request") as live: usage.record_call(rec())
    assert list(steps(live.trace)) == ["other"]


def test_retention_and_empty_traces(tmp_path):
    st = Storage(tmp_path / "data", tmp_path / "attachments", keep_traces=3)
    for i in range(5):
        with usage.trace(st, "request", f"r{i}"): usage.record_call(rec())
    with usage.trace(st, "scheduled", "nothing happened"): pass  # no run, no model call: not saved
    assert [t.request for t in usage_db.list_traces(st)] == ["r4", "r3", "r2"]
    assert usage_db.get_trace(st, usage_db.list_traces(st)[0].trace_id).request == "r4"


def test_failed_save_never_breaks_the_work(tmp_path, monkeypatch, caplog):
    st = Storage(tmp_path / "data", tmp_path / "attachments")
    def broken(store, trace): raise OSError("disk full")
    monkeypatch.setattr(usage_db, "save_trace", broken)
    with caplog.at_level(logging.WARNING, logger="site_monitor"):
        with usage.trace(st, "request", "x"): usage.record_call(rec())
    assert "could not save usage trace" in caplog.text


def test_cost_estimate():
    p = ModelPrice(input=4, cache_write=5, cache_read=0.2, output=20)
    assert p.cost(1_000_000, 0, 0, 0) == 4 and p.cost(0, 1000, 10_000, 500) == pytest.approx((1000 * 5 + 10_000 * 0.2 + 500 * 20) / 1e6)
    app = App(settings(), client=FakeClient(SimpleNamespace(content=[], stop_reason="end_turn", stop_details=None,
                                                            usage=SimpleNamespace(input_tokens=2000, output_tokens=100, cache_read_input_tokens=0, cache_creation_input_tokens=0))))
    with usage.trace(None, "request") as live: app.agent("parser_agent").create([{"role": "user", "content": "hi"}], [])
    assert live.steps["other"].cost_usd == pytest.approx((2000 * 4 + 100 * 20) / 1e6)  # rates from config/settings.yaml
    assert App(settings().model_copy(update={"pricing": {}}), client=FakeClient()).agent("router").price is None  # unknown model: no estimate


def test_usage_command(w):
    build(w)
    cli.cmd_usage(w.s, SimpleNamespace(since="7d", limit=10, id=None))
    out = w.io.text
    assert "1 traces, 2 model calls" in out and "By kind:" in out and "parser_build" in out and "claude-opus-5-5" in out and "~$" in out
    tid = usage_db.list_traces(w.st)[0].trace_id
    cli.cmd_usage(w.s, SimpleNamespace(since="7d", limit=10, id=tid))
    assert f"Usage (request, {tid})" in w.io.text and "Events:" not in w.io.text
    cli.cmd_usage(w.s, SimpleNamespace(since="7d", limit=10, id=tid, detail=True))
    out = w.io.text.split("Events:")[1]
    assert "parser_agent" in out and "finish" in out and "saved" in out and "router" in out  # every model call and tool call, in order
    assert f"Transcript: {w.st.path('transcripts', tid + '_build.json')}" in w.io.text
