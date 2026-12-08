# ruff: noqa
"""ingest --zone/--files 白名单、withdraw 三模式撤回与路径审计回归测试.

全部用例在 KOS_HOME=<tmp> 隔离根内运行, 不触生产 ~/.kos.
"""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

import pytest


@pytest.fixture()
def isolated_kos(tmp_path, monkeypatch):
    home = tmp_path / "kos-home"
    home.mkdir()
    monkeypatch.setenv("KOS_HOME", str(home))
    docs = tmp_path / "docs"
    docs.mkdir()
    return {"home": home, "docs": docs}


def _db_path() -> Path:
    from kos.config import get_artifact_path  # type: ignore[import-not-found]

    return Path(str(get_artifact_path("retrievalDatabase")))


def _make_md(path: Path, title: str, body: str) -> Path:
    path.write_text(f"# {title}\n\n{body}\n", encoding="utf-8")
    return path


def _ingest_args(**kw):
    return argparse.Namespace(
        path=kw.get("path"),
        dry_run=kw.get("dry_run", False),
        verbose=kw.get("verbose", False),
        schema=kw.get("schema"),
        zone=kw.get("zone"),
        files=kw.get("files"),
    )


def _withdraw_args(**kw):
    return argparse.Namespace(
        source=kw.get("source"),
        files=kw.get("files"),
        zone=kw.get("zone"),
        dry_run=kw.get("dry_run", False),
    )


def _rows(query: str, params: tuple = ()) -> list[dict]:
    conn = sqlite3.connect(str(_db_path()))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(query, params).fetchall()]
    finally:
        conn.close()


# ── ingest: --files 白名单 + --zone 显式域 ──────────────────────────


class TestIngestFilesZone:
    def test_files_whitelist_writes_zone_and_abs_source(self, isolated_kos):
        from kos.commands.ingest import ingest_command

        f1 = _make_md(isolated_kos["docs"] / "alpha.md", "Alpha Card", "阿尔法合成内容 alpha unique token")
        f2 = _make_md(isolated_kos["docs"] / "beta.md", "Beta Card", "贝塔合成内容 beta unique token")

        result = ingest_command(_ingest_args(zone="test-iw", files=[str(f1), str(f2)]))

        assert result["ok"] is True
        assert result["found"] == 2 and result["indexed"] == 2
        rows = _rows("SELECT doc_id, zone, source, canonical_path FROM documents ORDER BY title")
        assert len(rows) == 2
        for row in rows:
            assert row["zone"] == "test-iw"
        by_title = _rows("SELECT source, canonical_path FROM documents WHERE title LIKE 'Alpha%'")
        assert by_title[0]["source"] == str(f1)
        assert by_title[0]["canonical_path"] == "kos::test-iw::alpha.md"

    def test_files_missing_file_fails_closed(self, isolated_kos):
        from kos.commands.ingest import ingest_command

        result = ingest_command(_ingest_args(files=[str(isolated_kos["docs"] / "nope.md")]))
        assert result["ok"] is False

    def test_bad_zone_rejected(self, isolated_kos):
        from kos.commands.ingest import ingest_command

        result = ingest_command(_ingest_args(zone="a::b", files=["x"]))
        assert result["ok"] is False

    def test_directory_scan_default_unchanged(self, isolated_kos):
        from kos.commands.ingest import ingest_command

        _make_md(isolated_kos["docs"] / "dirscan.md", "Dir Scan", "目录扫描缺省行为合成内容")
        result = ingest_command(_ingest_args(path=str(isolated_kos["docs"])))

        assert result["ok"] is True and result["indexed"] == 1
        rows = _rows("SELECT zone, source, canonical_path FROM documents")
        assert rows[0]["zone"] == "default"
        assert rows[0]["source"] == "ingest-command"
        assert rows[0]["canonical_path"] == "kos::default::dirscan.md"

    def test_directory_scan_with_explicit_zone(self, isolated_kos):
        from kos.commands.ingest import ingest_command

        _make_md(isolated_kos["docs"] / "zoned.md", "Zoned Doc", "显式 zone 目录扫描合成内容")
        result = ingest_command(_ingest_args(path=str(isolated_kos["docs"]), zone="explicit-z"))

        assert result["ok"] is True
        rows = _rows("SELECT zone, canonical_path FROM documents")
        assert rows[0]["zone"] == "explicit-z"
        assert rows[0]["canonical_path"] == "kos::explicit-z::zoned.md"


# ── source 可反查性 (撤回依据) ──────────────────────────────────────


class TestSourceReverseLookup:
    def test_files_mode_source_is_exact_abs_path(self, isolated_kos):
        from kos.commands.ingest import ingest_command

        f1 = _make_md(isolated_kos["docs"] / "lookup.md", "Lookup", "反查性验证合成内容")
        ingest_command(_ingest_args(zone="test-iw", files=[str(f1)]))

        rows = _rows("SELECT doc_id FROM documents WHERE source = ?", (str(f1),))
        assert len(rows) == 1

    def test_relative_input_resolves_to_same_source(self, isolated_kos, monkeypatch):
        from kos.commands.ingest import ingest_command

        f1 = _make_md(isolated_kos["docs"] / "rel.md", "Rel Input", "相对路径反查合成内容")
        monkeypatch.chdir(isolated_kos["docs"].parent)
        ingest_command(_ingest_args(files=["docs/rel.md"], path=None))

        rows = _rows("SELECT doc_id FROM documents WHERE source = ?", (str(f1),))
        assert len(rows) == 1


# ── withdraw: 三模式撤回 ────────────────────────────────────────────


class TestWithdrawModes:
    def _seed(self, isolated_kos):
        from kos.commands.ingest import ingest_command

        f1 = _make_md(isolated_kos["docs"] / "w-one.md", "Withdraw One", "撤回一合成内容 wone-token")
        f2 = _make_md(isolated_kos["docs"] / "w-two.md", "Withdraw Two", "撤回二合成内容 wtwo-token")
        ingest_command(_ingest_args(zone="test-iw", files=[str(f1), str(f2)]))
        return f1, f2

    def test_withdraw_by_files(self, isolated_kos):
        from kos.commands.withdraw import withdraw_command

        f1, f2 = self._seed(isolated_kos)
        result = withdraw_command(_withdraw_args(files=[str(f1), str(f2)]))

        assert result["ok"] is True
        assert result["mode"] == "files"
        assert result["matched"] == 2
        assert result["deleted_documents"] == 2
        assert result["documents_before"] == 2 and result["documents_after"] == 0
        assert _rows("SELECT count(*) AS c FROM documents")[0]["c"] == 0
        assert _rows("SELECT count(*) AS c FROM documents_fts")[0]["c"] == 0
        assert _rows("SELECT count(*) AS c FROM file_fingerprints")[0]["c"] == 0

    def test_withdraw_by_source(self, isolated_kos):
        from kos.commands.withdraw import withdraw_command

        f1, _ = self._seed(isolated_kos)
        result = withdraw_command(_withdraw_args(source=str(f1)))

        assert result["ok"] is True and result["mode"] == "source"
        assert result["deleted_documents"] == 1
        assert _rows("SELECT count(*) AS c FROM documents")[0]["c"] == 1

    def test_withdraw_by_zone(self, isolated_kos):
        from kos.commands.withdraw import withdraw_command

        self._seed(isolated_kos)
        result = withdraw_command(_withdraw_args(zone="test-iw"))

        assert result["ok"] is True and result["mode"] == "zone"
        assert result["deleted_documents"] == 2
        assert _rows("SELECT count(*) AS c FROM file_fingerprints")[0]["c"] == 0

    def test_withdraw_dry_run_keeps_rows(self, isolated_kos):
        from kos.commands.withdraw import withdraw_command

        self._seed(isolated_kos)
        result = withdraw_command(_withdraw_args(zone="test-iw", dry_run=True))

        assert result["ok"] is True and result.get("dry_run") is True
        assert result["matched"] == 2 and result["deleted_documents"] == 0
        assert _rows("SELECT count(*) AS c FROM documents")[0]["c"] == 2

    def test_withdraw_scope_validation(self, isolated_kos):
        from kos.commands.withdraw import withdraw_command

        assert withdraw_command(_withdraw_args())["ok"] is False
        assert withdraw_command(_withdraw_args(source="x", zone="y"))["ok"] is False

    def test_withdraw_fts_consistent_after_partial(self, isolated_kos):
        from kos.commands.withdraw import withdraw_command

        f1, _ = self._seed(isolated_kos)
        withdraw_command(_withdraw_args(files=[str(f1)]))
        docs = _rows("SELECT count(*) AS c FROM documents")[0]["c"]
        fts = _rows("SELECT count(*) AS c FROM documents_fts")[0]["c"]
        assert docs == fts == 1


# ── 路径审计 (fail-closed) ─────────────────────────────────────────


class TestPathAudit:
    def test_audit_ok_inside_isolation_root(self, isolated_kos):
        from kos.path_audit import audit_isolation

        report = audit_isolation(isolated_kos["home"])
        assert report["ok"] is True
        assert set(report["paths"]) >= {
            "kos_home_env",
            "vault_ops_dir",
            "retrieval_database",
            "manifest",
            "documents_root",
        }
        for finding in report["paths"].values():
            assert finding["inside_isolation_root"] is True

    def test_audit_detects_wrong_root(self, isolated_kos, tmp_path):
        from kos.path_audit import audit_isolation

        other = tmp_path / "elsewhere"
        other.mkdir()
        report = audit_isolation(other)
        assert report["ok"] is False

    def test_audit_fails_without_kos_home(self, isolated_kos, monkeypatch):
        from kos.path_audit import audit_isolation

        monkeypatch.delenv("KOS_HOME", raising=False)
        report = audit_isolation("/nonexistent-isolation-root")
        assert report["ok"] is False


# ── withdraw: search_cache 与 LanceDB 向量残留清理 (2026-12-08 延伸验证) ──


def _seed_search_cache(entries: list[tuple[str, str]]) -> None:
    """模拟 cache.py:342 已缓存的检索条目 (key, data-json). 不依赖 embedder."""
    from kos.cache import SearchCache  # type: ignore[import-not-found]

    cache = SearchCache(db_path=str(_db_path()))
    conn = sqlite3.connect(str(_db_path()))
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS search_cache (
                key TEXT PRIMARY KEY,
                data TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        for key, data in entries:
            conn.execute(
                "INSERT OR REPLACE INTO search_cache (key, data, created_at) VALUES (?,?,?)",
                (key, data, "2026-12-08T00:00:00"),
            )
        conn.commit()
    finally:
        conn.close()
    cache.l1.clear()


def _seed_lance_vectors(doc_id_rows: list[dict]) -> str | None:
    """在 vectors/ 下直接落 LanceDB 假向量行 (纯存储路径, 不调 embedder).

    返回状态: "ok" | "no-lancedb".
    """
    try:
        import lancedb  # type: ignore[import-not-found]
    except ImportError:
        return "no-lancedb"

    vectors_dir = _db_path().parent / "vectors"
    vectors_dir.mkdir(parents=True, exist_ok=True)
    db = lancedb.connect(str(vectors_dir))
    db.create_table("kos_documents", doc_id_rows, mode="overwrite")
    return "ok"


class TestWithdrawCacheVectorCleanup:
    def test_withdraw_purges_stale_search_cache(self, isolated_kos):
        """撤回应清掉 payload 含已撤 doc_id 的 search_cache 条目 (cache.py:342)."""
        from kos.commands.ingest import ingest_command
        from kos.commands.withdraw import withdraw_command
        import json

        f1 = _make_md(isolated_kos["docs"] / "c1.md", "C1", "查理合成内容 cache-purge-token")
        f2 = _make_md(isolated_kos["docs"] / "c2.md", "C2", "德尔塔合成内容 cache-purge-token")
        ingest_command(_ingest_args(zone="test-cp", files=[str(f1), str(f2)]))

        rows = _rows("SELECT doc_id FROM documents")
        ids = [r["doc_id"] for r in rows]
        assert len(ids) == 2
        _seed_search_cache(
            [
                (
                    "k-stale-1",
                    json.dumps({"query": "q1", "mode": "hybrid", "limit": 5, "results": [{"doc_id": ids[0], "title": "C1"}]}),
                ),
                (
                    "k-stale-2",
                    json.dumps({"query": "q2", "mode": "semantic", "limit": 5, "results": [{"doc_id": ids[1], "title": "C2"}]}),
                ),
                (
                    "k-keep",
                    json.dumps({"query": "q3", "mode": "hybrid", "limit": 5, "results": [{"doc_id": "unrelated0000", "title": "别的"}]}),
                ),
            ]
        )
        assert _rows("SELECT count(*) c FROM search_cache")[0]["c"] == 3

        result = withdraw_command(_withdraw_args(files=[str(f1), str(f2)], zone="test-cp"))

        assert result["ok"] is True
        assert result["deleted_cache_rows"] == 2
        remaining = _rows("SELECT key FROM search_cache")
        assert [r["key"] for r in remaining] == ["k-keep"]  # 无关条目必须保留
        assert _rows("SELECT count(*) c FROM documents")[0]["c"] == 0

    def test_withdraw_purges_lancedb_vectors(self, isolated_kos):
        """撤回应删掉 vectors/kos_documents 中已撤 doc_id 的向量行."""
        from kos.commands.ingest import ingest_command
        from kos.commands.withdraw import withdraw_command

        f1 = _make_md(isolated_kos["docs"] / "v1.md", "V1", "维克多合成内容 vector-purge-token")
        ingest_command(_ingest_args(zone="test-vp", files=[str(f1)]))
        doc_id = _rows("SELECT doc_id FROM documents")[0]["doc_id"]

        status = _seed_lance_vectors(
            [
                {"vector": [0.1] * 8, "doc_id": doc_id, "chunk_idx": 0, "title": "V1", "zone": "test-vp", "kind": "note", "canonical_path": "kos::test-vp::v1.md"},
                {"vector": [0.2] * 8, "doc_id": "keepme-9999", "chunk_idx": 0, "title": "其它", "zone": "other", "kind": "note", "canonical_path": "kos::other::x.md"},
            ]
        )
        if status == "no-lancedb":
            pytest.skip("lancedb 不可用, 向量清理无法离线验证")

        result = withdraw_command(_withdraw_args(files=[str(f1)], zone="test-vp"))

        assert result["ok"] is True
        assert result["vector_cleanup"]["status"] == "ok"
        assert result["vector_cleanup"]["deleted_vector_rows"] == 1
        import lancedb  # type: ignore[import-not-found]

        tbl = lancedb.connect(str(_db_path().parent / "vectors")).open_table("kos_documents")
        remaining = [r["doc_id"] for r in tbl.to_arrow().to_pylist()]
        assert doc_id not in remaining
        assert remaining == ["keepme-9999"]  # 无关向量行保留

    def test_withdraw_dry_run_reports_stale_cache_without_deleting(self, isolated_kos):
        """dry-run 只预检不删: 报告陈旧缓存计数, 表不动."""
        from kos.commands.ingest import ingest_command
        from kos.commands.withdraw import withdraw_command
        import json

        f1 = _make_md(isolated_kos["docs"] / "d1.md", "D1", "德尔塔合成内容 dryrun-token")
        ingest_command(_ingest_args(zone="test-dr", files=[str(f1)]))
        doc_id = _rows("SELECT doc_id FROM documents")[0]["doc_id"]
        _seed_search_cache(
            [("k-stale", json.dumps({"query": "q", "mode": "hybrid", "limit": 5, "results": [{"doc_id": doc_id}]}))]
        )

        result = withdraw_command(_withdraw_args(files=[str(f1)], zone="test-dr", dry_run=True))

        assert result["ok"] is True
        assert result["stale_cache_rows_matched"] == 1
        assert _rows("SELECT count(*) c FROM documents")[0]["c"] == 1  # 未删
        assert _rows("SELECT count(*) c FROM search_cache")[0]["c"] == 1  # 未删

    def test_withdraw_deletes_malformed_stale_cache_conservatively(self, isolated_kos):
        """substring 命中但 JSON 损坏的缓存条目: 保守删除 (宁多删可重建, 不漏删已撤内容)."""
        from kos.commands.ingest import ingest_command
        from kos.commands.withdraw import withdraw_command

        f1 = _make_md(isolated_kos["docs"] / "m1.md", "M1", "麦克合成内容 malformed-token")
        ingest_command(_ingest_args(zone="test-mc", files=[str(f1)]))
        doc_id = _rows("SELECT doc_id FROM documents")[0]["doc_id"]
        broken_json = '{"query": "q", "results": [{"doc_id": "' + doc_id + '"'  # 缺右括号, 模拟损坏 payload
        _seed_search_cache([("k-broken", broken_json)])

        result = withdraw_command(_withdraw_args(files=[str(f1)], zone="test-mc"))

        assert result["deleted_cache_rows"] == 1
        assert _rows("SELECT count(*) c FROM search_cache")[0]["c"] == 0

    def test_withdraw_without_cache_or_vectors_still_ok(self, isolated_kos):
        """从未检索 (无 search_cache 表) 且无 vectors/ 目录: 撤回照常成功, 状态如实报告."""
        from kos.commands.ingest import ingest_command
        from kos.commands.withdraw import withdraw_command

        f1 = _make_md(isolated_kos["docs"] / "p1.md", "P1", "帕皮合成内容 plain-token")
        ingest_command(_ingest_args(zone="test-pl", files=[str(f1)]))

        result = withdraw_command(_withdraw_args(files=[str(f1)], zone="test-pl"))

        assert result["ok"] is True
        assert result["deleted_cache_rows"] == 0
        assert result["vector_cleanup"]["status"] in ("no-vector-store", "skipped")
