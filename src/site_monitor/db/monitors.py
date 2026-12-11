import shutil
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from croniter import croniter

from site_monitor.db import sites
from site_monitor.db.models import Monitor, Schedule
from site_monitor.db.storage import NotFound, Storage, StorageError, new_id, now, parse_ts

EDITABLE = {"url", "objective", "requested_fields", "params", "schedule", "enabled", "parser_id"}


# next cron time after `after`, evaluated in the configured timezone, returned as UTC
def next_run(cron: str, timezone: str, after: str | None = None) -> str:
    start = (parse_ts(after) if after else datetime.now(UTC)).astimezone(ZoneInfo(timezone))
    return croniter(cron, start).get_next(datetime).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_parser(store: Storage, parser_id: str, site_id: str) -> None:
    from site_monitor.db import parsers  # avoid import cycle
    if parsers.get_parser(store, parser_id).site_id != site_id: raise StorageError(f"parser {parser_id} belongs to a different site")


def list_monitors(store: Storage, site_id: str | None = None, parser_id: str | None = None, enabled: bool | None = None) -> list[Monitor]:
    return [m for m in store.read("monitors", Monitor) if (site_id is None or m.site_id == site_id) and (parser_id is None or m.parser_id == parser_id) and (enabled is None or m.enabled == enabled)]


def get_monitor(store: Storage, monitor_id: str) -> Monitor:
    for m in store.read("monitors", Monitor):
        if m.monitor_id == monitor_id: return m
    raise NotFound(f"no monitor {monitor_id}")


def create_monitor(store: Storage, url: str, objective: str, schedule: Schedule, requested_fields: list[str] = [], params: dict[str, str] = {}, parser_id: str | None = None) -> Monitor:
    url = sites.normalize_url(url)
    with store.lock():
        site = sites.get_or_create_site(store, url)
        if parser_id: _check_parser(store, parser_id, site.site_id)
        m = Monitor(monitor_id=new_id("mon"), site_id=site.site_id, parser_id=parser_id, url=url, objective=objective, requested_fields=list(requested_fields), params=dict(params),
                    schedule=schedule, created_at=now(), next_run_at=next_run(schedule.cron, store.timezone))
        with store.transaction("monitors", Monitor) as monitors: monitors.append(m)
    return m


# a new URL must stay on the same site; a different site means a new monitor
def update_monitor(store: Storage, monitor_id: str, **changes) -> Monitor:
    if bad := set(changes) - EDITABLE: raise StorageError(f"cannot change {sorted(bad)}")
    if "url" in changes: changes["url"] = sites.normalize_url(changes["url"])
    with store.transaction("monitors", Monitor) as monitors:
        m = next((x for x in monitors if x.monitor_id == monitor_id), None)
        if m is None: raise NotFound(f"no monitor {monitor_id}")
        if "url" in changes and sites.site_host(changes["url"]) != sites.get_site(store, m.site_id).host: raise StorageError("the new URL is on a different site; create a new monitor instead")
        if changes.get("parser_id"): _check_parser(store, changes["parser_id"], m.site_id)
        for k, v in changes.items(): setattr(m, k, v)
        if "schedule" in changes or (changes.get("enabled") and m.next_run_at is None): m.next_run_at = next_run(m.schedule.cron, store.timezone)
    return m


# every attempt sets last_run_at; only scheduled runs move next_run_at
def record_run(store: Storage, monitor_id: str, at: str, success: bool, scheduled: bool) -> Monitor:
    with store.transaction("monitors", Monitor) as monitors:
        m = next((x for x in monitors if x.monitor_id == monitor_id), None)
        if m is None: raise NotFound(f"no monitor {monitor_id}")
        m.last_run_at = at
        if success: m.last_success_at = at
        if scheduled: m.next_run_at = next_run(m.schedule.cron, store.timezone, at)
    return m


# remember a repair attempt; only the last 20 are kept
def record_repair_attempt(store: Storage, monitor_id: str, at: str | None = None) -> Monitor:
    with store.transaction("monitors", Monitor) as monitors:
        m = next((x for x in monitors if x.monitor_id == monitor_id), None)
        if m is None: raise NotFound(f"no monitor {monitor_id}")
        m.repair_attempts = [*m.repair_attempts, at or now()][-20:]
    return m


def due_monitors(store: Storage, at: str | None = None) -> list[Monitor]:
    at = at or now()
    return [m for m in list_monitors(store, enabled=True) if m.parser_id and m.next_run_at and parse_ts(m.next_run_at) <= parse_ts(at)]


# runs and change events are kept; their monitor_id then refers to a deleted monitor
def delete_monitor(store: Storage, monitor_id: str) -> Monitor:
    with store.lock():
        m = get_monitor(store, monitor_id)
        with store.transaction("monitors", Monitor) as monitors: monitors[:] = [x for x in monitors if x.monitor_id != monitor_id]
        shutil.rmtree(store.path("history", monitor_id), ignore_errors=True)
        sites.delete_site_if_unused(store, m.site_id)
    return m
