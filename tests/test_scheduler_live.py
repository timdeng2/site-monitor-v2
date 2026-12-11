import asyncio
import time

import pytest

from site_monitor import scheduler
from site_monitor.agents.db_agent import handle
from site_monitor.agents.factory import App
from site_monitor.agents.router import route
from site_monitor.db import monitors, parsers
from site_monitor.db.models import Schedule
from site_monitor.db.storage import Storage
from site_monitor.sandbox import Sandbox
from site_monitor.workflows import follow_up
from test_parser_agent_live import SITE_WARNING, numbers, strings

pytestmark = [pytest.mark.live, pytest.mark.live_site]

ROUNDS, GAP_SECONDS = 3, 30
EVERYONE_DUE = "2099-01-01T00:00:00Z"  # tick(at=...) treats every monitor as due, since cron can't express 30 seconds
SITES = {
    "ashby": ("Monitor https://jobs.ashbyhq.com/apex-technology-inc daily and tell me about new job postings", lambda items: len(items) >= 3, "at least 3 job postings"),
    "chess": ("https://www.chess.com/member/magnuscarlsen Track this user's chess.com blitz and bullet rating", lambda items: len([n for n in numbers(items) if n > 3000]) >= 2,
              "two ratings above 3000"),
    "imdb": ("https://www.imdb.com/chart/toptv/ Fetch the top 10 best tv shows", lambda items: any("breaking bad" in s.lower() for i in items for s in strings(i)), "'Breaking Bad' among the shows"),
}


# build each site's parser from its prompt; a one-off parser (no monitor) gets a monitor attached so the scheduler can run it
def build_monitors(app: App, st: Storage) -> dict[str, str]:
    out = {}
    for name, (prompt, _, _) in SITES.items():
        res = handle(app, st, req := route(app, prompt))
        if res.outcome not in ("BUILD_PARSER", "REUSE_PARSER"): pytest.fail(f"{name}: DB agent returned {res.outcome}: {res.message} (router: {req.intent}, missing {req.missing_fields})")
        outcome, _ = asyncio.run(follow_up(app, st, res, ask=lambda q: "I have no more information; use your best judgement."))
        if outcome and outcome.status != "done": pytest.fail(f"{name}: parser agent did not finish: {outcome.error}\n{SITE_WARNING}")
        parser_id = outcome.result["parser_id"] if outcome else res.parser_id
        assert parser_id, f"{name}: no parser was built or reused"
        mon = next((m for m in monitors.list_monitors(st) if m.parser_id == parser_id), None)  # never filter with parser_id=None (that means "any")
        if mon is None:
            meta = parsers.get_parser(st, parser_id)
            mon = monitors.create_monitor(st, meta.url, meta.objective, Schedule(cron="0 9 * * *", text="daily"), parser_id=parser_id)
        out[name] = mon.monitor_id
        print(f"built {name}: parser {parser_id}, monitor {mon.monitor_id}", flush=True)
    return out


def test_scheduler_runs_three_live_monitors_three_times(tmp_path, record_property):
    app, st = App(), Storage(tmp_path / "data", tmp_path / "attachments")
    scheduler.setup_logging(timezone=st.timezone)
    started = time.monotonic()
    ids = build_monitors(app, st)
    by_id = {mid: name for name, mid in ids.items()}
    sandbox = Sandbox(app.settings)
    rounds: list[dict[str, scheduler.workflows.MonitorRun | str]] = []
    for r in range(ROUNDS):
        if r: time.sleep(GAP_SECONDS)
        print(f"\n--- scheduler round {r + 1} ---", flush=True)
        rounds.append(asyncio.run(scheduler.tick(app, st, at=EVERYONE_DUE, sandbox=sandbox)))
    record_property("stats", {"outcome": "done", "items": {n: [rd[mid].run.run.items_found if not isinstance(rd[mid], str) else rd[mid] for rd in rounds] for n, mid in ids.items()},
                              "seconds": round(time.monotonic() - started)})
    problems = []
    for r, results in enumerate(rounds, 1):
        for mid, res in results.items():
            name = by_id[mid]
            if isinstance(res, str): problems.append(f"round {r} {name}: {res}"); continue
            run = res.run.run
            if run.status == "failed": problems.append(f"round {r} {name}: failed {run.error_type}: {run.error_message}"); continue
            if not SITES[name][1](res.run.items): problems.append(f"round {r} {name}: expected {SITES[name][2]}, got {res.run.items[:2]}")
            if r > 1 and (removed := [c.item_key for c in res.run.changes if c.change_type == "removed"]): problems.append(f"round {r} {name}: unexpected removals {removed[:5]}")
    for name, mid in ids.items():
        counts = [rd[mid].run.run.items_found for rd in rounds if not isinstance(rd.get(mid), str)]
        if len(set(counts)) > 1: problems.append(f"{name}: item counts changed between rounds {counts}")
        print(f"{name}: items per round {counts}, runs recorded {len(rounds)}", flush=True)
    if problems: pytest.fail("\n".join(problems) + f"\n{SITE_WARNING}")
