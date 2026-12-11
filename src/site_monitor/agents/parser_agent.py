import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import ValidationError

from site_monitor import guardrails, network_inspector as ni, runner
from site_monitor.agents.db_agent import ParserJob
from site_monitor.agents.factory import App
from site_monitor.db import documents, monitors, notes, parsers, sites
from site_monitor.db.models import OutputSchema, ParserMeta, ParserParam
from site_monitor.db.storage import Storage, StorageError, now
from site_monitor.scraper import Fetcher, as_request

Mode = Literal["build", "revise", "repair"]
TOOL_TEXT_LIMIT = 12000
FETCH_JSON_CHARS = 16000  # cap on fetch's JSON shape (handed over in pieces)
FETCH_HTML_CHARS = 16000
FIXTURE_PAGE_CHARS = 1_500_000
MAX_DOCS = 6


# everything one build/revise/repair job needs; lives for the whole job, including pauses for questions
@dataclass
class JobContext:
    app: App
    store: Storage
    sandbox: Any
    job: ParserJob
    mode: Mode
    meta: ParserMeta | None = None  # the existing parser for revise/repair
    failure: str = ""  # repair: what went wrong
    fetch: Any = None  # replaces real http fetching (tests); same signature as runner.FetchFn
    html_cache: dict[str, str] = field(default_factory=dict)
    pending_parser_notes: list[tuple[str, str]] = field(default_factory=list)  # (text, category) until a new parser exists
    questions_asked: int = 0
    secret_ids: set[str] = field(default_factory=set)  # ask_user calls whose answers are credentials (kept out of transcripts)
    outputs: dict[str, list[str]] = field(default_factory=dict)  # read_more ref -> pieces not yet shown
    output_seq: int = 0
    last_test: dict | None = None  # the last test_parser run: what was tested and its result (finish can reuse it)
    failed_tests: int = 0  # test_parser failures in a row
    effort_request: str = ""  # reason, when the effort should go up before the next turn (set by raise_effort or automatically)
    effort_raised: bool = False
    result: dict | None = None  # set by a successful finish

    @property
    def settings(self): return self.app.settings

    @property
    def cfg(self): return self.app.settings.agents.parser_agent

    @property
    def site_host(self) -> str: return sites.get_site(self.store, self.job.site_id).host

    @property
    def monitor_ids(self) -> list[str]:
        ids = {self.job.monitor_id} - {None}
        if self.meta: ids |= {m.monitor_id for m in monitors.list_monitors(self.store, parser_id=self.meta.parser_id)}
        return sorted(ids)

    # the site whose browser profile a page uses; inside a parser job, always the job's site
    def site_for(self, url: str) -> str: return self.job.site_id

    @property
    def words(self) -> frozenset[str]:  # words of the request, for ranking data sources
        return ni.request_words(self.job.objective, self.job.instructions, self.job.request, " ".join(self.job.requested_fields), self.meta.objective if self.meta else "")

    def tools(self) -> list[dict]:
        return [t for t in TOOLS if not (t["name"] == "ask_user" and self.mode == "repair") and not (t["name"] == "raise_effort" and self.effort_raised)]


# ---- tool definitions ----

ACTION = {"type": "object", "description": "One of: {click: CSS selector}, {click_text: visible text}, {scroll: screens}, {wait: milliseconds}",
          "properties": {"click": {"type": "string"}, "click_text": {"type": "string"}, "scroll": {"type": "integer"}, "wait": {"type": "integer"}}}
REQUEST = {"type": "object", "description": "A request: url plus optional method, headers, cookies, data (form dict or raw string), json (body), meta.",
           "properties": {"url": {"type": "string"}, "method": {"type": "string"}, "headers": {"type": "object"}, "cookies": {"type": "object"}, "data": {}, "json": {}, "meta": {"type": "object"}},
           "required": ["url"]}
SCHEMA_ARG = {"type": "object", "description": "Output schema: {fields: [{name, type: string|number|integer|boolean|datetime|url|list, description}], key_fields: [names that identify an item]}",
              "properties": {"fields": {"type": "array", "items": {"type": "object"}}, "key_fields": {"type": "array", "items": {"type": "string"}}}, "required": ["fields", "key_fields"]}
FETCH_OPTS = {"fetch_mode": {"type": "string", "enum": ["http", "browser"], "description": "http (default, fast, Chrome-like TLS) or browser (renders JavaScript)"},
              "browser_engine": {"type": "string", "enum": ["rebrowser", "zendriver"]},
              "warmup": {"type": "string", "enum": ["none", "browser"], "description": "browser: one browser visit before http runs to collect cookies (bot-check clearances)"},
              "allowed_domains": {"type": "array", "items": {"type": "string"}, "description": "the parser's own site(s); other domains count toward the off-site depth limit"}}

TOOLS: list[dict] = [
    {"name": "inspect_page", "description": "Open a URL in a real browser. Returns a summary: the JSON data sources it loads (API calls, embedded __NEXT_DATA__/state/JSON-LD), "
     "ranked by relevance to the request, as one line each; feeds; whether it looks blocked. The first piece of the top source's sample and replay details follows; the rest "
     "(more of it, the other sources, the page text) is listed under 'more' for read_more. Optional actions (click, click_text, scroll, wait) run before capturing, e.g. to "
     "trigger 'Load more'. screenshot (default false): only when the page looks blocked, empty, or not what the request expects; screenshot_scale 0.3-1.0 (default 0.65).",
     "input_schema": {"type": "object", "properties": {"url": {"type": "string"}, "actions": {"type": "array", "items": ACTION}, "engine": {"type": "string", "enum": ["rebrowser", "zendriver"]},
                                                         "screenshot": {"type": "boolean"}, "screenshot_scale": {"type": "number"}}, "required": ["url"]}},
    {"name": "fetch", "description": "Send one request and see the response: status, headers, record counts and pagination hints, then the first piece of the JSON shape or "
     "HTML (the rest via read_more). Use it to replay an API call and to find which headers can be dropped.", "input_schema": {"type": "object", "properties": {"request": REQUEST, "mode": {"type": "string", "enum": ["http", "browser"]},
                                                                            "engine": {"type": "string", "enum": ["rebrowser", "zendriver"]}}, "required": ["request"]}},
    {"name": "find_in_page", "description": "Find elements containing some visible text (e.g. a product name you saw). Returns CSS selectors, XPath, and the repeating item container "
     "around it with a selector relative to that container. Uses the last fetched/inspected HTML for that URL.",
     "input_schema": {"type": "object", "properties": {"url": {"type": "string"}, "text": {"type": "string"}, "max_results": {"type": "integer"}}, "required": ["url", "text"]}},
    {"name": "read_more", "description": "Get the next piece of a long tool result, by the ref listed under 'more' (e.g. 'o3:text'). No new request is made.",
     "input_schema": {"type": "object", "properties": {"ref": {"type": "string"}}, "required": ["ref"]}},
    {"name": "test_parser", "description": "Run candidate parser code for real (fetching through the runtime, parsing in the no-network sandbox) on up to max_pages pages. Returns the "
     "status, item counts, schema problems, sample items, pagination and errors. Nothing is saved.",
     "input_schema": {"type": "object", "properties": {"code": {"type": "string"}, "output_schema": SCHEMA_ARG, "params": {"type": "object"}, "max_pages": {"type": "integer"}, **FETCH_OPTS},
                      "required": ["code", "output_schema"]}},
    {"name": "ask_user", "description": "Ask the user a question and wait for the answer. kind 'credential' for cookies/session tokens/logins, 'clarify' for anything else. "
     "Only when you cannot proceed without it.", "input_schema": {"type": "object", "properties": {"kind": {"type": "string", "enum": ["clarify", "credential"]}, "question": {"type": "string"}},
                                                                  "required": ["kind", "question"]}},
    {"name": "add_note", "description": "Save a short note for whoever revises or repairs this parser later. target: site (facts about the website), parser (how this implementation "
     "works / where it is fragile), monitor (how the objective was interpreted).",
     "input_schema": {"type": "object", "properties": {"target": {"type": "string", "enum": ["site", "parser", "monitor"]}, "text": {"type": "string"},
                                                         "category": {"type": "string", "enum": ["caution", "context", "todo"]}}, "required": ["target", "text"]}},
    {"name": "raise_effort", "description": "Think harder from your next turn on (effort high instead of medium). Use once, when you are stuck: attempts fail for reasons "
     "you don't understand, or the site is unusually complex.", "input_schema": {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]}},
    {"name": "finish", "description": "Submit the final parser; if it passes it is saved as a new version, otherwise you get the problems back. use_last_test: true submits "
     "the code from your last test_parser call without repeating it (and without re-running it when that test passed on at least 5 pages or the whole crawl, with the same "
     "schema, params and fetch options); otherwise give code and it is tested here.",
     "input_schema": {"type": "object", "properties": {
         "use_last_test": {"type": "boolean"}, "code": {"type": "string"}, "title": {"type": "string", "description": "short name, e.g. 'Acme job postings'"}, "output_schema": SCHEMA_ARG,
         "params": {"type": "array", "items": {"type": "object"}, "description": "[{name, type: string|number|integer|boolean, required, default, description}]"},
         "test_params": {"type": "object", "description": "param values for the verification run"},
         "usage": {"type": "string", "description": "one-line example of running it by hand"}, "requested_fields": {"type": "array", "items": {"type": "string"},
                                                                                                                       "description": "fields the monitor's objective needs (default: all)"},
         "summary": {"type": "string", "description": "what this version does / changed"}, **FETCH_OPTS}, "required": ["title", "summary"]}},
]


# ---- the first message: documents (whole), job description, notes, existing code ----

def doc_blocks(ctx: JobContext) -> list[dict]:
    ids = list(dict.fromkeys(ctx.job.doc_ids + [d.doc_id for d in documents.list_documents(ctx.store, site_id=ctx.job.site_id, kind="guidance")]
                             + [d.doc_id for d in documents.list_documents(ctx.store, kind="guidance") if d.site_id is None]))[:MAX_DOCS]
    blocks = []
    for doc_id in ids:
        try: blocks += documents.content_blocks(ctx.store, doc_id)
        except (StorageError, OSError): continue
    return blocks


def _notes(ctx: JobContext, target_id: str, label: str) -> list[str]:
    try: return [f"- [{label} · {n.category}{f' · v{n.parser_version}' if n.parser_version else ''}] {n.text}" for n in notes.get_notes(ctx.store, target_id)]
    except StorageError: return []


def job_text(ctx: JobContext) -> str:
    j, s = ctx.job, ctx.settings
    lines = [f"TASK: {ctx.mode} a parser", f"Today (UTC): {now()}", f"Target URL: {j.url}", f"Objective: {j.objective or (ctx.meta.objective if ctx.meta else '')}"]
    if j.instructions: lines.append(f"User instructions: {j.instructions}")
    if j.request: lines.append(f"Requested change: {j.request}")
    if ctx.failure: lines.append(f"Failure to fix (from the last run):\n{ctx.failure}")
    if m := ctx.meta:
        lines += [f"\nExisting parser {m.parser_id} '{m.title}', current version v{m.current_version}, fetch_mode={m.fetch_mode}, warmup={m.warmup}, engine={m.browser_engine or 'default'}",
                  f"allowed_domains: {m.allowed_domains}", f"output_schema: {m.output_schema.model_dump_json()}", f"params: {json.dumps([p.model_dump() for p in m.params])}"]
        if keep := sorted({f for mid in ctx.monitor_ids for f in monitors.get_monitor(ctx.store, mid).requested_fields}): lines.append(f"Fields monitors rely on (keep them): {keep}")
        if m.current_version: lines.append(f"Current source:\n```python\n{parsers.read_source(ctx.store, m.parser_id)}\n```")
    note_lines = _notes(ctx, j.site_id, "site") + (_notes(ctx, ctx.meta.parser_id, "parser") if ctx.meta else []) + [x for mid in ctx.monitor_ids for x in _notes(ctx, mid, "monitor")]
    if note_lines: lines += ["\nNotes (context and cautions from earlier work and from the user):", *note_lines]
    sc, cfg = s.scraping, ctx.cfg
    asking = f"up to {cfg.max_user_questions} questions with ask_user" if ctx.mode != "repair" else "no questions (the user is not present; do not use ask_user)"
    lines += [f"\nLimits: scheduled runs fetch at most {sc.max_pages_per_run} pages; links beyond the parser's own site may go {sc.max_offsite_depth} levels deep; "
              f"you have {cfg.max_attempts} finish attempts, {cfg.max_graph_steps} turns, and {asking}."]
    return "\n".join(lines)


def first_message(ctx: JobContext) -> dict:
    docs = doc_blocks(ctx)
    intro = [{"type": "text", "text": "Guidance documents from the user are attached above; follow them."}] if docs else []
    return {"role": "user", "content": [*docs, *intro, {"type": "text", "text": job_text(ctx)}]}


# ---- tool implementations; each returns (content, is_error) ----

def _text(obj: Any, limit: int = TOOL_TEXT_LIMIT) -> str:
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, default=str, indent=1)
    return text if len(text) <= limit else text[:limit] + f"\n…(truncated, {len(text)} chars)"


async def _http(ctx: JobContext, reqs: list):
    if ctx.fetch: return await ctx.fetch(reqs)
    async with Fetcher(ctx.settings) as f: return await f.fetch_many(reqs)


# ---- long results in pieces: the first piece goes back now, the rest wait for read_more ----

def _stash(ctx: JobContext, parts: list[tuple[str, str]]) -> tuple[dict | None, list[dict]]:
    ctx.output_seq += 1
    size, first, more = max(100, ctx.cfg.output_chunk_tokens * 4), None, []
    for label, text in parts:
        if not text: continue
        pieces, ref = [text[i:i + size] for i in range(0, len(text), size)], f"o{ctx.output_seq}:{label}"
        if first is None: first, pieces = {"ref": ref, "piece": f"1 of {len(pieces)}", "text": pieces[0]}, pieces[1:]
        if pieces:
            ctx.outputs[ref] = pieces
            more.append({"ref": ref, "parts_left": len(pieces)})
    return first, more


async def tool_read_more(ctx: JobContext, a: dict):
    pieces = ctx.outputs.get(a["ref"])
    if not pieces: return f"nothing more for {a['ref']} (refs: {sorted(ctx.outputs)[:20] or 'none'})", True
    text = pieces.pop(0)
    if not pieces: del ctx.outputs[a["ref"]]
    return _text({"ref": a["ref"], "parts_left": len(pieces), "text": text}), False


def _source_line(i: int, c: dict) -> dict:
    return {"n": i, "source": c["source"], "url": c["url"], **({"method": c["method"]} if c.get("method") else {}), "same_site": c["same_site"], "relevance": c["relevance"],
            "item_count": c["item_count"], "array_path": c["array_path"], "fields": c["record_fields"][:30], **({"pagination_hints": c["pagination_hints"]} if c["pagination_hints"] else {})}


def _source_detail(c: dict) -> str:
    keep = ("url", "method", "status", "request_headers", "request_body", "sample")
    return json.dumps({k: c[k] for k in keep if c.get(k) not in (None, "", {})}, ensure_ascii=False, default=str, indent=1)


async def tool_inspect_page(ctx: JobContext, a: dict):
    words = ni.request_words(a["looking_for"]) if a.get("looking_for") else ctx.words  # looking_for: MCP clients, which have no job objective
    out = await ni.inspect(ctx.settings, ctx.store, a["url"], ctx.site_for(a["url"]), ctx.sandbox, actions=a.get("actions"), engine=a.get("engine"), screenshot=bool(a.get("screenshot", False)),
                           keep_html=True, screenshot_scale=a.get("screenshot_scale"), words=words)
    if "error" in out: return out["error"], True
    if html := out.pop("html", ""): ctx.html_cache[out.get("final_url") or a["url"]] = ctx.html_cache[a["url"]] = html
    shot, text, cands = out.pop("screenshot_png_b64", None), out.pop("text", ""), out.pop("candidates", [])
    summary = {**{k: v for k, v in out.items() if v not in (None, [], {}, "")}, "text_chars": len(text), "sources": [_source_line(i, c) for i, c in enumerate(cands, 1)]}
    if not cands: summary["sources_note"] = "no JSON data sources with records or matching the request; the data is probably in the HTML (find_in_page) or loaded after an action"
    details = [(f"src{i}", _source_detail(c)) for i, c in enumerate(cands, 1)]
    first, more = _stash(ctx, details[:1] + [("text", text)] + details[1:])
    content = [{"type": "text", "text": _text({**summary, **({"first": first} if first else {}), **({"more": more} if more else {})})}]
    if shot: content.append({"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": shot}})
    return content, False


def _html_excerpt(html: str, limit: int = 6000) -> str:
    html = re.sub(r"<(script|style|svg|noscript)\b[^>]*>.*?</\1>", lambda m: f"<{m.group(1)}>…</{m.group(1)}>", html, flags=re.S | re.I)
    return re.sub(r"\s{2,}", " ", html)[:limit]


async def tool_fetch(ctx: JobContext, a: dict):
    try: req = as_request(a["request"])
    except (ValueError, ValidationError) as e: return f"invalid request: {e}", True
    if until := ni.cooldown_until(ctx.store, req.url): return f"{req.url} is on a block cooldown until {until}; don't contact it again yet", True
    if a.get("mode") == "browser":
        res = (await runner.browser_fetch_fn(ctx.sandbox, runner.Spec("", ctx.site_for(req.url), [], "browser", a.get("engine")))([req]))[0]
    else: res = (await _http(ctx, [req]))[0]
    if not res.ok:
        if res.error_type == "access_denied": ni.mark_blocked(ctx.store, req.url, ctx.settings.scraping.block_cooldown_minutes)
        return f"{res.error_type}: {res.error}", True
    p = res.page
    out = {"status": p["status"], "final_url": p["final_url"], "content_type": p["headers"].get("content-type", ""),
           "headers": {k: v for k, v in p["headers"].items() if k in ("content-type", "location", "cache-control", "x-ratelimit-remaining", "retry-after")},
           "set_cookie_names": re.findall(r"(?:^|,\s*)([\w.-]+)=", p["headers"].get("set-cookie", ""))}
    bulky: list[tuple[str, str]] = []
    if p.get("json") is not None:
        score, arr, path = ni.find_largest_array(p["json"])
        out.update(largest_record_list={"path": path, "count": score} if score else None, pagination_hints=ni.pagination_hints(p["json"]), json_chars=len(p.get("text") or ""))
        bulky.append(("json", ni.clip_json(ni.shape_sample(p["json"]), FETCH_JSON_CHARS)))
    else:
        ctx.html_cache[p["final_url"]] = ctx.html_cache[req.url] = p["text"]
        emb = ni.embedded_data(p["text"], p["final_url"])
        out.update(html_chars=len(p["text"]), embedded=[{"kind": c["kind"], "records": ni.find_largest_array(c["body"])[0]} for c in emb["candidates"]], feeds=emb["feeds"],
                   html_chars_shown=min(len(p["text"]), FETCH_HTML_CHARS))
        bulky.append(("html", _html_excerpt(p["text"], FETCH_HTML_CHARS)))
        if p.get("json_calls"): out["json_calls"] = [{"method": c["method"], "url": c["url"], "status": c["status"]} for c in p["json_calls"][:15]]
        if guardrails.looks_blocked(p["text"][:5000]):
            out["blocked"] = True
            out["cooldown_until"] = ni.mark_blocked(ctx.store, req.url, ctx.settings.scraping.block_cooldown_minutes)
    first, more = _stash(ctx, bulky)
    return _text({k: v for k, v in {**out, "first": first, "more": more}.items() if v not in (None, [], {})}), False


async def tool_find_in_page(ctx: JobContext, a: dict):
    html = ctx.html_cache.get(a["url"])
    if html is None:
        res = (await _http(ctx, [as_request(a["url"])]))[0]
        if not res.ok: return f"could not fetch {a['url']}: {res.error_type} {res.error}", True
        html = ctx.html_cache[a["url"]] = res.page["text"]
    found = ni.find_in_html(html, a["text"], min(int(a.get("max_results") or 5), 10))
    if not found: return f"'{a['text']}' was not found in the HTML of {a['url']} (it may be loaded by JavaScript: try inspect_page, or fetch with mode=browser first)", True
    return _text(found), False


def _spec(ctx: JobContext, a: dict) -> runner.Spec:
    allowed = a.get("allowed_domains") or (ctx.meta.allowed_domains if ctx.meta else [ctx.site_host])
    return runner.Spec(a["code"], ctx.job.site_id, allowed, a.get("fetch_mode") or "http", a.get("browser_engine"), a.get("warmup") or "none")


# shared by test_parser and finish: run the code for real and judge it
async def trial(ctx: JobContext, a: dict, max_pages: int) -> tuple[dict, runner.Crawl | None, runner.Verdict | None]:
    try: schema = OutputSchema.model_validate(a["output_schema"])
    except ValidationError as e: return {"error": f"invalid output_schema: {e.errors()[0]['msg']}"}, None, None
    params = a.get("test_params", a.get("params")) or {}
    if not isinstance(params, dict): params = {}
    try: c = await runner.crawl_spec(ctx.settings, _spec(ctx, a), {k: str(v) for k, v in params.items()}, ctx.sandbox, fetch=ctx.fetch, max_pages=max_pages)
    except Exception as e: return {"error": f"{type(e).__name__}: {e}"}, None, None
    v = runner.assess(c, schema, had_items_before=False)
    r = v.report
    return {"status": v.status, "error_type": v.error_type, "message": v.message, "items_returned": r.received, "items_valid": r.kept, "duplicates": r.duplicates, "empty_key": r.empty_key,
            "invalid": r.invalid_count, "invalid_examples": r.invalid, "sample_items": [i.data for i in v.items[:5]], "pages_fetched": [p.get("final_url") for p in c.pages[:10]],
            "items_per_page": c.page_items[:10], "follow_requests": c.follows, "dropped_offsite": c.dropped_offsite, "hit_page_cap": c.hit_page_cap,
            "fetch_errors": [f"{u}: {t} {m}"[:300] for u, t, m in c.fetch_errors[:3]], "parse_errors": [e[-1500:] for e in c.parse_errors[:2]]}, c, v


# what makes two test runs the same: code, schema, params and fetch options
def _fingerprint(ctx: JobContext, a: dict) -> str:
    spec = _spec(ctx, a)
    return json.dumps([spec.code, a.get("output_schema"), spec.fetch_mode, spec.browser_engine, spec.warmup, sorted(spec.allowed_domains)], sort_keys=True, default=str)


def _texts(params: dict) -> dict: return {k: str(v) for k, v in (params or {}).items()}


async def tool_test_parser(ctx: JobContext, a: dict):
    max_pages = max(1, min(int(a.get("max_pages") or 5), 10))
    out, c, v = await trial(ctx, a, max_pages)
    failed = "error" in out or (v is not None and v.status == "failed")
    ctx.failed_tests = ctx.failed_tests + 1 if failed else 0
    if ctx.failed_tests >= 2 and not ctx.effort_raised and not ctx.effort_request: ctx.effort_request = "two test runs in a row failed"
    params = a.get("test_params", a.get("params")) or {}
    ctx.last_test = {"args": {k: a[k] for k in ("code", "output_schema", "fetch_mode", "browser_engine", "warmup", "allowed_domains") if k in a}, "params": params if isinstance(params, dict) else {},
                     "fingerprint": _fingerprint(ctx, a), "out": out, "crawl": c, "verdict": v}
    return _text(out), failed


async def tool_add_note(ctx: JobContext, a: dict):
    text, cat, target = a["text"].strip(), a.get("category") or "context", a["target"]
    version = (ctx.meta.current_version or 0) + 1 if ctx.meta else 1  # the version being written
    try:
        if target == "site": notes.add_note(ctx.store, ctx.job.site_id, text, cat)
        elif target == "monitor":
            if not ctx.job.monitor_id: return "this job has no monitor; use target 'site' or 'parser'", True
            notes.add_note(ctx.store, ctx.job.monitor_id, text, cat)
        elif ctx.meta: notes.add_note(ctx.store, ctx.meta.parser_id, text, cat, version)
        else:
            if len(text) > ctx.store.max_note_chars: return f"note is longer than {ctx.store.max_note_chars} characters", True
            ctx.pending_parser_notes.append((text, cat))
            return "noted; it will be saved on the parser when you finish", False
    except StorageError as e: return str(e), True
    return f"saved {cat} note on the {target}", False


def _fixtures(c: runner.Crawl) -> dict[str, str]:
    out = {}
    for i, p in enumerate(c.pages[:5], 1):
        page = dict(p, text=(p.get("text") or "")[:FIXTURE_PAGE_CHARS], json=None)  # json is re-parsed from text when a fixture is replayed
        out[f"page_{i}.json"] = json.dumps(page, ensure_ascii=False, default=str)
    return out


# the last test can stand in for finish's own run when it tested exactly this and enough of it
# a param the test left out ran with the code's own default, taken to be the declared one
def _reusable_test(ctx: JobContext, a: dict, defaults: dict) -> tuple[dict, runner.Crawl, runner.Verdict] | None:
    t = ctx.last_test
    if not t or not t["crawl"] or not t["verdict"] or "error" in t["out"]: return None
    if t["fingerprint"] != _fingerprint(ctx, a) or _texts(defaults | t["params"]) != _texts(a["test_params"]): return None
    c, v = t["crawl"], t["verdict"]
    if v.status == "failed" or v.report.invalid_count or not v.report.kept or (len(c.pages) < 5 and c.hit_page_cap): return None
    return t["out"], c, v


async def tool_finish(ctx: JobContext, a: dict):
    try: params = [ParserParam.model_validate(p) for p in a.get("params") or []]
    except ValidationError as e: return f"invalid params: {e.errors()[0]['msg']}", True
    if a.get("use_last_test"):
        if not ctx.last_test: return "there is no test_parser run to reuse; give code", True
        a = {**ctx.last_test["args"], **{k: v for k, v in a.items() if k != "use_last_test"}}
        if "test_params" not in a and ctx.last_test["params"]: a["test_params"] = ctx.last_test["params"]
    if not a.get("code"): return "give code, or use_last_test: true after a test_parser run", True
    if not a.get("output_schema"): return "missing output_schema", True
    defaults = {p.name: p.default for p in params if p.default is not None}
    a = {**a, "test_params": defaults | (a.get("test_params") or {})}  # declared defaults, then explicit test values
    out, c, v = _reusable_test(ctx, a, defaults) or await trial(ctx, a, 5)
    if "error" in out: return out["error"], True
    problems = []
    if v.status == "failed": problems.append(f"the verification run failed: {v.error_type}: {v.message}")
    if v.report.kept == 0: problems.append("the verification run found no valid items")
    if v.report.invalid_count: problems.append(f"{v.report.invalid_count} item(s) failed the output schema: {v.report.invalid[:3]}")
    schema = OutputSchema.model_validate(a["output_schema"])
    names = {f.name for f in schema.fields}
    if missing := sorted({f for mid in ctx.monitor_ids for f in monitors.get_monitor(ctx.store, mid).requested_fields} - names):
        problems.append(f"monitors rely on fields the new schema drops: {missing}")
    requested = a.get("requested_fields") or sorted(names)
    if bad := sorted(set(requested) - names): problems.append(f"requested_fields not in the schema: {bad}")
    if problems:
        if not ctx.effort_raised and not ctx.effort_request: ctx.effort_request = "finish was rejected"
        return _text({"rejected": problems, "verification": out}), True
    old_names = {f.name for f in ctx.meta.output_schema.fields} if ctx.meta else set()
    opts = {k: a[k] for k in ("fetch_mode", "browser_engine", "warmup") if a.get(k)}
    allowed = a.get("allowed_domains") or (ctx.meta.allowed_domains if ctx.meta else [ctx.site_host])
    if ctx.meta is None:
        meta = parsers.create_parser(ctx.store, ctx.job.url, a["title"], ctx.job.objective, schema, allowed, params, a.get("usage", ""), **opts)
    else:
        meta = ctx.meta.model_copy(update={"title": a["title"], "output_schema": schema, "params": params, "usage": a.get("usage", ctx.meta.usage), "allowed_domains": allowed, **opts})
        parsers.save_parser(ctx.store, meta)
    meta = parsers.add_version(ctx.store, meta.parser_id, a["code"], "repair" if ctx.mode == "repair" else "parser_agent", a["summary"], fixtures=_fixtures(c))
    for text, cat in ctx.pending_parser_notes: notes.add_note(ctx.store, meta.parser_id, text, cat, meta.current_version)
    ctx.pending_parser_notes.clear()
    if ctx.job.monitor_id and ctx.mode == "build": monitors.update_monitor(ctx.store, ctx.job.monitor_id, parser_id=meta.parser_id, requested_fields=requested)
    elif ctx.mode == "revise": _extend_monitor_fields(ctx, old_names, names, a.get("requested_fields"))
    ctx.meta, ctx.result = meta, {"parser_id": meta.parser_id, "version": meta.current_version, "title": meta.title, "items_found": v.report.kept,
                                  "run_command": f"python data/parsers/{meta.parser_id}/run.py", "sample_items": out["sample_items"][:3]}
    return _text({"saved": ctx.result}), False


# a revision asked for through a monitor (or of a parser with exactly one monitor) adds its new fields to that monitor,
# otherwise the monitor's snapshots would silently ignore them
def _extend_monitor_fields(ctx: JobContext, old_names: set[str], names: set[str], requested: list[str] | None) -> None:
    users = [m.monitor_id for m in monitors.list_monitors(ctx.store, parser_id=ctx.meta.parser_id)]
    targets = [ctx.job.monitor_id] if ctx.job.monitor_id else users if len(users) == 1 else []
    for mid in targets:
        m = monitors.get_monitor(ctx.store, mid)
        fields = sorted(set(requested) & names) if requested else sorted((set(m.requested_fields) & names) | (names - old_names))
        monitors.update_monitor(ctx.store, mid, requested_fields=fields)


async def tool_raise_effort(ctx: JobContext, a: dict):
    if ctx.effort_raised: return "effort is already high", True
    ctx.effort_request = (a.get("reason") or "asked by the agent").strip()[:200]
    return "effort will be high from your next turn", False


HANDLERS = {"inspect_page": tool_inspect_page, "fetch": tool_fetch, "find_in_page": tool_find_in_page, "read_more": tool_read_more, "test_parser": tool_test_parser,
            "add_note": tool_add_note, "raise_effort": tool_raise_effort, "finish": tool_finish}


async def run_tool(ctx: JobContext, name: str, args: dict):
    if name not in HANDLERS: return f"unknown tool {name}", True
    try: return await HANDLERS[name](ctx, args or {})
    except guardrails.BlockedURL as e: return f"blocked: {e}", True
    except KeyError as e: return f"missing argument {e}", True
    except Exception as e: return f"{type(e).__name__}: {str(e)[:1000]}", True



def make_context(app: App, store: Storage, job: ParserJob, mode: Mode, sandbox=None, failure: str = "", fetch=None) -> JobContext:
    from site_monitor.sandbox import Sandbox
    meta = parsers.get_parser(store, job.parser_id) if job.parser_id and mode != "build" else None
    return JobContext(app, store, sandbox or Sandbox(app.settings), job, mode, meta=meta, failure=failure, fetch=fetch)
