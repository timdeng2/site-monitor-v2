import json
import os
import re
import secrets
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

SCHEMA_VERSION = 1
COLLECTIONS = ("sites", "monitors", "runs", "changes", "documents", "usage")
ID_PREFIXES = ("site", "mon", "prs", "run", "chg", "doc", "trc")
ID_RE = re.compile(rf"^({'|'.join(ID_PREFIXES)})_[0-9a-f]{{8}}$")


class StorageError(Exception): pass
class CorruptFileError(StorageError): pass
class LockTimeout(StorageError): pass
class NotFound(StorageError): pass
class InUse(StorageError): pass


def new_id(prefix: str) -> str:
    if prefix not in ID_PREFIXES: raise ValueError(f"unknown id prefix: {prefix}")
    return f"{prefix}_{secrets.token_hex(4)}"


def is_valid_id(value: str, prefix: str | None = None) -> bool:
    return bool(ID_RE.match(value)) and (prefix is None or value.startswith(f"{prefix}_"))


def now() -> str: return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(value: str) -> datetime: return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


# write to a temp file in the same folder, then replace, so a crash never leaves a half-written file
def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, data: Any) -> None: atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def read_json(path: Path) -> Any:
    try: text = path.read_text(encoding="utf-8")
    except FileNotFoundError: return None
    if not text.strip(): return None
    try: return json.loads(text)
    except json.JSONDecodeError as e: raise CorruptFileError(f"{path} is not valid JSON ({e}); fix or restore it, it was not overwritten") from e


class Storage:
    def __init__(self, data_dir: Path, attachments_dir: Path | None = None, *, lock_timeout_seconds: float = 10, lock_stale_seconds: float = 120,
                 max_notes: int = 50, max_note_chars: int = 500, keep_runs: int = 100, keep_snapshots: int = 10, keep_traces: int = 500, max_trace_events: int = 200, max_document_mb: float = 10, timezone: str = "UTC"):
        self.root = Path(data_dir).resolve()
        self.attachments_root = Path(attachments_dir).resolve() if attachments_dir else self.root.parent / "attachments"
        self.lock_path = self.root / ".lock"
        self.lock_timeout, self.lock_stale = lock_timeout_seconds, lock_stale_seconds
        self.max_notes, self.max_note_chars = max_notes, max_note_chars
        self.keep_runs, self.keep_snapshots, self.keep_traces, self.max_trace_events, self.max_document_mb, self.timezone = keep_runs, keep_snapshots, keep_traces, max_trace_events, max_document_mb, timezone
        self._depth, self._guard = 0, threading.RLock()

    @classmethod
    def from_settings(cls, settings) -> "Storage":
        s = settings.storage
        return cls(settings.paths.data_dir, settings.paths.attachments_dir, lock_timeout_seconds=s.lock_timeout_seconds, lock_stale_seconds=s.lock_stale_seconds, max_notes=s.max_notes_per_record,
                   max_note_chars=s.max_note_chars, keep_runs=s.keep_runs, keep_snapshots=s.keep_snapshots, keep_traces=s.keep_traces, max_trace_events=s.max_trace_events, max_document_mb=s.max_document_size_mb, timezone=settings.scheduler.timezone)

    # resolve a path inside data/ and refuse anything that escapes it
    def path(self, *parts: str) -> Path:
        p = self.root.joinpath(*parts).resolve()
        if p != self.root and self.root not in p.parents: raise StorageError(f"path escapes the data folder: {'/'.join(parts)}")
        return p

    # same check for attachments/
    def attachment_path(self, *parts: str) -> Path:
        p = self.attachments_root.joinpath(*parts).resolve()
        if p != self.attachments_root and self.attachments_root not in p.parents: raise StorageError(f"path escapes the attachments folder: {'/'.join(parts)}")
        return p

    def collection_path(self, name: str) -> Path:
        if name not in COLLECTIONS: raise StorageError(f"unknown collection: {name}")
        return self.path(f"{name}.json")

    # cross-process lock via exclusive file creation; reentrant within one Storage object
    @contextmanager
    def lock(self) -> Iterator[None]:
        with self._guard:
            if self._depth == 0: self._acquire()
            self._depth += 1
            try: yield
            finally:
                self._depth -= 1
                if self._depth == 0: self.lock_path.unlink(missing_ok=True)

    def _acquire(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.lock_timeout
        while True:
            try:
                fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w") as f: f.write(f"{os.getpid()} {now()}\n")
                return
            except FileExistsError:
                try:
                    if time.time() - self.lock_path.stat().st_mtime > self.lock_stale: self.lock_path.unlink(missing_ok=True); continue
                except FileNotFoundError: continue
                if time.monotonic() > deadline: raise LockTimeout(f"could not get {self.lock_path} within {self.lock_timeout}s; another process is writing (delete the file if it is left over)")
                time.sleep(0.05)

    def load(self, name: str) -> list[dict]:
        data = read_json(path := self.collection_path(name))
        if data is None: return []
        if not isinstance(data, dict) or not isinstance(data.get("items"), list): raise CorruptFileError(f"{path} must be {{\"schema_version\": N, \"items\": [...]}}")
        if (v := data.get("schema_version")) != SCHEMA_VERSION: raise StorageError(f"{path} has schema_version {v}; this code supports {SCHEMA_VERSION}")
        return data["items"]

    def save(self, name: str, items: list[dict]) -> None:
        with self.lock(): atomic_write_json(self.collection_path(name), {"schema_version": SCHEMA_VERSION, "items": items})

    def read[T: BaseModel](self, name: str, model: type[T]) -> list[T]:
        return [model.model_validate(item) for item in self.load(name)]

    def write(self, name: str, records: list[BaseModel]) -> None:
        self.save(name, [r.model_dump(mode="json") for r in records])

    # lock, load as models, let the caller change the list, save only if no error was raised
    @contextmanager
    def transaction[T: BaseModel](self, name: str, model: type[T]) -> Iterator[list[T]]:
        with self.lock():
            records = self.read(name, model)
            yield records
            self.write(name, records)

    # single-record JSON files such as parsers/<id>/meta.json and history snapshots
    def read_file[T: BaseModel](self, path: Path, model: type[T]) -> T | None:
        data = read_json(path)
        return None if data is None else model.model_validate(data)

    def write_file(self, path: Path, record: BaseModel) -> None:
        with self.lock(): atomic_write_json(path, record.model_dump(mode="json"))
