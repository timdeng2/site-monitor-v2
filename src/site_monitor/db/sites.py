from urllib.parse import urlsplit, urlunsplit

from site_monitor.db.models import Site
from site_monitor.db.storage import NotFound, Storage, StorageError, new_id, now


# add https:// when missing, lowercase the host, keep path and query
def normalize_url(url: str) -> str:
    url = url.strip()
    if "://" not in url: url = "https://" + url
    p = urlsplit(url)
    if p.scheme not in ("http", "https"): raise StorageError(f"only http and https URLs are supported: {url!r}")
    if not p.hostname: raise StorageError(f"URL has no host: {url!r}")
    netloc = p.hostname + (f":{p.port}" if p.port else "")
    return urlunsplit((p.scheme, netloc, p.path or "/", p.query, ""))


# site identity: lowercase host with a leading www. removed; other subdomains stay separate
def site_host(url: str) -> str:
    host = urlsplit(normalize_url(url)).hostname
    return host.removeprefix("www.")


def list_sites(store: Storage) -> list[Site]: return store.read("sites", Site)


def get_site(store: Storage, site_id: str) -> Site:
    for s in list_sites(store):
        if s.site_id == site_id: return s
    raise NotFound(f"no site {site_id}")


def find_site(store: Storage, url: str) -> Site | None:
    host = site_host(url)
    return next((s for s in list_sites(store) if s.host == host), None)


def get_or_create_site(store: Storage, url: str) -> Site:
    host = site_host(url)
    with store.transaction("sites", Site) as sites:
        if existing := next((s for s in sites if s.host == host), None): return existing
        site = Site(site_id=new_id("site"), host=host, canonical_url=f"https://{host}/", created_at=now())
        sites.append(site)
    return site


def set_site_status(store: Storage, site_id: str, status: str, last_error: str = "") -> Site:
    with store.transaction("sites", Site) as sites:
        site = next((s for s in sites if s.site_id == site_id), None)
        if site is None: raise NotFound(f"no site {site_id}")
        site.status, site.last_error = status, last_error
    return site


# called after deleting a monitor, parser or document; a site goes once nothing refers to it
def delete_site_if_unused(store: Storage, site_id: str) -> bool:
    from site_monitor.db import documents, monitors, parsers  # avoid import cycle
    with store.lock():
        if any(m.site_id == site_id for m in monitors.list_monitors(store)): return False
        if any(p.site_id == site_id for p in parsers.list_parsers(store)): return False
        if any(d.site_id == site_id for d in documents.list_documents(store)): return False
        with store.transaction("sites", Site) as sites: sites[:] = [s for s in sites if s.site_id != site_id]
    return True
