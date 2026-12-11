import re
from datetime import datetime, timedelta, timezone

import pytest

from site_monitor import retrieval, usage
from site_monitor.agents import db_agent
from site_monitor.agents.db_agent import handle
from site_monitor.agents.factory import App
from site_monitor.agents.router import RouterOutput as O
from site_monitor.db import documents, history, monitors, notes
from site_monitor.db.models import Change, Run, RunSummary, Schedule, Snapshot, SnapshotItem
from site_monitor.db.storage import Storage, new_id

# A small live eval of the DB agent with search and whole documents: fake documents and fake monitoring history, real Sonnet and
# the real local embedding model. Each case checks that the answer names the right records in the right order.
pytestmark = [pytest.mark.live, pytest.mark.model]

DAILY = Schedule(cron="0 9 * * *", text="daily")
NOW = datetime.now(timezone.utc).replace(microsecond=0)
R1, R2, R3 = (NOW - timedelta(days=d, hours=3) for d in (10, 8, 6))  # three runs of the job board; R3 is the last
def ts(d: datetime) -> str: return d.strftime("%Y-%m-%dT%H:%M:%SZ")


RESUME = ["Alex Rivera - Backend Engineer", "6 years building backend services in Rust (Tokio, Axum) and PostgreSQL.", "Earlier: 2 years of Go microservices.",
          "Looking for: senior backend roles, remote only (no relocation).", "Not interested in: C++, embedded, frontend, or sales roles."]
WISHLIST = "Apartment wishlist\n- exactly 2 bedrooms\n- rent under $3,000 a month\n- pets allowed (I have a dog)\n- within a 10 minute walk of a train or Muni stop\n"

JOB = lambda title, skills, location, extra="": {"title": title, "skills": skills, "location": location, "description": extra}
OLD_RUST = ("j0", JOB("Rust Platform Engineer", "Rust, Kubernetes", "Remote", "Build our internal platform in Rust."))
STRONG = ("j1", JOB("Senior Rust Backend Engineer", "Rust, Tokio, PostgreSQL", "Remote", "Own core backend services written in Rust."))
GOOD = ("j2", JOB("Backend Engineer, Payments", "Go (primary), some Rust, MySQL", "Remote", "Payments APIs, mostly Go."))
PARTIAL = ("j3", JOB("Go Backend Engineer", "Go, MySQL", "Austin, TX (onsite)", "Onsite five days a week."))
OTHERS = [("j4", JOB("Embedded C++ Engineer", "C++, RTOS", "Los Angeles (onsite)")), ("j5", JOB("Marketing Manager", "brand, campaigns", "New York")),
          ("j6", JOB("Data Analyst", "SQL, Tableau", "Remote")), ("j7", JOB("Frontend Engineer", "React, TypeScript", "Remote")),
          ("j8", JOB("Software Engineering Intern", "Rust, Python", "Remote", "Summer internship.")), ("j9", JOB("DevOps Engineer", "Kubernetes, Terraform", "Remote"))]
SALES = ("j10", JOB("Sales Representative", "B2B sales", "Chicago"))

APT = lambda lid, title, rent, beds, pets, transit: {"listing_id": lid, "title": title, "rent": rent, "bedrooms": beds, "pets": pets, "transit": transit}
APARTMENTS = [("a1", APT("SF-2041", "2BR Mission loft", 2750, 2, "allowed", "4 min walk to 24th St BART")),
              ("a2", APT("SF-2042", "2BR Sunset flat", 2400, 2, "allowed", "2 min walk to N-Judah stop")),
              ("a3", APT("SF-2043", "2BR Noe Valley cottage", 2950, 2, "dogs and cats ok", "3 min walk to J-Church stop")),
              ("a4", APT("SF-2044", "2BR Marina view", 3400, 2, "allowed", "5 min walk to bus 30")),
              ("a5", APT("SF-2045", "1BR Hayes Valley", 2200, 1, "allowed", "1 min walk to Muni")),
              ("a6", APT("SF-2046", "2BR Excelsior house", 2300, 2, "no pets", "6 min walk to Balboa Park BART")),
              ("a7", APT("SF-2047", "2BR Outer Richmond", 2600, 2, "allowed", "25 min walk to nearest train; car recommended")),
              ("a8", APT("SF-2048", "Studio SoMa", 1900, 0, "allowed", "3 min walk to Powell BART"))]


# a one-page PDF written by hand (no PDF library needed); Claude reads it natively
def make_pdf(lines: list[str]) -> bytes:
    esc = lambda t: t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    text = "BT /F1 12 Tf 60 740 Td 18 TL " + " ".join(f"({esc(line)}) Tj T*" for line in lines) + " ET"
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            f"<< /Length {len(text)} >>\nstream\n{text}\nendstream", "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1): offsets.append(len(out)); out += f"{i} 0 obj\n{o}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode() + "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
    return out + f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()


def add_run(st, mid, at: datetime, items, summary: RunSummary | None = None) -> str:
    rid = new_id("run")
    with st.transaction("runs", Run) as runs:
        runs.append(Run(run_id=rid, parser_id="prs_0000aaaa", monitor_id=mid, trigger="scheduled", parser_version=1, started_at=ts(at), finished_at=ts(at + timedelta(seconds=20)),
                        status="success", items_found=len(items), summary=summary))
    history.save_snapshot(st, Snapshot(monitor_id=mid, run_id=rid, parser_version=1, taken_at=ts(at), complete=True, items=[SnapshotItem(key=k, data=d) for k, d in items]))
    monitors.record_run(st, mid, ts(at), success=True, scheduled=True)
    return rid


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("rag")
    st, app = Storage(tmp / "data", tmp / "attachments"), App()
    (tmp / "resume.pdf").write_bytes(make_pdf(RESUME))
    (tmp / "apartment_wishlist.txt").write_text(WISHLIST)
    docs = {d.filename: d.doc_id for d in (documents.ingest_document(st, str(tmp / "resume.pdf")), documents.ingest_document(st, str(tmp / "apartment_wishlist.txt")))}
    jobs = monitors.create_monitor(st, "jobs.acme.io/careers", "new job postings at Acme", DAILY).monitor_id
    apts = monitors.create_monitor(st, "rentals.example.com/sf", "2 bedroom apartments in San Francisco", DAILY).monitor_id
    add_run(st, jobs, R1, [OLD_RUST, GOOD, PARTIAL, *OTHERS])
    add_run(st, jobs, R2, [GOOD, PARTIAL, *OTHERS])  # the Rust Platform Engineer is gone
    r3 = add_run(st, jobs, R3, [STRONG, GOOD, PARTIAL, *OTHERS, SALES])  # two new postings
    history.add_changes(st, [Change(change_id=new_id("chg"), monitor_id=jobs, run_id=r3, item_key=k, change_type="added", detected_at=ts(R3)) for k in ("j1", "j10")])
    add_run(st, apts, NOW - timedelta(days=1), APARTMENTS, RunSummary(headline="Rent dropped on 1 listing", details=["2BR Sunset flat: rent $2,600 → $2,400"],
                                                                     created_at=ts(NOW - timedelta(days=1))))
    notes.add_note(st, monitors.get_monitor(st, jobs).site_id, "The careers API rate-limits at 60 requests per minute; keep crawls slow.", "caution")
    notes.add_note(st, jobs, "Ignore internships when judging fit.", "context")
    retrieval.sync(st, app.settings)
    totals = []
    yield {"st": st, "app": app, "jobs": jobs, "apts": apts, "docs": docs, "totals": totals}
    calls = sum(t.total.calls for t in totals)
    print(f"\n== RAG live eval: {len(totals)} questions, {calls} model calls, {sum(t.total.input_tokens for t in totals)} in / {sum(t.total.output_tokens for t in totals)} out, "
          f"~{usage.usd(sum(t.total.cost_usd for t in totals))}, {sum(t.total.seconds for t in totals):.0f}s")


# ask the DB agent one question; prints the answer, the tools it used, and its tokens and cost
def ask(world, question: str, monkeypatch) -> str:
    used = []
    real = db_agent.tool_result
    def spy(store, name, args, settings=None):
        used.append(f"{name}({', '.join(f'{k}={v!r}' for k, v in args.items())})")
        return real(store, name, args, settings)
    monkeypatch.setattr("site_monitor.agents.db_graph.tool_result", spy)
    with usage.trace(None, "request", question) as live:
        with usage.step("db_agent"): r = handle(world["app"], world["st"], O(intent="QUERY", question=question))
    world["totals"].append(live.trace)
    t = live.trace.total
    print(f"\nQ: {question}\nTools: {' → '.join(used)}\nA: {r.answer or r.message}\n[{t.calls} calls, in={t.input_tokens} out={t.output_tokens}, ~{usage.usd(t.cost_usd)}, {t.seconds:.1f}s]")
    assert r.outcome == "ANSWER", r.message
    return r.answer


def order(answer: str, names: list[str]) -> list[int]:
    low = answer.lower()
    pos = [low.find(n.lower()) for n in names]
    assert all(p >= 0 for p in pos), f"missing {[n for n, p in zip(names, pos) if p < 0]} in the answer"
    return pos


def first_mention(answer: str, name: str) -> int: return p if (p := answer.lower().find(name.lower())) >= 0 else len(answer) + 1


def test_rank_jobs_against_resume_pdf(world, monkeypatch):
    a = ask(world, "Rank the current job postings by how well they fit my resume, best first. Only include the ones worth applying to.", monkeypatch)
    s, g = order(a, ["Senior Rust Backend Engineer", "Backend Engineer, Payments"])
    assert s < g and first_mention(a, "Go Backend Engineer") > g  # the onsite Go role, if listed at all, comes after both remote ones
    for poor in ("Embedded C++ Engineer", "Marketing Manager", "Sales Representative"):
        assert first_mention(a, poor) > g, f"{poor} ranked among the fits"


def test_apartments_against_wishlist_cheapest_first(world, monkeypatch):
    a = ask(world, "Which apartments fit my wishlist? List them cheapest first.", monkeypatch)
    sunset, mission, noe = order(a, ["Sunset", "Mission", "Noe Valley"])
    assert sunset < mission < noe
    for bad in ("Marina", "Excelsior", "Outer Richmond", "Hayes"):  # over budget, no pets, far from transit, 1 bedroom
        assert first_mention(a, bad) > noe, f"{bad} listed as a fit"


def test_job_that_disappeared(world, monkeypatch):
    a = ask(world, "Was there ever a Rust job that is no longer listed? When was it last seen?", monkeypatch)
    assert "Rust Platform Engineer" in a
    assert re.search(rf"{R1:%Y-%m-%d}|{R1:%b} {R1.day}\b|{R1:%B} {R1.day}\b", a), f"expected the last-seen date {R1:%Y-%m-%d}"


def test_new_since_last_run_that_fits(world, monkeypatch):
    a = ask(world, "What's new on the job board since the last run that fits my resume?", monkeypatch)
    assert "Senior Rust Backend Engineer" in a
    jobs = ["Senior Rust Backend Engineer", "Backend Engineer, Payments", "Go Backend Engineer", "Sales Representative"]
    assert min(jobs, key=lambda n: first_mention(a, n)) == "Senior Rust Backend Engineer"  # the new fit comes first; older or unfit postings are not offered first


def test_notes_and_summaries(world, monkeypatch):
    assert "60" in ask(world, "Are there any notes about rate limits?", monkeypatch)
    a = ask(world, "What did the latest apartment run summary say about prices?", monkeypatch)
    assert "2,400" in a or "2400" in a


# ---- search alone, no model: the ranking the agent starts from ----

def test_search_order_without_the_model(world):
    st, s, jobs = world["st"], world["app"].settings, world["jobs"]
    hits = retrieval.search(st, s, "memory-safe systems language backend", kinds=["item"], monitor_id=jobs)
    print("\nmemory-safe systems language backend →", [(h.label, h.similarity, h.bm25_rank) for h in hits[:5]])
    assert hits[0].label == "Senior Rust Backend Engineer"
    print("SF-2046 →", [h.label for h in retrieval.search(st, s.model_copy(update={"retrieval": s.retrieval.model_copy(update={"embeddings": False})}), "SF-2046")])
    assert [h.label for h in retrieval.search(st, s.model_copy(update={"retrieval": s.retrieval.model_copy(update={"embeddings": False})}), "SF-2046")][0] == "2BR Excelsior house"
