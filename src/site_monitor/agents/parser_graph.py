import asyncio
import copy
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from site_monitor import usage
from site_monitor.agents.factory import AgentLLM, LLMRefusal, LLMTruncated, Usage
from site_monitor.agents.parser_agent import JobContext, first_message, run_tool
from site_monitor.db import usage as usage_db

HIGH_EFFORTS = ("high", "xhigh", "max")
NUDGE = "Keep going with your tools. When the parser works, call finish; if you are truly stuck, explain why in 1-2 short paragraph(s) and stop."


class State(TypedDict, total=False):
    messages: list[dict]
    steps: int  # model turns
    elapsed: float  # seconds spent working (time waiting for the user is not counted)
    attempts: int  # rejected finish calls
    nudged: bool
    pending: list[dict]  # tool results waiting for the user's answer
    ask: dict | None  # {"id", "kind", "question"}
    status: str  # running | done | failed
    error: str


# what a caller sees after start() or answer()
@dataclass
class Outcome:
    status: str  # done | failed | question
    result: dict | None = None
    error: str = ""
    question: dict | None = None  # {"kind", "question"} when status is "question"
    usage: Usage = field(default_factory=Usage)
    steps: int = 0


def _dump(block: Any) -> dict: return block if isinstance(block, dict) else block.model_dump(mode="json", exclude_none=True)


class ParserGraph:
    def __init__(self, ctx: JobContext):
        self.ctx, self.cfg = ctx, ctx.cfg
        self.agent: AgentLLM = ctx.app.agent("parser_agent")
        if self.cfg.effort in HIGH_EFFORTS: ctx.effort_raised = True  # nothing higher to switch to (raise_effort is not offered)
        self.thread = {"configurable": {"thread_id": uuid.uuid4().hex}, "recursion_limit": self.cfg.max_graph_steps * 4 + 10}
        self.graph = self._build()

    # ---- nodes ----

    def _over_budget(self, s: State) -> str:
        if s.get("steps", 0) >= self.cfg.max_graph_steps: return f"stopped after {self.cfg.max_graph_steps} turns without a working parser"
        if s.get("elapsed", 0) >= self.cfg.timeout_seconds: return f"stopped after {self.cfg.timeout_seconds:.0f}s of work without a working parser"
        if self.agent.usage.billable_tokens >= self.cfg.max_tokens_per_job: return f"stopped after using {self.agent.usage.billable_tokens} tokens (budget {self.cfg.max_tokens_per_job})"
        return ""

    async def model(self, s: State) -> State:
        if why := self._over_budget(s): return {"status": "failed", "error": why}
        t = time.monotonic()
        try: resp = await asyncio.to_thread(self.agent.create, s["messages"], self.ctx.tools(), True, True, True)
        except LLMTruncated:
            return {"messages": s["messages"] + [{"role": "user", "content": "Your last reply was cut off at the token limit. Continue with shorter steps."}],
                    "steps": s.get("steps", 0) + 1, "elapsed": s.get("elapsed", 0) + time.monotonic() - t}
        except LLMRefusal as e: return {"status": "failed", "error": str(e)}
        msgs = s["messages"] + [{"role": "assistant", "content": [_dump(b) for b in resp.content]}]
        update: State = {"messages": msgs, "steps": s.get("steps", 0) + 1, "elapsed": s.get("elapsed", 0) + time.monotonic() - t}
        if not any(_dump(b).get("type") == "tool_use" for b in resp.content):
            if s.get("nudged"):
                said = " ".join(_dump(b).get("text", "") for b in resp.content).strip()
                return {**update, "status": "failed", "error": f"the agent stopped without saving a parser: {said[:800]}"}
            update.update(nudged=True, messages=msgs + [{"role": "user", "content": NUDGE}])
        return update

    async def _call(self, c: dict) -> dict:
        t = time.monotonic()
        content, is_error = await run_tool(self.ctx, c["name"], c.get("input") or {})
        detail = ("saved" if self.ctx.result else "rejected") if c["name"] == "finish" else ""
        usage.record_event("tool", c["name"], time.monotonic() - t, content, is_error, detail)
        return _result(c, content, is_error)

    # a turn's tool calls run together (finish last, after the others); results go back in call order
    async def tools(self, s: State) -> State:
        t = time.monotonic()
        calls = [b for b in s["messages"][-1]["content"] if b.get("type") == "tool_use"]
        done: dict[str, dict] = {}
        ask, attempts, status = None, s.get("attempts", 0), "running"
        for c in calls:
            if c["name"] != "ask_user": continue
            if self.ctx.mode == "repair": done[c["id"]] = _result(c, "ask_user is not available during repair; the user is not present", True)
            elif self.ctx.questions_asked >= self.cfg.max_user_questions: done[c["id"]] = _result(c, f"question limit reached ({self.cfg.max_user_questions}); continue with what you have", True)
            elif ask: done[c["id"]] = _result(c, "only one question at a time", True)
            else: ask = {"id": c["id"], "kind": c["input"].get("kind", "clarify"), "question": c["input"].get("question", "")}
        others = [c for c in calls if c["name"] not in ("ask_user", "finish")]
        for c, r in zip(others, await asyncio.gather(*(self._call(c) for c in others))): done[c["id"]] = r
        for c in (c for c in calls if c["name"] == "finish"):
            if status == "done": done[c["id"]] = _result(c, "already saved by an earlier finish in this turn", True); continue
            done[c["id"]] = await self._call(c)
            if self.ctx.result: status = "done"
            else: attempts += 1
        results = [done[c["id"]] for c in calls if c["id"] in done]
        update: State = {"elapsed": s.get("elapsed", 0) + time.monotonic() - t, "attempts": attempts, "nudged": False}
        if status == "done": return {**update, "status": "done", "messages": s["messages"] + [{"role": "user", "content": results}]}
        if attempts >= self.cfg.max_attempts: return {**update, "status": "failed", "error": f"finish was rejected {attempts} times: {_text_of(results[-1])[:800]}"}
        if ask: return {**update, "pending": results, "ask": ask}  # an effort change waits until after the answer
        return {**update, "messages": s["messages"] + self._with_effort(results)}

    # the turn's results, plus a switch to high effort when asked for (raise_effort) or earned (a rejected finish, two failed tests).
    # A per-message system message changes effort without restarting the prompt cache; it only applies after a user turn with new
    # input, so a short text block follows the tool results.
    def _with_effort(self, results: list[dict]) -> list[dict]:
        ctx = self.ctx
        if not ctx.effort_request or ctx.effort_raised: return [{"role": "user", "content": results}]
        reason, ctx.effort_raised, ctx.effort_request = ctx.effort_request, True, ""
        usage.record_event("effort", "high", 0.0, detail=reason)
        return [{"role": "user", "content": [*results, {"type": "text", "text": f"(Effort is now high: {reason}.)"}]},
                {"role": "system", "content": [], "output_config": {"effort": "high"}}]

    def ask(self, s: State) -> State:
        q = s["ask"]
        if q["kind"] == "credential": self.ctx.secret_ids.add(q["id"])  # kept out of transcripts
        answer = interrupt({"kind": q["kind"], "question": q["question"]})  # graph pauses here until answer() resumes it
        self.ctx.questions_asked += 1
        reply = _result({"id": q["id"]}, f"The user answered: {answer}" if str(answer).strip() else "The user did not answer; continue without it.", False)
        return {"messages": s["messages"] + [{"role": "user", "content": [*s.get("pending", []), reply]}], "pending": [], "ask": None}

    # ---- wiring ----

    def _build(self):
        g = StateGraph(State)
        g.add_node("model", self.model)
        g.add_node("tools", self.tools)
        g.add_node("ask", self.ask)
        g.add_edge(START, "model")
        g.add_conditional_edges("model", lambda s: END if s.get("status") in ("done", "failed") else "tools" if s["messages"][-1]["role"] == "assistant" else "model", ["tools", "model", END])
        g.add_conditional_edges("tools", lambda s: END if s.get("status") in ("done", "failed") else "ask" if s.get("ask") else "model", ["ask", "model", END])
        g.add_edge("ask", "model")
        return g.compile(checkpointer=InMemorySaver())

    def _outcome(self, s: dict) -> Outcome:
        common = {"usage": self.agent.usage, "steps": s.get("steps", 0)}
        if s.get("__interrupt__"): return Outcome("question", question=s["__interrupt__"][0].value, **common)
        if s.get("status") == "done": return Outcome("done", result=self.ctx.result, **common)
        return Outcome("failed", error=s.get("error") or "the agent stopped unexpectedly", **common)

    async def start(self) -> Outcome:
        return self._outcome(await self.graph.ainvoke({"messages": [first_message(self.ctx)], "status": "running"}, self.thread))

    async def answer(self, text: str) -> Outcome:
        return self._outcome(await self.graph.ainvoke(Command(resume=text), self.thread))


def _result(call: dict, content: Any, is_error: bool) -> dict:
    return {"type": "tool_result", "tool_use_id": call["id"], "content": content, **({"is_error": True} if is_error else {})}


def _text_of(result: dict) -> str:
    c = result.get("content")
    return c if isinstance(c, str) else " ".join(b.get("text", "") for b in c if isinstance(b, dict))


# ---- transcripts ----

# a copy of the conversation that is safe and small to keep: images and PDFs become size notes, credential answers are hidden
def redact(messages: list[dict], secret_ids: set[str]) -> list[dict]:
    def block(b):
        if not isinstance(b, dict): return b
        t = b.get("type")
        if t == "image":
            wh = usage.png_size(b.get("source", {}).get("data", ""))
            return {"type": "text", "text": f"[image {wh[0]}x{wh[1]}, ~{usage.image_tokens(*wh)} tokens]" if wh else "[image]"}
        if t == "document" and b.get("source", {}).get("type") == "base64": return {"type": "text", "text": f"[document {b.get('title', '')}]"}
        if t == "tool_result":
            if b.get("tool_use_id") in secret_ids: return {**b, "content": "[credential]"}
            if isinstance(b.get("content"), list): return {**b, "content": [block(x) for x in b["content"]]}
        if t in ("thinking", "redacted_thinking"): return {k: v for k, v in b.items() if k not in ("signature", "data")}
        return b
    return [{**m, "content": [block(b) for b in m["content"]] if isinstance(m.get("content"), list) else m.get("content")} for m in copy.deepcopy(messages)]


def save_transcript(g: "ParserGraph", out: Outcome) -> None:
    ctx = g.ctx
    if not ctx.cfg.save_transcripts: return
    try:
        msgs = (g.graph.get_state(g.thread).values or {}).get("messages") or []
        name = usage.current_id() or f"job_{g.thread['configurable']['thread_id'][:12]}"
        payload = {"trace_id": usage.current_id(), "mode": ctx.mode, "url": ctx.job.url, "objective": ctx.job.objective, "site_id": ctx.job.site_id, "monitor_id": ctx.job.monitor_id,
                   "parser_id": (ctx.result or {}).get("parser_id") or ctx.job.parser_id, "outcome": out.status, "error": out.error, "turns": out.steps,
                   "billable_tokens": out.usage.billable_tokens, "messages": redact(msgs, ctx.secret_ids)}
        usage_db.save_transcript(ctx.store, f"{name}_{ctx.mode}", payload, ctx.cfg.keep_transcripts)
    except Exception as e: logging.getLogger("site_monitor").warning(f"could not save the parser agent transcript: {e}")  # never break the job over a log


# run a whole job; ask(question) -> answer is called for each question (None: questions get "no answer")
async def run_job(ctx: JobContext, ask: Callable[[dict], str] | None = None) -> Outcome:
    g = ParserGraph(ctx)
    out = await g.start()
    while out.status == "question":
        answer = await asyncio.to_thread(ask, out.question) if ask else ""
        out = await g.answer(answer)
    save_transcript(g, out)
    return out
