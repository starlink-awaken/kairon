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


def test_extraction_garbage_gate(tmp_path):
    """入池垃圾门 (J28 治本): URI/占位符/章节编号/构建产物名不建实体."""
    b = AutoBuilder(db_path=_make_db(tmp_path))
    try:
        is_garbage = b._is_extraction_garbage
        # URI / 占位符 / 章节编号 / 构建产物 — 慢道全量批 1693 条垃圾的模式归纳
        assert is_garbage("bos://persona/sharedbrain-bridge/recall")
        assert is_garbage("http://example.com/api")
        assert is_garbage("QA Report: {APP_NAME}")
        assert is_garbage("部署配置 {{ENV}}")
        assert is_garbage("§ 3 运维口径")
        assert is_garbage("0.1 背景")
        assert is_garbage("一、总体思路")
        assert is_garbage("12、附录")
        assert is_garbage("package-lock")
        assert is_garbage("Migrations")
        # 正常概念照建 (防误伤)
        assert not is_garbage("知识管理系统")
        assert not is_garbage("Tailscale 组网")
        assert not is_garbage("检索质量基线")
        assert not is_garbage("FastAPI")
    finally:
        b.close()


def test_extract_entities_blocks_garbage_headings(tmp_path):
    """端到端: 垃圾 heading 不进抽取结果."""
    b = AutoBuilder(db_path=_make_db(tmp_path))
    try:
        doc = {
            "doc_id": "d-gate-1",
            "title": "正经标题文档",
            "body": (
                "## bos://memory/kos/search\n段落正文。\n"
                "## package-lock\n另一段。\n"
                "## 一、章节编号标题\n正文。\n"
                "## 真概念小节\n正文。\n"
            ),
        }
        ents = b._extract_entities(doc)
        labels = {e["label"] for e in ents}
        assert "bos://memory/kos/search" not in labels
        assert "package-lock" not in labels
        assert "一、章节编号标题" not in labels
        assert "真概念小节" in labels
        assert "正经标题文档" in labels  # 正常 title 照建
    finally:
        b.close()
