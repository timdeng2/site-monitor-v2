import hashlib
import re
from collections import defaultdict

import numpy as np
import pytest

from site_monitor import retrieval
from site_monitor.db.storage import Storage

_results: dict[str, list[bool]] = defaultdict(list)
_live_site: dict[str, dict] = {}  # test → {"outcome", "stats"} for tests marked live_site


# a deterministic stand-in for the embedding model: words hash into buckets, and a few words share a "meaning" bucket so
# tests can check that search finds related text that shares no words with the query
class FakeEmbedder:
    name = "fake-embedder"
    GROUPS = {"rust": "systems", "memory": "systems", "safe": "systems", "latency": "systems", "systems": "systems", "dog": "pet", "cat": "pet", "pet": "pet", "pets": "pet"}

    def __init__(self): self.calls = 0

    def _vec(self, text: str) -> np.ndarray:
        v = np.zeros(64, dtype=np.float32)
        for w in re.findall(r"[a-z0-9]+", text.lower()):
            g = self.GROUPS.get(w)
            v[0 if g == "systems" else 1 if g == "pet" else 2 + int(hashlib.md5(w.encode()).hexdigest(), 16) % 62] += 3.0 if g else 1.0
        return v / max(float(np.linalg.norm(v)), 1e-9)

    def embed(self, texts): self.calls += len(texts); return np.array([self._vec(t) for t in texts])
    def embed_query(self, text): return self._vec(text)


# a fresh, empty store per test (files with special limits define their own)
@pytest.fixture
def st(tmp_path) -> Storage: return Storage(tmp_path / "data", tmp_path / "attachments")


# every test gets the fake embedder unless it is marked `model` (then the real fastembed model loads)
@pytest.fixture(autouse=True)
def _fake_embeddings(request, monkeypatch):
    if request.node.get_closest_marker("model"): yield None; return
    fake = FakeEmbedder()
    monkeypatch.setattr(retrieval, "get_embedder", lambda settings: fake if settings.retrieval.embeddings else None)
    yield fake


def pytest_addoption(parser):
    parser.addoption("--repeat", type=int, default=1, help="run each selected test N times and print a pass-rate summary")


# adds a run1..runN parameter to every test when --repeat > 1
def pytest_generate_tests(metafunc):
    if (n := metafunc.config.getoption("repeat")) > 1:
        metafunc.fixturenames.append("_repeat_run")
        metafunc.parametrize("_repeat_run", range(1, n + 1), ids=lambda i: f"run{i}")


def pytest_runtest_logreport(report):
    if report.when == "call" or (report.when == "setup" and report.outcome != "passed"):
        _results[re.sub(r"\[run\d+\]|(?<=\[)run\d+-|-run\d+(?=[\]-])", "", report.nodeid)].append(report.passed)
        if "live_site" in report.keywords: _live_site.setdefault(report.nodeid.split("::", 1)[-1], {"stats": {}})["outcome"] = report.outcome
    # stats recorded by fixtures arrive with the teardown report
    if "live_site" in report.keywords and (stats := dict(report.user_properties).get("stats")):
        _live_site.setdefault(report.nodeid.split("::", 1)[-1], {"outcome": "passed"})["stats"] = stats


def pytest_terminal_summary(terminalreporter, config):
    tr = terminalreporter
    if _live_site: _live_site_summary(tr)
    if config.getoption("repeat") <= 1 or not _results: return
    tr.section(f"pass rate over {config.getoption('repeat')} runs")
    for nodeid, runs in sorted(_results.items(), key=lambda kv: sum(kv[1]) / len(kv[1])):
        mark = "OK   " if all(runs) else "FLAKY" if any(runs) else "FAIL "
        tr.write_line(f"{mark} {sum(runs)}/{len(runs)}  {nodeid.split('::', 1)[-1].replace('[]', '')}")


# stats for live-site builds, and a warning when any failed: real websites change and block bots, so a failure is
# a signal to look, not proof that the parser agent is broken
def _live_site_summary(tr) -> None:
    tr.section("live-site parser builds")
    for name, entry in _live_site.items():
        s, outcome = entry.get("stats", {}), entry.get("outcome", "?")
        label = {"passed": "PASS", "failed": "FAIL", "skipped": "SKIP"}.get(outcome, outcome)
        if outcome == "skipped": tr.write_line(f"SKIP  {name}"); continue
        passed = outcome == "passed"
        if "cost_usd" in s:  # a usage-trace total (scenario steps, CLI walk-through)
            tr.write_line(f"{label}  {name} [{s.get('seconds', '?')}s] " + (f"{s['calls']} model call(s) ~${s['cost_usd']:.4f}" if s.get("calls") else f"~${s['cost_usd']:.4f}" if "calls" not in s else "no model calls"))
            continue
        tok = s.get("tokens", {})
        tr.write_line(f"{'PASS' if passed else 'FAIL'}  {name}: {s.get('outcome', '?')}, {s.get('items', '?')} items, {s.get('seconds', '?')}s, "
                      f"{s.get('turns', '?')} turns, tokens in={tok.get('input', '?')} cache_write={tok.get('cache_write', '?')} cache_read={tok.get('cache_read', '?')} out={tok.get('output', '?')}"
                      + (f", fetch_mode={s['fetch_mode']}" if s.get("fetch_mode") else ""))
    if failed := [n for n, e in _live_site.items() if e.get("outcome") == "failed"]:
        tr.write_line("")
        tr.write_line(f"WARNING: {len(failed)} live-site build(s) failed: {', '.join(failed)}", yellow=True, bold=True)
        tr.write_line("These tests depend on real websites. A failure can mean the site changed its layout or data, is blocking automated", yellow=True)
        tr.write_line("traffic, or the network is down; it does not by itself mean the parser agent is at fault. Check the failure details above.", yellow=True)
