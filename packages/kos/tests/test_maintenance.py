"""Tests for KOS maintenance modules."""

import os
import sys
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent.parent
src_dir = SCRIPT_DIR / "src"
sys.path.insert(0, str(src_dir))

os.environ.setdefault("KOS_HOME", str(SCRIPT_DIR))


class TestIncrementalIndexer(unittest.TestCase):
    """Test the IncrementalIndexer class."""

    def test_import(self):
        from kos.maintenance.indexer import IncrementalIndexer

        self.assertTrue(callable(IncrementalIndexer))

    def test_creation(self):
        from kos.maintenance.indexer import IncrementalIndexer

        indexer = IncrementalIndexer()
        self.assertIsNotNone(indexer)
        indexer.close()

    def test_get_zones(self):
        from kos.maintenance.indexer import IncrementalIndexer

        indexer = IncrementalIndexer()
        zones = indexer._get_zones()
        self.assertIsInstance(zones, dict)
        self.assertGreater(len(zones), 0)
        indexer.close()

    def test_compute_hash(self):
        # Create a temp file
        import tempfile

        from kos.maintenance.indexer import IncrementalIndexer

        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write("Test content")
            f.flush()
            h = IncrementalIndexer._compute_hash(Path(f.name))
            self.assertIsInstance(h, str)
            self.assertEqual(len(h), 64)  # SHA-256 hex
            os.unlink(f.name)

    def test_match_pattern(self):
        from kos.maintenance.indexer import IncrementalIndexer

        self.assertTrue(IncrementalIndexer._match_pattern("test.md", "*.md"))
        self.assertTrue(IncrementalIndexer._match_pattern("test.txt", "*.txt"))
        self.assertFalse(IncrementalIndexer._match_pattern("test.md", "*.txt"))

    def test_extract_text(self):
        import tempfile

        from kos.maintenance.indexer import IncrementalIndexer

        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write("# Title\n\nBody content")
            f.flush()
            text = IncrementalIndexer._extract_text(Path(f.name))
            self.assertIn("Title", text)
            self.assertIn("Body content", text)
            os.unlink(f.name)

    def test_extract_title(self):
        from kos.maintenance.indexer import IncrementalIndexer

        self.assertEqual(IncrementalIndexer._extract_title("# My Title\n\nBody", "default"), "My Title")
        self.assertEqual(IncrementalIndexer._extract_title("No heading", "default"), "default")

    def test_context_manager(self):
        from kos.maintenance.indexer import IncrementalIndexer

        with IncrementalIndexer() as indexer:
            zones = indexer._get_zones()
            self.assertGreater(len(zones), 0)


class TestFileWatcher(unittest.TestCase):
    """Test the FileWatcher class."""

    def test_import(self):
        from kos.maintenance.watcher import FileWatcher

        self.assertTrue(callable(FileWatcher))

    def test_creation(self):
        from kos.maintenance.watcher import FileWatcher

        watcher = FileWatcher(poll_interval=10)
        self.assertIsNotNone(watcher)
        self.assertEqual(watcher.poll_interval, 10)
        watcher.stop()


class TestAlertService(unittest.TestCase):
    """Test the AlertService class."""

    def test_import(self):
        from kos.maintenance.alerts import AlertService

        self.assertTrue(callable(AlertService))

    def test_creation(self):
        from kos.maintenance.alerts import AlertService

        service = AlertService()
        self.assertIsNotNone(service)
        service.close()

    def test_checks_defined(self):
        from kos.maintenance.alerts import AlertService

        self.assertIn("index_integrity", AlertService.CHECKS)
        self.assertIn("vector_lag", AlertService.CHECKS)
        self.assertIn("search_latency", AlertService.CHECKS)
        self.assertIn("cache_hit_rate", AlertService.CHECKS)
        self.assertIn("orphan_entities", AlertService.CHECKS)
        self.assertIn("db_size", AlertService.CHECKS)

    def test_check_index_integrity(self):
        from kos.maintenance.alerts import AlertService

        service = AlertService()
        result = service._check_index_integrity(AlertService.CHECKS["index_integrity"])
        # Should return None if healthy
        self.assertIsNone(result)
        service.close()

    def test_check_orphan_entities(self):
        """受控库双分支: ≤阈值无告警; >阈值告警且计数正确 (值渲染路径曾 NameError)。"""
        import sqlite3
        import tempfile
        from pathlib import Path

        from kos.maintenance.alerts import AlertService

        with tempfile.TemporaryDirectory() as td:
            db_path = str(Path(td) / "alert-orphan-test.sqlite")
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE kos_entities (entity_id TEXT PRIMARY KEY, label TEXT);
                CREATE TABLE kos_entity_docs (entity_id TEXT, doc_id TEXT);
                """
            )
            # 阈下: 2 个孤立实体 + 1 个有文档关联的实体
            for i in range(2):
                conn.execute("INSERT INTO kos_entities VALUES (?, ?)", (f"P:orphan{i}", f"orphan{i}"))
            conn.execute("INSERT INTO kos_entities VALUES ('P:linked', 'linked')")
            conn.execute("INSERT INTO kos_entity_docs VALUES ('P:linked', 'doc-1')")
            conn.commit()
            conn.close()

            config = dict(AlertService.CHECKS["orphan_entities"])
            service = AlertService(db_path=db_path)
            self.assertIsNone(service._check_orphan_entities(config))
            service.close()

            # 超阈: 补至 60 个孤立实体 → 告警触发, 计数与消息渲染正确
            conn = sqlite3.connect(db_path)
            for i in range(2, 60):
                conn.execute("INSERT INTO kos_entities VALUES (?, ?)", (f"P:orphan{i}", f"orphan{i}"))
            conn.commit()
            conn.close()

            service = AlertService(db_path=db_path)
            alert = service._check_orphan_entities(config)
            self.assertIsNotNone(alert)
            self.assertEqual(alert["value"], 60)
            self.assertIn("60 entities without document links", alert["message"])
            service.close()

    def test_check_all(self):
        from kos.maintenance.alerts import AlertService

        service = AlertService()
        results = service.check_all()
        self.assertIn("timestamp", results)
        self.assertIn("alerts", results)
        self.assertIn("healthy", results)
        self.assertIsInstance(results["alerts"], list)
        service.close()


if __name__ == "__main__":
    unittest.main()
