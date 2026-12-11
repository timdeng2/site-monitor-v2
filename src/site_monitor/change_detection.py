import posixpath
import re
from urllib.parse import urlsplit, urlunsplit
from dataclasses import dataclass, field
from typing import Any

from site_monitor.db import history
from site_monitor.db.models import Change, OutputSchema, Snapshot, SnapshotItem
from site_monitor.db.storage import Storage, new_id, now


@dataclass
class NormalizeReport:
    received: int = 0
    kept: int = 0
    duplicates: int = 0
    empty_key: int = 0
    invalid: list[str] = field(default_factory=list)  # first few error messages

    @property
    def invalid_count(self) -> int: return self.received - self.kept - self.duplicates - self.empty_key


def _clean(v: Any) -> Any:
    if isinstance(v, str): return re.sub(r"\s+", " ", v).strip()
    if isinstance(v, list): return [_clean(x) for x in v]
    if isinstance(v, dict): return {k: _clean(x) for k, x in v.items()}
    return v


# returns the coerced value or raises ValueError; None is always allowed (field not found on the page)
def _coerce(value: Any, ftype: str) -> Any:
    if value is None: return None
    match ftype:
        case "string" | "datetime": return value if isinstance(value, str) else str(value)
        case "url":
            if not isinstance(value, str) or not re.match(r"^https?://", value): raise ValueError(f"not an absolute http(s) URL: {value!r}")
            return _resolve_dots(value)
        case "number":
            if isinstance(value, bool): raise ValueError(f"not a number: {value!r}")
            return value if isinstance(value, (int, float)) else float(str(value).replace(",", ""))
        case "integer":
            if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()): raise ValueError(f"not an integer: {value!r}")
            return int(value) if isinstance(value, (int, float)) else int(str(value).replace(",", ""))
        case "boolean":
            if isinstance(value, bool): return value
            raise ValueError(f"not a boolean: {value!r}")
        case "list":
            if isinstance(value, list): return value
            raise ValueError(f"not a list: {value!r}")
    return value


# a/b/../c → a/c, so one page always gets one key
def _resolve_dots(url: str) -> str:
    p = urlsplit(url)
    if "/." not in p.path: return url
    path = posixpath.normpath(p.path) + ("/" if p.path.endswith("/") else "")
    return urlunsplit((p.scheme, p.netloc, path, p.query, p.fragment))


def item_key(data: dict, key_fields: list[str]) -> str: return " | ".join("" if data.get(f) is None else str(data[f]) for f in key_fields)


# keep only schema fields, clean and type-check them, drop items with an empty or repeated key
def normalize(items: list[Any], schema: OutputSchema) -> tuple[list[SnapshotItem], NormalizeReport]:
    rep, out, seen = NormalizeReport(received=len(items)), [], set()
    for i, raw in enumerate(items):
        if not isinstance(raw, dict):
            if len(rep.invalid) < 5: rep.invalid.append(f"item {i} is not an object")
            continue
        try: data = {f.name: _coerce(_clean(raw.get(f.name)), f.type) for f in schema.fields}
        except (ValueError, TypeError) as e:
            if len(rep.invalid) < 5: rep.invalid.append(f"item {i}: {e}")
            continue
        key = item_key(data, schema.key_fields)
        if not key.replace("|", "").strip(): rep.empty_key += 1; continue
        if key in seen: rep.duplicates += 1; continue
        seen.add(key)
        out.append(SnapshotItem(key=key, data=data))
    rep.kept = len(out)
    return out, rep


# (change_type, key, changed_fields); the first run returns nothing, and removals need a complete run
def diff(current: list[SnapshotItem], complete: bool, latest: Snapshot | None, latest_complete: Snapshot | None) -> list[tuple[str, str, list[str]]]:
    if latest is None and latest_complete is None: return []
    known = {i.key: i.data for i in latest_complete.items} if latest_complete else {}
    if latest: known.update({i.key: i.data for i in latest.items})  # newest wins
    events = []
    for item in current:
        if item.key not in known: events.append(("added", item.key, []))
        elif fields := sorted(f for f in set(item.data) | set(known[item.key]) if item.data.get(f) != known[item.key].get(f)): events.append(("modified", item.key, fields))
    if complete:
        current_keys = {i.key for i in current}
        events += [("removed", k, []) for k in known if k not in current_keys]
    return events


# compare with history, then save the snapshot and change events; returns the saved changes
def record(store: Storage, monitor_id: str, run_id: str, parser_version: int, items: list[SnapshotItem], complete: bool) -> list[Change]:
    latest, latest_complete = history.latest_snapshot(store, monitor_id), history.latest_snapshot(store, monitor_id, complete_only=True)
    taken = now()
    changes = [Change(change_id=new_id("chg"), monitor_id=monitor_id, run_id=run_id, item_key=k, change_type=t, changed_fields=f, detected_at=taken) for t, k, f in diff(items, complete, latest, latest_complete)]
    history.save_snapshot(store, Snapshot(monitor_id=monitor_id, run_id=run_id, parser_version=parser_version, taken_at=taken, complete=complete, items=items))
    history.add_changes(store, changes)
    return changes
