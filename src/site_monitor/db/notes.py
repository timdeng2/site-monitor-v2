from site_monitor.db import parsers
from site_monitor.db.models import Monitor, Note, Site
from site_monitor.db.storage import NotFound, Storage, StorageError, now

# notes live inline on sites, monitors and parsers; the target is chosen by its id prefix


def _check(store: Storage, notes: list[Note], text: str) -> None:
    if not text.strip(): raise StorageError("note text is empty")
    if len(text) > store.max_note_chars: raise StorageError(f"note is longer than {store.max_note_chars} characters; put long guidance in a document")
    if len(notes) >= store.max_notes: raise StorageError(f"record already has {store.max_notes} notes")


# apply fn to the notes list of one record and save it
def _edit(store: Storage, target_id: str, fn) -> list[Note]:
    with store.lock():
        if target_id.startswith("prs_"):
            meta = parsers.get_parser(store, target_id)
            meta.notes = fn(list(meta.notes))
            parsers.save_parser(store, meta)
            return meta.notes
        name, model, key = ("sites", Site, "site_id") if target_id.startswith("site_") else ("monitors", Monitor, "monitor_id") if target_id.startswith("mon_") else (None, None, None)
        if name is None: raise StorageError(f"notes can only be added to a site, monitor or parser, not {target_id!r}")
        with store.transaction(name, model) as records:
            rec = next((r for r in records if getattr(r, key) == target_id), None)
            if rec is None: raise NotFound(f"no {name[:-1]} {target_id}")
            rec.notes = fn(list(rec.notes))
            return rec.notes


def get_notes(store: Storage, target_id: str, include_superseded: bool = False) -> list[Note]:
    return [n for n in _read(store, target_id) if include_superseded or not n.superseded]


def _read(store: Storage, target_id: str) -> list[Note]:
    from site_monitor.db import monitors, sites
    if target_id.startswith("prs_"): return parsers.get_parser(store, target_id).notes
    if target_id.startswith("site_"): return sites.get_site(store, target_id).notes
    if target_id.startswith("mon_"): return monitors.get_monitor(store, target_id).notes
    raise StorageError(f"notes can only be read from a site, monitor or parser, not {target_id!r}")


def add_note(store: Storage, target_id: str, text: str, category: str = "context", parser_version: int | None = None) -> Note:
    note = Note(text=text.strip(), category=category, parser_version=parser_version, created_at=now())
    def append(notes):
        _check(store, notes, note.text)
        return [*notes, note]
    _edit(store, target_id, append)
    return note


# notes are never deleted; outdated ones are marked superseded (index as returned with include_superseded=True)
def supersede_note(store: Storage, target_id: str, index: int) -> Note:
    def mark(notes):
        if not 0 <= index < len(notes): raise NotFound(f"{target_id} has no note {index}")
        notes[index] = notes[index].model_copy(update={"superseded": True})
        return notes
    return _edit(store, target_id, mark)[index]
