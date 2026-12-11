from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from site_monitor.agents.db_agent import (HOST_RE, ID_IN_TEXT, Candidate, DbResult, ParserJob, RunRequest, candidates, label, local_time, pick, plan, rec_id, run_command, tool_result, view,
                                          QUERY_TOOLS)
from site_monitor.agents.factory import AgentLLM, App, LLMTruncated
from site_monitor.agents.router import RouterOutput
from site_monitor.db import documents, history, monitors, notes, parsers, sites
from site_monitor.db.models import Monitor, ParserMeta, Schedule, Site
from site_monitor.db.storage import Storage, StorageError, now

# which router field names the record, and what kinds of record it may be
REFS = {"UPDATE_MONITOR": ("monitor_ref", ("monitor",)), "DELETE_MONITOR": ("monitor_ref", ("monitor",)), "REVISE_PARSER": ("parser_ref", ("parser",)),
        "DELETE_PARSER": ("parser_ref", ("parser",)), "RUN_NOW": ("target_ref", ("monitor", "parser")), "ADD_NOTE": ("target_ref", ("site", "monitor", "parser")),
        "DELETE_DOCUMENT": ("document_ref", ("document",))}


class State(TypedDict, total=False):
    request: RouterOutput
    confirmed: bool
    target: Any
    result: DbResult


class Ctx:
    def __init__(self, app: App, store: Storage):
        self.app, self.store = app, store
        self.agent: AgentLLM = app.agent("db_agent")


# ---- resolve ----

def _ref(req: RouterOutput) -> tuple[str, tuple[str, ...]] | None:
    if req.intent in REFS: return getattr(req, REFS[req.intent][0]), REFS[req.intent][1]
    if req.intent == "INGEST_DOCUMENT" and req.site_ref and not HOST_RE.search(req.site_ref): return req.site_ref, ("site",)
    return None


def resolve(ctx: Ctx, state: State) -> State:
    req = state["request"]
    if (ref := _ref(req)) is None: return {}
    text, kinds = ref
    direct, cands = candidates(ctx.store, text, kinds)
    if direct is not None: return {"target": direct}
    if ID_IN_TEXT.search(text) or not cands: return {"result": DbResult(outcome="NOT_FOUND", message=f"No {' or '.join(kinds)} matches {text!r}.")}
    p = pick(ctx.agent, text, req.model_dump_json(exclude_defaults=True), cands)
    if p.choice == "one": return {"target": next(c for c in cands if rec_id(c) == p.id)}
    if p.choice == "none": return {"result": DbResult(outcome="NOT_FOUND", message=f"No {' or '.join(kinds)} matches {text!r}.")}
    shown = [c for c in cands if rec_id(c) in p.candidate_ids] or cands
    return {"result": DbResult(outcome="AMBIGUOUS", message=f"{text!r} could mean several records; which one?", candidates=[Candidate(id=rec_id(c), label=label(c)) for c in shown])}


# ---- act: one handler per intent; storage refusals become BLOCKED ----

def _ingest(ctx: Ctx, paths: list[str], url: str) -> list[str]: return [documents.ingest_document(ctx.store, p, "guidance", site_url=url).doc_id for p in paths]


def _reusable(ctx: Ctx, site: Site | None) -> list[ParserMeta]: return [p for p in parsers.list_parsers(ctx.store, site.site_id) if p.current_version is not None] if site else []


def _checked_reuse(out, built: list[ParserMeta]) -> tuple[ParserMeta | None, list[str]]:
    p = next((b for b in built if b.parser_id == out.reuse_parser_id), None)
    if p is None or not set(out.requested_fields) <= {f.name for f in p.output_schema.fields}: return None, []
    return p, out.requested_fields


def create_monitor(ctx: Ctx, req: RouterOutput, _) -> DbResult:
    url = sites.normalize_url(req.url)
    built = _reusable(ctx, sites.find_site(ctx.store, url))
    default = ctx.app.settings.scheduler.default_schedule
    out = plan(ctx.agent, ctx.store, "plan_monitor", url=url, objective=req.objective, schedule_text=req.schedule, instructions=req.instructions,
               existing_parsers=[view(p, full=True) for p in built]) if req.schedule or built else None
    reuse, fields = _checked_reuse(out, built) if out else (None, [])
    schedule = Schedule(cron=out.cron, text=req.schedule) if req.schedule else Schedule(cron=default.cron, text=default.text)
    doc_ids = _ingest(ctx, req.attachments, url)
    m = monitors.create_monitor(ctx.store, url, req.objective, schedule, fields, parser_id=reuse.parser_id if reuse else None)
    msg = f"Created monitor {m.monitor_id} for {m.url}, {schedule.text} (next run {local_time(ctx.store, m.next_run_at)})."
    if reuse: return DbResult(outcome="REUSE_PARSER", message=f"{msg} Using existing parser {reuse.parser_id} ({reuse.title}).", site_id=m.site_id, monitor_id=m.monitor_id,
                              parser_id=reuse.parser_id, first_run=True)
    job = ParserJob(site_id=m.site_id, url=m.url, monitor_id=m.monitor_id, objective=req.objective, instructions=req.instructions, doc_ids=doc_ids)
    return DbResult(outcome="BUILD_PARSER", message=f"{msg} A parser needs to be built.", site_id=m.site_id, monitor_id=m.monitor_id, job=job, first_run=True)


def update_monitor(ctx: Ctx, req: RouterOutput, m: Monitor) -> DbResult:
    ch, updates = req.changes, {}
    if ch.url: updates["url"] = ch.url
    if ch.enabled is not None: updates["enabled"] = ch.enabled
    if ch.objective: updates["objective"] = ch.objective
    current = parsers.get_parser(ctx.store, m.parser_id) if m.parser_id else None
    out = None
    if ch.schedule or (ch.objective and current):
        out = plan(ctx.agent, ctx.store, "plan_update", url=m.url, old_objective=m.objective, new_objective=ch.objective, schedule_text=ch.schedule, current_parser=view(current, full=True) if current else None)
    if ch.schedule: updates["schedule"] = Schedule(cron=out.cron, text=ch.schedule)
    m = monitors.update_monitor(ctx.store, m.monitor_id, **updates) if updates else m
    doc_ids = _ingest(ctx, req.attachments, m.url)
    msg = f"Updated monitor {m.monitor_id}" + (f": {', '.join(updates)}" if updates else "") + "."
    if "schedule" in updates or updates.get("enabled"): msg += f" Next run {local_time(ctx.store, m.next_run_at)}."
    needs_parser_work = req.instructions or doc_ids or (ch.objective and not (out and out.parser_still_fits))
    if not needs_parser_work: return DbResult(outcome="DONE", message=msg, site_id=m.site_id, monitor_id=m.monitor_id, parser_id=m.parser_id)
    job = ParserJob(site_id=m.site_id, url=m.url, monitor_id=m.monitor_id, parser_id=m.parser_id, objective=m.objective, instructions=req.instructions, doc_ids=doc_ids,
                    request=f"monitor objective is now: {m.objective}" if ch.objective else "apply the new guidance")
    if current: return DbResult(outcome="REVISE_PARSER", message=f"{msg} Its parser {current.parser_id} needs a revision.", site_id=m.site_id, monitor_id=m.monitor_id, parser_id=current.parser_id, job=job)
    return DbResult(outcome="BUILD_PARSER", message=f"{msg} A parser needs to be built.", site_id=m.site_id, monitor_id=m.monitor_id, job=job, first_run=True)


def create_parser(ctx: Ctx, req: RouterOutput, _) -> DbResult:
    url = sites.normalize_url(req.url)
    built = _reusable(ctx, sites.find_site(ctx.store, url))
    if built and not req.instructions and not req.attachments:
        reuse, _f = _checked_reuse(plan(ctx.agent, ctx.store, "plan_parser", url=url, objective=req.objective, existing_parsers=[view(p, full=True) for p in built]), built)
        if reuse: return DbResult(outcome="REUSE_PARSER", message=f"Existing parser {reuse.parser_id} ({reuse.title}) already does this. Run it with: {run_command(reuse)}",
                                  site_id=reuse.site_id, parser_id=reuse.parser_id)
    doc_ids = _ingest(ctx, req.attachments, url)
    site = sites.get_or_create_site(ctx.store, url)
    job = ParserJob(site_id=site.site_id, url=url, objective=req.objective, instructions=req.instructions, doc_ids=doc_ids)
    return DbResult(outcome="BUILD_PARSER", message=f"A new parser for {url} needs to be built.", site_id=site.site_id, job=job)


def revise_parser(ctx: Ctx, req: RouterOutput, p: ParserMeta) -> DbResult:
    doc_ids = _ingest(ctx, req.attachments, p.url)
    job = ParserJob(site_id=p.site_id, url=p.url, parser_id=p.parser_id, objective=p.objective, instructions=req.instructions, request=req.request, doc_ids=doc_ids)
    return DbResult(outcome="REVISE_PARSER", message=f"Parser {p.parser_id} ({p.title}) will be revised: {req.request}", site_id=p.site_id, parser_id=p.parser_id, job=job)


def delete_monitor(ctx: Ctx, _, m: Monitor, confirmed: bool) -> DbResult:
    if not confirmed:
        n = len(history.list_snapshots(ctx.store, m.monitor_id))
        return DbResult(outcome="NEEDS_CONFIRMATION", message="Confirm the delete.", monitor_id=m.monitor_id,
                        confirm_summary=f"Delete monitor {m.monitor_id} ({m.objective} — {m.url}) and its {n} saved snapshot(s)? Its run and change history is kept.")
    monitors.delete_monitor(ctx.store, m.monitor_id)
    return DbResult(outcome="DONE", message=f"Deleted monitor {m.monitor_id}.", monitor_id=m.monitor_id)


def delete_parser(ctx: Ctx, _, p: ParserMeta, confirmed: bool) -> DbResult:
    if users := monitors.list_monitors(ctx.store, parser_id=p.parser_id):
        return DbResult(outcome="BLOCKED", message=f"Parser {p.parser_id} is used by {', '.join(m.monitor_id for m in users)}; delete or change those monitors first.", parser_id=p.parser_id)
    if not confirmed:
        return DbResult(outcome="NEEDS_CONFIRMATION", message="Confirm the delete.", parser_id=p.parser_id,
                        confirm_summary=f"Delete parser {p.parser_id} ({p.title}) and all {len(p.versions)} version(s) in data/parsers/{p.parser_id}/?")
    parsers.delete_parser(ctx.store, p.parser_id)
    return DbResult(outcome="DONE", message=f"Deleted parser {p.parser_id}.", parser_id=p.parser_id)


def delete_document(ctx: Ctx, _, d, confirmed: bool) -> DbResult:
    if not confirmed: return DbResult(outcome="NEEDS_CONFIRMATION", message="Confirm the delete.", doc_id=d.doc_id, confirm_summary=f"Delete document {d.doc_id} ({d.filename}) and its stored copy?")
    documents.delete_document(ctx.store, d.doc_id)
    return DbResult(outcome="DONE", message=f"Deleted document {d.doc_id} ({d.filename}).", doc_id=d.doc_id)


def run_now(ctx: Ctx, req: RouterOutput, target: Any) -> DbResult:
    m = target if isinstance(target, Monitor) else None
    if m and not m.parser_id: return DbResult(outcome="BLOCKED", message=f"Monitor {m.monitor_id} has no parser yet.", monitor_id=m.monitor_id)
    p = parsers.get_parser(ctx.store, m.parser_id) if m else target
    if p.current_version is None: return DbResult(outcome="BLOCKED", message=f"Parser {p.parser_id} has no tested version yet.", parser_id=p.parser_id)
    given, declared = req.params_dict(), {x.name: x for x in p.params}
    if unknown := set(given) - set(declared): return DbResult(outcome="BLOCKED", message=f"Parser {p.parser_id} has no parameter(s) {sorted(unknown)}; it accepts {sorted(declared) or 'none'}.", parser_id=p.parser_id)
    params = {**(m.params if m else {}), **given}
    if missing := [n for n, x in declared.items() if x.required and n not in params and x.default is None]: return DbResult(outcome="BLOCKED", message=f"Missing required parameter(s): {missing}.", parser_id=p.parser_id)
    run = RunRequest(parser_id=p.parser_id, monitor_id=m.monitor_id if m else None, params=params)
    return DbResult(outcome="RUN", message=f"Running {'monitor ' + m.monitor_id if m else 'parser ' + p.parser_id} now.", monitor_id=run.monitor_id, parser_id=p.parser_id, run=run)


def add_note(ctx: Ctx, req: RouterOutput, target: Any) -> DbResult:
    tid = rec_id(target)
    notes.add_note(ctx.store, tid, req.note_text, req.note_category or "context", target.current_version if isinstance(target, ParserMeta) else None)
    field = {"site": "site_id", "mon": "monitor_id", "prs": "parser_id"}[tid.split("_")[0]]
    return DbResult(outcome="DONE", message=f"Added a {req.note_category or 'context'} note to {tid}.", **{field: tid})


def ingest_document(ctx: Ctx, req: RouterOutput, site: Site | None) -> DbResult:
    url = site.canonical_url if site else (req.site_ref or None)
    d = documents.ingest_document(ctx.store, req.document_path, req.kind or "reference", site_url=url)
    return DbResult(outcome="DONE", message=f"Stored {d.filename} as {d.doc_id} ({d.kind}" + (f", for site {d.site_id})." if d.site_id else ")."), doc_id=d.doc_id, site_id=d.site_id)


HANDLERS = {"CREATE_MONITOR": create_monitor, "UPDATE_MONITOR": update_monitor, "CREATE_PARSER": create_parser, "REVISE_PARSER": revise_parser, "RUN_NOW": run_now,
            "ADD_NOTE": add_note, "INGEST_DOCUMENT": ingest_document}
DELETES = {"DELETE_MONITOR": delete_monitor, "DELETE_PARSER": delete_parser, "DELETE_DOCUMENT": delete_document}


def act(ctx: Ctx, state: State) -> State:
    req, target = state["request"], state.get("target")
    try:
        if req.intent in DELETES: result = DELETES[req.intent](ctx, req, target, state.get("confirmed", False))
        elif req.intent in HANDLERS: result = HANDLERS[req.intent](ctx, req, target)
        else: result = DbResult(outcome="BLOCKED", message=f"The DB agent does not handle {req.intent}.")
    except (StorageError, ValueError) as e: result = DbResult(outcome="BLOCKED", message=str(e))
    return {"result": result}


# ---- query: bounded loop over read-only tools ----

def query(ctx: Ctx, state: State) -> State:
    req = state["request"]
    hints = "".join(f"\n{k}: {v}" for k, v in (("monitor_ref", req.monitor_ref), ("parser_ref", req.parser_ref)) if v)
    messages = [{"role": "user", "content": f"TASK: answer_query\nnow: {now()} (show times in {ctx.store.timezone})\nquestion: {req.question}{hints}"}]
    for _ in range(ctx.app.settings.agents.db_agent.max_graph_steps):
        try: response = ctx.agent.create(messages, QUERY_TOOLS)
        except LLMTruncated as e: return {"result": DbResult(outcome="BLOCKED", message=str(e))}
        messages.append({"role": "assistant", "content": response.content})
        calls = [b for b in response.content if b.type == "tool_use"]
        if not calls:
            answer = "".join(b.text for b in response.content if b.type == "text").strip()
            return {"result": DbResult(outcome="ANSWER", message=answer, answer=answer)}
        results = []
        for c in calls:
            text, is_error = tool_result(ctx.store, c.name, c.input or {}, ctx.app.settings)
            results.append({"type": "tool_result", "tool_use_id": c.id, "content": text, "is_error": is_error})
        messages.append({"role": "user", "content": results})
    return {"result": DbResult(outcome="BLOCKED", message="The question needed too many lookups; try asking something narrower.")}


# ---- graph ----

def after_resolve(state: State) -> str:
    if "result" in state: return END
    return "query" if state["request"].intent == "QUERY" else "act"


def build_graph(ctx: Ctx):
    g = StateGraph(State)
    g.add_node("resolve", lambda s: resolve(ctx, s))
    g.add_node("act", lambda s: act(ctx, s))
    g.add_node("query", lambda s: query(ctx, s))
    g.add_edge(START, "resolve")
    g.add_conditional_edges("resolve", after_resolve, ["act", "query", END])
    g.add_edge("act", END)
    g.add_edge("query", END)
    return g.compile()


def run_graph(app: App, store: Storage, request: RouterOutput, confirmed: bool = False) -> DbResult:
    if not request.is_complete: return DbResult(outcome="BLOCKED", message="The request is incomplete; answer the router's question first.")
    ctx = Ctx(app, store)
    state = build_graph(ctx).invoke({"request": request, "confirmed": confirmed}, {"recursion_limit": app.settings.agents.db_agent.max_graph_steps})
    return state["result"]
