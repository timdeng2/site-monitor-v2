import asyncio

import pytest

from site_monitor import network_inspector as ni
from site_monitor.agents.factory import App
from site_monitor.db import monitors, parsers
from site_monitor.db.models import OutputSchema, Schedule
from site_monitor.db.storage import now
from site_monitor.sandbox import LocalParseRunner
from site_monitor.workflows import failure_report, run_monitor
from test_parser_agent import GOOD, SCHEMA, FakeClient, finish, settings, site, turn

# the site renamed its product field from "n" to "title": GOOD now fails on every page
OLD_SITE = {"https://shop.io/api?page=1": {"products": [{"id": 1, "n": "Lamp", "p": "19.99"}, {"id": 2, "n": "Desk", "p": "120"}], "next": None}}
NEW_SITE = {"https://shop.io/api?page=1": {"products": [{"id": 1, "title": "Lamp", "p": "19.99"}, {"id": 2, "title": "Desk", "p": "120"}, {"id": 3, "title": "Chair", "p": "45"}],
                                            "next": None}}
FIXED = GOOD.replace('p["n"]', 'p["title"]')


@pytest.fixture(autouse=True)
def no_dns(monkeypatch): monkeypatch.setattr(ni.guardrails, "acheck_url", lambda url, resolver=None: asyncio.sleep(0))


def setup_monitor(st):
    p = parsers.create_parser(st, "shop.io", "Shop", "all products", OutputSchema.model_validate(SCHEMA))
    p = parsers.add_version(st, p.parser_id, GOOD, "parser_agent")
    m = monitors.create_monitor(st, "shop.io/api", "all products", Schedule(cron="0 9 * * *", text="daily"), parser_id=p.parser_id, requested_fields=["name", "price"])
    return p, m


def go(app, st, m, pages, **kw): return asyncio.run(run_monitor(app, st, m.monitor_id, sandbox=LocalParseRunner(), fetch=site(pages), **kw))


def test_successful_run_needs_no_repair(st):
    p, m = setup_monitor(st)
    app = App(settings(), client=FakeClient())
    res = go(app, st, m, OLD_SITE)
    assert res.run.run.status == "success" and res.repair is None and app.client.calls == []


def test_layout_change_is_repaired_and_rerun(st):
    p, m = setup_monitor(st)
    go(App(settings(), client=FakeClient()), st, m, OLD_SITE)  # baseline: 2 items
    app = App(settings(), client=FakeClient(turn(finish(code=FIXED))))
    res = go(app, st, m, NEW_SITE, trigger="scheduled")
    assert res.first_failure.run.status == "failed" and res.first_failure.run.error_type == "parse_error"
    assert res.repaired and res.run.run.status == "success" and res.run.run.parser_version == 2
    assert [(c.change_type, c.item_key) for c in res.run.changes] == [("added", "https://shop.io/p/3")]  # the repaired run compares with the old snapshot
    meta = parsers.get_parser(st, p.parser_id)
    assert meta.current_version == 2 and meta.versions[-1].author == "repair" and len(monitors.get_monitor(st, m.monitor_id).repair_attempts) == 1
    task = app.client.calls[0]["messages"][0]["content"][-1]["text"]
    assert "TASK: repair a parser" in task and "parse_error" in task and "found 2 items" in task and "ask_user" not in [t["name"] for t in app.client.calls[0]["tools"]]


def test_failed_repair_keeps_the_old_version(st):
    p, m = setup_monitor(st)
    app = App(settings(max_attempts=1), client=FakeClient(turn(finish(code=GOOD))))  # the "fix" still fails
    res = go(app, st, m, NEW_SITE)
    assert not res.repaired and res.repair.status == "failed" and res.run.run.status == "failed" and parsers.get_parser(st, p.parser_id).current_version == 1


def test_repair_job_crash_is_reported_not_raised(st):
    p, m = setup_monitor(st)
    res = go(App(settings(), client=FakeClient()), st, m, NEW_SITE)  # the fake model has no replies: its first call raises
    assert res.run.run.status == "failed" and res.repair.status == "failed" and "repair job crashed" in res.repair.error


@pytest.mark.parametrize("status,error_type", [(403, "access_denied"), (401, "auth_expired"), (503, "http_error")])
def test_access_and_network_failures_are_never_repaired(st, status, error_type):
    p, m = setup_monitor(st)
    app = App(settings(), client=FakeClient())
    res = go(app, st, m, {"https://shop.io/api?page=1": status})
    assert res.run.run.error_type == error_type and res.repair is None and "not something a new parser version can fix" in res.repair_skipped and app.client.calls == []


def test_daily_repair_cap(st):
    p, m = setup_monitor(st)
    for _ in range(2): monitors.record_repair_attempt(st, m.monitor_id, now())
    app = App(settings(max_repairs_per_monitor_per_day=2), client=FakeClient())
    res = go(app, st, m, NEW_SITE)
    assert res.repair is None and "repair limit reached" in res.repair_skipped and app.client.calls == []


def test_repair_can_be_turned_off(st):
    p, m = setup_monitor(st)
    res = go(App(settings(), client=FakeClient()), st, m, NEW_SITE, repair=False)
    assert res.repair is None and res.repair_skipped == "repair turned off for this run"


def test_failure_report_includes_the_last_good_output(st):
    p, m = setup_monitor(st)
    app = App(settings(), client=FakeClient())
    go(app, st, m, OLD_SITE)
    failed = go(app, st, m, NEW_SITE, repair=False).run
    text = failure_report(st, m.monitor_id, failed)
    assert text.startswith("parse_error:") and "KeyError" in text and "found 2 items" in text and "Lamp" in text
