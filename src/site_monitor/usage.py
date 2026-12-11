import base64
import logging
import struct
import time
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

from site_monitor.db.models import Trace, TraceEvent, TraceStep
from site_monitor.db.storage import Storage, new_id, now

# Time and tokens per step for one piece of work (a typed request, a run, a scheduled run). The current trace travels in a
# context variable, so it follows asyncio tasks and to_thread calls and concurrent scheduler runs never mix their numbers.
log = logging.getLogger("site_monitor")
_current: ContextVar["Live | None"] = ContextVar("site_monitor_trace", default=None)
COUNTS = ("calls", "input_tokens", "cache_write_tokens", "cache_read_tokens", "output_tokens", "cost_usd")


class Frame:  # one open step; child steps and waiting for the user are subtracted from its time
    def __init__(self, name: str): self.name, self.started, self.excluded = name, time.monotonic(), 0.0


class Live:
    def __init__(self, kind: str, request: str, max_events: int = 200):
        self.trace = Trace(trace_id=new_id("trc"), kind=kind, request=request[:300], started_at=now())
        self.started, self.waited, self.stack, self.max_events = time.monotonic(), 0.0, [], max_events
        self.steps: dict[str, TraceStep] = {}
        self.events: list[TraceEvent] = []
        self.dropped = 0

    def step_name(self) -> str: return self.stack[-1].name if self.stack else "other"

    def add_event(self, kind: str, name: str, seconds: float, **kw) -> None:
        if len(self.events) >= self.max_events: self.dropped += 1; return
        self.events.append(TraceEvent(at_s=round(time.monotonic() - self.started - seconds, 2), step=self.step_name(), kind=kind, name=name, seconds=round(seconds, 2), **kw))

    def _step(self, name: str) -> TraceStep: return self.steps.setdefault(name, TraceStep(name=name))

    def add_call(self, rec) -> None:
        s = self._step(self.step_name())
        s.calls += 1; s.input_tokens += rec.input_tokens; s.cache_write_tokens += rec.cache_write_tokens; s.cache_read_tokens += rec.cache_read_tokens; s.output_tokens += rec.output_tokens
        s.cost_usd = round(s.cost_usd + getattr(rec, "cost_usd", 0.0), 9)
        if rec.model not in s.models: s.models = [*s.models, rec.model]
        self.add_event("model", rec.agent, rec.seconds, input_tokens=rec.input_tokens, cache_write_tokens=rec.cache_write_tokens, cache_read_tokens=rec.cache_read_tokens,
                       output_tokens=rec.output_tokens, cost_usd=getattr(rec, "cost_usd", 0.0), detail=rec.stop_reason)

    def add_run(self, run_id: str) -> None:
        if run_id not in self.trace.run_ids: self.trace.run_ids = [*self.trace.run_ids, run_id]

    def finish(self) -> Trace:
        t, steps = self.trace, list(self.steps.values())
        if t.kind == "scheduled" and any(s.name == "repair" and s.calls for s in steps): t.kind = "scheduled_repair"
        total = TraceStep(name="total", seconds=round(time.monotonic() - self.started - self.waited, 2), models=sorted({m for s in steps for m in s.models}))
        for k in COUNTS: setattr(total, k, round(sum(getattr(s, k) for s in steps), 9))
        t.steps, t.total, t.finished_at, t.waited_seconds, t.events, t.events_dropped = steps, total, now(), round(self.waited, 2), self.events, self.dropped
        return t


def current() -> Live | None: return _current.get()
def current_id() -> str | None: return (c := _current.get()) and c.trace.trace_id


# one trace around a piece of work; nested calls join the outer trace. Saved to data/usage.json at the end (best-effort).
@contextmanager
def trace(store: Storage | None, kind: str, request: str = "") -> Iterator[Live]:
    if (outer := _current.get()) is not None:
        yield outer
        return
    live = Live(kind, request, getattr(store, "max_trace_events", 200))
    token = _current.set(live)
    try: yield live
    finally:
        _current.reset(token)
        live.finish()
        if store is not None and (live.trace.run_ids or live.trace.total.calls):  # nothing ran and no model was called (e.g. a skipped run): not worth keeping
            from site_monitor.db import usage as usage_db
            try: usage_db.save_trace(store, live.trace)
            except Exception as e: log.warning(f"could not save usage trace {live.trace.trace_id}: {e}")


# time a named step of the current trace (no-op outside a trace); steps with the same name add up
@contextmanager
def step(name: str) -> Iterator[None]:
    live = _current.get()
    if live is None:
        yield
        return
    f = Frame(name)
    live.stack.append(f)
    live._step(name)
    try: yield
    finally:
        live.stack.remove(f)
        elapsed = time.monotonic() - f.started
        live.steps[name].seconds = round(live.steps[name].seconds + elapsed - f.excluded, 2)
        if live.stack: live.stack[-1].excluded += elapsed  # the parent step doesn't count this time again


# time spent waiting for the user's answer is not counted anywhere
@contextmanager
def waiting() -> Iterator[None]:
    live, started = _current.get(), time.monotonic()
    try: yield
    finally:
        if live is not None:
            w = time.monotonic() - started
            live.waited += w
            for f in live.stack: f.excluded += w


def record_call(rec) -> None:
    if (live := _current.get()) is not None: live.add_call(rec)


def record_run(run_id: str) -> None:
    if (live := _current.get()) is not None: live.add_run(run_id)


# a tool call (or another event such as an effort change) in the current step; content is what went back to the model
def record_event(kind: str, name: str, seconds: float, content: Any = None, error: bool = False, detail: str = "") -> None:
    if (live := _current.get()) is None: return
    chars, tokens = content_size(content)
    live.add_event(kind, name, seconds, result_chars=chars, result_tokens_est=tokens, error=error, detail=detail[:200])


# ---- sizes of what goes to the model ----

def png_size(b64: str) -> tuple[int, int] | None:
    try: head = base64.b64decode(b64[:44])
    except Exception: return None
    return struct.unpack(">II", head[16:24]) if head[:8] == b"\x89PNG\r\n\x1a\n" and len(head) >= 24 else None


# image tokens are about width*height/750 (after the API's own downscaling to a 1568px long edge)
def image_tokens(w: int, h: int) -> int:
    scale = min(1.0, 1568 / max(w, h, 1))
    return int(w * scale * h * scale / 750)


# (characters, estimated tokens) of a tool result: text at ~4 chars/token, images by pixels
def content_size(content: Any) -> tuple[int, int]:
    if content is None: return 0, 0
    if isinstance(content, str): return len(content), len(content) // 4
    chars = tokens = 0
    for b in content if isinstance(content, list) else [content]:
        if not isinstance(b, dict): continue
        if b.get("type") == "image":
            wh = png_size(b.get("source", {}).get("data", ""))
            tokens += image_tokens(*wh) if wh else 1600
        else:
            t = b.get("text") or ""
            chars += len(t); tokens += len(t) // 4
    return chars, tokens


# ---- display ----

def k(n: int) -> str: return "-" if not n else f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def usd(x: float) -> str: return f"${x:.4f}" if x < 1 else f"${x:.2f}"


def short_model(models: list[str]) -> str: return ", ".join(m.removeprefix("claude-") for m in models) or "-"


def format_table(t: Trace) -> list[str]:
    rows = [("step", "model", "sec", "calls", "in", "cache_w", "cache_r", "out", "~cost")]
    for s in [*t.steps, *([t.total] if t.total else [])]:
        rows.append((s.name, short_model(s.models) if s.name != "total" else "", f"{s.seconds:.1f}", k(s.calls), k(s.input_tokens), k(s.cache_write_tokens), k(s.cache_read_tokens), k(s.output_tokens), usd(s.cost_usd) if s.calls else "-"))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    head = f"Usage ({t.kind}, {t.trace_id})" + (f"; {t.waited_seconds:.0f}s waiting for you not counted" if t.waited_seconds >= 1 else "")
    return [head, *("  " + "  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows), *step_breakdown(t)]


# one line per step that had tool calls: turns, model time, and per-tool counts, time and result size
def step_breakdown(t: Trace) -> list[str]:
    out = []
    for name in dict.fromkeys(e.step for e in t.events if e.kind == "tool"):
        ev = [e for e in t.events if e.step == name]
        model = [e for e in ev if e.kind == "model"]
        tools: dict[str, list] = defaultdict(list)
        for e in ev:
            if e.kind == "tool": tools[e.name].append(e)
        parts = [f"{tool} ×{len(es)} {sum(e.seconds for e in es):.1f}s {k(sum(e.result_tokens_est for e in es))} tok" + (f" ({sum(e.error for e in es)} failed)" if any(e.error for e in es) else "")
                 for tool, es in tools.items()]
        out.append(f"  {name}: {len(model)} turns, {sum(e.seconds for e in model):.1f}s model; " + "; ".join(parts))
    return out


def format_events(t: Trace) -> list[str]:
    rows = [("at", "step", "kind", "name", "sec", "in", "cache_w", "cache_r", "out", "~cost", "result", "note")]
    for e in t.events:
        rows.append((f"{e.at_s:.1f}", e.step, e.kind, e.name, f"{e.seconds:.1f}", k(e.input_tokens), k(e.cache_write_tokens), k(e.cache_read_tokens), k(e.output_tokens),
                     usd(e.cost_usd) if e.kind == "model" else "-", f"~{k(e.result_tokens_est)} tok" if e.kind == "tool" else "-", ("ERROR " if e.error else "") + e.detail))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = ["  " + "  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows]
    return lines + ([f"  … {t.events_dropped} more events not recorded"] if t.events_dropped else [])


def one_line(t: Trace) -> str:
    s = t.total
    return f"tokens in={s.input_tokens} cache_write={s.cache_write_tokens} cache_read={s.cache_read_tokens} out={s.output_tokens} ~{usd(s.cost_usd)} ({s.calls} model calls)" if s and s.calls else "no model calls"
