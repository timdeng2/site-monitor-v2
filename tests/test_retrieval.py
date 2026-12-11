import logging
import subprocess

import pytest

from site_monitor import main as cli
from site_monitor import retrieval
from site_monitor.agents.db_agent import handle, tool_result
from site_monitor.agents.factory import ROOT, App, load_settings
from site_monitor.agents.router import RouterOutput as O
from site_monitor.db import documents, history, monitors, notes
from site_monitor.db.models import Change, RunSummary, Schedule, Snapshot, SnapshotItem
from site_monitor.db.storage import Storage, new_id
from conftest import FakeEmbedder
from test_db_agent import FakeClient, text_reply, tool_call
from test_main import ScriptedIO
from test_repair import OLD_SITE, go, setup_monitor
from test_parser_agent import settings as agent_settings

DAILY = Schedule(cron="0 9 * * *", text="daily")
RUST = ("rust-1", {"title": "Backend Engineer", "skills": "Rust, Postgres", "location": "Remote"})
CPP = ("cpp-1", {"title": "Flight Software Engineer", "skills": "C++, embedded", "location": "Los Angeles"})
MKT = ("mkt-1", {"title": "Marketing Manager", "skills": "brand campaigns", "location": "New York"})


def cfg(**kw):
    s = load_settings()
    return s.model_copy(update={"retrieval": s.retrieval.model_copy(update=kw)}) if kw else s


def jobs(st) -> str: return monitors.create_monitor(st, "acme.io/jobs", "new jobs", DAILY).monitor_id


def snap(st, mid, items, at, complete=True):
    history.save_snapshot(st, Snapshot(monitor_id=mid, run_id=new_id("run"), parser_version=1, taken_at=at, complete=complete, items=[SnapshotItem(key=k, data=d) for k, d in items]))


def by_id(st) -> dict[str, retrieval.Chunk]: return {c.chunk_id: c for c in retrieval.load(st)[0].chunks}


def labels(hits) -> list[str]: return [h.label for h in hits]


# ---- the index: what goes in, and keeping it current ----

def test_sync_indexes_items_notes_and_summaries_and_only_embeds_changes(st, _fake_embeddings):
    mid = jobs(st)
    snap(st, mid, [RUST, CPP], "2026-12-01T09:00:00Z")
    notes.add_note(st, mid, "ignore internships", "context")
    run = history.start_run(st, new_id("prs"), 1, "scheduled", mid)
    history.set_run_summary(st, run.run_id, RunSummary(headline="2 new jobs", details=["Backend Engineer added"], created_at="2026-12-01T09:01:00Z"))
    first = retrieval.sync(st, cfg())
    c = by_id(st)
    assert first.chunks == 4 and first.embedded == 4 and first.written
    assert c[f"item:{mid}:rust-1"].label == "Backend Engineer" and "skills: Rust, Postgres" in c[f"item:{mid}:rust-1"].text and c[f"item:{mid}:rust-1"].has_vector
    assert c[f"note:{mid}:0"].text == "ignore internships" and c[f"summary:{run.run_id}"].text.startswith("2 new jobs")
    again = retrieval.sync(st, cfg())
    assert again.embedded == 0 and not again.written  # nothing changed: nothing embedded or rewritten
    snap(st, mid, [RUST, (CPP[0], {**CPP[1], "location": "Remote"})], "2026-12-02T09:00:00Z")
    assert retrieval.sync(st, cfg()).embedded == 1 and _fake_embeddings.calls == 5  # only the changed item


def test_vanished_item_is_remembered_with_first_and_last_seen(tmp_path):
    st = Storage(tmp_path / "data", tmp_path / "attachments", keep_snapshots=1)
    mid = jobs(st)
    history.add_changes(st, [Change(change_id=new_id("chg"), monitor_id=mid, run_id=new_id("run"), item_key="rust-1", change_type="added", detected_at="2026-11-20T09:00:00Z")])
    snap(st, mid, [RUST, CPP], "2026-12-01T09:00:00Z"); retrieval.sync(st, cfg())
    snap(st, mid, [CPP], "2026-12-02T09:00:00Z"); retrieval.sync(st, cfg())  # the only kept snapshot no longer shows the Rust job
    item = by_id(st)[f"item:{mid}:rust-1"]
    assert item.meta["present"] is False and item.meta["first_seen"] == "2026-11-20T09:00:00Z" and item.meta["last_seen"] == "2026-12-01T09:00:00Z"
    assert by_id(st)[f"item:{mid}:cpp-1"].meta["present"] is True
    assert labels(retrieval.search(st, cfg(), "rust")) == [] and labels(retrieval.search(st, cfg(), "rust", include_removed=True)) == ["Backend Engineer"]
    retrieval.rebuild(st, cfg())
    assert f"item:{mid}:rust-1" not in by_id(st)  # a rebuild only knows what the kept snapshots show


def test_partial_run_does_not_mark_items_gone(st):
    mid = jobs(st)
    snap(st, mid, [RUST, CPP], "2026-12-01T09:00:00Z")
    snap(st, mid, [CPP], "2026-12-02T09:00:00Z", complete=False)
    retrieval.sync(st, cfg())
    assert by_id(st)[f"item:{mid}:rust-1"].meta["present"] is True


def test_deleted_monitor_and_superseded_note_leave_the_index(st):
    mid, other = jobs(st), monitors.create_monitor(st, "shop.io", "products", DAILY).monitor_id
    snap(st, mid, [RUST], "2026-12-01T09:00:00Z"); snap(st, other, [("lamp", {"name": "Lamp"})], "2026-12-01T09:00:00Z")
    notes.add_note(st, mid, "old caution", "caution"); notes.add_note(st, mid, "new caution", "caution")
    retrieval.sync(st, cfg())
    monitors.delete_monitor(st, other); notes.supersede_note(st, mid, 0)
    stats = retrieval.sync(st, cfg())
    ids = by_id(st)
    assert stats.removed == 2 and not any(other in k for k in ids) and f"note:{mid}:0" not in ids and f"note:{mid}:1" in ids


def test_a_different_model_reembeds_everything_and_no_model_keeps_vectors(st):
    mid = jobs(st)
    snap(st, mid, [RUST, CPP], "2026-12-01T09:00:00Z")
    retrieval.sync(st, cfg())
    other = FakeEmbedder(); other.name = "another-model"
    assert retrieval.sync(st, cfg(), embedder=other).embedded == 2 and retrieval.load(st)[0].model == "another-model"
    snap(st, mid, [RUST, CPP, MKT], "2026-12-02T09:00:00Z")
    unavailable = cfg(model="another-model")
    stats = retrieval.sync(st, unavailable, embedder=None)  # the model could not load (offline): keep old vectors, add the new item without one
    c = by_id(st)
    assert stats.embedded == 0 and c[f"item:{mid}:rust-1"].has_vector and not c[f"item:{mid}:mkt-1"].has_vector
    assert retrieval.sync(st, unavailable, embedder=other).embedded == 1  # filled in once the model is back


# ---- search ----

def test_keyword_only_search_finds_exact_words(st):
    mid = jobs(st)
    snap(st, mid, [RUST, CPP, MKT], "2026-12-01T09:00:00Z")
    hits = retrieval.search(st, cfg(embeddings=False), "Postgres")
    assert labels(hits) == ["Backend Engineer"] and hits[0].bm25_rank == 1 and hits[0].cosine_rank is None and hits[0].meta["present"]
    assert labels(retrieval.search(st, cfg(embeddings=False), "C++ jobs")) == ["Flight Software Engineer"]  # "c++" is one token
    snap(st, mid, [RUST, ("id-1", {"title": "Listing SF-2046"}), ("id-2", {"title": "Listing SF-2047"})], "2026-12-02T09:00:00Z")
    hits = retrieval.search(st, cfg(embeddings=False), "SF-2046")
    assert hits[0].label == "Listing SF-2046" and hits[0].score > hits[1].score  # the whole ID outranks its shared "sf" part


def test_changes_carry_the_item_label(st):
    mid = jobs(st)
    snap(st, mid, [RUST], "2026-12-01T09:00:00Z")
    history.add_changes(st, [Change(change_id=new_id("chg"), monitor_id=mid, run_id=new_id("run"), item_key="rust-1", change_type="added", detected_at="2026-12-01T09:00:00Z")])
    retrieval.sync(st, cfg())
    text, err = tool_result(st, "list_changes", {"monitor_id": mid})
    assert not err and '"item_key": "rust-1"' in text and '"item": "Backend Engineer"' in text


def test_hybrid_search_finds_related_text_without_shared_words(st):
    mid = jobs(st)
    snap(st, mid, [RUST, CPP, MKT], "2026-12-01T09:00:00Z")
    assert retrieval.search(st, cfg(embeddings=False), "memory safe language") == []
    [hit] = retrieval.search(st, cfg(), "memory safe language")  # the fake model puts memory/safe and rust close together
    assert hit.label == "Backend Engineer" and hit.bm25_rank is None and hit.cosine_rank == 1 and hit.similarity >= 0.55


def test_both_lists_beat_one(st):
    mid = jobs(st)
    keyword_only, meaning_only = ("dev-1", {"title": "Developer Advocate", "skills": "talks, docs"}), ("mem-1", {"title": "Allocator Engineer", "skills": "memory safe"})
    snap(st, mid, [keyword_only, meaning_only, RUST, MKT], "2026-12-01T09:00:00Z")
    hits = retrieval.search(st, cfg(), "rust developer")
    assert labels(hits)[0] == "Backend Engineer" and hits[0].bm25_rank and hits[0].cosine_rank  # the only item found by keyword ("rust") and by meaning
    assert {"Developer Advocate", "Allocator Engineer"} <= set(labels(hits)[1:]) and all(h.score < hits[0].score for h in hits[1:])


def test_filters(st):
    mid, other = jobs(st), monitors.create_monitor(st, "rust-lang.org", "rust news", DAILY).monitor_id
    snap(st, mid, [RUST], "2026-12-01T09:00:00Z"); snap(st, mid, [RUST, CPP], "2026-12-05T09:00:00Z")
    snap(st, other, [("n1", {"title": "Rust 2.0 released"})], "2026-12-01T09:00:00Z")
    notes.add_note(st, mid, "Rust roles are posted on Mondays", "context")
    s = cfg(embeddings=False)
    assert {h.kind for h in retrieval.search(st, s, "rust")} == {"item", "note"}
    assert labels(retrieval.search(st, s, "rust", kinds=["item"], monitor_id=other)) == ["Rust 2.0 released"]
    assert labels(retrieval.search(st, s, "engineer", kinds=["item"], since="2026-12-03T00:00:00Z")) == ["Flight Software Engineer"]  # first seen after the date


# ---- wiring: runs, DB agent tools, CLI ----

def test_items_are_indexed_after_a_monitor_run_and_failures_never_break_it(tmp_path, monkeypatch, caplog):
    st = Storage(tmp_path / "data", tmp_path / "attachments")
    _, m = setup_monitor(st)
    app = App(agent_settings(), client=FakeClient())
    assert go(app, st, m, OLD_SITE).run.run.status == "success"
    assert {"Lamp", "Desk"} <= {c.label for c in retrieval.load(st)[0].chunks}
    def broken(*a, **k): raise OSError("disk full")
    monkeypatch.setattr(retrieval, "sync", broken)
    with caplog.at_level(logging.WARNING, logger="site_monitor"):
        assert go(app, st, m, OLD_SITE).run.run.status == "success"
    assert "could not update the search index" in caplog.text


def test_read_document_returns_the_file_whole(st, tmp_path):
    for name, data in (("resume.pdf", b"%PDF-1.4 fake"), ("wishlist.txt", b"2 bedrooms, pets allowed"), ("floor.png", b"\x89PNG fake")):
        (tmp_path / name).write_bytes(data)
    pdf, txt, png = (documents.ingest_document(st, str(tmp_path / n)) for n in ("resume.pdf", "wishlist.txt", "floor.png"))
    blocks, err = tool_result(st, "read_document", {"doc_id": pdf.doc_id})
    assert not err and pdf.doc_id in blocks[0]["text"] and blocks[1]["type"] == "document" and blocks[1]["source"]["media_type"] == "application/pdf"
    assert tool_result(st, "read_document", {"doc_id": txt.doc_id})[0][1]["source"] == {"type": "text", "media_type": "text/plain", "data": "2 bedrooms, pets allowed"}
    assert tool_result(st, "read_document", {"doc_id": png.doc_id})[0][2]["type"] == "image"
    assert tool_result(st, "read_document", {"doc_id": "doc_00000000"}) == ("error: no document doc_00000000", True)


def test_query_reads_the_document_then_searches(st, tmp_path):
    mid = jobs(st)
    snap(st, mid, [RUST, CPP, MKT], "2026-12-01T09:00:00Z")
    (tmp_path / "cv.txt").write_text("Backend developer: Rust and Postgres, remote only")
    doc = documents.ingest_document(st, str(tmp_path / "cv.txt"))
    a = App(load_settings(), client=FakeClient(tool_call("read_document", doc_id=doc.doc_id), tool_call("search", query="rust postgres backend", kinds=["item"]),
                                               text_reply("Backend Engineer (rust-1) fits best.")))
    r = handle(a, st, O(intent="QUERY", question="which jobs fit my resume?"))
    assert r.outcome == "ANSWER" and "rust-1" in r.answer
    read = a.client.calls[1]["messages"][2]["content"][0]["content"]
    assert read[1]["type"] == "document" and "Rust and Postgres" in read[1]["source"]["data"]  # the document itself, not a summary
    found = a.client.calls[2]["messages"][4]["content"][0]["content"]
    assert found.index("Backend Engineer") < found.index("Flight Software Engineer") if "Flight" in found else "Backend Engineer" in found
    assert '"present": true' in found and '"first_seen": "2026-12-01T09:00:00Z"' in found
    assert {t["name"] for t in a.client.calls[0]["tools"]} >= {"search", "read_document", "list_documents"}


def test_cli_search_and_reindex(st):
    mid = jobs(st)
    snap(st, mid, [RUST, CPP], "2026-12-01T09:00:00Z")
    io = ScriptedIO()
    s = cli.Session(App(load_settings(), client=FakeClient()), st, io)
    ap = cli.parser_for_commands()
    cli.dispatch(s, ap.parse_args(["search", "postgres"]))
    assert " 1. [item] Backend Engineer" in io.text and "bm25 #1" in io.text and "present, first seen" in io.text
    cli.dispatch(s, ap.parse_args(["reindex"]))
    assert "Search index rebuilt: 2 entries" in io.text
    cli.dispatch(s, ap.parse_args(["search", "zzzz"]))
    assert io.lines[-1] == "No matches."


def test_model_and_index_are_gitignored():
    out = subprocess.run(["git", "check-ignore", "data/models/x.onnx", "data/index/chunks.json"], cwd=ROOT, capture_output=True, text=True)
    assert out.stdout.split() == ["data/models/x.onnx", "data/index/chunks.json"]


# ---- the real local model (pytest -m model; downloads ~67 MB once into data/models) ----

@pytest.mark.model
def test_real_model_ranks_by_meaning(st):
    mid = jobs(st)
    snap(st, mid, [RUST, CPP, MKT, ("ux-1", {"title": "Product Designer", "skills": "Figma, user research"})], "2026-12-01T09:00:00Z")
    s = cfg()
    assert retrieval.get_embedder(s) is not None
    assert labels(retrieval.search(st, s, "memory-safe systems language for servers"))[0] == "Backend Engineer"
    assert labels(retrieval.search(st, s, "advertising and promotion"))[0] == "Marketing Manager"
    assert "Marketing Manager" not in labels(retrieval.search(st, s, "rust backend developer"))  # below min_similarity
