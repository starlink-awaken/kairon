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
from pathlib import Path
import sqlite3
from datetime import datetime
from typing import Any

from kos.config import get_artifact_path
from kos.db import get_connection
from kos.tokenize import _tokens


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
                        # 保护门 (run_batch 重开前置, 报告 §4.2): 已有高置信实体
                        # (SSOT 导入 0.9/人工核对 >=0.85) 不被批量抽取 REPLACE 覆盖
                        # ——重抽的 0.45-0.7 置信+空描述会冲掉人工资产.
                        row = self.conn.execute(
                            "SELECT confidence FROM kos_entities WHERE entity_id = ?",
                            (e["entity_id"],)).fetchone()
                        if row is not None and float(row[0]) >= self.PROTECT_CONFIDENCE:
                            stats["protected"] = stats.get("protected", 0) + 1
                            continue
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

    # ── 抽取入池垃圾门 (2026-12-18 治本, 判例 J28) ─────────
    # LLM 慢道全量批坐实: 1693 条垃圾实体全部出生自 Pattern1/2 的 title/heading 抽取
    # (URI 残片/模板占位符/构建产物名/章节编号标题)。此门在"建实体之前"拦截,
    # 与 refine_concept_types 的 _SECTION_TITLE_RE (建后不细分) 分工: 门在池前, 细分在池后。
    _EXTRACT_DENY_RE = re.compile(
        r"://"                          # URI scheme (bos:// http:// 等)
        r"|\{+[^}]*\}+"                 # 模板占位符 {APP_NAME}/{{xxx}}
        r"|^(?:§|[0-9]+(?:\.[0-9]+)*[.、\s]?|[一二三四五六七八九十]+、)"  # 章节/编号标题
    )
    _EXTRACT_DENY_EXACT = frozenset({
        "package-lock", "package.json", "migrations", "node_modules",
        "tsconfig.json", "webpack.config.js", ".gitignore", "dist", "build",
        "requirements.txt", "pyproject.toml", "setup.py", "makefile",
    })

    @classmethod
    def _is_extraction_garbage(cls, label: str) -> bool:
        """入池垃圾门: URI/占位符/章节编号/构建产物名 → 不建实体."""
        s = label.strip().lower()
        return (
            "://" in label
            or bool(cls._EXTRACT_DENY_RE.search(label))
            or s in cls._EXTRACT_DENY_EXACT
        )

    def _extract_entities(self, doc: sqlite3.Row) -> list[dict]:  # type: ignore[reportUndefinedVariable]
        """从文档中提取实体（规则+模式）。"""
        entities = []
        body = doc["body"] or ""

        # Pattern 1: Title-based (proper nouns)
        title = doc["title"] or ""
        if title and not title.startswith("[") and not self._is_extraction_garbage(title):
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
            if 2 <= len(heading) <= 50 and not self._is_extraction_garbage(heading):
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

    # ── SSOT 关系表导入（global-relations.md，谓词真实化 INC-20261215g）───
    # 「关系/global-relations.md」是跨域实体关系 SSOT（markdown 表格、slug 体系），
    # 历史上被一次性脚本原样灌库 → 两端 slug 与实体表中文 ID 断裂（169+147 条
    # 悬挂，图谱/doc 关系区不可见）。本导入器三层解析、不猜原则：
    #   1. 拼音可机械核对的 person slug → 中文实体 ID（内置映射表逐一人工核对
    #      过才准进，勿自动扩——拼音→汉字不唯一，person-hexi≠[REDACTED] 的拼音判例：
    #      person-he-chao 才是良乡医院三医联系人[REDACTED]）；
    #   2. org/proj/domain slug → 括号内中文名两遍扫描（第一遍收集 slug→label
    #      全局映射，第二遍解析关系行——无括号行也吃到带括号行的映射）；
    #   3. 裸中文名 target 按组织后缀判型 ensure。
    # 解析不了（人名无映射、括号是职位非人名如「(区委书记)」）跳过并计数，
    # 绝不建「区委书记」这种伪人名实体。旧 slug 悬挂行主键不同会残留，删除
    # 属删除类操作，走清单报批（dry_run 报告 stale_slug_rows 计数）。
    SSOT_DOC_SUFFIX = "关系/global-relations.md"
    SSOT_SOURCE = "global-relations.md"
    SSOT_PERSON_MAP = {
        "person-xia-mingxing": "[REDACTED]", "person-qin-zhangyao": "[REDACTED]",
        "person-xia-dengfeng": "[REDACTED]", "person-wang-shuhui": "[REDACTED]",
        "person-zhang-xiuying": "[REDACTED]", "person-qin-lianhe": "[REDACTED]",
        "person-yao-xiaochun": "[REDACTED]", "person-xia-rui": "[REDACTED]",
        "person-xia-weizhen": "[REDACTED]", "person-chao-xu": "[REDACTED]",
        "person-li-tianyu": "[REDACTED]", "person-duan-jiliang": "[REDACTED]",
        "person-guo-haibin": "[REDACTED]", "person-he-chao": "[REDACTED]",
    }
    # 目标侧括号是职位（人名档 target 偶尔带职位括号）——person slug 无拼音
    # 映射时即便括号有词也跳过：职位不是实体名。
    SSOT_TABLE_RE = re.compile(
        r"^\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|")
    # slug 前缀白名单（生产 SSOT 实测形态；finance-budget-2026 无标准前缀头）
    SSOT_PREFIXES = ("person-", "org-", "proj-", "domain-", "finance-budget")
    # 裸名 target 的组织性谓词：works_at/previously_at/supplies_to 等的客体
    # 几乎必是组织（奇虎360/美团等无后缀公司名靠这个判型，比词表稳）
    SSOT_ORG_PREDICATES = ("works_at", "previously_at", "previously_seconded_to",
                           "supplies_to", "manages", "supervised_by", "leads",
                           "co-leads", "contracted_by", "collaborates_with")
    # 「·」后半命中 → 剥离修饰段（良乡医院·三医联系人→良乡医院）。
    # 职位词 + 医院等级词（三级综合等）；精保院等别名段不命中 → 保留整名
    # （判例：宁全勿斩，别名内嵌无害，重复由 ensure 去重）
    SSOT_ROLE_WORDS = ("联系人", "责任人", "专管员", "书记", "副校长", "分管",
                       "一把手", "战略层", "对接", "理事长", "职称", "职务",
                       "三级综合", "三级甲等", "二级综合", "一级综合")
    # 裸名以职务词结尾 = 职务不是机构（「区委书记」「中心主任」「大学城管
    # 委会主任」——含「委/中心/管委会」能过机构词校验但是伪组织, 2026-12-16
    # dry-run 审签第三次抓出）
    SSOT_ROLE_SUFFIXES = ("一把手", "董事长", "书记", "主任", "校长", "副校长",
                          "理事长", "负责人")
    # 括号段缺机构词 → 是关系/时间/项目说明（借调关系/2026-04-13~），丢弃回落映射
    SSOT_ORG_MARKERS = ("医院", "委", "局", "中心", "公司", "大学", "学院", "集团",
                        "管委会", "研究院", "银行", "协会", "基金会", "门诊")

    @classmethod
    def _clean_ssot_label(cls, label: str) -> str:
        """org 档 label 清洗：逗号截断 → 职位段剥离 → 机构词校验（失败返 ""）。

        仅用于 org- 前缀；proj-/domain-/finance 档的项目名不做机构校验。
        """
        name = re.split(r"[，,]", label.strip())[0].strip()
        if "·" in name:
            head, _, tail = name.partition("·")
            if any(w in tail for w in cls.SSOT_ROLE_WORDS):
                name = head.strip()
        if not any(w in name for w in cls.SSOT_ORG_MARKERS):
            return ""
        if name.endswith(cls.SSOT_ROLE_SUFFIXES):
            # 「产投集团董事长」「卫健委一把手」——职务后缀前的部分若仍是
            # 完整机构名 (长度>=3 且含机构词) 则剥后缀留机构; 纯职务 (「区委
            # 书记」剥完「区委」太短) 丢弃
            for suf in cls.SSOT_ROLE_SUFFIXES:
                if name.endswith(suf):
                    stem = name[: -len(suf)].strip()
                    if len(stem) >= 3 and any(w in stem for w in cls.SSOT_ORG_MARKERS):
                        return stem
                    return ""
        return name

    @classmethod
    def _split_ssot_token(cls, tok: str) -> tuple[str, str | None]:
        """拆 `slug (label)` → (slug, label)；裸 token → (token, None)。"""
        pref = "|".join(re.escape(p) for p in cls.SSOT_PREFIXES)
        m = re.match(rf"^((?:{pref})[\w\-]*)\s*[（(](.+?)[)）]\s*$", tok.strip())
        if m:
            return m.group(1), m.group(2)
        return tok.strip(), None

    def import_ssot_relations(self, dry_run: bool = False) -> dict[str, Any]:
        # 真名映射走运行时数据文件 <KOS_HOME>/config/ssot-person-map.json
        # (KOS_HOME 不入 git, 代码仓保持脱敏基座; 2026-12-16 判例: 开源脱敏
        # 后往代码写真名 = 打回脱敏). 文件缺席时维持代码默认不动.
        import json as _json
        _map_file = Path(str(self.db_path)).parent / "config" / "ssot-person-map.json"
        try:
            _file_map = {k: v for k, v in _json.loads(
                _map_file.read_text(encoding="utf-8")).items() if not k.startswith("_")}
            self.SSOT_PERSON_MAP = {**dict(self.SSOT_PERSON_MAP), **_file_map}
        except (FileNotFoundError, ValueError):
            pass
        """导入 global-relations.md 的 SSOT 关系表（幂等，INSERT OR REPLACE）。

        dry_run=True 只产出报告不落库（真跑前置审签门，沿用 run_batch 判例）。
        """
        doc = self.conn.execute(
            "SELECT doc_id, title, body FROM documents "
            "WHERE canonical_path LIKE ? ORDER BY updated_at DESC LIMIT 1",
            (f"%{self.SSOT_DOC_SUFFIX}%",),
        ).fetchone()
        if doc is None:
            return {"error": "ssot doc not found"}

        rows: list[tuple[str, str, str, float]] = []
        skipped: list[str] = []
        # 第一遍：解析行 + 收集 slug→label 全局映射（括号只在部分行出现）
        slug_label: dict[str, str] = {}
        parsed = []
        for ln in (doc["body"] or "").splitlines():
            m = self.SSOT_TABLE_RE.match(ln)
            if not m:
                continue
            subj, pred, obj, conf_tok = (g.strip() for g in m.groups())
            if subj.startswith(("-", ":")) or set(pred) <= {"-", ":", " "}:
                continue  # 分隔行
            if subj in ("主体", "主体slug", "主体 slug", "slug") or pred == "关系":
                continue  # 表头行（中/英形态都拦）
            parsed.append((subj, pred, obj, conf_tok))
            for tok in (subj, obj):
                base, label = self._split_ssot_token(tok)
                if not label:
                    continue
                if base.startswith("org-"):
                    clean = self._clean_ssot_label(label)
                else:  # proj-/domain-/finance：项目名截逗号即可，不做机构校验
                    clean = re.split(r"[，,]", label.strip())[0].strip()
                if clean:
                    slug_label.setdefault(base, clean)

        conf_map = {"confirmed": 0.95, "reported": 0.7}
        stats: dict[str, Any] = {
            "doc_id": doc["doc_id"], "table_rows": len(parsed),
            "entities_created": [], "relations": 0, "skipped": skipped,
        }
        # 旧 slug 悬挂行（source=SSOT 且两端不在实体表）主键与中文新行不同，
        # 导入后残留，删除属删除类操作走清单报批——真跑后另行清点，dry 不猜数
        _seen_new: set[str] = set()

        def resolve(tok: str, pred: str) -> tuple[str, str] | None:
            """token → (entity_id, type)；解析不了返回 None（不猜）。"""
            base, label = self._split_ssot_token(tok)
            if base.startswith("person-"):
                name = self.SSOT_PERSON_MAP.get(base)
                return (name, "Person") if name else None
            if base.startswith("org-"):
                name = self._clean_ssot_label(label) if label else ""
                name = name or slug_label.get(base)
                if not name:
                    return None
                return name, "Organization"
            if base.startswith(("proj-", "domain-", "finance-budget")):
                name = re.split(r"[，,]", (label or "").strip())[0].strip() or slug_label.get(base)
                if not name:
                    return None
                return name, "Concept"
            # 裸中文/英文名 target：组织后缀或组织性谓词 → Organization
            etype = ("Organization" if any(s in base for s in self.ORG_SUFFIXES)
                     or pred in self.SSOT_ORG_PREDICATES else "Concept")
            return base, etype

        def ensure(name: str, etype: str) -> str:
            if name in _seen_new:
                return name
            _seen_new.add(name)
            row = self.conn.execute(
                "SELECT entity_id FROM kos_entities WHERE entity_id = ?", (name,)).fetchone()
            if row is None:
                stats["entities_created"].append(f"{etype}:{name}")
                if not dry_run:
                    self.conn.execute(
                        "INSERT INTO kos_entities (entity_id, entity_type, label, "
                        "aliases, description, zone, confidence) "
                        "VALUES (?, ?, ?, '', ?, 'default', 0.9)",
                        (name, etype, name, f"SSOT global-relations.md 导入"))
            return name

        for subj, pred, obj, conf_tok in parsed:
            s = resolve(subj, pred)
            o = resolve(obj, pred)
            if s is None or o is None:
                skipped.append(f"{subj} --{pred}--> {obj}")
                continue
            src = ensure(*s)
            dst = ensure(*o)
            conf = conf_map.get(conf_tok.lower(), 0.7)
            rows.append((src, pred, dst, conf))

        if not dry_run and rows:
            now = datetime.now().isoformat(timespec="seconds")
            self.conn.executemany(
                "INSERT OR REPLACE INTO kos_relations "
                "(source_id, relation_type, target_id, confidence, source, updated_at, predicate) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(r[0], r[1], r[2], r[3], self.SSOT_SOURCE, now, r[1]) for r in rows])
            self.conn.commit()
        stats["relations"] = len(rows)
        return stats

    def ensure_meta_table(self):
        """确保元数据表存在。"""
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS _auto_build_meta (
                doc_id TEXT PRIMARY KEY,
                processed_at TEXT NOT NULL
            )
        """)
        self.conn.commit()

    # ── 概念孤岛补链 ────────────────────────────────────────

    # run_batch 重开的实体保护阈值: 库内已有 >= 该置信的实体跳过 REPLACE
    PROTECT_CONFIDENCE = 0.85

    # 补链只挂 FTS 命中数在 [3, LINK_MAX_DOC_HITS] 的实体: 下限挡噪声 (偶发
    # 字碰撞), 上限挡超泛词 (命中半个库的 label 挂 top5 对 gra 臂供血是噪声).
    LINK_MIN_DOC_HITS = 3
    LINK_MAX_DOC_HITS = 2000
    LINK_PER_ENTITY = 5
    # deep 二轮: 全词 AND 命中不足的中文 label, 用前两 token bigram 降级再
    # 搜一次 (「全局架构差额分析」全词 0 命中, 「全局 架构」命中 2+). 命中门
    # 放低到 2, relevance 上限压到 0.5 — 低置信链进 gra 臂够用, 不冒充主判定.
    LINK_DEEP_MIN_HITS = 2
    LINK_DEEP_MAX_DOC_HITS = 500
    LINK_DEEP_RELEVANCE_MAX = 0.5
    # deep 二轮两道垃圾门: bigram 含虚词 (「工位 与」= 匹配所有含「与」的文
    # 档) 与 title-clone 形态 (「ADR: xxx」「Team: xxx」是卡名不是概念)
    LINK_STOP_TOKENS = {"的", "与", "和", "及", "或", "在", "为", "对", "中", "之"}
    _DEEP_CLONE_RE = re.compile(r"^[A-Za-z]+ *[:：]")

    # ── 元模型 (metamodel) ────────────────────────────────
    # 类型层级: parent 指向上级类型 (Concept 为泛型根); color 对齐 web 维度色
    ENTITY_TYPE_META: list[tuple[str, str, str, str, str]] = [
        # (type, parent, display_name, color, description)
        ("Concept", "", "概念", "var(--indigo)", "泛型根——未细分概念的兜底类型"),
        ("Person", "", "人物", "var(--seal)", "自然人 (SSOT 人工映射或文档抽取)"),
        ("Organization", "", "组织", "var(--moss)", "机构/公司/医院/政府单位"),
        ("Project", "Concept", "项目", "var(--teal)", "有目标有周期的工作单元"),
        ("Event", "Concept", "事件", "var(--amber)", "时间点或时间段发生的事"),
        ("Document", "Concept", "文档", "var(--ink2)", "文档本体作为实体 (自引用)"),
        ("Technology", "Concept", "技术", "var(--indigo)", "工具/框架/技术名词"),
        ("Method", "Concept", "方法", "var(--indigo)", "方法论/流程/做法"),
        ("Metric", "Concept", "指标", "var(--amber)", "可量化测度的名词"),
        ("system", "", "系统实体", "var(--ink3)", "索引器管道自身实体 (KOS/CARDS 等)"),
        ("location", "", "地点", "var(--moss)", "地理位置/场所 (漂移检查补注册, 判例: 金隅畅和园)"),
        ("Section", "Document", "章节", "var(--ink3)", "文档章节锚——C: 前缀章节标题实体存量迁移 (治本 A 案, 2026-12-18 呈批批准)"),
    ]
    # 谓词约束: domain/range 为 entity_type; SSOT_ORG_PREDICATES 的结晶
    PREDICATE_META: list[tuple[str, str, str, float, str]] = [
        # (predicate, domain, range_type, confidence_floor, description)
        ("works_at", "Person", "Organization", 0.85, "任职关系 (SSOT 确认级)"),
        ("previously_at", "Person", "Organization", 0.85, "既往任职"),
        ("manages", "Person", "Organization", 0.7, "管理"),
        ("leads", "Person", "Organization", 0.85, "领导 (SSOT)"),
        ("supervised_by", "Organization", "Organization", 0.7, "上下级单位"),
        ("supplies_to", "Organization", "Organization", 0.7, "供应"),
        ("collaborates_with", "Organization", "Organization", 0.7, "协作"),
        ("married_to", "Person", "Person", 0.9, "婚姻 (SSOT)"),
        ("parent_of", "Person", "Person", 0.9, "亲子 (SSOT)"),
        ("child_of", "Person", "Person", 0.9, "反向亲子"),
        ("contact_for", "Person", "Organization", 0.85, "对接联系人"),
        ("related_to", "", "", 0.0, "泛共现兜底 (无约束)"),
        ("discusses", "", "Concept", 0.0, "文档-主题共现"),
        ("part_of", "", "", 0.0, "部分-整体"),
        # 漂移检查首跑补注册 (2026-12-17): 库内已存在但未登记的写面
        ("involves", "Person", "Organization", 0.85, "人员参与/涉及 (SSOT 导入, 832 条)"),
        ("supervises", "Person", "Person", 0.7, "督导 (孤例补登记)"),
        ("sibling_of", "Person", "Person", 0.9, "同辈 (SSOT)"),
        ("responsible_for", "Person", "", 0.7, "负责 (range 宽)"),
        ("previously_seconded_to", "Person", "Organization", 0.85, "既往借调"),
    ]

    # ── 概念细分 (结构化第二级) ──────────────────────────
    # 规则道: label 后缀模式判型 (dry-run 审签门默认, --commit 落库)。
    # 纯英文 label 9658 条质量混杂 (真技术词+抽取噪声), 规则道不碰——LLM 慢道。
    CONCEPT_REFINE_RULES: list[tuple[str, str]] = [
        # (子类, 后缀词元组) — 顺序即优先级; 只认 endswith (含分支短词误分判例)
        ("Method", ("方法论", "方法", "流程", "步骤", "模式")),
        ("Technology", ("技术", "框架", "数据库", "语言", "协议", "算法", "引擎", "网关", "中间件")),
        ("Metric", ("指标", "度量", "基线", "阈值")),
        ("Project", ("项目", "工程", "计划书", "路线图")),
        ("Event", ("会议", "事故", "复盘", "发布", "里程碑")),
    ]

    # 伪技术框架: "xx理论框架/分析框架" 是概念不是技术 — 排除词须紧贴"框架"前 (判例: 个人知识管理理论框架)
    _PSEUDO_FRAMEWORK_RE = re.compile(r"(?:理论|分析|概念|认知|思维|评估|评价)框架$")

    # 章节标题模式: "1. xxx" / "四、xxx" / "§N xxx" / "0.1 xxx" — ingest 把标题建成实体的历史垃圾
    _SECTION_TITLE_RE = re.compile(r"^(?:[0-9]+(?:\.[0-9]+)*[.、\s]|[一二三四五六七八九十]+、|§)")

    def refine_concept_types(self, dry_run: bool = True) -> dict[str, Any]:
        """泛型 Concept → 元模型子类 (规则道, 后缀模式).

        只动 entity_type (类型细分不改置信/描述); 已是子类的实体不回退;
        bos:// URI 与纯 ASCII label 不碰 (前者是内部资源标识, 后者 LLM 慢道)。
        dry-run 默认审签门——26485 Concept 的大手术, 样本先审再 --commit。
        """
        stats: dict[str, Any] = {"refined": 0, "by_type": {}, "sample": {}, "dry_run": dry_run}
        rows = self.conn.execute(
            "SELECT entity_id, label FROM kos_entities WHERE entity_type='Concept'").fetchall()
        updates: list[tuple[str, str]] = []
        for r in rows:
            label = str(r["label"] or "")
            if not label or label.startswith("bos://"):
                continue
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .+/_-]*", label):
                continue  # 纯 ASCII → LLM 慢道
            if self._SECTION_TITLE_RE.match(label):
                continue  # 章节标题实体 (ingest 历史垃圾, 留实体治理轨)
            for sub, suffixes in self.CONCEPT_REFINE_RULES:
                if sub == "Technology" and self._PSEUDO_FRAMEWORK_RE.search(label):
                    continue  # 理论框架类伪技术词
                if any(label.endswith(suf) for suf in suffixes):
                    updates.append((sub, str(r["entity_id"])))
                    stats["by_type"][sub] = stats["by_type"].get(sub, 0) + 1
                    if len(stats["sample"].setdefault(sub, [])) < 8:
                        stats["sample"][sub].append(label[:24])
                    break
        stats["refined"] = len(updates)
        if not dry_run and updates:
            self.conn.executemany(
                "UPDATE kos_entities SET entity_type=? WHERE entity_id=?", updates)
            self.conn.commit()
        return stats

    def ensure_metamodel(self) -> dict[str, int]:
        """建元模型表并灌入类型层级/谓词约束 (幂等 INSERT OR REPLACE).

        元建模实义: 散在代码常量 (SSOT_ORG_PREDICATES/类型色标) 的本体知识
        结晶为库内元数据——/modeling 页与一致性检查都从这读, 代码常量退位为
        种子。auto_builder 真跑属授权写面 (INC-20261215g 同源)。
        """
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS kos_entity_type_meta (
                type TEXT PRIMARY KEY, parent TEXT, display_name TEXT,
                color TEXT, description TEXT);
            CREATE TABLE IF NOT EXISTS kos_predicate_meta (
                predicate TEXT PRIMARY KEY, domain TEXT, range_type TEXT,
                confidence_floor REAL, description TEXT);
        """)
        self.conn.executemany(
            "INSERT OR REPLACE INTO kos_entity_type_meta VALUES (?,?,?,?,?)",
            self.ENTITY_TYPE_META)
        self.conn.executemany(
            "INSERT OR REPLACE INTO kos_predicate_meta VALUES (?,?,?,?,?)",
            self.PREDICATE_META)
        self.conn.commit()
        return {"types": len(self.ENTITY_TYPE_META), "predicates": len(self.PREDICATE_META)}

    def link_concept_islands(self, dry_run: bool = True, deep: bool = False) -> dict[str, Any]:
        """给无文档关联的 Concept 实体回填 kos_entity_docs (gra 臂供血).

        背景: 历史列名死局时期 run_batch 标记了全库 meta 却没写关联, 存量
        26k 实体成孤岛 (kos_entity_docs 仅 922 行). 本方法用 FTS 按 label
        搜文档回填关联, 不动实体/关系/meta — 影响面只有关联表, INSERT OR
        IGNORE 不覆盖既有关联. 默认 dry-run (审签门), --commit 落库.
        """
        stats: dict[str, Any] = {
            "islands": 0, "linked_entities": 0, "links": 0,
            "skipped_low_hits": 0, "skipped_broad": 0, "sample": [],
            "deep": {"linked_entities": 0, "links": 0, "sample": []},
        }
        low_hits_queue: list[tuple[Any, list[str]]] = []
        islands = self.conn.execute(
            """SELECT entity_id, label FROM kos_entities e
               WHERE e.entity_type = 'Concept' AND length(e.label) >= 2
                 AND NOT EXISTS (SELECT 1 FROM kos_entity_docs ed
                                 WHERE ed.entity_id = e.entity_id)"""
        ).fetchall()
        stats["islands"] = len(islands)

        for ent in islands:
            label = ent["label"]
            # 垃圾 label 过滤: 纯 ASCII 连字符 slug (family-workflows 这类是
            # ID 不是词, FTS 命中的是文件名碰撞) 与首字符非词字符 (。clash)。
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", label):
                continue
            if not re.match(r"[\w一-鿿(（\[「「《]", label):
                continue
            # label 切词后 AND 拼接 — 库内正文是 jieba 空格分词形态, 无空格
            # 中文 label 直接短语匹配恒 0 命中 (2026-12-16 实测「孩子教育」
            # 原文 0 命中, 切成 "孩子" "教育" 后 3 命中)。
            toks = _tokens(label)
            match = " ".join(f'"{t}"' for t in toks) if toks else f'"{label}"'
            try:
                rows = self.conn.execute(
                    """SELECT d.doc_id, f.rank FROM documents_fts f
                       JOIN documents d ON d.doc_id = f.doc_id
                       WHERE documents_fts MATCH ?
                       ORDER BY f.rank DESC LIMIT ?""",
                    (match, self.LINK_PER_ENTITY),
                ).fetchall()
            except sqlite3.OperationalError:
                continue
            # 命中总数单独数一次 (超出 per-entity 上限的也要计入广度判断)
            try:
                total = self.conn.execute(
                    "SELECT COUNT(*) FROM documents_fts WHERE documents_fts MATCH ?",
                    (match,),
                ).fetchone()[0]
            except sqlite3.OperationalError:
                continue
            if total < self.LINK_MIN_DOC_HITS:
                stats["skipped_low_hits"] += 1
                if deep and len(toks) >= 2:
                    low_hits_queue.append((ent, toks))
                continue
            if total > self.LINK_MAX_DOC_HITS:
                stats["skipped_broad"] += 1
                continue
            if not rows:
                continue
            stats["linked_entities"] += 1
            stats["links"] += len(rows)
            if len(stats["sample"]) < 8:
                stats["sample"].append(
                    {"label": label, "doc_hits": total,
                     "top_titles": [self.conn.execute(
                         "SELECT title FROM documents WHERE doc_id = ?", (r["doc_id"],)
                     ).fetchone()[0][:20] for r in rows[:3]]})
            if not dry_run:
                # rank 越大越相关 (bm25 取负); 归一到 [0.3, 0.8] 挡极端值.
                max_rank = rows[0]["rank"] if rows[0]["rank"] > 0 else 1.0
                self.conn.executemany(
                    "INSERT OR IGNORE INTO kos_entity_docs (entity_id, doc_id, relevance) "
                    "VALUES (?, ?, ?)",
                    [(ent["entity_id"], r["doc_id"],
                      min(0.8, max(0.3, 0.3 + 0.5 * (r["rank"] / max_rank))))
                     for r in rows])
        # deep 二轮: 全词命中不足的 label 用前两 token bigram 降级再搜.
        for ent, toks in low_hits_queue:
            if self._DEEP_CLONE_RE.match(ent["label"]):
                continue
            if any(t in self.LINK_STOP_TOKENS for t in toks[:2]):
                continue
            # 单字 token 在 3 万篇库必泛 (「一」「下」命中数百) — bigram 任一
            # token 单字即跳
            if any(len(t) < 2 for t in toks[:2]):
                continue
            match = " ".join(f'"{t}"' for t in toks[:2])
            try:
                rows = self.conn.execute(
                    """SELECT d.doc_id, f.rank FROM documents_fts f
                       JOIN documents d ON d.doc_id = f.doc_id
                       WHERE documents_fts MATCH ?
                       ORDER BY f.rank DESC LIMIT ?""",
                    (match, self.LINK_PER_ENTITY),
                ).fetchall()
                total = self.conn.execute(
                    "SELECT COUNT(*) FROM documents_fts WHERE documents_fts MATCH ?",
                    (match,),
                ).fetchone()[0]
            except sqlite3.OperationalError:
                continue
            # bigram 泛碰撞挡 (「Team kos」类 title-clone 实体命中 1424 篇 —
            # 挂 top5 对 gra 臂纯噪声), deep 上限比首轮更严
            if total < self.LINK_DEEP_MIN_HITS or total > self.LINK_DEEP_MAX_DOC_HITS:
                continue
            if not rows:
                continue
            stats["deep"]["linked_entities"] += 1
            stats["deep"]["links"] += len(rows)
            if len(stats["deep"]["sample"]) < 8:
                stats["deep"]["sample"].append(
                    {"label": ent["label"], "doc_hits": total, "bigram": toks[:2]})
            if not dry_run:
                max_rank = rows[0]["rank"] if rows[0]["rank"] > 0 else 1.0
                self.conn.executemany(
                    "INSERT OR IGNORE INTO kos_entity_docs (entity_id, doc_id, relevance) "
                    "VALUES (?, ?, ?)",
                    [(ent["entity_id"], r["doc_id"],
                      min(self.LINK_DEEP_RELEVANCE_MAX,
                          max(0.25, 0.25 + 0.25 * (r["rank"] / max_rank))))
                     for r in rows])
        if not dry_run:
            self.conn.commit()
        return stats

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None


if __name__ == "__main__":
    import sys

    if "--refine-concepts" in sys.argv:
        # 概念细分 (规则道): 默认 dry-run 审签, --commit 落库
        import json as _json
        builder = AutoBuilder()
        print(_json.dumps(
            builder.refine_concept_types(dry_run="--commit" not in sys.argv),
            ensure_ascii=False, indent=2))
        builder.close()
    elif "--metamodel" in sys.argv:
        # 元模型初始化: 建表+灌类型层级/谓词约束 (幂等)
        builder = AutoBuilder()
        import json as _json
        print(_json.dumps(builder.ensure_metamodel(), ensure_ascii=False))
        builder.close()
    elif "--reopen" in sys.argv:
        # 选择性重开: 只清指定 zone 的 _auto_build_meta (列名死局时代假标记),
        # 历史真标记与其它 zone 不动。--zone 必填; 配合 --dry-run 先看将清
        # 多少行, 不带 --dry-run 直接清。
        zone = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--zone=")), "")
        if not zone:
            print("--reopen 需要 --zone=<zone>")
            sys.exit(2)
        limit = next((int(a.split("=", 1)[1]) for a in sys.argv
                      if a.startswith("--limit=")), 0)  # 0 = 整 zone
        scope = ("SELECT doc_id FROM documents WHERE zone = ? "
                 "ORDER BY updated_at DESC"
                 + (f" LIMIT {int(limit)}" if limit else ""))
        builder = AutoBuilder()
        if "--dry-run" in sys.argv:
            n = builder.conn.execute(
                "SELECT COUNT(*) FROM _auto_build_meta ab JOIN documents d "
                "ON d.doc_id = ab.doc_id WHERE d.zone = ?", (zone,)).fetchone()[0]
            total = builder.conn.execute(
                "SELECT COUNT(*) FROM documents WHERE zone = ?", (zone,)).fetchone()[0]
            print(f"reopen dry-run: zone={zone} 共 {total} 篇 / 已标记 {n} 条"
                  + (f" / --limit={limit} 只清最近 {min(limit, total)} 篇的标记" if limit else ""))
        else:
            cur = builder.conn.execute(
                "DELETE FROM _auto_build_meta WHERE doc_id IN (" + scope + ")", (zone,))
            builder.conn.commit()
            print(f"reopen: zone={zone} 清除 {cur.rowcount} 条 meta 标记"
                  + (" (最近窗口)" if limit else " (整 zone)"))
        builder.close()
    elif "--ssot" in sys.argv:
        # SSOT 关系导入：默认 dry-run（审签门），--commit 才落库（auto_builder
        # 真跑属既有授权写面，INC-20261215g）
        builder = AutoBuilder()
        report = builder.import_ssot_relations(dry_run="--commit" not in sys.argv)
        import json as _json
        print(_json.dumps(report, ensure_ascii=False, indent=2))
        builder.close()
    elif "--link-islands" in sys.argv:
        # 概念孤岛补链：默认 dry-run（审签门），--commit 才落库；--deep 开
        # bigram 降级二轮（低置信链，relevance 上限 0.5）
        builder = AutoBuilder()
        report = builder.link_concept_islands(
            dry_run="--commit" not in sys.argv, deep="--deep" in sys.argv)
        import json as _json
        print(_json.dumps(report, ensure_ascii=False, indent=2))
        builder.close()
    elif "--batch" in sys.argv:
        # 批量抽取: --dry-run 只出谓词分布报告 (审签门), 真跑写库
        import json as _json
        limit = next((int(a.split("=", 1)[1]) for a in sys.argv
                      if a.startswith("--limit=")), 10)
        builder = AutoBuilder()
        builder.ensure_meta_table()
        result = builder.run_batch(limit=limit, dry_run="--dry-run" in sys.argv)
        print(_json.dumps(result, ensure_ascii=False, indent=2, default=str))
        builder.close()
    else:
        builder = AutoBuilder()
        builder.ensure_meta_table()
        result = builder.run_batch(limit=10)
        print(f"Processed: {result['processed']}, Entities: {result['entities']}, Relations: {result['relations']}")
        builder.close()
