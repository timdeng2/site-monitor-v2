import itertools
import os
import time
from multiprocessing import Process

import pytest
from pydantic import BaseModel, ValidationError

from site_monitor.agents.factory import load_settings
from site_monitor.db import documents, history, monitors, notes, parsers, sites
from site_monitor.db.models import (COLLECTION_MODELS, Change, Document, Monitor, Note, OutputField, OutputSchema, ParserMeta, ParserVersion, Run, Schedule, Site, Snapshot,
                                    SnapshotItem)
from site_monitor.db.storage import (CorruptFileError, InUse, LockTimeout, NotFound, Storage, StorageError, is_valid_id, new_id, now, parse_ts)

T = "2026-12-01T12:00:00Z"
FRIDAY_8AM = Schedule(cron="0 8 * * 5", text="every friday at 8am")
SCHEMA = OutputSchema(fields=[OutputField(name="title"), OutputField(name="url", type="url")], key_fields=["url"])


class Rec(BaseModel):
    id: str
    n: int = 0


@pytest.fixture
def st(tmp_path) -> Storage:
    return Storage(tmp_path / "data", tmp_path / "attachments", lock_timeout_seconds=2, keep_runs=3, keep_snapshots=2, max_notes=3, max_note_chars=40, max_document_mb=0.01)


# timestamps have 1s resolution; give each call a later second so ordering tests don't sleep
@pytest.fixture
def clock(monkeypatch):
    seconds = itertools.count()
    tick = lambda: (lambda n: f"2026-12-01T{12 + n // 3600:02d}:{n // 60 % 60:02d}:{n % 60:02d}Z")(next(seconds))
    for mod in (history, monitors, parsers, sites, notes, documents): monkeypatch.setattr(mod, "now", tick)


@pytest.fixture
def mon(st) -> Monitor: return monitors.create_monitor(st, "www.acme.io/jobs", "new jobs", FRIDAY_8AM)


@pytest.fixture
def prs(st) -> ParserMeta:
    p = parsers.create_parser(st, "acme.io/jobs", "Acme jobs", "list jobs", SCHEMA)
    return parsers.add_version(st, p.parser_id, "def parse(page, params): ...\n", "parser_agent", fixtures={"page.html": "<html/>"})


# ---- storage core ----

def test_ids_have_prefix_and_8_hex():
    i = new_id("mon")
    assert is_valid_id(i, "mon") and not is_valid_id(i, "prs") and not is_valid_id("mon_3f2a") and not is_valid_id("mon_ZZZZZZZZ")
    with pytest.raises(ValueError): new_id("xyz")


def test_timestamps_are_utc_z():
    assert now().endswith("Z") and parse_ts(now()).tzinfo is not None
    with pytest.raises(ValueError): parse_ts("2026-12-01 12:00")


def test_missing_and_empty_files_mean_no_items(st):
    assert st.load("sites") == []
    st.root.mkdir(parents=True); (st.root / "sites.json").write_text("")
    assert st.load("sites") == []


def test_write_then_read_round_trip(st):
    st.write("sites", [Rec(id="a", n=1)])
    assert st.read("sites", Rec) == [Rec(id="a", n=1)] and not st.lock_path.exists()


def test_corrupt_file_is_reported_not_overwritten(st):
    st.root.mkdir(parents=True); (st.root / "monitors.json").write_text("{not json")
    with pytest.raises(CorruptFileError): st.load("monitors")
    assert (st.root / "monitors.json").read_text() == "{not json"


@pytest.mark.parametrize("content", ['{"items": []}', '{"schema_version": 99, "items": []}', '[1, 2]'])
def test_wrong_file_shape_or_version_is_rejected(st, content):
    st.root.mkdir(parents=True); (st.root / "runs.json").write_text(content)
    with pytest.raises(StorageError): st.load("runs")


@pytest.mark.parametrize("parts", [("..", "x"), ("/etc/passwd",), ("parsers", "..", "..", "x")])
def test_paths_cannot_escape_data_or_attachments(st, parts):
    with pytest.raises(StorageError): st.path(*parts)
    with pytest.raises(StorageError): st.attachment_path(*parts)


def test_unknown_collection_is_rejected(st):
    with pytest.raises(StorageError): st.load("secrets")


def test_failed_transaction_does_not_save(st):
    st.write("sites", [Rec(id="a")])
    with pytest.raises(RuntimeError):
        with st.transaction("sites", Rec) as recs: recs.clear(); raise RuntimeError
    assert st.read("sites", Rec) == [Rec(id="a")]


def test_stale_lock_is_cleared(st):
    st.root.mkdir(parents=True); st.lock_path.write_text("999 old"); os.utime(st.lock_path, (time.time() - 500,) * 2)
    st.write("sites", [])
    assert not st.lock_path.exists()


def test_held_lock_times_out(st):
    st.root.mkdir(parents=True); st.lock_path.write_text("busy")
    with pytest.raises(LockTimeout): Storage(st.root, lock_timeout_seconds=0.3).write("sites", [])


def _bump(root, k):
    s = Storage(root)
    for _ in range(k):
        with s.transaction("runs", Rec) as recs:
            if not recs: recs.append(Rec(id="x"))
            recs[0].n += 1


def test_concurrent_writers_lose_no_updates(st):
    ps = [Process(target=_bump, args=(st.root, 25)) for _ in range(4)]
    for p in ps: p.start()
    for p in ps: p.join()
    assert st.read("runs", Rec)[0].n == 100
    assert not list(st.root.glob(".*.tmp")) and not st.lock_path.exists()


def test_storage_from_settings():
    s = load_settings()
    st = Storage.from_settings(s)
    assert st.root == s.paths.data_dir.resolve() and st.keep_runs == s.storage.keep_runs and st.timezone == s.scheduler.timezone


# ---- models ----

INVALID_RECORDS = {
    "wrong id prefix": lambda: Site(site_id="mon_12345678", host="a", canonical_url="a", created_at=T),
    "bad timestamp": lambda: Site(site_id=new_id("site"), host="a", canonical_url="a", created_at="2026-11-30 14:00"),
    "unknown field": lambda: Site(site_id=new_id("site"), host="a", canonical_url="a", created_at=T, extra=1),
    "invalid cron": lambda: Schedule(cron="every friday", text="x"),
    "key not a field": lambda: OutputSchema(fields=[OutputField(name="a")], key_fields=["b"]),
    "no key fields": lambda: OutputSchema(fields=[OutputField(name="a")], key_fields=[]),
    "duplicate field": lambda: OutputSchema(fields=[OutputField(name="a"), OutputField(name="a")], key_fields=["a"]),
    "unknown current version": lambda: ParserMeta(parser_id=new_id("prs"), site_id=new_id("site"), title="t", objective="o", url="u", allowed_domains=[], output_schema=SCHEMA,
                                                  current_version=2, versions=[ParserVersion(version=1, created_at=T, author="parser_agent")], created_at=T),
    "failed run without error type": lambda: Run(run_id=new_id("run"), parser_id=new_id("prs"), trigger="manual", parser_version=1, started_at=T, status="failed"),
    "site scope without site": lambda: Document(doc_id=new_id("doc"), filename="a", source_path="a", stored_path="a", scope="site", size_bytes=1, added_at=T),
    "general scope with site": lambda: Document(doc_id=new_id("doc"), filename="a", source_path="a", stored_path="a", site_id=new_id("site"), size_bytes=1, added_at=T),
    "bad note category": lambda: Note(text="x", category="warning", created_at=T),
}


@pytest.mark.parametrize("make", INVALID_RECORDS.values(), ids=INVALID_RECORDS.keys())
def test_invalid_records_are_rejected(make):
    with pytest.raises(ValidationError): make()


def test_assignment_is_validated(mon):
    with pytest.raises(ValidationError): mon.site_id = "nope"


def test_every_collection_round_trips(st):
    sid, mid, rid = new_id("site"), new_id("mon"), new_id("run")
    recs = {"sites": Site(site_id=sid, host="acme.io", canonical_url="https://acme.io/", created_at=T),
            "monitors": Monitor(monitor_id=mid, site_id=sid, url="https://acme.io/", objective="o", schedule=FRIDAY_8AM, created_at=T),
            "runs": Run(run_id=rid, parser_id=new_id("prs"), monitor_id=mid, trigger="scheduled", parser_version=1, started_at=T, status="success"),
            "changes": Change(change_id=new_id("chg"), monitor_id=mid, run_id=rid, item_key="u1", change_type="added", detected_at=T),
            "documents": Document(doc_id=new_id("doc"), filename="cv.pdf", source_path="cv.pdf", stored_path="x/cv.pdf", size_bytes=10, added_at=T)}
    for name, rec in recs.items():
        st.write(name, [rec])
        assert st.read(name, COLLECTION_MODELS[name]) == [rec], name


# ---- sites ----

@pytest.mark.parametrize("url,host", [("WWW.Acme.io/jobs?x=1", "acme.io"), ("http://acme.io", "acme.io"), ("https://www.acme.io:8443/", "acme.io"), ("jobs.acme.io", "jobs.acme.io"),
                                      ("www.jobs.acme.io", "jobs.acme.io")])
def test_site_host_normalization(url, host):
    assert sites.site_host(url) == host


def test_normalize_url_adds_scheme_and_path():
    assert sites.normalize_url("Acme.io") == "https://acme.io/" and sites.normalize_url("http://acme.io/a?b=1#frag") == "http://acme.io/a?b=1"


@pytest.mark.parametrize("url", ["ftp://acme.io", "https://", "file:///etc/passwd"])
def test_non_http_urls_are_rejected(url):
    with pytest.raises(StorageError): sites.normalize_url(url)


def test_www_and_http_variants_share_one_site(st):
    a, b = sites.get_or_create_site(st, "www.acme.io/jobs"), sites.get_or_create_site(st, "http://acme.io/pricing")
    c = sites.get_or_create_site(st, "jobs.acme.io")
    assert a.site_id == b.site_id != c.site_id and len(sites.list_sites(st)) == 2 and sites.find_site(st, "https://ACME.io").site_id == a.site_id


# ---- monitors ----

def test_next_run_uses_configured_timezone(st):
    assert monitors.next_run("0 8 * * 5", "America/New_York", "2026-12-01T00:00:00Z") == "2026-12-04T13:00:00Z"  # Fri 8am EST = 13:00 UTC
    assert monitors.next_run("0 8 * * 5", "UTC", "2026-12-01T00:00:00Z") == "2026-12-04T08:00:00Z"


def test_create_monitor_links_site_and_schedules(st, mon):
    assert mon.url == "https://www.acme.io/jobs" and sites.get_site(st, mon.site_id).host == "acme.io"
    assert mon.next_run_at and parse_ts(mon.next_run_at) > parse_ts(now()) and mon.parser_id is None


def test_update_monitor_rules(st, mon, prs):
    assert monitors.update_monitor(st, mon.monitor_id, objective="backend jobs", url="acme.io/careers").url == "https://acme.io/careers"
    assert monitors.update_monitor(st, mon.monitor_id, schedule=Schedule(cron="0 * * * *", text="hourly")).schedule.text == "hourly"
    assert monitors.update_monitor(st, mon.monitor_id, parser_id=prs.parser_id).parser_id == prs.parser_id
    with pytest.raises(StorageError): monitors.update_monitor(st, mon.monitor_id, url="other.io")
    with pytest.raises(StorageError): monitors.update_monitor(st, mon.monitor_id, site_id=new_id("site"))
    other = parsers.create_parser(st, "other.io", "Other", "x", SCHEMA)
    with pytest.raises(StorageError): monitors.update_monitor(st, mon.monitor_id, parser_id=other.parser_id)
    with pytest.raises(NotFound): monitors.update_monitor(st, new_id("mon"), objective="x")


def test_manual_run_keeps_schedule_scheduled_run_moves_it(st, mon):
    before = mon.next_run_at
    m = monitors.record_run(st, mon.monitor_id, "2026-12-01T09:00:00Z", success=False, scheduled=False)
    assert m.next_run_at == before and m.last_run_at == "2026-12-01T09:00:00Z" and m.last_success_at is None
    m = monitors.record_run(st, mon.monitor_id, "2026-12-11T09:00:00Z", success=True, scheduled=True)
    assert m.last_success_at == "2026-12-11T09:00:00Z" and m.next_run_at == "2026-12-18T08:00:00Z"


def test_due_monitors_need_parser_enabled_and_due(st, mon, prs):
    later = "2099-01-01T00:00:00Z"
    assert monitors.due_monitors(st, later) == []  # no parser yet
    monitors.update_monitor(st, mon.monitor_id, parser_id=prs.parser_id)
    assert [m.monitor_id for m in monitors.due_monitors(st, later)] == [mon.monitor_id] and monitors.due_monitors(st, "2000-01-01T00:00:00Z") == []
    monitors.update_monitor(st, mon.monitor_id, enabled=False)
    assert monitors.due_monitors(st, later) == []


# ---- parsers ----

def test_parser_defaults_and_files(st, prs):
    d = st.path("parsers", prs.parser_id)
    assert prs.allowed_domains == ["acme.io"] and prs.current_version == 1
    assert (d / "meta.json").exists() and (d / "v1" / "parser.py").exists() and (d / "v1" / "fixtures" / "page.html").read_text() == "<html/>"


def test_versions_and_rollback(st, prs):
    p = parsers.add_version(st, prs.parser_id, "# v2\n", "repair", "fixed selector")
    assert p.current_version == 2 and parsers.read_source(st, p.parser_id) == "# v2\n" and parsers.read_source(st, p.parser_id, 1).startswith("def")
    assert parsers.set_current_version(st, p.parser_id, 1).current_version == 1
    with pytest.raises(ValidationError): parsers.set_current_version(st, p.parser_id, 9)
    with pytest.raises(NotFound): parsers.read_source(st, p.parser_id, 9)


def test_unbuilt_parser_has_no_source(st):
    p = parsers.create_parser(st, "acme.io", "t", "o", SCHEMA)
    with pytest.raises(NotFound): parsers.read_source(st, p.parser_id)


def test_fixture_names_cannot_be_paths(st, prs):
    with pytest.raises(StorageError): parsers.add_version(st, prs.parser_id, "x", "repair", fixtures={"../evil.py": "x"})


def test_bad_parser_id_is_rejected(st):
    with pytest.raises(StorageError): parsers.get_parser(st, "../../etc")
    with pytest.raises(NotFound): parsers.get_parser(st, new_id("prs"))


# ---- history ----

def test_finish_run_sets_outcome(st, prs, clock):
    r = history.start_run(st, prs.parser_id, 1, "manual")
    assert r.status == "running" and r.monitor_id is None
    with pytest.raises(ValidationError): history.finish_run(st, r.run_id, "failed")
    done = history.finish_run(st, r.run_id, "failed", error_type="timeout", error_message="x" * 900)
    assert done.finished_at and done.duration_ms >= 0 and len(done.error_message) == 500 and history.get_run(st, r.run_id).status == "failed"


def test_run_retention_keeps_newest_per_owner(st, mon, prs, clock):
    for i in range(5): history.finish_run(st, history.start_run(st, prs.parser_id, 1, "scheduled", mon.monitor_id).run_id, "success", items_found=i)
    one_off = history.start_run(st, prs.parser_id, 1, "manual")
    history.finish_run(st, one_off.run_id, "success")
    runs = history.list_runs(st, monitor_id=mon.monitor_id)
    assert [r.items_found for r in runs] == [4, 3, 2] and history.get_run(st, one_off.run_id)


def test_running_runs_are_not_pruned(st, mon, prs, clock):
    stuck = history.start_run(st, prs.parser_id, 1, "scheduled", mon.monitor_id)
    for _ in range(4): history.finish_run(st, history.start_run(st, prs.parser_id, 1, "scheduled", mon.monitor_id).run_id, "success")
    assert history.get_run(st, stuck.run_id).status == "running"


def _snap(mid, day, complete=True):
    return Snapshot(monitor_id=mid, run_id=new_id("run"), parser_version=1, taken_at=f"2026-12-0{day}T00:00:00Z", complete=complete, items=[SnapshotItem(key="a", data={"day": day})])


def test_snapshot_retention_and_latest_complete(st, mon):
    for day, complete in ((1, True), (2, True), (3, False)): history.save_snapshot(st, _snap(mon.monitor_id, day, complete))
    snaps = history.list_snapshots(st, mon.monitor_id)
    assert [s.items[0].data["day"] for s in snaps] == [3, 2]
    assert history.latest_snapshot(st, mon.monitor_id).taken_at.startswith("2026-12-03")
    assert history.latest_snapshot(st, mon.monitor_id, complete_only=True).taken_at.startswith("2026-12-02")
    assert all(":" not in p.name for p in st.path("history", mon.monitor_id).iterdir())


def test_no_snapshot_yet(st, mon):
    assert history.latest_snapshot(st, mon.monitor_id) is None and history.list_snapshots(st, mon.monitor_id) == []


def test_changes_are_filtered_and_newest_first(st, mon):
    rid = new_id("run")
    history.add_changes(st, [Change(change_id=new_id("chg"), monitor_id=mon.monitor_id, run_id=rid, item_key=k, change_type="added", detected_at=f"2026-12-0{d}T00:00:00Z")
                             for k, d in (("a", 1), ("b", 3))])
    history.add_changes(st, [])
    assert [c.item_key for c in history.list_changes(st, monitor_id=mon.monitor_id)] == ["b", "a"]
    assert [c.item_key for c in history.list_changes(st, since="2026-12-02T00:00:00Z")] == ["b"] and history.list_changes(st, monitor_id=new_id("mon")) == []


# ---- notes ----

def test_notes_on_site_monitor_and_parser(st, mon, prs):
    notes.add_note(st, mon.site_id, "uses a json api"); notes.add_note(st, mon.monitor_id, "ignore internships", "context")
    notes.add_note(st, prs.parser_id, "fragile selector", "caution", parser_version=1)
    assert notes.get_notes(st, mon.site_id)[0].text == "uses a json api" and notes.get_notes(st, mon.monitor_id)[0].category == "context"
    assert notes.get_notes(st, prs.parser_id)[0].parser_version == 1 and parsers.get_parser(st, prs.parser_id).notes[0].category == "caution"


def test_superseded_notes_are_kept_but_hidden(st, mon):
    notes.add_note(st, mon.site_id, "old"); notes.add_note(st, mon.site_id, "new")
    assert notes.supersede_note(st, mon.site_id, 0).superseded
    assert [n.text for n in notes.get_notes(st, mon.site_id)] == ["new"] and len(notes.get_notes(st, mon.site_id, include_superseded=True)) == 2
    with pytest.raises(NotFound): notes.supersede_note(st, mon.site_id, 5)


def test_note_limits(st, mon):
    with pytest.raises(StorageError): notes.add_note(st, mon.site_id, "x" * 41)
    with pytest.raises(StorageError): notes.add_note(st, mon.site_id, "   ")
    for i in range(3): notes.add_note(st, mon.site_id, f"n{i}")
    with pytest.raises(StorageError): notes.add_note(st, mon.site_id, "one too many")


def test_notes_need_a_site_monitor_or_parser(st):
    with pytest.raises(StorageError): notes.add_note(st, new_id("run"), "x")
    with pytest.raises(NotFound): notes.add_note(st, new_id("mon"), "x")


# ---- documents ----

@pytest.mark.parametrize("name,media,kind", [("guide.md", "text/markdown", "text"), ("cv.pdf", "application/pdf", "pdf"), ("shot.PNG", "image/png", "image"),
                                             ("page.jpeg", "image/jpeg", "image")])
def test_documents_are_stored_unchanged(st, tmp_path, name, media, kind):
    src = tmp_path / name; src.write_bytes(b"cookie sessionid=abc")
    d = documents.ingest_document(st, str(src), "guidance")
    path, m, k = documents.document_file(st, d.doc_id)
    assert path.read_bytes() == b"cookie sessionid=abc" and (m, k) == (media, kind) and [p.name for p in path.parent.iterdir()] == [name]
    assert d.scope == "general" and d.kind == "guidance" and d.size_bytes == 20


def test_site_document_links_the_site(st, tmp_path):
    src = tmp_path / "login.txt"; src.write_text("steps")
    d = documents.ingest_document(st, str(src), site_url="www.acme.io")
    assert d.scope == "site" and sites.get_site(st, d.site_id).host == "acme.io" and documents.list_documents(st, site_id=d.site_id) == [d]


@pytest.mark.parametrize("name,size", [("cv.docx", 10), ("big.txt", 20000)])
def test_unsupported_or_large_documents_are_refused(st, tmp_path, name, size):
    src = tmp_path / name; src.write_bytes(b"x" * size)
    with pytest.raises(StorageError): documents.ingest_document(st, str(src))
    assert documents.list_documents(st) == [] and not (st.attachments_root.exists() and any(st.attachments_root.iterdir()))


def test_missing_source_file_is_refused(st, tmp_path):
    with pytest.raises(StorageError): documents.ingest_document(st, str(tmp_path / "nope.txt"))


# ---- deletes ----

def test_delete_document_removes_files_and_unused_site(st, tmp_path):
    src = tmp_path / "g.md"; src.write_text("x")
    d = documents.ingest_document(st, str(src), site_url="jobs.acme.io")
    documents.delete_document(st, d.doc_id)
    assert not st.attachment_path(d.doc_id).exists() and sites.list_sites(st) == []
    with pytest.raises(NotFound): documents.get_document(st, d.doc_id)


def test_parser_in_use_cannot_be_deleted(st, mon, prs):
    monitors.update_monitor(st, mon.monitor_id, parser_id=prs.parser_id)
    with pytest.raises(InUse): parsers.delete_parser(st, prs.parser_id)
    assert parsers.get_parser(st, prs.parser_id)


def test_delete_cascade(st, mon, prs, clock):
    monitors.update_monitor(st, mon.monitor_id, parser_id=prs.parser_id)
    run = history.start_run(st, prs.parser_id, 1, "manual", mon.monitor_id)
    history.save_snapshot(st, _snap(mon.monitor_id, 1))
    monitors.delete_monitor(st, mon.monitor_id)
    assert not st.path("history", mon.monitor_id).exists() and history.get_run(st, run.run_id).monitor_id == mon.monitor_id
    assert len(sites.list_sites(st)) == 1  # parser still uses the site
    parsers.delete_parser(st, prs.parser_id)
    assert sites.list_sites(st) == [] and parsers.list_parsers(st) == [] and not st.path("parsers", prs.parser_id).exists()
    assert history.get_run(st, run.run_id)  # runs are kept
