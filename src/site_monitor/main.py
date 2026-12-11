import argparse
import asyncio
import getpass
import json
import logging
import re
import shlex
import sys
from contextlib import contextmanager
from datetime import timedelta

from site_monitor import retrieval, runner, scheduler, usage
from site_monitor.agents import summarizer
from site_monitor.agents.db_agent import DbResult, confirm_request, handle, local_time
from site_monitor.agents.db_graph import REFS
from site_monitor.agents.factory import App, LLMError
from site_monitor.agents.router import RouterError, RouterOutput, route
from site_monitor.db import documents, history, monitors, parsers
from site_monitor.db import usage as usage_db
from site_monitor.db.models import RunSummary
from site_monitor.db.storage import NotFound, Storage, StorageError, now, parse_ts
from site_monitor.workflows import follow_up, run_monitor


# ---- talking to the user (replaced by a scripted version in tests) ----

class TerminalIO:
    def say(self, text: str = "") -> None: print(text, flush=True)

    def ask(self, prompt: str, secret: bool = False) -> str:
        try: return (getpass.getpass if secret else input)(f"{prompt}\n? ").strip()
        except EOFError: return ""

    def confirm(self, prompt: str) -> bool: return self.ask(f"{prompt} [y/N]").lower() in ("y", "yes")

    # returns the chosen index, or None to cancel
    def choose(self, prompt: str, options: list[str]) -> int | None:
        self.say(prompt)
        for i, o in enumerate(options, 1): self.say(f"  {i}. {o}")
        answer = self.ask("Pick a number (Enter to cancel)")
        return int(answer) - 1 if answer.isdigit() and 1 <= int(answer) <= len(options) else None


# ---- showing results ----

def show_summary(io, s: RunSummary | None) -> None:
    if not s: return
    io.say(f"  Summary: {s.headline}")
    for d in s.details: io.say(f"    - {d}")
    for f in s.failures: io.say(f"    ! {f}")


def show_run(io, store: Storage, res: runner.RunResult) -> None:
    r = history.get_run(store, res.run.run_id)
    line = f"Run {r.run_id}: {r.status}, {r.items_found} items from {r.pages_fetched} page(s)"
    io.say(line + (f" ({r.error_type}: {r.error_message})" if r.error_type else f" ({r.error_message})" if r.error_message else ""))
    if r.summary: show_summary(io, r.summary)
    elif res.items: io.say("  First items: " + json.dumps(res.items[:3], ensure_ascii=False, default=str)[:600])
    if res.output_path: io.say(f"  Saved to {res.output_path}")


# ---- one request in plain language: router → DB agent → user choices → follow-up work ----

class Session:
    def __init__(self, app: App, store: Storage, io=None, sandbox=None, fetch=None, debug: bool = False):
        self.app, self.store, self.io, self._sandbox, self.fetch, self.debug = app, store, io or TerminalIO(), sandbox, fetch, debug

    # a usage trace around one piece of work (saved to data/usage.json); with --debug its step table is printed at the end
    @contextmanager
    def traced(self, kind: str, request: str = ""):
        outer = usage.current() is not None
        with usage.trace(self.store, kind, request) as live: yield live
        if self.debug and not outer:
            for line in usage.format_table(live.trace): self.io.say(line)

    @property
    def sandbox(self):
        if self._sandbox is None:
            from site_monitor.sandbox import Sandbox
            self._sandbox = Sandbox(self.app.settings)
        return self._sandbox

    # router with its clarifying questions; returns None when the user cancels or the request is out of scope
    def understand(self, text: str) -> RouterOutput | None:
        convo: list[dict] = [{"role": "user", "content": text}]
        for _ in range(3):
            with usage.step("router"): req = route(self.app, convo)
            if req.intent == "IRRELEVANT":
                self.io.say(req.clarification_question)
                return None
            if not req.missing_fields: return req
            with usage.waiting(): answer = self.io.ask(req.clarification_question)
            if not answer:
                self.io.say("Cancelled.")
                return None
            convo += [{"role": "assistant", "content": req.clarification_question}, {"role": "user", "content": answer}]
        self.io.say("I still don't have what I need; please rephrase the request.")
        return None

    # one typed message (with its other_requests) is one usage trace
    def handle_text(self, text: str, context: str = "") -> list[DbResult]:
        with self.traced("request", text):
            req = self.understand(f"{text}\n(Context from the previous step: {context})" if context else text)
            if req is None: return []
            res = self.carry_out(req)
            results = [res]
            for other in req.other_requests:  # further actions from the same message, in order
                self.io.say(f"\nNext: {other}")
                results += self.handle_text(other, context=res.message)
            return results

    def db(self, req: RouterOutput, confirmed: bool = False) -> DbResult:
        with usage.step("db_agent"): return handle(self.app, self.store, req, confirmed=confirmed)

    def carry_out(self, req: RouterOutput) -> DbResult:
        res = self.db(req)
        for _ in range(3):
            if res.outcome == "AMBIGUOUS":
                with usage.waiting(): pick = self.io.choose(res.message, [c.label for c in res.candidates])
                if pick is None: self.io.say("Cancelled."); return res
                req = with_ref(req, res.candidates[pick].id)
                res = self.db(req)
            elif res.outcome == "NEEDS_CONFIRMATION":
                with usage.waiting(): ok = self.io.confirm(res.confirm_summary)
                if not ok: self.io.say("Cancelled; nothing was deleted."); return res
                res = self.db(confirm_request(req, res), confirmed=True)
            else: break
        self.io.say(res.answer if res.outcome == "ANSWER" else res.message)
        if res.outcome in ("BUILD_PARSER", "REVISE_PARSER", "RUN") or res.first_run: self.follow(res)
        return res

    def follow(self, res: DbResult) -> None:
        if res.outcome in ("BUILD_PARSER", "REVISE_PARSER"): self.io.say("Working on the parser; this usually takes under a few minutes...")
        def ask_user(q: dict) -> str:
            with usage.waiting(): return self.io.ask(f"The parser agent asks: {q['question']}", secret=q.get("kind") == "credential")
        outcome, run = asyncio.run(follow_up(self.app, self.store, res, ask=ask_user, sandbox=self.sandbox, fetch=self.fetch, summarize=True))
        if outcome:
            if outcome.status == "done": self.io.say(f"Parser {outcome.result['parser_id']} v{outcome.result['version']} saved: {outcome.result['title']} (run it by hand: {outcome.result['run_command']})")
            else: self.io.say(f"The parser agent could not finish: {outcome.error}")
        if run: show_run(self.io, self.store, run)


def with_ref(req: RouterOutput, record_id: str) -> RouterOutput:
    field = REFS[req.intent][0] if req.intent in REFS else "site_ref" if req.intent == "INGEST_DOCUMENT" else "target_ref"
    return req.model_copy(update={field: record_id})


# ---- plain commands (no model calls, except report) ----

def parse_since(text: str) -> str:
    if m := re.fullmatch(r"(\d+)([mhd])", text.strip()):
        delta = timedelta(**{{"m": "minutes", "h": "hours", "d": "days"}[m.group(2)]: int(m.group(1))})
        return (parse_ts(now()) - delta).strftime("%Y-%m-%dT%H:%M:%SZ")
    return parse_ts(text if text.endswith("Z") else text + ("T00:00:00Z" if "T" not in text else "Z")).strftime("%Y-%m-%dT%H:%M:%SZ")


def cmd_list(s: Session, args) -> None:
    io, st = s.io, s.store
    mons = monitors.list_monitors(st)
    io.say(f"Monitors ({len(mons)}):" if mons else "No monitors yet.")
    for m in mons:
        last = history.list_runs(st, monitor_id=m.monitor_id, limit=1)
        status = f"last run {last[0].status} {local_time(st, last[0].started_at)}" if last else "never run"
        io.say(f"  {m.monitor_id}  {m.objective}  [{m.schedule.text}{'' if m.enabled else ', paused'}]  {m.url}")
        io.say(f"      parser {m.parser_id or '(none yet)'}; {status}; next {local_time(st, m.next_run_at) if m.enabled else '-'}")
    prs = parsers.list_parsers(st)
    if prs: io.say(f"Parsers ({len(prs)}):")
    for p in prs: io.say(f"  {p.parser_id}  {p.title}  v{p.current_version or '-'}  python data/parsers/{p.parser_id}/run.py")
    docs = documents.list_documents(st)
    if docs: io.say(f"Documents ({len(docs)}): " + ", ".join(f"{d.doc_id} {d.filename}" for d in docs))


def cmd_run(s: Session, args) -> None:
    params = dict(p.split("=", 1) for p in args.param or [])
    with s.traced("manual_run", args.id):
        if args.id.startswith("mon_"): res = asyncio.run(run_monitor(s.app, s.store, args.id, "manual", params or None, sandbox=s.sandbox, fetch=s.fetch, summarize=True)).run
        else:
            with usage.step("crawl"): res = asyncio.run(runner.run_parser(s.app.settings, s.store, args.id, params, sandbox=s.sandbox, fetch=s.fetch))
        show_run(s.io, s.store, res)


def cmd_history(s: Session, args) -> None:
    key = {"monitor_id": args.id} if args.id.startswith("mon_") else {"parser_id": args.id}
    runs = history.list_runs(s.store, limit=args.limit, **key)
    if not runs: s.io.say("No runs yet."); return
    for r in runs:
        s.io.say(f"{local_time(s.store, r.started_at)}  {r.run_id}  {r.trigger:9}  {r.status:7}  {r.items_found:4} items  v{r.parser_version}" + (f"  {r.error_type}" if r.error_type else ""))
        if r.summary and r.summary.headline != "No changes": s.io.say(f"      {r.summary.headline}")


def cmd_changes(s: Session, args) -> None:
    changes = history.list_changes(s.store, monitor_id=args.id, since=parse_since(args.since), limit=args.limit)
    if not changes: s.io.say("No changes in that period."); return
    for c in changes: s.io.say(f"{local_time(s.store, c.detected_at)}  {c.monitor_id}  {c.change_type:8}  {c.item_key}" + (f"  ({', '.join(c.changed_fields)})" if c.changed_fields else ""))


def cmd_report(s: Session, args) -> None:
    since = parse_since(args.since)
    s.io.say(f"Report since {local_time(s.store, since)}" + (f" for {args.id}" if args.id else ""))
    with s.traced("report", args.id or "all"):
        with usage.step("summarizer"): summary = summarizer.report(s.app, s.store, since, args.id)
        show_summary(s.io, summary)


def cmd_ingest(s: Session, args) -> None:
    d = documents.ingest_document(s.store, args.path, args.kind, site_url=args.site)
    s.io.say(f"Stored {d.filename} as {d.doc_id} ({d.kind}" + (f", for site {d.site_id})" if d.site_id else ")"))


def cmd_delete(s: Session, args) -> None:
    i = args.id
    what = {"mon_": ("monitor", monitors.get_monitor, monitors.delete_monitor), "prs_": ("parser", parsers.get_parser, parsers.delete_parser),
            "doc_": ("document", documents.get_document, documents.delete_document)}.get(i[:4])
    if not what: s.io.say("Give a monitor (mon_…), parser (prs_…) or document (doc_…) id."); return
    name, get, delete = what
    get(s.store, i)
    if s.io.confirm(f"Delete {name} {i}?"): delete(s.store, i); s.io.say(f"Deleted {name} {i}.")
    else: s.io.say("Cancelled.")


def cmd_usage(s: Session, args) -> None:
    traces = usage_db.list_traces(s.store, since=parse_since(args.since))
    if not traces: s.io.say("No usage recorded in that period."); return
    t = usage_db.totals(traces)
    tot = t["total"]
    s.io.say(f"Usage since {local_time(s.store, parse_since(args.since))}: {tot['traces']} traces, {tot['calls']} model calls, in={usage.k(tot['input_tokens'])} "
             f"cache_write={usage.k(tot['cache_write_tokens'])} cache_read={usage.k(tot['cache_read_tokens'])} out={usage.k(tot['output_tokens'])}, ~{usage.usd(tot['cost_usd'])} (estimate)")
    for title, group in (("By kind", t["by_kind"]), ("By step", t["by_step"]), ("By model", t["by_model"])):
        s.io.say(f"{title}:")
        for name, g in sorted(group.items(), key=lambda kv: -kv[1]["cost_usd"]):
            s.io.say(f"  {name:22} {g['calls']:4} calls  in={usage.k(g['input_tokens']):>6}  cache_w={usage.k(g['cache_write_tokens']):>6}  cache_r={usage.k(g['cache_read_tokens']):>6}  "
                     f"out={usage.k(g['output_tokens']):>6}  ~{usage.usd(g['cost_usd'])}" + (f"  ({g['traces']} traces, {g['seconds']:.0f}s)" if title != "By model" else ""))
    s.io.say(f"Most recent ({min(args.limit, len(traces))}):")
    for tr in traces[:args.limit]:
        s.io.say(f"  {local_time(s.store, tr.started_at)}  {tr.trace_id}  {tr.kind:16}  {tr.total.seconds if tr.total else 0:6.1f}s  {usage.one_line(tr) if tr.total else ''}  {tr.request[:50]}")
    if args.id:
        t = usage_db.get_trace(s.store, args.id)
        for line in usage.format_table(t): s.io.say(line)
        if getattr(args, "detail", False): s.io.say("Events:"); [s.io.say(line) for line in usage.format_events(t)]
        for p in sorted(s.store.path("transcripts").glob(f"{t.trace_id}_*.json")) if s.store.path("transcripts").exists() else []: s.io.say(f"Transcript: {p}")


# search what the monitors have collected, no model: shows how each hit ranked by keywords (BM25) and by meaning (cosine)
def cmd_search(s: Session, args) -> None:
    kinds = [args.kind] if args.kind else None
    since = parse_since(args.since) if args.since else None
    hits = retrieval.search(s.store, s.app.settings, " ".join(args.query), kinds, args.monitor, args.removed, since, args.limit)
    if not hits: s.io.say("No matches."); return
    for n, h in enumerate(hits, 1):
        extra = f"  {'present' if h.meta.get('present') else 'gone'}, first seen {local_time(s.store, h.meta.get('first_seen'))}, last seen {local_time(s.store, h.meta.get('last_seen'))}" if h.kind == "item" else ""
        ranks = f"bm25 #{h.bm25_rank or '-'}, meaning #{h.cosine_rank or '-'}" + (f" ({h.similarity})" if h.similarity is not None else "")
        s.io.say(f"{n:2}. [{h.kind}] {h.label}  — {h.monitor_id or h.source_id}  score {h.score} ({ranks}){extra}")


def cmd_reindex(s: Session, args) -> None:
    st = retrieval.rebuild(s.store, s.app.settings)
    s.io.say(f"Search index rebuilt: {st.chunks} entries, {st.embedded} embedded. Items no kept snapshot still shows are no longer remembered.")


def parser_for_commands() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="site-monitor", description="Monitor websites and build scrapers from plain-language requests. Run with no command for chat mode.")
    ap.add_argument("-v", "--verbose", action="store_true", help="show each model call (model, tokens, time)")
    ap.add_argument("--debug", action="store_true", help="after each request or run, show time, tokens and estimated cost per step")
    sub = ap.add_subparsers(dest="command")
    a = sub.add_parser("ask", help="handle one request in plain language"); a.add_argument("text", nargs="+")
    sub.add_parser("list", help="list monitors, parsers and documents")
    a = sub.add_parser("run", help="run a monitor or parser now"); a.add_argument("id"); a.add_argument("--param", action="append", help="name=value (repeatable)")
    a = sub.add_parser("history", help="recent runs of a monitor or parser"); a.add_argument("id"); a.add_argument("--limit", type=int, default=10)
    a = sub.add_parser("changes", help="change events"); a.add_argument("id", nargs="?"); a.add_argument("--since", default="7d"); a.add_argument("--limit", type=int, default=50)
    a = sub.add_parser("report", help="summary of changes and failures"); a.add_argument("id", nargs="?"); a.add_argument("--since", default="24h", help="e.g. 24h, 7d, 30m or 2026-12-01")
    a = sub.add_parser("ingest-doc", help="store a document (PDF, text or image)"); a.add_argument("path"); a.add_argument("--site", help="URL of the site it is about")
    a.add_argument("--kind", choices=["guidance", "reference"], default="reference")
    a = sub.add_parser("delete", help="delete a monitor, parser or document by id"); a.add_argument("id")
    a = sub.add_parser("usage", help="time, tokens and estimated cost of past requests and runs"); a.add_argument("id", nargs="?", help="a trace id (trc_…) to show in full")
    a.add_argument("--since", default="7d"); a.add_argument("--limit", type=int, default=10)
    a.add_argument("--detail", action="store_true", help="with a trace id: list every model call and tool call (time, tokens, result size)")
    a = sub.add_parser("search", help="search collected items, notes and run summaries (no model)"); a.add_argument("query", nargs="+")
    a.add_argument("--monitor", help="only this monitor's items"); a.add_argument("--kind", choices=list(retrieval.KINDS)); a.add_argument("--since", help="e.g. 7d or 2026-12-01")
    a.add_argument("--removed", action="store_true", help="include items no longer listed"); a.add_argument("--limit", type=int, default=10)
    sub.add_parser("reindex", help="rebuild the search index from stored data")
    sub.add_parser("mcp", help="serve web discovery, run_now and report to MCP clients (Claude Code, Claude Desktop) over stdio")
    a = sub.add_parser("scheduler", help="run due monitors on their schedules (foreground)"); a.add_argument("rest", nargs=argparse.REMAINDER)
    return ap


COMMANDS = {"list": cmd_list, "run": cmd_run, "history": cmd_history, "changes": cmd_changes, "report": cmd_report, "ingest-doc": cmd_ingest, "delete": cmd_delete, "usage": cmd_usage, "search": cmd_search, "reindex": cmd_reindex}


def dispatch(s: Session, args) -> None:
    try:
        if args.command == "ask": s.handle_text(" ".join(args.text))
        else: COMMANDS[args.command](s, args)
    except (NotFound, StorageError, RouterError, LLMError, ValueError) as e: s.io.say(f"Error: {e}")


def chat(s: Session) -> None:
    s.io.say("Site monitor. Ask in plain language, e.g. 'monitor acme.io/careers daily for new jobs'. Commands: /list /run /history /changes /report /search /usage /help; exit to quit.")
    ap = parser_for_commands()
    while True:
        try: line = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt): s.io.say(""); return
        if line.lower() in ("exit", "quit"): return
        if not line: continue
        if line.startswith("/"):
            try: args = ap.parse_args(shlex.split(line[1:]))
            except SystemExit: continue  # argparse already printed the problem or help
            if args.command in COMMANDS: dispatch(s, args)
            else: s.io.say("Unknown command; try /help.")
        else:
            try: s.handle_text(line)
            except (RouterError, LLMError, StorageError) as e: s.io.say(f"Error: {e}")


def main(argv: list[str] | None = None) -> int:
    ap = parser_for_commands()
    args = ap.parse_args(argv)
    if args.command == "mcp":
        from site_monitor.mcp_server import main as serve
        return serve()
    if args.command == "scheduler": return scheduler.main(args.rest + (["--debug"] if args.debug and "--debug" not in args.rest else []))
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    if args.verbose: logging.getLogger("site_monitor.llm").setLevel(logging.INFO)
    app = App()
    s = Session(app, Storage.from_settings(app.settings), debug=args.debug)
    if args.command is None: chat(s)
    else: dispatch(s, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
