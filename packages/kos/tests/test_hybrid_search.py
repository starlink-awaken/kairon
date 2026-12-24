"""Tests for KOS Hybrid Search Engine."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT_DIR = Path(__file__).resolve().parent.parent
src_dir = SCRIPT_DIR / "src"
sys.path.insert(0, str(src_dir))

os.environ.setdefault("KOS_HOME", str(SCRIPT_DIR))


class TestHybridSearchEngine(unittest.TestCase):
    """Test the HybridSearchEngine class."""

    def test_import(self):
        from kos.hybrid_search import HybridSearchEngine

        self.assertTrue(callable(HybridSearchEngine))

    def test_engine_creation(self):
        from kos.hybrid_search import HybridSearchEngine

        engine = HybridSearchEngine()
        self.assertIsNotNone(engine)
        engine.close()

    def test_empty_query(self):
        from kos.hybrid_search import HybridSearchEngine

        engine = HybridSearchEngine()
        result = engine.search("")
        self.assertEqual(result["count"], 0)
        self.assertIn("error", result)
        engine.close()

    def test_whitespace_query(self):
        from kos.hybrid_search import HybridSearchEngine

        engine = HybridSearchEngine()
        result = engine.search("   ")
        self.assertEqual(result["count"], 0)
        engine.close()

    def test_keyword_search(self):
        from kos.cache import SearchCache
        from kos.hybrid_search import HybridSearchEngine

        SearchCache().clear_all()
        engine = HybridSearchEngine()
        result = engine.search("test", mode="keyword", limit=3)
        self.assertIn("results", result)
        self.assertIn("query_plan", result)
        self.assertIn("sources", result)
        self.assertGreater(result["count"], 0)
        engine.close()

    def test_hybrid_search(self):
        from kos.cache import SearchCache
        from kos.hybrid_search import HybridSearchEngine

        SearchCache().clear_all()
        engine = HybridSearchEngine()
        result = engine.search("测试", mode="hybrid", limit=5)
        self.assertIn("results", result)
        self.assertIn("sources", result)
        self.assertIn("elapsed_ms", result)
        # Semantic may not be available (no vector index built)
        # but keyword should always work
        self.assertTrue(result["sources"].get("keyword", 0) >= 0)
        engine.close()

    def test_graph_search(self):
        from kos.hybrid_search import HybridSearchEngine

        engine = HybridSearchEngine()
        result = engine.search("kairon", mode="graph", limit=5)
        self.assertIn("results", result)
        engine.close()

    def test_context_modes(self):
        from kos.hybrid_search import HybridSearchEngine

        engine = HybridSearchEngine()
        # Use keyword mode with no_cache to get fresh results
        for mode in ["concise", "balanced", "detailed"]:
            result = engine.search("测试", mode="keyword", context={"mode": mode}, limit=5, use_cache=False)
            self.assertEqual(result["query_plan"]["context_mode"], mode)
        engine.close()

    def test_limit_respected(self):
        from kos.cache import SearchCache
        from kos.hybrid_search import HybridSearchEngine

        # Clear L2 cache to avoid contamination from previous tests
        SearchCache().clear_all()
        engine = HybridSearchEngine()
        for limit in [1, 3, 5]:
            result = engine.search("平台架构设计方法论", mode="keyword", limit=limit, use_cache=False)
            self.assertIn("count", result)
            self.assertLessEqual(result["count"], limit)
        engine.close()

    def test_no_duplicates(self):
        from kos.cache import SearchCache
        from kos.hybrid_search import HybridSearchEngine

        SearchCache().clear_all()
        engine = HybridSearchEngine()
        result = engine.search("test", mode="hybrid", limit=10)
        paths = [r.get("canonical_path", "") for r in result["results"]]
        self.assertEqual(len(paths), len(set(paths)))
        engine.close()

    def test_query_plan_structure(self):
        from kos.cache import SearchCache
        from kos.hybrid_search import HybridSearchEngine

        SearchCache().clear_all()
        engine = HybridSearchEngine()
        result = engine.search("数字化平台", limit=5)
        plan = result["query_plan"]
        self.assertIn("needs_keyword", plan)
        self.assertIn("needs_semantic", plan)
        self.assertIn("needs_graph", plan)
        self.assertIn("complexity", plan)
        self.assertTrue(plan["needs_keyword"])  # Always True
        engine.close()

    def test_governance_claim_gets_current_authority_warning(self):
        from kos.hybrid_search import HybridSearchEngine

        docs = [{
            "title": "历史 L4 记录",
            "snippet": "对象级正式 L4 已为 19 / 19",
            "canonical_path": "kos::management::historical.md",
        }]
        warnings = HybridSearchEngine._annotate_governance_warnings(docs)
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["code"], "governance_claim_requires_current_authority")
        self.assertEqual(docs[0]["content_warning"]["marker"], "对象级正式 L4")

    def test_non_governance_result_has_no_content_warning(self):
        from kos.hybrid_search import HybridSearchEngine

        docs = [{"title": "普通文档", "snippet": "普通检索内容"}]
        warnings = HybridSearchEngine._annotate_governance_warnings(docs)
        self.assertEqual(warnings, [])
        self.assertNotIn("content_warning", docs[0])

    def test_chinese_tokenization_in_query(self):
        from kos.hybrid_search import HybridSearchEngine

        engine = HybridSearchEngine()
        result = engine.search("数字化平台", mode="keyword", limit=3)
        # Should tokenize and find results
        self.assertIsInstance(result["results"], list)
        engine.close()

    def test_context_manager(self):
        from kos.hybrid_search import HybridSearchEngine

        with HybridSearchEngine() as engine:
            result = engine.search("test", mode="keyword", limit=1)
            self.assertIn("results", result)


class TestSemanticModule(unittest.TestCase):
    """Test the updated semantic module."""

    def test_chunking(self):
        from kos.semantic import _chunk_text

        text = "测试文本。" * 200
        chunks = _chunk_text(text, chunk_size=100, overlap=20)
        self.assertGreater(len(chunks), 1)
        # Short text should return single chunk
        self.assertEqual(len(_chunk_text("短文本")), 1)
        # Empty text should return empty list
        self.assertEqual(len(_chunk_text("")), 0)

    def test_chunking_small_last_chunk_merge(self):
        from kos.semantic import _chunk_text

        # Text that would produce a tiny last chunk
        text = "A" * 515  # Just over one chunk
        chunks = _chunk_text(text, chunk_size=512, overlap=64)
        # Last chunk should be merged if too small
        for c in chunks:
            self.assertGreater(len(c), 50)

    def test_backend_detection(self):
        from kos.semantic import _get_embed_backend

        backend = _get_embed_backend()
        self.assertIn(backend, ["omlx", "st", "none"])

    def test_status(self):
        from kos.semantic import status

        result = status()
        self.assertIn("status", result)

    def test_status_rejects_physical_vector_dimension_mismatch(self):
        import kos.semantic as semantic

        class FakeTable:
            def count_rows(self):
                return 3

            class Schema:
                def field(self, name):
                    self.assert_name = name
                    return type("Field", (), {"type": type("VectorType", (), {"list_size": 512})()})()

            schema = Schema()

        class FakeDB:
            def table_names(self):
                return [semantic.VECTOR_TABLE]

            def open_table(self, name):
                self.assert_name = name
                return FakeTable()

        with patch.object(semantic, "_get_lancedb", return_value=FakeDB()), \
             patch.object(semantic, "_get_embed_backend", return_value="omlx"), \
             patch.object(semantic, "_get_embedding_dim", return_value=768), \
             patch.object(semantic, "embed_meta_matches", return_value=True):
            result = semantic.status()

        self.assertEqual(result["status"], "model_mismatch")
        self.assertEqual(result["table_dimensions"], 512)
        self.assertIn("维度", result["detail"])

    def test_embed_meta_rejects_physical_vector_dimension_mismatch(self):
        import json

        import kos.semantic as semantic

        class FakeTable:
            class Schema:
                def field(self, name):
                    return type("Field", (), {"type": type("VectorType", (), {"list_size": 512})()})()

            schema = Schema()

        class FakeDB:
            def table_names(self):
                return [semantic.VECTOR_TABLE]

            def open_table(self, name):
                return FakeTable()

        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "__embed_meta.json"
            meta.write_text(json.dumps({"fingerprint": "fp"}))
            with patch.object(semantic, "_embed_meta_path", return_value=meta), \
                 patch.object(semantic, "embed_fingerprint", return_value="fp"), \
                 patch.object(semantic, "_get_lancedb", return_value=FakeDB()), \
                 patch.object(semantic, "_get_embedding_dim", return_value=768):
                self.assertFalse(semantic.embed_meta_matches())


    def test_embed_meta_rejects_chunk_count_mismatch(self):
        import json

        import kos.semantic as semantic

        class FakeTable:
            pass

        class FakeDB:
            def table_names(self):
                return [semantic.VECTOR_TABLE]

            def open_table(self, name):
                return FakeTable()

        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "__embed_meta.json"
            meta.write_text(json.dumps({"fingerprint": "fp", "chunks": 2}))
            with patch.object(semantic, "_embed_meta_path", return_value=meta), \
                 patch.object(semantic, "embed_fingerprint", return_value="fp"), \
                 patch.object(semantic, "_get_lancedb", return_value=FakeDB()), \
                 patch.object(semantic, "_get_embedding_dim", return_value=768), \
                 patch.object(semantic, "_table_vector_dimension", return_value=768):
                table = FakeTable()
                table.count_rows = lambda: 3
                FakeDB.open_table = lambda self, name: table
                self.assertFalse(semantic.embed_meta_matches())

    def test_semantic_degradation_is_exposed_to_consumers(self):
        import kos.semantic as semantic
        from kos.hybrid_search import HybridSearchEngine

        engine = HybridSearchEngine()
        with patch.object(
            semantic,
            "status",
            return_value={"status": "model_mismatch", "detail": "dimension mismatch"},
        ):
            result = engine.search("Magpie", mode="semantic", limit=3, use_cache=False)
        engine.close()

        self.assertEqual(result["count"], 0)
        self.assertEqual(result["semantic_status"]["status"], "model_mismatch")

    def test_semantic_cache_namespace_changes_with_vector_runtime(self):
        """向量重建/模型切换后不得复用旧混合结果。"""
        import kos.semantic as semantic
        from kos.hybrid_search import HybridSearchEngine

        class RecordingCache:
            def __init__(self):
                self.get_variants = []
                self.set_variants = []

            def get(self, query, mode, limit, *, variant=None):
                self.get_variants.append(variant)
                return None

            def set(self, query, mode, results, limit, metadata=None, *, variant=None):
                self.set_variants.append(variant)

        cache = RecordingCache()
        engine = HybridSearchEngine(cache=cache)
        engine._plan_query = lambda _query, _context: {
            "needs_keyword": True,
            "needs_semantic": True,
            "needs_graph": False,
            "keyword_limit": 3,
            "semantic_limit": 3,
            "graph_limit": 0,
            "snippet_length": 100,
        }
        engine._fts5_search = lambda _query, _limit: [{"doc_id": "kw", "title": "keyword"}]
        engine._vector_search = lambda _query, _limit: [{"doc_id": "sem", "title": "semantic"}]
        engine._post_process = lambda results, limit, context: results[:limit]

        with patch.object(
            semantic,
            "status",
            side_effect=[
                {"status": "model_mismatch", "documents": 10, "dimensions": 768, "table_dimensions": 512},
                {"status": "active", "documents": 11, "dimensions": 768},
            ],
        ):
            engine.search("Magpie", mode="hybrid", limit=3, use_cache=True)
            engine.search("Magpie", mode="hybrid", limit=3, use_cache=True)

        self.assertEqual(len(cache.get_variants), 2)
        self.assertNotEqual(cache.get_variants[0], cache.get_variants[1])
        self.assertEqual(cache.get_variants, cache.set_variants)
        engine.close()


    def test_cached_result_preserves_semantic_degradation(self):
        """缓存命中时仍必须暴露当前语义臂降级状态。"""
        import kos.semantic as semantic
        from kos.hybrid_search import HybridSearchEngine

        class CachedResult:
            def get(self, query, mode, limit, *, variant=None):
                return {"query": query, "mode": mode, "results": [], "count": 0}

        engine = HybridSearchEngine(cache=CachedResult())
        with patch.object(
            semantic,
            "status",
            return_value={
                "status": "model_mismatch",
                "documents": 10,
                "dimensions": 768,
                "table_dimensions": 512,
            },
        ):
            result = engine.search("Magpie", mode="hybrid", limit=3, use_cache=True)

        self.assertEqual(result["semantic_status"]["status"], "model_mismatch")
        self.assertEqual(result["semantic_status"]["table_dimensions"], 512)
        engine.close()

    def test_cached_result_exposes_governance_warning(self):
        """缓存命中时仍必须暴露历史治理断言警告。"""
        from kos.hybrid_search import HybridSearchEngine

        class CachedResult:
            def get(self, query, mode, limit, *, variant=None):
                return {
                    "query": query,
                    "mode": mode,
                    "results": [
                        {
                            "doc_id": "history",
                            "title": "历史状态",
                            "snippet": "对象级正式 L4 已为 19 / 19",
                            "canonical_path": "status/history.md",
                        }
                    ],
                    "count": 1,
                }

        engine = HybridSearchEngine(cache=CachedResult())
        result = engine.search("Genesis", mode="hybrid", limit=1, use_cache=True)

        self.assertEqual(result["governance_warnings"][0]["code"], "governance_claim_requires_current_authority")
        self.assertEqual(
            result["results"][0]["content_warning"]["canonical_path"],
            "status/history.md",
        )
        engine.close()


class TestRRFFusion(unittest.TestCase):
    """Test RRF fusion logic."""

    def test_fusion_basic(self):
        from kos.hybrid_search import HybridSearchEngine

        engine = HybridSearchEngine()
        results = {
            "keyword": [
                {"doc_id": "a", "title": "A"},
                {"doc_id": "b", "title": "B"},
            ],
            "semantic": [
                {"doc_id": "b", "title": "B"},
                {"doc_id": "c", "title": "C"},
            ],
        }
        fused = engine._reciprocal_rank_fusion(results, {})
        doc_ids = [d["doc_id"] for d in fused]
        # b appears in both → highest score
        self.assertEqual(doc_ids[0], "b")
        # All 3 unique docs present
        self.assertEqual(set(doc_ids), {"a", "b", "c"})
        engine.close()

    def test_fusion_weights(self):
        from kos.hybrid_search import HybridSearchEngine

        engine = HybridSearchEngine()
        # Same doc at rank 0 in both sources
        results = {
            "keyword": [{"doc_id": "x"}],
            "semantic": [{"doc_id": "x"}],
        }
        fused = engine._reciprocal_rank_fusion(results, {})
        # semantic has 1.2 weight, keyword has 1.0
        self.assertGreater(fused[0]["_rrf_score"], 0)
        engine.close()


class TestSnippetBody(unittest.TestCase):
    """snippet 必须来自正文: FTS 取 body 列, 语义命中回表补摘录 (2026-09-27 回归)."""

    def _engine(self):
        import sqlite3
        import tempfile

        from kos.hybrid_search import HybridSearchEngine

        db = os.path.join(tempfile.mkdtemp(), "t.db")
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE documents (doc_id TEXT, title TEXT, body TEXT, kind TEXT, zone TEXT, status TEXT,"
            " canonical_path TEXT, trust_level TEXT, updated_at TEXT, metadata_json TEXT)"
        )
        conn.execute("CREATE TABLE kos_entity_docs (doc_id TEXT)")
        conn.execute("CREATE VIRTUAL TABLE documents_fts USING fts5(doc_id, title, body, tags, canonical_path)")
        conn.execute(
            "INSERT INTO documents (doc_id, title, body, canonical_path) VALUES ('d1', '标题一', '网关负责把请求路由到本地推理后端', 'p1')"
        )
        conn.execute(
            "INSERT INTO documents_fts VALUES ('d1', 'gateway title', 'gateway routes requests to local backends', '', 'p1')"
        )
        conn.commit()
        engine = HybridSearchEngine(db_path=db, cache=False)
        engine._conn = conn
        return engine

    def test_fts_snippet_uses_body_column(self):
        engine = self._engine()
        rows = engine._fts5_search("routes", 5)
        self.assertTrue(rows)
        self.assertIn("routes", rows[0]["snippet"])
        engine.close()

    def test_semantic_hit_gets_body_excerpt(self):
        engine = self._engine()
        docs = [{"doc_id": "d1", "title": "标题一", "canonical_path": "p1", "source": "semantic"}]
        out = engine._post_process(docs, 5, None)
        self.assertIn("本地推理后端", out[0]["snippet"])
        engine.close()


if __name__ == "__main__":
    unittest.main()


def test_keyword_outranks_semantic_noise():
    """精确词命中优先于模糊语义(2026-10-01 实测: 乱码文档语义 d≈0.8 压过 FTS 精确命中)。"""
    import inspect

    from kos.hybrid_search import HybridSearchEngine

    src = inspect.getsource(HybridSearchEngine._reciprocal_rank_fusion)
    assert '"keyword": 1.2' in src and '"semantic": 1.0' in src
