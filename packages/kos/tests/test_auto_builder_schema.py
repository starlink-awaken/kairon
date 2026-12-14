"""AutoBuilder 落库列名回归 — 官方 run_batch 曾因 INSERT 列名与 schema 不匹配静默零写入 (2026-12-14).

背景: 旧代码向 kos_entities 写 primary_zone/source_file, 向 kos_relations 写
source_type 且缺主键列 relation_type, OperationalError 被 except 吞掉,
表现为每批全部 skipped、零写入. 本用例按生产 DDL 建临时库跑官方路径,
锁住: 列名对齐 + 关系独立阈值放行 + skipped=0.
"""

import sqlite3

from kos.ontology.auto_builder import AutoBuilder

ENTITY_DDL = """CREATE TABLE kos_entities (
    entity_id TEXT PRIMARY KEY, entity_type TEXT NOT NULL, label TEXT NOT NULL,
    aliases TEXT, description TEXT, zone TEXT, source TEXT, status TEXT DEFAULT 'active',
    version INTEGER DEFAULT 1, confidence REAL DEFAULT 1.0, created_at TEXT,
    updated_at TEXT, metadata TEXT)"""

RELATION_DDL = """CREATE TABLE kos_relations (
    source_id TEXT, relation_type TEXT NOT NULL, target_id TEXT NOT NULL,
    confidence REAL DEFAULT 1.0, source TEXT DEFAULT 'manual', updated_at TEXT,
    predicate TEXT, PRIMARY KEY (source_id, relation_type, target_id))"""

META_DDL = "CREATE TABLE _auto_build_meta (doc_id TEXT PRIMARY KEY, processed_at TEXT)"

DOCS_DDL = """CREATE TABLE documents (
    doc_id TEXT PRIMARY KEY, title TEXT, body TEXT, zone TEXT, updated_at TEXT)"""


def _make_db(tmp_path):  # type: ignore[no-untyped-def]
    db = tmp_path / "regression.sqlite"
    conn = sqlite3.connect(str(db))
    for ddl in (DOCS_DDL, ENTITY_DDL, RELATION_DDL, META_DDL):
        conn.execute(ddl)
    conn.executemany(
        "INSERT INTO documents (doc_id, title, body, zone, updated_at) VALUES (?, ?, ?, ?, ?)",
        [
            ("d1", "Alfa Report", "intro\n\n## Beta Section\n\ntext\n\n## Gamma Section\n",
             "personal", "20261214000000"),
            ("d2", "Delta Notes", "body\n\n## Epsilon Section\n", "personal", "20261213000000"),
        ],
    )
    conn.commit()
    conn.close()
    return str(db)


def test_run_batch_writes_entities_and_relations(tmp_path):  # type: ignore[no-untyped-def]
    b = AutoBuilder(db_path=_make_db(tmp_path))
    try:
        stats = b.run_batch(limit=10)
        # 列名回归哨兵: 旧 bug 的表现就是 OperationalError 被吞 → skipped=2、零写入
        assert stats["skipped"] == 0, f"columns mismatch swallowed: {stats}"
        assert stats["processed"] == 2
        assert stats["entities"] >= 5  # 每文档 1 个标题实体 + ## 二级标题实体
        # 单文档配对 conf=0.48, 独立阈值 0.45 放行: doc1 三对 + doc2 一对
        assert stats["relations"] >= 4

        n = b.conn.execute("SELECT COUNT(*) FROM kos_entities").fetchone()[0]
        assert n >= 5
        # confidence 必须落在表列 (旧写法塞 metadata, 表列吃默认 1.0)
        conf = b.conn.execute(
            "SELECT COUNT(*) FROM kos_entities WHERE confidence IN (0.6, 0.7)"
        ).fetchone()[0]
        assert conf == n
        rel = b.conn.execute(
            "SELECT COUNT(*) FROM kos_relations WHERE source = 'auto-build'"
        ).fetchone()[0]
        assert rel >= 4
        meta = b.conn.execute("SELECT COUNT(*) FROM _auto_build_meta").fetchone()[0]
        assert meta == 2
    finally:
        b.close()
