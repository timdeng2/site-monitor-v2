from types import SimpleNamespace

import pytest

from site_monitor import change_detection as cd
from site_monitor.agents import summarizer as sm
from site_monitor.agents.factory import App, load_settings
from site_monitor.agents.summarizer import SummaryOut
from site_monitor.db import history, monitors
from site_monitor.db.models import OutputField, OutputSchema, Run, Schedule
from site_monitor.db.storage import new_id, now
from fakes import FakeClient, reply

SCHEMA = OutputSchema(fields=[OutputField(name="name"), OutputField(name="price", type="number"), OutputField(name="url", type="url")], key_fields=["url"])
LAMP, DESK, CHAIR = ({"name": n, "price": p, "url": f"https://shop.io/p/{i}"} for i, (n, p) in enumerate((("Lamp", 19.99), ("Desk", 120), ("Chair", 45)), 1))


def client(*outs) -> FakeClient: return FakeClient(*(o if isinstance(o, Exception) else reply(o) for o in outs))  # scripted summaries (or errors)


def app(*outs): return App(load_settings(), client=client(*outs))


def run_with(st, mid, items, status="success", **kw) -> Run:
    r = history.start_run(st, "prs_00000001", 1, "scheduled", mid)
    if status != "failed": cd.record(st, mid, r.run_id, 1, cd.normalize(items, SCHEMA)[0], complete=status == "success")
    return history.finish_run(st, r.run_id, status, items_found=len(items), **kw)


def monitor(st) -> str: return monitors.create_monitor(st, "shop.io", "furniture prices", Schedule(cron="0 9 * * *", text="daily")).monitor_id


# ---- digest ----

def test_run_digest_has_labels_and_before_after_values(st):
    mid = monitor(st)
    run_with(st, mid, [LAMP, DESK])
    r = run_with(st, mid, [dict(LAMP, price=17.5), CHAIR])
    d = sm.run_digest(st, r)
    by_type = {e["type"]: e for e in d["changes"]}
    assert d["counts"] == {"added": 1, "modified": 1, "removed": 1} and d["monitor"]["objective"] == "furniture prices"
    assert by_type["modified"] == {"type": "modified", "item": "Lamp", "key": "https://shop.io/p/1", "changes": {"price": [19.99, 17.5]}}
    assert by_type["added"]["item"] == "Chair" and by_type["added"]["values"]["price"] == 45 and by_type["removed"] == {"type": "removed", "item": "Desk", "key": "https://shop.io/p/2"}


def test_items_sharing_a_label_keep_their_keys():
    from site_monitor.db.models import Change
    c = Change(change_id=new_id("chg"), monitor_id=new_id("mon"), run_id=new_id("run"), item_key="magnuscarlsen | blitz", change_type="modified", changed_fields=["rating"], detected_at=now())
    e = sm.change_entry(c, {"username": "magnuscarlsen", "rating": 3334}, {"username": "magnuscarlsen", "rating": 3344})
    assert e["item"] == "magnuscarlsen" and e["key"] == "magnuscarlsen | blitz"


def test_label_falls_back_to_key_and_long_text_is_clipped():
    assert sm.item_label({"price": 3}, "https://x.io/1") == "https://x.io/1" and sm.item_label({"title": "x" * 500}, "k").endswith("…")


def test_digest_is_capped(st):
    mid = monitor(st)
    run_with(st, mid, [])
    r = run_with(st, mid, [{"name": f"Item {i}", "price": i, "url": f"https://shop.io/p/{i}"} for i in range(150)])
    d = sm.run_digest(st, r, cap=100)
    assert len(d["changes"]) == 100 and d["more_changes"] == 50 and d["counts"]["added"] == 150


def test_failed_run_is_news_without_changes(st):
    mid = monitor(st)
    r = run_with(st, mid, [], status="failed", error_type="access_denied", error_message="HTTP 403")
    d = sm.run_digest(st, r)
    assert sm.has_news(d) and d["changes"] == [] and d["runs"][0]["error_type"] == "access_denied"


def test_period_digest_groups_monitors_and_lists_problem_runs(st):
    a, b = monitor(st), monitor(st)
    since = now()
    run_with(st, a, [LAMP]); run_with(st, a, [LAMP, CHAIR])
    run_with(st, b, [], status="failed", error_type="timeout", error_message="slow")
    d = sm.period_digest(st, since)
    groups = {g["monitor"]["monitor_id"]: g for g in d["monitors"]}
    assert groups[a]["counts"]["added"] == 1 and groups[a]["runs_total"] == 2 and groups[b]["problem_runs"][0]["error_type"] == "timeout"


# ---- grounding ----

def test_numbers_must_come_from_the_digest():
    d = {"changes": [{"type": "modified", "item": "Lamp", "changes": {"price": [19.99, 17.5]}}], "counts": {"modified": 1}}
    assert sm.ungrounded(SummaryOut(headline="Lamp dropped from 19.99 to 17.5 (down 2.49)"), d) == []  # the difference is allowed
    assert sm.ungrounded(SummaryOut(headline="Lamp dropped to 15", details=["3 items changed"]), d) == ["15"]  # small counts are allowed
    assert sm.ungrounded(SummaryOut(headline="Rating 3,344"), {"x": 3344}) == []  # thousands separators
    stamped = {"runs": [{"run_id": "run_1a2b3c4d", "finished_at": "2026-12-06T09:30:00Z"}], "url": "https://x.io/p/777"}
    assert sm.ungrounded(SummaryOut(headline="Checked on December 6 at 9:30"), stamped) == []  # date parts justify whole numbers
    assert sm.ungrounded(SummaryOut(headline="Price 12.00, item 777"), stamped) == ["12.00", "777"]  # but not decimals, IDs or URLs


# ---- writing ----

def test_no_news_needs_no_model(st):
    mid = monitor(st)
    run_with(st, mid, [LAMP])
    a = app()
    r = run_with(st, mid, [LAMP])
    assert sm.summarize(a, sm.run_digest(st, r)).headline == "No changes" and len(a.client.calls) == 0


def test_grounded_summary_is_used(st):
    mid = monitor(st)
    run_with(st, mid, [LAMP])
    r = run_with(st, mid, [dict(LAMP, price=17.5)])
    a = app(SummaryOut(headline="The Lamp dropped from 19.99 to 17.5."))
    s = sm.summarize(a, sm.run_digest(st, r))
    assert s.source == "model" and s.headline == "The Lamp dropped from 19.99 to 17.5." and len(a.client.calls) == 1


def test_invented_number_is_retried_then_falls_back(st):
    mid = monitor(st)
    run_with(st, mid, [LAMP])
    r = run_with(st, mid, [dict(LAMP, price=17.5)])
    fixed = app(SummaryOut(headline="Lamp now 12.00"), SummaryOut(headline="Lamp now 17.5"))
    assert sm.summarize(fixed, sm.run_digest(st, r)).headline == "Lamp now 17.5" and len(fixed.client.calls) == 2
    stubborn = app(SummaryOut(headline="Lamp now 12.40"), SummaryOut(headline="Lamp now 13.10"))
    s = sm.summarize(stubborn, sm.run_digest(st, r))
    assert s.source == "fallback" and s.details == ["Lamp: price 19.99 → 17.5"]


def test_model_error_falls_back(st):
    mid = monitor(st)
    r = run_with(st, mid, [], status="failed", error_type="timeout", error_message="slow site")
    s = sm.summarize(app(RuntimeError("API down")), sm.run_digest(st, r))
    assert s.source == "fallback" and "timeout" in s.failures[0] and s.headline.startswith("No changes")


def test_summarize_run_stores_summary_on_the_run(st):
    mid = monitor(st)
    run_with(st, mid, [LAMP])
    r = run_with(st, mid, [LAMP, CHAIR])
    sm.summarize_run(app(SummaryOut(headline="A Chair was added.")), st, r)
    assert history.get_run(st, r.run_id).summary.headline == "A Chair was added."


def test_repair_is_described():
    first = SimpleNamespace(run=SimpleNamespace(error_type="layout_changed"))
    assert "repaired automatically" in sm.describe_repair(first, SimpleNamespace(status="done", error=""), "")
    assert sm.describe_repair(None, SimpleNamespace(status="failed", error="gave up"), "").startswith("Automatic repair failed")
    assert sm.describe_repair(None, None, "repair limit reached") == "Not repaired: repair limit reached"


# ---- live (pytest -m live): Haiku on fixed digests; no websites ----

def digest(changes=(), runs=None, counts=None, more=0, repair=""):
    d = {"monitor": {"monitor_id": "mon_00000001", "objective": "chess ratings and new job postings", "url": "https://example.com"},
         "runs": runs or [{"run_id": "run_00000001", "status": "success", "trigger": "scheduled", "finished_at": "2026-12-06T09:00:00Z", "items_found": 3, "parser_version": 1}],
         "counts": counts or {t: sum(c["type"] == t for c in changes) for t in ("added", "modified", "removed")}, "changes": list(changes), "more_changes": more}
    if repair: d["repair"] = repair
    return d


def all_text(s): return " ".join([s.headline, *s.details, *s.failures]).lower()


LIVE = {
    "rating change": (digest([{"type": "modified", "item": "magnuscarlsen", "changes": {"blitz_rating": [3344, 3351]}}]),
                      lambda s: "3344" in all_text(s).replace(",", "") and "3351" in all_text(s).replace(",", "") and "blitz" in all_text(s)),
    "new items": (digest([{"type": "added", "item": "Senior Flight Software Engineer", "values": {"title": "Senior Flight Software Engineer", "location": "Los Angeles"}},
                          {"type": "added", "item": "Master Scheduler", "values": {"title": "Master Scheduler", "location": "Los Angeles"}}]),
                  lambda s: "flight software" in all_text(s) and "master scheduler" in all_text(s)),
    "real removal": (digest([{"type": "removed", "item": "Principal GNC Engineer"}]), lambda s: "gnc" in all_text(s) and any(w in all_text(s) for w in ("removed", "no longer", "taken down"))),
    "failed run": (digest(runs=[{"run_id": "run_00000002", "status": "failed", "trigger": "scheduled", "finished_at": "2026-12-06T09:00:00Z", "items_found": 0, "parser_version": 1,
                                 "error_type": "access_denied", "error_message": "the site returned a block or bot-check page"}]),
                   lambda s: s.failures and not any(w in all_text(s) for w in ("removed", "were deleted", "disappeared")) and any(w in all_text(s) for w in ("fail", "block", "could not"))),
    "partial run": (digest(runs=[{"run_id": "run_00000003", "status": "partial", "trigger": "scheduled", "finished_at": "2026-12-06T09:00:00Z", "items_found": 40, "parser_version": 1,
                                  "error_message": "2 page(s) failed to load"}]),
                    lambda s: any(w in all_text(s) for w in ("incomplete", "partial", "failed to load", "not all"))),
    "many changes": (digest([{"type": "added", "item": f"Job {i}", "values": {"title": f"Job {i}"}} for i in range(3)], counts={"added": 45, "modified": 0, "removed": 0}, more=42),
                     lambda s: "45" in all_text(s) or "42" in all_text(s)),
}


@pytest.mark.live
@pytest.mark.parametrize("name", LIVE)
def test_live_summaries(name):
    d, check = LIVE[name]
    s = sm.summarize(App(), d)
    print(f"\n[{name}] {s.source}: {s.headline} | details: {s.details} | failures: {s.failures}")
    assert s.source == "model", "the model's summary was not grounded or the call failed"
    assert check(s), s
