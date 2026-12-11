import time

from site_monitor.db.models import Change, Run, RunSummary, Snapshot
from site_monitor.db.storage import NotFound, Storage, StorageError, is_valid_id, new_id, now, parse_ts


# ---- runs (runs.json) ----

def start_run(store: Storage, parser_id: str, parser_version: int, trigger: str, monitor_id: str | None = None, params: dict[str, str] = {}, trace_id: str | None = None) -> Run:
    run = Run(run_id=new_id("run"), parser_id=parser_id, monitor_id=monitor_id, trigger=trigger, params=dict(params), parser_version=parser_version, started_at=now(), trace_id=trace_id)
    with store.transaction("runs", Run) as runs: runs.append(run)
    return run


def _owner(r: Run) -> str: return r.monitor_id or r.parser_id


# set the outcome, then keep only the newest keep_runs finished runs per monitor (or per parser for one-off runs)
def finish_run(store: Storage, run_id: str, status: str, items_found: int = 0, pages_fetched: int = 0, error_type: str | None = None, error_message: str = "") -> Run:
    with store.transaction("runs", Run) as runs:
        i = next((i for i, r in enumerate(runs) if r.run_id == run_id), None)
        if i is None: raise NotFound(f"no run {run_id}")
        finished = now()
        run = runs[i] = Run.model_validate({**runs[i].model_dump(), "status": status, "items_found": items_found, "pages_fetched": pages_fetched, "error_type": error_type, "error_message": error_message[:500],
                                            "finished_at": finished, "duration_ms": int((parse_ts(finished) - parse_ts(runs[i].started_at)).total_seconds() * 1000)})
        mine = sorted((r for r in runs if _owner(r) == _owner(run) and r.status != "running"), key=lambda r: r.started_at, reverse=True)
        drop = {r.run_id for r in mine[store.keep_runs:]}
        runs[:] = [r for r in runs if r.run_id not in drop]
    return run


def set_run_summary(store: Storage, run_id: str, summary: RunSummary) -> Run:
    with store.transaction("runs", Run) as runs:
        run = next((r for r in runs if r.run_id == run_id), None)
        if run is None: raise NotFound(f"no run {run_id}")
        run.summary = summary
    return run


# the snapshot a run saved and the one before it (None when pruned or missing)
def snapshot_pair(store: Storage, monitor_id: str, run_id: str) -> tuple[Snapshot | None, Snapshot | None]:
    snaps = list_snapshots(store, monitor_id)  # newest first
    i = next((i for i, s in enumerate(snaps) if s.run_id == run_id), None)
    if i is None: return None, None
    return (snaps[i + 1] if i + 1 < len(snaps) else None), snaps[i]


def get_run(store: Storage, run_id: str) -> Run:
    for r in store.read("runs", Run):
        if r.run_id == run_id: return r
    raise NotFound(f"no run {run_id}")


def list_runs(store: Storage, monitor_id: str | None = None, parser_id: str | None = None, status: str | None = None, limit: int = 20) -> list[Run]:
    runs = [r for r in store.read("runs", Run) if (monitor_id is None or r.monitor_id == monitor_id) and (parser_id is None or r.parser_id == parser_id) and (status is None or r.status == status)]
    return sorted(reversed(runs), key=lambda r: r.started_at, reverse=True)[:limit]  # stable sort over newest-first input: same-second runs stay newest first


# ---- snapshots (history/<monitor_id>/<taken_at>_<time_ns>_<run_id>.json; names sort by time and are Windows-safe) ----

def _snapshot_dir(store: Storage, monitor_id: str):
    if not is_valid_id(monitor_id, "mon"): raise StorageError(f"not a monitor id: {monitor_id!r}")
    return store.path("history", monitor_id)


def save_snapshot(store: Storage, snapshot: Snapshot) -> None:
    d = _snapshot_dir(store, snapshot.monitor_id)
    with store.lock():
        # time_ns keeps snapshots taken within the same second in order
        store.write_file(d / f"{snapshot.taken_at.replace('-', '').replace(':', '')}_{time.time_ns()}_{snapshot.run_id}.json", snapshot)
        for old in sorted(d.glob("*.json"), reverse=True)[store.keep_snapshots:]: old.unlink()


def list_snapshots(store: Storage, monitor_id: str) -> list[Snapshot]:
    d = _snapshot_dir(store, monitor_id)
    return [store.read_file(p, Snapshot) for p in sorted(d.glob("*.json"), reverse=True)] if d.exists() else []


# what the next run is compared against; complete_only for deciding removals
def latest_snapshot(store: Storage, monitor_id: str, complete_only: bool = False) -> Snapshot | None:
    return next((s for s in list_snapshots(store, monitor_id) if s.complete or not complete_only), None)


# ---- change events (changes.json, kept forever) ----

def add_changes(store: Storage, changes: list[Change]) -> None:
    if changes:
        with store.transaction("changes", Change) as existing: existing.extend(changes)


def list_changes(store: Storage, monitor_id: str | None = None, run_id: str | None = None, since: str | None = None, limit: int = 50) -> list[Change]:
    out = [c for c in store.read("changes", Change) if (monitor_id is None or c.monitor_id == monitor_id) and (run_id is None or c.run_id == run_id) and (since is None or parse_ts(c.detected_at) >= parse_ts(since))]
    return sorted(out, key=lambda c: c.detected_at, reverse=True)[:limit]
