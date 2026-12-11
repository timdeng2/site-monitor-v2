import asyncio
from collections import Counter
from types import SimpleNamespace

import pytest

from site_monitor import network_inspector as ni, runner, scheduler, usage
from site_monitor.agents.db_agent import confirm_request, handle
from site_monitor.agents.factory import App
from site_monitor.agents.router import RouterOutput, route
from site_monitor.db import history, monitors, notes, parsers, sites
from site_monitor.db.storage import Storage
from site_monitor.workflows import follow_up
from test_parser_agent import GOOD, SCHEMA, FakeSandbox, finish, settings, site, turn

O = RouterOutput
LATER = "2099-01-01T00:00:00Z"
USAGE = SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0)


# scripted model with one reply queue per kind of call: parse (router and DB agent judgments), create (DB agent query
# loop), stream (parser agent); a test fails loudly if a call happens that wasn't scripted
class ScriptedClient:
    def __init__(self, parse=(), create=(), stream=()):
        self.queues = {"parse": list(parse), "create": list(create), "stream": list(stream)}
        self.calls = {"parse": 0, "create": 0, "stream": 0}
        self.messages = SimpleNamespace(parse=lambda **kw: self._next("parse", kw), create=lambda **kw: self._next("create", kw), stream=self._stream)

    def _next(self, kind, kw):
        self.calls[kind] += 1
        if not self.queues[kind]: raise AssertionError(f"unscripted {kind} call #{self.calls[kind]}")
        r = self.queues[kind].pop(0)
        return SimpleNamespace(stop_reason="end_turn", parsed_output=r, usage=USAGE, stop_details=None) if kind == "parse" else r

    def _stream(self, **kw):
        resp = self._next("stream", kw)
        class S:
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def get_final_message(s): return resp
        return S()

    def script(self, parse=(), create=(), stream=()):
        for k, v in (("parse", parse), ("create", create), ("stream", stream)): self.queues[k] += list(v)

    def done(self) -> bool: return not any(self.queues.values())


def text(t): return SimpleNamespace(stop_reason="end_turn", usage=USAGE, content=[SimpleNamespace(type="text", text=t)])
def calls(name, **args): return SimpleNamespace(stop_reason="tool_use", usage=USAGE, content=[SimpleNamespace(type="tool_use", id=f"q_{name}", name=name, input=args)])


# a shop whose catalogue the test changes over time
class Shop:
    def __init__(self): self.products, self.status = [{"id": 1, "n": "Lamp", "p": "19.99"}, {"id": 2, "n": "Desk", "p": "120"}], None
    def pages(self): return {"https://shop.io/api?page=1": self.status or {"products": self.products, "next": None}}
    def fetch(self):
        async def f(reqs): return await site(self.pages())(reqs)
        return f


@pytest.fixture(autouse=True)
def no_dns(monkeypatch): monkeypatch.setattr(ni.guardrails, "acheck_url", lambda url, resolver=None: asyncio.sleep(0))


@pytest.fixture
def world(tmp_path):
    client, shop = ScriptedClient(), Shop()
    app, st = App(settings(), client=client), Storage(tmp_path / "data", tmp_path / "attachments")
    w = SimpleNamespace(app=app, st=st, client=client, shop=shop, sandbox=FakeSandbox())
    w.ask = lambda prompt: handle(app, st, route(app, prompt))
    w.follow = lambda res: asyncio.run(follow_up(app, st, res, sandbox=w.sandbox, fetch=shop.fetch()))
    w.tick = lambda: asyncio.run(scheduler.tick(app, st, at=LATER, sandbox=w.sandbox, fetch=shop.fetch()))
    return w


def create_monitor(w) -> str:
    w.client.script(parse=[O(intent="CREATE_MONITOR", url="shop.io/api", objective="all products")], stream=[turn(finish(requested_fields=["name", "price"]))])
    res = w.ask("Watch shop.io/api for new products")
    outcome, first = w.follow(res)
    assert res.outcome == "BUILD_PARSER" and outcome.status == "done" and first.run.status == "success"
    return res.monitor_id


# ---- A: create → build → first run → changes → question ----

def test_create_watch_changes_and_ask(world, caplog):
    w = world
    with caplog.at_level("INFO", logger="site_monitor.llm"), usage.trace(None, "request") as live: mid = create_monitor(w)
    made = Counter(e.name for e in live.events if e.kind == "model")
    assert set(made) == {"router", "parser_agent"} and made["parser_agent"] == 1 and live.steps["parser_build"].models == ["claude-opus-5-5"]  # every model call is recorded
    assert any(r.message.startswith("router claude-haiku-5-5: in=") for r in caplog.records)  # and logged
    assert history.latest_snapshot(w.st, mid).items and history.list_changes(w.st, monitor_id=mid) == []  # first run is the starting point
    w.shop.products = w.shop.products + [{"id": 3, "n": "Chair", "p": "45"}]
    w.shop.products[0] = dict(w.shop.products[0], p="17.50")
    res = w.tick()[mid]
    assert sorted((c.change_type, c.item_key) for c in res.run.changes) == [("added", "https://shop.io/p/3"), ("modified", "https://shop.io/p/1")]
    w.client.script(parse=[O(intent="QUERY", question="What changed on the shop?")], create=[calls("list_changes", monitor_id=mid), text("A Chair was added and the Lamp dropped to 17.50.")])
    ans = w.ask("What changed on the shop?")
    assert ans.outcome == "ANSWER" and "Chair" in ans.answer and w.client.done()


# ---- B: breakage → repair → history continues ----

def test_layout_change_repair_keeps_history(world):
    w = world
    mid = create_monitor(w)
    w.shop.products = [{"id": 1, "title": "Lamp", "p": "19.99"}, {"id": 2, "title": "Desk", "p": "120"}, {"id": 3, "title": "Chair", "p": "45"}]
    w.client.script(stream=[turn(finish(code=GOOD.replace('p["n"]', 'p["title"]')))])
    res = w.tick()[mid]
    assert res.repaired and res.run.run.parser_version == 2 and [c.change_type for c in res.run.changes] == ["added"]
    runs = history.list_runs(w.st, monitor_id=mid)
    assert [r.status for r in runs] == ["success", "failed", "success"] and w.client.done()


# ---- C: failures that must not do damage ----

def test_failures_do_not_cause_false_removals_or_repairs(world):
    w = world
    mid = create_monitor(w)
    baseline = len(history.latest_snapshot(w.st, mid).items)
    w.shop.status = 403  # bot wall
    blocked = w.tick()[mid]
    assert blocked.run.run.error_type == "access_denied" and blocked.repair is None and sites.get_site(w.st, monitors.get_monitor(w.st, mid).site_id).status == "access_denied"
    w.shop.status = 401  # session expired
    assert w.tick()[mid].run.run.error_type == "auth_expired"
    w.shop.status = None
    w.shop.products = []  # empty catalogue: looks like breakage; the repair agent fails (nothing scripted), nothing is removed
    empty = w.tick()[mid]
    assert empty.run.run.error_type == "layout_changed" and empty.repair.status == "failed"
    assert history.list_changes(w.st, monitor_id=mid) == [] and len(history.latest_snapshot(w.st, mid).items) == baseline


# ---- D: one-off parser: build → run → revise → run → roll back ----

def test_one_off_parser_lifecycle(world):
    w = world
    w.client.script(parse=[O(intent="CREATE_PARSER", url="shop.io/api", objective="product names and prices")], stream=[turn(finish())])
    res = w.ask("make me a script for shop.io/api product names and prices")
    outcome, _ = w.follow(res)
    pid = outcome.result["parser_id"]
    v1 = asyncio.run(runner.run_parser(w.app.settings, w.st, pid, sandbox=w.sandbox, fetch=w.shop.fetch()))
    assert v1.output_path.exists() and set(v1.items[0]) == {"name", "price", "url"}
    with_id = GOOD.replace('"url": "https://shop.io/p/" + str(p["id"])', '"url": "https://shop.io/p/" + str(p["id"]), "sku": str(p["id"])')
    schema2 = dict(SCHEMA, fields=SCHEMA["fields"] + [{"name": "sku"}])
    w.client.script(parse=[O(intent="REVISE_PARSER", parser_ref=pid, request="also return the product id as sku")], stream=[turn(finish(code=with_id, output_schema=schema2))])
    outcome, _ = w.follow(w.ask(f"revise {pid} to also return the product id as sku"))
    assert outcome.status == "done" and parsers.get_parser(w.st, pid).current_version == 2
    v2 = asyncio.run(runner.run_parser(w.app.settings, w.st, pid, sandbox=w.sandbox, fetch=w.shop.fetch()))
    assert v2.items[0]["sku"] == "1"
    parsers.set_current_version(w.st, pid, 1)  # roll back
    back = asyncio.run(runner.run_parser(w.app.settings, w.st, pid, sandbox=w.sandbox, fetch=w.shop.fetch()))
    assert back.run.parser_version == 1 and "sku" not in back.items[0] and w.client.done()


# ---- E: managing the monitor through the router and DB agent ----

def test_manage_monitor_by_prompt(world):
    w = world
    mid = create_monitor(w)
    w.client.script(parse=[O(intent="ADD_NOTE", target_ref=mid, note_text="prices change on Mondays", note_category="context")])
    assert w.ask("note: prices change on Mondays").outcome == "DONE" and notes.get_notes(w.st, mid)[0].text == "prices change on Mondays"
    w.client.script(parse=[O(intent="UPDATE_MONITOR", monitor_ref=mid, changes={"enabled": False})])
    assert w.ask("pause it").outcome == "DONE" and w.tick() == {}  # paused monitors are not scheduled
    before = monitors.get_monitor(w.st, mid).next_run_at
    w.client.script(parse=[O(intent="RUN_NOW", target_ref=mid)])
    res = w.ask("run it now")
    _, run = w.follow(res)
    assert res.outcome == "RUN" and run.run.trigger == "manual" and monitors.get_monitor(w.st, mid).next_run_at == before
    from site_monitor.agents.db_agent import Pick
    w.client.script(parse=[O(intent="DELETE_MONITOR", monitor_ref="my amazon monitor"), Pick(choice="none"), O(intent="DELETE_MONITOR", monitor_ref=mid)])
    assert w.ask("delete my amazon monitor").outcome == "NOT_FOUND"  # the model sees the one shop monitor and says it doesn't match
    req = route(w.app, "delete it")
    first = handle(w.app, w.st, req)
    assert first.outcome == "NEEDS_CONFIRMATION" and monitors.list_monitors(w.st)
    assert handle(w.app, w.st, confirm_request(req, first), confirmed=True).outcome == "DONE" and monitors.list_monitors(w.st) == [] and w.client.done()


# ---- F: revising through the monitor adds the new field to the monitor ----

def test_monitor_revision_extends_requested_fields_and_reruns(world):
    w = world
    mid = create_monitor(w)
    assert monitors.get_monitor(w.st, mid).requested_fields == ["name", "price"]
    with_id = GOOD.replace('"url": "https://shop.io/p/" + str(p["id"])', '"url": "https://shop.io/p/" + str(p["id"]), "sku": str(p["id"])')
    schema2 = dict(SCHEMA, fields=SCHEMA["fields"] + [{"name": "sku"}])
    from site_monitor.agents.db_agent import Plan
    w.client.script(parse=[O(intent="UPDATE_MONITOR", monitor_ref=mid, changes={"objective": "all products with their sku"}), Plan(parser_still_fits=False)],
                    stream=[turn(finish(code=with_id, output_schema=schema2))])
    res = w.ask("also track each product's sku")
    outcome, rerun = w.follow(res)
    assert res.outcome == "REVISE_PARSER" and outcome.status == "done"
    assert monitors.get_monitor(w.st, mid).requested_fields == ["name", "price", "sku"]
    assert rerun.run.status == "success" and rerun.items[0]["sku"] == "1" and {c.change_type for c in rerun.changes} == {"modified"}
    assert all(c.changed_fields == ["sku"] for c in rerun.changes) and w.client.done()
