import asyncio
import time
from types import SimpleNamespace

import pytest

from site_monitor import scheduler
from site_monitor import usage as usage_mod
from site_monitor.agents.db_agent import confirm_request, handle
from site_monitor.agents.factory import App
from site_monitor.agents.router import route
from site_monitor.db import history, monitors, notes, parsers
from site_monitor.db.storage import Storage
from site_monitor.sandbox import Sandbox
from site_monitor.workflows import follow_up, run_monitor
from test_parser_agent_live import SITE_WARNING, numbers

# One live story on an easy site, steps in order, sharing one data folder. If an early step fails, later steps that
# need its result are skipped, so the first failure points at the broken step.
pytestmark = [pytest.mark.live, pytest.mark.live_site]

URL = "https://www.chess.com/member/magnuscarlsen"
EVERYONE_DUE = "2099-01-01T00:00:00Z"  # cron can't go below a minute, so the test drives scheduler passes itself
S: dict = {}  # state shared between steps


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    d = tmp_path_factory.mktemp("scenario")
    app = App()
    scheduler.setup_logging(timezone=app.settings.scheduler.timezone)
    return SimpleNamespace(app=app, st=Storage(d / "data", d / "attachments"), sandbox=Sandbox(app.settings))


@pytest.fixture
def usage(record_property):  # one usage trace per step: every model call in it, per agent step
    with usage_mod.trace(None, "request") as live: yield live
    t = live.trace
    record_property("stats", {"cost_usd": t.total.cost_usd, "calls": t.total.calls, "seconds": t.total.seconds})
    print("\n".join("  " + l for l in usage_mod.format_table(t)))


def calls(live) -> int: return sum(s.calls for s in live.steps.values())


def need(*keys):
    if missing := [k for k in keys if k not in S]: pytest.skip(f"needs an earlier step ({', '.join(missing)})")


def ask(env, prompt: str):
    req = route(env.app, prompt)
    res = handle(env.app, env.st, req)
    print(f"\n> {prompt}\n  router: {req.intent} | DB agent: {res.outcome}: {res.message[:200]}", flush=True)
    return req, res


def follow(env, res):
    return asyncio.run(follow_up(env.app, env.st, res, ask=lambda q: "I have no more information; use your best judgement.", sandbox=env.sandbox))


def tick(env): return asyncio.run(scheduler.tick(env.app, env.st, at=EVERYONE_DUE, sandbox=env.sandbox))


# a time control's rating, whichever shape the parser chose: one item with blitz/bullet fields, or one item per time control
def rating(items: list[dict], word: str) -> float | None:
    for it in items:
        if v := next((numbers(x) for k, x in it.items() if word in k.lower() and numbers(x)), None): return v[0]
        if any(isinstance(x, str) and x.lower() == word for x in it.values()) and (ns := [n for n in numbers(it) if n > 100]): return ns[0]
    return None


def latest_items(env) -> list[dict]: return [i.data for i in history.latest_snapshot(env.st, S["mid"]).items]


def check(ok: bool, what: str) -> None:
    if not ok: pytest.fail(f"{what}\n{SITE_WARNING}")


def test_01_build_monitor_from_prompt(env, usage):
    req, res = ask(env, f"Track {URL} blitz and bullet ratings every 15 seconds")
    assert req.intent == "CREATE_MONITOR" and res.outcome == "BUILD_PARSER", res.message
    outcome, first = follow(env, res)
    check(outcome.status == "done", f"parser agent did not finish: {outcome.error}")
    check(first.run.status != "failed", f"first run failed: {first.run.error_type} {first.run.error_message}")
    print(f"  built {outcome.result['parser_id']}; first run: {first.items}")
    blitz, bullet = rating(first.items, "blitz"), rating(first.items, "bullet")
    check(bool(blitz and bullet and blitz > 3000 and bullet > 3000), f"expected blitz and bullet ratings above 3000, got {first.items}")
    S.update(mid=res.monitor_id, pid=outcome.result["parser_id"])


def test_02_scheduler_runs_three_times_15s_apart(env, usage):
    need("mid")
    for r in range(3):
        if r: time.sleep(15)
        res = tick(env)[S["mid"]]
        check(not isinstance(res, str) and res.run.run.status != "failed", f"round {r + 1}: {res if isinstance(res, str) else res.run.run.error_message}")
        check(not [c for c in res.run.changes if c.change_type == "removed"], f"round {r + 1}: unexpected removals")
    S["ticked"] = True


def test_03_query_current_blitz_rating(env, usage):
    need("mid")
    blitz = rating(latest_items(env), "blitz")
    req, res = ask(env, "What's Magnus Carlsen's current blitz rating on my chess monitor?")
    print(f"  answer: {res.answer}")
    assert req.intent == "QUERY" and res.outcome == "ANSWER"
    check(blitz is not None and str(int(blitz)) in res.answer.replace(",", ""), f"answer should contain the stored blitz rating {blitz}")


def test_04_query_last_run_and_changes(env, usage):
    need("mid", "ticked")
    req, res = ask(env, "When did my chess monitor last run, and did anything change?")
    print(f"  answer: {res.answer}")
    assert req.intent == "QUERY" and res.outcome == "ANSWER" and res.answer.strip()


def test_05_query_list_monitors(env, usage):
    need("mid")
    req, res = ask(env, "List my monitors")
    print(f"  answer: {res.answer}")
    assert req.intent == "QUERY" and res.outcome == "ANSWER" and ("chess" in res.answer.lower() or S["mid"] in res.answer)


def test_06_add_note(env, usage):
    need("mid")
    req, res = ask(env, "Note for the chess monitor: ratings only change after games finish")
    assert req.intent == "ADD_NOTE" and res.outcome == "DONE" and any("games" in n.text for n in notes.get_notes(env.st, S["mid"]))


def test_07_pause_and_resume(env, usage):
    need("mid")
    req, res = ask(env, "Pause the chess monitor")
    assert req.intent == "UPDATE_MONITOR" and res.outcome == "DONE" and not monitors.get_monitor(env.st, S["mid"]).enabled
    assert S["mid"] not in tick(env)  # paused monitors are not scheduled
    req, res = ask(env, "Resume the chess monitor")
    assert res.outcome == "DONE" and monitors.get_monitor(env.st, S["mid"]).enabled


def test_08_change_schedule_to_hourly(env, usage):
    need("mid")
    before = monitors.get_monitor(env.st, S["mid"])
    req, res = ask(env, "Check the chess monitor hourly instead")
    after = monitors.get_monitor(env.st, S["mid"])
    minute, hour = after.schedule.cron.split()[:2]
    assert req.intent == "UPDATE_MONITOR" and res.outcome == "DONE" and minute != "*" and hour == "*" and after.schedule.cron != before.schedule.cron, after.schedule


def test_09_run_now(env, usage):
    need("mid")
    before = monitors.get_monitor(env.st, S["mid"]).next_run_at
    req, res = ask(env, "Run the chess monitor now")
    assert req.intent == "RUN_NOW" and res.outcome == "RUN"
    _, run = follow(env, res)
    check(run.run.status != "failed", f"run failed: {run.run.error_message}")
    assert run.run.trigger == "manual" and monitors.get_monitor(env.st, S["mid"]).next_run_at == before  # manual runs don't move the schedule


def test_10_unknown_monitor_is_not_found(env, usage):
    need("mid")
    req, res = ask(env, "Delete my amazon price monitor")
    assert res.outcome == "NOT_FOUND" and len(monitors.list_monitors(env.st)) == 1


def test_11_revise_to_track_clubs(env, usage):
    need("mid", "pid")
    req, res = ask(env, "Revise the chess monitor to also track the clubs this user is in")
    assert res.outcome == "REVISE_PARSER", res.message
    outcome, rerun = follow(env, res)
    check(outcome.status == "done", f"revision did not finish: {outcome.error}")
    if rerun is None: rerun = asyncio.run(run_monitor(env.app, env.st, S["mid"], sandbox=env.sandbox)).run
    meta = parsers.get_parser(env.st, S["pid"])
    club_fields = [f.name for f in meta.output_schema.fields if "club" in f.name.lower()]
    print(f"  v{meta.current_version} fields: {[f.name for f in meta.output_schema.fields]}; monitor fields: {monitors.get_monitor(env.st, S['mid']).requested_fields}")
    print(f"  re-run: {rerun.items}; changes: {[(c.change_type, c.changed_fields) for c in rerun.changes]}")
    assert meta.current_version >= 2 and club_fields, "the revised parser should have a clubs field"
    assert set(club_fields) <= set(monitors.get_monitor(env.st, S["mid"]).requested_fields), "the monitor should now keep the clubs field"
    check(rerun.run.status != "failed" and any(it.get(f) for it in rerun.items for f in club_fields), f"the re-run should return clubs: {rerun.items}")
    check(any(set(club_fields) & set(c.changed_fields) for c in rerun.changes if c.change_type == "modified"), "the new clubs field should show up as a modification")


def test_12_delete_with_confirmation(env, usage):
    need("mid")
    req, res = ask(env, "Delete the chess monitor")
    assert req.intent == "DELETE_MONITOR" and res.outcome == "NEEDS_CONFIRMATION" and monitors.list_monitors(env.st)
    calls_before = calls(usage)
    done = handle(env.app, env.st, confirm_request(req, res), confirmed=True)
    assert done.outcome == "DONE" and monitors.list_monitors(env.st) == [] and calls(usage) == calls_before  # confirming needs no model call
