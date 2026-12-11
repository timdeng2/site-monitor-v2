import html as htmllib
import json
import re
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

from site_monitor import guardrails
from site_monitor.db.storage import Storage, atomic_write_json, now, parse_ts, read_json

# ---- shape-preserving truncation (v2 coding_agent._truncate_sample, plus a cap on long strings) ----

def shape_sample(obj: Any, max_list: int = 3, max_str: int = 200) -> Any:
    if isinstance(obj, list): return [shape_sample(x, max_list, max_str) for x in obj[:max_list]] + ([f"… {len(obj) - max_list} more"] if len(obj) > max_list else [])
    if isinstance(obj, dict): return {k: shape_sample(v, max_list, max_str) for k, v in obj.items()}
    if isinstance(obj, str) and len(obj) > max_str: return obj[:max_str] + f"… ({len(obj)} chars)"
    return obj


def clip_json(obj: Any, limit: int) -> str:
    text = json.dumps(obj, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + f" …(truncated, {len(text)} chars)"


# ---- ranking captured JSON (v2 main.py: find_largest_array, pick_best_api_call, _query_overlap) ----

# largest list of record-like objects anywhere in obj: (score, list, json path). Lists of strings and thin
# {label, value} option lists score 0 (v2: a 127-item city filter outranked the real 10 job postings).
def find_largest_array(obj: Any, path: str = "$") -> tuple[int, list | None, str]:
    best: tuple[int, list | None, str] = (0, None, path)
    if isinstance(obj, list):
        dicts = bool(obj) and all(isinstance(i, dict) for i in obj)
        avg_keys = sum(len(i) for i in obj) / len(obj) if dicts else 0
        if dicts and avg_keys > 2 and len(obj) > best[0]: best = (len(obj), obj, path)
        for i, item in enumerate(obj[:5]):
            if (cand := find_largest_array(item, f"{path}[{i}]"))[0] > best[0]: best = cand
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if (cand := find_largest_array(v, f"{path}.{k}"))[0] > best[0]: best = cand
    return best


def base_domain(host: str) -> str:
    parts = (host or "").lower().removeprefix("www.").split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and len(parts[-2]) <= 3: return ".".join(parts[-3:])  # acme.co.uk
    return ".".join(parts[-2:])


def query_overlap(url_a: str, url_b: str) -> int:
    qa, qb = parse_qs(urlsplit(url_a).query), parse_qs(urlsplit(url_b).query)
    return sum(1 for k, v in qa.items() if qb.get(k) == v)


PAGINATION_KEYS = re.compile(r"^(total|totalcount|total_count|count|totalresults|total_results|nbhits|hits|numfound|num_found|totalpages|total_pages|pagecount|"
                             r"page_count|next|nextpage|next_page|nextcursor|next_cursor|cursor|has_more|hasmore|hasnextpage|offset|limit|page|pagesize|page_size|per_page)$", re.I)


def pagination_hints(obj: Any, depth: int = 0) -> dict:
    found = {}
    if isinstance(obj, dict) and depth < 4:
        for k, v in obj.items():
            if PAGINATION_KEYS.match(k) and (v is None or isinstance(v, (int, str, bool))): found[k] = v
            elif isinstance(v, dict): found.update(pagination_hints(v, depth + 1))
    return found


# telemetry, ads, consent and feature-flag services: never the data a user asks for
NOISE_HOSTS = ("google-analytics.", "googletagmanager.", "doubleclick.", "googlesyndication.", "googleadservices.", "segment.io", "segment.com", "sentry.io", "hotjar.",
               "datadoghq.", "browser-intake", "newrelic.", "nr-data.net", "facebook.", "fbcdn.", "optimizely.", "launchdarkly.", "amplitude.", "mixpanel.", "clarity.ms",
               "intercom.io", "onetrust.", "cookielaw.org", "cookiebot.", "adsrvr.", "criteo.", "quantserve.", "scorecardresearch.", "branch.io", "braze.", "fullstory.")
STOP_WORDS = {"the", "and", "for", "from", "with", "this", "that", "when", "what", "all", "any", "new", "track", "tracking", "monitor", "watch", "tell", "find", "fetch", "get", "show",
              "list", "page", "site", "website", "changes", "change", "every", "daily", "weekly", "hourly", "user", "users", "their", "about", "into", "item", "items", "top", "https", "http",
              "www", "com", "org", "net", "html"}


def is_noise(url: str) -> bool: return any(n in (urlsplit(url).hostname or "").lower() for n in NOISE_HOSTS)


def _word(w: str) -> str: return w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w  # ratings -> rating


# words of the user's request that could name a field, e.g. "blitz and bullet ratings" -> {blitz, bullet, rating}
def request_words(*texts: str) -> frozenset[str]:
    return frozenset(_word(w) for t in texts for w in re.findall(r"[a-z][a-z0-9]{2,}", re.sub(r"https?://\S+", " ", t or "").lower()) if w not in STOP_WORDS)


# words in a JSON body's keys (camelCase and snake_case split), e.g. chess_blitz.last.rating -> {chess, blitz, last, rating}
def key_words(obj: Any, depth: int = 0, out: set | None = None) -> set[str]:
    out = set() if out is None else out
    if depth > 6 or len(out) > 500: return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.update(_word(w) for w in re.findall(r"[a-z][a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", str(k)).lower()))
            key_words(v, depth + 1, out)
    elif isinstance(obj, list):
        for v in obj[:3]: key_words(v, depth + 1, out)
    return out


# drop noise hosts; rank same-site first, then relevance to the request (key words shared with it), then record count, then
# query parameters shared with the page URL. A source with no record list is kept when it is relevant (e.g. a stats object).
def rank_candidates(candidates: list[dict], page_url: str, words: frozenset[str] = frozenset()) -> list[dict]:
    site = base_domain(urlsplit(page_url).hostname or "")
    ranked = []
    for c in candidates:
        if c["source"] == "api" and is_noise(c["url"]): continue
        score, arr, path = find_largest_array(c["body"])
        rel = len(words & key_words(c["body"])) if words else 0
        if not score and not rel: continue
        same = base_domain(urlsplit(c["url"]).hostname or "") == site if c["source"] == "api" else True
        ranked.append({**c, "same_site": same, "array_path": path, "item_count": len(arr or []), "records": arr or [], "relevance": rel,
                       "_rank": (same, rel, score, query_overlap(page_url, c["url"]))})
    return sorted(ranked, key=lambda c: c["_rank"], reverse=True)


# ---- data embedded in the HTML ----

SCRIPT_RE = r"<script[^>]*{attr}[^>]*>(.*?)</script>"
STATE_RE = re.compile(r"window\.(__INITIAL_STATE__|__PRELOADED_STATE__|__APOLLO_STATE__|__STATE__|__DATA__)\s*=\s*(\{.*?\})\s*;?\s*</script>", re.S)
FEED_RE = re.compile(r"<link[^>]+type=[\"']application/(rss|atom)\+xml[\"'][^>]*>", re.I)


def _loads(text: str) -> Any:
    try: return json.loads(htmllib.unescape(text.strip()) if text.strip().startswith("&") else text.strip())
    except ValueError: return None


def embedded_data(html: str, page_url: str) -> dict:
    out: dict[str, Any] = {"candidates": [], "json_ld": [], "feeds": []}
    if m := re.search(SCRIPT_RE.format(attr=r'id=["\']__NEXT_DATA__["\']'), html, re.S | re.I):
        if (data := _loads(m.group(1))) is not None: out["candidates"].append({"source": "embedded", "kind": "__NEXT_DATA__", "url": page_url, "body": data})
    for m in STATE_RE.finditer(html):
        if (data := _loads(m.group(2))) is not None: out["candidates"].append({"source": "embedded", "kind": f"window.{m.group(1)}", "url": page_url, "body": data})
    for m in re.finditer(SCRIPT_RE.format(attr=r'type=["\']application/ld\+json["\']'), html, re.S | re.I):
        if (data := _loads(m.group(1))) is not None:
            out["json_ld"].append(data)
            out["candidates"].append({"source": "embedded", "kind": "json-ld", "url": page_url, "body": data})
    for m in FEED_RE.finditer(html):
        if href := re.search(r'href=["\']([^"\']+)["\']', m.group(0)): out["feeds"].append({"type": m.group(1).lower(), "url": urljoin(page_url, htmllib.unescape(href.group(1)))})
    return out


# ---- block cooldown: after a block page, stay away from that host for a while (v2 Tesla lesson) ----

def _cooldowns(store: Storage) -> dict: return read_json(store.path("cooldowns.json")) or {}


def cooldown_until(store: Storage, url: str) -> str | None:
    until = _cooldowns(store).get(urlsplit(url).hostname or "")
    return until if until and parse_ts(until) > parse_ts(now()) else None


def mark_blocked(store: Storage, url: str, minutes: float) -> str:
    until = (parse_ts(now()) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with store.lock():
        data = {h: t for h, t in _cooldowns(store).items() if parse_ts(t) > parse_ts(now())}
        data[urlsplit(url).hostname or ""] = until
        atomic_write_json(store.path("cooldowns.json"), data)
    return until


# ---- inspect a page ----

# the browser's findings for the model. Bulky parts (each source's sample and replay details, the page text) are returned whole
# here; the parser agent hands them over in pieces.
def summarize(discovered: dict, page_url: str, top: int = 3, sample_chars: int = 12000, words: frozenset[str] = frozenset()) -> dict:
    html = discovered.get("html") or ""
    emb = embedded_data(html, discovered.get("final_url") or page_url)
    api = [{"source": "api", "kind": "xhr/fetch", **c} for c in discovered.get("json_calls") or [] if isinstance(c.get("body"), (dict, list))]
    ranked = rank_candidates(api + emb["candidates"], discovered.get("final_url") or page_url, words)
    best = []
    for c in ranked[:top]:
        fields = sorted({k for r in c["records"][:20] for k in r}) if c["records"] else sorted(c["body"])[:40] if isinstance(c["body"], dict) else []
        entry = {"source": c["kind"], "same_site": c["same_site"], "url": c["url"], "array_path": c["array_path"], "item_count": c["item_count"], "relevance": c["relevance"],
                 "record_fields": fields, "pagination_hints": pagination_hints(c["body"]),
                 "sample": clip_json(shape_sample(c["body"]), sample_chars)}
        if c["source"] == "api": entry.update(method=c.get("method"), status=c.get("status"), request_headers=c.get("request_headers") or {}, request_body=(c.get("request_body") or "")[:2000] or None)
        best.append(entry)
    other_hosts = sorted({urlsplit(c["url"]).hostname for c in discovered.get("json_calls") or [] if not is_noise(c["url"])} - {urlsplit(c["url"]).hostname for c in ranked[:top]})
    text = discovered.get("text") or ""
    return {"final_url": discovered.get("final_url"), "status": discovered.get("status"), "blocked": guardrails.looks_blocked(text[:5000]) or discovered.get("status") in (401, 403),
            "candidates": best, "json_calls_total": len(discovered.get("json_calls") or []), "other_json_hosts": other_hosts[:15], "json_ld_types": _ld_types(emb["json_ld"]),
            "feeds": emb["feeds"], "cookies": sorted({c.get("name") for c in discovered.get("cookies") or []}), "actions": discovered.get("actions") or [], "html_chars": len(html),
            "noise_calls_dropped": sum(1 for c in discovered.get("json_calls") or [] if is_noise(c["url"])), "text": text, "screenshot_png_b64": discovered.get("screenshot_png_b64")}


def _ld_types(items: list) -> list[str]:
    types = []
    for it in items:
        for x in (it if isinstance(it, list) else it.get("@graph", [it]) if isinstance(it, dict) else []):
            if isinstance(x, dict) and (t := x.get("@type")): types.append(t if isinstance(t, str) else ",".join(map(str, t)))
    return types[:20]


# keep_html adds the rendered HTML under "html" (callers cache it for find_in_page; it is never shown to the model whole)
async def inspect(settings, store: Storage, url: str, site_id: str, sandbox, actions: list[dict] | None = None, engine: str | None = None, screenshot: bool = False,
                  keep_html: bool = False, screenshot_scale: float | None = None, words: frozenset[str] = frozenset()) -> dict:
    if until := cooldown_until(store, url): return {"error": f"{urlsplit(url).hostname} returned a block page recently; not contacting it again until {until} (block cooldown)"}
    await guardrails.acheck_url(url)
    scale = settings.sandbox.screenshot_scale if screenshot_scale is None else min(1.0, max(0.3, float(screenshot_scale)))
    discovered = await sandbox.discover(url, site_id, actions=actions, screenshot=screenshot, engine=engine, screenshot_scale=scale)
    if not discovered.get("ok"): return {"error": discovered.get("error", "browser failed")}
    result = summarize(discovered, url, words=words)
    if keep_html: result["html"] = discovered.get("html") or ""
    if result["blocked"]: result["cooldown_until"] = mark_blocked(store, url, settings.scraping.block_cooldown_minutes)
    return result


# ---- find_in_page: selectors around visible text, for writing HTML parsers ----

SKIP_TAGS = {"script", "style", "noscript", "template", "head"}


def _css_part(el, nth: bool = True) -> str:
    part = el.tag
    if el.get("id"): return f"{part}#{el.get('id')}"
    classes = [c for c in (el.get("class") or "").split() if re.match(r"^[A-Za-z_][\w-]*$", c)][:2]
    if classes: part += "".join(f".{c}" for c in classes)
    parent = el.getparent()
    if parent is not None:
        same = [s for s in parent if getattr(s, "tag", None) == el.tag and (s.get("class") or "") == (el.get("class") or "")]
        if nth and len(same) > 1: part += f":nth-of-type({[s for s in parent if getattr(s, 'tag', None) == el.tag].index(el) + 1})"
    return part


# nth_self=False leaves the index off the last step, so the selector matches every sibling item
def css_path(el, stop=None, max_depth: int = 6, nth_self: bool = True) -> str:
    parts, node = [], el
    while node is not None and node is not stop and len(parts) < max_depth and isinstance(node.tag, str) and node.tag not in ("html", "body"):
        parts.append(_css_part(node, nth_self or node is not el))
        if node.get("id"): break
        node = node.getparent()
    return " > ".join(reversed(parts))


def _sig(el) -> tuple: return (el.tag, el.get("class") or "")


# nearest ancestor that repeats (3+ siblings with the same tag and class): the likely item container in a list
def repeating_container(el):
    node = el
    while (parent := node.getparent()) is not None and node.tag not in ("html", "body"):
        same = [s for s in parent if isinstance(s.tag, str) and _sig(s) == _sig(node)]
        if len(same) >= 3: return node, len(same)
        node = parent
    return None, 0


def find_in_html(html: str, text: str, max_results: int = 5) -> list[dict]:
    from lxml import etree, html as lh
    try: root = lh.fromstring(html)
    except (etree.ParserError, ValueError): return []
    tree, needle = root.getroottree(), " ".join(text.split()).casefold()
    if not needle: return []

    def has(el) -> bool:
        if not isinstance(el.tag, str) or el.tag in SKIP_TAGS: return False
        own = " ".join(el.text_content().split()).casefold()
        return needle in own or any(needle in (el.get(a) or "").casefold() for a in ("title", "alt", "aria-label", "content", "value"))

    hits = [el for el in root.iter() if has(el) and not any(has(c) for c in el)]
    out = []
    for el in hits[:max_results]:
        container, count = repeating_container(el)
        snippet = lh.tostring(el, encoding="unicode", with_tail=False)
        entry = {"css": css_path(el), "xpath": tree.getpath(el), "tag": el.tag, "attributes": dict(el.attrib), "html": snippet[:400]}
        if container is not None:
            entry["item_container"] = {"css": css_path(container, nth_self=False), "count": count, "child_css": css_path(el, stop=container) if el is not container else ":scope",
                                       "html": lh.tostring(container, encoding="unicode", with_tail=False)[:1200]}
        out.append(entry)
    return out
