"""SSOT 关系表导入回归 — global-relations.md slug 体系与实体表中文 ID 断裂 (INC-20261215g).

锁住: 拼音映射命中 / org 括号 label 建实体 / 无括号行吃全局映射 /
无人名 person 跳过不建伪实体 / 裸中文 target 判型 / confirmed→0.95 /
dry_run 零落库 / 幂等重跑行数不变。
"""

import json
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

DOCS_DDL = "CREATE TABLE documents (doc_id TEXT PRIMARY KEY, title TEXT, body TEXT, zone TEXT, updated_at TEXT, canonical_path TEXT)"

SSOT_BODY = """# global-relations — L4 跨域实体关系

## 人物 → 组织

| 主体 | 关系 | 客体 | 可信度 | 来源 |
|---|---|---|---|---|
| person-xia-mingxing | works_at | org-fswjw (房山区卫健委) | confirmed | SSOT |
| person-xia-mingxing | previously_at | 奇虎360 | confirmed | SSOT |
| person-yangbo | leads | org-fswjw (区委书记) | confirmed | SSOT |
| org-fswjw | collaborates_with | 房山区财政局 | confirmed | SSOT |
| org-liangxiang-hospital (良乡医院) | supervised_by | org-fswjw | confirmed | SSOT |
| person-hexi | co-leads | org-gzzx (执行主任) | reported | SSOT |
| person-chao-xu | manages | finance-budget-2026 (2026年信息科预算项目) | confirmed | SSOT |
"""


def _make_db(tmp_path):  # type: ignore[no-untyped-def]
    db = tmp_path / "ssot.sqlite"
    conn = sqlite3.connect(str(db))
    for ddl in (DOCS_DDL, ENTITY_DDL, RELATION_DDL):
        conn.execute(ddl)
    # 实体表预置: Principal (映射命中目标, 不得重复建)
    conn.execute(
        "INSERT INTO kos_entities (entity_id, entity_type, label, zone, confidence) "
        "VALUES ('Principal', 'Person', 'Principal', 'mof-ssot', 0.9)")
    conn.execute(
        "INSERT INTO documents (doc_id, title, body, zone, updated_at, canonical_path) "
        "VALUES ('ssot-1', 'global-relations — L4 跨域实体关系', ?, 'default', "
        "'20261215000000', 'kos::default::关系/global-relations.md')", (SSOT_BODY,))
    conn.commit()
    conn.close()
    return str(db)


def _rows(db_path, sql):  # type: ignore[no-untyped-def]
    conn = sqlite3.connect(db_path)
    out = conn.execute(sql).fetchall()
    conn.close()
    return out


def test_ssot_import_maps_and_creates(tmp_path):  # type: ignore[no-untyped-def]
    b = AutoBuilder(db_path=_make_db(tmp_path))
    report = b.import_ssot_relations(dry_run=False)
    b.close()

    assert report["error"] if "error" in report else True
    assert report["relations"] == 5  # 7 行表体 - 2 跳过 (yangbo/hexi 无人名映射)
    assert "person-hexi --co-leads--> org-gzzx (执行主任)" in report["skipped"]
    # 脱敏后多 slug 共享 [REDACTED] 占位 — 建实体顺序随首见行漂移,
    # 集合断言不绑顺序 (2026-12-16 判例: 上游脱敏改 fixture 未对齐期望序)。
    assert sorted(report["entities_created"]) == sorted([
        "Organization:房山区卫健委", "Organization:奇虎360",
        "Organization:房山区财政局", "Organization:良乡医院",
        "Person:[REDACTED]", "Concept:2026年信息科预算项目",
    ])

    # 拼音映射命中已有实体, 不重复建
    ents = dict(_rows(tmp_path / "ssot.sqlite", "SELECT entity_id, entity_type FROM kos_entities"))
    assert ents["[REDACTED]"] == "Person"
    assert ents["房山区卫健委"] == "Organization"
    assert ents["2026年信息科预算项目"] == "Concept"
    # 裸名 target 谓词语义判型: previously_at 的客体奇虎360 是组织 (无后缀公司名)
    assert ents["奇虎360"] == "Organization"

    # 关系落库: 中文 ID 接通 + confirmed→0.95 + source 可追溯
    rels = _rows(tmp_path / "ssot.sqlite",
                 "SELECT source_id, relation_type, target_id, confidence, source "
                 "FROM kos_relations ORDER BY relation_type")
    # 脱敏后 slug person-xia-mingxing 建出的实体 ID=[REDACTED]（原为人名,
    # fixture 里预置 Principal 是拼音映射的旧预置实体, 关系行用映射后 ID）
    assert ("[REDACTED]", "works_at", "房山区卫健委", 0.95, "global-relations.md") in rels
    assert ("[REDACTED]", "previously_at", "奇虎360", 0.95, "global-relations.md") in rels
    # 无括号行吃到带括号行的全局映射 (org-fswjw 无括号也解析)
    assert ("良乡医院", "supervised_by", "房山区卫健委", 0.95, "global-relations.md") in rels
    # reported→0.7 只在命中行, hexi 行被跳过
    # 无人名 person (yangbo) 与人名档职位括号不建伪实体
    assert "区委书记" not in ents and "执行主任" not in ents


def test_ssot_import_dry_run_and_idempotent(tmp_path):  # type: ignore[no-untyped-def]
    db = _make_db(tmp_path)
    b = AutoBuilder(db_path=db)
    dry = b.import_ssot_relations(dry_run=True)
    b.close()
    # dry_run: 报告齐全但零落库
    assert dry["relations"] == 5 and dry["entities_created"]
    assert _rows(tmp_path / "ssot.sqlite", "SELECT COUNT(*) FROM kos_relations")[0][0] == 0
    assert json.dumps(dry["entities_created"], ensure_ascii=False)

    b2 = AutoBuilder(db_path=db)
    b2.import_ssot_relations(dry_run=False)
    b2.close()
    n1 = _rows(tmp_path / "ssot.sqlite", "SELECT COUNT(*) FROM kos_relations")[0][0]
    e1 = _rows(tmp_path / "ssot.sqlite", "SELECT COUNT(*) FROM kos_entities")[0][0]

    b3 = AutoBuilder(db_path=db)
    b3.import_ssot_relations(dry_run=False)  # 幂等重跑
    b3.close()
    n2 = _rows(tmp_path / "ssot.sqlite", "SELECT COUNT(*) FROM kos_relations")[0][0]
    e2 = _rows(tmp_path / "ssot.sqlite", "SELECT COUNT(*) FROM kos_entities")[0][0]
    assert n1 == n2 and e1 == e2


def _island_db(tmp_path):
    """tmp 库: 2 文档 (一篇含「孩子教育」多次, 一篇无关) + 1 孤岛 Concept."""
    import sqlite3

    from kos.ontology.auto_builder import AutoBuilder

    db = str(tmp_path / "iso.sqlite")
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE documents (doc_id TEXT PRIMARY KEY, title TEXT, body TEXT,
                                kind TEXT, zone TEXT, updated_at TEXT);
        CREATE VIRTUAL TABLE documents_fts USING fts5(doc_id, title, body);
        CREATE TABLE kos_entities (entity_id TEXT PRIMARY KEY, entity_type TEXT, label TEXT,
                                   confidence REAL DEFAULT 1.0);
        CREATE TABLE kos_entity_docs (entity_id TEXT, doc_id TEXT, relevance REAL DEFAULT 0.5,
                                      PRIMARY KEY (entity_id, doc_id));
    """)
    conn.executemany("INSERT INTO documents VALUES (?,?,?,?,?,?)", [
        ("d1", "Principal 教育总纲", "孩子 教育 的 长期 规划 与 执行 , 孩子 教育 是 家庭 重心", "note", "family", "20261216000000"),
        ("d2", "0-2 岁 执行 手册", "孩子 教育 的 日常 安排", "note", "family", "20261216000000"),
        ("d3", "教育 阅读 清单", "孩子 教育 与 阅读", "note", "family", "20261216000000"),
    ])
    # fts 触发器式手动同步: 直接插 fts
    conn.execute("INSERT INTO documents_fts VALUES ('d1', 'Principal 教育总纲', '孩子 教育 的 长期 规划 与 执行 , 孩子 教育 是 家庭 重心')")
    conn.execute("INSERT INTO documents_fts VALUES ('d2', '0-2 岁 执行 手册', '孩子 教育 的 日常 安排')")
    conn.execute("INSERT INTO documents_fts VALUES ('d3', '教育 阅读 清单', '孩子 教育 与 阅读')")
    conn.execute("INSERT INTO kos_entities VALUES ('C:孩子教育', 'Concept', '孩子教育', 0.9)")
    conn.commit()
    conn.close()
    return AutoBuilder(db_path=db), db


def test_link_concept_islands_dry_run_then_commit(tmp_path):
    b, _ = _island_db(tmp_path)
    r = b.link_concept_islands(dry_run=True)
    assert r["islands"] == 1 and r["linked_entities"] == 1 and r["links"] >= 1
    n = b.conn.execute("SELECT COUNT(*) FROM kos_entity_docs").fetchone()[0]
    assert n == 0, "dry-run 不得落库"
    r2 = b.link_concept_islands(dry_run=False)
    assert r2["links"] >= 1
    rows = b.conn.execute(
        "SELECT doc_id, relevance FROM kos_entity_docs WHERE entity_id='C:孩子教育'").fetchall()
    assert len(rows) == 3 and all(0.3 <= x[1] <= 0.8 for x in rows)
    # 幂等: 重跑不重复不覆盖
    b.link_concept_islands(dry_run=False)
    n2 = b.conn.execute("SELECT COUNT(*) FROM kos_entity_docs").fetchone()[0]
    assert n2 == len(rows)
    b.close()


def test_link_concept_islands_filters(tmp_path):
    """slug 型 label 与低命中 label 不挂."""
    import sqlite3

    from kos.ontology.auto_builder import AutoBuilder

    db = str(tmp_path / "iso2.sqlite")
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE documents (doc_id TEXT PRIMARY KEY, title TEXT, body TEXT,
                                kind TEXT, zone TEXT, updated_at TEXT);
        CREATE VIRTUAL TABLE documents_fts USING fts5(doc_id, title, body);
        CREATE TABLE kos_entities (entity_id TEXT PRIMARY KEY, entity_type TEXT, label TEXT,
                                   confidence REAL DEFAULT 1.0);
        CREATE TABLE kos_entity_docs (entity_id TEXT, doc_id TEXT, relevance REAL DEFAULT 0.5,
                                      PRIMARY KEY (entity_id, doc_id));
    """)
    for i in range(4):
        conn.execute("INSERT INTO documents VALUES (?,?,?,?,?,?)",
                     (f"d{i}", f"家庭文档{i}", "家庭日常记录", "note", "family", "20261216000000"))
        conn.execute("INSERT INTO documents_fts VALUES (?, ?, ?)",
                     (f"d{i}", f"家庭文档{i}", "家庭日常记录"))
    conn.executemany("INSERT INTO kos_entities VALUES (?,?,?,?)", [
        ("C:slug", "Concept", "family-workflows", 0.9),   # ASCII slug → 过滤
        ("C:punct", "Concept", "。clash", 0.9),           # 首字符标点 → 过滤
        ("C:low", "Concept", "网络协议", 0.9),             # 命中 1 < 3 → 低命中跳过
    ])
    conn.commit()
    conn.close()
    b = AutoBuilder(db_path=db)
    r = b.link_concept_islands(dry_run=False)
    assert r["linked_entities"] == 0
    assert r["skipped_low_hits"] == 1
    b.close()


def test_link_islands_deep_bigram(tmp_path):  # type: ignore[no-untyped-def]
    """deep 二轮: 全词 AND 命中不足的 label 用前两 token bigram 降级再搜.

    fixture: label「全局架构差额分析」jieba 切 [全局 架构 差额 分析],
    全词 AND 在库内 0 命中 (「差额」「分析」没文档提), 但「全局 架构」
    bigram 在 2 篇文档命中 — deep=True 链 2 条 relevance<=0.5;
    deep=False 走首轮直接 low_hits 跳过零链.
    """
    import sqlite3

    from kos.ontology.auto_builder import AutoBuilder

    db = str(tmp_path / "deep.sqlite")
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE documents (doc_id TEXT PRIMARY KEY, title TEXT, body TEXT,
                                kind TEXT, zone TEXT, updated_at TEXT);
        CREATE VIRTUAL TABLE documents_fts USING fts5(doc_id, title, body);
        CREATE TABLE kos_entities (entity_id TEXT PRIMARY KEY, entity_type TEXT, label TEXT,
                                   confidence REAL DEFAULT 1.0);
        CREATE TABLE kos_entity_docs (entity_id TEXT, doc_id TEXT, relevance REAL DEFAULT 0.5,
                                      PRIMARY KEY (entity_id, doc_id));
    """)
    docs = [
        ("x1", "全局 架构 总览", "全局 架构 的 分层 设计 原则 与 落地"),
        ("x2", "全局 架构 实录", "全局 架构 迭代 的 记录 与 复盘"),
    ]
    conn.executemany(
        "INSERT INTO documents VALUES (?,?,?,?,?,?)",
        [(d[0], d[1], d[2], "note", "genesis", "20261216000000") for d in docs])
    conn.executemany("INSERT INTO documents_fts VALUES (?,?,?)", docs)
    conn.execute("INSERT INTO kos_entities VALUES ('C:deep1', 'Concept', '全局架构差额分析', 0.7)")
    conn.commit()
    conn.close()

    # deep=False: 全词 [全局 架构 差额 分析] AND 0 命中 → low_hits 跳过, 零链
    b = AutoBuilder(db_path=db)
    plain = b.link_concept_islands(dry_run=False, deep=False)
    b.close()
    assert plain["skipped_low_hits"] >= 1 and plain["links"] == 0

    # deep=True: bigram [全局 架构] 命中 2 → 链 2 条, relevance <= 0.5
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM kos_entity_docs")
    conn.commit()
    conn.close()
    b = AutoBuilder(db_path=db)
    deep = b.link_concept_islands(dry_run=False, deep=True)
    b.close()
    assert deep["deep"]["links"] == 2
    conn = sqlite3.connect(db)
    rels = conn.execute(
        "SELECT relevance FROM kos_entity_docs WHERE entity_id='C:deep1'").fetchall()
    conn.close()
    assert len(rels) == 2 and all(0 <= r[0] <= 0.5 for r in rels)
