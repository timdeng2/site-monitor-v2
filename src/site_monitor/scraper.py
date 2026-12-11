import asyncio
import json
import random
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict

from site_monitor import guardrails
from site_monitor.guardrails import BlockedURL, Resolver

DEFAULT_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
REDIRECTS = {301, 302, 303, 307, 308}


# what a parser asks the runtime to fetch; a plain URL string is also accepted (see as_request)
class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    method: str = "GET"
    headers: dict[str, str] = {}
    cookies: dict[str, str] = {}
    data: str | dict[str, Any] | None = None
    json_body: Any = None  # sent as JSON; parsers may also use the key "json"
    meta: dict[str, Any] = {}

    def identity(self) -> str: return f"{self.method.upper()} {self.url.split('#')[0]} {json.dumps([self.data, self.json_body], sort_keys=True, default=str)}"

    @property
    def sends_credentials(self) -> bool: return bool(self.cookies) or any(k.lower() in ("authorization", "cookie") for k in self.headers)


def as_request(x: Any, base_url: str | None = None) -> Request:
    if isinstance(x, str): x = {"url": x}
    if not isinstance(x, dict): raise ValueError(f"a request must be a URL string or an object, got {type(x).__name__}")
    x = dict(x)
    if "json" in x: x["json_body"] = x.pop("json")
    req = Request.model_validate(x)
    if base_url: req.url = urljoin(base_url, req.url)
    return req


@dataclass
class FetchResult:
    request: Request
    page: dict | None = None  # the page given to parse(); None on failure
    error_type: str | None = None
    error: str = ""

    @property
    def ok(self) -> bool: return self.page is not None


class TooLarge(Exception): pass
class FetchTimeout(TimeoutError): pass  # normalized errors from either backend
class FetchNetworkError(Exception): pass


@dataclass
class RawResponse:
    status: int
    headers: dict[str, str]  # lower-case names
    body: bytes
    encoding: str | None = None


def _charset(content_type: str) -> str | None:
    m = re.search(r"charset=([\w-]+)", content_type or "", re.I)
    return m.group(1) if m else None


# plain httpx; used for tests (MockTransport) and when scraping.tls_impersonate is "none"
class HttpxBackend:
    adds_user_agent = True

    def __init__(self, timeout: float, proxy: str = "", transport: httpx.AsyncBaseTransport | None = None):
        self.client = httpx.AsyncClient(transport=transport, timeout=timeout, follow_redirects=False, proxy=proxy or None)

    async def send(self, method: str, url: str, headers: dict, data: Any, json_body: Any, max_bytes: int) -> RawResponse:
        kw = {"json": json_body} if json_body is not None else {"data": data} if isinstance(data, dict) else {"content": data} if data is not None else {}
        try:
            async with self.client.stream(method, url, headers=headers, **kw) as resp:
                body = bytearray()
                if resp.status_code not in REDIRECTS:
                    async for chunk in resp.aiter_bytes():
                        body += chunk
                        if len(body) > max_bytes: raise TooLarge(f"response from {url} is larger than {max_bytes // (1024 * 1024)} MB")
                return RawResponse(resp.status_code, {k.lower(): v for k, v in resp.headers.items()}, bytes(body), resp.charset_encoding)
        except httpx.TimeoutException as e: raise FetchTimeout(f"{type(e).__name__}: {e}") from e
        except httpx.HTTPError as e: raise FetchNetworkError(f"{type(e).__name__}: {e}") from e

    async def close(self): await self.client.aclose()


# curl_cffi with a Chrome TLS/HTTP2 fingerprint; it also sends Chrome's own matching headers, so no user agent is added
class CurlBackend:
    adds_user_agent = False

    def __init__(self, timeout: float, proxy: str = "", impersonate: str = "chrome"):
        from curl_cffi.requests import AsyncSession
        self.session = AsyncSession(impersonate=impersonate, timeout=timeout, proxy=proxy or None)

    async def send(self, method: str, url: str, headers: dict, data: Any, json_body: Any, max_bytes: int) -> RawResponse:
        from curl_cffi.requests import exceptions as cx
        kw = {"json": json_body} if json_body is not None else {"data": data} if data is not None else {}
        try:
            async with self.session.stream(method, url, headers=headers, allow_redirects=False, **kw) as resp:
                body = bytearray()
                if resp.status_code not in REDIRECTS:
                    async for chunk in resp.aiter_content():
                        body += chunk
                        if len(body) > max_bytes: raise TooLarge(f"response from {url} is larger than {max_bytes // (1024 * 1024)} MB")
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return RawResponse(resp.status_code, hdrs, bytes(body), _charset(hdrs.get("content-type", "")))
        except cx.Timeout as e: raise FetchTimeout(f"{type(e).__name__}: {e}") from e
        except cx.RequestException as e: raise FetchNetworkError(f"{type(e).__name__}: {e}") from e

    async def close(self): await self.session.close()


class Fetcher:
    def __init__(self, settings, transport: httpx.AsyncBaseTransport | None = None, resolver: Resolver = guardrails.system_resolver, sleep=asyncio.sleep, user_agent: str = DEFAULT_UA,
                 rand=random.uniform):
        s = settings.scraping
        self.timeout, self.max_bytes, self.max_redirects = s.request_timeout_seconds, int(s.max_response_size_mb * 1024 * 1024), s.max_redirects
        self.delay, self.jitter, self.resolver, self.sleep, self.user_agent, self.rand = s.per_host_delay_seconds, s.delay_jitter, resolver, sleep, user_agent, rand
        self.sem = asyncio.Semaphore(s.max_concurrent_requests)
        use_curl = transport is None and s.tls_impersonate != "none"
        self.backend = CurlBackend(self.timeout, s.proxy, s.tls_impersonate) if use_curl else HttpxBackend(self.timeout, s.proxy, transport)
        self._next_ok: dict[str, float] = {}
        self._host_locks: dict[str, asyncio.Lock] = {}

    async def __aenter__(self): return self
    async def __aexit__(self, *exc): await self.backend.close()

    async def fetch_many(self, requests: list[Request]) -> list[FetchResult]: return list(await asyncio.gather(*(self.fetch(r) for r in requests)))

    # one request with redirects checked hop by hop, 429 backoff and limited retries for 5xx and timeouts
    async def fetch(self, req: Request) -> FetchResult:
        async with self.sem:
            rate_tries, error_tries = 0, 0
            while True:
                try: resp, final_url = await self._send(req)
                except BlockedURL as e: return FetchResult(req, error_type="access_denied", error=f"blocked by URL guard: {e}")
                except TooLarge as e: return FetchResult(req, error_type="http_error", error=str(e))
                except (FetchTimeout, FetchNetworkError, TooManyRedirects, httpx.HTTPError) as e:
                    if error_tries < 2 and not isinstance(e, TooManyRedirects): error_tries += 1; await self.sleep(2 ** error_tries); continue
                    return FetchResult(req, error_type=guardrails.classify_exception(e), error=str(e) if isinstance(e, (FetchTimeout, FetchNetworkError)) else f"{type(e).__name__}: {e}")
                if resp.status == 429 and rate_tries < 3:
                    rate_tries += 1
                    await self.sleep(_retry_after(resp.headers, 2 ** rate_tries))
                    continue
                if resp.status >= 500 and error_tries < 2: error_tries += 1; await self.sleep(2 ** error_tries); continue
                if err := guardrails.classify_status(resp.status, final_url, req.url, req.sends_credentials):
                    return FetchResult(req, error_type=err, error=f"HTTP {resp.status} from {final_url}")
                return FetchResult(req, page=_page(req, resp, final_url))

    async def _send(self, req: Request) -> tuple[RawResponse, str]:
        url, method, data, js = req.url, req.method.upper(), req.data, req.json_body
        for _ in range(self.max_redirects + 1):
            await guardrails.acheck_url(url, self.resolver)
            await self._wait_turn(url)
            headers = ({"User-Agent": self.user_agent} if self.backend.adds_user_agent else {}) | req.headers
            if req.cookies: headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in req.cookies.items())
            resp = await self.backend.send(method, url, headers, data, js, self.max_bytes)
            if resp.status in REDIRECTS and (loc := resp.headers.get("location")):
                url = urljoin(url, loc)
                if resp.status == 303 or (resp.status in (301, 302) and method == "POST"): method, data, js = "GET", None, None
                continue
            return resp, url
        raise TooManyRedirects(f"more than {self.max_redirects} redirects starting at {req.url}")

    # space requests to the same host about `delay` seconds apart, with random jitter so the rhythm isn't machine-regular
    async def _wait_turn(self, url: str) -> None:
        if self.delay <= 0: return
        host = urlsplit(url).hostname or ""
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            wait = self._next_ok.get(host, 0) - time.monotonic()
            if wait > 0: await self.sleep(wait)
            gap = self.delay * (self.rand(1 - self.jitter, 1 + self.jitter) if self.jitter else 1)
            self._next_ok[host] = time.monotonic() + gap


class TooManyRedirects(Exception): pass


def _retry_after(headers: dict, default: float) -> float:
    try: return min(float(headers.get("retry-after", default)), 60)
    except ValueError: return default


def _page(req: Request, resp: RawResponse, final_url: str) -> dict:
    text = resp.body.decode(resp.encoding or "utf-8", errors="replace")
    parsed = None
    if "json" in resp.headers.get("content-type", "").lower():
        try: parsed = json.loads(text)
        except ValueError: pass
    return {"url": req.url, "final_url": final_url, "status": resp.status, "headers": resp.headers, "text": text, "json": parsed,
            "meta": req.meta, "request": req.model_dump(mode="json"), "json_calls": []}
