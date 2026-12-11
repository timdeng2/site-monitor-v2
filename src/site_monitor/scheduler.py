import argparse
import asyncio
import logging
import sys
import time
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo

from site_monitor import usage, workflows
from site_monitor.agents.factory import App
from site_monitor.agents.db_agent import local_time
from site_monitor.db import monitors
from site_monitor.db.storage import Storage
from site_monitor.runner import RunLocked

log = logging.getLogger("site_monitor.scheduler")


def describe(res: workflows.MonitorRun) -> str:
    r = res.run.run
    text = f"{r.status}: {r.items_found} items"
    if counts := Counter(c.change_type for c in res.run.changes): text += ", " + ", ".join(f"{n} {k}" for k, n in sorted(counts.items()))
    elif r.status != "failed": text += ", no changes"
    if r.error_type: text += f" | {r.error_type}: {r.error_message[:200]}"
    if res.first_failure: text = f"failed ({res.first_failure.run.error_type}), repaired to v{r.parser_version}, re-run {text}"
    elif res.repair: text += f" | repair failed: {res.repair.error[:200]}"
    elif res.repair_skipped and r.status == "failed": text += f" | not repaired: {res.repair_skipped}"
    return text


# run every due monitor once (at most max_concurrent_jobs at a time); one monitor's failure never stops the others
# each monitor gets its own usage trace (kind scheduled, or scheduled_repair when the parser agent repaired it); debug logs its step table
async def tick(app: App, store: Storage, at: str | None = None, sandbox=None, fetch=None, summarize: bool = True, debug: bool = False) -> dict[str, workflows.MonitorRun | str]:
    due = monitors.due_monitors(store, at)
    sem = asyncio.Semaphore(app.settings.scraping.max_concurrent_jobs)
    results: dict[str, workflows.MonitorRun | str] = {}

    async def one(m):
        async with sem:
            started = time.monotonic()
            try:
                with usage.trace(store, "scheduled", m.monitor_id) as tr:
                    res = await workflows.run_monitor(app, store, m.monitor_id, "scheduled", sandbox=sandbox, fetch=fetch, summarize=summarize)
                results[m.monitor_id] = res
                (log.info if res.run.run.status != "failed" else log.warning)(f"{m.monitor_id} ({m.objective[:40]}) {describe(res)} [{time.monotonic() - started:.1f}s]" + (f" | {usage.one_line(tr.trace)}" if tr.trace.total and tr.trace.total.calls else ""))
                if res.summary and res.summary.headline != "No changes": log.info(f"{m.monitor_id} summary: {res.summary.headline}")
                if debug:
                    for line in usage.format_table(tr.trace): log.info(f"{m.monitor_id} {line}")
            except RunLocked:
                results[m.monitor_id] = "skipped: already running"
                log.info(f"{m.monitor_id} skipped: a run is already in progress")
            except Exception as e:
                results[m.monitor_id] = f"error: {type(e).__name__}: {e}"
                log.exception(f"{m.monitor_id} ({m.objective[:40]}) crashed: {type(e).__name__}: {e}")
    await asyncio.gather(*(one(m) for m in due))
    return results


def next_due(store: Storage) -> str:
    upcoming = sorted((m.next_run_at, m.monitor_id) for m in monitors.list_monitors(store, enabled=True) if m.parser_id and m.next_run_at)
    return f"next run: {upcoming[0][1]} at {local_time(store, upcoming[0][0])}" if upcoming else "no enabled monitors with a parser"


async def loop(app: App, store: Storage, interval: float = 60, once: bool = False, sandbox=None, fetch=None, stop: asyncio.Event | None = None, debug: bool = False) -> None:
    stop = stop or asyncio.Event()
    if sandbox is None:
        from site_monitor.sandbox import Sandbox
        sandbox = Sandbox(app.settings)  # one instance, so its per-site browser lock covers concurrent runs
    log.info(f"scheduler started (timezone {store.timezone}, every {interval:.0f}s, up to {app.settings.scraping.max_concurrent_jobs} monitors at once); {next_due(store)}")
    while not stop.is_set():
        if await tick(app, store, sandbox=sandbox, fetch=fetch, debug=debug): log.info(next_due(store))
        if once: break
        try: await asyncio.wait_for(stop.wait(), timeout=interval)
        except (asyncio.TimeoutError, TimeoutError): pass


# log times use the scheduler's timezone, matching the "next run" times
def setup_logging(log_file: str | None = None, timezone: str = "UTC") -> None:
    zone = ZoneInfo(timezone)
    fmt = logging.Formatter(f"%(asctime)s {datetime.now(zone).strftime('%Z')} %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    fmt.converter = lambda secs: datetime.fromtimestamp(secs, zone).timetuple()
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if log_file: handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    for h in handlers: h.setFormatter(fmt)
    for lg in (log, logging.getLogger("site_monitor.llm")):  # scheduler lines plus one line per model call (e.g. during repairs)
        lg.handlers, lg.propagate = handlers, False
        lg.setLevel(logging.INFO)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m site_monitor.scheduler", description="Run due monitors on their schedules (foreground; Ctrl+C to stop).")
    ap.add_argument("--once", action="store_true", help="run whatever is due now, then exit")
    ap.add_argument("--interval", type=float, default=60, help="seconds between checks (default 60)")
    ap.add_argument("--log-file", help="also append log lines to this file")
    ap.add_argument("--debug", action="store_true", help="log each run's time and tokens per step")
    args = ap.parse_args(argv)
    app = App()
    setup_logging(args.log_file, app.settings.scheduler.timezone)
    store = Storage.from_settings(app.settings)
    try: asyncio.run(loop(app, store, args.interval, args.once, debug=args.debug))
    except KeyboardInterrupt: log.info("scheduler stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
