import hashlib
import logging
import math
import os
import re
import shutil
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Protocol

import numpy as np
from pydantic import BaseModel

from site_monitor import usage
from site_monitor.agents.factory import ROOT
from site_monitor.db import history, monitors, parsers, sites
from site_monitor.db.models import Change, Run
from site_monitor.db.storage import Storage
from site_monitor.network_inspector import _word

# Search over what the monitors collect: every item a monitor has seen (kept after it disappears), notes and run summaries.
# Hybrid scoring: BM25 keywords + cosine similarity of local embeddings (fastembed), merged by reciprocal rank fusion.
# The index lives in data/index/ and is rebuilt from storage at any time; documents are not indexed (agents read them whole).

KINDS = ("item", "note", "run_summary")
RRF_K = 60
BM25_K1, BM25_B = 1.5, 0.75
LABEL_FIELDS = ("title", "name", "headline", "label", "subject")
STOP = {"the", "and", "for", "with", "that", "this", "are", "was", "were", "has", "have", "had", "any", "all", "from", "into", "about", "what", "which", "when", "who", "how",
        "there", "their", "them", "they", "you", "your", "our", "its", "but", "not", "can", "will", "would", "should", "does", "did", "been", "being", "also", "than", "then", "of",
        "to", "in", "on", "at", "by", "or", "an", "a", "is", "it", "as", "be", "do", "if", "so", "me", "my", "we", "us", "i"}
log = logging.getLogger("site_monitor")


class Chunk(BaseModel):
    chunk_id: str  # item:<monitor_id>:<key> | note:<target_id>:<n> | summary:<run_id>
    kind: str
    source_id: str  # the record it came from: monitor, note target, or run
    monitor_id: str | None = None
    label: str
    text: str
    at: str = ""  # first_seen for items, created_at otherwise; what `since` filters on
    meta: dict[str, Any] = {}
    content_hash: str
    has_vector: bool = False


class IndexFile(BaseModel):
    schema_version: int = 1
    model: str = ""  # embedding model the vectors came from
    vectors_file: str = ""  # vectors_<n>.npy, row-aligned with chunks
    chunks: list[Chunk] = []


class Hit(BaseModel):
    chunk_id: str
    kind: str
    source_id: str
    monitor_id: str | None
    label: str
    snippet: str
    score: float
    bm25_rank: int | None = None
    cosine_rank: int | None = None
    similarity: float | None = None
    meta: dict[str, Any] = {}


# ---- embeddings ----

class Embedder(Protocol):
    name: str
    def embed(self, texts: list[str]) -> np.ndarray: ...
    def embed_query(self, text: str) -> np.ndarray: ...


class FastEmbedder:
    def __init__(self, model: str, cache_dir: Path):
        from fastembed import TextEmbedding  # imported lazily: loading onnxruntime takes a moment
        self.name, self.model = model, TextEmbedding(model, cache_dir=str(cache_dir))

    def embed(self, texts: list[str]) -> np.ndarray: return _unit(np.array(list(self.model.embed(texts)), dtype=np.float32))
    def embed_query(self, text: str) -> np.ndarray: return _unit(np.array(list(self.model.query_embed([text])), dtype=np.float32))[0]


def _unit(v: np.ndarray) -> np.ndarray: return v / np.maximum(np.linalg.norm(v, axis=-1, keepdims=True), 1e-12)


_embedders: dict[str, Embedder | None] = {}
_embedders_lock = threading.Lock()
DEFAULT: Any = object()  # "use the configured embedder"


def model_cache(settings) -> Path:
    p = Path(settings.retrieval.model_cache).expanduser()
    return p if p.is_absolute() else ROOT / p


# the configured embedder, loaded once per process; None when turned off or it can't load (then search is keywords only)
def get_embedder(settings) -> Embedder | None:
    r = settings.retrieval
    if not r.embeddings: return None
    with _embedders_lock:
        if r.model not in _embedders:
            try: _embedders[r.model] = FastEmbedder(r.model, model_cache(settings))
            except Exception as e:
                log.warning(f"embedding model {r.model} could not load ({type(e).__name__}: {e}); search uses keywords only")
                _embedders[r.model] = None
        return _embedders[r.model]


# ---- index files (data/index/chunks.json + vectors_<n>.npy, written vectors first so chunks.json never points at a missing file) ----

def _dir(store: Storage) -> Path: return store.path("index")


def load(store: Storage) -> tuple[IndexFile, np.ndarray | None]:
    idx = store.read_file(_dir(store) / "chunks.json", IndexFile) or IndexFile()
    vecs = None
    if idx.vectors_file and (p := _dir(store) / idx.vectors_file).is_file():
        vecs = np.load(p)
        if vecs.ndim != 2 or len(vecs) != len(idx.chunks): vecs = None
    if vecs is None: idx.chunks = [c.model_copy(update={"has_vector": False}) for c in idx.chunks]
    return idx, vecs


def _save(store: Storage, idx: IndexFile, vecs: np.ndarray | None) -> None:
    d = _dir(store)
    d.mkdir(parents=True, exist_ok=True)
    with store.lock():
        idx.vectors_file = ""
        if vecs is not None and len(vecs):
            idx.vectors_file = f"vectors_{time.time_ns()}.npy"
            fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
            with os.fdopen(fd, "wb") as f: np.save(f, vecs)
            os.replace(tmp, d / idx.vectors_file)
        store.write_file(d / "chunks.json", idx)
        for old in d.glob("vectors_*.npy"):
            if old.name != idx.vectors_file: old.unlink(missing_ok=True)


# ---- what gets indexed ----

def _hash(text: str) -> str: return hashlib.sha1(text.encode()).hexdigest()[:16]


def _value(v: Any) -> str:
    if isinstance(v, list): return ", ".join(_value(x) for x in v)
    if isinstance(v, dict): return ", ".join(f"{k}: {_value(x)}" for k, x in v.items())
    return str(v)


def item_label(data: dict, key: str) -> str: return next((str(data[f]) for f in LABEL_FIELDS if data.get(f)), key)


def item_text(data: dict, key: str, limit: int) -> str:
    text = item_label(data, key) + "\n" + "; ".join(f"{k}: {_value(v)}" for k, v in data.items() if v not in (None, "", []))
    return text[:limit]


def _chunk(kind: str, cid: str, source_id: str, label: str, text: str, monitor_id: str | None = None, at: str = "", **meta) -> Chunk:
    return Chunk(chunk_id=cid, kind=kind, source_id=source_id, monitor_id=monitor_id, label=label[:200], text=text, at=at, meta=meta, content_hash=_hash(text))


# every item a monitor's kept snapshots show, merged with what the index already remembers (items stay after they disappear)
def _items(store: Storage, monitor_id: str, old: dict[str, Chunk], added: dict[str, str], limit: int) -> list[Chunk]:
    snaps = list(reversed(history.list_snapshots(store, monitor_id)))  # oldest first
    seen: dict[str, dict] = {}
    for s in snaps:
        for it in s.items:
            e = seen.setdefault(it.key, {"first": s.taken_at})
            e["data"], e["last"] = it.data, s.taken_at
    latest = snaps[-1] if snaps else None
    in_latest = {it.key for it in latest.items} if latest else set()
    out = {c.chunk_id: c for c in old.values() if c.kind == "item" and c.monitor_id == monitor_id}
    for key, e in seen.items():
        cid, prev = f"item:{monitor_id}:{key}", out.get(f"item:{monitor_id}:{key}")
        first = min(x for x in (e["first"], added.get(f"{monitor_id}:{key}"), prev and prev.meta.get("first_seen")) if x)
        last = max(x for x in (e["last"], prev and prev.meta.get("last_seen")) if x)
        out[cid] = _chunk("item", cid, monitor_id, item_label(e["data"], key), item_text(e["data"], key, limit), monitor_id, first, key=key, first_seen=first, last_seen=last,
                          present=prev.meta.get("present", True) if prev else True)
    for cid, c in out.items():
        key = c.meta["key"]
        present = True if key in in_latest else (False if latest and latest.complete else c.meta.get("present", True))  # a partial run proves nothing about absence
        if present != c.meta.get("present"): out[cid] = c.model_copy(update={"meta": {**c.meta, "present": present}})
    return list(out.values())


def _notes(store: Storage) -> list[Chunk]:
    out = []
    owners = [(s.site_id, "site", s.host, s.notes, None) for s in sites.list_sites(store)] + [(m.monitor_id, "monitor", m.objective, m.notes, m.monitor_id) for m in monitors.list_monitors(store)] \
        + [(p.parser_id, "parser", p.title, p.notes, None) for p in parsers.list_parsers(store)]
    for target, what, name, notes, mon in owners:
        for n, note in enumerate(notes):
            if note.superseded: continue
            out.append(_chunk("note", f"note:{target}:{n}", target, f"{what} note ({name})", note.text, mon, note.created_at, category=note.category, target=what))
    return out


def _summaries(store: Storage) -> list[Chunk]:
    out = []
    for r in store.read("runs", Run):
        if not r.summary: continue
        s = r.summary
        text = "\n".join([s.headline, *s.details, *(f"failure: {f}" for f in s.failures)])
        out.append(_chunk("run_summary", f"summary:{r.run_id}", r.run_id, f"run summary: {s.headline}", text, r.monitor_id, s.created_at, run_status=r.status, run_id=r.run_id))
    return out


# ---- sync: bring the index up to date with storage; only new or changed text is embedded ----

_sync_lock = threading.Lock()


class SyncStats(BaseModel):
    chunks: int = 0
    embedded: int = 0
    removed: int = 0
    written: bool = False


def sync(store: Storage, settings, monitor_id: str | None = None, embedder: Any = DEFAULT) -> SyncStats:
    with usage.step("retrieval"), _sync_lock:
        emb = get_embedder(settings) if embedder is DEFAULT else embedder
        model = (emb.name if emb else settings.retrieval.model) if settings.retrieval.embeddings else ""
        idx, vecs = load(store)
        old = {c.chunk_id: c for c in idx.chunks}
        rows = {c.chunk_id: i for i, c in enumerate(idx.chunks)}
        live = {m.monitor_id for m in monitors.list_monitors(store)}
        added: dict[str, str] = {}
        for ch in store.read("changes", Change):
            if ch.change_type == "added": added[f"{ch.monitor_id}:{ch.item_key}"] = min(ch.detected_at, added.get(f"{ch.monitor_id}:{ch.item_key}", ch.detected_at))
        fresh: list[Chunk] = []
        for mid in sorted(live):
            if monitor_id and mid != monitor_id: fresh += [c for c in old.values() if c.kind == "item" and c.monitor_id == mid]  # other monitors: unchanged
            else: fresh += _items(store, mid, old, added, settings.retrieval.item_chars)
        fresh += _notes(store) + _summaries(store)
        # reuse vectors for unchanged text from the same model; embed the rest when an embedder is available
        reuse = vecs is not None and idx.model == model and bool(model)
        keep = [reuse and (o := old.get(c.chunk_id)) is not None and o.content_hash == c.content_hash and o.has_vector for c in fresh]
        todo = [i for i, k in enumerate(keep) if not k] if emb and model else []
        new_vecs = emb.embed([fresh[i].text for i in todo]) if todo else None
        dims = new_vecs.shape[1] if new_vecs is not None else (vecs.shape[1] if reuse else 0)
        out_vecs = np.zeros((len(fresh), dims), dtype=np.float32) if dims else None
        for i, c in enumerate(fresh):
            if keep[i]: out_vecs[i], fresh[i] = vecs[rows[c.chunk_id]], c.model_copy(update={"has_vector": True})
        for j, i in enumerate(todo): out_vecs[i], fresh[i] = new_vecs[j], fresh[i].model_copy(update={"has_vector": True})
        stats = SyncStats(chunks=len(fresh), embedded=len(todo), removed=len(set(old) - {c.chunk_id for c in fresh}))
        unchanged = not todo and idx.model == model and [c.model_dump() for c in fresh] == [c.model_dump() for c in idx.chunks]
        if not unchanged:
            _save(store, IndexFile(model=model, chunks=fresh), out_vecs)
            stats.written = True
        return stats


def rebuild(store: Storage, settings, embedder: Any = DEFAULT) -> SyncStats:
    shutil.rmtree(_dir(store), ignore_errors=True)  # forgets items no snapshot still shows; their history is gone for good
    return sync(store, settings, embedder=embedder)


# ---- search ----

def tokens(text: str) -> list[str]:
    low = text.lower()
    out = re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)+", low)  # IDs like sf-2046 also count as one word
    for w in re.findall(r"[a-z0-9]+(?:\+\+|#)?", low):
        if w in STOP or (len(w) < 2 and not w.isdigit()): continue
        out.append(_word(w))  # plurals: jobs -> job
    return out


def bm25(query: list[str], docs: list[list[str]]) -> list[float]:
    if not docs: return []
    n, avg = len(docs), (sum(map(len, docs)) / len(docs)) or 1
    df = Counter(t for d in docs for t in set(d))
    out = []
    for d in docs:
        tf, s = Counter(d), 0.0
        for t in set(query):
            if t in tf: s += math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) * tf[t] * (BM25_K1 + 1) / (tf[t] + BM25_K1 * (1 - BM25_B + BM25_B * len(d) / avg))
        out.append(s)
    return out


def _keep(c: Chunk, kinds, monitor_id, include_removed, since) -> bool:
    return ((not kinds or c.kind in kinds) and (not monitor_id or c.monitor_id == monitor_id) and (include_removed or c.meta.get("present", True))
            and (not since or (c.at and c.at >= since)))


def search(store: Storage, settings, query: str, kinds: list[str] | None = None, monitor_id: str | None = None, include_removed: bool = False, since: str | None = None,
           k: int = 8, embedder: Any = DEFAULT, refresh: bool = True) -> list[Hit]:
    emb = get_embedder(settings) if embedder is DEFAULT else embedder
    if refresh: sync(store, settings, embedder=emb)
    with usage.step("retrieval"):
        idx, vecs = load(store)
        rows = [i for i, c in enumerate(idx.chunks) if _keep(c, kinds, monitor_id, include_removed, since)]
        if not rows or not query.strip(): return []
        scores = bm25(tokens(query), [tokens(idx.chunks[i].label + " " + idx.chunks[i].text) for i in rows])
        by_bm25 = [rows[j] for j in sorted(range(len(rows)), key=lambda j: -scores[j]) if scores[j] > 0]
        sims: dict[int, float] = {}
        if emb and vecs is not None and idx.model == emb.name:
            q = emb.embed_query(query)
            sims = {i: float(vecs[i] @ q) for i in rows if idx.chunks[i].has_vector}
        by_cos = [i for i in sorted(sims, key=lambda i: -sims[i]) if sims[i] >= settings.retrieval.min_similarity]
        rank_b, rank_c = {i: r for r, i in enumerate(by_bm25, 1)}, {i: r for r, i in enumerate(by_cos, 1)}
        fused = {i: sum(1 / (RRF_K + r[i]) for r in (rank_b, rank_c) if i in r) for i in set(rank_b) | set(rank_c)}
        hits = []
        for i in sorted(fused, key=lambda i: -fused[i])[:max(1, min(k, settings.retrieval.max_hits))]:
            c = idx.chunks[i]
            hits.append(Hit(chunk_id=c.chunk_id, kind=c.kind, source_id=c.source_id, monitor_id=c.monitor_id, label=c.label, snippet=c.text[:400], score=round(fused[i], 5),
                            bm25_rank=rank_b.get(i), cosine_rank=rank_c.get(i), similarity=round(sims[i], 3) if i in sims else None, meta=c.meta))
        return hits
