from site_monitor import change_detection as cd
from site_monitor.db import history
from site_monitor.db.models import OutputField, OutputSchema, Snapshot, SnapshotItem
from site_monitor.db.storage import Storage, new_id

SCHEMA = OutputSchema(fields=[OutputField(name="title"), OutputField(name="url", type="url"), OutputField(name="price", type="number"), OutputField(name="remote", type="boolean")],
                      key_fields=["url"])


def items(*rows) -> list[SnapshotItem]: return cd.normalize([dict(r) for r in rows], SCHEMA)[0]


def snap(rows, complete=True, day=1) -> Snapshot:
    return Snapshot(monitor_id="mon_00000001", run_id=new_id("run"), parser_version=1, taken_at=f"2026-12-0{day}T00:00:00Z", complete=complete, items=items(*rows))


A = {"title": "Engineer", "url": "https://acme.io/1", "price": 10}
B = {"title": "Designer", "url": "https://acme.io/2", "price": 20}
C = {"title": "Analyst", "url": "https://acme.io/3", "price": 30}


# ---- normalize ----

def test_normalize_keeps_schema_fields_and_cleans_text():
    out, rep = cd.normalize([{"title": "  Senior\n  Engineer ", "url": "https://acme.io/1", "price": "1,200.50", "extra": "dropped"}], SCHEMA)
    assert out[0].data == {"title": "Senior Engineer", "url": "https://acme.io/1", "price": 1200.5, "remote": None} and out[0].key == "https://acme.io/1" and rep.kept == 1


def test_normalize_drops_duplicates_empty_keys_and_invalid_items():
    rows = [A, dict(A, title="dup"), {"title": "no url"}, {"url": "relative/path"}, {"url": "https://acme.io/9", "remote": "yes"}, "not an object"]
    out, rep = cd.normalize(rows, SCHEMA)
    assert [i.key for i in out] == [A["url"]] and rep.duplicates == 1 and rep.empty_key == 1 and rep.invalid_count == 3 and len(rep.invalid) == 3


def test_url_fields_resolve_dot_segments():
    out, _ = cd.normalize([{"url": "https://shop.io/cat/books/../../item_1/index.html"}, {"url": "https://shop.io/item_1/index.html"}], SCHEMA)
    assert [i.key for i in out] == ["https://shop.io/item_1/index.html"]  # same page, one key, the second is a duplicate


def test_composite_keys():
    schema = OutputSchema(fields=[OutputField(name="city"), OutputField(name="title")], key_fields=["city", "title"])
    out, _ = cd.normalize([{"city": "Austin", "title": "Dev"}, {"city": "Boston", "title": "Dev"}], schema)
    assert [i.key for i in out] == ["Austin | Dev", "Boston | Dev"]


# ---- diff ----

def test_first_run_reports_nothing():
    assert cd.diff(items(A, B), True, None, None) == []


def test_added_modified_removed():
    prev = snap([A, B])
    events = cd.diff(items(dict(A, price=12), C), True, prev, prev)
    assert ("added", C["url"], []) in events and ("modified", A["url"], ["price"]) in events and ("removed", B["url"], []) in events and len(events) == 3


def test_unchanged_run_reports_nothing():
    prev = snap([A, B])
    assert cd.diff(items(B, A), True, prev, prev) == []


def test_partial_run_never_removes():
    prev = snap([A, B, C])
    assert cd.diff(items(A), False, prev, prev) == []


def test_items_missing_from_a_partial_snapshot_are_not_reported_as_added():
    full, partial = snap([A, B, C], day=1), snap([A], complete=False, day=2)
    assert cd.diff(items(A, B, C), True, partial, full) == []


def test_newest_snapshot_wins_for_modifications():
    full, partial = snap([A], day=1), snap([dict(A, price=11)], complete=False, day=2)
    assert cd.diff(items(dict(A, price=11)), True, partial, full) == []


# ---- record ----

def test_record_saves_snapshot_and_changes(tmp_path):
    st = Storage(tmp_path / "data")
    mid = new_id("mon")
    first = cd.record(st, mid, new_id("run"), 1, items(A, B), complete=True)
    second = cd.record(st, mid, rid := new_id("run"), 1, items(A, C), complete=True)
    assert first == [] and {(c.change_type, c.item_key) for c in second} == {("added", C["url"]), ("removed", B["url"])}
    assert all(c.run_id == rid for c in second) and len(history.list_changes(st, monitor_id=mid)) == 2
    assert [i.key for i in history.latest_snapshot(st, mid).items] == [A["url"], C["url"]]


def test_failed_crawl_with_no_items_cannot_mass_remove(tmp_path):
    st = Storage(tmp_path / "data")
    mid = new_id("mon")
    cd.record(st, mid, new_id("run"), 1, items(A, B, C), complete=True)
    assert cd.record(st, mid, new_id("run"), 1, [], complete=False) == []
