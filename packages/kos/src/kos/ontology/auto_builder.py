#!/usr/bin/env python3
# ruff: noqa
"""
KOS Auto Ontology Builder — LLM 辅助本体自动构建.

监听索引变更, 自动提取实体和关系, 低置信度进入审核队列.

Usage:
    from kos.ontology.auto_builder import AutoBuilder

    builder = AutoBuilder()
    builder.run_batch(limit=100)
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from kos.config import get_artifact_path
from kos.db import get_connection


class AutoBuilder:
    """自动本体构建器。"""

    BATCH_CONFIDENCE_THRESHOLD = 0.6

    # 关系阈值必须独立于实体阈值, 且 <= 0.48:
    # _infer_relations 是单文档内两两配对, Pattern 1 (标题实体, conf 0.7) 每文档最多 1 个,
    # 文档内可达配对只有 Pattern1xPattern2 / Pattern2xPattern2, conf = min(e1,e2)*0.8 = 0.48.
    # "标题x标题" 的 0.56 上限在单文档配对空间不可达 — 共用 0.6 阈值时规则式关系全滤
    # (实测零关系入库). 共现派生关系天然弱于实体本身, 放宽到 0.45 放行 0.48 并留浮点余量;
    # 实体准入 (0.6) 不变.
    RELATION_CONFIDENCE_THRESHOLD = 0.45

    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or get_artifact_path("retrievalDatabase")
        self._conn = None

    @property
    def conn(self):
        if self._conn is None:
            self._conn = get_connection(self.db_path)
        return self._conn

    def run_batch(self, limit: int = 100) -> dict[str, Any]:
        """运行一批自动构建。"""
        stats = {"processed": 0, "entities": 0, "relations": 0, "skipped": 0}

        # Get documents not yet processed
        docs = self.conn.execute(
            """
            SELECT d.doc_id, d.title, d.body, d.zone
            FROM documents d
            LEFT JOIN _auto_build_meta ab ON d.doc_id = ab.doc_id
            WHERE ab.doc_id IS NULL AND d.body != ''
            ORDER BY d.updated_at DESC LIMIT ?
        """,
            (limit,),
        ).fetchall()

        for doc in docs:
            try:
                entities = self._extract_entities(doc)
                relations = self._infer_relations(doc, entities)

                # Save results
                for e in entities:
                    if e["confidence"] >= self.BATCH_CONFIDENCE_THRESHOLD:
                        # 列名对齐 kos-index.sqlite 实际 schema: zone/source (无 primary_zone/source_file).
                        # confidence 写表列真实值 (旧写法塞 metadata, 表列吃默认 1.0 语义失真).
                        self.conn.execute(
                            """
                            INSERT OR REPLACE INTO kos_entities
                            (entity_id, entity_type, label, description, zone, source,
                             status, version, confidence, created_at, updated_at, metadata)
                            VALUES (?, ?, ?, ?, ?, ?, 'active', 1, ?, ?, ?, ?)
                        """,
                            (
                                e["entity_id"],
                                e["type"],
                                e["label"],
                                e["description"],
                                doc["zone"],
                                e.get("source_doc_id", doc["doc_id"]),
                                e["confidence"],
                                datetime.now().strftime("%Y%m%d%H%M%S"),
                                datetime.now().strftime("%Y%m%d%H%M%S"),
                                json.dumps({"auto": True}),
                            ),
                        )
                        stats["entities"] += 1

                for r in relations:
                    # 阈值用独立常量 RELATION_CONFIDENCE_THRESHOLD (见其注释推导).
                    # 列名对齐实际 schema: relation_type 为主键列 (NOT NULL, 缺写必炸),
                    # 来源列是 source (无 source_type), predicate 为冗余列同步写.
                    if r["confidence"] >= self.RELATION_CONFIDENCE_THRESHOLD:
                        self.conn.execute(
                            """
                            INSERT OR REPLACE INTO kos_relations
                            (source_id, relation_type, target_id, confidence, source, updated_at, predicate)
                            VALUES (?, ?, ?, ?, 'auto-build', ?, ?)
                        """,
                            (
                                r["source"],
                                r["predicate"],
                                r["target"],
                                r["confidence"],
                                datetime.now().strftime("%Y%m%d%H%M%S"),
                                r["predicate"],
                            ),
                        )
                        stats["relations"] += 1

                # Mark as processed
                self.conn.execute(
                    "INSERT OR REPLACE INTO _auto_build_meta (doc_id, processed_at) VALUES (?, ?)",
                    (doc["doc_id"], datetime.now().isoformat()),
                )
                stats["processed"] += 1

            except Exception:
                stats["skipped"] += 1

        self.conn.commit()
        return stats

    def _extract_entities(self, doc: sqlite3.Row) -> list[dict]:  # type: ignore[reportUndefinedVariable]
        """从文档中提取实体（规则+模式）。"""
        import sqlite3

        entities = []
        body = doc["body"] or ""

        # Pattern 1: Title-based (proper nouns)
        title = doc["title"] or ""
        if title and not title.startswith("["):
            entity_id = f"C:{title[:50].replace(' ', '_')}"
            entities.append(
                {
                    "entity_id": entity_id,
                    "type": "Concept",
                    "label": title[:50],
                    "description": (body or "")[:200],
                    "confidence": 0.7,
                    "source_doc_id": doc["doc_id"],
                }
            )

        # Pattern 2: Section headers (## Entity Name)
        for m in re.finditer(r"^##\s+(.+)$", body, re.MULTILINE):
            heading = m.group(1).strip()
            if 2 <= len(heading) <= 50:
                entity_id = f"C:{heading[:50].replace(' ', '_')}"
                entities.append(
                    {
                        "entity_id": entity_id,
                        "type": "Concept",
                        "label": heading,
                        "description": (body[m.end() : m.end() + 200].strip())[:200],
                        "confidence": 0.6,
                        "source_doc_id": doc["doc_id"],
                    }
                )

        # Deduplicate by entity_id
        seen = set()
        unique = []
        for e in entities:
            if e["entity_id"] not in seen:
                seen.add(e["entity_id"])
                unique.append(e)

        return unique[:10]  # Limit per doc

    def _infer_relations(self, doc: sqlite3.Row, entities: list[dict]) -> list[dict]:  # type: ignore[reportUndefinedVariable]
        """推断实体间关系。"""
        relations = []
        for i, e1 in enumerate(entities):
            for e2 in entities[i + 1 :]:
                relations.append(
                    {
                        "source": e1["entity_id"],
                        "predicate": "related_to",
                        "target": e2["entity_id"],
                        "confidence": min(e1["confidence"], e2["confidence"]) * 0.8,
                    }
                )
        return relations

    def ensure_meta_table(self):
        """确保元数据表存在。"""
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS _auto_build_meta (
                doc_id TEXT PRIMARY KEY,
                processed_at TEXT NOT NULL
            )
        """)
        self.conn.commit()

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None


if __name__ == "__main__":
    builder = AutoBuilder()
    builder.ensure_meta_table()
    result = builder.run_batch(limit=10)
    print(f"Processed: {result['processed']}, Entities: {result['entities']}, Relations: {result['relations']}")
    builder.close()
