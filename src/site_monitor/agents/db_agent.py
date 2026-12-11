import json
import re
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ValidationError

from site_monitor import retrieval
from site_monitor.agents.factory import AgentLLM, App
from site_monitor.agents.router import AllRequired, RouterOutput
from site_monitor.db import documents, history, monitors, parsers, sites
from site_monitor.db.models import Document, Monitor, ParserMeta, Schedule, Site
from site_monitor.db.storage import ID_PREFIXES, NotFound, Storage, StorageError, parse_ts

Outcome = Literal["DONE", "BUILD_PARSER", "REUSE_PARSER", "REVISE_PARSER", "RUN", "ANSWER", "NEEDS_CONFIRMATION", "BLOCKED", "AMBIGUOUS", "NOT_FOUND"]
MAX_CANDIDATES = 20
MAX_TOOL_CHARS = 8000


# ---- result handed back to the application ----

class Candidate(BaseModel):
    id: str
    label: str


class ParserJob(BaseModel):
    site_id: str
    url: str = ""  # page the parser starts from
    monitor_id: str | None = None
    parser_id: str | None = None  # set for revisions
    objective: str = ""
    requested_fields: list[str] = []
    instructions: str = ""
    request: str = ""  # what to change, for revisions
    doc_ids: list[str] = []  # guidance attached with this request


class RunRequest(BaseModel):
    parser_id: str
    monitor_id: str | None = None
    params: dict[str, str] = {}


class DbResult(BaseModel):
    outcome: Outcome
    message: str
    site_id: str | None = None
    monitor_id: str | None = None
    parser_id: str | None = None
    doc_id: str | None = None
    candidates: list[Candidate] = []
    confirm_summary: str = ""
    job: ParserJob | None = None
    run: RunRequest | None = None
    first_run: bool = False  # run the new monitor once right away to record its starting snapshot
    answer: str = ""

    @property
    def target_id(self) -> str | None: return self.monitor_id or self.parser_id or self.doc_id or self.site_id


# ---- model outputs (structured; every key required for the API) ----

class Pick(AllRequired):
    choice: Literal["one", "ambiguous", "none"]
    id: str = ""
    candidate_ids: list[str] = []


class Plan(AllRequired):
    cron: str = ""  # 5-field cron for the schedule text, in the configured timezone
    reuse_parser_id: str = ""
    requested_fields: list[str] = []
    parser_still_fits: bool = True


# ---- short record views for the model and for messages ----

def local_time(store: Storage, ts: str | None) -> str:
    return parse_ts(ts).astimezone(ZoneInfo(store.timezone)).strftime("%a %Y-%m-%d %H:%M %Z") if ts else "never"


def run_command(p: ParserMeta) -> str: return f"python data/parsers/{p.parser_id}/run.py" + (f"  # {p.usage}" if p.usage else "")


def view(rec: Any, full: bool = False) -> dict:
    if isinstance(rec, Monitor):
        v = {"monitor_id": rec.monitor_id, "url": rec.url, "objective": rec.objective, "schedule": rec.schedule.text, "enabled": rec.enabled, "parser_id": rec.parser_id,
             "last_run_at": rec.last_run_at, "last_success_at": rec.last_success_at, "next_run_at": rec.next_run_at}
    elif isinstance(rec, ParserMeta):
        v = {"parser_id": rec.parser_id, "title": rec.title, "objective": rec.objective, "url": rec.url, "fields": [f.name for f in rec.output_schema.fields],
             "params": [p.name for p in rec.params], "current_version": rec.current_version, "last_run_at": rec.last_run_at, "run_command": run_command(rec)}
    elif isinstance(rec, Site): v = {"site_id": rec.site_id, "host": rec.host, "status": rec.status, "last_error": rec.last_error}
    elif isinstance(rec, Document): v = {"doc_id": rec.doc_id, "filename": rec.filename, "kind": rec.kind, "site_id": rec.site_id, "added_at": rec.added_at}
    else: return rec.model_dump(mode="json")
    if full and hasattr(rec, "notes"): v["notes"] = [n.model_dump(mode="json") for n in rec.notes if not n.superseded]
    if full and isinstance(rec, ParserMeta): v["output_schema"], v["param_details"] = rec.output_schema.model_dump(), [p.model_dump() for p in rec.params]
    return v


def label(rec: Any) -> str:
    if isinstance(rec, Monitor): return f"monitor: {rec.objective} — {rec.url} ({rec.schedule.text})"
    if isinstance(rec, ParserMeta): return f"parser: {rec.title} — {rec.objective} — {rec.url}"
    if isinstance(rec, Site): return f"site: {rec.host}"
    return f"document: {rec.filename} ({rec.kind})"


def rec_id(rec: Any) -> str: return getattr(rec, "monitor_id", None) or getattr(rec, "parser_id", None) or getattr(rec, "doc_id", None) or rec.site_id


# ---- finding the record a reference means ----

KINDS = {"monitor": monitors.list_monitors, "parser": parsers.list_parsers, "site": sites.list_sites, "document": documents.list_documents}
STOPWORDS = {"the", "a", "an", "my", "one", "for", "of", "on", "to", "that", "this", "monitor", "parser", "script", "scraper", "site", "website", "document", "doc", "file", "about"}
ID_IN_TEXT = re.compile(rf"\b(?:{'|'.join(ID_PREFIXES)})_[0-9a-f]{{8}}\b")
HOST_RE = re.compile(r"(?:https?://)?((?:[a-z0-9-]+\.)+[a-z]{2,})(?:[/:?#]\S*)?", re.I)


def _words(text: str) -> set[str]: return {w.rstrip("s") for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 1 and w not in STOPWORDS}


def _host_of(rec: Any, store: Storage) -> str:
    if isinstance(rec, Site): return rec.host
    if isinstance(rec, (Monitor, ParserMeta)): return sites.site_host(rec.url)
    return sites.get_site(store, rec.site_id).host if rec.site_id else ""


# exact id → that record; a host in the text narrows to that site; otherwise all records or the best text matches
def candidates(store: Storage, ref: str, kinds: tuple[str, ...]) -> tuple[Any | None, list[Any]]:
    records = [r for k in kinds for r in KINDS[k](store)]
    if m := ID_IN_TEXT.search(ref):
        return next((r for r in records if rec_id(r) == m.group(0)), None), []
    if (h := HOST_RE.search(ref)) and (same := [r for r in records if _host_of(r, store) == h.group(1).lower().removeprefix("www.")]):
        rest = _words(HOST_RE.sub(" ", ref))
        return (same[0], []) if len(same) == 1 and not rest else (None, same)
    if len(records) <= MAX_CANDIDATES: return None, records
    want = _words(ref)
    scored = sorted(records, key=lambda r: len(want & _words(label(r))), reverse=True)
    return None, scored[:MAX_CANDIDATES]


def pick(agent: AgentLLM, ref: str, request: str, cands: list[Any]) -> Pick:
    lines = "\n".join(f"- {rec_id(r)}: {label(r)}" for r in cands)
    prompt = f"TASK: pick_record\nThe user referred to: {ref!r}\nTheir full request: {request}\n\nCandidates:\n{lines}"
    out = agent.parse(prompt, Pick)
    ids = {rec_id(r) for r in cands}
    if out.choice == "one" and out.id not in ids: return Pick(choice="ambiguous", candidate_ids=sorted(ids))
    out.candidate_ids = [i for i in out.candidate_ids if i in ids]
    return out


# ---- planning calls (schedule → cron, parser reuse, objective changes) ----

def plan(agent: AgentLLM, store: Storage, task: str, **facts) -> Plan:
    body = "\n".join(f"{k}: {json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v}" for k, v in facts.items())
    messages = [{"role": "user", "content": f"TASK: {task}\ntimezone: {store.timezone}\n{body}"}]
    for _ in range(2):
        out = agent.parse(messages, Plan)
        if not facts.get("schedule_text"): return out
        try:
            Schedule(cron=out.cron, text="x")
            return out
        except ValidationError as e:
            messages += [{"role": "assistant", "content": out.model_dump_json()}, {"role": "user", "content": f"'{out.cron}' is not a valid 5-field cron expression ({e.errors()[0]['msg']}). Fix it."}]
    raise ValueError(f"could not turn {facts['schedule_text']!r} into a schedule")


# ---- read-only tools for QUERY ----

def _limit(value: Any) -> int: return max(1, min(int(value or 20), 50))


QUERY_TOOLS: list[dict] = [
    {"name": "list_monitors", "description": "List monitors, optionally for one site_id or only enabled ones.", "input_schema": {"type": "object", "properties": {"site_id": {"type": "string"}, "enabled": {"type": "boolean"}}}},
    {"name": "get_monitor", "description": "One monitor with its notes.", "input_schema": {"type": "object", "properties": {"monitor_id": {"type": "string"}}, "required": ["monitor_id"]}},
    {"name": "list_parsers", "description": "List parsers (scripts), with output fields and the command to run each by hand.", "input_schema": {"type": "object", "properties": {"site_id": {"type": "string"}}}},
    {"name": "get_parser", "description": "One parser with notes, output schema, parameters and versions.", "input_schema": {"type": "object", "properties": {"parser_id": {"type": "string"}}, "required": ["parser_id"]}},
    {"name": "list_sites", "description": "List sites with their status.", "input_schema": {"type": "object", "properties": {}}},
    {"name": "get_site", "description": "One site with its notes.", "input_schema": {"type": "object", "properties": {"site_id": {"type": "string"}}, "required": ["site_id"]}},
    {"name": "list_runs", "description": "Recent runs, newest first. status: success, partial, failed or running.", "input_schema": {"type": "object", "properties": {
        "monitor_id": {"type": "string"}, "parser_id": {"type": "string"}, "status": {"type": "string"}, "limit": {"type": "integer"}}}},
    {"name": "list_changes", "description": "Change events (added/modified/removed items), newest first. since is a UTC timestamp like 2026-12-01T00:00:00Z.", "input_schema": {"type": "object", "properties": {
        "monitor_id": {"type": "string"}, "since": {"type": "string"}, "limit": {"type": "integer"}}}},
    {"name": "latest_items", "description": "Items from a monitor's most recent snapshot (what the site currently shows).", "input_schema": {"type": "object", "properties": {
        "monitor_id": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["monitor_id"]}},
    {"name": "list_documents", "description": "Stored documents (metadata only). Read one whole with read_document.", "input_schema": {"type": "object", "properties": {"site_id": {"type": "string"}}}},
    {"name": "read_document", "description": "One stored document (e.g. the user's resume or notes), whole and unchanged: PDF, image or text. Read it once when the question involves it.",
     "input_schema": {"type": "object", "properties": {"doc_id": {"type": "string"}}, "required": ["doc_id"]}},
    {"name": "search", "description": (
        "Search what the monitors have collected, by meaning and keywords: every item a monitor has ever seen (including items no longer listed; see present, first_seen, "
        "last_seen), notes on sites/monitors/parsers, and run summaries. Best matches first. Use it for content questions ('any posting mentioning Rust?', 'when did X first "
        "appear?') and to find items that fit a document after reading it; run several focused queries rather than one long one. Not for exact lookups (latest run, a record by ID)."),
     "input_schema": {"type": "object", "properties": {
         "query": {"type": "string"}, "kinds": {"type": "array", "items": {"type": "string", "enum": ["item", "note", "run_summary"]}}, "monitor_id": {"type": "string"},
         "include_removed": {"type": "boolean", "description": "also items no longer listed (default false)"},
         "since": {"type": "string", "description": "UTC timestamp: items first seen, or notes/summaries written, at or after it"},
         "limit": {"type": "integer", "description": "default 8, max 20"}}, "required": ["query"]}},
]


def hit_view(h) -> dict:
    v = {"kind": h.kind, "label": h.label, "monitor_id": h.monitor_id, "text": h.snippet, "score": h.score}
    if h.kind == "item": v.update(item_key=h.meta.get("key"), present=h.meta.get("present"), first_seen=h.meta.get("first_seen"), last_seen=h.meta.get("last_seen"))
    elif h.kind == "note": v.update(note_on=h.source_id, category=h.meta.get("category"))
    else: v.update(run_id=h.source_id)
    return {k: x for k, x in v.items() if x is not None}


def run_tool(store: Storage, name: str, args: dict, settings=None) -> Any:
    lim = _limit(args.get("limit"))
    match name:
        case "list_monitors": return [view(m) for m in monitors.list_monitors(store, site_id=args.get("site_id"), enabled=args.get("enabled"))][:50]
        case "get_monitor": return view(monitors.get_monitor(store, args["monitor_id"]), full=True)
        case "list_parsers": return [view(p) for p in parsers.list_parsers(store, args.get("site_id"))][:50]
        case "get_parser": return view(parsers.get_parser(store, args["parser_id"]), full=True)
        case "list_sites": return [view(s) for s in sites.list_sites(store)][:50]
        case "get_site": return view(sites.get_site(store, args["site_id"]), full=True)
        case "list_runs": return [r.model_dump(mode="json") for r in history.list_runs(store, args.get("monitor_id"), args.get("parser_id"), args.get("status"), lim)]
        case "list_changes":  # change events hold only the item key; the item's label comes from the search index
            labels = {c.chunk_id: c.label for c in retrieval.load(store)[0].chunks if c.kind == "item"}
            return [{**c.model_dump(mode="json"), **({"item": lb} if (lb := labels.get(f"item:{c.monitor_id}:{c.item_key}")) else {})}
                    for c in history.list_changes(store, args.get("monitor_id"), since=args.get("since"), limit=lim)]
        case "latest_items":
            snap = history.latest_snapshot(store, args["monitor_id"])
            return {"taken_at": snap.taken_at, "complete": snap.complete, "total": len(snap.items), "items": [i.data for i in snap.items[:lim]]} if snap else "no snapshot yet"
        case "list_documents": return [view(d) for d in documents.list_documents(store, site_id=args.get("site_id"))][:50]
        case "search":
            if settings is None: raise ValueError("search is not available here")
            hits = retrieval.search(store, settings, args["query"], args.get("kinds"), args.get("monitor_id"), bool(args.get("include_removed")), args.get("since"), _limit(args.get("limit") or 8))
            return [hit_view(h) for h in hits] or "no matches"
    raise ValueError(f"unknown tool {name}")


# a tool result is JSON text, except read_document, which returns the file itself as content blocks
def tool_result(store: Storage, name: str, args: dict, settings=None) -> tuple[str | list[dict], bool]:
    if name == "read_document":
        try:
            d = documents.get_document(store, args["doc_id"])
            return [{"type": "text", "text": f"Document {d.doc_id}: {d.filename} ({d.kind}{f', site {d.site_id}' if d.site_id else ''})"}, *documents.content_blocks(store, d.doc_id)], False
        except (NotFound, StorageError, KeyError, OSError) as e: return f"error: {e}", True
    try: text = json.dumps(run_tool(store, name, args, settings), ensure_ascii=False, default=str)
    except (NotFound, KeyError, ValueError, TypeError) as e: return f"error: {e}", True
    return (text if len(text) <= MAX_TOOL_CHARS else text[:MAX_TOOL_CHARS] + " …(truncated; narrow the query)"), False


# ---- entry point ----

def handle(app: App, store: Storage, request: RouterOutput, confirmed: bool = False) -> DbResult:
    from site_monitor.agents.db_graph import run_graph  # graph imports this module
    return run_graph(app, store, request, confirmed)


# after NEEDS_CONFIRMATION: the same request pointing at the resolved id, so the second call needs no model
def confirm_request(request: RouterOutput, result: DbResult) -> RouterOutput:
    field = {"DELETE_MONITOR": "monitor_ref", "DELETE_PARSER": "parser_ref", "DELETE_DOCUMENT": "document_ref"}[request.intent]
    return request.model_copy(update={field: result.target_id})
