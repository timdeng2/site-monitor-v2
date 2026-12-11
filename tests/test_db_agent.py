from types import SimpleNamespace

import pytest

from site_monitor.agents.db_agent import Pick, Plan, confirm_request, handle
from site_monitor.agents.factory import App, load_settings
from site_monitor.agents.router import RouterOutput, route
from site_monitor.db import documents, monitors, notes, parsers, sites
from site_monitor.db.models import OutputField, OutputSchema, ParserParam, Schedule
from site_monitor.db.storage import new_id
from fakes import USAGE, FakeClient, reply

O = RouterOutput
JOBS = OutputSchema(fields=[OutputField(name="title"), OutputField(name="url", type="url"), OutputField(name="location")], key_fields=["url"])
DAILY = Schedule(cron="0 9 * * *", text="daily")


def tool_call(name, **args): return SimpleNamespace(stop_reason="tool_use", usage=USAGE, content=[SimpleNamespace(type="tool_use", id=f"t_{name}", name=name, input=args)])
def text_reply(text): return SimpleNamespace(stop_reason="end_turn", usage=USAGE, content=[SimpleNamespace(type="text", text=text)])


def app(*responses) -> App: return App(load_settings(), client=FakeClient(*responses))


def built_parser(st, url="acme.io/jobs", params=()):
    p = parsers.create_parser(st, url, "Acme jobs", "list job postings", JOBS, params=list(params))
    return parsers.add_version(st, p.parser_id, "def parse(page, params): ...\n", "parser_agent")


# every key must be required and unions kept rare, or the API rejects the schema
@pytest.mark.parametrize("model", [Pick, Plan])
def test_output_schemas_fit_api_limits(model):
    schema = model.model_json_schema()
    assert schema["required"] == list(schema["properties"]) and "anyOf" not in str(schema)


# ---- create ----

def test_create_monitor_without_schedule_or_parsers_needs_no_model(st):
    a = app()
    r = handle(a, st, O(intent="CREATE_MONITOR", url="www.acme.io/jobs", objective="new backend jobs"))
    assert r.outcome == "BUILD_PARSER" and r.first_run and r.job.monitor_id == r.monitor_id and r.job.objective == "new backend jobs"
    assert monitors.get_monitor(st, r.monitor_id).schedule.cron == "0 9 * * *" and a.client.calls == []


def test_create_monitor_converts_schedule(st):
    a = app(reply(Plan(cron="0 8 * * 5")))
    r = handle(a, st, O(intent="CREATE_MONITOR", url="acme.io/jobs", objective="jobs", schedule="every Friday at 8am"))
    m = monitors.get_monitor(st, r.monitor_id)
    assert m.schedule == Schedule(cron="0 8 * * 5", text="every Friday at 8am") and "TASK: plan_monitor" in a.client.calls[0]["messages"][0]["content"]
    assert a.client.calls[0]["model"] == "claude-sonnet-5-5"


def test_invalid_cron_is_retried_then_blocked(st):
    a = app(reply(Plan(cron="every friday")), reply(Plan(cron="0 8 * *")))
    r = handle(a, st, O(intent="CREATE_MONITOR", url="acme.io/jobs", objective="jobs", schedule="fridays"))
    assert r.outcome == "BLOCKED" and monitors.list_monitors(st) == [] and len(a.client.calls) == 2
    assert "not a valid 5-field cron" in a.client.calls[1]["messages"][-1]["content"]


def test_create_monitor_reuses_a_built_parser(st):
    p = built_parser(st)
    a = app(reply(Plan(cron="0 8 * * 5", reuse_parser_id=p.parser_id, requested_fields=["title", "url"])))
    r = handle(a, st, O(intent="CREATE_MONITOR", url="acme.io/jobs", objective="new jobs", schedule="fridays 8am"))
    m = monitors.get_monitor(st, r.monitor_id)
    assert r.outcome == "REUSE_PARSER" and r.first_run and m.parser_id == p.parser_id and m.requested_fields == ["title", "url"]


def test_reuse_with_fields_the_parser_lacks_falls_back_to_build(st):
    p = built_parser(st)
    a = app(reply(Plan(reuse_parser_id=p.parser_id, requested_fields=["salary"])))
    r = handle(a, st, O(intent="CREATE_MONITOR", url="acme.io/jobs", objective="salaries"))
    assert r.outcome == "BUILD_PARSER" and monitors.get_monitor(st, r.monitor_id).parser_id is None


def test_create_monitor_attachments_become_guidance(st, tmp_path):
    (tmp_path / "login.md").write_text("use the sessionid cookie")
    r = handle(app(), st, O(intent="CREATE_MONITOR", url="acme.io/jobs", objective="jobs", attachments=[str(tmp_path / "login.md")], instructions="log in first"))
    d = documents.get_document(st, r.job.doc_ids[0])
    assert d.kind == "guidance" and d.site_id == r.site_id and r.job.instructions == "log in first"


def test_create_parser_reuse_returns_run_command(st):
    p = built_parser(st)
    r = handle(app(reply(Plan(reuse_parser_id=p.parser_id))), st, O(intent="CREATE_PARSER", url="acme.io/jobs", objective="all job titles"))
    assert r.outcome == "REUSE_PARSER" and f"data/parsers/{p.parser_id}/run.py" in r.message


def test_create_parser_without_candidates_builds(st):
    a = app()
    r = handle(a, st, O(intent="CREATE_PARSER", url="shop.example.com/sale", objective="prices"))
    assert r.outcome == "BUILD_PARSER" and r.job.monitor_id is None and sites.get_site(st, r.site_id).host == "shop.example.com" and a.client.calls == []


# ---- finding records ----

def test_reference_by_id_needs_no_model(st):
    m = monitors.create_monitor(st, "acme.io/jobs", "jobs", DAILY)
    a = app()
    r = handle(a, st, O(intent="UPDATE_MONITOR", monitor_ref=f"monitor {m.monitor_id}", changes={"enabled": False}))
    assert r.outcome == "DONE" and not monitors.get_monitor(st, m.monitor_id).enabled and a.client.calls == []


def test_unknown_id_is_not_found_without_model(st):
    monitors.create_monitor(st, "acme.io/jobs", "jobs", DAILY)
    a = app()
    assert handle(a, st, O(intent="DELETE_MONITOR", monitor_ref=new_id("mon"))).outcome == "NOT_FOUND" and a.client.calls == []


def test_no_records_is_not_found_without_model(st):
    a = app()
    assert handle(a, st, O(intent="DELETE_MONITOR", monitor_ref="the pricing one")).outcome == "NOT_FOUND" and a.client.calls == []


def test_host_with_one_match_needs_no_model(st):
    m = monitors.create_monitor(st, "acme.io/jobs", "jobs", DAILY)
    monitors.create_monitor(st, "shop.example.com", "prices", DAILY)
    a = app()
    r = handle(a, st, O(intent="UPDATE_MONITOR", monitor_ref="www.acme.io", changes={"enabled": False}))
    assert r.monitor_id == m.monitor_id and a.client.calls == []


def test_description_is_resolved_by_the_model(st):
    m = monitors.create_monitor(st, "acme.io/jobs", "jobs", DAILY)
    monitors.create_monitor(st, "shop.example.com", "prices", DAILY)
    a = app(reply(Pick(choice="one", id=m.monitor_id)))
    r = handle(a, st, O(intent="UPDATE_MONITOR", monitor_ref="the job board one", changes={"enabled": False}))
    prompt = a.client.calls[0]["messages"][0]["content"]
    assert r.monitor_id == m.monitor_id and "TASK: pick_record" in prompt and m.monitor_id in prompt


def test_ambiguous_returns_candidates(st):
    a1, a2 = (monitors.create_monitor(st, f"acme.io/{p}", p, DAILY) for p in ("jobs", "pricing"))
    r = handle(app(reply(Pick(choice="ambiguous", candidate_ids=[a1.monitor_id, a2.monitor_id]))), st, O(intent="DELETE_MONITOR", monitor_ref="the acme one"))
    assert r.outcome == "AMBIGUOUS" and {c.id for c in r.candidates} == {a1.monitor_id, a2.monitor_id} and len(monitors.list_monitors(st)) == 2


def test_model_saying_none_is_not_found(st):
    monitors.create_monitor(st, "acme.io/jobs", "jobs", DAILY)
    assert handle(app(reply(Pick(choice="none"))), st, O(intent="DELETE_MONITOR", monitor_ref="the amazon monitor")).outcome == "NOT_FOUND"


def test_made_up_id_from_model_becomes_ambiguous(st):
    monitors.create_monitor(st, "acme.io/jobs", "jobs", DAILY)
    assert handle(app(reply(Pick(choice="one", id="mon_00000000"))), st, O(intent="DELETE_MONITOR", monitor_ref="that one")).outcome == "AMBIGUOUS"


# ---- update ----

def test_update_schedule_moves_next_run(st):
    m = monitors.create_monitor(st, "acme.io/jobs", "jobs", DAILY)
    r = handle(app(reply(Plan(cron="30 * * * *"))), st, O(intent="UPDATE_MONITOR", monitor_ref=m.monitor_id, changes={"schedule": "hourly at :30"}))  # never the same minute as daily at 9:00
    after = monitors.get_monitor(st, m.monitor_id)
    assert r.outcome == "DONE" and after.schedule.text == "hourly at :30" and after.next_run_at != m.next_run_at


def test_objective_change_the_parser_cannot_serve_needs_revision(st):
    p = built_parser(st)
    m = monitors.create_monitor(st, "acme.io/jobs", "jobs", DAILY, parser_id=p.parser_id)
    r = handle(app(reply(Plan(parser_still_fits=False))), st, O(intent="UPDATE_MONITOR", monitor_ref=m.monitor_id, changes={"objective": "jobs with salaries"}))
    assert r.outcome == "REVISE_PARSER" and r.job.parser_id == p.parser_id and "salaries" in r.job.request


def test_objective_change_the_parser_still_serves_is_done(st):
    p = built_parser(st)
    m = monitors.create_monitor(st, "acme.io/jobs", "jobs", DAILY, parser_id=p.parser_id)
    assert handle(app(reply(Plan())), st, O(intent="UPDATE_MONITOR", monitor_ref=m.monitor_id, changes={"objective": "remote jobs"})).outcome == "DONE"


def test_update_to_another_site_is_blocked(st):
    m = monitors.create_monitor(st, "acme.io/jobs", "jobs", DAILY)
    r = handle(app(), st, O(intent="UPDATE_MONITOR", monitor_ref=m.monitor_id, changes={"url": "other.io/jobs"}))
    assert r.outcome == "BLOCKED" and "different site" in r.message


# ---- delete (stateless confirmation) ----

def test_delete_monitor_needs_confirmation_then_needs_no_model(st):
    m = monitors.create_monitor(st, "acme.io/jobs", "jobs", DAILY)
    monitors.create_monitor(st, "shop.example.com", "prices", DAILY)
    req = O(intent="DELETE_MONITOR", monitor_ref="the jobs monitor")
    first = handle(app(reply(Pick(choice="one", id=m.monitor_id))), st, req)
    assert first.outcome == "NEEDS_CONFIRMATION" and m.monitor_id in first.confirm_summary and len(monitors.list_monitors(st)) == 2
    a = app()
    second = handle(a, st, confirm_request(req, first), confirmed=True)
    assert second.outcome == "DONE" and len(monitors.list_monitors(st)) == 1 and a.client.calls == []


def test_delete_parser_in_use_is_blocked_before_confirmation(st):
    p = built_parser(st)
    monitors.create_monitor(st, "acme.io/jobs", "jobs", DAILY, parser_id=p.parser_id)
    assert handle(app(), st, O(intent="DELETE_PARSER", parser_ref=p.parser_id)).outcome == "BLOCKED"


def test_delete_document_flow(st, tmp_path):
    (tmp_path / "cv.pdf").write_bytes(b"%PDF")
    d = documents.ingest_document(st, str(tmp_path / "cv.pdf"))
    req = O(intent="DELETE_DOCUMENT", document_ref=d.doc_id)
    first = handle(app(), st, req)
    assert first.outcome == "NEEDS_CONFIRMATION" and "cv.pdf" in first.confirm_summary
    assert handle(app(), st, confirm_request(req, first), confirmed=True).outcome == "DONE" and documents.list_documents(st) == []


# ---- run, notes, documents, revise ----

def test_run_monitor_without_parser_is_blocked(st):
    m = monitors.create_monitor(st, "acme.io/jobs", "jobs", DAILY)
    assert handle(app(), st, O(intent="RUN_NOW", target_ref=m.monitor_id)).outcome == "BLOCKED"


def test_run_checks_and_merges_params(st):
    p = built_parser(st, params=[ParserParam(name="location", required=True), ParserParam(name="pages", type="integer", default="1")])
    m = monitors.create_monitor(st, "acme.io/jobs", "jobs", DAILY, parser_id=p.parser_id)
    monitors.update_monitor(st, m.monitor_id, params={"location": "Remote"})
    r = handle(app(), st, O(intent="RUN_NOW", target_ref=m.monitor_id, params=[{"name": "pages", "value": "3"}]))
    assert r.outcome == "RUN" and r.run.params == {"location": "Remote", "pages": "3"} and r.run.monitor_id == m.monitor_id
    assert handle(app(), st, O(intent="RUN_NOW", target_ref=p.parser_id)).outcome == "BLOCKED"  # one-off run without required location
    assert handle(app(), st, O(intent="RUN_NOW", target_ref=p.parser_id, params=[{"name": "colour", "value": "x"}])).outcome == "BLOCKED"


def test_add_note_to_parser_records_version(st):
    p = built_parser(st)
    r = handle(app(), st, O(intent="ADD_NOTE", target_ref=p.parser_id, note_text="the API needs a referer header", note_category="caution"))
    n = notes.get_notes(st, p.parser_id)[0]
    assert r.outcome == "DONE" and r.parser_id == p.parser_id and n.parser_version == 1 and n.category == "caution"


def test_ingest_document_for_site_by_name(st, tmp_path):
    s = sites.get_or_create_site(st, "acme.io")
    sites.get_or_create_site(st, "shop.example.com")
    (tmp_path / "notes.txt").write_text("x")
    r = handle(app(reply(Pick(choice="one", id=s.site_id))), st, O(intent="INGEST_DOCUMENT", document_path=str(tmp_path / "notes.txt"), site_ref="the acme site", kind="guidance"))
    assert r.outcome == "DONE" and documents.get_document(st, r.doc_id).site_id == s.site_id


def test_revise_parser_hands_off_job(st):
    p = built_parser(st)
    r = handle(app(), st, O(intent="REVISE_PARSER", parser_ref=p.parser_id, request="also get salary", instructions="salary is in .pay"))
    assert r.outcome == "REVISE_PARSER" and r.job.request == "also get salary" and r.job.instructions == "salary is in .pay"


def test_incomplete_request_is_not_handled(st):
    assert handle(app(), st, O(intent="CREATE_MONITOR", objective="x", missing_fields=["url"], clarification_question="Which site?")).outcome == "BLOCKED"


# ---- query tool loop ----

def test_query_uses_tools_then_answers(st):
    m = monitors.create_monitor(st, "acme.io/jobs", "jobs", DAILY)
    a = app(tool_call("list_monitors"), tool_call("get_monitor", monitor_id="mon_00000000"), text_reply(f"You have one monitor, {m.monitor_id}."))
    r = handle(a, st, O(intent="QUERY", question="what am I monitoring?"))
    assert r.outcome == "ANSWER" and m.monitor_id in r.answer
    first_result = a.client.calls[1]["messages"][2]["content"][0]
    assert first_result["type"] == "tool_result" and m.monitor_id in first_result["content"] and not first_result["is_error"]
    assert a.client.calls[2]["messages"][4]["content"][0]["is_error"]  # unknown monitor id is reported back, not raised


def test_query_stops_after_step_limit(st):
    steps = load_settings().agents.db_agent.max_graph_steps
    r = handle(app(*[tool_call("list_sites")] * steps), st, O(intent="QUERY", question="?"))
    assert r.outcome == "BLOCKED" and "too many lookups" in r.message


# ---- real API calls, router → DB agent: pytest -m live ----

@pytest.fixture
def live(st):
    a = App()
    return lambda text, **kw: handle(a, st, route(a, text), **kw)


@pytest.mark.live
def test_live_create_monitor_with_schedule(st, live):
    r = live("Check acme.io/careers every Friday at 8am for new backend jobs")
    assert r.outcome == "BUILD_PARSER" and monitors.get_monitor(st, r.monitor_id).schedule.cron == "0 8 * * 5"


@pytest.mark.live
def test_live_monitor_reuses_matching_parser(st, live):
    p = built_parser(st)
    r = live("Monitor acme.io/jobs daily and tell me about new job postings")
    assert r.outcome == "REUSE_PARSER" and r.parser_id == p.parser_id


@pytest.mark.live
def test_live_picks_record_from_description(st, live):
    jobs = monitors.create_monitor(st, "acme.io/jobs", "new backend job postings", DAILY)
    monitors.create_monitor(st, "shop.example.com/sale", "price drops on sale items", DAILY)
    r = live("pause the job postings monitor")
    assert r.outcome == "DONE" and r.monitor_id == jobs.monitor_id and not monitors.get_monitor(st, jobs.monitor_id).enabled


@pytest.mark.live
def test_live_ambiguous_reference(st, live):
    for path, obj in (("jobs", "job postings"), ("pricing", "plan prices")): monitors.create_monitor(st, f"acme.io/{path}", obj, DAILY)
    r = live("delete the acme monitor")
    assert r.outcome == "AMBIGUOUS" and len(r.candidates) == 2 and len(monitors.list_monitors(st)) == 2


@pytest.mark.live
def test_live_reference_to_missing_record(st, live):
    monitors.create_monitor(st, "acme.io/jobs", "job postings", DAILY)
    assert live("delete my amazon price monitor").outcome == "NOT_FOUND"


@pytest.mark.live
def test_live_query_answer(st, live):
    m = monitors.create_monitor(st, "acme.io/jobs", "job postings", DAILY)
    monitors.update_monitor(st, m.monitor_id, enabled=False)
    r = live("which of my monitors are paused?")
    assert r.outcome == "ANSWER" and m.monitor_id in r.answer
