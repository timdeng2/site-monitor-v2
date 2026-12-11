import asyncio
import re
import time
from typing import Any

import pytest

from site_monitor import runner, usage
from site_monitor.agents.db_agent import handle
from site_monitor.agents.factory import App
from site_monitor.agents.router import route
from site_monitor.db import parsers
from site_monitor.db.storage import Storage
from site_monitor.workflows import follow_up

pytestmark = [pytest.mark.live, pytest.mark.live_site]

SITE_WARNING = ("This test depends on a live website. The failure may come from the site changing its layout or data, blocking automated "
                "traffic, or a network problem; it does not necessarily mean the parser agent is at fault.")


# prompt → router → DB agent → parser agent (Opus, real browser and sandbox) → a real run; no documents, questions get a stock answer
def build_from_prompt(prompt: str, tmp_path, record_property) -> tuple[list[dict], dict]:
    st = Storage(tmp_path / "data", tmp_path / "attachments")
    try:
        with usage.trace(st, "request", prompt) as live: return _build(prompt, st, record_property)
    finally: print("\n" + "\n".join(usage.format_table(live.trace) + ["Events:"] + usage.format_events(live.trace)))  # time, tokens, cost per step and tool (the trace is complete once closed)


def _build(prompt: str, st: Storage, record_property) -> tuple[list[dict], dict]:
    app = App()
    started = time.monotonic()
    req = route(app, prompt)
    res = handle(app, st, req)
    if res.outcome not in ("BUILD_PARSER", "REUSE_PARSER"): pytest.fail(f"DB agent returned {res.outcome}: {res.message} (router: {req.intent})")
    outcome, run = asyncio.run(follow_up(app, st, res, ask=lambda q: "I have no more information; use your best judgement."))
    stats = {"intent": req.intent, "outcome": outcome.status if outcome else res.outcome, "turns": outcome.steps if outcome else 0,
             "tokens": {"input": outcome.usage.input_tokens, "cache_write": outcome.usage.cache_write_tokens, "cache_read": outcome.usage.cache_read_tokens,
                        "output": outcome.usage.output_tokens} if outcome else {}}
    if outcome and outcome.status != "done":
        stats["seconds"] = round(time.monotonic() - started)
        record_property("stats", stats)
        pytest.fail(f"parser agent did not finish: {outcome.error}\n{SITE_WARNING}")
    parser_id = outcome.result["parser_id"] if outcome else res.parser_id
    if run is None: run = asyncio.run(runner.run_parser(app.settings, st, parser_id))  # one-off parsers have no automatic first run
    meta = parsers.get_parser(st, parser_id)
    stats.update(items=len(run.items), run_status=run.run.status, fetch_mode=meta.fetch_mode, seconds=round(time.monotonic() - started), parser_id=parser_id)
    record_property("stats", stats)
    print(f"\n{prompt}\n→ {req.intent}, parser {parser_id} ({meta.fetch_mode}), run {run.run.status}: {len(run.items)} items; first: {run.items[:2]}")
    if run.run.status == "failed": pytest.fail(f"the built parser's run failed: {run.run.error_type}: {run.run.error_message}\n{SITE_WARNING}")
    return run.items, stats


def site_check(ok: bool, what: str, items: list[dict]) -> None:
    if not ok: pytest.fail(f"{what}\nFirst items: {items[:3]}\n{SITE_WARNING}")


def strings(obj: Any) -> list[str]:
    if isinstance(obj, str): return [obj]
    if isinstance(obj, dict): return [s for v in obj.values() for s in strings(v)]
    if isinstance(obj, list): return [s for v in obj for s in strings(v)]
    return []


def numbers(obj: Any) -> list[float]:
    if isinstance(obj, bool): return []
    if isinstance(obj, (int, float)): return [float(obj)]
    if isinstance(obj, str) and re.fullmatch(r"\s*\d[\d,]*(\.\d+)?\s*", obj): return [float(obj.replace(",", ""))]
    if isinstance(obj, dict): return [n for v in obj.values() for n in numbers(v)]
    if isinstance(obj, list): return [n for v in obj for n in numbers(v)]
    return []


def test_ashby_job_board(tmp_path, record_property):
    items, _ = build_from_prompt("Monitor https://jobs.ashbyhq.com/apex-technology-inc daily and tell me about new job postings", tmp_path, record_property)
    site_check(len(items) >= 3, f"expected at least 3 job postings, found {len(items)}", items)


def test_chess_com_ratings(tmp_path, record_property):
    items, _ = build_from_prompt("https://www.chess.com/member/magnuscarlsen Track this user's chess.com blitz and bullet rating", tmp_path, record_property)
    high = [n for n in numbers(items) if n > 3000]
    site_check(len(high) >= 2, f"expected two ratings above 3000 (blitz and bullet), found {high}", items)


def test_imdb_top_tv(tmp_path, record_property):
    items, _ = build_from_prompt("https://www.imdb.com/chart/toptv/ Fetch the top 10 best tv shows", tmp_path, record_property)
    site_check(len(items) >= 1, "expected at least 1 show", items)
    site_check(any("breaking bad" in s.lower() for i in items for s in strings(i)), "expected 'Breaking Bad' among the shows", items)
