import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass

from site_monitor import guardrails, retrieval, runner, usage
from site_monitor.agents import summarizer
from site_monitor.agents.db_agent import DbResult, ParserJob
from site_monitor.agents.factory import App
from site_monitor.agents.parser_agent import make_context
from site_monitor.agents.parser_graph import Outcome, run_job
from site_monitor.db import history, monitors, parsers
from site_monitor.db.models import RunSummary
from site_monitor.db.storage import Storage


@dataclass
class MonitorRun:
    run: runner.RunResult  # the final run (the re-run, when a repair succeeded)
    first_failure: runner.RunResult | None = None  # the failed run that led to a repair
    repair: Outcome | None = None  # the repair job's outcome, when one ran
    repair_skipped: str = ""  # why a failed run was not repaired
    summary: RunSummary | None = None  # written when run_monitor(summarize=True)

    @property
    def repaired(self) -> bool: return bool(self.repair and self.repair.status == "done")


# what the repair agent is told about the failure, plus what good output looked like last time
def failure_report(store: Storage, monitor_id: str, failed: runner.RunResult) -> str:
    r = failed.run
    lines = [f"{r.error_type}: {r.error_message}", f"Pages fetched: {r.pages_fetched}; items found: {r.items_found}; parser version: v{r.parser_version}."]
    if failed.crawl.parse_errors: lines.append(f"First parse error:\n{failed.crawl.parse_errors[0][-1500:]}")
    if failed.crawl.fetch_errors: lines.append(f"First fetch error: {' '.join(failed.crawl.fetch_errors[0])[:500]}")
    if snap := history.latest_snapshot(store, monitor_id, complete_only=True):
        sample = json.dumps([i.data for i in snap.items[:2]], ensure_ascii=False, default=str)[:1500]
        lines.append(f"The last good run ({snap.taken_at}) found {len(snap.items)} items, for example: {sample}")
    return "\n".join(lines)


# run a monitor; if the run fails in a way a new parser version could fix, repair it (bounded per day) and run again
async def run_monitor(app: App, store: Storage, monitor_id: str, trigger: str = "manual", params: dict | None = None, repair: bool = True, sandbox=None,
                      fetch=None, summarize: bool = False) -> MonitorRun:
    res = await _run_and_repair(app, store, monitor_id, trigger, params, repair, sandbox, fetch)
    if res.run.run.status != "failed" and app.settings.retrieval.sync_after_runs:  # index the items now, before old snapshots are pruned; never break a run over it
        try: await asyncio.to_thread(retrieval.sync, store, app.settings, monitor_id)
        except Exception as e: logging.getLogger("site_monitor").warning(f"could not update the search index after run {res.run.run.run_id}: {e}")
    if summarize:  # a summary is a nice-to-have: never let it break a run
        try:
            with usage.step("summarizer"): res.summary = await asyncio.to_thread(summarizer.summarize_run, app, store, res.run.run, res.first_failure, res.repair, res.repair_skipped)
        except Exception as e: logging.getLogger("site_monitor").warning(f"could not summarize run {res.run.run.run_id}: {e}")
    return res


async def _run_and_repair(app: App, store: Storage, monitor_id: str, trigger: str, params: dict | None, repair: bool, sandbox, fetch) -> MonitorRun:
    m = monitors.get_monitor(store, monitor_id)
    with usage.step("crawl"): first = await runner.run_parser(app.settings, store, m.parser_id, params, monitor_id, trigger, sandbox=sandbox, fetch=fetch)
    if first.run.status != "failed": return MonitorRun(first)
    m = monitors.get_monitor(store, monitor_id)
    cap = app.settings.agents.parser_agent.max_repairs_per_monitor_per_day
    if not repair: return MonitorRun(first, repair_skipped="repair turned off for this run")
    if first.run.error_type not in guardrails.REPAIRABLE: return MonitorRun(first, repair_skipped=f"{first.run.error_type} is not something a new parser version can fix")
    if not guardrails.repair_allowed(first.run.error_type, m.repair_attempts, cap): return MonitorRun(first, repair_skipped=f"repair limit reached ({cap} per day)")
    monitors.record_repair_attempt(store, monitor_id)
    meta = parsers.get_parser(store, m.parser_id)
    job = ParserJob(site_id=meta.site_id, url=meta.url, monitor_id=monitor_id, parser_id=meta.parser_id, objective=meta.objective)
    try:
        with usage.step("repair"): outcome = await run_job(make_context(app, store, job, "repair", sandbox=sandbox, failure=failure_report(store, monitor_id, first), fetch=fetch), ask=None)
    except Exception as e: outcome = Outcome("failed", error=f"repair job crashed: {type(e).__name__}: {e}")  # e.g. the model API is down: report, don't lose the run
    if outcome.status != "done": return MonitorRun(first, repair=outcome)
    with usage.step("rerun"): again = await runner.run_parser(app.settings, store, m.parser_id, params, monitor_id, trigger, sandbox=sandbox, fetch=fetch)
    return MonitorRun(again, first_failure=first, repair=outcome)


def ctx_mode(result: DbResult) -> str: return "build" if result.outcome == "BUILD_PARSER" else "revise"


# carry out what the DB agent decided: build or revise a parser (asking the user through `ask`), run things, and give a
# new monitor its first run so it has a starting snapshot. Returns (parser agent outcome or None, run result or None).
async def follow_up(app: App, store: Storage, result: DbResult, ask: Callable[[dict], str] | None = None, sandbox=None,
                    fetch=None, summarize: bool = False) -> tuple[Outcome | None, runner.RunResult | None]:
    outcome, run = None, None
    if result.outcome in ("BUILD_PARSER", "REVISE_PARSER") and result.job:
        ctx = make_context(app, store, result.job, ctx_mode(result), sandbox=sandbox, fetch=fetch)
        with usage.step(f"parser_{ctx_mode(result)}"): outcome = await run_job(ctx, ask)
        if outcome.status != "done": return outcome, None
        if result.outcome == "REVISE_PARSER" and result.job.monitor_id:  # show the revised monitor's new data right away
            return outcome, (await run_monitor(app, store, result.job.monitor_id, "manual", sandbox=sandbox, fetch=fetch, summarize=summarize)).run
    if result.outcome == "RUN" and result.run:
        if result.run.monitor_id: run = (await run_monitor(app, store, result.run.monitor_id, "manual", result.run.params, sandbox=sandbox, fetch=fetch, summarize=summarize)).run
        else:
            with usage.step("crawl"): run = await runner.run_parser(app.settings, store, result.run.parser_id, result.run.params, None, "manual", sandbox=sandbox, fetch=fetch)
    elif result.first_run and result.monitor_id and monitors.get_monitor(store, result.monitor_id).parser_id:
        run = (await run_monitor(app, store, result.monitor_id, "manual", sandbox=sandbox, fetch=fetch, summarize=summarize)).run
    return outcome, run
