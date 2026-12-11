import asyncio
import hashlib
import json
import logging
import sys
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ImageContent, TextContent
from pydantic import Field

from site_monitor import runner, usage, workflows
from site_monitor.agents import parser_agent as pa
from site_monitor.agents import summarizer
from site_monitor.agents.db_agent import ParserJob
from site_monitor.agents.factory import App
from site_monitor.db import monitors, sites
from site_monitor.db.storage import NotFound, Storage, StorageError

# MCP server for external clients (Claude Code, Claude Desktop, other agents), over stdio:
# - web discovery (inspect_page, fetch, find_in_page, read_more): the parser agent's own tools, same guardrails and sandbox;
# - run_now, report and list_monitors: the same code paths as `site-monitor run` / `report` / `list`.
# Our own agents keep calling these functions in-process; nothing here is on their path.

INSTRUCTIONS = """Site monitor tools.
Web discovery: start with inspect_page (real browser; returns ranked JSON data sources, pagination hints and the page text in pieces), then fetch a source's URL or find_in_page for HTML selectors; read_more returns the next piece of a long result. Requests go through SSRF checks; a host that served a block page is on a cooldown.
Monitors: list_monitors for IDs, run_now to run one now (records a snapshot and change events, may repair a broken parser with model calls), report to summarize changes and failures over a period."""


class _LazySandbox:  # the container runtime is only needed once a browser or parser actually runs
    def __init__(self, settings): self._settings, self._sb = settings, None

    def __getattr__(self, name: str) -> Any:
        if self._sb is None:
            from site_monitor.sandbox import Sandbox
            self._sb = Sandbox(self._settings)
        return getattr(self._sb, name)


class McpSession(pa.JobContext):
    # browsing is not a parser job: use the site record for that host if there is one, else a stable ID that is never saved,
    # so each site keeps one browser profile and looking at a page creates no records
    def site_for(self, url: str) -> str:
        if s := sites.find_site(self.store, url): return s.site_id
        return "site_" + hashlib.sha1(sites.site_host(url).encode()).hexdigest()[:8]


def _content(content: str | list[dict]) -> list[TextContent | ImageContent]:
    if isinstance(content, str): return [TextContent(type="text", text=content)]
    out: list[TextContent | ImageContent] = []
    for b in content:
        if b.get("type") == "text": out.append(TextContent(type="text", text=b["text"]))
        elif b.get("type") == "image": out.append(ImageContent(type="image", data=b["source"]["data"], mime_type=b["source"]["media_type"]))
    return out


class _Lines:  # collects what the CLI would print, so tools answer with the same text
    def __init__(self): self.lines: list[str] = []
    def say(self, text: str = "") -> None: self.lines.append(str(text))
    @property
    def text(self) -> str: return "\n".join(self.lines)


def build_server(app: App | None = None, store: Storage | None = None, sandbox: Any = None, fetch: Any = None) -> MCPServer:
    from site_monitor.main import parse_since, show_run, show_summary  # main imports this module for `site-monitor mcp`
    app = app or App()
    store = store or Storage.from_settings(app.settings)
    sandbox = sandbox or _LazySandbox(app.settings)
    fetcher = fetch  # kept under another name: the `fetch` tool below shadows it
    session = McpSession(app, store, sandbox, ParserJob(site_id="site_00000000"), "build", fetch=fetcher)
    server = MCPServer("site-monitor", instructions=INSTRUCTIONS)

    async def call(name: str, args: dict) -> list[TextContent | ImageContent]:
        content, is_error = await pa.run_tool(session, name, {k: v for k, v in args.items() if v is not None})
        if is_error: raise ToolError(content if isinstance(content, str) else json.dumps(content)[:2000])
        return _content(content)

    # ---- web discovery ----

    @server.tool(description=(
        "Open a page in a real (sandboxed) browser and report how its data can be scraped: every JSON source the page loaded (XHR/fetch calls, __NEXT_DATA__, "
        "embedded state, JSON-LD), ranked by same-site first and by relevance to `looking_for`, each with URL, item count, field names and pagination hints; plus feeds, "
        "cookie names and the page's text length. Bulky parts (source samples and replay details, page text) come back one piece at a time: the first piece now, "
        "the rest listed under `more` for read_more. No screenshot unless asked for (use one when the page looks blocked or the data doesn't match)."))
    async def inspect_page(url: str,
                           looking_for: Annotated[str, Field(description="what data you want, in plain words, e.g. 'blitz and bullet ratings'; ranks the sources")] = "",
                           actions: Annotated[list[dict] | None, Field(description="browser actions before reading: {click: CSS}, {click_text: text}, {scroll: screens}, {wait: ms}")] = None,
                           screenshot: bool = False,
                           screenshot_scale: Annotated[float | None, Field(description="0.3-1.0 of full size (default 0.65)")] = None,
                           engine: Literal["rebrowser", "zendriver"] | None = None) -> list[TextContent | ImageContent]:
        return await call("inspect_page", {"url": url, "looking_for": looking_for, "actions": actions, "screenshot": screenshot, "screenshot_scale": screenshot_scale, "engine": engine})

    @server.tool(description=(
        "Fetch one URL (or a request object {url, method, headers, cookies, data, json}) without running any page script, or with mode=browser to render it. "
        "JSON responses: status, the largest record list and its path, pagination hints, then the JSON's shape in pieces. HTML: embedded data, feeds, the browser's JSON "
        "calls, then the HTML in pieces. A block page puts the host on a cooldown."))
    async def fetch(request: Annotated[str | dict, Field(description="a URL, or {url, method, headers, cookies, data, json}")],
                    mode: Literal["http", "browser"] = "http", engine: Literal["rebrowser", "zendriver"] | None = None) -> list[TextContent | ImageContent]:
        return await call("fetch", {"request": request, "mode": mode, "engine": engine})

    @server.tool(description="Find visible text in a page's HTML and return CSS selectors for it and for the repeating item container around it (uses HTML already fetched or inspected; fetches over http otherwise).")
    async def find_in_page(url: str, text: str, max_results: int = 5) -> list[TextContent | ImageContent]:
        return await call("find_in_page", {"url": url, "text": text, "max_results": max_results})

    @server.tool(description="The next piece of a long inspect_page or fetch result, by its ref (e.g. 'o3:text'); no new request.")
    async def read_more(ref: str) -> list[TextContent | ImageContent]:
        return await call("read_more", {"ref": ref})

    # ---- monitors ----

    @server.tool(description="Monitors with their IDs, objectives, URLs, schedules and last runs. Use the IDs with run_now and report.", structured_output=False)
    async def list_monitors() -> str:
        rows = [{"monitor_id": m.monitor_id, "objective": m.objective, "url": m.url, "schedule": m.schedule.text, "enabled": m.enabled, "parser_id": m.parser_id,
                 "last_run_at": m.last_run_at, "last_success_at": m.last_success_at} for m in monitors.list_monitors(store)]
        return json.dumps(rows, indent=1) if rows else "No monitors yet."

    @server.tool(description=(
        "Run a monitor (mon_…) or one-off parser (prs_…) now, the same way the scheduler does: crawl with the saved parser, record a snapshot and change events, "
        "summarize. If the site's layout changed, a bounded automatic repair may build a new parser version (model calls, can take minutes). Returns the run's status, "
        "item count and summary."), structured_output=False)
    async def run_now(id: str, params: Annotated[dict[str, str] | None, Field(description="parser parameters for this run only")] = None) -> str:
        out = _Lines()
        try:
            with usage.trace(store, "manual_run", id):
                if id.startswith("mon_"): res = (await workflows.run_monitor(app, store, id, "manual", params or None, sandbox=sandbox, fetch=fetcher, summarize=True)).run
                elif id.startswith("prs_"):
                    with usage.step("crawl"): res = await runner.run_parser(app.settings, store, id, params or {}, sandbox=sandbox, fetch=fetcher)
                else: raise ToolError(f"{id!r} is not a monitor (mon_…) or parser (prs_…) id; see list_monitors")
        except (NotFound, StorageError, ValueError) as e: raise ToolError(str(e)) from e
        show_run(out, store, res)
        return out.text

    @server.tool(description="Summarize changes and failures since a time, for one monitor or all: e.g. since='24h', '7d', '30m' or '2026-12-01'. Says 'No changes' when nothing new happened.",
                 structured_output=False)
    async def report(monitor_id: str = "", since: str = "24h") -> str:
        out = _Lines()
        try:
            start = parse_since(since)
            if monitor_id: monitors.get_monitor(store, monitor_id)
            with usage.trace(store, "report", monitor_id or "all"):
                with usage.step("summarizer"): summary = await asyncio.to_thread(summarizer.report, app, store, start, monitor_id or None)
        except (NotFound, StorageError, ValueError) as e: raise ToolError(str(e)) from e
        out.say(f"Report since {start}" + (f" for {monitor_id}" if monitor_id else ""))
        show_summary(out, summary)
        return out.text

    return server


def main() -> int:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(message)s")  # stdout carries the protocol
    build_server().run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
