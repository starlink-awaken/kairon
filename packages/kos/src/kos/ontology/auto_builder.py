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

    # ── 谓词语义化（SPEC-GENESIS-ITERATION-20261215 §3，F23 双重门）──────
    # 类型组合 × 触发词词典双重门：实体对所在文档文本须命中目标谓词的
    # 触发词词典才生成该谓词，否则降级 related_to 兜底（向后兼容）。
    # 词典控质量，不提阈值（0.45 + min×0.8 判例冻结，见上方阈值注释）。
    DISCUSS_TRIGGERS = ("讨论", "分析", "涉及", "谈到")
    # lead 12-15 裁定收紧：移除裸「部分」（「大部分情况下」断 part_of 属语义滥用，
    # 红队 F32 精神），「组成」收紧为「组成部分」，新增「下辖」。
    PART_OF_TRIGGERS = ("组成部分", "属于", "子域", "下辖")
    INVOLVES_TRIGGERS = ("参与", "负责", "承建")
    WORKS_AT_TRIGGERS = ("任职", "就职", "工作于", "同事")
    LOCATED_IN_TRIGGERS = ("位于", "坐落于")
    # 有序类型组合 → (谓词, 触发词词典)。Concept×Concept 的 discusses 默认
    # 与 part_of 词典升级在 _resolve_predicate 内单独处理（两词典都命中取
    # part_of——强断言须强证据，F32 修订）。方向按配对顺序断言（i<j 单边）。
    PREDICATE_RULES: dict[tuple[str, str], tuple[str, tuple[str, ...]]] = {
        ("Concept", "Person"): ("discusses", DISCUSS_TRIGGERS),
        ("Concept", "Organization"): ("involves", INVOLVES_TRIGGERS),
        ("Person", "Organization"): ("works_at", WORKS_AT_TRIGGERS),
        ("Organization", "location"): ("located_in", LOCATED_IN_TRIGGERS),
    }

    # ── 实体类型扩展（INC-20261215c）───────────────────────────────────
    # Pattern 1/2 只产 Concept → PREDICATE_RULES 的 Person/Organization 组合
    # 永不出现 (involves/works_at/located_in 不可达). 正文无 [[person-xxx]]
    # 显式标记 (实测 0 篇), 改用两条低误报规则:
    #   Pattern3 frontmatter author → Person (显式署名, 0.8 直接过准入)
    #   Pattern4 组织强后缀 → Organization (0.6 + 词频>=2, 偶发提及不入库)
    FRONTMATTER_AUTHOR_RE = re.compile(r"^author:\s*(.+)$", re.MULTILINE)
    ORG_SUFFIXES = ("医院", "公司", "大学", "学院", "研究院", "研究所", "协会",
                    "银行", "学校", "集团", "事务所", "门诊部", "诊所", "委员会",
                    "管理局", "卫生局", "卫健委", "出版社", "基金会")
    # 中文无词边界: 只锚定后缀位置, 再向前回溯到停用字/标点边界,
    # 避免「李四任职于仁济医院」被贪婪匹配成 9 字长串（实测踩坑）。
    ORG_SUFFIX_RE = re.compile("|".join(ORG_SUFFIXES))
    ORG_CHAR_RE = re.compile(r"[一-龥A-Za-z0-9·（）()]")
    # 只收结构性虚词——「和/都/也」等会吃掉「协和医院」「成都医院」等真名（实测踩坑）
    ORG_STOP_CHARS = set("的了在是于对从向到去把被让给使由以就该某本此这那各每我你他她它职任")
    ORG_FALSE_PREFIX = ("该", "某", "本", "此", "各", "一", "两", "这", "那", "每")
    # 泛指/抽象词（实测噪音: 智慧医院）+ 行政前缀泛指（市卫健委）
    ORG_FALSE_WHOLE = ("智慧医院", "互联网医院", "三甲医院", "社区医院", "综合医院",
                       "专科医院", "公立医院", "民营医院", "定点医院", "基层医院")
    ORG_ADMIN_PREFIX = ("市", "省", "县", "区", "州", "镇", "乡")

    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or get_artifact_path("retrievalDatabase")
        self._conn = None

    @property
    def conn(self):
        if self._conn is None:
            self._conn = get_connection(self.db_path)
        return self._conn

    def run_batch(self, limit: int = 100, dry_run: bool = False) -> dict[str, Any]:
        """运行一批自动构建。

        dry_run=True 时只产出谓词分布报告不落库不标记已处理——真跑落库前的
        前置审签门（SPEC §3 步骤 4：dry-run 报告发 lead 审，不审不跑）。
        """
        if dry_run:
            return self._dry_run_batch(limit)
        stats = {
            "processed": 0, "entities": 0, "relations": 0, "skipped": 0,
            "predicate_distribution": {},
        }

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
                        dist = stats["predicate_distribution"]
                        dist[r["predicate"]] = dist.get(r["predicate"], 0) + 1

                # Mark as processed
                self.conn.execute(
                    "INSERT OR REPLACE INTO _auto_build_meta (doc_id, processed_at) VALUES (?, ?)",
                    (doc["doc_id"], datetime.now().isoformat()),
                )
                stats["processed"] += 1

            except Exception:
                stats["skipped"] += 1

        self.conn.commit()
        self._record_run(stats)
        return stats

    def _dry_run_batch(self, limit: int) -> dict[str, Any]:
        """dry-run：不落库不标记，只出谓词分布报告（SPEC §3 步骤 4 前置门）。

        报告含各谓词条数 + 每谓词触发词命中样本至多 3 条
        （related_to 为兜底无触发词，样本记 co-occurrence，trigger=None）。
        """
        stats: dict[str, Any] = {
            "dry_run": True, "processed": 0, "skipped": 0,
            "entities_extracted": 0, "candidate_relations": 0,
            "predicate_distribution": {}, "samples": {},
        }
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
            except Exception:  # noqa: BLE001 — 与 run_batch 同口径，坏文档跳过
                stats["skipped"] += 1
                continue
            stats["processed"] += 1
            stats["entities_extracted"] += len(entities)
            stats["candidate_relations"] += len(relations)
            dist = stats["predicate_distribution"]
            samples = stats["samples"]
            for r in relations:
                p = r["predicate"]
                dist[p] = dist.get(p, 0) + 1
                bucket = samples.setdefault(p, [])
                if len(bucket) < 3:
                    bucket.append({
                        "source": r["source"], "target": r["target"],
                        "trigger": r.get("trigger"), "doc_id": doc["doc_id"],
                    })
        return stats

    def _record_run(self, stats: dict[str, Any]) -> None:
        """真跑运行记录落 kos_ontology_meta（w1 2026-12-14 格式，SPEC §3 步骤 6）。

        表不存在时静默跳过（测试临时库不建该表，保持哨兵兼容）。
        """
        has_meta = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='kos_ontology_meta'"
        ).fetchone()
        if not has_meta:
            return
        record = {
            "stop": f"batch-complete({stats['processed']})",
            "entities": stats["entities"],
            "relations": stats["relations"],
            "batch_size": stats["processed"],
            "skipped": stats["skipped"],
            "mode": "rule-based+predicate-v2 (type×dict dual gate, SPEC-GENESIS-ITERATION-20261215 §3)",
            "predicate_distribution": stats.get("predicate_distribution", {}),
            "direction_note": "pairing-order (i<j single edge); Concept×Concept/part_of 方向未定",
        }
        self.conn.execute(
            "INSERT OR REPLACE INTO kos_ontology_meta (key, value) VALUES (?, ?)",
            (datetime.now().strftime("%Y%m%dT%H%M%SZ"),
             json.dumps(record, ensure_ascii=False)),
        )
        self.conn.commit()

    def _extract_entities(self, doc: sqlite3.Row) -> list[dict]:  # type: ignore[reportUndefinedVariable]
        """从文档中提取实体（规则+模式）。"""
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

        # Pattern 3: frontmatter author → Person (显式署名优先, INC-20261215c)
        for m in self.FRONTMATTER_AUTHOR_RE.finditer(body[:2000]):
            author = m.group(1).strip().strip("\"'")
            # 排除占位符与流水线标识（实测 author: codex-execution-controller）
            if (
                1 <= len(author) <= 30
                and not author.startswith("{{")
                and not (author.isascii() and "-" in author)
            ):
                entities.append(
                    {
                        "entity_id": f"P:{author}",
                        "type": "Person",
                        "label": author,
                        "description": f"署名作者（{doc['title'] or doc['doc_id']}）"[:200],
                        "confidence": 0.8,
                        "source_doc_id": doc["doc_id"],
                    }
                )

        # Pattern 4: 组织强后缀 → Organization (0.6 准入 + 词频>=2 抗偶发提及)
        org_text = f"{title}\n{body[:3000]}"
        org_counts: dict[str, int] = {}
        for m in self.ORG_SUFFIX_RE.finditer(org_text):
            end = m.end()
            i = end - 1
            floor = max(0, end - 24)  # 名字最长 21 字（后缀占 2-4 字）
            while (
                i >= floor
                and self.ORG_CHAR_RE.match(org_text[i])
                and org_text[i] not in self.ORG_STOP_CHARS
            ):
                i -= 1
            label = org_text[i + 1 : end]
            label = label.lstrip("".join(sorted(self.ORG_STOP_CHARS)))
            if (
                len(label) < 4
                or label[0] in self.ORG_FALSE_PREFIX
                or label in self.ORG_FALSE_WHOLE
                or (label[0] in self.ORG_ADMIN_PREFIX and len(label) <= 5)
            ):
                continue
            org_counts[label] = org_counts.get(label, 0) + 1
        for label, cnt in org_counts.items():
            if cnt < 2:
                continue
            entities.append(
                {
                    "entity_id": f"O:{label}",
                    "type": "Organization",
                    "label": label,
                    "description": (body or "")[:200],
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
        """推断实体间关系（谓词语义化：SPEC-GENESIS-ITERATION-20261215 §3）。

        类型组合 × 触发词词典双重门（F23）：文档文本（title+body，子串匹配、
        大小写不敏感）须命中目标谓词的触发词词典才生成该谓词，否则降级
        related_to。confidence 机制不变：min×0.8（判例冻结，勿动）。
        方向按配对顺序断言（i<j 单边）；Concept×Concept 与 part_of 方向
        未定，沿用配对顺序，运行记录自注。
        """
        text = f"{doc['title'] or ''}\n{doc['body'] or ''}".lower()
        relations = []
        for i, e1 in enumerate(entities):
            for e2 in entities[i + 1 :]:
                predicate, trigger = self._resolve_predicate(e1["type"], e2["type"], text)
                rel = {
                    "source": e1["entity_id"],
                    "predicate": predicate,
                    "target": e2["entity_id"],
                    "confidence": min(e1["confidence"], e2["confidence"]) * 0.8,
                }
                if trigger:
                    rel["trigger"] = trigger  # 词典命中证据（dry-run 报告用）
                relations.append(rel)
        return relations

    @classmethod
    def _resolve_predicate(cls, t1: str, t2: str, text: str) -> tuple[str, str | None]:
        """类型组合 × 触发词词典 → (谓词, 命中触发词或 None)。

        - Concept×Concept：part_of 词典优先（升级，两词典都命中取 part_of），
          次 discusses 词典，都未命中降级 related_to；
        - 其余组合查 PREDICATE_RULES：命中词典出映射谓词，未命中降级；
        - 未登记组合一律 related_to 兜底（向后兼容）。
        """
        if t1 == "Concept" and t2 == "Concept":
            for trig in cls.PART_OF_TRIGGERS:
                if trig in text:
                    return "part_of", trig
            for trig in cls.DISCUSS_TRIGGERS:
                if trig in text:
                    return "discusses", trig
            return "related_to", None
        rule = cls.PREDICATE_RULES.get((t1, t2))
        if rule is None:
            return "related_to", None
        predicate, triggers = rule
        for trig in triggers:
            if trig in text:
                return predicate, trig
        return "related_to", None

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
