import base64
import mimetypes
import shutil
from pathlib import Path


from site_monitor.db import sites
from site_monitor.db.models import Document
from site_monitor.db.storage import NotFound, Storage, StorageError, new_id, now

# documents are stored as-is and given whole to Claude, so only formats Claude reads natively are accepted
TEXT_SUFFIXES = {".txt", ".md", ".json", ".csv", ".tsv", ".yaml", ".yml", ".html", ".htm", ".xml", ".py", ".js", ".log", ".ini", ".toml"}
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}


# how the agent layer should send the file: "text", "pdf" or "image"
def content_kind(filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix in TEXT_SUFFIXES: return "text"
    if suffix == ".pdf": return "pdf"
    if suffix in IMAGE_TYPES: return "image"
    raise StorageError(f"{filename}: unsupported document type; save it as PDF, plain text or an image")


def list_documents(store: Storage, site_id: str | None = None, kind: str | None = None) -> list[Document]:
    return [d for d in store.read("documents", Document) if (site_id is None or d.site_id == site_id) and (kind is None or d.kind == kind)]


def get_document(store: Storage, doc_id: str) -> Document:
    for d in store.read("documents", Document):
        if d.doc_id == doc_id: return d
    raise NotFound(f"no document {doc_id}")


# copy into attachments/<doc_id>/<filename> unchanged, then register the metadata
def ingest_document(store: Storage, source_path: str, kind: str = "reference", site_url: str | None = None) -> Document:
    src = Path(source_path).expanduser()
    if not src.is_file(): raise StorageError(f"not a file: {source_path}")
    if (size := src.stat().st_size) > store.max_document_mb * 1024 * 1024: raise StorageError(f"{src.name} is larger than {store.max_document_mb} MB")
    content_kind(src.name)
    doc_id = new_id("doc")
    folder = store.attachment_path(doc_id)
    with store.lock():
        site_id = sites.get_or_create_site(store, site_url).site_id if site_url else None
        folder.mkdir(parents=True)
        try:
            shutil.copyfile(src, folder / src.name)
            doc = Document(doc_id=doc_id, filename=src.name, source_path=source_path, stored_path=f"{doc_id}/{src.name}", scope="site" if site_id else "general", site_id=site_id, kind=kind,
                           media_type=IMAGE_TYPES.get(src.suffix.lower()) or mimetypes.guess_type(src.name)[0] or "", size_bytes=size, added_at=now())
            with store.transaction("documents", Document) as docs: docs.append(doc)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
    return doc


# stored file, its media type and how to send it ("text", "pdf", "image"); the agent layer builds the API content block
def document_file(store: Storage, doc_id: str) -> tuple[Path, str, str]:
    doc = get_document(store, doc_id)
    path = store.attachment_path(doc.stored_path)
    if not path.is_file(): raise NotFound(f"file for {doc_id} is missing from attachments/")
    return path, doc.media_type, content_kind(doc.filename)


# the file as Claude API content blocks, unchanged: PDF as a document block, an image as an image block, text as a text document
def content_blocks(store: Storage, doc_id: str) -> list[dict]:
    path, media, kind = document_file(store, doc_id)
    name = get_document(store, doc_id).filename
    if kind == "pdf": return [{"type": "document", "title": name, "source": {"type": "base64", "media_type": "application/pdf", "data": base64.b64encode(path.read_bytes()).decode()}}]
    if kind == "image": return [{"type": "text", "text": f"Image: {name}"}, {"type": "image", "source": {"type": "base64", "media_type": media, "data": base64.b64encode(path.read_bytes()).decode()}}]
    return [{"type": "document", "title": name, "source": {"type": "text", "media_type": "text/plain", "data": path.read_text(encoding="utf-8", errors="replace")}}]


def delete_document(store: Storage, doc_id: str) -> Document:
    with store.lock():
        doc = get_document(store, doc_id)
        with store.transaction("documents", Document) as docs: docs[:] = [d for d in docs if d.doc_id != doc_id]
        shutil.rmtree(store.attachment_path(doc_id), ignore_errors=True)
        if doc.site_id: sites.delete_site_if_unused(store, doc.site_id)
    return doc
