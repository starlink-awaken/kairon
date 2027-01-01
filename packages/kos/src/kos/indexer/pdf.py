"""Local text-only PDF extraction contract shared by index writers and KEMS."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

PdfStatus = Literal[
    "success", "filename_only", "backend_unavailable", "no_text", "malformed", "io_error", "parser_error"
]


class PdfExtractionError(ValueError):
    """A PDF did not yield trustworthy text; callers must not publish a record."""

    def __init__(self, status: PdfStatus):
        self.status = status
        super().__init__(f"PDF extraction: {status}")


@dataclass(frozen=True)
class PdfExtraction:
    status: PdfStatus
    text: str = ""
    title: str = ""

    def require_text(self) -> str:
        if self.status not in ("success", "filename_only"):
            raise PdfExtractionError(self.status)
        return self.text


def extract_pdf(path: Path, *, filename_only: bool = False) -> PdfExtraction:
    """Parse the embedded text layer only; never implicitly fall back to a filename or OCR."""
    if filename_only:
        return PdfExtraction("filename_only", f"[pdf: {path.name}]", path.name)
    try:
        import fitz
    except (ImportError, OSError):
        return PdfExtraction("backend_unavailable")
    try:
        with fitz.open(str(path)) as doc:
            if not doc.is_pdf or doc.needs_pass:
                return PdfExtraction("malformed")
            text = "\n".join(page.get_text() for page in doc)[:8000]
            title = (doc.metadata or {}).get("title") or path.stem
    except (OSError, fitz.FileNotFoundError):
        return PdfExtraction("io_error")
    except fitz.FileDataError:
        return PdfExtraction("malformed")
    except Exception:
        return PdfExtraction("parser_error")
    if not text.strip():
        return PdfExtraction("no_text")
    return PdfExtraction("success", text, title)


def legacy_pdf_reason(body: str | None, metadata_json: str | None, filename: str) -> str | None:
    """Identify only recognizable historical degraded forms; never infer a successful parse."""
    import json

    try:
        metadata = json.loads(metadata_json or "{}")
    except (TypeError, ValueError):
        return "metadata_unreadable"
    if not isinstance(metadata, dict):
        return "metadata_unreadable"
    if metadata.get("extraction_status") in ("success", "filename_only"):
        return None
    text = body or ""
    if not text.strip():
        return "legacy_empty"
    if text.strip() == f"[pdf: {filename}]":
        return "legacy_placeholder"
    if text.lstrip().startswith("%PDF-"):
        return "legacy_binary"
    return None


def _retry_snapshot(conn, zone: str, relative_path: str, path: Path):
    """Bind one previously degraded auto-index row, fingerprint owner and FTS row."""
    import hashlib
    import json

    if (
        not path.is_absolute()
        or path.resolve() != path
        or not path.is_file()
        or path.stat().st_size > 100 * 1024 * 1024
    ):
        raise ValueError("a regular, non-symlink PDF no larger than 100MiB is required")
    canonical = f"kos::{zone}::{relative_path}"
    doc_id = hashlib.sha1(canonical.encode(), usedforsecurity=False).hexdigest()
    doc = conn.execute(
        "SELECT * FROM documents WHERE doc_id=? AND zone=? AND canonical_path=?",
        (doc_id, zone, canonical),
    ).fetchone()
    if not doc or doc["source"] != "auto-index" or doc["write_policy"] != "managed" or doc["owner"]:
        raise ValueError("legacy PDF requires an unambiguously managed auto-index record")
    reason = legacy_pdf_reason(doc["body"], doc["metadata_json"], path.name)
    if not reason or reason == "metadata_unreadable":
        raise ValueError("not an identifiable legacy PDF candidate")
    metadata = json.loads(doc["metadata_json"] or "{}")
    if metadata.get("source_path") and Path(metadata["source_path"]).resolve() != path:
        raise ValueError("stored source path does not match selected file")
    fps = conn.execute(
        "SELECT * FROM file_fingerprints WHERE canonical_path IN (?,?) ORDER BY canonical_path",
        (relative_path, canonical),
    ).fetchall()
    if len(fps) != 1 or fps[0]["zone"] != zone or str(fps[0]["file_format"]).lstrip(".").lower() != "pdf":
        raise ValueError("fingerprint owner is missing or ambiguous")
    fts_rows = conn.execute("SELECT * FROM documents_fts WHERE doc_id=?", (doc_id,)).fetchall()
    if len(fts_rows) != 1 or fts_rows[0]["canonical_path"] != canonical:
        raise ValueError("FTS ownership is missing or ambiguous")
    # Full source digest binds preview to exact source bytes; the persisted fingerprint
    # remains the native owner's original prefix+size scheme.
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    token = hashlib.sha256(
        json.dumps(
            [str(path), digest, dict(doc), dict(fps[0]), dict(fts_rows[0])],
            sort_keys=True,
            ensure_ascii=False,
        ).encode()
    ).hexdigest()
    return doc, fps[0], fts_rows[0], metadata, reason, digest, token


def selected_pdf_path(manifest: dict, zone: str, relative_path: str) -> Path:
    """Only accept a single existing regular PDF in an explicit authoritative zone."""
    rel = Path(relative_path)
    if (
        not relative_path
        or rel.is_absolute()
        or ".." in rel.parts
        or rel.as_posix() != relative_path
        or rel.suffix.lower() != ".pdf"
    ):
        raise ValueError("a normalized zone-relative PDF path is required")
    config = manifest.get("zones", {}).get(zone, {})
    if not config.get("authoritative") or not config.get("indexable") or not config.get("path"):
        raise ValueError("explicit authoritative indexable zone path is required")
    strategies = manifest.get("indexing", {}).get("indexingStrategies", {}).get(zone, {})
    strategy = next(
        (v for k, v in strategies.items() if relative_path.startswith(k)), strategies.get("default", "full_text")
    )
    if strategy != "full_text":
        raise ValueError("legacy repair requires an explicitly selected full-text policy")
    import fnmatch

    excludes = [*manifest.get("indexing", {}).get("excludePrefixes", []), *config.get("excludePrefixes", [])]
    patterns = config.get("filePatterns", [])
    if any(p.startswith(".") for p in rel.parts) or any(relative_path.startswith(prefix) for prefix in excludes):
        raise ValueError("PDF is excluded by indexing policy")
    if patterns and not any(
        fnmatch.fnmatch(relative_path, pattern) or fnmatch.fnmatch(rel.name, pattern) for pattern in patterns
    ):
        raise ValueError("PDF does not match configured file patterns")
    roots = [
        Path(config["path"]).expanduser().resolve(),
        *[Path(p).expanduser().resolve() for p in config.get("additionalPaths", [])],
    ]
    candidates = [root / rel for root in roots if (root / rel).is_file() and (root / rel).resolve() == root / rel]
    if len(candidates) != 1:
        raise ValueError("PDF source missing, symlinked, or ambiguous across roots")
    return candidates[0]


def preview_pdf_retry(database: Path, zone: str, relative_path: str, manifest: dict) -> dict[str, str]:
    """Prepare an operator confirmation token without mutating the database."""
    import sqlite3

    path = selected_pdf_path(manifest, zone, relative_path)
    conn = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        doc, fp, _, _, reason, digest, token = _retry_snapshot(conn, zone, relative_path, path)
        return {
            "doc_id": doc["doc_id"],
            "canonical_path": doc["canonical_path"],
            "reason": reason,
            "source_sha256": digest,
            "fingerprint_key": fp["canonical_path"],
            "confirmation_token": token,
        }
    finally:
        conn.close()


def retry_pdf(database: Path, zone: str, relative_path: str, manifest: dict, confirmation_token: str) -> dict[str, str]:
    """Offline-only targeted repair; stop writers before calling. Failures preserve every row."""
    import hashlib
    import json
    import sqlite3
    from datetime import datetime

    from kos.tokenize import fts_text

    path = selected_pdf_path(manifest, zone, relative_path)
    conn = sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        doc, fp, _, metadata, _, digest, token = _retry_snapshot(conn, zone, relative_path, path)
        if confirmation_token != token:
            raise ValueError("preview token mismatch; obtain a new read-only preview")
        extraction = extract_pdf(path)
        text = extraction.require_text()
        file_stat = path.stat()
        with path.open("rb") as stream:
            prefix = stream.read(65536)
            stream.seek(0)
            current_digest = hashlib.file_digest(stream, "sha256").hexdigest()
        final_stat = path.stat()
        if current_digest != digest or (
            final_stat.st_dev,
            final_stat.st_ino,
            final_stat.st_size,
            final_stat.st_mtime_ns,
            final_stat.st_ctime_ns,
        ) != (file_stat.st_dev, file_stat.st_ino, file_stat.st_size, file_stat.st_mtime_ns, file_stat.st_ctime_ns):
            raise ValueError("PDF changed during extraction; obtain a new preview")
        native_fingerprint = hashlib.sha256(prefix + str(file_stat.st_size).encode()).hexdigest()
        now = datetime.now().strftime("%Y%m%d%H%M%S")
        mtime = datetime.fromtimestamp(file_stat.st_mtime).strftime("%Y%m%d%H%M%S")
        body_size = len(text.encode("utf-8"))
        metadata["extraction_status"] = "success"
        conn.execute(
            "UPDATE documents SET title=?,body=?,metadata_json=?,file_size=?,file_mtime=?,updated_at=? WHERE doc_id=?",
            (extraction.title, text, json.dumps(metadata, ensure_ascii=False), body_size, mtime, now, doc["doc_id"]),
        )
        conn.execute(
            "UPDATE documents_fts SET title=?,body=? WHERE doc_id=?",
            (fts_text(extraction.title), fts_text(text), doc["doc_id"]),
        )
        # Native maintenance fingerprint size is extracted body; main stores source size.
        fp_size = body_size if fp["canonical_path"] == doc["canonical_path"] else file_stat.st_size
        conn.execute(
            "UPDATE file_fingerprints SET sha256_hash=?,file_size=?,file_mtime=?,last_indexed=?,absent_since=NULL WHERE canonical_path=? AND zone=?",
            (native_fingerprint, fp_size, mtime, now, fp["canonical_path"], zone),
        )
        conn.commit()
        return {"status": "success", "doc_id": doc["doc_id"], "source_sha256": digest}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
