#!/usr/bin/env python3
# ruff: noqa
"""
KOS Hybrid Search Engine — 统一混合检索引擎

将 FTS5 关键词搜索、LanceDB 向量语义搜索、图谱遍历三路检索
通过 RRF (Reciprocal Rank Fusion) 融合为统一结果。

Usage:
    from kos.hybrid_search import HybridSearchEngine

    engine = HybridSearchEngine()

    # 混合检索 (自动选择最优路径)
    result = engine.search("数据治理", mode="hybrid", limit=10)

    # 仅关键词
    result = engine.search("数据治理", mode="keyword", limit=10)

    # 仅语义
    result = engine.search("数据治理", mode="semantic", limit=10)

    # 带上下文配置
    result = engine.search("数据治理", context={"mode": "detailed", "persona": "架构师"})

检索模式:
    keyword  - FTS5 全文检索 (jieba中文分词 + 提升排序)
    semantic - LanceDB 向量语义检索 (Qwen3-Embedding-8B)
    graph    - 图谱实体遍历 (多跳关系)
    hybrid   - RRF 融合三路结果 (默认)
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from kos.config import get_artifact_path
from kos.db import get_connection


# Governance state is time-sensitive and can remain in historical documents
# after the authoritative board has changed. Keep the source text intact, but
# expose a machine-readable warning so consumers do not treat a retrieved
# claim as current authorization or L4 acceptance.
_GOVERNANCE_CLAIM_MARKERS = (
    "对象级正式 L4",
    "中心级正式 L4",
    "系统级正式 L4",
)


class HybridSearchEngine:
    """统一混合检索引擎。

    将多种检索策略 (关键词/语义/图谱) 通过 RRF 融合，
    为 AI Agent 提供统一的知识检索入口。
    """

    def __init__(self, db_path: str | None = None, cache: "SearchCache | None" = None):  # type: ignore[reportUndefinedVariable]
        self.db_path = db_path or get_artifact_path("retrievalDatabase")
        self._conn = None
        self._cache = cache

    @property
    def cache(self) -> "SearchCache | None":  # type: ignore[reportUndefinedVariable]
        if self._cache is None:
            from kos.cache import SearchCache

            self._cache = SearchCache(db_path=self.db_path)
        return self._cache

    @cache.setter
    def cache(self, value: "SearchCache | None") -> None:  # type: ignore[reportUndefinedVariable]
        self._cache = value

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = get_connection(self.db_path)
        return self._conn

    def require_keyword_index_ready(self) -> None:
        """Fail closed for explicit keyword HTTP retrieval, including cache hits."""
        from kos.monitoring import verify_keyword_index_schema

        if not Path(str(self.db_path)).is_file():
            raise sqlite3.OperationalError("keyword index not initialized")
        verify_keyword_index_schema(self.conn)

    # ── 搜索入口 ────────────────────────────────────────────

    def search(
        self,
        query: str,
        mode: str = "hybrid",
        limit: int = 10,
        context: dict[str, Any] | None = None,
        use_cache: bool = True,
        *,
        zone: str | None = None,
        strict_keyword: bool = False,
    ) -> dict[str, Any]:
        """统一搜索入口。

        Args:
            query: 搜索查询。
            mode: 检索模式: keyword | semantic | graph | hybrid
            limit: 最大返回结果数。
            context: 上下文配置 {"mode": "concise|balanced|detailed", "persona": "...", "domain": "..."}
            use_cache: 是否使用缓存 (默认 True)。
            zone: Optional explicit keyword retrieval scope (not authorization).
            strict_keyword: Require shallow index readiness and propagate SQLite FTS failures.

        Returns:
            搜索结果 dict，包含 results、query_plan、sources 等。
        """
        t0 = time.monotonic()

        if not query or not query.strip():
            return {"query": query, "results": [], "count": 0, "error": "empty query"}

        query = query.strip()
        if zone is not None and (mode != "keyword" or not zone.strip()):
            raise ValueError("zone scope requires nonblank keyword mode")

        if strict_keyword:
            if mode != "keyword":
                raise ValueError("strict keyword readiness requires keyword mode")
            self.require_keyword_index_ready()

        # Semantic results depend on the active vector table and embedding
        # profile. Include that runtime state in the cache namespace so a
        # rebuild or a model-dimension correction cannot serve an old hybrid
        # result with stale source metadata.
        semantic_state: dict[str, Any] | None = None
        cache_variant: str | None = None
        if mode in {"semantic", "hybrid"}:
            try:
                from kos.semantic import status as semantic_status

                semantic_state = semantic_status()
            except Exception as exc:  # noqa: BLE001
                semantic_state = {"status": "unknown", "detail": str(exc)}
            cache_variant = json.dumps(
                {
                    key: semantic_state.get(key)
                    for key in (
                        "status",
                        "backend",
                        "documents",
                        "dimensions",
                        "table_dimensions",
                    )
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )

        if zone is not None:
            # Keep scoped keyword results separate from unscoped and other scopes.
            cache_variant = json.dumps({"keyword_zone_v1": zone}, ensure_ascii=False, separators=(",", ":"))

        # 0. 查缓存
        if use_cache and self._cache is not False:
            cached = self.cache.get(  # type: ignore[reportOptionalMemberAccess]
                query, mode, limit, variant=cache_variant
            )
            if cached is not None and (zone is None or all(
                isinstance(row, dict) and row.get("zone") == zone
                for row in cached.get("results", [])
            )):
                governance_warnings = self._annotate_governance_warnings(
                    cached.get("results", [])
                )
                cached["elapsed_ms"] = round((time.monotonic() - t0) * 1000, 2)
                if semantic_state and semantic_state.get("status") != "active":
                    # Cached keyword/graph results must retain the current semantic degradation signal.
                    cached["semantic_status"] = semantic_state
                if governance_warnings:
                    cached["governance_warnings"] = governance_warnings
                return cached

        # 1. 查询计划: 决定走哪些检索路径
        plan = self._plan_query(query, context)
        plan["mode"] = mode
        if zone is not None:
            plan["zone"] = zone

        # 2. 多路检索
        results: dict[str, list[dict]] = {}

        if mode == "keyword":
            if zone is None:
                if strict_keyword:
                    results["keyword"] = self._fts5_search(query, plan["keyword_limit"], strict=True)
                else:
                    results["keyword"] = self._fts5_search(query, plan["keyword_limit"])
                if plan["needs_graph"]:
                    results["graph"] = self._graph_search(query, plan["graph_limit"])
            else:
                if strict_keyword:
                    results["keyword"] = self._fts5_search(query, plan["keyword_limit"], zone=zone, strict=True)
                else:
                    results["keyword"] = self._fts5_search(query, plan["keyword_limit"], zone=zone)
                if plan["needs_graph"]:
                    results["graph"] = self._graph_search(query, plan["graph_limit"], zone=zone)
                # Defense in depth before fusion, never substitute this for SQL scoping.
                results = {key: [row for row in rows if row.get("zone") == zone]
                           for key, rows in results.items()}
        elif mode == "semantic":
            results["semantic"] = self._vector_search(query, plan["semantic_limit"])
        elif mode == "graph":
            results["graph"] = self._graph_search(query, plan["graph_limit"])
        else:  # hybrid
            if plan["needs_keyword"]:
                results["keyword"] = self._fts5_search(query, plan["keyword_limit"])
            if plan["needs_semantic"]:
                results["semantic"] = self._vector_search(query, plan["semantic_limit"])
            if plan["needs_graph"]:
                results["graph"] = self._graph_search(query, plan["graph_limit"])

        # 3. RRF 融合
        fused = self._reciprocal_rank_fusion(results, plan)

        # 4. 结果后处理
        final = self._post_process(fused, limit, context)
        governance_warnings = self._annotate_governance_warnings(final)

        elapsed_ms = round((time.monotonic() - t0) * 1000, 2)

        result = {
            "query": query,
            "mode": mode,
            "results": final,
            "count": len(final),
            "query_plan": plan,
            "sources": {k: len(v) for k, v in results.items()},
            "elapsed_ms": elapsed_ms,
        }
        if semantic_state and semantic_state.get("status") != "active":
            # Keep keyword/context consumers usable while exposing that the
            # semantic arm is degraded instead of silently looking healthy.
            result["semantic_status"] = semantic_state
        if governance_warnings:
            result["governance_warnings"] = governance_warnings

        # 写入缓存
        if use_cache and self._cache is not False and final:
            self.cache.set(  # type: ignore[reportOptionalMemberAccess]
                query,
                mode,
                final,
                limit,
                {
                    "sources": result["sources"],
                    "elapsed_ms": elapsed_ms,
                    "query_plan": plan,
                    "count": len(final),
                },
                variant=cache_variant,
            )

        return result

    # ── 查询计划 ────────────────────────────────────────────

    def _plan_query(self, query: str, context: dict[str, Any] | None) -> dict[str, Any]:
        """动态查询计划——决定走哪些检索路径和参数。"""
        complexity = len(query.split())
        is_chinese = bool(re.search(r"[一-鿿]", query))

        # 上下文模式决定检索预算
        ctx_mode = (context or {}).get("mode", "balanced")
        budgets = {
            "concise": {"limit": 3, "snippet": 200},
            "balanced": {"limit": 7, "snippet": 300},
            "detailed": {"limit": 15, "snippet": 500},
        }
        budget = budgets.get(ctx_mode, budgets["balanced"])

        return {
            "needs_keyword": True,  # 关键词总是需要
            "needs_semantic": len(query) > 2 and complexity >= 1,  # 有效查询做语义
            "needs_graph": self._has_entity_match(query),  # 实体匹配时走图谱
            "keyword_limit": budget["limit"] * 3,
            "semantic_limit": budget["limit"] * 3,
            "graph_limit": budget["limit"] * 2,
            "snippet_length": budget["snippet"],
            "complexity": complexity,
            "is_chinese": is_chinese,
            "context_mode": ctx_mode,
        }

    def _has_entity_match(self, query: str) -> bool:
        """检查查询是否匹配已知实体。"""
        try:
            rows = self.conn.execute(
                "SELECT 1 FROM kos_entities WHERE label LIKE ? OR ? LIKE '%' || label || '%' LIMIT 1",
                (f"%{query}%", query),
            ).fetchall()
            return len(rows) > 0
        except sqlite3.OperationalError:
            return False

    # ── FTS5 关键词检索 ─────────────────────────────────────

    def _fts5_search(self, query: str, limit: int, *, zone: str | None = None, strict: bool = False) -> list[dict]:
        """FTS5 全文检索，含提升排序。"""
        try:
            # jieba 分词处理中文查询
            match_query = self._prepare_fts_query(query)
            zone_predicate = "AND d.zone = ?" if zone is not None else ""
            parameters = (match_query, zone, limit) if zone is not None else (match_query, limit)

            rows = self.conn.execute(
                f"""
                WITH scored AS (
                    SELECT d.doc_id, d.title, d.kind, d.zone, d.status,
                           d.canonical_path, d.trust_level, d.updated_at,
                           d.metadata_json,
                           -- 列序 doc_id(0), title(1), body(2): 此前取列 1 → snippet 恒为标题,
                           -- search/context API 与 brain ask 拿不到任何正文(2026-09-27 实测)
                           snippet(documents_fts, 2, '<b>', '</b>', '...', 64) AS snippet,
                           f.rank AS fts_rank,
                           CASE WHEN d.canonical_path LIKE '%CARDS/%' THEN 5.0 ELSE 0.0 END AS cards_boost,
                           CASE
                               WHEN d.body LIKE '%author: Principal%'
                                    OR d.body LIKE '%author_alias: xiamingxing%'
                                    OR d.metadata_json LIKE '%Principal%'
                                    OR d.metadata_json LIKE '%xiamingxing%'
                               THEN 10.0 ELSE 0.0
                           END AS author_boost,
                           CASE WHEN EXISTS (
                               SELECT 1 FROM kos_entity_docs ed WHERE ed.doc_id = d.doc_id
                           ) THEN 3.0 ELSE 0.0 END AS entity_boost,
                           CASE
                               WHEN d.updated_at >= date('now', '-7 days') THEN 2.0
                               WHEN d.updated_at >= date('now', '-30 days') THEN 1.0
                               ELSE 0.0
                           END AS freshness_boost,
                           -- CT-04 判例 (12-15 T06): genesis 工程判例台账属人工高价值内容,
                           -- 组合词查询下排序靠后被语义臂挤出 — 温和加权不翻盘弱相关.
                           CASE WHEN d.zone = 'genesis-engineering-candidate'
                                THEN 1.5 ELSE 0.0 END AS genesis_boost
                    FROM documents_fts f
                    JOIN documents d ON f.doc_id = d.doc_id
                    WHERE documents_fts MATCH ? {zone_predicate}
                )
                SELECT doc_id, title, kind, zone, status, canonical_path,
                       trust_level, updated_at, snippet, metadata_json
                FROM scored
                ORDER BY (fts_rank - cards_boost - author_boost - entity_boost - freshness_boost
                          - genesis_boost) ASC,
                         updated_at DESC
                LIMIT ?
                """,
                parameters,
            ).fetchall()

            return [
                {
                    "doc_id": r["doc_id"],
                    "title": r["title"],
                    "zone": r["zone"],
                    "kind": r["kind"],
                    "canonical_path": r["canonical_path"],
                    "snippet": r["snippet"],
                    "updated_at": r["updated_at"],
                    "source": "keyword",
                }
                for r in rows
            ]
        except sqlite3.OperationalError:
            if strict:
                raise
            return []

    def _prepare_fts_query(self, query: str) -> str:
        """为 FTS5 准备查询字符串: 统一走 kos.tokenize.fts_query。"""
        from kos.tokenize import fts_query

        return fts_query(query)

    # ── 向量语义检索 ───────────────────────────────────────

    def _vector_search(self, query: str, limit: int) -> list[dict]:
        """LanceDB 向量语义检索。"""
        try:
            from kos.semantic import semantic_search, status
        except ImportError:
            return []

        # Check if vector index is built
        st = status()
        if st.get("status") != "active":
            return []

        try:
            # 预取 3x 候选做两级折叠后截 limit:
            # 1) doc 级 — 同文档多 chunk 只保距离最短的;
            # 2) title 级 — 同名系列文档 (快照/README/Changelog 批量生成) 只保
            #    一条, 否则 top10 被同名五连占满, 多样性归零 (2026-12-16 实测)。
            result = semantic_search(query, limit=limit * 3)
            results = result.get("results", [])
            # 向量行的 title 历史快照部分为空 (2026-12-17 实测 top1 title 空
            # 而库内有值) — 回查 sqlite 补齐; 空 title 同时会让 title 级折叠
            # 失效 (空串互不相等), 补齐后折叠也恢复正常。
            # J31 (2026-12-18): canonical_path 同病且更毒 — 向量行缺 path 时
            # _post_process 的 path 去重把全部空串互为同键砍成 1 条
            # (30 chunks → 21 进 RRF → final 1 hit). 回查条件扩到
            # path 空, 且空串须直赋 (setdefault 对"键存在值为空"不覆盖)。
            _missing = [
                r["doc_id"]
                for r in results
                if not (r.get("title") or "").strip()
                or not (r.get("canonical_path") or "").strip()
            ]
            if _missing:
                for did, ttl, kind, zone, cpath in self.conn.execute(
                    f"SELECT doc_id, title, kind, zone, canonical_path FROM documents WHERE doc_id IN "
                    f"({','.join('?' * len(_missing))})", _missing):
                    for r in results:
                        if r["doc_id"] == did:
                            r["title"] = ttl or r.get("title") or ""
                            r.setdefault("kind", kind)
                            r.setdefault("zone", zone)
                            if not (r.get("canonical_path") or "").strip():
                                r["canonical_path"] = cpath or ""
            deduped: dict[str, dict] = {}
            seen_titles: set[str] = set()
            for r in results:
                did = r["doc_id"]
                ttl = r.get("title", "") or ""
                if did in deduped:
                    if r.get("_distance", 0) < deduped[did].get("_distance", 0):
                        deduped[did] = r
                    continue
                if ttl and ttl in seen_titles:
                    continue
                seen_titles.add(ttl)
                deduped[did] = r
            results = sorted(deduped.values(), key=lambda r: r.get("_distance", 0))[:limit]
            for r in results:
                r["source"] = "semantic"
            return results
        except Exception:
            return []

    # ── 图谱遍历检索 ───────────────────────────────────────

    def _graph_search(self, query: str, limit: int, *, zone: str | None = None) -> list[dict]:
        """基于实体关系的图谱遍历检索。"""
        try:
            # 1. 找到查询匹配的实体。
            # 匹配分两档: label 含 query (具体名命中) 优先于 query 含 label
            # (短 label 极易成为任意 query 的子串 — 2026-12-16 实测单字数字
            # label「6」「2」蹭进「车辆保险」query 的 gra 臂 top5)。
            # 长度门槛 + 按 label 长度降序: 更长的 label 更具体, 优先遍历。
            entity_scope = (
                "AND EXISTS (SELECT 1 FROM kos_entity_docs scoped_ed "
                "JOIN documents scoped_d ON scoped_ed.doc_id = scoped_d.doc_id "
                "WHERE scoped_ed.entity_id = kos_entities.entity_id AND scoped_d.zone = ?)"
                if zone is not None else ""
            )
            entity_params: tuple[str, ...] = (f"%{query}%", f"%{query}%", query)
            if zone is not None:
                entity_params += (zone,)
            entities = self.conn.execute(
                f"""SELECT entity_id, label, entity_type,
                          CASE WHEN label LIKE ? THEN 1 ELSE 2 END AS match_tier
                   FROM kos_entities
                   WHERE (label LIKE ? OR ? LIKE '%' || label || '%')
                     AND length(label) >= 2
                     {entity_scope}
                   ORDER BY match_tier, length(label) DESC
                   LIMIT 5""",
                entity_params,
            ).fetchall()

            if not entities:
                return []

            # 2. 找到实体关联的文档
            results = []
            seen_doc_ids: set[str] = set()

            for ent in entities:
                doc_scope = "AND d.zone = ?" if zone is not None else ""
                doc_params = (ent["entity_id"], zone) if zone is not None else (ent["entity_id"],)
                doc_rows = self.conn.execute(
                    f"""SELECT d.doc_id, d.title, d.zone, d.kind,
                              d.canonical_path, d.updated_at, ed.relevance
                       FROM kos_entity_docs ed
                       JOIN documents d ON ed.doc_id = d.doc_id
                       WHERE ed.entity_id = ? {doc_scope}
                       ORDER BY ed.relevance DESC LIMIT 5""",
                    doc_params,
                ).fetchall()

                for r in doc_rows:
                    doc_id = r["doc_id"]
                    if doc_id not in seen_doc_ids:
                        seen_doc_ids.add(doc_id)
                        results.append(
                            {
                                "doc_id": doc_id,
                                "title": r["title"],
                                "zone": r["zone"],
                                "kind": r["kind"],
                                "canonical_path": r["canonical_path"],
                                "updated_at": r["updated_at"],
                                "relevance": r["relevance"],
                                "matched_entity": ent["label"],
                                "source": "graph",
                            }
                        )

                    if len(results) >= limit:
                        break

                if len(results) >= limit:
                    break

            return results[:limit]

        except sqlite3.OperationalError:
            return []

    # ── RRF 融合 ────────────────────────────────────────────

    def _reciprocal_rank_fusion(
        self,
        results: dict[str, list[dict]],
        plan: dict[str, Any],
    ) -> list[dict]:
        """Reciprocal Rank Fusion 多路结果融合。

        不同检索源的结果通过 RRF 公式合并：
        score(d) = Σ w_s / (k + rank_s(d))

        k=60 避免对低排名结果的过度奖励。
        """
        k = 60
        scores: dict[str, float] = {}
        docs: dict[str, dict] = {}

        # 动态自适应权重调节 (Adaptive Weights per Query Characteristics)
        weights = {
            # 精确词命中优先于模糊语义(政务/技术场景术语精确度高, 2026-10-01 实测:
            # 「信创替代」FTS rank1 即真文档, 语义 top5 全是弱相关 d≈0.8)
            "keyword": 1.2,
            "semantic": 1.0,
            "graph": 0.8,
        }

        # 如果匹配到领域实体或长尾复杂中文查询，动态强化图谱与关键词权重
        if plan.get("needs_graph") and plan.get("is_chinese"):
            weights["graph"] = 1.15
            weights["keyword"] = 1.10
        elif plan.get("complexity", 1) >= 2:
            weights["semantic"] = 1.35

        for source, source_results in results.items():
            weight = weights.get(source, 1.0)
            # 同 doc 多 chunk 只按臂内最高位计分一次 — 语义臂按 chunk 入库,
            # 长文档多 chunk 全命中时重复加分会让 chunk 数 (而非相关度) 决定
            # 排序 (2026-12-16 实测「快照 回滚」同 doc 三连霸榜)。
            seen_in_source: set[str] = set()
            for rank, doc in enumerate(source_results):
                doc_id = doc["doc_id"]
                if doc_id in seen_in_source:
                    continue
                seen_in_source.add(doc_id)
                docs[doc_id] = doc
                scores[doc_id] = scores.get(doc_id, 0) + weight / (k + rank + 1)

        # 同分按 doc_id 定序 — 语义臂近邻常出现同分 (向量距离并列), 不定序会让
        # 同一查询在不同入口/不同轮次返回不同序列 (T06 实测 CS-02 重放漂移).
        ranked = sorted(scores.items(), key=lambda x: (-x[1], x[0]))
        out = [{**docs[doc_id], "_rrf_score": round(score, 4)} for doc_id, score in ranked]
        self._apply_quality_factors(out)
        return out

    def _apply_quality_factors(self, fused: list[dict]) -> None:
        """QAS-v1 体系质量降权 (2026-12-18): 低质量体系乘性降相关性, 只降不剔.

        qf ∈ [0.5,1.0] 来自 kos_quality_system 快照; 缺表/缺行 → 1.0 (失败安全向下).
        乘在 RRF 分上, 基础相关性分差大的结果不受 tier 影响 (防劣币驱逐良币).
        """
        if not fused:
            return
        try:
            from kos.quality import doc_system, load_quality_factors
        except Exception:
            return
        qf_map = getattr(self, "_qf_cache", None)
        if qf_map is None:
            qf_map = self._qf_cache = load_quality_factors(self.conn)
        if not qf_map:
            return
        doc_ids = [d["doc_id"] for d in fused if "doc_id" in d]
        if not doc_ids:
            return
        ph = ",".join("?" * len(doc_ids))
        doc2sys = {
            r[0]: doc_system(r[1]) for r in self.conn.execute(
                f"SELECT doc_id, metadata_json FROM documents WHERE doc_id IN ({ph})", doc_ids
            ).fetchall()
        }
        for d in fused:
            qf = qf_map.get(doc2sys.get(d.get("doc_id", ""), "(散件)"), 1.0)
            if qf < 1.0 and "_rrf_score" in d:
                d["_rrf_score"] = round(d["_rrf_score"] * qf, 4)
        fused.sort(key=lambda d: (-d.get("_rrf_score", 0), d.get("doc_id", "")))

    # ── 结果后处理 ──────────────────────────────────────────

    def _post_process(
        self,
        results: list[dict],
        limit: int,
        context: dict[str, Any] | None,
    ) -> list[dict]:
        """结果后处理: 去重、裁剪、格式化。"""
        seen_paths: set[str] = set()
        seen_titles: set[str] = set()
        final: list[dict] = []

        for doc in results:
            path = doc.get("canonical_path", "")
            # J31: path 补齐失败 (老向量行无 path 且文档已撤) 时兜底按
            # doc_id 去重 — 空串互为同键会把异文档砍成一条。
            dedup_key = path if path.strip() else f"doc:{doc.get('doc_id', '')}"
            if dedup_key in seen_paths:
                continue
            seen_paths.add(dedup_key)
            # 同名系列文档折叠 (快照/README/Changelog 批量生成同名多份):
            # 语义臂已折, 这里兜住 keyword/graph 臂各出一份同名文档的跨臂
            # 重复 (2026-12-16 评估集实测「孩子教育」top10 同名二连)。
            title = doc.get("title", "")
            if title:
                if title in seen_titles:
                    continue
                seen_titles.add(title)

            # 清理 snippet 中的 HTML 标签
            snippet = doc.get("snippet", "")
            clean_snippet = re.sub(r"</?b>", "", snippet)
            doc["snippet"] = clean_snippet

            final.append(doc)
            if len(final) >= limit:
                break

        self._fill_body_excerpts(final)

        return final

    def _fill_body_excerpts(self, docs: list[dict], length: int = 300) -> None:
        """语义/图谱命中不带 snippet, 按 doc_id 回表补正文摘录, 否则下游 RAG 只拿到标题。"""
        missing = [d["doc_id"] for d in docs if not d.get("snippet") and d.get("doc_id")]
        if not missing:
            return
        placeholders = ",".join("?" * len(missing))
        try:
            rows = self.conn.execute(
                f"SELECT doc_id, substr(body, 1, ?) AS excerpt FROM documents WHERE doc_id IN ({placeholders})",
                [length, *missing],
            ).fetchall()
        except sqlite3.OperationalError:
            return
        excerpts = {r[0]: (r[1] or "").strip() for r in rows}
        for d in docs:
            if not d.get("snippet") and d.get("doc_id") in excerpts:
                d["snippet"] = excerpts[d["doc_id"]]

    @staticmethod
    def _annotate_governance_warnings(docs: list[dict]) -> list[dict]:
        """Mark historical governance claims without rewriting retrieved text."""
        warnings: list[dict] = []
        for doc in docs:
            snippet = str(doc.get("snippet", ""))
            title = str(doc.get("title", ""))
            compact_text = re.sub(r"\s+", "", f"{title}\n{snippet}")
            matched = next(
                (marker for marker in _GOVERNANCE_CLAIM_MARKERS if marker.replace(" ", "") in compact_text),
                None,
            )
            if matched is None:
                continue
            warning = {
                "code": "governance_claim_requires_current_authority",
                "marker": matched,
                "message": "该片段包含治理/L4状态断言，必须以当前权威看板和具名签收核验，不能直接视为当前状态",
                "canonical_path": doc.get("canonical_path", ""),
            }
            doc["content_warning"] = warning
            warnings.append(warning)
        return warnings

    # ── 工具方法 ────────────────────────────────────────────

    def close(self) -> None:
        """关闭数据库连接。"""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "HybridSearchEngine":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


# ── CLI 入口 ──────────────────────────────────────────────


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="KOS Hybrid Search Engine")
    parser.add_argument("query", help="Search query")
    parser.add_argument(
        "--mode",
        default="hybrid",
        choices=["keyword", "semantic", "graph", "hybrid"],
        help="Search mode (default: hybrid)",
    )
    parser.add_argument("--limit", type=int, default=10, help="Max results (default: 10)")
    parser.add_argument(
        "--context-mode",
        default="balanced",
        choices=["concise", "balanced", "detailed"],
        help="Context mode (default: balanced)",
    )
    parser.add_argument("--json", action="store_true", help="JSON output")
    args = parser.parse_args()

    engine = HybridSearchEngine()
    result = engine.search(
        args.query,
        mode=args.mode,
        limit=args.limit,
        context={"mode": args.context_mode},
    )
    engine.close()

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"\n🔍 {result['query']}  ·  {result['mode']}  ·  {result['count']} results  ·  {result['elapsed_ms']}ms\n"
        )
        for i, r in enumerate(result["results"], 1):
            title = r.get("title", "Untitled")[:60]
            path = r.get("canonical_path", "")
            if "::" in path:
                short_path = "::".join(path.split("::")[1:])
            else:
                short_path = path
            if len(short_path) > 55:
                short_path = "…" + short_path[-54:]
            source = r.get("source", "?")
            print(f"  {i}. [{source}] {title}")
            print(f"     {short_path}")
            snippet = r.get("snippet", "")
            if snippet:
                print(f"     {snippet[:120]}")
            print()


if __name__ == "__main__":
    main()
