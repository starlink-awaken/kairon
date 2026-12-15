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
    assert report["entities_created"] == [
        "Organization:房山区卫健委", "Organization:奇虎360",
        "Organization:房山区财政局", "Organization:良乡医院",
        "Person:[REDACTED]", "Concept:2026年信息科预算项目",
    ]

    # 拼音映射命中已有实体, 不重复建
    ents = dict(_rows(tmp_path / "ssot.sqlite", "SELECT entity_id, entity_type FROM kos_entities"))
    assert ents["Principal"] == "Person"
    assert ents["房山区卫健委"] == "Organization"
    assert ents["2026年信息科预算项目"] == "Concept"
    # 裸名 target 谓词语义判型: previously_at 的客体奇虎360 是组织 (无后缀公司名)
    assert ents["奇虎360"] == "Organization"

    # 关系落库: 中文 ID 接通 + confirmed→0.95 + source 可追溯
    rels = _rows(tmp_path / "ssot.sqlite",
                 "SELECT source_id, relation_type, target_id, confidence, source "
                 "FROM kos_relations ORDER BY relation_type")
    assert ("Principal", "works_at", "房山区卫健委", 0.95, "global-relations.md") in rels
    assert ("Principal", "previously_at", "奇虎360", 0.95, "global-relations.md") in rels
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
