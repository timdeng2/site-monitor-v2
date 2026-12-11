import argparse
import asyncio
import contextlib
import json
import os
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from site_monitor import change_detection, guardrails, usage
from site_monitor.change_detection import NormalizeReport
from site_monitor.db import history, monitors, parsers, sites
from site_monitor.db.models import Change, OutputSchema, ParserMeta, Run, SnapshotItem
from site_monitor.db.storage import Storage, StorageError, atomic_write_json, now
from site_monitor.sandbox import Sandbox, SandboxError, SandboxTimeout
from site_monitor.scraper import FetchResult, Fetcher, Request, as_request

FetchFn = Callable[[list[Request]], Awaitable[list[FetchResult]]]


class RunLocked(Exception): pass


# everything a crawl needs; built from a saved parser version or from a candidate the parser agent is testing
@dataclass
class Spec:
    code: str
    site_id: str
    allowed_domains: list[str]
    fetch_mode: str = "http"
    browser_engine: str | None = None
    warmup: str = "none"

    @classmethod
    def from_meta(cls, store: Storage, meta: ParserMeta, version: int | None = None) -> "Spec":
        return cls(parsers.read_source(store, meta.parser_id, version), meta.site_id, meta.allowed_domains, meta.fetch_mode, meta.browser_engine, meta.warmup)


@dataclass
class Crawl:
    items: list[Any] = field(default_factory=list)
    pages: list[dict] = field(default_factory=list)  # fetched pages (become test fixtures)
    page_items: list[int] = field(default_factory=list)  # items found on each fetched page
    fetch_errors: list[tuple[str, str, str]] = field(default_factory=list)  # (url, error_type, message)
    parse_errors: list[str] = field(default_factory=list)
    start_error: str = ""
    follows: int = 0
    dropped_offsite: int = 0
    hit_page_cap: bool = False


def on_site(url: str, allowed: list[str]) -> bool:
    host = sites.site_host(url)
    return any(host == d or host.endswith("." + d) for d in (a.lower().removeprefix("www.") for a in allowed))


# start_urls → fetch → parse → follow, level by level; duplicates skipped, off-site depth and page cap enforced
async def crawl(spec: Spec, params: dict, parse: Callable[..., Awaitable[dict]], fetch: FetchFn, max_pages: int, max_offsite_depth: int) -> Crawl:
    c, frontier, seen = Crawl(), [], set()

    def push(raw: Any, base: str | None, parent_depth: int) -> None:
        try: req = as_request(raw, base)
        except Exception as e:
            c.parse_errors.append(f"invalid request {raw!r:.120}: {e}")
            return
        depth = 0 if on_site(req.url, spec.allowed_domains) else parent_depth + 1
        if depth > max_offsite_depth: c.dropped_offsite += 1; return
        if (key := req.identity()) in seen: return
        seen.add(key)
        frontier.append((req, depth))

    start = await parse(spec.code, "start", params, None)
    if not start.get("ok"):
        c.start_error = start.get("error", "start_urls failed")
        return c
    for r in start["requests"]: push(r, None, -1)  # start requests are always allowed (depth 0)
    fetched = 0
    while frontier:
        if fetched >= max_pages: c.hit_page_cap = True; break
        batch, frontier = frontier[:max_pages - fetched], frontier[max_pages - fetched:]
        fetched += len(batch)
        ok = []
        for (req, depth), res in zip(batch, await fetch([r for r, _ in batch])):
            if res.ok: ok.append((res.page, depth))
            else: c.fetch_errors.append((req.url, res.error_type or "network", res.error))
        if not ok: continue
        c.pages += [p for p, _ in ok]
        out = await parse(spec.code, "parse", params, [p for p, _ in ok])
        if not out.get("ok"):
            c.parse_errors.append(out.get("error", "parser failed"))
            break
        for (page, depth), r in zip(ok, out["results"]):
            if "error" in r:
                c.parse_errors.append(r["error"]); c.page_items.append(0)
                continue
            c.items += r["items"]; c.page_items.append(len(r["items"]))
            for f in r["follow"]: c.follows += 1; push(f, page.get("final_url") or page.get("url"), depth)
    return c


# ---- fetch functions for the two modes ----

def _cookie_matches(host: str, domain: str) -> bool:
    d = domain.lstrip(".").lower()
    return host == d or host.endswith("." + d)


def with_cookies(reqs: list[Request], jar: list[dict]) -> list[Request]:
    out = []
    for r in reqs:
        host = (r.url.split("//", 1)[-1].split("/", 1)[0].split(":")[0]).lower()
        extra = {c["name"]: c["value"] for c in jar if _cookie_matches(host, c.get("domain", ""))}
        out.append(r.model_copy(update={"cookies": {**extra, **r.cookies}}) if extra else r)
    return out


def browser_fetch_fn(sandbox: Sandbox, spec: Spec) -> FetchFn:
    async def fetch(reqs: list[Request]) -> list[FetchResult]:
        results: list[FetchResult | None] = [None] * len(reqs)
        allowed = []
        for i, r in enumerate(reqs):
            try: await guardrails.acheck_url(r.url); allowed.append(i)
            except guardrails.BlockedURL as e: results[i] = FetchResult(r, error_type="access_denied", error=f"blocked by URL guard: {e}")
            except Exception as e: results[i] = FetchResult(r, error_type="network", error=str(e))
        if allowed:
            pages = await sandbox.browser_fetch([reqs[i].model_dump(mode="json") for i in allowed], spec.site_id, engine=spec.browser_engine)
            for i, page in zip(allowed, pages):
                r = reqs[i]
                if "error" in page: results[i] = FetchResult(r, error_type="network", error=page["error"])
                elif err := guardrails.classify_status(page.get("status") or 200, page.get("final_url", ""), r.url, r.sends_credentials):
                    results[i] = FetchResult(r, error_type=err, error=f"HTTP {page.get('status')} from {page.get('final_url')}")
                else:
                    page.pop("cookies", None)
                    results[i] = FetchResult(r, page=page)
        return results
    return fetch


# run spec with the real fetchers (http or browser) and the parse sandbox; `fetch` and `sandbox` can be replaced in tests
async def crawl_spec(settings, spec: Spec, params: dict, sandbox=None, fetch: FetchFn | None = None, max_pages: int | None = None) -> Crawl:
    sandbox = sandbox or Sandbox(settings)
    limits = (max_pages or settings.scraping.max_pages_per_run, settings.scraping.max_offsite_depth)
    if fetch is not None: return await crawl(spec, params, sandbox.parse_job, fetch, *limits)
    if spec.fetch_mode == "browser": return await crawl(spec, params, sandbox.parse_job, browser_fetch_fn(sandbox, spec), *limits)
    jar: list[dict] = []
    if spec.warmup == "browser":
        start = await sandbox.parse_job(spec.code, "start", params)
        first = next((as_request(r) for r in start.get("requests", [])), None)
        if first:
            with contextlib.suppress(SandboxError):
                pages = await sandbox.browser_fetch([{"url": first.url}], spec.site_id, engine=spec.browser_engine)
                jar = pages[0].get("cookies", []) if pages else []
    async with Fetcher(settings) as fetcher:
        return await crawl(spec, params, sandbox.parse_job, lambda reqs: fetcher.fetch_many(with_cookies(reqs, jar)), *limits)


# ---- judging a crawl ----

@dataclass
class Verdict:
    status: str  # success | partial | failed
    error_type: str | None = None
    message: str = ""
    items: list[SnapshotItem] = field(default_factory=list)
    report: NormalizeReport = field(default_factory=NormalizeReport)


def assess(c: Crawl, schema: OutputSchema, had_items_before: bool) -> Verdict:
    if c.start_error: return Verdict("failed", "parse_error", c.start_error)
    if not c.pages:
        if c.fetch_errors: return Verdict("failed", c.fetch_errors[0][1], f"{c.fetch_errors[0][0]}: {c.fetch_errors[0][2]}")
        return Verdict("failed", "parse_error", "start_urls returned no requests")
    items, report = change_detection.normalize(c.items, schema)
    if report.kept == 0:
        empty_pages = [p for p, n in zip(c.pages, c.page_items) if n == 0]
        if any(guardrails.looks_blocked(p.get("text") or "") for p in empty_pages): return Verdict("failed", "access_denied", "the site returned a block or bot-check page", report=report)
        if c.parse_errors and len(c.parse_errors) >= len(c.pages): return Verdict("failed", "parse_error", c.parse_errors[0], report=report)
        if report.received: return Verdict("failed", "layout_changed" if had_items_before else "validation_error", f"no valid items: {_why(report)}", report=report)
        if had_items_before: return Verdict("failed", "layout_changed", "the parser found no items where earlier runs found some", report=report)
    elif report.received and report.invalid_count / report.received > 0.5:
        return Verdict("failed", "layout_changed", f"{report.invalid_count} of {report.received} items failed the schema: {'; '.join(report.invalid[:3])}", report=report)
    problems = [f"stopped at the page limit"] if c.hit_page_cap else []
    problems += [f"{len(c.fetch_errors)} page(s) failed to load"] if c.fetch_errors else []
    problems += [f"{len(c.parse_errors)} page(s) failed to parse"] if c.parse_errors else []
    return Verdict("partial" if problems else "success", None, "; ".join(problems), items, report)


def _why(r: NormalizeReport) -> str:
    parts = [f"{r.empty_key} had an empty key field"] if r.empty_key else []
    parts += [f"{r.duplicates} duplicate key(s)"] if r.duplicates else []
    parts += [f"{r.invalid_count} failed the schema ({'; '.join(r.invalid[:3])})"] if r.invalid_count else []
    return f"{r.received} item(s) returned: " + ", ".join(parts)


# ---- a recorded run ----

@dataclass
class RunResult:
    run: Run
    items: list[dict]
    changes: list[Change]
    crawl: Crawl
    report: NormalizeReport
    output_path: Path | None = None


@contextlib.contextmanager
def monitor_lock(store: Storage, monitor_id: str, stale_seconds: float = 3600):
    path = store.path("locks", f"{monitor_id}.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w") as f: f.write(f"{os.getpid()} {now()}\n")
            break
        except FileExistsError:
            with contextlib.suppress(FileNotFoundError):
                if time.time() - path.stat().st_mtime > stale_seconds: path.unlink(); continue
            raise RunLocked(f"monitor {monitor_id} is already running")
    try: yield
    finally: path.unlink(missing_ok=True)


# a monitor keeps only the fields it asked for (plus the key fields): smaller snapshots, and no "modified" noise from fields it doesn't care about
def monitor_schema(schema: OutputSchema, requested: list[str]) -> OutputSchema:
    if not requested: return schema
    keep = set(requested) | set(schema.key_fields)
    return OutputSchema(fields=[f for f in schema.fields if f.name in keep], key_fields=schema.key_fields)


def resolve_params(meta: ParserMeta, saved: dict, given: dict) -> dict:
    params = {**saved, **given}
    for p in meta.params:
        if p.name not in params and p.default is not None: params[p.name] = p.default
    return params


async def run_parser(settings, store: Storage, parser_id: str, params: dict | None = None, monitor_id: str | None = None, trigger: str = "manual", version: int | None = None,
                     sandbox=None, fetch: FetchFn | None = None, max_pages: int | None = None) -> RunResult:
    meta = parsers.get_parser(store, parser_id)
    version = version or meta.current_version
    if version is None: raise StorageError(f"parser {parser_id} has no tested version yet")
    mon = monitors.get_monitor(store, monitor_id) if monitor_id else None
    params = resolve_params(meta, mon.params if mon else {}, params or {})
    with monitor_lock(store, monitor_id) if monitor_id else contextlib.nullcontext():
        run = history.start_run(store, parser_id, version, trigger, monitor_id, params, trace_id=usage.current_id())
        usage.record_run(run.run_id)
        c = Crawl()
        try:
            c = await crawl_spec(settings, Spec.from_meta(store, meta, version), params, sandbox, fetch, max_pages)
            had_items = bool(mon and (snap := history.latest_snapshot(store, monitor_id)) and snap.items)
            v = assess(c, monitor_schema(meta.output_schema, mon.requested_fields) if mon else meta.output_schema, had_items)
        except SandboxTimeout as e: v = Verdict("failed", "timeout", str(e))
        except SandboxError as e: v = Verdict("failed", "sandbox_error", str(e))
        changes, out_path = [], None
        if v.status != "failed":
            if monitor_id: changes = change_detection.record(store, monitor_id, run.run_id, version, v.items, complete=v.status == "success")
            else: out_path = write_output(store, parser_id, run.run_id, params, v)
        if monitor_id: monitors.record_run(store, monitor_id, now(), success=v.status != "failed", scheduled=trigger == "scheduled")
        if v.error_type in ("auth_expired", "access_denied"): sites.set_site_status(store, meta.site_id, v.error_type, v.message[:300])
        elif v.status != "failed" and sites.get_site(store, meta.site_id).status != "ok": sites.set_site_status(store, meta.site_id, "ok")
        run = history.finish_run(store, run.run_id, v.status, items_found=len(v.items), pages_fetched=len(c.pages) + len(c.fetch_errors), error_type=v.error_type, error_message=v.message)
        parsers.touch_last_run(store, parser_id, now())
        return RunResult(run, [i.data for i in v.items], changes, c, v.report, out_path)


def write_output(store: Storage, parser_id: str, run_id: str, params: dict, v: Verdict) -> Path:
    path = store.path("outputs", parser_id, run_id, "results.json")
    atomic_write_json(path, {"parser_id": parser_id, "run_id": run_id, "params": params, "status": v.status, "note": v.message, "created_at": now(), "items": [i.data for i in v.items]})
    return path


# ---- manual runs: data/parsers/<id>/run.py → cli() ----

def cli(parser_id: str, argv: list[str]) -> int:
    from site_monitor.agents.factory import load_settings
    settings = load_settings()
    store = Storage.from_settings(settings)
    meta = parsers.get_parser(store, parser_id)
    ap = argparse.ArgumentParser(prog=f"run.py ({parser_id}: {meta.title})", description=meta.objective)
    for p in meta.params: ap.add_argument(f"--{p.name}", default=None, help=f"{p.description} (default: {p.default})" if p.default is not None else p.description)
    ap.add_argument("--version", type=int, help="parser version (default: current)")
    ap.add_argument("--max-pages", type=int, help="page limit for this run")
    ap.add_argument("--json", action="store_true", help="print the items as JSON")
    args = vars(ap.parse_args(argv))
    given = {p.name: args[p.name] for p in meta.params if args.get(p.name) is not None}
    try: res = asyncio.run(run_parser(settings, store, parser_id, given, trigger="manual", version=args["version"], max_pages=args["max_pages"]))
    except (StorageError, RunLocked) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    r = res.run
    if args["json"]: print(json.dumps(res.items, indent=2, ensure_ascii=False))
    print(f"{r.status}: {r.items_found} items from {r.pages_fetched} page(s)" + (f" — {r.error_type}: {r.error_message}" if r.error_type else f" — {r.error_message}" if r.error_message else ""),
          file=sys.stderr if args["json"] else sys.stdout)
    if res.output_path: print(f"saved to {res.output_path}", file=sys.stderr if args["json"] else sys.stdout)
    return 0 if r.status != "failed" else 1
