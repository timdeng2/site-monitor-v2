import asyncio
import logging

import pytest

from site_monitor import network_inspector as ni, runner, scheduler
from site_monitor.agents.factory import App
from site_monitor.db import monitors, parsers
from site_monitor.db.models import OutputSchema, Schedule
from site_monitor.sandbox import LocalParseRunner
from test_parser_agent import GOOD, SCHEMA, FakeClient, settings, site
from test_repair import NEW_SITE, OLD_SITE

LATER = "2099-01-01T00:00:00Z"


@pytest.fixture(autouse=True)
def no_dns(monkeypatch): monkeypatch.setattr(ni.guardrails, "acheck_url", lambda url, resolver=None: asyncio.sleep(0))


@pytest.fixture
def app(): return App(settings(), client=FakeClient())


def parser(st):
    p = parsers.create_parser(st, "shop.io", "Shop", "all products", OutputSchema.model_validate(SCHEMA))
    return parsers.add_version(st, p.parser_id, GOOD, "parser_agent")


def monitor(st, p, cron="0 9 * * *", **kw):
    return monitors.create_monitor(st, "shop.io/api", "all products", Schedule(cron=cron, text="x"), parser_id=p.parser_id if p else None, **kw)


def tick(app, st, pages=OLD_SITE, at=LATER): return asyncio.run(scheduler.tick(app, st, at=at, sandbox=LocalParseRunner(), fetch=site(pages)))


def test_runs_only_due_enabled_monitors_with_parsers(app, st):
    p = parser(st)
    due, paused, unbuilt = monitor(st, p), monitor(st, p), monitor(st, None)
    monitors.update_monitor(st, paused.monitor_id, enabled=False)
    results = tick(app, st)
    assert list(results) == [due.monitor_id] and results[due.monitor_id].run.run.status == "success" and results[due.monitor_id].run.run.trigger == "scheduled"
    assert tick(app, st, at="2000-01-01T00:00:00Z") == {}  # nothing due yet


def test_scheduled_run_moves_next_run_even_when_it_fails(app, st):
    p = parser(st)
    m = monitor(st, p)
    res = tick(app, st, pages=NEW_SITE)[m.monitor_id]  # parser breaks; the fake model has no repair turns, so repair fails
    after = monitors.get_monitor(st, m.monitor_id)
    assert res.run.run.status == "failed" and after.next_run_at == monitors.next_run("0 9 * * *", st.timezone, after.last_run_at)


def test_one_crashing_monitor_does_not_stop_the_others(app, st, monkeypatch):
    p = parser(st)
    a, b = monitor(st, p), monitor(st, p)
    real = scheduler.workflows.run_monitor
    async def flaky(app_, store, monitor_id, *args, **kw):
        if monitor_id == a.monitor_id: raise RuntimeError("disk on fire")
        return await real(app_, store, monitor_id, *args, **kw)
    monkeypatch.setattr(scheduler.workflows, "run_monitor", flaky)
    results = tick(app, st)
    assert results[a.monitor_id] == "error: RuntimeError: disk on fire" and results[b.monitor_id].run.run.status == "success"


def test_monitor_already_running_is_skipped(app, st):
    p = parser(st)
    m = monitor(st, p)
    with runner.monitor_lock(st, m.monitor_id): results = tick(app, st)
    assert results == {m.monitor_id: "skipped: already running"} and monitors.get_monitor(st, m.monitor_id).last_run_at is None  # picked up next tick


def test_concurrency_limit(st, monkeypatch):
    p = parser(st)
    for _ in range(5): monitor(st, p)
    active, peak = [0], [0]
    async def slow(app_, store, monitor_id, *args, **kw):
        active[0] += 1; peak[0] = max(peak[0], active[0])
        await asyncio.sleep(0.02)
        active[0] -= 1
        return "ok"
    monkeypatch.setattr(scheduler.workflows, "run_monitor", slow)
    monkeypatch.setattr(scheduler, "describe", lambda res: "ok")
    app = App(settings().model_copy(update={"scraping": settings().scraping.model_copy(update={"max_concurrent_jobs": 2})}), client=FakeClient())
    tick(app, st)
    assert peak[0] == 2


def test_log_lines(app, st, caplog):
    p = parser(st)
    m = monitor(st, p)
    with caplog.at_level(logging.INFO, logger="site_monitor.scheduler"): tick(app, st)
    line = next(r.message for r in caplog.records if m.monitor_id in r.message)
    assert "success: 2 items, no changes" in line and line.endswith("s]")


def test_describe_failures_and_repairs(app, st):
    p = parser(st)
    m = monitor(st, p, requested_fields=["name"])
    tick(app, st)
    failed = tick(app, st, pages=NEW_SITE)[m.monitor_id]
    text = scheduler.describe(failed)
    assert text.startswith("failed: 0 items | parse_error") and "repair failed" in text


def test_loop_once_runs_one_pass(app, st):
    p = parser(st)
    m = monitor(st, p, cron="* * * * *")
    # make it due now by recording a scheduled run from the past
    monitors.record_run(st, m.monitor_id, "2000-01-01T00:00:00Z", success=True, scheduled=True)
    asyncio.run(scheduler.loop(app, st, once=True, sandbox=LocalParseRunner(), fetch=site(OLD_SITE)))
    assert monitors.get_monitor(st, m.monitor_id).last_success_at > "2000-01-01T00:00:00Z"


def test_next_due_message(app, st):
    assert scheduler.next_due(st) == "no enabled monitors with a parser"
    m = monitor(st, parser(st))
    assert scheduler.next_due(st).startswith(f"next run: {m.monitor_id} at ")
