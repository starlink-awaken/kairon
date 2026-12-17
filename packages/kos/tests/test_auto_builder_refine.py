"""refine_concept_types 规则道回归 — 概念细分 dry-run 审签门。

三道门 + endswith 判型:
  1. bos:// URI 与纯 ASCII label 不碰 (LLM 慢道);
  2. 章节标题实体 (_SECTION_TITLE_RE) 跳过 — ingest 历史垃圾;
  3. 理论/分析等前置排除词对 Technology 生效;
  4. 判型只认 label.endswith (含分支短词误分判例, 2026-12-17)。

dry_run 默认不落库; --commit 走 UPDATE kos_entities。
"""

import sqlite3

from kos.ontology.auto_builder import AutoBuilder

DDL = """CREATE TABLE kos_entities (
    entity_id TEXT PRIMARY KEY, entity_type TEXT, label TEXT, aliases TEXT,
    description TEXT, zone TEXT, confidence REAL, source TEXT, updated_at TEXT)"""


def _make_db(tmp_path):  # type: ignore[no-untyped-def]
    db = tmp_path / "refine.sqlite"
    conn = sqlite3.connect(str(db))
    conn.execute(DDL)
    conn.executemany(
        "INSERT INTO kos_entities (entity_id, entity_type, label) VALUES (?, ?, ?)",
        [
            # 正向: 后缀判型
            ("c1", "Concept", "BCOS 2 周落地复盘"),          # Event
            ("c2", "Concept", "心理健康信息化平台建设项目"),   # Project
            ("c3", "Concept", "上牌流程"),                    # Method
            ("c4", "Concept", "家医健康服务关键指标"),        # Metric
            ("c5", "Concept", "Agent 工作流框架"),            # Technology
            # 门 1: bos:// 与纯 ASCII 不碰
            ("c6", "Concept", "bos://genesis/evidence/pkg1"),
            ("c7", "Concept", "Kubernetes Operator Pattern"),
            # 门 2: 章节标题垃圾
            ("c8", "Concept", "四、相对甘特与里程碑"),
            ("c9", "Concept", "1.1 白皮书需求追踪基线"),
            # 门 3: 理论框架 ≠ 技术框架
            ("c10", "Concept", "个人知识管理理论框架"),
            # 已是子类的不回退不重复
            ("c11", "Event", "旧里程碑"),
        ],
    )
    conn.commit()
    conn.close()
    return str(db)


def test_dry_run_hits_and_gates(tmp_path):  # type: ignore[no-untyped-def]
    b = AutoBuilder(db_path=_make_db(tmp_path))
    try:
        stats = b.refine_concept_types(dry_run=True)
        assert stats["refined"] == 5
        assert stats["by_type"] == {
            "Event": 1, "Project": 1, "Method": 1, "Metric": 1, "Technology": 1}
        # dry-run 零写入
        n = b.conn.execute(
            "SELECT COUNT(*) FROM kos_entities WHERE entity_type != 'Concept'").fetchone()[0]
        assert n == 1  # 只有预插的 c11
    finally:
        b.close()


def test_commit_writes_and_is_idempotent(tmp_path):  # type: ignore[no-untyped-def]
    b = AutoBuilder(db_path=_make_db(tmp_path))
    try:
        stats = b.refine_concept_types(dry_run=False)
        assert stats["refined"] == 5
        etype = dict(b.conn.execute(
            "SELECT entity_id, entity_type FROM kos_entities").fetchall())
        assert etype["c1"] == "Event"
        assert etype["c5"] == "Technology"
        assert etype["c10"] == "Concept"  # 理论框架排除
        assert etype["c8"] == "Concept"   # 章节垃圾跳过
        # 二次跑: 子类实体已不在 WHERE entity_type='Concept' 结果集, 幂等
        stats2 = b.refine_concept_types(dry_run=False)
        assert stats2["refined"] == 0
    finally:
        b.close()
