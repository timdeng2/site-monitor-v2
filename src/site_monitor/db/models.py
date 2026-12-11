import json
from typing import Annotated, Any, Literal

from croniter import croniter
from pydantic import AfterValidator, BaseModel, ConfigDict, field_validator, model_validator

from site_monitor.db.storage import is_valid_id, parse_ts


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


def _id(prefix: str):
    def check(v: str) -> str:
        if not is_valid_id(v, prefix): raise ValueError(f"not a valid {prefix}_ id: {v!r}")
        return v
    return AfterValidator(check)


def _ts(v: str) -> str:
    parse_ts(v)
    return v


SiteId = Annotated[str, _id("site")]
MonitorId = Annotated[str, _id("mon")]
ParserId = Annotated[str, _id("prs")]
RunId = Annotated[str, _id("run")]
ChangeId = Annotated[str, _id("chg")]
DocId = Annotated[str, _id("doc")]
TraceId = Annotated[str, _id("trc")]
Timestamp = Annotated[str, AfterValidator(_ts)]  

ErrorType = Literal["network", "timeout", "rate_limited", "access_denied", "auth_expired", "http_error", "parse_error", "validation_error", "layout_changed", "sandbox_error"]


class Note(Record):
    text: str
    category: Literal["caution", "context", "todo"] = "context"
    parser_version: int | None = None
    created_at: Timestamp
    superseded: bool = False


class Site(Record):
    site_id: SiteId
    host: str  # lowercase, leading www. removed
    canonical_url: str
    created_at: Timestamp
    status: Literal["ok", "auth_expired", "access_denied", "error"] = "ok"
    last_error: str = ""
    notes: list[Note] = []


class Schedule(Record):
    cron: str
    text: str  # the user's original wording

    @model_validator(mode="after")
    def valid_cron(self):
        if not croniter.is_valid(self.cron): raise ValueError(f"invalid cron expression: {self.cron!r}")
        return self


class Monitor(Record):
    monitor_id: MonitorId
    site_id: SiteId
    parser_id: ParserId | None = None  # None until a parser is built or chosen
    url: str
    objective: str
    requested_fields: list[str] = []
    params: dict[str, str] = {}
    schedule: Schedule
    enabled: bool = True
    created_at: Timestamp
    last_run_at: Timestamp | None = None
    last_success_at: Timestamp | None = None
    next_run_at: Timestamp | None = None
    repair_attempts: list[Timestamp] = []  # recent automatic repairs, for the per-day cap
    notes: list[Note] = []


class OutputField(Record):
    name: str
    type: Literal["string", "number", "integer", "boolean", "datetime", "url", "list"] = "string"
    description: str = ""


class OutputSchema(Record):
    fields: list[OutputField]
    key_fields: list[str]  # together identify one item across runs

    @model_validator(mode="after")
    def keys_are_fields(self):
        names = [f.name for f in self.fields]
        if len(set(names)) != len(names): raise ValueError("output field names must be unique")
        if not self.key_fields: raise ValueError("key_fields must name at least one field")
        if missing := set(self.key_fields) - set(names): raise ValueError(f"key_fields not in fields: {sorted(missing)}")
        return self


class ParserParam(Record):
    name: str
    type: Literal["string", "number", "integer", "boolean"] = "string"
    required: bool = False
    default: str | None = None
    description: str = ""

    @field_validator("default", mode="before")
    @classmethod
    def _scalar_default(cls, v): return v if v is None or isinstance(v, str) else json.dumps(v) if isinstance(v, bool) else str(v)  # runs take params as text, like CLI arguments


class ParserVersion(Record):
    version: int
    created_at: Timestamp
    author: Literal["parser_agent", "repair"]
    summary: str = ""
    output_schema: OutputSchema | None = None  # schema and params this version was written for, restored on rollback
    params: list[ParserParam] | None = None


# stored as data/parsers/<parser_id>/meta.json
class ParserMeta(Record):
    parser_id: ParserId
    site_id: SiteId
    title: str
    objective: str
    url: str
    allowed_domains: list[str]
    output_schema: OutputSchema
    params: list[ParserParam] = []
    usage: str = ""  # one-line example of running it by hand
    fetch_mode: Literal["http", "browser"] = "http"
    browser_engine: Literal["rebrowser", "zendriver"] | None = None  # None = settings default
    warmup: Literal["none", "browser"] = "none"  # browser: one browser visit before an http run to collect cookies
    current_version: int | None = None  # None until a version passes its tests
    versions: list[ParserVersion] = []
    created_at: Timestamp
    last_run_at: Timestamp | None = None
    notes: list[Note] = []

    @model_validator(mode="after")
    def current_is_known(self):
        if self.current_version is not None and self.current_version not in {v.version for v in self.versions}: raise ValueError(f"current_version {self.current_version} is not in versions")
        return self


# written by the summarizer after a run with changes or failures
class RunSummary(Record):
    headline: str
    details: list[str] = []
    failures: list[str] = []
    created_at: Timestamp
    source: Literal["model", "fallback"] = "model"  # fallback: plain listing written by code (model unavailable or not grounded)


class Run(Record):
    run_id: RunId
    parser_id: ParserId
    monitor_id: MonitorId | None = None  # None for one-off parser runs
    trigger: Literal["scheduled", "manual"]
    params: dict[str, str] = {}
    parser_version: int
    started_at: Timestamp
    finished_at: Timestamp | None = None
    status: Literal["running", "success", "partial", "failed"] = "running"
    items_found: int = 0
    pages_fetched: int = 0
    error_type: ErrorType | None = None
    error_message: str = ""
    duration_ms: int | None = None
    summary: RunSummary | None = None
    trace_id: TraceId | None = None  # usage trace of the work this run was part of (data/usage.json)

    @model_validator(mode="after")
    def failure_has_type(self):
        if self.status == "failed" and self.error_type is None: raise ValueError("a failed run needs an error_type")
        return self


# time and tokens for one step of a trace (or the total)
class TraceStep(Record):
    name: str
    seconds: float = 0.0
    calls: int = 0
    input_tokens: int = 0  # uncached input
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0  # estimate from settings.pricing
    models: list[str] = []


# one model call or tool call inside a trace, in order (usage --detail)
class TraceEvent(Record):
    at_s: float  # seconds since the trace started
    step: str
    kind: Literal["model", "tool", "effort"]
    name: str  # agent name for model calls, tool name for tool calls
    seconds: float = 0.0
    input_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    result_chars: int = 0  # tool calls: size of what went back to the model
    result_tokens_est: int = 0
    error: bool = False
    detail: str = ""  # stop reason, "rejected", a short reason


# usage of one piece of work: a typed request, a manual run, a report, or a scheduled run (with or without a parser repair)
class Trace(Record):
    trace_id: TraceId
    kind: Literal["request", "manual_run", "report", "scheduled", "scheduled_repair"]
    request: str = ""
    started_at: Timestamp
    finished_at: Timestamp | None = None
    waited_seconds: float = 0.0  # waiting for the user's answers; not counted in any step
    run_ids: list[RunId] = []
    steps: list[TraceStep] = []
    total: TraceStep | None = None
    events: list[TraceEvent] = []
    events_dropped: int = 0  # past storage.max_trace_events


class Change(Record):
    change_id: ChangeId
    monitor_id: MonitorId
    run_id: RunId
    item_key: str
    change_type: Literal["added", "modified", "removed"]
    changed_fields: list[str] = []
    detected_at: Timestamp
    summary: str = ""


class SnapshotItem(Record):
    key: str
    data: dict[str, Any]


# stored as data/history/<monitor_id>/<run_id>.json, one per successful run
class Snapshot(Record):
    monitor_id: MonitorId
    run_id: RunId
    parser_version: int
    taken_at: Timestamp
    complete: bool  # False for partial runs, which never produce "removed" changes
    items: list[SnapshotItem]


class Document(Record):
    doc_id: DocId
    filename: str  # original file name
    source_path: str  # path as the user gave it
    stored_path: str  # relative to attachments/, e.g. doc_1a2b3c4d/resume.pdf
    scope: Literal["general", "site"] = "general"
    site_id: SiteId | None = None
    kind: Literal["guidance", "reference"] = "reference"
    media_type: str = ""
    size_bytes: int
    added_at: Timestamp

    @model_validator(mode="after")
    def scope_matches_site(self):
        if (self.scope == "site") != (self.site_id is not None): raise ValueError("site_id is required for scope 'site' and must be empty for scope 'general'")
        return self


COLLECTION_MODELS: dict[str, type[Record]] = {"sites": Site, "monitors": Monitor, "runs": Run, "changes": Change, "documents": Document}
