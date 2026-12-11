import asyncio
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from site_monitor.agents.factory import ROOT, load_settings
from site_monitor.sandbox import LocalParseRunner, Sandbox, SandboxError, SandboxTimeout, find_runtime

sys.path.insert(0, str(ROOT / "sandbox"))
import harness  # noqa: E402

GOOD = '''
def start_urls(params): return ["https://a.io/jobs?loc=" + params.get("loc", "any"), {"url": "https://a.io/api", "method": "POST", "json": {"page": 1}}]
def parse(page, params):
    print("debug output must not break the JSON on stdout")
    if page["url"].endswith("/bad"): raise ValueError("unexpected layout")
    return {"items": [{"title": t} for t in page["text"].split(",")], "follow": ["https://a.io/next"]}
'''


def job(code=GOOD, mode="parse", params=None, pages=None): return {"code": code, "mode": mode, "params": params or {}, "pages": pages or []}


# ---- harness (offline, in-process) ----

def test_start_returns_requests_with_params():
    out = harness.run_job(job(mode="start", params={"loc": "SF"}))
    assert out == {"ok": True, "requests": ["https://a.io/jobs?loc=SF", {"url": "https://a.io/api", "method": "POST", "json": {"page": 1}}]}


def test_parse_returns_items_and_follow_per_page():
    out = harness.run_job(job(pages=[{"url": "https://a.io/1", "text": "A,B"}, {"url": "https://a.io/2", "text": "C"}]))
    assert out["ok"] and [r["items"] for r in out["results"]] == [[{"title": "A"}, {"title": "B"}], [{"title": "C"}]] and out["results"][0]["follow"] == ["https://a.io/next"]


def test_one_bad_page_does_not_stop_the_others():
    out = harness.run_job(job(pages=[{"url": "https://a.io/bad", "text": ""}, {"url": "https://a.io/ok", "text": "A"}]))
    assert "unexpected layout" in out["results"][0]["error"] and out["results"][1]["items"] == [{"title": "A"}]


@pytest.mark.parametrize("code,error", [("def parse(page, params): return {}", "must define start_urls"), ("def start_urls(p):\n  return [", "could not load"),
                                        ("raise RuntimeError('boom')", "boom")])
def test_broken_code_is_reported(code, error):
    out = harness.run_job(job(code=code))
    assert not out["ok"] and error in out["error"]


@pytest.mark.parametrize("ret,error", [("[]", "must return a dict"), ("{'items': 'x', 'follow': []}", "must be lists"), ("{'items': [], 'follow': [42]}", "URL string")])
def test_bad_parse_output_is_reported_per_page(ret, error):
    code = f"def start_urls(p): return []\ndef parse(page, params): return {ret}"
    assert error in harness.run_job(job(code=code, pages=[{"url": "u"}]))["results"][0]["error"]


def test_bad_start_request_is_reported():
    out = harness.run_job(job(code="def start_urls(p): return [{'href': 'x'}]\ndef parse(pg, p): return {}", mode="start"))
    assert not out["ok"] and "start_urls" in out["error"]


def test_local_runner_keeps_stdout_clean():
    out = asyncio.run(LocalParseRunner().parse_job(GOOD, "parse", {}, [{"url": "https://a.io/1", "text": "A"}]))
    assert out["results"][0]["items"] == [{"title": "A"}]


def test_image_hash_is_stable():
    assert Sandbox.image_hash("parse") == Sandbox.image_hash("parse") != Sandbox.image_hash("browser")


# ---- containers (pytest -m container; needs podman or docker) ----

needs_runtime = pytest.mark.skipif(find_runtime() is None, reason="no podman or docker")


def sandbox(**cfg) -> Sandbox:
    s = load_settings()
    return Sandbox(s.model_copy(update={"sandbox": s.sandbox.model_copy(update=cfg)}))


@pytest.mark.container
@needs_runtime
def test_container_runs_parser():
    out = asyncio.run(sandbox().parse_job(GOOD, "parse", {}, [{"url": "https://a.io/1", "text": "A,B"}]))
    assert out["results"][0]["items"] == [{"title": "A"}, {"title": "B"}]


@pytest.mark.container
@needs_runtime
def test_container_has_no_network():
    code = "import urllib.request\ndef start_urls(p): return []\ndef parse(page, params):\n    urllib.request.urlopen('http://1.1.1.1', timeout=3)\n    return {}"
    out = asyncio.run(sandbox().parse_job(code, "parse", {}, [{"url": "u"}]))
    assert "unreachable" in out["results"][0]["error"].lower() or "urlopen error" in out["results"][0]["error"]


@pytest.mark.container
@needs_runtime
def test_container_filesystem_is_read_only_except_tmp():
    code = ("def start_urls(p):\n    open('/tmp/ok.txt', 'w').write('x')\n    try: open('/app/evil.py', 'w')\n    except OSError as e: return ['ro:' + type(e).__name__]\n    return ['writable']\n"
            "def parse(pg, p): return {}")
    assert asyncio.run(sandbox().parse_job(code, "start", {}))["requests"][0].startswith("ro:")


@pytest.mark.container
@needs_runtime
def test_container_memory_limit():
    code = "def start_urls(p):\n    x = bytearray(400 * 1024 * 1024)\n    return []\ndef parse(pg, p): return {}"
    with pytest.raises(SandboxError): asyncio.run(sandbox(memory_mb=128).parse_job(code, "start", {}))


@pytest.mark.container
@needs_runtime
def test_container_timeout():
    code = "def start_urls(p):\n    while True: pass\ndef parse(pg, p): return {}"
    with pytest.raises(SandboxTimeout): asyncio.run(sandbox(timeout_seconds=3).parse_job(code, "start", {}))


# ---- browser container: a local test site with a JSON API and a "Load more" button ----

PAGE = b"""<html><body><h1>Open roles</h1><ul id="jobs"></ul><button id="more">Load more</button>
<script>
const add = d => d.jobs.forEach(j => { const li = document.createElement('li'); li.textContent = j.title; document.getElementById('jobs').appendChild(li); });
fetch('/api/jobs?page=1').then(r => r.json()).then(add);
document.getElementById('more').onclick = () => fetch('/api/jobs?page=2', {method: 'POST', headers: {'content-type': 'application/json', 'x-test': 'yes'}, body: '{"page":2}'}).then(r => r.json()).then(add);
</script></body></html>"""


HITS: list[str] = []


class Site(BaseHTTPRequestHandler):
    def _send(self, body: bytes, ctype: str):
        self.send_response(200); self.send_header("content-type", ctype); self.send_header("access-control-allow-origin", "*"); self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        HITS.append(self.path)
        if self.path.startswith("/guard?target="): return self._send(f"<script>fetch('{self.path.split('=', 1)[1]}')</script><p>hi</p>".encode(), "text/html")
        if self.path.startswith("/api/jobs"): self._send(json.dumps({"total": 4, "jobs": [{"id": 1, "title": "Engineer", "team": "Core"}, {"id": 2, "title": "Designer", "team": "UX"}]}).encode(), "application/json")
        else: self._send(PAGE, "text/html")

    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length", 0)))
        self._send(json.dumps({"total": 4, "jobs": [{"id": 3, "title": "Analyst", "team": "Data"}, {"id": 4, "title": "Writer", "team": "Docs"}]}).encode(), "application/json")

    def log_message(self, *a): pass


@pytest.fixture(scope="module")
def site_url():
    server = ThreadingHTTPServer(("0.0.0.0", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host = "host.containers.internal" if find_runtime() == "podman" else "host.docker.internal"
    yield f"http://{host}:{server.server_address[1]}/"
    server.shutdown()


@pytest.mark.container
@needs_runtime
@pytest.mark.parametrize("engine", ["rebrowser", "zendriver"])
def test_browser_discover_captures_api_calls_and_actions(site_url, engine):
    out = asyncio.run(sandbox().discover(site_url, "site_00000test", actions=[{"click_text": "Load more"}], screenshot=True, engine=engine, allow_private=True))
    assert out["ok"], out.get("error")
    urls = {(c["method"], c["url"].split(":", 2)[-1].split("/", 1)[-1]) for c in out["json_calls"]}
    assert ("GET", "api/jobs?page=1") in urls and ("POST", "api/jobs?page=2") in urls, urls
    post = next(c for c in out["json_calls"] if c["method"] == "POST")
    assert post["request_body"] == '{"page":2}' and post["body"]["jobs"][0]["title"] == "Analyst"
    assert "Analyst" in out["text"] and out["screenshot_png_b64"] and out["actions"][0]["ok"]


@pytest.mark.container
@needs_runtime
@pytest.mark.parametrize("engine", ["rebrowser", "zendriver"])
def test_browser_screenshot_is_scaled(site_url, engine):
    from site_monitor.usage import png_size
    full = asyncio.run(sandbox().discover(site_url, "site_00000test", screenshot=True, engine=engine, allow_private=True))
    half = asyncio.run(sandbox().discover(site_url, "site_00000test", screenshot=True, screenshot_scale=0.5, engine=engine, allow_private=True))
    (w, h), (w2, h2) = png_size(full["screenshot_png_b64"]), png_size(half["screenshot_png_b64"])
    assert abs(w2 - w / 2) <= 1 and abs(h2 - h / 2) <= 1 and len(half["screenshot_png_b64"]) < len(full["screenshot_png_b64"])


@pytest.mark.container
@needs_runtime
@pytest.mark.parametrize("engine", ["rebrowser", "zendriver"])
def test_browser_fetch_renders_pages(site_url, engine):
    pages = asyncio.run(sandbox().browser_fetch([{"url": site_url, "meta": {"k": 1}}, {"url": site_url + "api/x", "method": "POST", "json_body": {"page": 2}}], "site_00000test",
                                                engine=engine, allow_private=True))
    assert "Engineer" in pages[0]["text"] and pages[0]["meta"] == {"k": 1} and pages[0]["json_calls"]
    assert pages[1]["json"]["jobs"][0]["title"] == "Analyst"


@pytest.mark.container
@needs_runtime
@pytest.mark.parametrize("engine", ["rebrowser", "zendriver"])
def test_browser_blocks_private_addresses(site_url, engine):
    out = asyncio.run(sandbox().discover(site_url, "site_00000test", engine=engine))
    assert not out["ok"] and "not a public address" in out["error"]


# the page comes from an allowed host and calls the same server by its IP address, which the in-browser guard must block
def _host_ip() -> str:
    alias = "host.containers.internal" if find_runtime() == "podman" else "host.docker.internal"
    extra = [] if find_runtime() == "podman" else ["--add-host", "host.docker.internal:host-gateway"]
    out = subprocess.run([find_runtime(), "run", "--rm", *extra, "--entrypoint", "getent", load_settings().sandbox.browser_image, "hosts", alias], capture_output=True, text=True)
    return out.stdout.split()[0]


@pytest.mark.container
@needs_runtime
@pytest.mark.parametrize("engine", ["rebrowser", "zendriver"])
@pytest.mark.parametrize("guard", [True, False], ids=["guard_on", "guard_off_control"])
def test_browser_guard_blocks_calls_the_page_makes(site_url, engine, guard):
    HITS.clear()
    alias, port = site_url.split("//")[1].split("/")[0].split(":")
    target = f"http://{_host_ip()}:{port}/api/jobs?from=page"
    out = asyncio.run(sandbox().discover(f"{site_url}guard?target={target}", "site_00000test", engine=engine, allow_private=not guard, allow_hosts=[alias]))
    assert out["ok"], out.get("error")
    reached = any(h.startswith("/api/jobs?from=page") for h in HITS)
    assert reached is (not guard)  # control: with the guard off the same call does reach the server
