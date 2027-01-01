"""PDF contract regression against isolated synthetic files and database."""

import builtins
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fitz
from kos.indexer.engine import KosIndexer
from kos.indexer.pdf import PdfExtractionError, extract_pdf, preview_pdf_retry, retry_pdf, selected_pdf_path
from kos.kems import ImportPolicy, analyze_policy_file, import_document
from kos.maintenance.indexer import IncrementalIndexer
from kos.tokenize import fts_query


def make_pdf(path: Path, text: str) -> None:
    with fitz.open() as doc:
        doc.new_page().insert_text((72, 100), text, fontname="china-s")
        doc.save(path)


def unavailable_import():
    real_import = builtins.__import__

    def controlled(name, *args, **kwargs):
        if name == "fitz":
            raise ImportError("fixture unavailable")
        return real_import(name, *args, **kwargs)

    return patch("builtins.__import__", controlled)


class TestPDFExtractionContract(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "opaque.pdf"
        self.phrase = "星河纸鸢验证"
        make_pdf(self.path, self.phrase)

    def test_outcomes_and_text_only(self):
        self.assertIn(self.phrase, extract_pdf(self.path).text)
        with unavailable_import():
            self.assertEqual(extract_pdf(self.path).status, "backend_unavailable")
            self.assertEqual(extract_pdf(self.path, filename_only=True).status, "filename_only")
        with fitz.open() as doc:
            doc.new_page()
            doc.save(self.root / "blank.pdf")
        self.assertEqual(extract_pdf(self.root / "blank.pdf").status, "no_text")
        malformed = self.root / "malformed.pdf"
        malformed.write_bytes(b"%PDF-1.7\nsynthetic malformed")
        self.assertEqual(extract_pdf(malformed).status, "malformed")
        self.assertEqual(extract_pdf(self.root / "missing.pdf").status, "io_error")

    def test_main_failure_preserves_good_body_fingerprint_and_fts(self):
        idx = KosIndexer()
        idx.db_path = self.root / "index.sqlite"
        with idx._connect() as conn:
            idx._init_schema(conn)
            conn.commit()
            success = idx._process_file("opaque.pdf", self.path, "fixture", "full_text")
            idx._batch_write(conn, [success])
            old = conn.execute("SELECT * FROM documents").fetchone()
            old_fp = conn.execute("SELECT * FROM file_fingerprints").fetchone()
            self.path.unlink()
            make_pdf(self.path, "变更后的新正文")
            with unavailable_import():
                failed = idx._process_file("opaque.pdf", self.path, "fixture", "full_text", old_fp["sha256_hash"])
            self.assertEqual(failed["action"], "error")
            self.assertEqual(tuple(conn.execute("SELECT * FROM documents").fetchone()), tuple(old))
            self.assertEqual(tuple(conn.execute("SELECT * FROM file_fingerprints").fetchone()), tuple(old_fp))
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM documents_fts WHERE documents_fts MATCH ?", (fts_query(self.phrase),)
                ).fetchone()[0],
                1,
            )
        conn.close()

    def test_new_pdf_failure_has_no_pending_record_and_kems_rejects(self):
        idx = KosIndexer()
        with unavailable_import():
            failure = idx._process_file("opaque.pdf", self.path, "fixture", "full_text")
            self.assertEqual(failure["action"], "error")
            self.assertNotIn("fingerprint", failure)
            with self.assertRaises(PdfExtractionError):
                import_document(self.path, ImportPolicy(self.root))
            with self.assertRaises(PdfExtractionError):
                analyze_policy_file(self.path)
        self.assertIn(self.phrase, import_document(self.path, ImportPolicy(self.root)).content)
        self.assertIn(self.phrase, analyze_policy_file(self.path).title)

    def test_main_filename_only_explicit(self):
        idx = KosIndexer()
        with unavailable_import():
            result = idx._process_file("opaque.pdf", self.path, "fixture", "filename_only")
        self.assertEqual(result["action"], "added")
        self.assertEqual(json.loads(result["doc"]["metadata_json"])["extraction_status"], "filename_only")

    def test_maintenance_failure_preserves_old_data_and_scan_reports_error(self):
        main = KosIndexer()
        main.db_path = self.root / "index.sqlite"
        with main._connect() as conn:
            main._init_schema(conn)
            conn.commit()
        conn.close()
        idx = IncrementalIndexer(db_path=str(main.db_path))
        self.addCleanup(idx.close)
        config = {"path": str(self.root), "filePatterns": ["*.pdf"]}
        with patch("kos.config.get_workspace_manifest", return_value={}):
            self.assertEqual(idx._scan_zone("fixture", config)["added"], 1)
            old = tuple(idx.conn.execute("SELECT * FROM documents").fetchone())
            old_fp = tuple(idx.conn.execute("SELECT * FROM file_fingerprints").fetchone())
            self.path.unlink()
            make_pdf(self.path, "不同的正文")
            with unavailable_import():
                report = idx._scan_zone("fixture", config)
            self.assertEqual(report["errors"], 1)
            self.assertEqual(report["updated"], 0)
            self.assertEqual(tuple(idx.conn.execute("SELECT * FROM documents").fetchone()), old)
            self.assertEqual(tuple(idx.conn.execute("SELECT * FROM file_fingerprints").fetchone()), old_fp)
            self.assertEqual(idx._scan_zone("fixture", config)["updated"], 1)
            self.assertIn("不同", idx.conn.execute("SELECT body FROM documents").fetchone()[0])

    def test_legacy_preview_and_targeted_retry_preserves_other_rows_and_rejects_failure(self):
        idx = KosIndexer()
        idx.db_path = self.root / "index.sqlite"
        conn = idx._connect()
        idx._init_schema(conn)
        conn.commit()
        result = idx._process_file("opaque.pdf", self.path, "fixture", "filename_only")
        result["doc"]["metadata_json"] = "{}"  # Simulate historical ambiguous placeholder.
        idx._batch_write(conn, [result])
        old = tuple(conn.execute("SELECT * FROM documents").fetchone())
        old_fp = tuple(conn.execute("SELECT * FROM file_fingerprints").fetchone())
        manifest = {"zones": {"fixture": {"path": str(self.root), "authoritative": True, "indexable": True}}}
        self.assertEqual(selected_pdf_path(manifest, "fixture", "opaque.pdf"), self.path)
        preview = preview_pdf_retry(Path(idx.db_path), "fixture", "opaque.pdf", manifest)
        self.assertEqual(preview["reason"], "legacy_placeholder")
        self.assertEqual(tuple(conn.execute("SELECT * FROM documents").fetchone()), old)
        token = preview["confirmation_token"]
        with self.assertRaises(ValueError):
            retry_pdf(Path(idx.db_path), "fixture", "opaque.pdf", manifest, "wrong-token")
        with unavailable_import(), self.assertRaises(PdfExtractionError):
            retry_pdf(Path(idx.db_path), "fixture", "opaque.pdf", manifest, token)
        self.assertEqual(tuple(conn.execute("SELECT * FROM documents").fetchone()), old)
        self.assertEqual(tuple(conn.execute("SELECT * FROM file_fingerprints").fetchone()), old_fp)
        self.assertEqual(retry_pdf(Path(idx.db_path), "fixture", "opaque.pdf", manifest, token)["status"], "success")
        self.assertIn(self.phrase, conn.execute("SELECT body FROM documents").fetchone()[0])
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM documents_fts WHERE documents_fts MATCH ?", (fts_query(self.phrase),)
            ).fetchone()[0],
            1,
        )
        with self.assertRaises(ValueError):
            retry_pdf(Path(idx.db_path), "fixture", "opaque.pdf", manifest, token)
        conn.close()

    def test_legacy_preview_rejects_ambiguous_fingerprint(self):
        idx = KosIndexer()
        idx.db_path = self.root / "index.sqlite"
        conn = idx._connect()
        idx._init_schema(conn)
        conn.commit()
        result = idx._process_file("opaque.pdf", self.path, "fixture", "filename_only")
        result["doc"]["metadata_json"] = "{}"
        idx._batch_write(conn, [result])
        conn.execute(
            "INSERT INTO file_fingerprints SELECT ?,zone,sha256_hash,file_size,file_mtime,last_indexed,absent_since,file_format FROM file_fingerprints",
            ("kos::fixture::opaque.pdf",),
        )
        conn.commit()
        manifest = {"zones": {"fixture": {"path": str(self.root), "authoritative": True, "indexable": True}}}
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            preview_pdf_retry(Path(idx.db_path), "fixture", "opaque.pdf", manifest)
        conn.close()

    def test_ordinary_scan_holds_legacy_and_preview_repairs_maintenance_owner(self):
        main = KosIndexer()
        main.db_path = self.root / "index.sqlite"
        main.manifest = {
            "zones": {
                "fixture": {"path": str(self.root), "authoritative": True, "indexable": True, "filePatterns": ["*.pdf"]}
            }
        }
        with main._connect() as conn:
            main._init_schema(conn)
            conn.commit()
        conn.close()
        idx = IncrementalIndexer(db_path=str(main.db_path))
        self.addCleanup(idx.close)
        idx._index_document(self.path, "fixture", "opaque.pdf", "old", "20260101000000", strategy="filename_only")
        idx.conn.execute("UPDATE documents SET metadata_json='{}'")
        idx.conn.commit()
        old = tuple(idx.conn.execute("SELECT * FROM documents").fetchone())
        config = main.manifest["zones"]["fixture"]
        with patch("kos.config.get_workspace_manifest", return_value=main.manifest):
            self.assertEqual(idx._scan_zone("fixture", config)["legacy_pdf_review"], 1)
        with patch("kos.indexer.engine.check_handler_deps", return_value={}):
            self.assertEqual(main.index(jobs=1)["stats"]["legacy_pdf_review"], 1)
        self.assertEqual(tuple(idx.conn.execute("SELECT * FROM documents").fetchone()), old)
        preview = preview_pdf_retry(Path(main.db_path), "fixture", "opaque.pdf", main.manifest)
        self.assertEqual(preview["fingerprint_key"], "kos::fixture::opaque.pdf")
        self.path.unlink()
        make_pdf(self.path, "另一个正文")
        with self.assertRaisesRegex(ValueError, "token mismatch"):
            retry_pdf(Path(main.db_path), "fixture", "opaque.pdf", main.manifest, preview["confirmation_token"])
        token = preview_pdf_retry(Path(main.db_path), "fixture", "opaque.pdf", main.manifest)["confirmation_token"]
        self.assertEqual(
            retry_pdf(Path(main.db_path), "fixture", "opaque.pdf", main.manifest, token)["status"], "success"
        )
        self.assertIn("另一个正文", idx.conn.execute("SELECT body FROM documents").fetchone()[0])
