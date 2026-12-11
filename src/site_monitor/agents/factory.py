import logging
import os
import time
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import anthropic
import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, field_validator

from site_monitor import usage

ROOT = Path(__file__).resolve().parents[3]
llm_log = logging.getLogger("site_monitor.llm")

AgentName = Literal["router", "db_agent", "parser_agent", "summarizer"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]
SKILL_FILES: dict[str, str] = {"router": "router", "db_agent": "db_agent", "parser_agent": "parser_builder", "summarizer": "summarizer"}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PathSettings(Strict):
    data_dir: Path
    attachments_dir: Path
    skills_dir: Path

    # relative paths resolve against the project root, not the current directory
    @field_validator("*")
    @classmethod
    def resolve(cls, v: Path) -> Path:
        v = v.expanduser()
        return v if v.is_absolute() else ROOT / v


class LLMSettings(Strict):
    request_timeout_seconds: float
    sdk_max_retries: int


class AgentSettings(Strict):
    model: str
    effort: Effort
    max_tokens: int


class RouterSettings(AgentSettings):
    max_retries: int


class DbAgentSettings(AgentSettings):
    max_graph_steps: int


class ParserAgentSettings(AgentSettings):
    max_attempts: int
    max_graph_steps: int
    max_tokens_per_job: int
    timeout_seconds: float
    max_user_questions: int
    max_repairs_per_monitor_per_day: int
    output_chunk_tokens: int = 1000  # bulky tool output is handed over in pieces this size; read_more gets the next
    save_transcripts: bool = True  # data/transcripts/<trace_id>.json for each build, revise and repair
    keep_transcripts: int = 20


class SummarizerSettings(AgentSettings):
    max_input_records: int


class AgentsSettings(Strict):
    router: RouterSettings
    db_agent: DbAgentSettings
    parser_agent: ParserAgentSettings
    summarizer: SummarizerSettings


class ScrapingSettings(Strict):
    request_timeout_seconds: float
    max_pages_per_run: int
    max_response_size_mb: float
    max_redirects: int
    max_concurrent_jobs: int
    max_concurrent_requests: int
    per_host_delay_seconds: float
    max_offsite_depth: int
    delay_jitter: float
    tls_impersonate: Literal["chrome", "none"]
    proxy: str
    block_cooldown_minutes: float


class SandboxSettings(Strict):
    backend: Literal["container"]
    runtime: Literal["auto", "podman", "docker"]
    parse_image: str
    browser_image: str
    browser_engine: Literal["rebrowser", "zendriver"]
    browser_timeout_seconds: float
    browser_channel: Literal["chrome", "chromium"]
    browser_memory_mb: int
    browser_pids_limit: int
    screenshot_scale: float = 0.65  # inspect_page screenshots: fraction of the viewport size (fewer image tokens)
    network: Literal["none"]
    memory_mb: int
    cpus: float
    pids_limit: int
    timeout_seconds: float


class StorageSettings(Strict):
    max_document_size_mb: float
    max_notes_per_record: int
    max_note_chars: int
    lock_timeout_seconds: float
    lock_stale_seconds: float
    keep_runs: int
    keep_snapshots: int
    keep_traces: int = 500
    max_trace_events: int = 200


class RetrievalSettings(Strict):
    embeddings: bool = True  # false: keyword (BM25) search only
    model: str = "BAAI/bge-small-en-v1.5"
    model_cache: str = "data/models"  # relative to the project root; downloaded on first use
    item_chars: int = 2000
    min_similarity: float = 0.55
    max_hits: int = 20
    sync_after_runs: bool = True


class DefaultSchedule(Strict):
    cron: str
    text: str


class SchedulerSettings(Strict):
    timezone: str
    default_schedule: DefaultSchedule

    @field_validator("timezone")
    @classmethod
    def known_zone(cls, v: str) -> str:
        ZoneInfo(v)  # raises if unknown
        return v


# USD per million tokens; used only for cost estimates in usage traces
class ModelPrice(Strict):
    input: float
    cache_write: float
    cache_read: float
    output: float

    def cost(self, input_tokens: int, cache_write_tokens: int, cache_read_tokens: int, output_tokens: int) -> float:
        return (input_tokens * self.input + cache_write_tokens * self.cache_write + cache_read_tokens * self.cache_read + output_tokens * self.output) / 1e6


class Settings(Strict):
    paths: PathSettings
    llm: LLMSettings
    agents: AgentsSettings
    scraping: ScrapingSettings
    sandbox: SandboxSettings
    storage: StorageSettings
    scheduler: SchedulerSettings
    retrieval: RetrievalSettings = RetrievalSettings()
    pricing: dict[str, ModelPrice] = {}  # model id -> price; models not listed cost 0 in estimates


def load_settings(path: Path | None = None) -> Settings:
    raw = yaml.safe_load(Path(path or ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))
    if data_dir := os.environ.get("SITE_MONITOR_DATA_DIR"): raw["paths"]["data_dir"] = data_dir
    return Settings.model_validate(raw)


def load_skill(settings: Settings, agent: AgentName) -> str:
    return (settings.paths.skills_dir / f"{SKILL_FILES[agent]}.md").read_text(encoding="utf-8")


class LLMError(Exception): pass
class LLMRefusal(LLMError): pass
class LLMTruncated(LLMError): pass


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0  # not served from the prompt cache
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    # what a token budget counts: everything except cheap cache reads
    @property
    def billable_tokens(self) -> int: return self.input_tokens + self.cache_write_tokens + self.output_tokens

    def add(self, usage) -> None:
        self.calls += 1
        self.input_tokens += usage.input_tokens
        self.output_tokens += usage.output_tokens
        self.cache_read_tokens += getattr(usage, "cache_read_input_tokens", 0) or 0
        self.cache_write_tokens += getattr(usage, "cache_creation_input_tokens", 0) or 0


# one model call, for the log and the usage trace
@dataclass
class CallRecord:
    agent: str
    model: str
    input_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int
    output_tokens: int
    seconds: float
    stop_reason: str
    cost_usd: float = 0.0  # estimate from settings.pricing


@dataclass
class AgentLLM:
    name: AgentName
    config: AgentSettings
    skill: str
    client: anthropic.Anthropic
    usage: Usage = field(default_factory=Usage)
    price: ModelPrice | None = None  # for cost estimates

    def _record(self, response, started: float) -> None:
        u = response.usage
        rec = CallRecord(self.name, self.config.model, u.input_tokens, getattr(u, "cache_creation_input_tokens", 0) or 0, getattr(u, "cache_read_input_tokens", 0) or 0,
                         u.output_tokens, round(time.monotonic() - started, 2), str(response.stop_reason))
        if self.price: rec.cost_usd = round(self.price.cost(rec.input_tokens, rec.cache_write_tokens, rec.cache_read_tokens, rec.output_tokens), 9)
        self.usage.add(u)
        usage.record_call(rec)  # into the current usage trace, if any
        llm_log.info(f"{rec.agent} {rec.model}: in={rec.input_tokens} cache_write={rec.cache_write_tokens} cache_read={rec.cache_read_tokens} out={rec.output_tokens} "
                     f"~${rec.cost_usd:.4f} {rec.seconds:.1f}s ({rec.stop_reason})")

    def parse[T: BaseModel](self, messages: str | list[dict], output_format: type[T]) -> T:
        if isinstance(messages, str): messages = [{"role": "user", "content": messages}]
        started = time.monotonic()
        response = self.client.messages.parse(model=self.config.model, max_tokens=self.config.max_tokens, system=self.skill, messages=messages, output_format=output_format, output_config={"effort": self.config.effort})
        self._record(response, started)
        if response.stop_reason == "refusal": raise LLMRefusal(f"{self.name}: model declined the request ({getattr(response, 'stop_details', None)})")
        if response.stop_reason == "max_tokens": raise LLMTruncated(f"{self.name}: output hit max_tokens={self.config.max_tokens}")
        return response.parsed_output

    # plain call with tools; the caller runs the tool loop. stream: needed for large max_tokens; thinking: adaptive;
    # cache: marks the end of the conversation so the next turn rereads it from the prompt cache
    def create(self, messages: list[dict], tools: list[dict], stream: bool = False, thinking: bool = False, cache: bool = False):
        kw = dict(model=self.config.model, max_tokens=self.config.max_tokens, system=self.skill, messages=_with_cache_mark(messages) if cache else messages, tools=tools,
                  output_config={"effort": self.config.effort})
        if thinking: kw["thinking"] = {"type": "adaptive"}
        if any(m.get("role") == "system" and m.get("output_config") for m in messages): kw["extra_headers"] = {"anthropic-beta": EFFORT_BETA}
        started = time.monotonic()
        if stream:
            with self.client.messages.stream(**kw) as s: response = s.get_final_message()
        else: response = self.client.messages.create(**kw)
        self._record(response, started)
        if response.stop_reason == "refusal": raise LLMRefusal(f"{self.name}: model declined the request ({getattr(response, 'stop_details', None)})")
        if response.stop_reason == "max_tokens": raise LLMTruncated(f"{self.name}: output hit max_tokens={self.config.max_tokens}")
        return response


# copy of messages with a cache breakpoint on the last content block (blocks are copied, never mutated). Empty system
# messages (per-message effort changes) can't carry one, so the breakpoint goes on the message before them.
def _with_cache_mark(messages: list[dict]) -> list[dict]:
    i = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") != "system" and messages[i].get("content")), None)
    if i is None: return messages
    m = messages[i]
    content = m["content"] if isinstance(m["content"], list) else [{"type": "text", "text": m["content"]}]
    marked = [*content[:-1], {**content[-1], "cache_control": {"type": "ephemeral"}}]
    return [*messages[:i], {**m, "content": marked}, *messages[i + 1:]]


EFFORT_BETA = "mid-conversation-output-config-2026-07-01"  # role "system" messages with output_config: {effort} (per-message effort)


class App:
    def __init__(self, settings: Settings | None = None, client: anthropic.Anthropic | None = None):
        load_dotenv(ROOT / ".env")
        self.settings = settings or load_settings()
        if client is not None: self.client = client

    # created on first use so commands that never call the LLM don't need an API key
    @cached_property
    def client(self) -> anthropic.Anthropic:
        return anthropic.Anthropic(timeout=self.settings.llm.request_timeout_seconds, max_retries=self.settings.llm.sdk_max_retries)

    def agent(self, name: AgentName) -> AgentLLM:
        return AgentLLM(name, getattr(self.settings.agents, name), load_skill(self.settings, name), self.client,
                        price=self.settings.pricing.get(getattr(self.settings.agents, name).model))
