import shutil
from pathlib import Path

from site_monitor.db import monitors, sites
from site_monitor.db.models import OutputSchema, ParserMeta, ParserParam, ParserVersion
from site_monitor.db.storage import InUse, NotFound, Storage, StorageError, atomic_write_text, is_valid_id, new_id, now

# layout: parsers/<parser_id>/meta.json, parsers/<parser_id>/v<N>/parser.py, parsers/<parser_id>/v<N>/fixtures/<name>


def parser_dir(store: Storage, parser_id: str) -> Path:
    if not is_valid_id(parser_id, "prs"): raise StorageError(f"not a parser id: {parser_id!r}")
    return store.path("parsers", parser_id)


def get_parser(store: Storage, parser_id: str) -> ParserMeta:
    meta = store.read_file(parser_dir(store, parser_id) / "meta.json", ParserMeta)
    if meta is None: raise NotFound(f"no parser {parser_id}")
    return meta


def save_parser(store: Storage, meta: ParserMeta) -> None: store.write_file(parser_dir(store, meta.parser_id) / "meta.json", meta)


def list_parsers(store: Storage, site_id: str | None = None) -> list[ParserMeta]:
    root = store.path("parsers")
    metas = [get_parser(store, d.name) for d in sorted(root.iterdir()) if is_valid_id(d.name, "prs") and (d / "meta.json").exists()] if root.exists() else []
    return [m for m in metas if site_id is None or m.site_id == site_id]


# fixed entry point written beside every parser (not agent-written); runs it by hand through the normal runtime
RUN_PY = '''#!/usr/bin/env python3
# Run parser {parser_id} by hand, inside the project venv:
#     python data/parsers/{parser_id}/run.py [--<param> VALUE ...] [--version N] [--max-pages N] [--json]
import sys

from site_monitor.runner import cli

sys.exit(cli("{parser_id}", sys.argv[1:]))
'''


# no version yet; the parser becomes runnable once add_version promotes a tested one. options: fetch_mode, browser_engine, warmup
def create_parser(store: Storage, url: str, title: str, objective: str, output_schema: OutputSchema, allowed_domains: list[str] | None = None, params: list[ParserParam] = [],
                  usage: str = "", **options) -> ParserMeta:
    url = sites.normalize_url(url)
    with store.lock():
        site = sites.get_or_create_site(store, url)
        meta = ParserMeta(parser_id=new_id("prs"), site_id=site.site_id, title=title, objective=objective, url=url, allowed_domains=allowed_domains or [site.host],
                          output_schema=output_schema, params=list(params), usage=usage, created_at=now(), **options)
        save_parser(store, meta)
        atomic_write_text(parser_dir(store, meta.parser_id) / "run.py", RUN_PY.format(parser_id=meta.parser_id))
    return meta


# save an accepted (tested) version as v<N+1> and make it current; fixtures map file name -> text
def add_version(store: Storage, parser_id: str, source: str, author: str, summary: str = "", fixtures: dict[str, str] = {}) -> ParserMeta:
    with store.lock():
        meta = get_parser(store, parser_id)
        n = max((v.version for v in meta.versions), default=0) + 1
        vdir = parser_dir(store, parser_id) / f"v{n}"
        atomic_write_text(vdir / "parser.py", source)
        for name, text in fixtures.items():
            if Path(name).name != name: raise StorageError(f"fixture name must be a plain file name: {name!r}")
            atomic_write_text(vdir / "fixtures" / name, text)
        meta.versions = [*meta.versions, ParserVersion(version=n, created_at=now(), author=author, summary=summary, output_schema=meta.output_schema, params=meta.params)]
        meta.current_version = n
        save_parser(store, meta)
    return meta


def set_current_version(store: Storage, parser_id: str, version: int) -> ParserMeta:
    with store.lock():
        meta = get_parser(store, parser_id)
        meta.current_version = version  # validator rejects unknown versions
        v = next(x for x in meta.versions if x.version == version)
        if v.output_schema: meta.output_schema = v.output_schema  # the schema and params belong to the version being restored
        if v.params is not None: meta.params = v.params
        save_parser(store, meta)
    return meta


def read_source(store: Storage, parser_id: str, version: int | None = None) -> str:
    meta = get_parser(store, parser_id)
    if (version := version or meta.current_version) is None: raise NotFound(f"parser {parser_id} has no accepted version yet")
    path = parser_dir(store, parser_id) / f"v{version}" / "parser.py"
    if not path.exists(): raise NotFound(f"parser {parser_id} has no v{version}")
    return path.read_text(encoding="utf-8")


def touch_last_run(store: Storage, parser_id: str, at: str) -> None:
    with store.lock():
        meta = get_parser(store, parser_id)
        meta.last_run_at = at
        save_parser(store, meta)


# blocked while monitors use it; one-off outputs in data/outputs/<parser_id>/ are kept
def delete_parser(store: Storage, parser_id: str) -> ParserMeta:
    with store.lock():
        meta = get_parser(store, parser_id)
        if users := monitors.list_monitors(store, parser_id=parser_id): raise InUse(f"parser {parser_id} is used by {', '.join(m.monitor_id for m in users)}")
        shutil.rmtree(parser_dir(store, parser_id))
        sites.delete_site_if_unused(store, meta.site_id)
    return meta
