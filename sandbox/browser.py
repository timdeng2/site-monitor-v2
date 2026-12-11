"""Runs INSIDE the browser container. Reads one JSON job on stdin, prints one JSON result on stdout.

Commands (job["command"]):
  discover: load job["url"], optionally run job["actions"], and return the rendered HTML, visible text, every XHR/fetch JSON
            response (with request headers and body so it can be replayed), cookies, and an optional screenshot.
  fetch:    load each request in job["requests"] and return one page per request (same shape the http fetcher returns).

Common job keys: engine ("rebrowser" | "zendriver"), channel ("chrome" | "chromium"), proxy (URL or ""),
allow_private (tests only), timeout_s, settle_ms.

Engines adapted from the v2 prototype (v2/container/discover.py and discover2.py); see v2/ANTIBOT_PROGRESS.md for why
each stealth step exists. stdout carries only the final JSON; diagnostics go to stderr.
"""
import asyncio
import base64
import contextlib
import glob
import ipaddress
import json
import os
import re
import socket
import sys
import time
from urllib.parse import urlsplit

PROFILE_DIR = "/profile"
MAX_CALLS = 100
LAUNCH_ARGS = ["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage"]


def log(*a): print(*a, file=sys.stderr, flush=True)


# ---- address guard: the browser may only load public addresses (mirrors site_monitor.guardrails) ----

_host_ok: dict = {}
ALLOW_HOSTS: set = set()  # tests only: host names treated as public


def public_url(url: str) -> bool:
    p = urlsplit(url)
    if p.scheme in ("data", "blob", "about"): return True
    if p.scheme not in ("http", "https") or not p.hostname: return False
    host = p.hostname
    if host in ALLOW_HOSTS: return True
    if host not in _host_ok:
        try: ips = [host] if _is_ip(host) else {ai[4][0] for ai in socket.getaddrinfo(host, None)}
        except OSError: ips = []
        _host_ok[host] = bool(ips) and all(_public_ip(ip) for ip in ips)
    return _host_ok[host]


def _is_ip(h: str) -> bool:
    try: ipaddress.ip_address(h.strip("[]")); return True
    except ValueError: return False


def _public_ip(ip: str) -> bool:
    a = ipaddress.ip_address(ip.strip("[]").split("%")[0])
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped: a = a.ipv4_mapped
    return a.is_global and not (a.is_private or a.is_loopback or a.is_link_local or a.is_multicast or a.is_reserved or a.is_unspecified)


# ---- shared helpers ----

def clean_text(text: str) -> str: return re.sub(r" {2,}", " ", re.sub(r"\n{3,}", "\n\n", text or "")).strip()


def find_chrome(channel: str) -> str | None:
    if channel == "chrome":
        for p in ("/opt/google/chrome/chrome", "/usr/bin/google-chrome"):
            if os.path.exists(p): return p
    found = sorted(glob.glob("/ms-playwright/chromium-*/chrome-linux*/chrome"))
    return found[-1] if found else None


def clear_singleton_locks() -> None:
    # a profile used by an earlier container keeps Chrome's lock files, which name a host that no longer exists
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        with contextlib.suppress(OSError): os.remove(os.path.join(PROFILE_DIR, name))


def identity_from_ua(ua: str, platform: str = "Linux x86_64") -> dict:
    # honest identity: the real browser build with only "Headless" removed (v2 finding: invented identities create mismatches)
    ua = ua.replace("HeadlessChrome", "Chrome")
    m = re.search(r"Chrome/(\d+)", ua)
    major = m.group(1) if m else "136"
    return {"user_agent": ua, "sec_ch_ua": f'"Not)A;Brand";v="8", "Chromium";v="{major}"', "platform": platform}


def page_result(req: dict, final_url: str, status: int, headers: dict, text: str, json_calls: list, cookies: list) -> dict:
    parsed = None
    if "json" in (headers.get("content-type") or "").lower():
        with contextlib.suppress(ValueError): parsed = json.loads(text)
    return {"url": req["url"], "final_url": final_url, "status": status, "headers": headers, "text": text, "json": parsed, "meta": req.get("meta") or {},
            "request": req, "json_calls": json_calls, "cookies": cookies}


def is_navigation(req: dict) -> bool: return req.get("method", "GET").upper() == "GET" and req.get("data") is None and req.get("json_body") is None


# ---- rebrowser-playwright engine (v2 discover.py) ----

@contextlib.contextmanager
def rebrowser_session(job: dict):
    from rebrowser_playwright.sync_api import sync_playwright
    from playwright_stealth import Stealth
    with sync_playwright() as p:
        exe = find_chrome(job.get("channel", "chromium")) if job.get("channel") == "chrome" else None
        probe = p.chromium.launch(headless=True, executable_path=exe)
        ident = identity_from_ua(f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{probe.version} Safari/537.36")
        probe.close()
        stealth = Stealth(navigator_platform_override=ident["platform"], navigator_user_agent_override=ident["user_agent"], sec_ch_ua_override=ident["sec_ch_ua"])
        clear_singleton_locks()
        ctx = p.chromium.launch_persistent_context(PROFILE_DIR, headless=True, executable_path=exe, args=LAUNCH_ARGS, user_agent=ident["user_agent"], viewport={"width": 1366, "height": 900},
                                                   locale="en-US", proxy={"server": job["proxy"]} if job.get("proxy") else None,
                                                   extra_http_headers={"Accept-Language": "en-US,en;q=0.9", "sec-ch-ua": ident["sec_ch_ua"], "sec-ch-ua-platform": '"Linux"'})
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            # raw CDP instead of add_init_script, which leaves a window.__pwInitScripts marker (v2 finding)
            ctx.new_cdp_session(page).send("Page.addScriptToEvaluateOnNewDocument", {"source": stealth.script_payload})
            if not job.get("allow_private"): ctx.route("**/*", lambda route: route.continue_() if public_url(route.request.url) else route.abort("blockedbyclient"))
            yield ctx, page
        finally:
            ctx.close()


# calls may be a list, or a dict whose "calls" list is swapped per page (one listener for many pages)
def rebrowser_capture(page, sink):
    def on_response(resp):
        calls = sink["calls"] if isinstance(sink, dict) else sink
        try:
            if len(calls) >= MAX_CALLS or resp.request.resource_type not in ("xhr", "fetch"): return
            if "json" not in resp.headers.get("content-type", "").lower(): return
            calls.append({"url": resp.url, "method": resp.request.method, "status": resp.status, "request_headers": dict(resp.request.headers),
                          "request_body": resp.request.post_data, "body": resp.json()})
        except Exception:
            pass  # one unreadable response must not stop the rest
    page.on("response", on_response)


def rebrowser_actions(page, actions: list) -> list:
    done = []
    for a in actions or []:
        try:
            if "click" in a: page.click(a["click"], timeout=5000)
            elif "click_text" in a: page.get_by_text(a["click_text"]).first.click(timeout=5000)
            elif "scroll" in a:
                for _ in range(int(a["scroll"])): page.mouse.wheel(0, 900); page.wait_for_timeout(400)
            elif "wait" in a: page.wait_for_timeout(min(int(a["wait"]), 15000))
            page.wait_for_timeout(800)
            done.append({"action": a, "ok": True})
        except Exception as e:
            done.append({"action": a, "ok": False, "error": str(e)[:300]})
    return done


def rebrowser_goto(page, url: str, timeout_s: float, settle_ms: int):
    resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout_s * 1000)
    with contextlib.suppress(Exception): page.wait_for_load_state("networkidle", timeout=min(timeout_s, 15) * 1000)
    page.mouse.move(200, 200)
    page.mouse.wheel(0, 400)
    page.wait_for_timeout(settle_ms)
    return resp


# screenshots are downscaled to job["screenshot_scale"] of the viewport (fewer image tokens for the model)
def scaled_png(png: bytes, scale: float) -> str:
    scale = min(1.0, max(0.1, float(scale or 1.0)))
    if scale < 1.0:
        import io
        from PIL import Image
        img = Image.open(io.BytesIO(png))
        img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
        buf = io.BytesIO(); img.save(buf, format="PNG", optimize=True); png = buf.getvalue()
    return base64.b64encode(png).decode()


def rebrowser_discover(job: dict) -> dict:
    calls: list = []
    with rebrowser_session(job) as (ctx, page):
        rebrowser_capture(page, calls)
        resp = rebrowser_goto(page, job["url"], job["timeout_s"], job["settle_ms"])
        actions = rebrowser_actions(page, job.get("actions"))
        page.wait_for_timeout(500)
        shot = scaled_png(page.screenshot(type="png"), job.get("screenshot_scale", 1.0)) if job.get("screenshot") else None
        return {"ok": True, "final_url": page.url, "status": resp.status if resp else 0, "html": page.content(), "text": clean_text(page.inner_text("body"))[:20000],
                "json_calls": calls, "cookies": ctx.cookies(), "screenshot_png_b64": shot, "actions": actions}


def rebrowser_fetch(job: dict) -> dict:
    pages, sink = [], {"calls": []}
    with rebrowser_session(job) as (ctx, page):
        rebrowser_capture(page, sink)
        for req in job["requests"]:
            calls = sink["calls"] = []
            try:
                if req.get("cookies"): ctx.add_cookies([{"name": k, "value": v, "url": req["url"]} for k, v in req["cookies"].items()])
                if is_navigation(req):
                    page.set_extra_http_headers(req.get("headers") or {})
                    resp = rebrowser_goto(page, req["url"], job["timeout_s"], job["settle_ms"])
                    headers = {k.lower(): v for k, v in (resp.headers if resp else {}).items()}
                    headers["content-type"] = "text/html"  # the rendered DOM is HTML whatever the original response was
                    pages.append(page_result(req, page.url, resp.status if resp else 0, headers, page.content(), calls, ctx.cookies()))
                else:
                    body = json.dumps(req["json_body"]) if req.get("json_body") is not None else req.get("data")
                    headers = dict(req.get("headers") or {})
                    if req.get("json_body") is not None: headers.setdefault("content-type", "application/json")
                    r = ctx.request.fetch(req["url"], method=req.get("method", "GET"), headers=headers, data=body, max_redirects=0 if not job.get("allow_private") else 5,
                                          timeout=job["timeout_s"] * 1000)
                    pages.append(page_result(req, r.url, r.status, {k.lower(): v for k, v in r.headers.items()}, r.text(), [], ctx.cookies()))
            except Exception as e:
                pages.append({"url": req["url"], "error": f"{type(e).__name__}: {str(e)[:500]}"})
    return {"ok": True, "pages": pages}


# ---- zendriver engine (v2 discover2.py) ----

async def zendriver_session(job: dict):
    import zendriver
    from zendriver import cdp
    from playwright_stealth import Stealth
    exe = find_chrome(job.get("channel", "chromium"))
    args = LAUNCH_ARGS + ([f"--proxy-server={job['proxy']}"] if job.get("proxy") else [])
    probe = await zendriver.start(headless=True, browser_executable_path=exe, sandbox=False)
    ident = identity_from_ua(await probe.main_tab.evaluate("navigator.userAgent"), await probe.main_tab.evaluate("navigator.platform"))
    await probe.stop()
    stealth = Stealth(navigator_platform_override=ident["platform"], navigator_user_agent_override=ident["user_agent"], sec_ch_ua_override=ident["sec_ch_ua"])
    clear_singleton_locks()
    browser = await zendriver.start(headless=True, user_data_dir=PROFILE_DIR, browser_executable_path=exe, browser_args=args, sandbox=False, user_agent=ident["user_agent"])
    tab = browser.main_tab
    await tab.send(cdp.page.add_script_to_evaluate_on_new_document(source=stealth.script_payload))
    await tab.send(cdp.network.enable())
    if not job.get("allow_private"): await _zendriver_guard(tab)
    return browser, tab


async def _zendriver_guard(tab):
    from zendriver import cdp
    loop = asyncio.get_running_loop()

    async def decide(ev):
        try:
            if public_url(ev.request.url): await tab.send(cdp.fetch.continue_request(request_id=ev.request_id))
            else: await tab.send(cdp.fetch.fail_request(request_id=ev.request_id, error_reason=cdp.network.ErrorReason.BLOCKED_BY_CLIENT))
        except Exception as e:
            log("guard:", e)

    # sync handler + run_coroutine_threadsafe: zendriver runs sync handlers in a worker thread (v2 finding)
    def on_paused(ev):
        if isinstance(ev, cdp.fetch.RequestPaused): asyncio.run_coroutine_threadsafe(decide(ev), loop)
    tab.add_handler(cdp.fetch.RequestPaused, on_paused)
    await tab.send(cdp.fetch.enable(patterns=[cdp.fetch.RequestPattern(url_pattern="*")]))


# sink = {"calls": [...], "doc": {...}}; swap its contents per page so one set of handlers serves many pages
def _zendriver_capture(tab, sink: dict):
    from zendriver import cdp
    loop = asyncio.get_running_loop()
    methods, req_info, pending = {}, {}, {}

    def on_request(ev):
        if isinstance(ev, cdp.network.RequestWillBeSent):
            methods[ev.request_id] = ev.request.method
            req_info[ev.request_id] = (dict(ev.request.headers or {}), ev.request.post_data)

    def on_response(ev):
        if not isinstance(ev, cdp.network.ResponseReceived): return
        doc = sink["doc"]
        if ev.type_ == cdp.network.ResourceType.DOCUMENT and not doc: doc.update(status=ev.response.status, headers={k.lower(): v for k, v in dict(ev.response.headers or {}).items()})
        if ev.type_ in (cdp.network.ResourceType.XHR, cdp.network.ResourceType.FETCH) and "json" in (ev.response.mime_type or "").lower():
            pending[ev.request_id] = (ev.response.url, ev.response.status)

    async def finished(ev):
        try:
            calls = sink["calls"]
            if not isinstance(ev, cdp.network.LoadingFinished) or ev.request_id not in pending or len(calls) >= MAX_CALLS: return
            url, status = pending.pop(ev.request_id)
            body, is_b64 = await tab.send(cdp.network.get_response_body(ev.request_id))
            if is_b64: return
            headers, post = req_info.get(ev.request_id, ({}, None))
            calls.append({"url": url, "method": methods.get(ev.request_id, "GET"), "status": status, "request_headers": headers, "request_body": post, "body": json.loads(body)})
        except Exception:
            pass

    tab.add_handler(cdp.network.RequestWillBeSent, on_request)
    tab.add_handler(cdp.network.ResponseReceived, on_response)
    tab.add_handler(cdp.network.LoadingFinished, lambda ev: asyncio.run_coroutine_threadsafe(finished(ev), loop))


async def _zendriver_actions(tab, actions: list) -> list:
    done = []
    for a in actions or []:
        try:
            if "click" in a: await (await tab.select(a["click"], timeout=5)).click()
            elif "click_text" in a: await (await tab.find(a["click_text"], best_match=True, timeout=5)).click()
            elif "scroll" in a:
                for _ in range(int(a["scroll"])): await tab.evaluate("window.scrollBy(0, 900)"); await tab.sleep(0.4)
            elif "wait" in a: await tab.sleep(min(int(a["wait"]), 15000) / 1000)
            await tab.sleep(0.8)
            done.append({"action": a, "ok": True})
        except Exception as e:
            done.append({"action": a, "ok": False, "error": str(e)[:300]})
    return done


async def _zendriver_cookies(browser) -> list:
    with contextlib.suppress(Exception):
        return [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path, "expires": c.expires, "httpOnly": c.http_only, "secure": c.secure}
                for c in await browser.cookies.get_all()]
    return []


async def _zendriver_goto(tab, url: str, timeout_s: float, settle_ms: int):
    await asyncio.wait_for(tab.get(url), timeout=timeout_s)
    await tab.evaluate("window.scrollBy(0, 400)")
    await tab.sleep(settle_ms / 1000)


async def zendriver_discover(job: dict) -> dict:
    browser, tab = await zendriver_session(job)
    try:
        sink = {"calls": [], "doc": {}}
        calls, doc = sink["calls"], sink["doc"]
        _zendriver_capture(tab, sink)
        await _zendriver_goto(tab, job["url"], job["timeout_s"], job["settle_ms"])
        actions = await _zendriver_actions(tab, job.get("actions"))
        await tab.sleep(0.5)
        shot = None
        if job.get("screenshot"):
            path = "/tmp/shot.png"
            await tab.save_screenshot(path, format="png")
            shot = scaled_png(open(path, "rb").read(), job.get("screenshot_scale", 1.0))
        text = clean_text(await tab.evaluate("document.body ? document.body.innerText : ''"))
        return {"ok": True, "final_url": tab.url, "status": doc.get("status", 0), "html": await tab.get_content(), "text": text[:20000], "json_calls": calls,
                "cookies": await _zendriver_cookies(browser), "screenshot_png_b64": shot, "actions": actions}
    finally:
        await browser.stop()


async def zendriver_fetch(job: dict) -> dict:
    from zendriver import cdp
    browser, tab = await zendriver_session(job)
    pages, sink = [], {"calls": [], "doc": {}}
    _zendriver_capture(tab, sink)
    try:
        for req in job["requests"]:
            try:
                for k, v in (req.get("cookies") or {}).items(): await tab.send(cdp.network.set_cookie(name=k, value=v, url=req["url"]))
                await tab.send(cdp.network.set_extra_http_headers(headers=cdp.network.Headers(req.get("headers") or {})))
                if is_navigation(req):
                    calls, doc = sink["calls"], sink["doc"] = [], {}
                    await _zendriver_goto(tab, req["url"], job["timeout_s"], job["settle_ms"])
                    headers = dict(doc.get("headers") or {}, **{"content-type": "text/html"})
                    pages.append(page_result(req, tab.url, doc.get("status", 0), headers, await tab.get_content(), calls, await _zendriver_cookies(browser)))
                else:
                    body = json.dumps(req["json_body"]) if req.get("json_body") is not None else req.get("data")
                    headers = dict(req.get("headers") or {})
                    if req.get("json_body") is not None: headers.setdefault("content-type", "application/json")
                    js = ("(async () => { const r = await fetch(%s, {method: %s, headers: %s, body: %s, credentials: 'include'});"
                          " return JSON.stringify({status: r.status, url: r.url, ct: r.headers.get('content-type') || '', text: await r.text()}); })()") % (
                        json.dumps(req["url"]), json.dumps(req.get("method", "GET")), json.dumps(headers), json.dumps(body if isinstance(body, str) or body is None else json.dumps(body)))
                    r = json.loads(await tab.evaluate(js, await_promise=True))
                    pages.append(page_result(req, r["url"], r["status"], {"content-type": r["ct"]}, r["text"], [], await _zendriver_cookies(browser)))
            except Exception as e:
                pages.append({"url": req["url"], "error": f"{type(e).__name__}: {str(e)[:500]}"})
        return {"ok": True, "pages": pages}
    finally:
        await browser.stop()


# ---- entry point ----

def run(job: dict) -> dict:
    job.setdefault("timeout_s", 30)
    job.setdefault("settle_ms", 2500)
    engine, command = job.get("engine", "rebrowser"), job.get("command")
    ALLOW_HOSTS.update(job.get("allow_hosts") or [])
    if command not in ("discover", "fetch"): return {"ok": False, "error": f"unknown command {command!r}"}
    if command == "discover" and not job.get("allow_private") and not public_url(job["url"]): return {"ok": False, "error": f"blocked: {job['url']} is not a public address"}
    if engine == "zendriver": return asyncio.run(zendriver_discover(job) if command == "discover" else zendriver_fetch(job))
    if engine == "rebrowser": return rebrowser_discover(job) if command == "discover" else rebrowser_fetch(job)
    return {"ok": False, "error": f"unknown engine {engine!r}"}


def main() -> None:
    started = time.monotonic()
    try:
        job = json.load(sys.stdin)
        out = run(job)
    except Exception as e:
        out = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:1000]}"}
    out["elapsed_s"] = round(time.monotonic() - started, 2)
    sys.stdout.write(json.dumps(out, default=str))


if __name__ == "__main__":
    main()
