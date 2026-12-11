from pathlib import Path

from site_monitor.db.models import Trace
from site_monitor.db.storage import NotFound, Storage, atomic_write_json

# usage traces (usage.json): time and tokens per step for each request or run; the newest keep_traces are kept


def save_trace(store: Storage, trace: Trace) -> Trace:
    with store.transaction("usage", Trace) as traces:
        traces.append(trace)
        if len(traces) > store.keep_traces: traces[:] = traces[-store.keep_traces:]
    return trace


def get_trace(store: Storage, trace_id: str) -> Trace:
    for t in store.read("usage", Trace):
        if t.trace_id == trace_id: return t
    raise NotFound(f"no usage trace {trace_id}")


# newest first
def list_traces(store: Storage, since: str | None = None, kind: str | None = None, limit: int | None = None) -> list[Trace]:
    out = [t for t in reversed(store.read("usage", Trace)) if (since is None or t.started_at >= since) and (kind is None or t.kind == kind)]
    return out[:limit] if limit else out


# totals over traces, grouped by kind, by step and by model: {"by_kind": {...}, "by_step": {...}, "by_model": {...}, "total": {...}}
def totals(traces: list[Trace]) -> dict[str, dict]:
    keys = ("calls", "input_tokens", "cache_write_tokens", "cache_read_tokens", "output_tokens", "cost_usd")
    def add(group: dict, name: str, s, seconds=True, count=False):
        g = group.setdefault(name, {"traces": 0, "seconds": 0.0, **{k: 0 for k in keys}})
        for k in keys: g[k] = round(g[k] + getattr(s, k), 9)
        if seconds: g["seconds"] = round(g["seconds"] + s.seconds, 1)
        if count: g["traces"] += 1
    out: dict[str, dict] = {"by_kind": {}, "by_step": {}, "by_model": {}, "total": {}}
    for t in traces:
        if t.total: add(out["by_kind"], t.kind, t.total, count=True); add(out["total"], "all", t.total, count=True)
        for s in t.steps:
            add(out["by_step"], s.name, s, count=True)
            if s.calls and len(s.models) == 1: add(out["by_model"], s.models[0], s, seconds=False)
            elif s.calls: add(out["by_model"], " + ".join(s.models), s, seconds=False)  # a step that used several models
    out["total"] = out["total"].get("all", {"traces": 0, "seconds": 0.0, **{k: 0 for k in keys}})
    return out


# ---- parser agent transcripts (transcripts/<name>.json): the full conversation of a build, revise or repair ----

def save_transcript(store: Storage, name: str, payload: dict, keep: int = 20) -> Path:
    path = store.path("transcripts", f"{name}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    with store.lock():
        atomic_write_json(path, payload)
        old = sorted(path.parent.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[keep:]
        for p in old: p.unlink(missing_ok=True)
    return path
