import json
import re
from typing import Any

from site_monitor.agents.factory import App
from site_monitor.agents.router import AllRequired
from site_monitor.db import history, monitors
from site_monitor.db.models import Change, Run, RunSummary, Snapshot
from site_monitor.db.storage import NotFound, Storage, now, parse_ts

LABEL_FIELDS = ("title", "name", "label", "username", "headline", "subject")
TEXT_CAP = 160


class SummaryOut(AllRequired):
    headline: str  # one sentence: the most important thing that happened
    details: list[str] = []  # one line per notable change or group of changes
    failures: list[str] = []  # one line per failed or incomplete run, in plain words


# ---- digest: compact, bounded facts built by code; the model sees nothing else ----

def _clip(v: Any) -> Any:
    if isinstance(v, str): return v if len(v) <= TEXT_CAP else v[:TEXT_CAP] + "…"
    if isinstance(v, list): return [_clip(x) for x in v[:8]] + ([f"+{len(v) - 8} more"] if len(v) > 8 else [])
    if isinstance(v, dict): return {k: _clip(x) for k, x in list(v.items())[:12]}
    return v


def item_label(data: dict, key: str) -> str:
    for f in LABEL_FIELDS:
        if isinstance(data.get(f), str) and data[f].strip(): return _clip(data[f].strip())
    return _clip(key)


# the key goes along with the label: items sharing a label (e.g. one per time control) are told apart by their key
def change_entry(c: Change, before: dict, after: dict) -> dict:
    data = after if c.change_type != "removed" else before
    e = {"type": c.change_type, "item": item_label(data or before, c.item_key)}
    if e["item"] != _clip(c.item_key): e["key"] = _clip(c.item_key)
    if c.change_type == "added": e["values"] = _clip(after)
    if c.change_type == "modified": e["changes"] = {f: [_clip(before.get(f)), _clip(after.get(f))] for f in c.changed_fields}
    return e


def _monitor_info(store: Storage, monitor_id: str | None) -> dict:
    if not monitor_id: return {}
    try: m = monitors.get_monitor(store, monitor_id)
    except NotFound: return {"monitor_id": monitor_id, "note": "monitor has been deleted"}
    return {"monitor_id": m.monitor_id, "objective": m.objective, "url": m.url}


def _run_info(r: Run) -> dict:
    out = {"run_id": r.run_id, "status": r.status, "trigger": r.trigger, "finished_at": r.finished_at, "items_found": r.items_found, "parser_version": r.parser_version}
    if r.error_type or r.error_message: out.update(error_type=r.error_type, error_message=r.error_message[:300])
    return out


def _entries(store: Storage, changes: list[Change], cap: int) -> list[dict]:
    pairs: dict[str, tuple[Snapshot | None, Snapshot | None]] = {}
    out = []
    for c in changes[:cap]:
        if c.run_id not in pairs: pairs[c.run_id] = history.snapshot_pair(store, c.monitor_id, c.run_id)
        prev, cur = pairs[c.run_id]
        out.append(change_entry(c, next((i.data for i in prev.items if i.key == c.item_key), {}) if prev else {}, next((i.data for i in cur.items if i.key == c.item_key), {}) if cur else {}))
    return out


def run_digest(store: Storage, run: Run, cap: int = 100, repair_note: str = "") -> dict:
    changes = history.list_changes(store, run_id=run.run_id, limit=10_000)
    counts = {t: sum(c.change_type == t for c in changes) for t in ("added", "modified", "removed")}
    d = {"monitor": _monitor_info(store, run.monitor_id), "runs": [_run_info(run)], "counts": counts, "changes": _entries(store, changes, cap), "more_changes": max(0, len(changes) - cap)}
    if repair_note: d["repair"] = repair_note
    return d


def period_digest(store: Storage, since: str, monitor_id: str | None = None, cap: int = 100) -> dict:
    runs = [r for r in history.list_runs(store, monitor_id=monitor_id, limit=10_000) if r.monitor_id and parse_ts(r.started_at) >= parse_ts(since)]
    changes = history.list_changes(store, monitor_id=monitor_id, since=since, limit=10_000)
    groups = []
    for mid in sorted({r.monitor_id for r in runs} | {c.monitor_id for c in changes}):
        mine = [c for c in changes if c.monitor_id == mid]
        bad = [_run_info(r) for r in runs if r.monitor_id == mid and r.status != "success"]
        groups.append({"monitor": _monitor_info(store, mid), "runs_total": sum(r.monitor_id == mid for r in runs), "problem_runs": bad[:10],
                       "counts": {t: sum(c.change_type == t for c in mine) for t in ("added", "modified", "removed")}, "changes": _entries(store, mine, cap), "more_changes": max(0, len(mine) - cap)})
        cap = max(0, cap - len(mine))  # the cap is shared across monitors
    return {"period_since": since, "monitors": groups}


def has_news(d: dict) -> bool:
    groups = d.get("monitors", [d])
    return any(g.get("changes") or g.get("more_changes") or g.get("problem_runs") or any(r["status"] != "success" for r in g.get("runs", [])) for g in groups)


# ---- grounding: every number in the summary must come from the digest (or be a difference of a before/after pair) ----

NUM = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)*")
ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2})(?::(\d{2}))?)?")
SKIP_KEYS = {"run_id", "monitor_id", "url", "item_key", "key"}


def _norm(n: str) -> str:
    n = n.replace(",", "")
    try: return format(float(n), "g") if "." in n else str(int(n))
    except ValueError: return n


# values: numbers in the data (any number may match them); date_parts: pieces of timestamps (only whole numbers may match)
def allowed_numbers(d: dict) -> tuple[set[str], set[str]]:
    values, date_parts = {str(i) for i in range(11)}, set()

    def add_text(t: str):
        if m := ISO.match(t): date_parts.update(str(int(x)) for x in m.groups() if x)
        else: values.update(_norm(x) for x in NUM.findall(t))

    def walk(o, key=""):
        if key in SKIP_KEYS or key.endswith("_id"): return
        if isinstance(o, bool): return
        if isinstance(o, (int, float)): values.add(_norm(str(o)))
        elif isinstance(o, str): add_text(o)
        elif isinstance(o, dict):
            for k, v in o.items():
                if k == "changes" and isinstance(v, dict):
                    for pair in v.values():
                        try: a, b = (float(str(x).replace(",", "")) for x in pair); values.update({_norm(str(abs(b - a))), _norm(str(round(abs(b - a), 2)))})
                        except (TypeError, ValueError): pass
                walk(v, k)
        elif isinstance(o, list):
            for v in o: walk(v, key)
    walk(d)
    return values, date_parts


def ungrounded(out: SummaryOut, d: dict) -> list[str]:
    values, date_parts = allowed_numbers(d)
    text = " ".join([out.headline, *out.details, *out.failures])
    return sorted({n for n in NUM.findall(text) if _norm(n) not in values and ("." in n or _norm(n) not in date_parts)})


# ---- writing the summary ----

def fallback(d: dict) -> RunSummary:
    details, failures, total = [], [], {"added": 0, "modified": 0, "removed": 0}
    for g in d.get("monitors", [d]):
        for t in total: total[t] += g.get("counts", {}).get(t, 0)
        for e in g.get("changes", []):
            if e["type"] == "modified": details.append(f"{e['item']}: " + "; ".join(f"{f} {a} → {b}" for f, (a, b) in e["changes"].items()))
            else: details.append(f"{e['item']}: {e['type']}")
        if g.get("more_changes"): details.append(f"… and {g['more_changes']} more changes")
        for r in [*g.get("runs", []), *g.get("problem_runs", [])]:
            if r["status"] != "success": failures.append(f"{g.get('monitor', {}).get('objective', 'run')}: {r['status']}" + (f" ({r.get('error_type')}: {r.get('error_message', '')})" if r.get("error_type") else ""))
        if g.get("repair"): failures.append(g["repair"])
    parts = [f"{n} {t}" for t, n in total.items() if n]
    headline = ("Changes: " + ", ".join(parts)) if parts else ("No changes" + ("; some runs had problems" if failures else ""))
    return RunSummary(headline=headline, details=details[:50], failures=failures[:20], created_at=now(), source="fallback")


def summarize(app: App, d: dict) -> RunSummary:
    if not has_news(d): return RunSummary(headline="No changes", created_at=now(), source="fallback")
    agent = app.agent("summarizer")
    messages = [{"role": "user", "content": "Summarize these monitoring records:\n" + json.dumps(d, ensure_ascii=False, default=str)}]
    try:
        for _ in range(2):
            out = agent.parse(messages, SummaryOut)
            if not (bad := ungrounded(out, d)): return RunSummary(**out.model_dump(), created_at=now())
            messages += [{"role": "assistant", "content": out.model_dump_json()},
                         {"role": "user", "content": f"These numbers are not in the records: {bad}. Use only numbers that appear in the records (or the difference between a before/after pair)."}]
    except Exception:
        pass  # model unavailable or failed: a plain listing is better than no summary
    return fallback(d)


def describe_repair(first_failure, repair, skipped: str) -> str:
    if first_failure and repair and repair.status == "done": return f"The first attempt failed ({first_failure.run.error_type}); the parser was repaired automatically and the run repeated."
    if repair: return f"Automatic repair failed: {repair.error[:200]}"
    return f"Not repaired: {skipped}" if skipped else ""


# summarize one monitor run (after repair, if any) and store the summary on its run record
def summarize_run(app: App, store: Storage, run: Run, first_failure=None, repair=None, repair_skipped: str = "") -> RunSummary:
    note = describe_repair(first_failure, repair, repair_skipped if run.status == "failed" else "")
    s = summarize(app, run_digest(store, run, app.settings.agents.summarizer.max_input_records, note))
    history.set_run_summary(store, run.run_id, s)
    return s


def report(app: App, store: Storage, since: str, monitor_id: str | None = None) -> RunSummary:
    return summarize(app, period_digest(store, since, monitor_id, app.settings.agents.summarizer.max_input_records))
