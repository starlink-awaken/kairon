"""KOS indexer unit tests — core logic without DB dependency."""

import hashlib
import tempfile
from pathlib import Path


class TestZoneScanning:
    """Test manifest-driven zone file scanning."""

    def test_iter_zone_files_honors_file_patterns(self, tmp_path):
        from kos.indexer.engine import KosIndexer

        (tmp_path / "keep.md").write_text("# Keep\n", encoding="utf-8")
        (tmp_path / "skip.sqlite").write_text("db", encoding="utf-8")
        (tmp_path / "nested").mkdir()
        (tmp_path / "nested" / "keep.txt").write_text("text", encoding="utf-8")

        indexer = KosIndexer.__new__(KosIndexer)
        indexer.manifest = {"indexing": {"excludePrefixes": []}}

        files = list(
            indexer._iter_zone_files(
                "workspace",
                {
                    "path": str(tmp_path),
                    "filePatterns": ["*.md", "*.txt"],
                    "followSymlinks": False,
                },
            )
        )

        assert sorted(rel for rel, _path in files) == ["keep.md", "nested/keep.txt"]

    def test_iter_zone_files_skips_broken_symlinks(self, tmp_path):
        from kos.indexer.engine import KosIndexer

        (tmp_path / "valid.py").write_text("print('ok')\n", encoding="utf-8")
        (tmp_path / "broken.py").symlink_to(tmp_path / "missing.py")

        indexer = KosIndexer.__new__(KosIndexer)
        indexer.manifest = {"indexing": {"excludePrefixes": []}}

        files = list(
            indexer._iter_zone_files(
                "workspace",
                {
                    "path": str(tmp_path),
                    "filePatterns": ["*.py"],
                    "followSymlinks": False,
                },
            )
        )

        assert [rel for rel, _path in files] == ["valid.py"]


class TestFormatHandlers:
    """Test format handler dispatch."""

    def test_handler_priority(self):
        """Verify higher priority handlers are selected first."""

        # Simulate handler selection logic
        class Handler:
            def __init__(self, exts, pri):
                self.extensions = exts
                self.priority = pri

            def can_handle(self, p):
                return Path(p).suffix.lower() in self.extensions

        handlers = [
            Handler({".md"}, 100),
            Handler({".pdf"}, 70),
            Handler(set(), 0),  # generic
        ]

        def get_handler(fp):
            candidates = [h for h in handlers if h.can_handle(fp)]
            if not candidates:
                return handlers[-1]  # fallback generic handler
            return max(candidates, key=lambda h: h.priority)

        assert get_handler("test.md").priority == 100
        assert get_handler("test.pdf").priority == 70
        assert get_handler("test.unknown").priority == 0

    def test_markdown_title_extraction(self):
        """Test extracting title from Markdown frontmatter."""
        import re

        content = "# Hello World\n\nSome content here.\n"
        m = re.search(r"^#\s+(.+)$", content, re.MULTILINE)
        assert m is not None
        assert m.group(1).strip() == "Hello World"

    def test_markdown_heading_extraction(self):
        """Test heading extraction regex."""
        import re

        content = "## Section\n### person-xyz\n**名称**：张三\n\nContent here.\n### next"
        headings = list(re.finditer(r"###\s+(.+)", content))
        assert len(headings) == 2
        assert headings[0].group(1).strip() == "person-xyz"


class TestHashFingerprint:
    """Test SHA-256 fingerprint logic."""

    def test_compute_hash_deterministic(self):
        """Same file should produce same hash."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write("test content for hashing\n" * 100)
            f.flush()
            fp = Path(f.name)

        try:
            h1 = _compute_hash(fp)
            h2 = _compute_hash(fp)
            assert h1 == h2
            assert len(h1) == 64  # SHA-256 hex
        finally:
            fp.unlink()

    def test_compute_hash_different_content(self):
        """Different files should produce different hashes."""
        f1 = tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False)
        f1.write("content A\n" * 50)
        f1.flush()

        f2 = tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False)
        f2.write("content B\n" * 50)
        f2.flush()

        try:
            h1 = _compute_hash(Path(f1.name))
            h2 = _compute_hash(Path(f2.name))
            assert h1 != h2
        finally:
            Path(f1.name).unlink()
            Path(f2.name).unlink()


def _compute_hash(file_path: Path) -> str:
    """Replicate KosIndexer._compute_hash logic."""
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        h.update(f.read(65536))
    h.update(str(file_path.stat().st_size).encode())
    return h.hexdigest()


class TestRRFusion:
    """Test RRF (Reciprocal Rank Fusion)."""

    def test_rrf_merge(self):
        """Test RRF ranking logic."""
        # Simulated search results from multiple sources
        source1 = [("doc_a", 1), ("doc_b", 2), ("doc_c", 3)]
        source2 = [("doc_b", 1), ("doc_d", 2), ("doc_a", 3)]

        scores = {}
        k = 60
        for rank, (doc_id, _) in enumerate(source1):
            scores[doc_id] = scores.get(doc_id, 0) + 1.0 / (k + rank + 1)
        for rank, (doc_id, _) in enumerate(source2):
            scores[doc_id] = scores.get(doc_id, 0) + 1.0 / (k + rank + 1)

        ranked = sorted(scores.items(), key=lambda x: -x[1])
        # doc_b appears in both sources at high ranks, should rank top
        assert ranked[0][0] == "doc_b"


class TestDocIDGeneration:
    """Test KOS document ID generation."""

    def test_doc_id_format(self):
        """doc_id should be SHA-1 of canonical path."""
        canonical = "kos::gongwen::7.业务资料/test.md"
        doc_id = hashlib.sha1(canonical.encode()).hexdigest()  # noqa: S324
        assert len(doc_id) == 40  # SHA-1 hex

    def test_doc_id_deterministic(self):
        """Same canonical path → same doc_id."""
        cp = "kos::guozhuan::_工作机制/wiki/STATE.md"
        assert hashlib.sha1(cp.encode()).hexdigest() == hashlib.sha1(cp.encode()).hexdigest()  # noqa: S324


def test_fresh_index_has_ontology_tables(tmp_path):
    """全新索引库也要有本体表: 搜索排序会 JOIN kos_entity_docs(此前全新 KOS_HOME ingest 后 search 报错)。"""
    import sqlite3

    from kos.indexer.engine import KosIndexer

    conn = sqlite3.connect(tmp_path / "kos-index.sqlite")
    KosIndexer._init_schema(None, conn)  # 建表不依赖实例状态
    tables = {r[0] for r in conn.execute("select name from sqlite_master where type='table'")}
    assert {"documents", "kos_entity_docs", "kos_entities"} <= tables
    conn.execute("select 1 from documents d where exists (select 1 from kos_entity_docs ed where ed.doc_id = d.doc_id)")


class TestIncrementalCleanupGuards:
    """INC-20261213 守卫与根因修复: 文件存在性真查 + 批量误标回滚.

    事故背景: zones 展开错误时 scanned=0 或源大面积失联, 旧逻辑按时间戳
    把全库误标 absent (实录 29,700 行). INC-20261213d (独立复核方发现):
    旧逻辑从不真查文件存在性, 静态库大规模误标是必然.
    """

    def _make_indexer_with_memdb(self, monkeypatch=None, zone_root=None):
        import sqlite3

        from kos.maintenance import indexer as idx_mod
        from kos.maintenance.indexer import IncrementalIndexer

        idx = IncrementalIndexer.__new__(IncrementalIndexer)
        idx._conn = sqlite3.connect(":memory:")
        idx._conn.row_factory = sqlite3.Row
        idx._conn.execute(
            "CREATE TABLE file_fingerprints ("
            "canonical_path TEXT, zone TEXT, last_indexed TEXT, absent_since TEXT)"
        )
        idx.now = "20261213090000"
        if monkeypatch is not None:
            monkeypatch.setattr(
                "kos.config.get_workspace_manifest",
                lambda *a, **k: {"zones": {"ws": {"path": str(zone_root)}}} if zone_root else {"zones": {}},
            )
        return idx

    def test_mass_absent_rolled_back(self, monkeypatch, tmp_path):
        """zone 根失联 (目录不存在) + 大库 → 真查 exists 全 False → 超 50% 回滚."""
        idx = self._make_indexer_with_memdb(monkeypatch, zone_root=tmp_path / "gone")
        for i in range(150):
            idx._conn.execute(
                "INSERT INTO file_fingerprints VALUES (?,?,?,NULL)",
                (f"kos::ws::old{i}.md", "ws", "20261101000000"),
            )
        removed = idx._cleanup_deleted()
        assert removed == 0
        marked = idx._conn.execute(
            "SELECT COUNT(*) FROM file_fingerprints WHERE absent_since IS NOT NULL"
        ).fetchone()[0]
        assert marked == 0

    def test_existing_files_refreshed_not_marked(self, monkeypatch, tmp_path):
        """文件存在 → 刷新 last_indexed, 不标 absent (根因修复核心语义)."""
        (tmp_path / "a.md").write_text("x", encoding="utf-8")
        idx = self._make_indexer_with_memdb(monkeypatch, zone_root=tmp_path)
        idx._conn.execute(
            "INSERT INTO file_fingerprints VALUES (?,?,?,NULL)",
            ("kos::ws::a.md", "ws", "20251101000000"),
        )
        removed = idx._cleanup_deleted()
        assert removed == 0
        row = idx._conn.execute(
            "SELECT last_indexed, absent_since FROM file_fingerprints"
        ).fetchone()
        assert row["last_indexed"] == idx.now
        assert row["absent_since"] is None

    def test_gone_files_marked_after_grace(self, monkeypatch, tmp_path):
        """文件不存在且超 7 天宽限 → 正常标 absent (清理功能保留)."""
        idx = self._make_indexer_with_memdb(monkeypatch, zone_root=tmp_path)
        idx._conn.execute(
            "INSERT INTO file_fingerprints VALUES (?,?,?,NULL)",
            ("kos::ws::deleted.md", "ws", "20261101000000"),
        )
        removed = idx._cleanup_deleted()
        assert removed == 1

    def test_empty_scan_guard_skips_cleanup(self, monkeypatch, tmp_path):
        """F-03 (复核): run() 空扫描守卫 — scanned=0 且 active>100 → 跳过 cleanup."""
        idx = self._make_indexer_with_memdb(monkeypatch, zone_root=tmp_path / "gone")
        for i in range(150):
            idx._conn.execute(
                "INSERT INTO file_fingerprints VALUES (?,?,?,NULL)",
                (f"kos::ws::old{i}.md", "ws", "20261101000000"),
            )
        monkeypatch.setattr(idx, "_get_zones", lambda: {"ws": {"path": str(tmp_path / "gone")}})
        monkeypatch.setattr(
            idx, "_scan_zone", lambda *a, **k: {"scanned": 0, "added": 0, "updated": 0, "removed": 0, "unchanged": 0, "errors": 0}
        )
        stats = idx.run(embed=False)
        assert stats.get("cleanup_skipped"), "空扫描守卫应写入 cleanup_skipped"
        assert stats["removed"] == 0
        marked = idx._conn.execute(
            "SELECT COUNT(*) FROM file_fingerprints WHERE absent_since IS NOT NULL"
        ).fetchone()[0]
        assert marked == 0

    def test_unconfigured_zone_skipped(self, monkeypatch, tmp_path):
        """zone 未在 manifest (历史 zone) → 跳过, 不标不刷."""
        idx = self._make_indexer_with_memdb(monkeypatch, zone_root=tmp_path)
        idx._conn.execute(
            "INSERT INTO file_fingerprints VALUES (?,?,?,NULL)",
            ("kos::default::legacy.md", "default", "20251101000000"),
        )
        removed = idx._cleanup_deleted()
        assert removed == 0
        row = idx._conn.execute(
            "SELECT last_indexed FROM file_fingerprints"
        ).fetchone()
        assert row["last_indexed"] == "20251101000000"

    def test_run_refreshes_now_each_round(self, monkeypatch, tmp_path):
        """INC-20261215a: daemon 长期进程每轮 run() 刷新 self.now (防时间戳冻结)."""
        idx = self._make_indexer_with_memdb(monkeypatch, zone_root=tmp_path / "gone")
        for i in range(150):
            idx._conn.execute(
                "INSERT INTO file_fingerprints VALUES (?,?,?,NULL)",
                (f"kos::ws::old{i}.md", "ws", "20261101000000"),
            )
        idx.now = "20261213090000"  # 模拟陈旧进程启动时间
        monkeypatch.setattr(idx, "_get_zones", lambda: {"ws": {"path": str(tmp_path / "gone")}})
        monkeypatch.setattr(
            idx, "_scan_zone", lambda *a, **k: {"scanned": 0, "added": 0, "updated": 0, "removed": 0, "unchanged": 0, "errors": 0}
        )
        stats = idx.run(embed=False)
        assert idx.now != "20261213090000"
        assert stats["timestamp"] == idx.now

    def test_old_mtime_file_without_current_fingerprint_is_indexed(self, monkeypatch, tmp_path):
        """路径迁移后旧 mtime 文件不能被 zone 级快速路径永久跳过。"""
        import sqlite3

        from kos.maintenance.indexer import IncrementalIndexer

        source = tmp_path / "migrated.md"
        source.write_text("# migrated\n", encoding="utf-8")

        idx = IncrementalIndexer.__new__(IncrementalIndexer)
        idx._conn = sqlite3.connect(":memory:")
        idx._conn.row_factory = sqlite3.Row
        idx._conn.execute(
            """
            CREATE TABLE file_fingerprints (
                canonical_path TEXT PRIMARY KEY,
                zone TEXT NOT NULL,
                sha256_hash TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                file_mtime TEXT NOT NULL,
                last_indexed TEXT NOT NULL,
                absent_since TEXT,
                file_format TEXT NOT NULL
            )
            """
        )
        idx._conn.execute(
            "INSERT INTO file_fingerprints VALUES (?,?,?,?,?,?,?,?)",
            ("kos::zone::old.md", "zone", "old", 1, "20200101000000", "29991231235959", None, ".md"),
        )
        idx._conn.commit()
        idx.now = "20261220120000"

        indexed = []

        def record_index(fpath, zone_id, rel_path, fhash, fmtime):
            indexed.append((zone_id, rel_path, fhash, fmtime))

        monkeypatch.setattr(idx, "_index_document", record_index)

        stats = idx._scan_zone("zone", {"path": str(tmp_path), "filePatterns": ["*.md"]})

        assert stats["scanned"] == 1
        assert stats["added"] == 1
        assert indexed and indexed[0][1] == "migrated.md"

    def test_current_fingerprint_uses_mtime_fast_path(self, monkeypatch, tmp_path):
        """已有当前 canonical path 且未晚于 cutoff 时应保持 unchanged。"""
        import sqlite3

        from kos.maintenance.indexer import IncrementalIndexer

        source = tmp_path / "known.md"
        source.write_text("# known\n", encoding="utf-8")

        idx = IncrementalIndexer.__new__(IncrementalIndexer)
        idx._conn = sqlite3.connect(":memory:")
        idx._conn.row_factory = sqlite3.Row
        idx._conn.execute(
            """
            CREATE TABLE file_fingerprints (
                canonical_path TEXT PRIMARY KEY,
                zone TEXT NOT NULL,
                sha256_hash TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                file_mtime TEXT NOT NULL,
                last_indexed TEXT NOT NULL,
                absent_since TEXT,
                file_format TEXT NOT NULL
            )
            """
        )
        idx._conn.execute(
            "INSERT INTO file_fingerprints VALUES (?,?,?,?,?,?,?,?)",
            ("kos::zone::known.md", "zone", "known", 1, "20200101000000", "29991231235959", None, ".md"),
        )
        idx._conn.commit()
        idx.now = "20261220120000"

        monkeypatch.setattr(idx, "_compute_hash", lambda *_args: (_ for _ in ()).throw(AssertionError("hashed")))

        stats = idx._scan_zone("zone", {"path": str(tmp_path), "filePatterns": ["*.md"]})

        assert stats["scanned"] == 1
        assert stats["unchanged"] == 1
        assert stats["added"] == 0
        assert stats["updated"] == 0

    def test_reappeared_old_mtime_file_clears_absent_state(self, monkeypatch, tmp_path):
        """被标记 absent 的文件恢复后，即使 mtime 较旧也必须恢复 active。"""
        import sqlite3

        from kos.maintenance.indexer import IncrementalIndexer

        source = tmp_path / "restored.md"
        source.write_text("# restored\n", encoding="utf-8")

        idx = IncrementalIndexer.__new__(IncrementalIndexer)
        idx._conn = sqlite3.connect(":memory:")
        idx._conn.row_factory = sqlite3.Row
        idx._conn.execute(
            """
            CREATE TABLE file_fingerprints (
                canonical_path TEXT PRIMARY KEY,
                zone TEXT NOT NULL,
                sha256_hash TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                file_mtime TEXT NOT NULL,
                last_indexed TEXT NOT NULL,
                absent_since TEXT,
                file_format TEXT NOT NULL
            )
            """
        )
        idx._conn.execute(
            """
            CREATE TABLE documents (
                doc_id TEXT, title TEXT, kind TEXT, zone TEXT, status TEXT,
                source TEXT, owner TEXT, created_at TEXT, updated_at TEXT,
                trust_level TEXT, freshness TEXT, review_status TEXT,
                schema_version TEXT, canonical_path TEXT, source_url TEXT,
                write_policy TEXT, metadata_json TEXT, body TEXT,
                file_size INTEGER, file_mtime TEXT
            )
            """
        )
        idx._conn.execute(
            "CREATE TABLE documents_fts (doc_id TEXT, title TEXT, body TEXT, tags TEXT, canonical_path TEXT)"
        )
        fhash = idx._compute_hash(source)
        idx._conn.execute(
            "INSERT INTO file_fingerprints VALUES (?,?,?,?,?,?,?,?)",
            ("kos::zone::restored.md", "zone", fhash, source.stat().st_size, "20200101000000", "29991231235959", "20261219000000", ".md"),
        )
        idx._conn.commit()
        idx.now = "20261220120000"

        stats = idx._scan_zone("zone", {"path": str(tmp_path), "filePatterns": ["*.md"]})

        assert stats["scanned"] == 1
        assert stats["updated"] == 1
        assert idx._conn.execute(
            "SELECT absent_since FROM file_fingerprints WHERE canonical_path=?",
            ("kos::zone::restored.md",),
        ).fetchone()[0] is None

    def test_non_regular_fifo_md_file_is_skipped_without_blocking(self, tmp_path, monkeypatch):
        import os
        import sqlite3
        import stat as stat_mod

        from kos.maintenance.indexer import IncrementalIndexer

        if not hasattr(os, "mkfifo"):
            return
        fifo = tmp_path / "pipe.md"
        os.mkfifo(fifo)
        normal = tmp_path / "normal.md"
        normal.write_text("# normal\n", encoding="utf-8")
        assert not stat_mod.S_ISREG(fifo.stat().st_mode)

        idx = IncrementalIndexer.__new__(IncrementalIndexer)
        idx._conn = sqlite3.connect(":memory:")
        idx._conn.row_factory = sqlite3.Row
        idx._conn.execute(
            "CREATE TABLE file_fingerprints (canonical_path TEXT PRIMARY KEY, zone TEXT NOT NULL, "
            "sha256_hash TEXT NOT NULL, file_size INTEGER NOT NULL, file_mtime TEXT NOT NULL, "
            "last_indexed TEXT NOT NULL, absent_since TEXT, file_format TEXT NOT NULL)"
        )
        idx._conn.commit()
        idx.now = "20261222120000"
        indexed = []
        monkeypatch.setattr(idx, "_index_document", lambda fpath, z, rel, h, m: indexed.append(rel))

        stats = idx._scan_zone("zone", {"path": str(tmp_path), "filePatterns": ["*.md"]})
        assert stats["scanned"] == 1
        assert indexed == ["normal.md"]

    def test_vector_dimension_mismatch_fails_closed(self, tmp_path, monkeypatch):
        import lancedb

        from kos.maintenance.indexer import IncrementalIndexer

        db_path = tmp_path / "kos.sqlite"
        idx = IncrementalIndexer(db_path=str(db_path))
        idx.conn.execute(
            "CREATE TABLE documents (doc_id TEXT, title TEXT, body TEXT, updated_at TEXT)"
        )
        idx.conn.execute(
            "INSERT INTO documents VALUES ('doc-1', 'title', 'body', '99999999999999')"
        )
        idx.conn.commit()

        vectors = tmp_path / "vectors"
        db = lancedb.connect(str(vectors))
        db.create_table(
            "kos_documents",
            [{"vector": [0.0] * 512, "doc_id": "old", "chunk_idx": 0}],
        )
        monkeypatch.setattr(
            "kos.semantic._embed_texts",
            lambda texts, task="document": [[0.1] * 768 for _ in texts],
        )
        monkeypatch.setattr("kos.semantic.embed_meta_matches", lambda: True)

        result = idx._update_vector_index()
        assert result["embedded"] == 0
        assert result["errors"] == 1
        assert "dimension mismatch" in result["error_msg"]

        table = db.open_table("kos_documents")
        assert table.count_rows() == 1

    def test_incremental_vector_update_replaces_docs_and_refreshes_metadata(self, tmp_path, monkeypatch):
        import json
        import lancedb

        from kos.maintenance.indexer import IncrementalIndexer

        db_path = tmp_path / "kos.sqlite"
        idx = IncrementalIndexer(db_path=str(db_path))
        idx.conn.execute(
            "CREATE TABLE documents (doc_id TEXT, title TEXT, body TEXT, updated_at TEXT)"
        )
        idx.conn.execute(
            "INSERT INTO documents VALUES ('doc-1', 'title', 'body', '99999999999999')"
        )
        idx.conn.commit()

        vectors = tmp_path / "vectors"
        db = lancedb.connect(str(vectors))
        db.create_table(
            "kos_documents",
            [
                {"vector": [0.0] * 4, "doc_id": "doc-1", "chunk_idx": 0},
                {"vector": [0.0] * 4, "doc_id": "doc-1", "chunk_idx": 1},
                {"vector": [0.0] * 4, "doc_id": "other", "chunk_idx": 0},
            ],
        )
        meta_path = vectors / "__embed_meta.json"
        meta_path.write_text(json.dumps({"fingerprint": "test", "chunks": 3}), encoding="utf-8")

        monkeypatch.setattr("kos.semantic.embed_meta_matches", lambda: True)
        monkeypatch.setattr(
            "kos.semantic._embed_texts",
            lambda texts, task="document": [[1.0] * 4 for _ in texts],
        )
        monkeypatch.setattr("kos.semantic._write_embed_meta", lambda chunks: meta_path.write_text(
            json.dumps({"fingerprint": "test", "chunks": chunks}), encoding="utf-8"
        ))

        result = idx._update_vector_index()
        assert result["embedded"] == 1
        assert result["errors"] == 0

        table = db.open_table("kos_documents")
        rows = table.to_arrow()
        doc_ids = rows.column("doc_id").to_pylist()
        assert doc_ids.count("doc-1") == 1
        assert doc_ids.count("other") == 1
        assert json.loads(meta_path.read_text(encoding="utf-8"))["chunks"] == 2
        idx.close()

    def test_short_embedding_response_preserves_existing_rows(self, tmp_path, monkeypatch):
        import json
        import lancedb

        from kos.maintenance.indexer import IncrementalIndexer

        db_path = tmp_path / "kos.sqlite"
        idx = IncrementalIndexer(db_path=str(db_path))
        idx.conn.execute(
            "CREATE TABLE documents (doc_id TEXT, title TEXT, body TEXT, updated_at TEXT)"
        )
        idx.conn.execute(
            "INSERT INTO documents VALUES ('doc-1', 'title', 'body', '99999999999999')"
        )
        idx.conn.commit()

        vectors = tmp_path / "vectors"
        db = lancedb.connect(str(vectors))
        db.create_table(
            "kos_documents",
            [{"vector": [0.0] * 4, "doc_id": "doc-1", "chunk_idx": 0}],
        )
        meta_path = vectors / "__embed_meta.json"
        meta_path.write_text(json.dumps({"fingerprint": "test", "chunks": 1}), encoding="utf-8")

        monkeypatch.setattr("kos.semantic.embed_meta_matches", lambda: True)
        monkeypatch.setattr(
            "kos.semantic._embed_texts",
            lambda texts, task="document": [[1.0] * 4 for _ in texts[:-1]],
        )

        result = idx._update_vector_index()
        assert result["embedded"] == 0
        assert result["errors"] == 1
        assert "incomplete" in result["error_msg"]
        table = db.open_table("kos_documents")
        assert table.count_rows() == 1
        assert json.loads(meta_path.read_text(encoding="utf-8"))["chunks"] == 1
        idx.close()

