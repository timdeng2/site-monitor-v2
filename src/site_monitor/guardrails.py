import asyncio
import ipaddress
import re
import socket
from collections.abc import Callable
from datetime import timedelta
from urllib.parse import urlsplit

import httpx

from site_monitor.db.storage import now, parse_ts

ErrorType = str
REPAIRABLE = {"layout_changed", "parse_error", "validation_error"}
# page text that means a bot wall or block page (from v2's discovery work)
BLOCK_MARKERS = ("access denied", "are you a human", "attention required", "request blocked", "verify you are a human", "unusual traffic", "pardon our interruption", "captcha")
LOGIN_PATH = re.compile(r"/(log-?in|sign-?in|auth|session)(/|$|\?)", re.I)
Resolver = Callable[[str], list[str]]


class BlockedURL(ValueError): pass


def system_resolver(host: str) -> list[str]: return sorted({ai[4][0] for ai in socket.getaddrinfo(host, None)})


def _blocked_ip(ip: str) -> bool:
    addr = ipaddress.ip_address(ip.split("%")[0])
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped: addr = addr.ipv4_mapped
    return addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_reserved or addr.is_unspecified or not addr.is_global


# http(s) only, and every address the host resolves to must be public (no loopback, private, link-local or metadata addresses)
def check_url(url: str, resolver: Resolver = system_resolver) -> None:
    p = urlsplit(url)
    if p.scheme not in ("http", "https"): raise BlockedURL(f"only http and https are allowed: {url}")
    if not p.hostname: raise BlockedURL(f"URL has no host: {url}")
    try: ips = [p.hostname] if _is_ip(p.hostname) else resolver(p.hostname)
    except OSError as e: raise httpx.ConnectError(f"could not resolve {p.hostname}: {e}") from e
    if not ips: raise httpx.ConnectError(f"could not resolve {p.hostname}")
    if bad := [ip for ip in ips if _blocked_ip(ip)]: raise BlockedURL(f"{p.hostname} resolves to a non-public address ({bad[0]})")


async def acheck_url(url: str, resolver: Resolver = system_resolver) -> None: await asyncio.to_thread(check_url, url, resolver)


def _is_ip(host: str) -> bool:
    try: ipaddress.ip_address(host.strip("[]")); return True
    except ValueError: return False


def looks_blocked(text: str) -> bool:
    low = text.lower()
    return any(m in low for m in BLOCK_MARKERS)


# HTTP status (after retries) → error type; sent_credentials means the request carried cookies or an Authorization header
def classify_status(status: int, final_url: str = "", requested_url: str = "", sent_credentials: bool = False) -> ErrorType | None:
    if status == 401: return "auth_expired"
    if status == 403: return "auth_expired" if sent_credentials else "access_denied"
    if status == 429: return "rate_limited"
    if status >= 400: return "http_error"
    if sent_credentials and LOGIN_PATH.search(urlsplit(final_url).path) and not LOGIN_PATH.search(urlsplit(requested_url).path): return "auth_expired"
    return None


def classify_exception(exc: BaseException) -> ErrorType:
    if isinstance(exc, (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError)): return "timeout"
    return "network"


# repair only for failures a new parser version could fix, and at most `per_day` attempts per monitor in 24 hours
def repair_allowed(error_type: str | None, attempts: list[str], per_day: int, at: str | None = None) -> bool:
    if error_type not in REPAIRABLE: return False
    since = parse_ts(at or now()) - timedelta(days=1)
    return sum(parse_ts(a) > since for a in attempts) < per_day
