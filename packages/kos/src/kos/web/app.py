#!/usr/bin/env python3
# fastapi is optional; Query/Request degrade to None.
# pyright: reportOptionalCall=false
# ruff: noqa
import logging

logger = logging.getLogger(__name__)
"""
KOS Web UI — FastAPI knowledge dashboard.

Start: kos web → http://localhost:8766
"""

import re
import sqlite3
import sys
from pathlib import Path
from html import escape
from typing import Iterator, Any
from urllib.parse import quote

SCRIPT_DIR = Path(__file__).resolve().parent
try:
    from kos.config import get_artifact_path, get_vault_ops_dir, get_workspace_manifest  # type: ignore[import-not-found]
except ImportError:
    from config import get_artifact_path, get_vault_ops_dir, get_workspace_manifest  # type: ignore[import-not-found, no-redef]

VAULT_OPS_DIR = get_vault_ops_dir()

try:
    import uvicorn
except ImportError:
    uvicorn = None  # type: ignore[assignment]

try:
    from fastapi import FastAPI, Query, Request
    from fastapi.responses import HTMLResponse, JSONResponse

    HAS_FASTAPI = True
except ImportError:
    FastAPI = None  # type: ignore[assignment,misc]
    Query = None  # type: ignore[assignment,misc]
    Request = None  # type: ignore[assignment,misc]
    from fastapi.responses import HTMLResponse, JSONResponse  # type: ignore[import-not-found]

    HAS_FASTAPI = False

app = FastAPI(title="KOS Dashboard", version="2.0")

# Onboarding 示例芯片 (词与 URL 编码照抄 docs/onboarding-content.md, 2026-12-14 真库实测)
_ONBOARDING_CHIPS: list[tuple[str, str]] = [
    # 原首项是人名演示芯片, 上游脱敏后变英文占位漏进 UI — 换中性家庭主题
    # (库内有真文档, 语义/FTS 均可命中; 2026-12-16 视觉走查发现)
    ("家庭健康", "%E5%AE%B6%E5%BA%AD%E5%81%A5%E5%BA%B7"),
    ("知识管理", "%E7%9F%A5%E8%AF%86%E7%AE%A1%E7%90%86"),
    ("孩子教育", "%E5%AD%A9%E5%AD%90%E6%95%99%E8%82%B2"),
    ("家庭旅行", "%E5%AE%B6%E5%BA%AD%E6%97%85%E8%A1%8C"),
    ("读书方法", "%E8%AF%BB%E4%B9%A6%E6%96%B9%E6%B3%95"),
    ("体检报告", "%E4%BD%93%E6%A3%80%E6%8A%A5%E5%91%8A"),
]
# 首运向导第 3 步建议查询 (词取 seeds/ 示例库真实词汇, wizard-w4)
_ONBOARDING_QUERIES: list[tuple[str, str]] = [
    ("卡片盒笔记法", quote("卡片盒笔记法")),
    ("周会纪要", quote("周会纪要")),
    ("家庭菜园", quote("家庭菜园")),
]
# 「最近检索」芯片脏数据模式 (展示层过滤, 不动库)
_JUNK_PATTERNS = ("install-probe-", "debugtest-", "zzz-uniquetest-", " or ", "'or", "union select", "drop table", "--", ";")


def _is_junk_query(s: str) -> bool:
    low = str(s).lower()
    return not s.strip() or len(s) > 40 or any(p in low for p in _JUNK_PATTERNS)

# ── REST API v1 (for cross-project integration) ────────


def _meter(service: str, q: str, result: dict) -> None:
    """L4 使用计量 (A-3): 每次 API 检索落 usage.db 一条, 失败静默不阻塞主路径."""
    try:
        from kos.accounting.db import record_usage

        out_tokens = sum(
            len(r.get("snippet", "") or "") for r in result.get("results", [])
        )
        record_usage(
            caller="kos.web",
            service=service,
            tokens_input=len(q or ""),
            tokens_output=out_tokens,
        )
    except Exception:
        pass


def _vdetail(msg: str, param: str = "q") -> list[dict]:
    """FastAPI 数组信封 422 (与 RequestValidationError 原生格式一致, 统一 API 错误口径)."""
    return [{"type": "value_error", "loc": ["query", param], "msg": msg, "input": None}]


@app.get("/api/v1/search")
async def api_search(
    q: str | None = Query(None),
    query: str | None = Query(None, alias="query"),
    mode: str = "hybrid",
    limit: int = 10,
    zone: str = "",
):
    from fastapi import HTTPException

    q = q or query
    if not q:
        raise HTTPException(status_code=422, detail=_vdetail("q or query is required"))
    if len(q) > 200:
        from fastapi import HTTPException

        raise HTTPException(status_code=422, detail=_vdetail("q too long: max 200 chars"))
    if zone and mode != "keyword":
        # Preserve the legacy validation path for non-keyword modes.
        # 未知域直接 422 (页面侧已有琥珀提示, API 侧显式报错)
        try:
            conn = _db_conn()
            try:
                known = {r[0] for r in conn.execute("SELECT DISTINCT zone FROM documents").fetchall()}
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            known = set()
        if known and zone not in known:
            from fastapi import HTTPException

            raise HTTPException(
                status_code=422,
                detail=_vdetail(f"unknown zone: {zone}; valid: {sorted(known)}", param="zone"))
    """Search knowledge base. Used by cockpit proxy and other integrations."""
    try:
        from kos.hybrid_search import HybridSearchEngine

        engine = HybridSearchEngine()
        try:
            if mode == "keyword":
                if zone:
                    # Validate scope using the ready index, without opening a
                    # missing database or translating an index failure to empty.
                    engine.require_keyword_index_ready()
                    known = {r[0] for r in engine.conn.execute("SELECT DISTINCT zone FROM documents").fetchall()}
                    if known and zone not in known:
                        raise HTTPException(
                            status_code=422,
                            detail=_vdetail(f"unknown zone: {zone}; valid: {sorted(known)}", param="zone"))
                result = engine.search(q, mode=mode, limit=limit, zone=zone or None, strict_keyword=True)
            else:
                result = engine.search(q, mode=mode, limit=limit)
        finally:
            engine.close()
        if zone:
            # Keyword mode has already scoped candidates before ranking/limit.
            # Keep the final scope fence, and retain other modes' existing behavior.
            result["results"] = [r for r in result.get("results", []) if r.get("zone") == zone]
            result["count"] = len(result["results"])
        _meter("kos.search_knowledge", q, result)
        try:  # 记忆闭环 (INC: record_search 生产零调用 → 主链接入)
            from kos.memory_tier import MemoryTier
            MemoryTier().record_search(q, result.get("results"))
        except Exception:
            pass
        return JSONResponse(content=result)
    except HTTPException:
        raise
    except sqlite3.Error as e:
        if mode == "keyword":
            return JSONResponse(content={"error": "keyword index unavailable"}, status_code=503)
        return JSONResponse(content={"error": str(e)}, status_code=500)
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=500)


@app.get("/api/v1/suggest")
async def api_suggest(prefix: str | None = Query(None), q: str | None = Query(None), limit: int = 8):
    """Get search suggestions. q 优先, prefix 向后兼容."""
    from fastapi import HTTPException

    term = q or prefix
    if not term:
        raise HTTPException(status_code=422, detail=_vdetail("q or prefix is required", param="q"))
    if len(term) > 200:
        raise HTTPException(status_code=422, detail=_vdetail("q too long: max 200 chars", param="q"))
    try:
        from kos.search_features import SearchFeatures

        features = SearchFeatures()
        result = features.suggest(term, limit=limit)
        _meter("kos.suggest", term, result)
        return JSONResponse(content=result)
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=500)


@app.get("/api/v1/context")
async def api_context(q: str = Query(...), mode: str = "balanced"):
    """Build LLM-ready context."""
    try:
        from kos.context_engine import ContextEngine

        engine = ContextEngine()
        result = engine.build_context(q, mode=mode)
        engine.close()
        _meter("kos.build_context", q, result)
        return JSONResponse(content=result)
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=500)


@app.post("/api/v1/verify")
async def api_verify(data: dict):
    """Verify a claim against knowledge base."""
    claim = data.get("claim", "")
    try:
        from kos.hybrid_search import HybridSearchEngine

        engine = HybridSearchEngine()
        result = engine.search(claim, mode="hybrid", limit=10)
        engine.close()
        return JSONResponse(
            content={
                "claim": claim,
                "evidence_count": result.get("count", 0),
                "results": result.get("results", []),
            }
        )
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=500)


@app.get("/api/v1/stats")
async def api_stats():
    """Get knowledge base statistics."""
    conn = None
    try:
        # INC-20261215b: 裸连接默认 busy timeout 5s, 批量写库窗口 (indexer/本体)
        # 会瞬时抛 database is locked → 503 (12-14 晚实测). 提到 15s 抗写竞争.
        conn = sqlite3.connect(str(get_artifact_path("retrievalDatabase")), timeout=15)
        conn.execute("PRAGMA busy_timeout=15000")
        conn.row_factory = sqlite3.Row
        stats = {
            "documents": conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0],
            "entities": conn.execute("SELECT COUNT(*) FROM kos_entities").fetchone()[0],
            "relations": conn.execute("SELECT COUNT(*) FROM kos_relations").fetchone()[0],
        }
        return JSONResponse(content=stats)
    except sqlite3.OperationalError as e:
        return JSONResponse(
            content={
                "status": "unavailable",
                "data_quality": "unavailable",
                "error": str(e),
                "next_action": "初始化 KOS retrievalDatabase 后再刷新统计。",
            },
            status_code=503,
        )
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=500)
    finally:
        if conn is not None:
            conn.close()


@app.get("/api/v1/health")
async def api_health():
    """Typed shallow keyword-index readiness, not full retrieval quality."""
    identity = {"service": "kos", "api_version": "v1", "version": app.version}
    try:
        from kos.monitoring import KosMonitor

        result = KosMonitor().index_health()
        checks = result.get("checks", {})
        documents = checks.get("document_count", {})
        count = documents.get("count")
        ready = (
            result.get("status") == "healthy"
            and checks.get("integrity", {}).get("status") == "pass"
            and checks.get("index_schema", {}).get("status") == "pass"
            and documents.get("status") in {"pass", "warn"}
            and type(count) is int and count >= 0
        )
        return JSONResponse(
            content={**result, **identity, "ready": ready,
                     "data_state": ("empty" if count == 0 else "populated") if ready else "unavailable"},
            status_code=200 if ready else 503,
        )
    except Exception:
        logger.exception("KOS readiness probe failed")
        return JSONResponse(
            content={**identity, "status": "error", "ready": False,
                     "data_state": "unavailable", "checks": {}},
            status_code=503,
        )


@app.get("/api/v1/clusters")
async def api_clusters(q: str = Query(...), limit: int = 10):
    """Search and cluster results by topic."""
    try:
        from kos.hybrid_search import HybridSearchEngine
        from kos.search_features import SearchFeatures

        engine = HybridSearchEngine()
        result = engine.search(q, mode="hybrid", limit=limit)
        engine.close()
        features = SearchFeatures()
        clusters = features.cluster_by_topic(result.get("results", []))
        return JSONResponse(content=clusters)
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=500)


CSS = """
/* 设计纪律 (承 hawkui 成文铁律): 状态色只表状态永不用于分组维度;
   维度色 (zone/检索来源) 只表分组永不表状态; 字号下限 10.5px。
   色彩两轨: 档案标签色=维度 (朱砂 personal/苔绿 family/靛蓝 default);
   状态色=ok 苔绿/warn 琥珀/err 朱砂 — 与维度色分轨使用。 */
:root{
  --paper:#f5f0e8;--card:#fdfaf3;--well:#e8e0d0;--edge:#d8cfc0;
  --ink:#2b2620;--ink2:#6b6357;--ink3:#a89e8d;
  --seal:#b3542e;--indigo:#3d5a80;--moss:#5a7247;--amber:#c9972b;
  --serif:"Noto Serif SC","Songti SC",Georgia,serif;
  --sans:"Noto Sans SC","PingFang SC",-apple-system,sans-serif;
  --mono:"SF Mono",ui-monospace,Menlo,monospace;
  /* 维度色扩展 (graph v2 / modeling, 2026-12-14): zone 补位与谓词色板。
     全部为分组维度色, 永不表状态。 */
  --zone-gec:#8a7a66;--plum:#7a5c8a;--teal:#4a7d7d;
}
*{margin:0;padding:0;box-sizing:border-box}
body{font:14px/1.65 var(--sans);background:var(--paper);color:var(--ink);max-width:1180px;margin:0 auto;padding:0 20px 60px}
a{color:var(--indigo);text-decoration:none}
a:hover{text-decoration:underline;text-underline-offset:3px}
h1,h2,h3,.display{font-family:var(--serif);letter-spacing:.01em}
h1{font-size:28px;font-weight:700}
h2{font-size:20px;font-weight:700;margin:24px 0 10px;color:var(--ink)}
h3{font-size:16px;font-weight:700}
input,select,button,textarea{font:14px var(--sans);padding:8px 12px;border:1px solid var(--edge);border-radius:4px;background:var(--card);color:var(--ink)}
input:focus,select:focus{outline:none;border-color:var(--seal);box-shadow:0 0 0 2px rgba(179,84,46,.12)}
/* 键盘可达: 全局 focus ring (Tab 走链接/按钮/fchip/分页可见) */
a:focus-visible,button:focus-visible,summary:focus-visible{outline:2px solid var(--seal);outline-offset:2px;border-radius:2px}
/* skip link: 视觉隐藏, 键盘焦点时现身 */
.skip{position:absolute;left:-9999px;top:0;background:var(--card);color:var(--seal);padding:8px 14px;z-index:99;border:1px solid var(--seal)}
.skip:focus{left:8px;top:8px}
button{background:var(--seal);border-color:var(--seal);color:#fdfaf3;cursor:pointer;font-weight:600;letter-spacing:.06em}
button:hover{background:#9a4523}
/* ── 目录柜导航 ── */
.catalog-nav{display:flex;align-items:baseline;gap:28px;padding:18px 4px 14px;border-bottom:2px solid var(--ink);margin-bottom:26px;flex-wrap:wrap}
.catalog-nav .logo{font-family:var(--serif);font-size:21px;font-weight:700;color:var(--ink);letter-spacing:.02em}
.catalog-nav .logo em{font-style:normal;color:var(--seal)}
.catalog-nav .drawer{display:flex;gap:4px;margin-left:auto}
.catalog-nav a.tab{font-family:var(--serif);font-size:15px;padding:4px 12px;border-radius:3px 3px 0 0;color:var(--ink2);border-bottom:3px solid transparent}
.catalog-nav a.tab:hover{color:var(--ink);text-decoration:none;background:var(--well)}
.catalog-nav a.tab.active{color:var(--seal);border-bottom-color:var(--seal);font-weight:700}
/* ── 布局 ── */
.layout{display:grid;grid-template-columns:minmax(0,1fr) 264px;gap:28px;align-items:start}
.side section{background:var(--card);border:1px solid var(--edge);border-radius:4px;padding:12px 14px;margin-bottom:14px}
.side h4{font-family:var(--serif);font-size:13px;color:var(--ink2);letter-spacing:.14em;margin-bottom:8px;border-bottom:1px solid var(--edge);padding-bottom:6px}
.side ul{list-style:none}
.side li{font-size:13px;padding:3px 0;color:var(--ink2)}
.side li b{color:var(--ink);font-weight:600}
/* ── hero ── */
.hero{padding:52px 0 34px;text-align:center}
.hero-title{font-size:44px;font-weight:700;color:var(--ink)}
.hero-title span{color:var(--seal)}
.hero-sub{color:var(--ink2);margin:10px 0 26px;letter-spacing:.08em;font-size:14px}
.hero-form{display:flex;gap:10px;max-width:640px;margin:0 auto}
.hero-form input{flex:1;padding:13px 16px;font-size:16px}
.zone-chips{margin-top:18px;display:flex;gap:8px;justify-content:center;flex-wrap:wrap}
.chip{font-family:var(--mono);font-size:11px;padding:3px 10px;border:1px solid var(--edge);border-radius:2px;color:var(--ink2);background:var(--card)}
.chip:hover{border-color:var(--seal);color:var(--seal);text-decoration:none}
/* ── 索引卡 ── */
.index-card{position:relative;background:var(--card);border:1px solid var(--edge);border-left:4px solid var(--indigo);border-radius:3px;padding:14px 16px 12px;margin:12px 0;box-shadow:0 1px 3px rgba(43,38,32,.09);transition:box-shadow .18s}
.index-card:hover{box-shadow:0 3px 10px rgba(43,38,32,.14)}
.index-card.z-personal{border-left-color:var(--seal)}
.index-card.z-family{border-left-color:var(--moss)}
.index-card.z-genesis-engineering-candidate{border-left-color:#8a7a66}
.punch{position:absolute;top:9px;width:7px;height:7px;border-radius:50%;background:var(--paper);border:1px solid var(--edge);box-shadow:inset 0 1px 1px rgba(43,38,32,.18)}
.punch.p1{left:calc(-4px + 10px);transform:translateX(-50%)}
.punch.p2{left:calc(-4px + 22px);transform:translateX(-50%)}
.card-title{margin-bottom:5px}
.card-title a{color:var(--ink)}
.card-title a:hover{color:var(--seal)}
.meta-row{display:flex;gap:6px;align-items:center;margin-bottom:5px;flex-wrap:wrap}
.tag{font-family:var(--mono);font-size:10.5px;letter-spacing:.05em;padding:1px 7px;border:1px solid var(--edge);border-radius:2px;color:var(--ink2);background:var(--paper)}
.dist{font-family:var(--mono);font-size:10.5px;color:var(--amber)}
.path{font-family:var(--mono);font-size:11px;color:var(--ink3);word-break:break-all;margin-bottom:6px}
.snippet{font-size:13px;color:var(--ink2);line-height:1.6}
/* 三臂徽标 */
.arm-badge{position:absolute;top:10px;right:12px;font-family:var(--serif);font-size:11px;font-weight:700;width:22px;height:22px;display:flex;align-items:center;justify-content:center;border-radius:2px;border:1px solid}
.arm-keyword{color:var(--indigo);border-color:var(--indigo)}
.arm-semantic{color:var(--moss);border-color:var(--moss)}
.arm-graph{color:var(--seal);border-color:var(--seal)}
/* 检索章 (签名动效) */
.stamp{position:absolute;right:14px;bottom:10px;font-family:var(--serif);font-size:15px;font-weight:700;color:var(--seal);border:2px solid var(--seal);border-radius:3px;width:26px;height:26px;display:flex;align-items:center;justify-content:center;opacity:0;transform:rotate(-14deg) scale(1.25);transition:all .22s ease;pointer-events:none;mix-blend-mode:multiply}
.index-card:hover .stamp{opacity:.75;transform:rotate(-8deg) scale(1)}
/* ── 组件复用 ── */
.row{display:flex;gap:12px;margin-bottom:12px}
.row>*{flex:1}
.card{background:var(--card);border:1px solid var(--edge);border-radius:4px;padding:16px;margin-bottom:12px}
.stat{font-family:var(--serif);font-size:30px;font-weight:700;color:var(--ink);font-variant-numeric:tabular-nums}
.stat-label{font-size:11px;color:var(--ink3);letter-spacing:.12em}
.bar{height:7px;background:var(--well);border-radius:2px;margin:4px 0;overflow:hidden}
.bar-fill{height:100%;background:var(--moss);border-radius:2px}
/* ── 三态卡 (空/误) — 状态色只表状态 ── */
.state-card{position:relative;background:var(--card);border:1px solid var(--edge);border-radius:4px;padding:20px 22px 18px;margin:0 0 14px}
.state-err{border-color:var(--seal)}
.state-stamp{position:absolute;top:14px;right:16px;font-family:var(--serif);font-size:13px;font-weight:700;width:24px;height:24px;display:flex;align-items:center;justify-content:center;border:2px solid var(--ink3);border-radius:3px;color:var(--ink3);transform:rotate(-8deg)}
.state-err .state-stamp{border-color:var(--seal);color:var(--seal)}
.state-title{font-family:var(--serif);font-size:17px;font-weight:700;color:var(--ink);margin:0 0 8px}
.state-body{font-size:13.5px;color:var(--ink2);line-height:1.7;margin:0 0 8px}
.state-detail{font-family:var(--mono);font-size:11px;color:var(--ink3);background:var(--well);padding:6px 10px;border-radius:3px;margin:0 0 10px;word-break:break-all}
.state-tips{margin:4px 0 0;padding-left:20px;font-size:13.5px;color:var(--ink2);line-height:2.1}
.state-tips .chip{font-size:11.5px}
.state-actions{font-size:12.5px;color:var(--ink3)}
.state-actions a,.state-tips a{color:var(--indigo)}
/* 加载态: 提交按下至页面跳转间换字 (零 JS) */
.search-btn:active span{display:none}
.search-btn:active::after{content:"检索中…"}
/* 图谱容器: 桌面居中, ≤768px 横滚 */
.graph-scroll{text-align:center;margin:14px 0}
.count-note.warn{color:var(--amber)}
.cmd{font-family:var(--mono);font-size:12px;background:var(--well);padding:2px 6px;border-radius:3px}
.quickstart{margin:8px 0 0;padding-left:20px;line-height:2;color:var(--ink2);font-size:13.5px}
.rel-tag{display:inline-block;padding:2px 9px;border-radius:2px;font-family:var(--mono);font-size:11px;margin:2px;border:1px solid var(--indigo);color:var(--indigo);background:transparent}
.rel-tag.out{border-color:var(--moss);color:var(--moss)}
.rel-tag.in{border-color:var(--amber);color:var(--amber)}
.status-ok{color:var(--moss)}.status-warn{color:var(--amber)}.status-err{color:var(--seal)}
.code{font-family:var(--mono);font-size:12px;background:var(--well);padding:10px;border-radius:3px;margin:8px 0;max-height:320px;overflow:auto;white-space:pre-wrap}
.type-section{margin-bottom:14px}
.entity-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:10px;padding:12px 0}
.entity-card{background:var(--card);border:1px solid var(--edge);border-radius:3px;padding:10px 12px}
.entity-card:hover{border-color:var(--seal);transform:translateY(-1px);box-shadow:0 1px 0 var(--edge)}
.ename{font-family:var(--serif);font-size:14px;font-weight:700;color:var(--ink)}
.edesc{font-size:12px;color:var(--ink2);margin-top:3px}
.emeta{font-family:var(--mono);font-size:10.5px;color:var(--ink3);margin-top:5px}
details summary{cursor:pointer;font-family:var(--serif);font-size:16px;padding:8px 0}
pre.body-text{font:13px/1.75 var(--sans);white-space:pre-wrap;color:var(--ink)}
.count-note{color:var(--ink3);font-size:12.5px;font-family:var(--mono);letter-spacing:.04em;margin:6px 0 2px;font-variant-numeric:tabular-nums}
/* ── 移动端 ── */
@media(max-width:860px){
  .layout{grid-template-columns:1fr}
  .hero-title{font-size:32px}
  .hero-form{flex-direction:column}
  .catalog-nav{gap:14px}
  .catalog-nav .drawer{margin-left:0;flex-wrap:wrap}
}
/* ── 窄屏 (≤420px): 手机竖屏 ── */
@media(max-width:420px){
  .hero-title{font-size:24px}
  .catalog-nav{gap:8px;padding:10px 12px}
  .catalog-nav .drawer{gap:6px}
  .tab{font-size:12px;padding:2px 6px}
  body{font-size:13.5px}
}
/* ── 移动端 (≤768px): 单栏 + 目录柜横排 + 图谱横滚 ── */
/* ── graph v2 (2026-12-14): 筛选排 / 谓词图例 / SVG hover ── */
.filter-rack{display:flex;flex-direction:column;gap:6px;margin:14px 0 18px}
.filter-row{display:flex;align-items:baseline;gap:6px;flex-wrap:wrap}
.filter-row .flabel{font-family:var(--serif);font-size:11px;color:var(--ink3);letter-spacing:.14em;margin-right:4px}
.fchip{font-family:var(--mono);font-size:10.5px;padding:2px 9px;border:1px solid var(--edge);border-radius:2px;color:var(--ink2);background:var(--card)}
.fchip .n{color:var(--ink3);margin-left:3px}
.fchip:hover{border-color:var(--seal);color:var(--seal);text-decoration:none}
.fchip.on{background:var(--ink);border-color:var(--ink);color:var(--card)}
.fchip.on .n{color:var(--well)}
.pred-legend{display:flex;flex-wrap:wrap;gap:5px 14px;margin:10px 0 4px;padding:10px 12px;background:var(--card);border:1px solid var(--edge);border-radius:4px}
.pred-legend .pl{display:flex;align-items:center;gap:5px;font-family:var(--mono);font-size:10.5px;color:var(--ink2)}
.pred-legend .dot{width:8px;height:8px;border-radius:50%;flex:none}
.gnode circle{transition:transform .15s ease;transform-box:fill-box;transform-origin:center}
.gnode:hover circle{transform:scale(1.45)}
.gnode:hover text{fill:var(--ink);font-weight:700}
.gnode text{font-size:10.5px;fill:var(--ink2)}
line.grel{stroke-opacity:.3;transition:stroke-opacity .15s,stroke-width .15s}
line.grel-hit{stroke:transparent;stroke-width:8}
line.grel-hit:hover+line.grel{stroke-opacity:.95;stroke-width:2}
/* ── 搜索卡结构化徽章行 (2026-12-14) ── */
.badge-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:6px 0 2px}
.src-badge{font-family:var(--mono);font-size:10.5px;padding:1px 7px;border-radius:2px;border:1px solid var(--edge);color:var(--ink2);background:var(--card)}
.zone-badge{font-family:var(--mono);font-size:10.5px;padding:1px 7px;border-radius:2px;color:var(--card)}
.zb-personal{background:var(--seal)}.zb-family{background:var(--moss)}
.zb-default{background:var(--indigo)}.zb-genesis-engineering-candidate{background:var(--zone-gec)}
.zb-bos_registry{background:var(--plum)}.zb-mof-ssot{background:var(--teal)}
.score-bar{display:inline-block;width:64px;height:8px;border:1px solid var(--edge);border-radius:2px;background:repeating-linear-gradient(90deg,var(--well) 0 5px,transparent 5px 6px);vertical-align:middle}
.score-fill{height:100%;background:var(--seal);opacity:.6}
.score-num{font-family:var(--mono);font-size:10.5px;color:var(--ink3)}
.ent-tags{display:flex;gap:5px;flex-wrap:wrap;margin-top:5px}
.ent-tag{font-family:var(--mono);font-size:10.5px;color:var(--indigo);border-bottom:1px dotted var(--indigo)}
.ent-tag:hover{text-decoration:none;border-bottom-style:solid}
/* ── entity v2 三区布局 (2026-12-14) ── */
.tri-zone{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:16px;align-items:start;margin-top:16px}
.tri-zone .span2{grid-column:1 / -1}
.kv-table{width:100%;border-collapse:collapse;font-size:13px}
.kv-table th{font-family:var(--serif);text-align:left;color:var(--ink2);font-weight:600;padding:5px 10px 5px 0;border-bottom:1px solid var(--edge);white-space:nowrap;vertical-align:top}
.kv-table td{padding:5px 0;border-bottom:1px dashed var(--edge);color:var(--ink)}
.rel-group{margin:10px 0}
.rel-group h5{font-family:var(--mono);font-size:11px;color:var(--ink2);letter-spacing:.08em;margin-bottom:4px}
.rel-line{display:flex;align-items:baseline;gap:6px;font-size:13px;padding:2.5px 0}
.rel-dir{font-family:var(--mono);font-size:10.5px;color:var(--card);border-radius:2px;padding:0 5px}
.rel-dir.out{background:var(--indigo)}.rel-dir.in{background:var(--moss)}
.doc-line{display:flex;align-items:baseline;gap:8px;font-size:13px;padding:4px 0;border-bottom:1px dashed var(--edge)}
.zdot{width:9px;height:9px;border-radius:50%;flex:none;align-self:center}
.doc-date{font-family:var(--mono);font-size:10.5px;color:var(--ink3);margin-left:auto;white-space:nowrap}
/* ── donut 域分布环 (2026-12-14) ── */
.donut-wrap{display:flex;align-items:center;gap:18px;justify-content:center;margin:18px auto 0;max-width:420px}
.donut-legend{list-style:none;text-align:left}
.donut-legend li{display:flex;align-items:center;gap:7px;font-size:12.5px;color:var(--ink2);padding:2px 0}
.donut-legend b{color:var(--ink)}
.donut-legend .pct{font-family:var(--mono);font-size:11px;color:var(--ink3);margin-left:auto;padding-left:12px}
/* ── modeling 纸感表格卡 (2026-12-14) ── */
.paper-table{width:100%;border-collapse:collapse;font-size:13px}
.paper-table th{font-family:var(--serif);font-size:12px;letter-spacing:.1em;color:var(--ink2);text-align:left;padding:6px 10px;border-bottom:2px solid var(--ink);white-space:nowrap}
.paper-table td{padding:6px 10px;border-bottom:1px solid var(--edge);vertical-align:top}
.paper-table td.num,.paper-table th.num{text-align:right;font-family:var(--mono);font-size:12px}
.paper-table tr:hover td{background:var(--well)}
/* onboarding 首运向导 (wizard-w4): 步骤卡 + 空库横幅; 状态色只表完成/警示 */
.onb-banner{background:var(--card);border:1px solid var(--amber);border-left:4px solid var(--amber);border-radius:4px;padding:12px 16px;margin:0 0 18px;font-size:13.5px;color:var(--ink)}
.step{display:flex;gap:14px;background:var(--card);border:1px solid var(--edge);border-radius:4px;padding:16px 18px;margin-bottom:12px;align-items:flex-start}
.step-no{flex:none;width:28px;height:28px;display:flex;align-items:center;justify-content:center;font-family:var(--serif);font-weight:700;font-size:14px;color:var(--ink2);border:2px solid var(--ink3);border-radius:3px;transform:rotate(-6deg)}
.step.done{border-color:var(--moss)}
.step.done .step-no{border-color:var(--moss);color:var(--moss);transform:none}
.step h3{margin:0 0 4px;font-size:15px;font-weight:700}
.step p{margin:0 0 8px;color:var(--ink2);font-size:13px}
@media(max-width:768px){
  body{padding:14px 12px}
  .catalog-nav{padding:12px 2px 10px;gap:12px}
  .catalog-nav .logo{font-size:17px}
  .catalog-nav .drawer{flex-wrap:nowrap;overflow-x:auto}
  .catalog-nav a.tab{font-size:13.5px;padding:3px 8px;white-space:nowrap}
  .hero{padding:22px 14px}
  .hero-title{font-size:26px}
  .hero-sub{font-size:12px}
  .layout{grid-template-columns:1fr}
  .row{flex-direction:column;gap:8px}
  .row>*{flex:auto}
  .entity-grid{grid-template-columns:1fr}
  .tri-zone{grid-template-columns:1fr}
  .graph-scroll{overflow-x:auto;-webkit-overflow-scrolling:touch}
  .graph-scroll svg{min-width:540px}
}
"""

def get_db() -> sqlite3.Connection:  # type: ignore[no-untyped-def]
    db_path = get_artifact_path("retrievalDatabase")
    conn = sqlite3.connect(str(db_path), timeout=15)  # INC-20261215b
    conn.execute("PRAGMA busy_timeout=15000")
    conn.row_factory = sqlite3.Row
    return conn


def get_health_status() -> dict[str, object]:
    manifest = get_workspace_manifest() or {}
    db_path = Path(get_artifact_path("retrievalDatabase"))
    db_path.parent.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(str(db_path), timeout=15) as conn:  # INC-20261215b
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("SELECT 1")

    return {
        "status": "ok",
        "workspace": {
            "name": manifest.get("name", "kos-default"),
            "zones": len((manifest.get("zones") or {})),
        },
        "database": {
            "path": str(db_path),
            "reachable": True,
        },
    }


_PAGE_TITLES = {
    "search": "检索", "entities": "实体索引", "entity": "实体详情",
    "docs": "文档索引", "doc": "文档详情", "graph": "关系图谱",
    "patrol": "运行巡检", "context": "上下文", "modeling": "建模",
    "ontology": "本体", "onboarding": "首运向导", "about": "关于",
}


def render(template: str, **ctx) -> str:  # type: ignore[no-untyped-def]
    page = _PAGE_TITLES.get(template, "面板")
    html = f"""<!DOCTYPE html><html lang="zh"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<meta name="description" content="KOS 知识索引面板——检索、实体、文档与图谱的纸感工作台">
<title>KOS · {page}</title><style>{CSS}</style></head><body>
<a class="skip" href="#main">跳到主内容</a>
<nav class="catalog-nav">
<span class="logo">KOS<em> · 知识索引</em></span>
<span class="drawer">
<a href="/" class="tab {"active" if template == "search" else ""}">检索</a>
<a href="/entities" class="tab {"active" if template in ("entities", "entity") else ""}">实体</a>
<a href="/doc" class="tab {"active" if template == "docs" else ""}">文档</a>
<a href="/graph" class="tab {"active" if template == "graph" else ""}">图谱</a>
<a href="/patrol" class="tab {"active" if template == "patrol" else ""}">巡检</a>
<a href="/context" class="tab {"active" if template == "context" else ""}">上下文</a>
<a href="/modeling" class="tab {"active" if template == "modeling" else ""}">建模</a>
<a href="/onboarding" class="tab {"active" if template == "onboarding" else ""}">入门</a>
<a href="/about" class="tab {"active" if template == "about" else ""}">关于</a>
</span></nav>
<main id="main">"""
    for line in _render_content(template, ctx):  # type: ignore[no-untyped-call, func-returns-value, attr-defined]
        html += line + "\n"
    html += "</main></body></html>"
    return html


def _render_content(template, ctx) -> Iterator[str]:  # type: ignore[no-untyped-def]
    if template == "search":
        yield from _render_search(ctx)  # type: ignore[no-untyped-call, misc, func-returns-value]
    elif template == "ontology":
        yield from _render_ontology(ctx)  # type: ignore[no-untyped-call, misc, func-returns-value]
    elif template == "graph":
        yield from _render_graph(ctx)  # type: ignore[no-untyped-call, misc, func-returns-value]
    elif template == "patrol":
        yield from _render_patrol(ctx)  # type: ignore[no-untyped-call, misc, func-returns-value]
    elif template == "context":
        yield from _render_context(ctx)  # type: ignore[no-untyped-call, misc, func-returns-value]
    elif template == "about":
        yield from _render_about(ctx)  # type: ignore[no-untyped-call, misc, func-returns-value]
    elif template == "entity":
        yield from _render_entity(ctx)  # type: ignore[no-untyped-call, misc, func-returns-value]
    elif template == "modeling":
        yield from _render_modeling(ctx)  # type: ignore[no-untyped-call, misc, func-returns-value]
    elif template == "entities":
        yield from _render_entities(ctx)  # type: ignore[no-untyped-call, misc, func-returns-value]
    elif template == "docs":
        yield from _render_docs(ctx)  # type: ignore[no-untyped-call, misc, func-returns-value]
    elif template == "onboarding":
        yield from _render_onboarding(ctx)  # type: ignore[no-untyped-call, misc, func-returns-value]


_ZONE_BG = {
    "personal": "var(--seal)", "family": "var(--moss)", "default": "var(--indigo)",
    "genesis-engineering-candidate": "var(--zone-gec)",
    "bos_registry": "var(--plum)", "mof-ssot": "var(--teal)",
}


def _zone_bg(z: str, i: int = 0) -> str:
    """zone → 维度色 (纸感 token; 未知 zone 轮换补位, 永不与状态色混用)."""
    return _ZONE_BG.get(z, ["var(--plum)", "var(--teal)", "var(--ink2)"][i % 3])


_CANON_TAIL_RE = re.compile(r"\s*[—-]\s*canonical at\s.*$")


def _clean_desc(desc: str) -> str:
    """J25: ingest 机器尾巴「— canonical at <path>」不进人读面."""
    return _CANON_TAIL_RE.sub("", desc).rstrip(" —-")


def _jump_form(path: str, hiddens: str) -> str:
    return ('<form method="get" action="' + path + '" style="display:flex;gap:4px;align-items:center;margin:0">' + hiddens
            + '<input type="number" name="page" min="1" style="width:64px;font-size:12px;padding:2px 4px" value="" placeholder="页" aria-label="跳转到页">'
            + '<button type="submit" style="font-size:12px;padding:2px 8px">跳</button></form>')


def _spark_path(vals: list, w: int, h: int) -> str:  # type: ignore[no-untyped-def]
    """时序折线 SVG path (归一化, 上下 2px 边距; 峰值拉满防平线)."""
    if not vals:
        return ""
    mx, mn = max(vals), min(vals)
    span = (mx - mn) or 1
    n = len(vals)
    pts = [
        f"{i * (w - 2) / max(n - 1, 1) + 1:.1f},{h - 2 - (v - mn) / span * (h - 4):.1f}"
        for i, v in enumerate(vals)
    ]
    return "M" + " L".join(pts)


def _spark_band(flags: list, w: int, h: int) -> str:  # type: ignore[no-untyped-def]
    """主面状态色带: 每轮一格竖条, ok=中性墨 fail=seal (状态色只表状态)."""
    if not flags:
        return ""
    n = len(flags)
    out = []
    for i, ok in enumerate(flags):
        fill = "var(--ink3)" if ok else "var(--seal)"
        out.append(
            f'<rect x="{i * w / n:.2f}" y="0" width="{w / n:.2f}" height="{h}" '
            f'fill="{fill}" opacity="{0.3 if ok else 0.85}"/>')
    return "".join(out)


def _donut_block(dist: list, title: str) -> str:  # type: ignore[no-untyped-def]
    """域分布 SVG 环形图: 服务端算弧段, stroke-dasharray 分段, 零 JS."""
    total = sum(n for _, n in dist) or 1
    r_, c_ = 48.0, 2 * 3.141592653589793 * 48.0
    segs, off = [], 0.0
    for i, (z, n) in enumerate(dist[:8]):
        frac = n / total
        segs.append(
            f'<circle cx="60" cy="60" r="{r_}" fill="none" stroke="{_zone_bg(z, i)}" stroke-width="14" '
            f'stroke-dasharray="{frac * c_:.1f} {c_:.1f}" stroke-dashoffset="{-off:.1f}" '
            f'transform="rotate(-90 60 60)"/>')
        off += frac * c_
    legend = "".join(
        f'<li><span class="zdot" style="background:{_zone_bg(z, i)}"></span>'
        f'<a href="/?zone={quote(str(z))}">{escape(str(z))}</a> <b>{n}</b>'
        f'<span class="pct">{n * 100 // total}%</span></li>'
        for i, (z, n) in enumerate(dist[:8])
    )
    return (
        '<div class="donut-wrap">'
        f'<svg viewBox="0 0 120 120" width="150" height="150" role="img" aria-label="{escape(title)}环形图">'
        + "".join(segs)
        + f'<text x="60" y="57" text-anchor="middle" font-size="18" fill="var(--ink)" font-weight="700">{total}</text>'
        + '<text x="60" y="72" text-anchor="middle" font-size="10.5" fill="var(--ink2)">docs</text>'
        "</svg>"
        f'<ul class="donut-legend">{legend}</ul>'
        "</div>"
    )


def _render_search(ctx) -> Iterator[str]:  # type: ignore[no-untyped-def]
    q = ctx.get("q", "")
    zone = ctx.get("zone", "")
    results = ctx.get("results", [])
    count = ctx.get("count", 0)
    zones = ctx.get("zones", [])
    total = ctx.get("total", 0)
    popular = ctx.get("popular", [])
    related = ctx.get("related", [])
    zone_dist = ctx.get("zone_dist", {})
    error = ctx.get("error", "")
    too_long = ctx.get("too_long", False)
    zone_unknown = ctx.get("zone_unknown", False)
    zone_total = ctx.get("zone_total", [])
    ent_tags = ctx.get("ent_tags", {})
    max_score = float(ctx.get("max_score", 0) or 0)
    _ARM = {"keyword": ("关", "arm-keyword"), "semantic": ("语", "arm-semantic"), "graph": ("图", "arm-graph")}
    if not q:
        # hero: 无查询时的门面
        yield '<div class="hero">'
        yield '<h1 class="hero-title">KOS <span>· 知识索引</span></h1>'
        yield f'<p class="hero-sub">{total} 份文档 · {len(zones)} 个域 · 全文 / 语义 / 图谱三臂检索</p>'
        yield '<form method="get" class="hero-form">'
        yield f'<input name="q" value="" placeholder="检索全部知识…" autofocus>'
        yield '<button type="submit" class="search-btn"><span>检 索</span></button></form>'
        yield '<div class="zone-chips">'
        for z in zones:
            yield f'<a class="chip" href="/?zone={z}">{z}</a>'
        yield "</div></div>"
        if popular:
            yield '<div style="max-width:420px;margin:26px auto 0;text-align:center">'
            yield '<p class="count-note">最近检索</p>'
            yield ('<div style="display:flex;flex-wrap:wrap;gap:8px;justify-content:center">'
                   + "".join(
                       f'<a class="chip" style="overflow-wrap:anywhere" '
                       f'href="/?q={quote(str(it.get("query", "")))}">{escape(str(it.get("query", ""))[:18])}</a>'
                       for it in popular[:8])
                   + '</div>')
            yield "</div>"
        yield '<p class="count-note" style="margin-top:18px">试试从这些开始</p>'
        yield '<div class="zone-chips" style="margin-top:8px">'
        for _w, _enc in _ONBOARDING_CHIPS:
            yield f'<a class="chip" href="/?q={_enc}">{_w}</a>'
        yield "</div>"
        if zone_total:
            yield _donut_block(zone_total, "域分布")
        return
    yield f'<form method="get" style="margin-bottom:6px"><div class="row">'
    yield f'<input name="q" value="{escape(q)}" autofocus style="flex:3">'
    yield '<select name="zone" style="flex:1"><option value="">全部域</option>'
    for z in zones:
        sel = "selected" if z == zone else ""
        yield f'<option value="{z}" {sel}>{z}</option>'
    yield '</select><button type="submit" class="search-btn"><span>检索</span></button></div></form>'
    q_esc = escape(q)
    yield f'<p class="count-note">{count} 份索引卡 · {q_esc}</p>'
    if zone_unknown:
        yield f'<p class="count-note warn">未知域「{escape(zone)}」——该域暂无文档；换用域下拉中的既有域，或放开到全部域</p>'
    yield '<div class="layout"><div>'
    if too_long:
        # 超长查询拒绝卡 (422)
        yield '<div class="state-card state-err"><span class="state-stamp" aria-hidden="true">逾</span>'
        yield '<h3 class="state-title">查询词过长 · 已超出 200 字上限</h3>'
        yield f'<p class="state-body">「{q_esc[:40]}…」过长，三臂全库检索会被拖慢。请精简后重试。</p></div>'
        yield "</div></div>"
        return
    if error:
        # 错误态: 引擎异常 → 纸感错误卡 (不裸 traceback)
        yield '<div class="state-card state-err"><span class="state-stamp" aria-hidden="true">误</span>'
        yield '<h3 class="state-title">检索异常 · 引擎未能完成本次检索</h3>'
        yield f'<p class="state-body">「{q_esc}」的检索中途出了差错，本柜未敢草率呈报。可稍后重试，或先巡检库房。</p>'
        yield f'<p class="state-detail">{escape(error)[:160]}</p>'
        yield f'<div class="state-actions">建议：<a href="/?q={quote(q)}">稍后重试</a> · <a href="/patrol">查看巡检报告</a> · <a href="/api/v1/health">健康接口</a></div></div>'
        yield "</div></div>"
        return
    if not results:
        # 空结果态: 有查询无命中 → 纸感空态卡
        yield '<div class="state-card"><span class="state-stamp" aria-hidden="true">空</span>'
        yield f'<h3 class="state-title">未检出 · 「{q_esc}」暂无对应索引卡</h3>'
        yield '<p class="state-body">没有命中，换个词试试——三臂检索对自然语言友好：换口语化的说法（如「体检报告」换「复查」），语义臂可能就认出来了。</p>'
        yield '<ul class="state-tips">'
        if related:
            chips = " ".join(
                f'<a class="chip" href="/?q={quote(str(w))}">{escape(str(w)[:18])}</a>'
                for w in related[:4]
            )
            yield f"<li>换用联想词再检：{chips}</li>"
        else:
            yield "<li>换个关键词、换个说法重试。</li>"
        if zone:
            zone_esc = zone.replace("<", "&lt;")
            yield f'<li>当前仅检索「{zone_esc}」域——<a href="/?q={quote(q)}">放开到全部域</a>再试一次。</li>'
        else:
            yield "<li>用检索框的域下拉收窄或更换检索域，命中会更集中。</li>"
        yield '<li><a href="/graph">图谱漫游</a>：从实体与关系出发找到相关文档。</li>'
        yield "<li>刚写的文件还没进索引？索引器每 300 秒增量一轮，或 <code class=\"cmd\">kos index --incremental</code> 立即手动触发。</li>"
        yield "</ul></div>"
        yield "</div></div>"
        return
    for r in results:
        z = str(r.get("zone", "default") or "default")
        z_cls = re.sub(r"[^a-z0-9_-]", "", z) or "default"
        src = str(r.get("source", "keyword") or "keyword")
        arm_ch, arm_cls = _ARM.get(src, ("关", "arm-keyword"))
        snippet = (r.get("snippet") or "")[:400].replace("<", "&lt;")
        title = str(r.get("title", ""))[:120].replace("<", "&lt;")
        doc_href = quote(str(r.get("doc_id", "")), safe="")
        yield f'<div class="index-card z-{z_cls}">'
        yield '<span class="punch p1" aria-hidden="true"></span><span class="punch p2" aria-hidden="true"></span>'
        yield f'<span class="arm-badge {arm_cls}" title="检索来源: {escape(src)}">{arm_ch}</span>'
        yield f'<h3 class="card-title"><a href="/doc/{doc_href}">{title}</a></h3>'
        yield '<div class="meta-row">'
        for t in (r.get("kind"), z, r.get("trust_level")):
            if t:
                yield f'<span class="tag">{escape(str(t))}</span>'
        if r.get("_distance") is not None:
            yield f'<span class="dist">Δ{r["_distance"]:.3f}</span>'
        yield "</div>"
        # 结构化徽章行: 来源 / zone / score 刻度条 (12-14 结构化缺口)
        score = r.get("_rrf_score")
        yield '<div class="badge-row">'
        yield f'<span class="src-badge" title="命中来源">{escape(src)}</span>'
        yield f'<span class="zone-badge zb-{z_cls}" title="所属域">{escape(z)}</span>'
        if score is not None and max_score > 0:
            try:
                sc = max(0.0, float(score) or 0.0)
                pct = min(100, round(sc / max_score * 100))
                yield (f'<span class="score-bar" title="相关度 {sc:.3f} / 本页最高 {max_score:.3f}">'
                       f'<span class="score-fill" style="width:{pct}%"></span></span>'
                       f'<span class="score-num">{sc:.3f}</span>')
            except (TypeError, ValueError):
                pass
        yield "</div>"
        tags = ent_tags.get(str(r.get("doc_id", "")), [])[:3]
        if tags:
            yield '<div class="ent-tags" title="关联实体">'
            for eid, lbl in tags:
                yield f'<a class="ent-tag" href="/entity/{quote(eid, safe="")}">{escape(lbl[:20])}</a>'
            yield "</div>"
        yield f'<div class="path">{escape(str(r.get("canonical_path", "")))}</div>'
        if snippet:
            yield f'<div class="snippet">{snippet}</div>'
        yield '<span class="stamp" aria-hidden="true">阅</span>'
        yield "</div>"
    yield "</div>"
    # 右栏: 记忆/相关词/域分布
    yield '<aside class="side">'
    if popular:
        yield "<section><h4>热 门 检 索</h4><ul>"
        for it in popular[:8]:
            yield f'<li><a href="/?q={it.get("query","")}">{str(it.get("query",""))[:20]}</a> <span style="color:var(--ink3)">×{it.get("count",1)}</span></li>'
        yield "</ul></section>"
    if related:
        yield "<section><h4>相 关 词</h4><ul>"
        for w in related[:10]:
            yield f'<li><a href="/?q={w}">{w}</a></li>'
        yield "</ul></section>"
    if zone_dist:
        mx = max(zone_dist.values()) or 1
        yield "<section><h4>域 分 布</h4>"
        for zz, n in sorted(zone_dist.items(), key=lambda x: -x[1]):
            pct = int(n / mx * 100)
            yield f'<div style="display:flex;align-items:center;gap:8px;font-size:12px;margin:3px 0"><span style="width:86px;color:var(--ink2)">{zz}</span><span class="bar" style="flex:1"><span class="bar-fill" style="width:{pct}%"></span></span><span style="color:var(--ink3)">{n}</span></div>'
        yield "</section>"
    yield "</aside></div>"


def _render_ontology(ctx) -> Iterator[str]:  # type: ignore[no-untyped-def]
    entities = ctx.get("entities", [])
    q = ctx.get("q", "")
    yield "<h1>🕸 Knowledge Ontology</h1>"
    yield '<form method="get"><div class="row">'
    yield f'<input name="q" value="{escape(q)}" placeholder="Filter entities..." style="flex:3" autofocus>'
    yield '<button type="submit">Filter</button></div></form>'

    # Group by entity type
    type_order = ["Person", "Organization", "Project", "Concept", "Event", "Document"]
    type_icons = {
        "Person": "👤",
        "Organization": "🏢",
        "Project": "📋",
        "Concept": "💡",
        "Event": "📅",
        "Document": "📄",
    }
    grouped: dict[str, list[dict[str, Any]]] = {}
    for e in entities:
        t = e.get("entity_type", "Other")
        grouped.setdefault(t, []).append(e)

    total_with_rels = 0
    for t in type_order:
        if t not in grouped:
            continue
        items = grouped[t]
        icon = type_icons.get(t, "•")
        rel_count = sum(1 for e in items if e.get("rel_total", 0) > 0)
        total_with_rels += rel_count
        open_attr = "open" if t in ("Person", "Organization") else ""
        yield f'<div class="type-section"><details {open_attr}>'
        yield f'<summary class="type-header">{icon} {t} <span class="type-count">{len(items)} entities · {rel_count} with relations</span></summary>'
        yield '<div class="entity-grid">'
        for e in items:
            rcnt = e.get("rel_total", 0)
            yield f'<a href="/entity/{e["entity_id"]}" class="entity-card" style="text-decoration:none">'
            yield f'<div class="ename">{icon} {e["label"]}</div>'
            # Mini description snippet
            desc = _clean_desc((e.get("description") or "").replace("\n", " "))[:60]
            if desc and e.get("entity_type") != "Document":
                yield f'<div class="edesc">{desc}</div>'
            yield f'<div class="emeta"><span>{e.get("primary_zone", "")}</span></div>'
            yield '<div class="erels">'
            out_cnt = e.get("out_count", 0)
            in_cnt = e.get("in_count", 0)
            if rcnt > 0:
                if out_cnt:
                    yield f'<span class="erel-tag out"><strong>{out_cnt}</strong> 出</span>'
                if in_cnt:
                    yield f'<span class="erel-tag in"><strong>{in_cnt}</strong> 入</span>'
            else:
                yield '<span class="erel-tag warn">孤立</span>'
            yield "</div>"
            yield "</div>"
        yield "</div></details></div>"

    total = len(entities)
    orphan = total - total_with_rels
    yield f'<p style="color:var(--ink2);margin-top:16px">{total} entities total · {orphan} orphans ({orphan * 100 // max(total, 1)}%)</p>'


def _render_entity(ctx) -> Iterator[str]:  # type: ignore[no-untyped-def]
    e = ctx.get("entity", {})
    outgoing = ctx.get("outgoing", [])
    incoming = ctx.get("incoming", [])
    docs = ctx.get("docs", [])
    doc_count = ctx.get("doc_count", len(docs))
    if not e:
        yield "<h1>Entity not found</h1>"
        return

    type_icon = {
        "Person": "👤",
        "Organization": "🏢",
        "Project": "📋",
        "Concept": "💡",
        "Event": "📅",
        "Document": "📄",
    }.get(e.get("entity_type", ""), "•")
    yield '<div style="display:flex;align-items:center;gap:12px;margin-bottom:16px">'
    yield f'<span style="font-size:32px">{type_icon}</span>'
    yield "<div>"
    yield f'<h1 style="margin:0">{escape(str(e.get("label", "")))}</h1>'
    yield f'<span style="color:var(--ink2);font-size:13px">{escape(str(e.get("entity_type", "")))} · {escape(str(e.get("primary_zone", "")))} · {doc_count} docs</span>'
    yield "</div></div>"

    # 三区布局: 属性 / 关系(谓词分组双向) / 关联文档 (12-14 结构化缺口)
    yield '<div class="tri-zone"><div>'
    # ── 区一: 属性 ──
    yield '<div class="card" style="padding:14px 16px"><h2 style="margin:0 0 8px">属 性</h2>'
    yield '<table class="kv-table"><tbody>'
    for k, v in (("类型", e.get("entity_type")), ("域", e.get("primary_zone")),
                 ("状态", e.get("status")), ("置信度", e.get("confidence")),
                 ("更新", e.get("updated_at"))):
        if v not in (None, ""):
            yield f'<tr><th>{k}</th><td>{escape(str(v))}</td></tr>'
    yield "</tbody></table>"
    desc = _clean_desc((e.get("description") or "").strip())
    if desc:
        yield '<div style="margin-top:10px;font-size:13px;line-height:1.6;color:var(--ink)">'
        for line in desc.split("\n")[:15]:
            line = line.strip()
            if not line:
                continue
            # escape 先行 (desc 可含文档抽取内容——原文直传是注入面) 再套
            # 实体引用链接 + 行内 markdown (粗体/码/http 链接)
            line = line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            line = re.sub(r"\[person-(\w+)\]\(#person-\w+\)", r'<a href="/entity/P:\1">P:\1</a>', line)
            line = re.sub(r"\[org-(\w+)\]\(#org-\w+\)", r'<a href="/entity/O:\1">O:\1</a>', line)
            yield f'<p style="margin:4px 0">{_md_inline(line)}</p>'
        yield "</div>"
    yield "</div></div>"

    # ── 区二: 关系 (谓词分组, 进/出双向) ──
    yield "<div>"
    rel_groups: dict[str, list[tuple[str, str, str]]] = {}
    for r in outgoing:
        rel_groups.setdefault(str(r.get("predicate", "rel")), []).append(
            ("out", str(r.get("target_id", "")), str(r.get("other_label") or r.get("target_id", ""))))
    for r in incoming:
        rel_groups.setdefault(str(r.get("predicate", "rel")), []).append(
            ("in", str(r.get("source_id", "")), str(r.get("other_label") or r.get("source_id", ""))))
    yield f'<div class="card" style="padding:14px 16px"><h2 style="margin:0 0 8px">关 系 · {len(rel_groups)} 谓词 / {len(outgoing) + len(incoming)} 条</h2>'
    if not rel_groups:
        yield '<p class="count-note">孤立实体——尚无任何关系指向或出自它。</p>'
    for pred in sorted(rel_groups, key=lambda p: p.lower()):
        items = rel_groups[pred]
        yield f'<div class="rel-group"><h5>{escape(pred)} · {len(items)}</h5>'
        for d, oid, olbl in items:
            cls = "out" if d == "out" else "in"
            arrow = "→" if d == "out" else "←"
            yield (f'<div class="rel-line"><span class="rel-dir {cls}">{"出" if d == "out" else "入"}</span>'
                   f'<a href="/entity/{quote(oid, safe="")}">{escape(olbl)}</a>'
                   f'<span style="color:var(--ink3)">{arrow}</span></div>')
        yield "</div>"
    yield "</div></div>"

    # ── 区三: 关联文档 (kos_entity_docs 桥接) ──
    yield '<div class="span2">'
    yield f'<div class="card" style="padding:14px 16px"><h2 style="margin:0 0 8px">关 联 文 档 · {len(docs)}</h2>'
    if not docs:
        yield '<p class="count-note">该实体尚未桥接到任何文档。</p>'
    else:
        seen: dict[str, dict] = {}  # 展示层去重: 同 title+date 只显一行, ×N 标记 (库内同名冗余判例)
        for d in docs:
            k = f'{d.get("title", "")}|{str(d.get("updated_at", ""))[:10]}'
            if k in seen:
                seen[k]["n"] += 1
            else:
                seen[k] = {"d": d, "n": 1}
        for v in seen.values():
            d = v["d"]
            z = str(d.get("zone", "default") or "default")
            dt = str(d.get("updated_at", "") or "")[:10]
            dup = ' <span class="count-note">×N</span>'.replace("N", str(v["n"])) if v["n"] > 1 else ""
            yield (f'<div class="doc-line"><span class="zdot" style="background:{_zone_bg(z)}" title="{escape(z)}"></span>'
                   f'<a href="/doc/{quote(str(d.get("doc_id", "")), safe="")}">{escape(str(d.get("title", ""))[:80])}</a>'
                   f'<span class="doc-date">{dt}{dup}</span></div>')
    yield "</div></div></div>"
    yield '<p style="margin-top:18px"><a href="/graph">← 图谱</a> · <a href="/modeling">建模</a> · <a href="/">检索</a></p>'


# Cache for entity labels (in-memory, resets on server restart)
_entity_label_cache: dict[str, str] = {}


def _render_modeling(ctx) -> Iterator[str]:  # type: ignore[no-untyped-def]
    type_rows = ctx.get("type_rows", [])
    pred_rows = ctx.get("pred_rows", [])
    meta_rows = ctx.get("meta_rows", [])
    yield "<h1>🏛 本体建模</h1>"
    yield '<p class="count-note">类型系统 · 谓词表 · 本体元信息 —— 全部来自库内实时聚合, 只读浏览</p>'
    if not type_rows and not pred_rows:
        yield '<div class="card" style="padding:24px;text-align:center">'
        yield "<h3>本体尚为空白</h3>"
        yield '<p class="count-note">kos_entities / kos_relations 无数据 —— 先运行增量或导入脚本。</p>'
        yield "</div>"
        return
    # ── 类型系统 ──
    yield '<div class="card" style="padding:14px 16px;margin-bottom:16px">'
    yield f'<h2 style="margin:0 0 8px">类 型 系 统 · {len(type_rows)} 类</h2>'
    yield '<table class="paper-table"><thead><tr><th>类型</th><th>层级</th><th class="num">实例数</th><th>示例实体</th></tr></thead><tbody>'
    for row in type_rows:
        ex = " · ".join(
            f'<a href="/entity/{quote(eid, safe="")}">{escape(str(lbl))}</a>'
            for lbl, eid in row.get("examples", []))
        tname = str(row.get("type", ""))
        dn = str(row.get("display_name") or "")
        parent = str(row.get("parent") or "")
        hier = (f'<span style="color:var(--ink3)">{escape(parent)} →</span> ' if parent else "") + f"<b>{escape(tname)}</b>"
        dn_html = f' <span style="color:var(--ink3)">{escape(dn)}</span>' if dn else ""
        yield (f'<tr><td>{hier}{dn_html}</td>'
               f'<td style="color:var(--ink3);font-size:11.5px">{"子类型" if parent else "根类型"}</td>'
               f'<td class="num">{int(row.get("count", 0))}</td><td>{ex}</td></tr>')
    yield "</tbody></table></div>"
    # ── 谓词表 ──
    n_total = pred_rows[0].get("n_total", len(pred_rows)) if pred_rows else 0
    yield '<div class="card" style="padding:14px 16px;margin-bottom:16px">'
    yield f'<h2 style="margin:0 0 8px">谓 词 表 · {n_total} 种</h2>'
    yield '<table class="paper-table"><thead><tr><th>predicate</th><th>约束 (domain → range)</th><th class="num">使用次数</th><th>示例对</th></tr></thead><tbody>'
    for row in pred_rows:
        dom = str(row.get("domain") or "")
        rng = str(row.get("range_type") or "")
        cons = (f'<span style="color:var(--seal)">{escape(dom)}</span>'
                f' <span style="color:var(--ink3)">→</span> '
                f'<span style="color:var(--moss)">{escape(rng)}</span>') if (dom and rng) else \
               '<span style="color:var(--ink3)">无约束</span>'
        yield (f'<tr><td>{escape(str(row.get("pred", "")))}</td>'
               f'<td style="font-size:11.5px">{cons}</td>'
               f'<td class="num">{int(row.get("count", 0))}</td>'
               f'<td>{escape(str(row.get("ex_s", "")))} <span style="color:var(--seal)">→</span> {escape(str(row.get("ex_t", "")))}</td></tr>')
    yield "</tbody></table></div>"
    # ── 元模型一致性 (domain-range 违例, 实时只读) ──
    violations = ctx.get("violations", [])
    yield '<div class="card" style="padding:14px 16px;margin-bottom:16px;border-left:3px solid '
    yield 'var(--moss)" >' if not violations else 'var(--seal)">'
    yield f'<h2 style="margin:0 0 8px">元 模 型 一 致 性 · {len(violations)} 组违例</h2>'
    if violations:
        yield '<table class="paper-table"><thead><tr><th>谓词</th><th>实际 source → target</th><th class="num">条数</th></tr></thead><tbody>'
        for v in violations:
            yield (f'<tr><td>{escape(str(v.get("pred", "")))}</td>'
                   f'<td style="font-size:11.5px;color:var(--ink2)">'
                   f'{escape(str(v.get("src_type", "")))} → {escape(str(v.get("tgt_type", "")))}</td>'
                   f'<td class="num">{int(v.get("n", 0))}</td></tr>')
        yield "</tbody></table>"
        yield '<p class="count-note" style="margin:8px 0 0">违例 = 约束谓词的端点类型与元模型不符 —— 抽取噪声或类型缺口信号</p>'
    else:
        yield '<p class="count-note" style="margin:4px 0 0">✓ 全部约束谓词的端点类型符合元模型</p>'
    yield "</div>"
    # ── 注册表漂移 (drift): 库内谓词/类型未登记 → 补注册信号 ──
    dp = ctx.get("drift_preds", [])
    dt = ctx.get("drift_types", [])
    if dp or dt:
        yield '<div class="card" style="padding:14px 16px;margin-bottom:16px;border-left:3px solid var(--amber)">'
        yield f'<h2 style="margin:0 0 8px">注 册 表 漂 移 · 谓词 {len(dp)} / 类型 {len(dt)}</h2>'
        if dp:
            yield '<p class="count-note" style="margin:0 0 4px">未注册谓词（写面绕过元模型）：</p>'
            for pr, n in dp:
                yield (f'<span style="display:inline-block;margin:2px 6px 2px 0;font-size:11.5px">'
                       f'<code>{escape(pr)}</code> <span style="color:var(--amber)">{n}</span></span>')
        if dt:
            yield '<p class="count-note" style="margin:6px 0 4px">未注册实体类型：</p>'
            for tp, n in dt:
                yield (f'<span style="display:inline-block;margin:2px 6px 2px 0;font-size:11.5px">'
                       f'<code>{escape(tp)}</code> <span style="color:var(--amber)">{n}</span></span>')
        yield ('<p class="count-note" style="margin:8px 0 0">处置：登记进 PREDICATE_META / ENTITY_TYPE_META 后 '
               '跑 <code class="cmd">auto_builder.py --metamodel</code>；脏数据留实体治理轨</p>')
        yield "</div>"
    # ── 本体元信息 (运维细节, 折叠收起 — 产品页不裸奔 runbook 判例) ──
    if meta_rows:
        latest_key = str(meta_rows[-1][0]) if meta_rows else ""
        yield '<div class="card" style="padding:14px 16px">'
        yield (f'<details><summary style="cursor:pointer;font-weight:600">'
               f'本 体 元 信 息 · {len(meta_rows)} 条 (运维细节, 点击展开)</summary>'
               f'<p class="count-note" style="margin:6px 0">最新批次: {escape(latest_key)}</p>')
        yield '<table class="kv-table"><tbody>'
        for k, v in meta_rows:
            v_show = v if len(v) <= 300 else v[:300] + "…"
            yield f'<tr><th>{escape(k)}</th><td><code style="font-size:11px;word-break:break-all">{escape(v_show)}</code></td></tr>'
        yield "</tbody></table></details></div>"


_ENTITY_TYPE_BG = {
    "Person": "var(--seal)", "Organization": "var(--moss)", "location": "var(--plum)",
    "system": "var(--teal)", "Concept": "var(--indigo)",
}


def _render_entities(ctx) -> Iterator[str]:  # type: ignore[no-untyped-def]
    """实体索引页 — 类型筛选 / 关键词 / 分页, 零 JS."""
    types = ctx.get("types", [])
    rows = ctx.get("rows", [])
    total = int(ctx.get("total", 0) or 0)
    page = int(ctx.get("page", 1) or 1)
    per = int(ctx.get("per", 60) or 60)
    cur_type = str(ctx.get("type", "") or "")
    q = str(ctx.get("q", "") or "")
    linked = "0" if str(ctx.get("linked", "1")) == "0" else "1"
    iso_stats = ctx.get("iso_stats") or []
    pages = max(1, (total + per - 1) // per)
    yield "<h1>🗂 实体索引</h1>"
    if linked == "0" and iso_stats:
        _ISO_ADVICE = {
            "ascii": ("纯 ASCII（slug/编号）", "建议删除", "var(--seal)"),
            "overlong": ("超长（路径/URL）", "建议删除", "var(--seal)"),
            "cjk": ("含中文", "deep 二轮已跑，余量待 LLM 慢道", "var(--amber)"),
            "other": ("其他（符号/emoji）", "个审", "var(--ink2)"),
        }
        yield '<div class="card" style="padding:12px 14px;margin:10px 0;border-left:3px solid var(--amber)">'
        _iso_total = sum(n for _, n in iso_stats)
        yield (f'<p class="count-note" style="margin:0 0 6px">🧹 孤岛净化参考（共 '
               f'{_iso_total} 条 · 删除批需创造者批准）</p>')
        for cls, n in iso_stats:
            name, advice, color = _ISO_ADVICE.get(cls, (cls, "个审", "var(--ink2)"))
            yield (f'<p style="font-size:11.5px;margin:2px 0">'
                   f'<b style="color:{color}">{name}</b> · {n} 条 · '
                   f'<span style="color:var(--ink3)">{advice}</span></p>')
        yield "</div>"
    yield (f'<p class="count-note">库内共 <b>{total}</b> 个实体'
           + (f'（类型 <b>{escape(cur_type)}</b>）' if cur_type else "")
           + (f'（含关键词 <b>{escape(q)}</b>）' if q else "")
           + ('（<b>仅关联</b>）' if linked == "1" else '（<b>孤岛</b>）')
           + f' · 第 {page}/{pages} 页</p>')
    # 筛选条: 类型芯片 + 关键词输入 (GET 表单, 参数互不覆盖)
    yield '<div class="card" style="padding:12px 14px;margin-bottom:14px">'
    yield '<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:10px">'
    yield f'<a class="chip{" chip-on" if not cur_type else ""}" href="/entities?linked={linked}{("&q=" + quote(q)) if q else ""}">全部</a>'
    for t in types:
        tname = str(t.get("type", ""))
        n = int(t.get("count", 0))
        href = f"/entities?type={quote(tname)}&linked={linked}" + (("&q=" + quote(q)) if q else "")
        cls = "chip chip-on" if tname == cur_type else "chip"
        yield f'<a class="{cls}" href="{href}">{escape(tname)} <span style="opacity:.62">{n}</span></a>'
    yield "</div>"
    # 关联筛选双 pill: 已关联(默认, 挡孤岛噪声) / 孤岛(净化审查)
    yield '<div style="display:flex;gap:6px;align-items:center;margin-bottom:10px">'
    yield (f'<a class="chip{" chip-on" if linked == "1" else ""}" '
           f'href="/entities?linked=1{("&type=" + quote(cur_type)) if cur_type else ""}{("&q=" + quote(q)) if q else ""}">有文档关联</a>')
    yield (f'<a class="chip{" chip-on" if linked == "0" else ""}" '
           f'href="/entities?linked=0{("&type=" + quote(cur_type)) if cur_type else ""}{("&q=" + quote(q)) if q else ""}">孤岛（未净化）</a>')
    yield "</div>"
    yield '<form method="get" action="/entities" style="display:flex;gap:8px;align-items:center">'
    if cur_type:
        yield f'<input type="hidden" name="type" value="{escape(cur_type)}">'
    yield (f'<input name="q" value="{escape(q)}" placeholder="按名称搜索实体…" '
           'style="flex:1;min-width:160px;padding:7px 10px;border:1px solid var(--rule,#d8d2c6);'
           'border-radius:3px;background:var(--card);font-size:13px">')
    yield '<button type="submit" class="search-btn"><span>筛 选</span></button>'
    yield "</form></div>"
    if not rows:
        yield ('<div class="state-card"><span class="state-stamp" aria-hidden="true">空</span>'
               '<h3 class="state-title">没有匹配的实体</h3>'
               '<p class="state-body">换个关键词，或点「全部」回到完整列表；'
               '本体由索引器自动抽取，新文档入库后会出现新实体。</p></div>')
        return
    yield '<div class="entity-grid">'
    for r in rows:
        eid = str(r.get("entity_id", ""))
        label = str(r.get("label", "") or eid)
        etype = str(r.get("entity_type", "") or "Concept")
        desc = _clean_desc(str(r.get("description", "") or ""))
        conf = float(r.get("confidence", 0) or 0)
        bg = _ENTITY_TYPE_BG.get(etype, "var(--ink2)")
        yield (
            '<a class="entity-card" href="/entity/' + quote(eid, safe="") + '" '
            'style="display:block;text-decoration:none;color:inherit;padding:10px 12px;'
            'border:1px solid var(--rule,#e2dccf);border-left:3px solid ' + bg + ';'
            'border-radius:3px;background:var(--card);margin-bottom:8px">'
            f'<div style="display:flex;justify-content:space-between;gap:8px;align-items:baseline">'
            f'<b style="font-size:13px">{escape(label[:40])}</b>'
            f'<span style="font-size:10.5px;color:{bg};white-space:nowrap">{escape(etype)}</span></div>'
            + (f'<div style="font-size:11.5px;color:var(--ink2,#6b6257);margin-top:4px">'
               f'{escape(desc[:72])}</div>' if desc else "")
            + f'<div style="font-size:10.5px;color:var(--ink-soft,#9a9184);margin-top:4px">'
              f'置信 {conf:.2f} · {escape(str(r.get("zone", "") or "—"))}</div></a>'
        )
    yield "</div>"
    # 分页 (保留筛选参数)
    if pages > 1:
        base = f"/entities?type={quote(cur_type)}&linked={linked}" + (("&q=" + quote(q)) if q else "")
        yield '<div style="display:flex;gap:10px;justify-content:center;margin:16px 0;font-size:12px">'
        if page > 1:
            yield f'<a href="{base}&page={page - 1}">← 上一页</a>'
        yield f'<span class="count-note">第 {page} / {pages} 页 · 每页 {per}</span>'
        if page < pages:
            yield f'<a href="{base}&page={page + 1}">下一页 →</a>'
        hh = ""
        if cur_type:
            hh += f'<input type="hidden" name="type" value="{escape(cur_type)}">'
        hh += f'<input type="hidden" name="linked" value="{escape(linked)}">'
        if q:
            hh += f'<input type="hidden" name="q" value="{escape(q)}">'
        yield _jump_form("/entities", hh)
        yield "</div>"


_KIND_BG = {"KnowledgeCard": "var(--indigo)", "RawDocument": "var(--teal)", "note": "var(--amber)"}


def _md_inline(text: str) -> str:
    """行内 markdown: 输入须已 escape; **粗**/`码`/[字](http…) 只放行 http(s)."""
    out = re.sub(r"\*\*([^*]{1,120})\*\*", r"<b>\1</b>", text)
    out = re.sub(r"`([^`\n]{1,160})`",
                 r'<code style="font-family:var(--mono);font-size:11.5px;background:var(--well);'
                 r'padding:1px 5px;border-radius:2px">\1</code>', out)
    def _link(m: "re.Match[str]") -> str:
        t, u = m.group(1), m.group(2)
        if re.match(r"^https?://", u):
            return f'<a href="{u}" class="rel-link" target="_blank" rel="noopener">{t}</a>'
        return m.group(0)
    out = re.sub(r"\[([^\]\n]{1,80})\]\(([^)\n]{1,200})\)", _link, out)
    return out


def _md_render(body: str, sec_titles: list[str] | None = None) -> str:
    """轻量 markdown 结构渲染 (服务端零 JS, 全输入先 escape 再套样式).

    支持 ##/### 分节头 (sec_titles 提供时挂 id=sec-N 供目录锚) · -/* 列表 ·
    > 引用块 · | 表格 | · ``` 围栏代码块 · --- 分隔线; 行内走 _md_inline.
    """
    sec_idx = {t: i for i, t in enumerate(sec_titles or [])}
    parts: list[str] = []
    seen: set[int] = set()
    in_code = False
    list_open = False
    table_buf: list[str] = []

    def _close_list() -> None:
        nonlocal list_open
        if list_open:
            parts.append("</ul>")
            list_open = False

    def _flush_table() -> None:
        nonlocal table_buf
        if not table_buf:
            return
        rows = [r for r in table_buf if not re.match(r"^\s*\|?[\s:|-]+\|?\s*$", r)]
        parsed = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows]
        if parsed:
            head, rest = parsed[0], parsed[1:]
            def _cell(c: str) -> str:
                e = c.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                return _md_inline(e)
            h = "".join(f"<th>{_cell(c)}</th>" for c in head)
            b = "".join("<tr>" + "".join(f"<td>{_cell(c)}</td>" for c in r) + "</tr>" for r in rest)
            parts.append(f'<table class="paper-table" style="margin:10px 0"><thead><tr>{h}</tr></thead><tbody>{b}</tbody></table>')
        table_buf = []

    for ln in body.splitlines():
        raw = ln.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        if ln.startswith("```"):
            _close_list(); _flush_table()
            parts.append("</pre>" if in_code else '<pre class="code">')
            in_code = not in_code
            continue
        if in_code:
            parts.append(raw + "\n")
            continue
        m = re.match(r"^(#{2,3})\s+(.{1,80})", ln)
        if m:
            _close_list(); _flush_table()
            t = m.group(2).strip()
            i = sec_idx.get(t, -1)
            hid = f' id="sec-{i}"' if i >= 0 and i not in seen else ""
            if i >= 0:
                seen.add(i)
            lvl = "15px" if m.group(1) == "##" else "13.5px"
            parts.append(f'<div{hid} style="font-family:var(--serif);font-weight:700;font-size:{lvl};'
                         f'margin:18px 0 6px;color:var(--ink);border-bottom:1px solid var(--edge);'
                         f'padding-bottom:4px">{_md_inline(raw[m.start(2):m.end(2)])}</div>')
            continue
        if re.match(r"^\s*(-{3,}|\*{3,})\s*$", ln):
            _close_list(); _flush_table()
            parts.append('<hr style="border:none;border-top:1px dashed var(--edge);margin:14px 0">')
            continue
        if re.match(r"^\s*[-*]\s+", ln):
            _flush_table()
            if not list_open:
                parts.append('<ul style="margin:6px 0 6px 18px;padding:0">')
                list_open = True
            parts.append(f'<li style="margin:3px 0">{_md_inline(re.sub(r"^\s*[-*]\s+", "", ln))}</li>')
            continue
        if re.match(r"^\s*>\s?", ln):
            _close_list(); _flush_table()
            parts.append(f'<blockquote style="margin:8px 0;padding:6px 12px;border-left:3px solid var(--amber);'
                         f'background:var(--well);font-size:12.5px;color:var(--ink2)">'
                         f'{_md_inline(re.sub(r"^\s*>\s?", "", ln))}</blockquote>')
            continue
        if ln.lstrip().startswith("|") and ln.count("|") >= 2:
            _close_list()
            table_buf.append(ln)
            continue
        _close_list(); _flush_table()
        if ln.strip():
            parts.append(f'<p style="margin:7px 0">{_md_inline(raw)}</p>')
        else:
            parts.append('<div style="height:8px"></div>')
    _close_list(); _flush_table()
    if in_code:
        parts.append("</pre>")
    return "".join(parts)


def _render_docs(ctx) -> Iterator[str]:  # type: ignore[no-untyped-def]
    """文档索引页 — kind 筛选 / 标题关键词 / 分页, 零 JS (对齐 /entities 模式)."""
    kinds = ctx.get("kinds", [])
    rows = ctx.get("rows", [])
    total = int(ctx.get("total", 0) or 0)
    page = int(ctx.get("page", 1) or 1)
    per = int(ctx.get("per", 60) or 60)
    cur_kind = str(ctx.get("kind", "") or "")
    q = str(ctx.get("q", "") or "")
    pages = max(1, (total + per - 1) // per)
    yield "<h1>📚 文档索引</h1>"
    yield f'<p class="count-note">库内共 <b>{total}</b> 篇文档 · 按更新时间倒序</p>'
    if kinds:
        yield '<div style="display:flex;flex-wrap:wrap;gap:6px;margin:10px 0">'
        on = "on" if not cur_kind else ""
        kq = ("&q=" + quote(q)) if q else ""
        yield f'<a class="fchip {on}" href="/doc?{kq[1:] if kq else ""}">全部</a>'
        for k in kinds:
            on = "on" if k["kind"] == cur_kind else ""
            yield (f'<a class="fchip {on}" href="/doc?kind={quote(k["kind"])}{kq}">'
                   f'{escape(k["kind"])}<span class="n">{k["count"]}</span></a>')
        yield "</div>"
    yield '<form method="get" action="/doc" style="display:flex;gap:8px;align-items:center">'
    if cur_kind:
        yield f'<input type="hidden" name="kind" value="{escape(cur_kind)}">'
    yield (f'<input name="q" value="{escape(q)}" placeholder="按标题搜索文档…" '
           'style="flex:1;min-width:160px;padding:7px 10px;border:1px solid var(--rule,#d8d2c6);'
           'border-radius:3px;background:var(--card);font-size:13px">')
    yield '<button type="submit" class="search-btn"><span>筛 选</span></button>'
    yield "</form>"
    if not rows:
        yield ('<div class="state-card"><span class="state-stamp" aria-hidden="true">空</span>'
               '<h3 class="state-title">没有匹配的文档</h3>'
               '<p class="state-body">换个关键词，或点「全部」回到完整列表；'
               '新文档由索引器入库后自动出现。</p></div>')
        return
    yield '<div class="entity-grid">'
    for r in rows:
        did = str(r.get("doc_id", ""))
        title = str(r.get("title", "") or did[:12])
        kind = str(r.get("kind", "") or "—")
        zone = str(r.get("zone", "") or "—")
        ts = str(r.get("updated_at", "") or "")
        # 紧凑 14 位 (20261215114031) → 可读; 其他形态截断保底
        shown = (f"{ts[:4]}-{ts[4:6]}-{ts[6:8]} {ts[8:10]}:{ts[10:12]}" if len(ts) == 14
                 and ts.isdigit() else ts[:16])
        bg = _KIND_BG.get(kind, "var(--ink2)")
        zbg = _zone_bg(zone)
        yield (
            f'<a class="entity-card" href="/doc/{quote(did, safe="")}" '
            'style="display:block;text-decoration:none;color:inherit;padding:10px 12px;'
            f'border:1px solid var(--rule,#e2dccf);border-left:3px solid {bg};'
            'border-radius:3px;background:var(--card);margin-bottom:8px">'
            f'<div style="display:flex;justify-content:space-between;gap:8px;align-items:baseline">'
            f'<b style="font-size:13px">{escape(title[:44])}</b>'
            f'<span style="font-size:10.5px;color:{bg};white-space:nowrap">{escape(kind)}</span></div>'
            f'<div style="font-size:10.5px;color:var(--ink-soft,#9a9184);margin-top:4px">'
            f'<span style="color:{zbg}">{escape(zone)}</span> · {escape(shown)}</div></a>'
        )
    yield "</div>"
    # 分页 (保留筛选参数)
    if pages > 1:
        base = "/doc?kind=" + quote(cur_kind) + (("&q=" + quote(q)) if q else "")
        yield '<div style="display:flex;gap:10px;justify-content:center;margin:16px 0;font-size:12px">'
        if page > 1:
            yield f'<a href="{base}&page={page - 1}">← 上一页</a>'
        yield f'<span class="count-note">第 {page} / {pages} 页 · 每页 {per}</span>'
        if page < pages:
            yield f'<a href="{base}&page={page + 1}">下一页 →</a>'
        hh = ""
        if cur_kind:
            hh += f'<input type="hidden" name="kind" value="{escape(cur_kind)}">'
        if q:
            hh += f'<input type="hidden" name="q" value="{escape(q)}">'
        yield _jump_form("/doc", hh)
        yield "</div>"


def _get_entity_label(entity_id: str) -> str:
    if entity_id in _entity_label_cache:
        return _entity_label_cache[entity_id]  # type: ignore[no-any-return]
    return ""


@app.get("/", response_class=HTMLResponse, response_model=None)
async def search_page(q: str = "", zone: str = "", limit: int = 20) -> Any:
    """Search page (web UI) — 2026-12-14 UI 产品化: 接真搜索 (原空壳)."""
    if len(q) > 200:
        # 超长查询: 直接 422 拒绝, 不进三臂检索 (防尾延迟放大)
        ctx = {"q": q, "zone": zone, "results": [], "count": 0, "zones": [],
               "total": 0, "popular": [], "related": [], "zone_dist": {},
               "error": "", "too_long": True, "zone_unknown": False}
        return HTMLResponse(render("search", **ctx), status_code=422)
    results: list[dict[str, Any]] = []
    count: int = 0
    zones: list[str] = []
    error: str = ""
    conn = None
    try:
        from kos.hybrid_search import HybridSearchEngine

        engine = HybridSearchEngine()
        out = engine.search(q, mode="hybrid", limit=limit) if q else {}
        engine.close()
        results = out.get("results", [])
        if zone:
            results = [r for r in results if r.get("zone") == zone]
        count = len(results)
    except Exception as e:  # noqa: BLE001
        # 错误态: 不伪造结果卡, 交由模板渲染纸感错误卡 (不裸 traceback)
        error = f"{type(e).__name__}: {str(e)[:200]}"
        results, count = [], 0
    try:
        conn = _db_conn()
        zones = [r[0] for r in conn.execute("SELECT DISTINCT zone FROM documents ORDER BY zone").fetchall()]
    except Exception:
        zones = []
    finally:
        if conn is not None:
            conn.close()
    zone_unknown = bool(zone and zones and zone not in zones)
    total, popular, related, zone_dist = 0, [], [], {}
    zone_total: list[tuple[str, int]] = []
    ent_tags: dict[str, list[tuple[str, str]]] = {}
    max_score = 0.0
    conn = None
    try:
        conn = _db_conn()
        total = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        try:
            zone_total = [(str(r[0]), int(r[1])) for r in conn.execute(
                "SELECT zone, COUNT(*) FROM documents WHERE zone IS NOT NULL AND zone != '' GROUP BY zone ORDER BY 2 DESC, 1").fetchall()]
        except Exception:
            zone_total = []
        try:
            from kos.memory_tier import MemoryTier
            popular = MemoryTier().get_popular(limit=10)
        except Exception:
            popular = []
        popular = [it for it in popular if not _is_junk_query(str(it.get("query", "")))]
        if q:
            try:
                from kos.search_features import SearchFeatures
                sug = SearchFeatures().suggest(q, limit=10)
                related = [x.get("text", str(x)) if isinstance(x, dict) else str(x) for x in (sug or [])][:10]
            except Exception:
                related = []
            zone_dist = {r["zone"]: r["c"] for r in conn.execute(
                "SELECT zone, COUNT(*) c FROM documents WHERE doc_id IN (SELECT doc_id FROM documents_fts WHERE documents_fts MATCH ?) GROUP BY zone ORDER BY c DESC LIMIT 8",
                (q,),
            ).fetchall()} if all(c.isalnum() or "\u4e00" <= c <= "\u9fff" for c in q) else {}
    except Exception:
        pass
    finally:
        if conn is not None:
            conn.close()
    # 实体标签: 搜索结果卡 ↔ 实体桥 (一次 IN 查询, 每卡最多 3 个)
    if results:
        conn = None
        try:
            conn = _db_conn()
            doc_ids = [str(r.get("doc_id", "")) for r in results if r.get("doc_id")]
            if doc_ids:
                ph = ",".join("?" * len(doc_ids))
                for eid, lbl, did in conn.execute(
                    "SELECT ed.entity_id, e.label, ed.doc_id FROM kos_entity_docs ed "
                    f"JOIN kos_entities e ON e.entity_id = ed.entity_id WHERE ed.doc_id IN ({ph}) "
                    "ORDER BY ed.relevance DESC, e.label", doc_ids):
                    ent_tags.setdefault(str(did), []).append((str(eid), str(lbl)))
        except Exception:
            ent_tags = {}
        finally:
            if conn is not None:
                conn.close()
    try:
        max_score = max((float(r.get("_rrf_score") or 0) or 0) for r in results) if results else 0.0
    except (TypeError, ValueError):
        max_score = 0.0
    ctx = {"q": q, "zone": zone, "results": results, "count": count, "zones": zones,
           "total": total, "popular": popular, "related": related, "zone_dist": zone_dist,
           "error": error, "zone_unknown": zone_unknown, "zone_total": zone_total,
           "ent_tags": ent_tags, "max_score": max_score}
    return render("search", **ctx)


def _db_conn() -> sqlite3.Connection:
    """Web UI 用的只读连接 (KOS_HOME 解析与 config 下沉判例一致)."""
    import os as _os
    from pathlib import Path as _P

    home = _P(_os.environ.get("KOS_HOME", str(_P.home() / ".kos")))
    # 判例 (12-14): mode=ro 的 URI 在 WAL 库上于 launchd 服务进程里静默查空
    # (手跑同 SQL 63 行) — 普通连接读写皆可 (本机自有库), 保持 Row 工厂.
    conn = sqlite3.connect(str(home / "kos-index.sqlite"), timeout=15)  # INC-20261215b
    conn.execute("PRAGMA busy_timeout=15000")
    conn.row_factory = sqlite3.Row
    return conn


@app.get("/graph", response_class=HTMLResponse, response_model=None)
async def graph_page(q: str = "", type: str = "", zone: str = "", limit: int = 120,
                     ssot: int = 0) -> Any:
    """图谱页 v2 — 类型/zone 双维筛选 + 谓词着色 + hover 高亮 (12-14 可视化缺口修复).

    ssot=1: SSOT 真实关系视图 — 实体限定为 global-relations.md 关系引用的两端,
    关系只画 source='global-relations.md' (works_at/manages 等高置信谓词不被
    related_to 共现巨网淹没, INC-20261215g)."""
    conn = None
    entities: list[dict[str, Any]] = []
    relations: list[dict[str, Any]] = []
    type_counts: list[tuple[str, int]] = []
    zone_counts: list[tuple[str, int]] = []
    total_matched = 0
    try:
        conn = _db_conn()
        # 筛选排计数 (全局分布, 不受当前筛选影响)
        type_counts = [(str(r[0]), int(r[1])) for r in conn.execute(
            "SELECT entity_type, COUNT(*) FROM kos_entities GROUP BY entity_type ORDER BY 2 DESC, 1").fetchall()]
        zone_counts = [(str(r[0]), int(r[1])) for r in conn.execute(
            "SELECT zone, COUNT(*) FROM kos_entities WHERE zone IS NOT NULL AND zone != '' GROUP BY zone ORDER BY 2 DESC, 1").fetchall()]
        sql = """SELECT e.entity_id, e.label, e.entity_type, e.description, e.zone AS primary_zone,
                        (SELECT COUNT(*) FROM kos_relations r WHERE r.source_id=e.entity_id OR r.target_id=e.entity_id) rel_total
                 FROM kos_entities e"""
        conds: list[str] = []
        params: list[Any] = []
        if q:
            conds.append("(e.label LIKE ? OR e.description LIKE ?)")
            params += [f"%{q}%", f"%{q}%"]
        if type:
            conds.append("e.entity_type = ?")
            params.append(type)
        if zone:
            conds.append("e.zone = ?")
            params.append(zone)
        if ssot:
            conds.append(
                "e.entity_id IN (SELECT source_id FROM kos_relations WHERE source='global-relations.md' "
                "UNION SELECT target_id FROM kos_relations WHERE source='global-relations.md')")
        if conds:
            sql += " WHERE " + " AND ".join(conds)
            total_matched = int(conn.execute(
                "SELECT COUNT(*) FROM kos_entities e WHERE " + " AND ".join(conds), params).fetchone()[0])
        else:
            total_matched = int(conn.execute("SELECT COUNT(*) FROM kos_entities").fetchone()[0])
        sql += " ORDER BY rel_total DESC, e.label LIMIT ?"
        params.append(max(20, min(limit, 300)))
        entities = [dict(r) for r in conn.execute(sql, params).fetchall()]
        relations = []
        pred_global_ssot: list[tuple[str, int]] = []
        pred_global_auto: list[tuple[str, int]] = []
        if entities:
            ids = [e["entity_id"] for e in entities]
            ph = ",".join("?" * len(ids))
            rel_sql = ("SELECT source_id, target_id, COALESCE(NULLIF(predicate,''), relation_type, 'rel') AS predicate "
                       f"FROM kos_relations WHERE source_id IN ({ph}) AND target_id IN ({ph})")
            if ssot:
                rel_sql += " AND source='global-relations.md'"
            relations = [dict(r) for r in conn.execute(rel_sql, ids + ids).fetchall()]
            # 谓词全景 (全局口径, 不受画布筛选影响): SSOT 确认级 vs 共现派生
            pred_global_ssot = [(str(r[0]), int(r[1])) for r in conn.execute(
                "SELECT relation_type, COUNT(*) FROM kos_relations "
                "WHERE source='global-relations.md' GROUP BY relation_type ORDER BY 2 DESC, 1").fetchall()]
            pred_global_auto = [(str(r[0]), int(r[1])) for r in conn.execute(
                "SELECT relation_type, COUNT(*) FROM kos_relations "
                "WHERE source!='global-relations.md' GROUP BY relation_type ORDER BY 2 DESC, 1 LIMIT 6").fetchall()]
        # 类型层级 (元模型注册表): meta 色是维度色 (表分组), 非状态色
        try:
            type_meta = [
                {"type": str(r[0]), "parent": str(r[1] or ""), "display": str(r[2] or r[0]),
                 "color": str(r[3] or "var(--ink3)"), "count": int(r[4] or 0)}
                for r in conn.execute(
                    "SELECT m.type, m.parent, m.display_name, m.color, "
                    "(SELECT COUNT(*) FROM kos_entities e WHERE e.entity_type = m.type) "
                    "FROM kos_entity_type_meta m").fetchall()]
        except Exception:
            type_meta = []  # 元模型未初始化 → 降级不渲染
    except Exception:
        entities, relations, type_counts, zone_counts, total_matched = [], [], [], [], 0
        type_meta = []
    finally:
        if conn is not None:
            conn.close()
    # SVG 同心环: 类型分环, 关系按谓词着色, hover 放大节点/亮线 (服务端算坐标, 零 JS)
    import math
    TYPE_RING = {"Person": 1, "Organization": 1, "Project": 2, "Concept": 2, "Event": 3, "Document": 3}
    ZONE_COLOR = {"personal": "var(--seal)", "family": "var(--moss)", "default": "var(--indigo)",
                  "genesis-engineering-candidate": "var(--zone-gec)",
                  "bos_registry": "var(--plum)", "mof-ssot": "var(--teal)"}
    _ZONE_FALLBACK = ["var(--plum)", "var(--teal)", "var(--ink2)"]
    _PRED_PALETTE = ["var(--indigo)", "var(--seal)", "var(--moss)", "var(--amber)",
                     "var(--plum)", "var(--teal)", "var(--zone-gec)", "var(--ink2)"]
    # 谓词色: 画布内使用次数 top8 分维度色, 其余归 --ink3
    pred_counts: dict[str, int] = {}
    for rel in relations:
        p = str(rel.get("predicate", "rel"))
        pred_counts[p] = pred_counts.get(p, 0) + 1
    top_preds = sorted(pred_counts, key=lambda p: (-pred_counts[p], p))[:8]
    pred_color: dict[str, str] = {p: _PRED_PALETTE[i] for i, p in enumerate(top_preds)}
    pred_legend = [(p, pred_counts[p], pred_color.get(p, "var(--ink3)"))
                   for p in sorted(pred_counts, key=lambda p: (-pred_counts[p], p))]
    # 未知 zone 补位色 (维度色轮换, 不与状态色混用)
    for i, z in enumerate(sorted({z for z, _ in zone_counts} - set(ZONE_COLOR))):
        ZONE_COLOR[z] = _ZONE_FALLBACK[i % len(_ZONE_FALLBACK)]
    by_id: dict[str, tuple[float, float, str]] = {}
    ring_counts: dict[int, int] = {}
    for e in entities:
        ring = TYPE_RING.get(e.get("entity_type", "Other"), 3)
        ring_counts[ring] = ring_counts.get(ring, 0) + 1
        e["_ring"] = ring
    ring_idx: dict[int, int] = {}
    cx = cy = 300.0
    for e in entities:
        ring = e["_ring"]
        radius = 90 + ring * 78
        idx = ring_idx.get(ring, 0)
        ring_idx[ring] = idx + 1
        n = ring_counts[ring]
        ang = 2 * math.pi * idx / max(n, 1) - math.pi / 2
        x, y_ = cx + radius * math.cos(ang), cy + radius * math.sin(ang)
        by_id[e["entity_id"]] = (x, y_, e.get("label", e["entity_id"]))
        e["_x"], e["_y"] = round(x, 1), round(y_, 1)
    svg: list[str] = ['<svg viewBox="0 0 600 600" style="width:100%;max-width:640px;background:var(--card);border:1px solid var(--edge);border-radius:4px" role="img" aria-label="知识图谱">']
    for r_ in (1, 2, 3):
        svg.append(f'<circle cx="300" cy="300" r="{90 + r_ * 78}" fill="none" stroke="var(--edge)" stroke-dasharray="2 4"/>')
    for rel in relations:
        a = by_id.get(rel.get("source_id", ""))
        b = by_id.get(rel.get("target_id", ""))
        if a and b:
            p = str(rel.get("predicate", "rel"))
            col = pred_color.get(p, "var(--ink3)")
            seg = f'x1="{a[0]:.0f}" y1="{a[1]:.0f}" x2="{b[0]:.0f}" y2="{b[1]:.0f}"'
            # 双线: 透明粗线捕获 hover, 兄弟选择器点亮可见线 (零 JS)
            svg.append(f'<line class="grel-hit" {seg}/><line class="grel" {seg} stroke="{col}"/>')
    for e in entities:
        col = ZONE_COLOR.get(e.get("primary_zone", "default"), "var(--indigo)")
        lbl = str(e.get("label", ""))[:10].replace("<", "&lt;").replace("&", "&amp;")
        href = quote(str(e["entity_id"]), safe="")
        nr = 4 + min(int(e.get("rel_total", 0) or 0), 6)
        svg.append(f'<a class="gnode" href="/entity/{href}">'
                   f'<circle cx="{e["_x"]}" cy="{e["_y"]}" r="{nr}" fill="{col}" fill-opacity=".85">'
                   f'<title>{escape(str(e.get("label", "")))}</title></circle>'
                   f'<text x="{e["_x"] + 7}" y="{e["_y"] + 3}" font-size="10.5">{lbl}</text></a>')
    svg.append("</svg>")
    ctx = {"entities": entities, "q": q, "svg": "".join(svg), "type": type, "zone": zone,
           "limit": max(20, min(limit, 300)), "ssot": int(ssot), "type_counts": type_counts, "zone_counts": zone_counts,
           "pred_global_ssot": pred_global_ssot, "pred_global_auto": pred_global_auto,
           "total_matched": total_matched, "pred_legend": pred_legend,
           "type_meta": type_meta}
    return render("graph", **ctx)


@app.get("/patrol", response_class=HTMLResponse, response_model=None)
async def patrol_page() -> Any:
    """巡检页 — cycle 三任务 + 计量 (12-14 UI 产品化)."""
    subs = cons = fres = {"error": "unavailable"}
    usage: list[dict[str, Any]] = []
    try:
        from kos.maintenance.cycle_tasks import run_subscriptions
        subs = run_subscriptions()
    except Exception as e:  # noqa: BLE001
        subs = {"error": f"{type(e).__name__}"}
    try:
        from kos.maintenance.cycle_tasks import run_consensus
        cons = run_consensus()
    except Exception as e:  # noqa: BLE001
        cons = {"error": f"{type(e).__name__}"}
    try:
        from kos.maintenance.cycle_tasks import run_freshness
        fres = run_freshness()
    except Exception as e:  # noqa: BLE001
        fres = {"error": f"{type(e).__name__}"}
    conn = None
    usage: list[dict] = []
    daily: list[dict] = []
    try:
        import os as _os
        from pathlib import Path as _P
        udb = _P(_os.environ.get("KOS_HOME", str(_P.home() / ".kos"))) / "accounting" / "usage.db"
        if udb.exists():
            import sqlite3 as _sq
            uconn = _sq.connect(f"file:{udb}?mode=ro", uri=True)
            uconn.row_factory = _sq.Row
            usage = [dict(r) for r in uconn.execute(
                "SELECT service, COUNT(*) calls, MAX(timestamp) last FROM resource_usage WHERE caller='kos.web' GROUP BY service ORDER BY calls DESC").fetchall()]
            # 7 日趋势（patrol sparkline 数据源；INC-20261215d 计量路径统一后才有真实数据）
            daily = [dict(r) for r in uconn.execute(
                "SELECT substr(timestamp,1,10) d, COUNT(*) calls FROM resource_usage "
                "WHERE caller='kos.web' AND substr(timestamp,1,10) >= date('now','-6 day') "
                "GROUP BY d ORDER BY d").fetchall()]
            uconn.close()
    except Exception:
        usage = []
    # T01 观测窗摘要 — 探针心跳 (com.genesis.kos-probe, 5min 一跳) 最近 24h
    hb: dict[str, Any] = {}
    try:
        import json as _json
        import os as _os_hb
        from pathlib import Path as _P_hb

        _hbd = _P_hb(_os_hb.environ.get("KOS_HOME", str(_P_hb.home() / ".kos"))) / "heartbeat"
        _rows: list[dict] = []
        for _f in sorted(_hbd.glob("heartbeat-*.jsonl"))[-2:]:
            for _line in _f.read_text(encoding="utf-8", errors="ignore").splitlines()[-400:]:
                try:
                    _rows.append(_json.loads(_line))
                except Exception:
                    continue
        if _rows:
            _rows = _rows[-288:]  # 24h @ 5min
            _n = len(_rows)
            _ok = sum(1 for r in _rows if r.get("main_ok"))
            _ms = sorted(int(r.get("round_ms") or 0) for r in _rows if r.get("round_ms"))
            # 24h 趋势 sparkline（零 JS SVG）：耗时折线（时序原序）+ 主面状态色带
            _ms_seq = [int(r.get("round_ms") or 0) for r in _rows]
            _ok_seq = [bool(r.get("main_ok")) for r in _rows]
            hb = {
                "rounds": _n,
                "ok_rate": round(_ok / _n * 100, 1),
                "avg_ms": round(sum(_ms) / len(_ms)) if _ms else 0,
                "p95_ms": _ms[max(0, int(len(_ms) * 0.95) - 1)] if _ms else 0,
                "last_ts": str(_rows[-1].get("ts") or "")[11:16],
                "p11": str(_rows[-1].get("p11_status") or "—"),
                "mirror": str(_rows[-1].get("mirror") or ""),
                "spark_ms": _spark_path(_ms_seq, 260, 30),
                "spark_band": _spark_band(_ok_seq, 260, 8),
                # 库规模 24h 趋势 (P11 顺手计数; 旧心跳行无此字段自动缺省)
                "docs_now": _rows[-1].get("docs_n"),
                "ents_now": _rows[-1].get("ent_n"),
                "rels_now": _rows[-1].get("rel_n"),
                "spark_docs": _spark_path(
                    [r["docs_n"] for r in _rows if r.get("docs_n") is not None], 150, 26),
                "spark_ents": _spark_path(
                    [r["ent_n"] for r in _rows if r.get("ent_n") is not None], 150, 26),
                "spark_rels": _spark_path(
                    [r["rel_n"] for r in _rows if r.get("rel_n") is not None], 150, 26),
                # 告警史 (state 文件 alerted dict, epoch 转可读) + 24h FAIL 轮明细
                "alerts": sorted(
                    ({"probe": k.split("|")[0], "detail": k.split("|", 1)[1] if "|" in k else "",
                      "at": __import__("datetime").datetime.fromtimestamp(v).strftime("%m-%d %H:%M")}
                     for k, v in (_json.loads((_hbd / "kos-probe-state.json").read_text())
                                  .get("alerted", {})).items()),
                    key=lambda a: a["at"], reverse=True)[:8],
                "fails": [{"ts": str(r.get("ts") or "")[5:16],
                           "detail": str(r.get("fail_detail") or "")[:160]}
                          for r in _rows if not r.get("main_ok")][-8:],
            }
    except Exception:
        hb = {}
    # 索引器滞后 — 与探针 P8 同口径 (日志 mtime; indexer 进程内 timestamp 会冻结)
    try:
        import os as _os_lag
        import time as _time_lag
        from pathlib import Path as _P_lag

        _log = _P_lag(_os_lag.environ.get("KOS_HOME", str(_P_lag.home() / ".kos"))) / "logs" / "indexer.out.log"
        hb["index_lag_s"] = int(max(0, _time_lag.time() - _log.stat().st_mtime))
    except Exception:
        hb["index_lag_s"] = None
    # QAS-v1 体系质量快照 (缺表 → 空卡不渲染; 与检索降权同源同表)
    quality: dict[str, Any] = {}
    try:
        from kos.config import get_artifact_path as _gap
        import sqlite3 as _sq
        _qc = _sq.connect(str(_gap("retrievalDatabase")))
        _qc.row_factory = _sq.Row
        _rows_q = _qc.execute(
            "SELECT system, score, grade, qf, docs, computed_at FROM kos_quality_system "
            "ORDER BY score DESC").fetchall()
        _qc.close()
        if _rows_q:
            quality = {
                "computed_at": str(_rows_q[0]["computed_at"]),
                "n": len(_rows_q),
                "grades": {g: sum(1 for r in _rows_q if r["grade"] == g)
                           for g in ("A", "B", "C", "D", "E")},
                "top": [{"system": r["system"], "score": round(r["score"], 1), "grade": r["grade"]}
                        for r in _rows_q[:3]],
                "worst": [{"system": r["system"], "score": round(r["score"], 1), "grade": r["grade"]}
                          for r in _rows_q[-3:]],
            }
    except Exception:
        quality = {}
    return render("patrol", subs=subs, cons=cons, fres=fres, usage=usage, daily=daily, hb=hb, quality=quality)


@app.get("/context", response_class=HTMLResponse, response_model=None)
async def context_page(q: str = "", budget: int = 2000) -> Any:
    """上下文工厂预览 — LLM 调试面 (12-14 UI 产品化)."""
    sections: list[dict[str, Any]] = []
    mode = ""
    if q:
        try:
            from kos.context_engine import ContextEngine
            out = ContextEngine().build_context(q, max_tokens=budget)
            sections = out.get("sections", [])
            mode = out.get("mode", "")
        except Exception as e:  # noqa: BLE001
            sections = [{"type": "error", "content": f"{type(e).__name__}: {e}", "tokens": 0}]
    return render("context", q=q, budget=budget, sections=sections, mode=mode)


@app.get("/about", response_class=HTMLResponse, response_model=None)
async def about_page() -> Any:
    """关于 — API 端点清单 + 健康摘要 (吃掉 /api/docs 死链与裸 JSON /health)."""
    api_rows = [
        ("/api/v1/search?q=&zone=&limit=", "三臂检索 (keyword|semantic|graph|hybrid)"),
        ("/api/v1/suggest?prefix=&limit=", "检索联想"),
        ("/api/v1/context?q=&budget=", "上下文工厂 (token 预算)"),
        ("/api/v1/clusters?q=", "结果聚类"),
        ("/api/v1/stats", "规模统计"),
        ("/api/v1/health", "健康探测 (浅模式)"),
        ("/api/v1/verify (POST)", "证据核验"),
    ]
    health: dict[str, Any] = {}
    try:
        from kos.monitoring import KosMonitor
        health = KosMonitor().index_health()
    except Exception:
        health = {}
    checks = health.get("checks", {})
    docs = checks.get("document_count", {}).get("count", "—")
    try:
        from kos.license import is_activated

        license_state = is_activated()
    except Exception:
        license_state = {"activated": False, "user_id": None, "plan": "Free"}
    return render("about", api_rows=api_rows, health=health, docs=docs, license_state=license_state)


@app.get("/onboarding", response_class=HTMLResponse, response_model=None)
async def onboarding_page() -> Any:
    """首运向导 — 5 分钟路径四步卡 (wizard-w4, 2026-12-17).

    完成态检测: 第 1 步 = documents 计数 > 0; 第 2 步 = LanceDB vectors 目录非空.
    """
    doc_count: int = 0
    vec_ready: bool = False
    conn = None
    try:
        conn = _db_conn()
        row = conn.execute("SELECT COUNT(*) FROM documents").fetchone()
        doc_count = int(row[0]) if row else 0
    except Exception as e:  # noqa: BLE001
        # 库不可达按空库降级 (向导首屏不挡路), 留 warning 不静默吞
        logger.warning("onboarding: documents 计数降级为空库: %s", e)
        doc_count = 0
    finally:
        if conn is not None:
            conn.close()
    # 向量库是 LanceDB 目录 (非 sqlite): 目录存在且非空即视为已建索引
    import os as _os
    _home = Path(_os.environ.get("KOS_HOME", str(Path.home() / ".kos")))
    _vec_dir = _home / "vectors"
    try:
        vec_ready = _vec_dir.is_dir() and any(_vec_dir.iterdir())
    except OSError as e:
        logger.warning("onboarding: vectors 目录探测降级为未建: %s", e)
        vec_ready = False
    return render("onboarding", doc_count=doc_count, vec_ready=vec_ready)


@app.get("/ontology", response_class=HTMLResponse, response_model=None)
async def ontology_page(q: str = "") -> Any:
    """301 → /graph."""
    from fastapi.responses import RedirectResponse
    return RedirectResponse("/graph" + (f"?q={quote(q)}" if q else ""), status_code=301)
    entities: list[dict[str, Any]] = []
    conn = None
    try:
        conn = _db_conn()
        sql = """SELECT e.entity_id, e.label, e.entity_type, e.description, e.zone AS primary_zone,
                        (SELECT COUNT(*) FROM kos_relations r WHERE r.source_id=e.entity_id OR r.target_id=e.entity_id) rel_total
                 FROM kos_entities e"""
        params: tuple = ()
        if q:
            sql += " WHERE e.label LIKE ? OR e.description LIKE ?"
            params = (f"%{q}%", f"%{q}%")
        sql += " ORDER BY rel_total DESC, e.label LIMIT 500"
        entities = [dict(r) for r in conn.execute(sql, params).fetchall()]
    except Exception:
        entities = []
    finally:
        if conn is not None:
            conn.close()
    return render("ontology", entities=entities, q=q)


@app.get("/entity/{entity_id}", response_class=HTMLResponse, response_model=None)
async def entity_page(entity_id: str) -> Any:
    """Entity detail v2 — 三区布局: 属性/关系(谓词分组双向)/关联文档 (12-14 结构化缺口)."""
    conn = None
    try:
        conn = _db_conn()
        row = conn.execute(
            "SELECT entity_id, label, entity_type, description, zone AS primary_zone, status, confidence, updated_at "
            "FROM kos_entities WHERE entity_id=?", (entity_id,)).fetchone()
        entity = dict(row) if row else {}
        outgoing = [dict(r) for r in conn.execute(
            "SELECT r.target_id, COALESCE(NULLIF(r.predicate,''), r.relation_type, 'rel') AS predicate, "
            "te.label AS other_label, te.entity_type AS other_type "
            "FROM kos_relations r LEFT JOIN kos_entities te ON te.entity_id = r.target_id "
            "WHERE r.source_id=? ORDER BY predicate, te.label", (entity_id,)).fetchall()]
        incoming = [dict(r) for r in conn.execute(
            "SELECT r.source_id, COALESCE(NULLIF(r.predicate,''), r.relation_type, 'rel') AS predicate, "
            "te.label AS other_label, te.entity_type AS other_type "
            "FROM kos_relations r LEFT JOIN kos_entities te ON te.entity_id = r.source_id "
            "WHERE r.target_id=? ORDER BY predicate, te.label", (entity_id,)).fetchall()]
        docs = [dict(r) for r in conn.execute(
            "SELECT d.doc_id, d.title, d.zone, d.updated_at, ed.relevance "
            "FROM kos_entity_docs ed JOIN documents d ON d.doc_id = ed.doc_id "
            "WHERE ed.entity_id=? ORDER BY ed.relevance DESC, d.updated_at DESC LIMIT 50",
            (entity_id,)).fetchall()]
    except Exception:
        entity, outgoing, incoming, docs = {}, [], [], []
    finally:
        if conn is not None:
            conn.close()
    if not entity:
        # 与 /doc 对齐: 不存在 → 404 (而非 200 空卡)
        return HTMLResponse("<h1>Entity not found</h1>", status_code=404)
    return render("entity", entity=entity, outgoing=outgoing, incoming=incoming,
                  docs=docs, doc_count=len(docs))


@app.get("/entities", response_class=HTMLResponse, response_model=None)
async def entities_page(type: str = "", q: str = "", page: int = 1, linked: str = "1") -> Any:
    """实体索引 — 2.7 万本体实体的浏览面 (类型筛选/关键词/分页/关联筛选).

    此前实体只能从搜索结果里的标签点进来, 27k 实体等于黑盒; 该页给一条随时可翻的入口.
    linked=1 (默认) 只显示有文档关联的实体 — 孤岛大头是抽取噪声 (纯 ASCII
    slug/超长路径/编号), 默认视图质量优先; linked=0 专看孤岛 (净化审查用).
    """
    types: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    total = 0
    page = max(1, int(page or 1))
    per = 60
    iso_stats: list[tuple[str, int]] = []
    conn = None
    try:
        conn = _db_conn()
        if linked == "0":
            iso_stats = [
                (str(k), int(n)) for k, n in conn.execute(
                    """SELECT CASE
                           WHEN length(e.label) >= 30 THEN 'overlong'
                           WHEN e.label GLOB '[A-Za-z0-9_-]*' AND e.label NOT GLOB '*[一-鿿]*' THEN 'ascii'
                           WHEN e.label GLOB '*[一-鿿]*' THEN 'cjk'
                           ELSE 'other' END AS cls, COUNT(*)
                       FROM kos_entities e
                       WHERE e.entity_type='Concept' AND NOT EXISTS (
                           SELECT 1 FROM kos_entity_docs ed WHERE ed.entity_id = e.entity_id)
                       GROUP BY 1 ORDER BY 2 DESC""").fetchall()]
        types = [
            {"type": str(t), "count": int(n)}
            for t, n in conn.execute(
                "SELECT entity_type, COUNT(*) FROM kos_entities GROUP BY entity_type "
                "ORDER BY 2 DESC, 1").fetchall()
        ]
        clauses: list[str] = []
        params: list[Any] = []
        if type:
            clauses.append("entity_type = ?")
            params.append(type)
        if q:
            clauses.append("label LIKE ?")
            params.append(f"%{q}%")
        if linked == "0":
            # 孤岛视图: 专看无文档关联实体 (净化审查入口)
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM kos_entity_docs ed WHERE ed.entity_id = kos_entities.entity_id)")
        else:
            # 默认: 只看有文档关联 — 孤岛大头是抽取噪声, 默认视图质量优先
            clauses.append(
                "EXISTS (SELECT 1 FROM kos_entity_docs ed WHERE ed.entity_id = kos_entities.entity_id)")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        total = int(
            conn.execute("SELECT COUNT(*) FROM kos_entities" + where, params).fetchone()[0]  # noqa: S608
        )
        order = "confidence DESC, label" if type else "entity_type <> 'Concept' DESC, confidence DESC, label"
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT entity_id, label, entity_type, description, confidence, zone FROM kos_entities"
                + where  # noqa: S608
                + f" ORDER BY {order} LIMIT ? OFFSET ?",
                params + [per, (page - 1) * per],
            ).fetchall()
        ]
    except Exception:
        types, rows, total = [], [], 0
    finally:
        if conn is not None:
            conn.close()
    return render("entities", types=types, rows=rows, total=total, page=page, per=per, type=type, q=q, linked=linked, iso_stats=iso_stats)


@app.get("/doc", response_class=HTMLResponse, response_model=None)
async def docs_page(kind: str = "", q: str = "", page: int = 1) -> Any:
    """文档索引 — 3 万文档的浏览面 (kind 筛选/标题关键词/分页).

    /doc/{doc_id} 详情页早已存在但无浏览入口; 该页给一条随时可翻的文档库入口
    (对齐 /entities 列表页模式, ORDER BY updated_at DESC 新鲜度优先).
    """
    kinds: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    total = 0
    page = max(1, int(page or 1))
    per = 60
    conn = None
    try:
        conn = _db_conn()
        kinds = [
            {"kind": str(k) or "—", "count": int(n)}
            for k, n in conn.execute(
                "SELECT kind, COUNT(*) FROM documents GROUP BY kind ORDER BY 2 DESC, 1").fetchall()
        ]
        clauses: list[str] = []
        params: list[Any] = []
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if q:
            clauses.append("title LIKE ?")
            params.append(f"%{q}%")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        total = int(conn.execute(
            "SELECT COUNT(*) FROM documents" + where, params).fetchone()[0])  # noqa: S608
        rows = [dict(r) for r in conn.execute(
            "SELECT doc_id, title, kind, zone, updated_at FROM documents" + where  # noqa: S608
            + " ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            params + [per, (page - 1) * per]).fetchall()]
    except Exception:
        kinds, rows, total = [], [], 0
    finally:
        if conn is not None:
            conn.close()
    return render("docs", kinds=kinds, rows=rows, total=total, page=page, per=per, kind=kind, q=q)


@app.get("/modeling", response_class=HTMLResponse, response_model=None)
async def modeling_page() -> Any:
    """建模页 — 本体结构浏览: 类型系统 / 谓词表 / 本体元信息 (12-14 建模与本体缺口)."""
    conn = None
    type_rows: list[dict[str, Any]] = []
    pred_rows: list[dict[str, Any]] = []
    meta_rows: list[tuple[str, str]] = []
    try:
        conn = _db_conn()
        # 类型系统: 每类实例数 + 置信度 top3 示例实体
        for t, n in conn.execute(
                "SELECT entity_type, COUNT(*) FROM kos_entities GROUP BY entity_type ORDER BY 2 DESC, 1").fetchall():
            examples = [(r[0], r[1]) for r in conn.execute(
                "SELECT label, entity_id FROM kos_entities WHERE entity_type=? "
                "ORDER BY confidence DESC, label LIMIT 3", (t,)).fetchall()]
            type_rows.append({"type": str(t), "count": int(n), "examples": examples})
        # 谓词表: 全量关系拉内存按谓词分组 (含示例对 label)
        label_by_id: dict[str, str] = {r[0]: r[1] for r in conn.execute(
            "SELECT entity_id, label FROM kos_entities").fetchall()}
        pred_map: dict[str, list[tuple[str, str]]] = {}
        for sid, tid, pred in conn.execute(
                "SELECT source_id, target_id, COALESCE(NULLIF(predicate,''), relation_type, 'rel') "
                "FROM kos_relations").fetchall():
            pred_map.setdefault(str(pred), []).append((str(sid), str(tid)))
        for p, pairs in pred_map.items():
            s, t = pairs[0]
            pred_rows.append({"pred": p, "count": len(pairs), "n_total": len(pred_map),
                              "ex_s": label_by_id.get(s, s), "ex_t": label_by_id.get(t, t)})
        pred_rows.sort(key=lambda x: (-x["count"], x["pred"]))
        # 本体元信息 (w1 增量回执等)
        try:
            meta_rows = [(str(r[0]), str(r[1] or "")) for r in conn.execute(
                "SELECT key, value FROM kos_ontology_meta ORDER BY key").fetchall()]
        except Exception:
            meta_rows = []
        # ── 元模型 (metamodel): 类型层级 / 谓词约束 / domain-range 违例 ──
        try:
            tm = [dict(r) for r in conn.execute(
                "SELECT m.type, m.parent, m.display_name, m.color, m.description, "
                "(SELECT COUNT(*) FROM kos_entities e WHERE e.entity_type = m.type) AS n "
                "FROM kos_entity_type_meta m ORDER BY n DESC, m.type").fetchall()]
            type_meta = {str(r["type"]): r for r in tm}
            for row in type_rows:
                m = type_meta.get(str(row["type"]))
                if m:
                    row["parent"] = str(m.get("parent") or "")
                    row["display_name"] = str(m.get("display_name") or "")
            pred_meta = {str(r[0]): dict(zip(
                ("predicate", "domain", "range_type", "confidence_floor", "description"), r))
                for r in conn.execute(
                    "SELECT predicate, domain, range_type, confidence_floor, description "
                    "FROM kos_predicate_meta").fetchall()}
            for row in pred_rows:
                pm = pred_meta.get(str(row["pred"]))
                if pm:
                    row["domain"] = str(pm.get("domain") or "")
                    row["range_type"] = str(pm.get("range_type") or "")
            # 违例: 约束谓词的 source/target 类型不符 (实时算, 只读)
            violations = [dict(r) for r in conn.execute("""
                SELECT r.relation_type AS pred,
                       se.entity_type AS src_type, te.entity_type AS tgt_type,
                       COUNT(*) AS n
                FROM kos_relations r
                JOIN kos_predicate_meta pm ON pm.predicate = r.relation_type
                 AND pm.domain != '' AND pm.range_type != ''
                JOIN kos_entities se ON se.entity_id = r.source_id
                 AND se.entity_type != pm.domain
                JOIN kos_entities te ON te.entity_id = r.target_id
                 AND te.entity_type != pm.range_type
                GROUP BY 1, 2, 3 ORDER BY 4 DESC LIMIT 12""").fetchall()]
            # 注册表漂移: 库内谓词/类型未登记进 kos_*_meta (drift 检查页面化)
            reg_p = {str(r[0]) for r in conn.execute(
                "SELECT predicate FROM kos_predicate_meta").fetchall()}
            drift_preds = [(str(r[0]), int(r[1])) for r in conn.execute(
                "SELECT relation_type, COUNT(*) FROM kos_relations "
                "GROUP BY relation_type ORDER BY 2 DESC").fetchall()
                if str(r[0]) not in reg_p][:5]
            reg_t = {str(r[0]) for r in conn.execute(
                "SELECT type FROM kos_entity_type_meta").fetchall()}
            drift_types = [(str(r[0]), int(r[1])) for r in conn.execute(
                "SELECT entity_type, COUNT(*) FROM kos_entities "
                "GROUP BY entity_type ORDER BY 2 DESC").fetchall()
                if str(r[0]) not in reg_t][:5]
        except Exception:
            violations = []
            drift_preds, drift_types = [], []
    except Exception:
        type_rows, pred_rows, meta_rows = [], [], []
    finally:
        if conn is not None:
            conn.close()
    return render("modeling", type_rows=type_rows, pred_rows=pred_rows, meta_rows=meta_rows,
                  violations=violations, drift_preds=drift_preds, drift_types=drift_types)


@app.get("/doc/{doc_id}", response_class=HTMLResponse, response_model=None)
async def doc_page(doc_id: str) -> Any:
    """Document detail — 2026-12-14 UI 产品化: 搜索结果可点开全文 (原错链 entity).

    2026-12-15 深化: 关联实体升级类型色标+confidence, 新增文档内实体关系三元组区
    (两端都在本文档实体集内的 kos_relations; IN 索引查询, 不做 self-join)."""
    conn = None
    body_lines: list[str] = []
    doc: dict[str, Any] = {}
    linked: list[dict[str, Any]] = []
    triples: list[dict[str, Any]] = []
    try:
        conn = _db_conn()
        row = conn.execute(
            "SELECT doc_id, title, zone, kind, canonical_path, updated_at, trust_level, body FROM documents WHERE doc_id=?",
            (doc_id,)).fetchone()
        if row:
            doc = dict(row)
            linked = [dict(r) for r in conn.execute(
                """SELECT e.entity_id, e.entity_type, e.label, e.confidence FROM kos_entity_docs ed
                   JOIN kos_entities e ON e.entity_id=ed.entity_id WHERE ed.doc_id=?
                   ORDER BY e.confidence DESC, e.label LIMIT 60""",
                (doc_id,)).fetchall()]
            if len(linked) > 1:
                # 文档内实体对之间的关系: 两端 IN 实体集（kos_relations 有
                # source_id/target_id 索引, 单文档实体 ≤10, 参数量安全）
                eids = [str(e["entity_id"]) for e in linked]
                ph = ",".join("?" * len(eids))
                triples = [dict(r) for r in conn.execute(
                    f"""SELECT r.source_id, r.relation_type, r.target_id, r.confidence
                        FROM kos_relations r
                        WHERE r.source_id IN ({ph}) AND r.target_id IN ({ph})
                        ORDER BY r.confidence DESC LIMIT 50""",
                    (*eids, *eids)).fetchall()]
    except Exception:
        doc = {}
    finally:
        if conn is not None:
            conn.close()
    if not doc:
        return HTMLResponse("<h1>Document not found</h1>", status_code=404)
    yield_title = doc.get("title", "")
    body = (doc.get("body") or "")[:8000]
    # 分节目录 (零 JS 锚点): 提取 ##/### 标题行, >=3 节才配目录; 标题行渲染
    # 为分节头 (id=sec-N 供锚点跳转), 其余行维持 pre-wrap 形态。
    _sec_re = re.compile(r"^(#{2,3})\s+(.{1,60})", re.M)
    sections = [(m.group(1), m.group(2).strip()) for m in _sec_re.finditer(body)]
    toc_html = ""
    if len(sections) >= 3:
        toc_items = "".join(
            f'<div style="margin:3px 0;font-size:12px"><a href="#sec-{i}">{escape(t[:40])}</a></div>'
            for i, (_, t) in enumerate(sections))
        toc_html = ('<div class="card" style="padding:10px 14px;margin-bottom:12px;'
                    'border-left:3px solid var(--indigo)">'
                    '<p class="count-note" style="margin:0 0 4px">📑 分节目录</p>'
                    + toc_items + "</div>")
    out = ['<div class="card" style="margin-bottom:16px">',
           f'<h1 style="margin:0 0 8px">{yield_title}</h1>',
           f'<div class="zone">{doc.get("zone","")} · {doc.get("kind","")} · {doc.get("trust_level","")} · {doc.get("updated_at","")}</div>',
           f'<div class="path">{doc.get("canonical_path","")}</div></div>']
    if linked:
        out.append("<h2>🔗 关联实体</h2><div>")
        for e in linked:
            etype = str(e.get("entity_type", "") or "")
            bg = _ENTITY_TYPE_BG.get(etype, "var(--ink2)")
            eid = quote(str(e["entity_id"]), safe="")
            out.append(
                '<div style="margin:4px 0">'
                f'<span style="font-family:var(--mono);font-size:10.5px;color:{bg}">{escape(etype)}</span> '
                f'<a href="/entity/{eid}" class="rel-link">{escape(str(e["label"]))}</a></div>')
        out.append("</div>")
    if triples:
        lbl = {str(e["entity_id"]): str(e["label"]) for e in linked}
        typ = {str(e["entity_id"]): str(e.get("entity_type") or "") for e in linked}
        out.append("<h2>🔀 实体关系</h2>")
        for t in triples:
            s, rel, tg = str(t["source_id"]), str(t["relation_type"]), str(t["target_id"])
            sbg = _ENTITY_TYPE_BG.get(typ.get(s, ""), "var(--ink2)")
            tbg = _ENTITY_TYPE_BG.get(typ.get(tg, ""), "var(--ink2)")
            out.append(
                '<div style="margin:4px 0;font-size:12.5px">'
                f'<span style="color:{sbg};font-family:var(--mono);font-size:10.5px">{escape(typ.get(s, ""))}</span> '
                f'<a href="/entity/{quote(s, safe="")}" class="rel-link">{escape(lbl.get(s, s))}</a>'
                f' <span style="color:var(--seal)">—{escape(rel)}→</span> '
                f'<span style="color:{tbg};font-family:var(--mono);font-size:10.5px">{escape(typ.get(tg, ""))}</span> '
                f'<a href="/entity/{quote(tg, safe="")}" class="rel-link">{escape(lbl.get(tg, tg))}</a></div>')
    out.append(toc_html)
    # 全结构 markdown 渲染 (列表/引用/表格/代码块/行内 粗体·码·链接, 零 JS)
    out.append('<div class="card" style="font-size:13px;line-height:1.7;color:var(--ink)">'
               + _md_render(body, [t for _, t in sections]) + "</div>")
    return HTMLResponse(render_raw("📄 " + yield_title, "".join(out)))


def _gfilter_url(q: str, typ: str, zn: str, lim: int, ssot: int = 0, **ov: Any) -> str:
    """graph 筛选链接: 保留其余维度, 单维切换 (URL 参数全 quote, 防 XSS 注入)."""
    parts: list[str] = []
    _q = str(ov.get("q", q))
    _t = str(ov.get("type", typ))
    _z = str(ov.get("zone", zn))
    _l = int(ov.get("limit", lim) or 120)
    _s = int(ov.get("ssot", ssot) or 0)
    if _q:
        parts.append("q=" + quote(_q))
    if _t:
        parts.append("type=" + quote(_t))
    if _z:
        parts.append("zone=" + quote(_z))
    if _s:
        parts.append("ssot=1")
    parts.append(f"limit={max(20, min(_l, 300))}")
    return "/graph?" + "&".join(parts)


def _render_graph(ctx) -> Iterator[str]:  # type: ignore[no-untyped-def]
    entities = ctx.get("entities", [])
    q = ctx.get("q", "")
    typ = str(ctx.get("type", "") or "")
    zone = str(ctx.get("zone", "") or "")
    limit = int(ctx.get("limit", 120) or 120)
    ssot = int(ctx.get("ssot", 0) or 0)
    type_counts = ctx.get("type_counts", [])
    zone_counts = ctx.get("zone_counts", [])
    total_matched = int(ctx.get("total_matched", 0) or 0)
    pred_legend = ctx.get("pred_legend", [])
    yield "<h1>🕸 知识图谱</h1>"
    yield ('<p class="count-note" style="margin:4px 0 12px">分节: '
           '<a href="#g-topo">拓扑图</a> · <a href="#g-preds">谓词全景</a> · '
           '<a href="#g-types">类型层级</a> · <a href="#g-ents">实体卡</a></p>')
    yield '<form method="get"><div class="row">'
    if typ:
        yield f'<input type="hidden" name="type" value="{escape(typ)}">'
    if zone:
        yield f'<input type="hidden" name="zone" value="{escape(zone)}">'
    if ssot:
        yield '<input type="hidden" name="ssot" value="1">'
    yield f'<input type="hidden" name="limit" value="{limit}">'
    yield f'<input name="q" value="{escape(q)}" placeholder="过滤实体…" autofocus>'
    yield '<button type="submit">过滤</button></div></form>'
    # 筛选排: 类型 / zone 双维 + SSOT 视图 + 容量档位 (链接即状态, 零 JS)
    if type_counts:
        yield '<div class="filter-rack"><div class="filter-row"><span class="flabel">类型</span>'
        on = "on" if not typ else ""
        yield f'<a class="fchip {on}" href="{_gfilter_url(q, typ, zone, limit, ssot, type="")}">全部</a>'
        for t, n in type_counts:
            on = "on" if t == typ else ""
            yield f'<a class="fchip {on}" href="{_gfilter_url(q, typ, zone, limit, ssot, type=t)}">{escape(t)}<span class="n">{n}</span></a>'
        yield "</div>"
        if zone_counts:
            yield '<div class="filter-row"><span class="flabel">域</span>'
            on = "on" if not zone else ""
            yield f'<a class="fchip {on}" href="{_gfilter_url(q, typ, zone, limit, ssot, zone="")}">全部</a>'
            for z, n in zone_counts:
                on = "on" if z == zone else ""
                yield f'<a class="fchip {on}" href="{_gfilter_url(q, typ, zone, limit, ssot, zone=z)}">{escape(z)}<span class="n">{n}</span></a>'
            yield "</div>"
        # SSOT 真实关系视图开关 (INC-20261215g): 只画 global-relations.md 高置信关系
        yield '<div class="filter-row"><span class="flabel">关系</span>'
        on = "on" if ssot else ""
        yield f'<a class="fchip" href="{_gfilter_url(q, typ, zone, limit, 0)}">全部</a>'
        yield f'<a class="fchip {on}" href="{_gfilter_url(q, typ, zone, limit, 1)}">SSOT 真实关系</a>'
        yield "</div>"
        yield '<div class="filter-row"><span class="flabel">容量</span>'
        for cap in (60, 120, 240):
            on = "on" if cap == limit else ""
            yield f'<a class="fchip {on}" href="{_gfilter_url(q, typ, zone, limit, ssot, limit=cap)}">{cap}</a>'
        yield f'<span class="count-note" style="margin-left:8px">匹配 {total_matched} 实体 · 画布 {len(entities)}</span></div></div>'
    else:
        yield f'<p class="count-note">{len(entities)} 实体 · 同心环 = 实体类型 · 点大小 = 关联度</p>'
    if not entities:
        if q or typ or zone:
            yield '<div class="state-card"><span class="state-stamp" aria-hidden="true">空</span>'
            yield '<h3 class="state-title">该筛选无命中实体</h3>'
            yield f'<p class="state-body">当前条件（{escape(typ or "全部类型")} × {escape(zone or "全部域")}{" × " + escape(q[:24]) if q else ""}）没有匹配，放开一维再试。</p></div>'
        else:
            # 图谱空态 (文案取自 docs/onboarding-content.md)
            yield '<div class="state-card"><span class="state-stamp" aria-hidden="true">空</span>'
            yield '<h3 class="state-title">这里还没有可检索的文档</h3>'
            yield '<p class="state-body">把要检索的目录配进 zone（<code class="cmd">kos init</code> 交互式向导），索引器 300 秒内会追上第一批文件。</p></div>'
        return
    if ctx.get("svg"):
        yield '<div class="graph-scroll" id="g-topo">' + ctx["svg"] + "</div>"
        yield '<p class="count-note">同心环 = 实体类型 · 点大小 = 关联度 · 线色 = 谓词 · 悬停放大节点 / 亮线 · 点击节点进实体页</p>'
    if pred_legend:
        yield '<div class="pred-legend">'
        for p, n, col in pred_legend:
            yield f'<span class="pl"><span class="dot" style="background:{col}"></span>{escape(str(p))} <span class="n">{n}</span></span>'
        yield "</div>"
    # 谓词全景 (全局口径): SSOT 确认级 vs 共现派生 (INC-20261215g)
    pg_ssot = ctx.get("pred_global_ssot", [])
    yield '<div id="g-preds"></div>' if (pg_ssot or ctx.get("pred_global_auto")) else ""
    pg_auto = ctx.get("pred_global_auto", [])
    if pg_ssot or pg_auto:
        # 谓词分布水平条形 (业内分布可视化标准形): 长度∝log 计数 — SSOT 与
        # 共现差两个数量级, 线性比例会让共现条全瘪, log 让小值仍可比
        import math as _m
        _rows_all = [(p, n, True) for p, n in pg_ssot[:10]] + \
                    [(p, n, False) for p, n in pg_auto[:6]]
        _maxlog = max((_m.log10(n) + 1 for _, n, _ in _rows_all if n > 0), default=1)
        yield '<div class="pred-legend" style="margin-top:2px;flex-direction:column;align-items:stretch;gap:3px">'
        for p, n, is_ssot in _rows_all:
            w = ((_m.log10(n) + 1) / _maxlog * 100) if n > 0 else 2
            bar_c = "var(--seal)" if is_ssot else "var(--ink3)"
            yield (f'<span style="display:flex;align-items:center;gap:8px;font-size:11.5px">'
                   f'<span style="width:118px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;'
                   f'font-family:var(--mono);color:var(--ink2)">{escape(p)}</span>'
                   f'<span style="flex:1;height:9px;border-radius:2px;background:var(--well,#efe9de);'
                   f'overflow:hidden"><span style="display:block;height:100%;width:{w:.0f}%;'
                   f'background:{bar_c};opacity:.75"></span></span>'
                   f'<span style="width:44px;text-align:right;font-variant-numeric:tabular-nums;'
                   f'color:{bar_c}">{n}</span></span>')
        yield (f'<span style="font-size:10.5px;color:var(--ink-soft,#8a8175)">'
               f'<span class="dot" style="background:var(--seal)"></span>SSOT 确认级 · '
               f'<span class="dot" style="background:var(--ink3)"></span>共现派生 · 条长∝log₁₀(计数)</span>')
        yield "</div>"
    # 类型层级卡 (元模型): 根类型 + 缩进子类, meta 色渲染
    tm = ctx.get("type_meta", [])
    if tm:
        import math as _m
        kids: dict[str, list[dict[str, Any]]] = {}
        for m in tm:
            if m["parent"]:
                kids.setdefault(m["parent"], []).append(m)
        roots = [m for m in tm if not m["parent"]]
        roots.sort(key=lambda m: (-m["count"], m["type"]))
        _maxlog_t = max((_m.log10(m["count"]) + 1 for m in tm if m["count"] > 0), default=1)
        yield '<div class="pred-legend" style="margin-top:2px;flex-direction:column;align-items:stretch;gap:3px">'
        yield '<div id="g-types"></div><span style="font-size:10.5px;color:var(--ink-soft,#8a8175)">🗂️ 类型层级（元模型注册表）· 条长∝log₁₀(计数)</span>' 
        for r in roots[:8]:
            def _trow(m: dict[str, Any], indent: bool = False) -> str:  # noqa: C901
                w = ((_m.log10(m["count"]) + 1) / _maxlog_t * 100) if m["count"] > 0 else 2
                pad = "padding-left:14px;" if indent else ""
                return (f'<span style="display:flex;align-items:center;gap:8px;font-size:11.5px;{pad}">'
                        f'<span style="width:118px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'
                        f'<span class="dot" style="background:{m["color"]}"></span>{escape(m["display"])}</span>'
                        f'<span style="flex:1;height:9px;border-radius:2px;background:var(--well,#efe9de);'
                        f'overflow:hidden"><span style="display:block;height:100%;width:{w:.0f}%;'
                        f'background:{m["color"]};opacity:{0.75 if indent else 0.9}"></span></span>'
                        f'<span style="width:44px;text-align:right;font-variant-numeric:tabular-nums;'
                        f'color:var(--ink2)">{m["count"]}</span></span>')
            yield _trow(r)
            for k in sorted(kids.get(r["type"], []), key=lambda m: (-m["count"], m["type"]))[:5]:
                yield _trow(k, indent=True)
        yield "</div>"
    type_order = ["Person", "Organization", "Project", "Concept", "Event", "Document"]
    icons = {"Person": "👤", "Organization": "🏢", "Project": "📋", "Concept": "💡", "Event": "📅", "Document": "📄"}
    grouped: dict[str, list[dict[str, Any]]] = {}
    for e in entities:
        grouped.setdefault(e.get("entity_type", "Other"), []).append(e)
    for t in type_order + [k for k in grouped if k not in type_order]:
        if t not in grouped:
            continue
        items = grouped[t]
        icon = icons.get(t, "•")
        rel_n = sum(1 for e in items if e.get("rel_total", 0) > 0)
        yield f'<details open><summary>{icon} {t} <span class="count-note">{len(items)} 实体 · {rel_n} 带关系</span></summary>'
        yield '<div class="entity-grid" id="g-ents">'
        for e in items:
            desc = escape((e.get("description") or "").replace("\n", " "))[:60]
            href = quote(str(e["entity_id"]), safe="")
            yield f'<a href="/entity/{href}" class="entity-card" style="text-decoration:none">'
            yield f'<div class="ename">{icon} {escape(str(e["label"]))}</div>'
            if desc and t != "Document":
                yield f'<div class="edesc">{desc}</div>'
            yield f'<div class="emeta">{escape(str(e.get("primary_zone", "")))} · {e.get("rel_total", 0)} 关系</div>'
            yield "</a>"
        yield "</div></details>"


def _render_patrol(ctx) -> Iterator[str]:  # type: ignore[no-untyped-def]
    subs, cons, fres = ctx.get("subs", {}), ctx.get("cons", {}), ctx.get("fres", {})
    usage = ctx.get("usage", [])
    yield "<h1>🧭 巡检报告</h1>"
    yield '<p class="count-note">周期任务每 30 分钟自动执行 · com.kos.cycle</p>'
    yield '<div class="layout"><div>'
    if all("error" in d for d in (subs, cons, fres)):
        # 巡检空态 (文案取自 docs/onboarding-content.md)
        yield '<div class="state-card"><span class="state-stamp" aria-hidden="true">空</span>'
        yield '<h3 class="state-title">刚写的文件还没进索引</h3>'
        yield '<p class="state-body">索引器每 300 秒增量一轮，等一会儿再搜，或 <code class="cmd">kos index --incremental</code> 立即手动触发；巡检周期任务每 30 分钟自动执行。</p></div>'
    yield '<div class="card"><h2>订阅巡检</h2>'
    yield f'<p>检查 <b>{subs.get("checked", "—")}</b> 条订阅 · 新匹配 <b>{subs.get("new_matches", subs.get("error", "—"))}</b></p></div>'
    yield '<div class="card"><h2>共识保鲜</h2>'
    yield (f'<p>过期共识 <b>{cons.get("expired", cons.get("error", "—"))}</b> 项待确认'
           f' · 库内活跃 <b>{cons.get("total", "—")}</b> 条</p></div>')
    yield '<div class="card"><h2>知识陈旧度</h2>'
    if "stale_pct" in fres:
        yield f'<p><span class="stat">{fres.get("stale_pct")}%</span> <span class="stat-label">陈旧 ({fres.get("stale_count")}/{fres.get("total")} 份 · 90 天窗)</span></p>'
        pct = int(float(fres.get("stale_pct", 0)))
        yield f'<div class="bar"><div class="bar-fill" style="width:{pct}%"></div></div>'
        # 分域陈旧度: 单一百分比只能说明"库老", 分域才知道该动哪里
        zones_f = [z for z in fres.get("by_zone", []) if z.get("total", 0) >= 10]
        if zones_f:
            # 水平双色堆叠条 (业内 stale/fresh 标准可视化): stale 段 amber 透明度
            # 随占比加深, fresh 段 moss — 一眼看出哪个域老了, 数字退居其后
            yield '<div style="margin-top:10px;display:flex;flex-direction:column;gap:6px">'
            for z in zones_f[:6]:
                zt = int(z.get("total", 0))
                zs = int(z.get("stale", 0))
                zp = float(z.get("pct", 0))
                fp = 100.0 - zp
                zc = "var(--amber)" if zp >= 60 else "var(--ink2,#6b6257)"
                yield (f'<div style="display:flex;align-items:center;gap:8px;font-size:11.5px">'
                       f'<span style="width:110px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;'
                       f'font-family:var(--mono);color:var(--ink2)">{escape(str(z.get("zone", "")))}</span>'
                       f'<span style="flex:1;height:10px;border-radius:2px;overflow:hidden;display:flex;'
                       f'background:var(--well,#efe9de)">'
                       f'<span style="width:{zp:.1f}%;background:var(--amber);opacity:{0.45 + zp / 200:.2f}"></span>'
                       f'<span style="width:{fp:.1f}%;background:var(--moss);opacity:.35"></span></span>'
                       f'<span style="width:86px;text-align:right;font-variant-numeric:tabular-nums;color:{zc}">'
                       f'{zp:.1f}% <span style="color:var(--ink-soft,#8a8175)">{zs}/{zt}</span></span></div>')
            yield "</div>"
    else:
        yield f'<p>{fres.get("error", "—")}</p>'
    yield "</div>"
    # T01 观测窗 (探针心跳 5min 一跳; 数据源 KOS_HOME/heartbeat/*.jsonl)
    hb = ctx.get("hb", {})
    yield '<div class="card"><h2>观测窗 · T01</h2>'
    if hb:
        _p11 = hb.get("p11", "—")
        _p11_color = "var(--moss)" if _p11 == "PASS" else ("var(--amber)" if _p11 == "WARN" else "var(--ink-soft,#8a8175)")
        yield '<p class="count-note" style="margin:0 0 6px">探针 5 分钟一跳 · 最近 24 小时</p>'
        yield '<div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px 14px;font-size:12px">'
        yield f'<div>心跳轮次 <b>{hb.get("rounds")}</b></div>'
        yield f'<div>主面成功率 <b>{hb.get("ok_rate")}%</b></div>'
        yield f'<div>平均轮耗时 <b>{hb.get("avg_ms")} ms</b></div>'
        yield f'<div>P95 轮耗时 <b>{hb.get("p95_ms")} ms</b></div>'
        yield f'<div>最近心跳 <b>{escape(hb.get("last_ts") or "—")}</b></div>'
        yield f'<div>镜像一致性 <b style="color:{_p11_color}">{escape(_p11)}</b></div>'
        yield "</div>"
        if hb.get("spark_ms"):
            yield (f'<div style="margin:8px 0 2px"><svg width="260" height="30" viewBox="0 0 260 30" '
                   f'role="img" aria-label="24 小时轮耗时趋势"><path d="{hb["spark_ms"]}" fill="none" '
                   f'stroke="var(--ink2)" stroke-width="1"/></svg>'
                   f'<svg width="260" height="8" viewBox="0 0 260 8" role="img" '
                   f'aria-label="24 小时主面状态色带">{hb["spark_band"]}</svg></div>')
        if hb.get("mirror"):
            yield f'<p class="count-note" style="margin:6px 0 0">{escape(hb["mirror"])}</p>'
        # 库规模 24h 趋势（P11 顺手计数; 纸感三联小卡）
        if hb.get("spark_docs"):
            def _trend_card(title: str, now: Any, path: str) -> str:
                return (f'<div style="flex:1;min-width:120px;padding:8px 10px;'
                        f'border:1px solid var(--line);border-radius:8px;background:var(--paper)">'
                        f'<div style="font-size:10.5px;color:var(--ink2)">{title} '
                        f'<b style="font-size:13px;color:var(--ink)">{now if now is not None else "—"}</b></div>'
                        f'<svg width="150" height="26" viewBox="0 0 150 26" role="img" '
                        f'aria-label="{title} 24小时趋势"><path d="{path}" fill="none" '
                        f'stroke="var(--moss)" stroke-width="1.2"/></svg></div>')
            yield ('<div style="display:flex;gap:8px;margin:10px 0 2px;flex-wrap:wrap">'
                   + _trend_card("文档", hb.get("docs_now"), hb["spark_docs"])
                   + _trend_card("实体", hb.get("ents_now"), hb["spark_ents"])
                   + _trend_card("关系", hb.get("rels_now"), hb["spark_rels"])
                   + '</div>')
    else:
        yield '<p class="count-note">暂无心跳（探针 com.genesis.kos-probe 每 5 分钟落一条）。</p>'
    lag = hb.get("index_lag_s")
    if lag is not None:
        lag_min = int(lag) // 60
        color = "var(--amber)" if lag > 900 else "var(--moss)"
        yield (f'<p class="count-note" style="margin:6px 0 0">索引器滞后 '
               f'<b style="color:{color}">{lag_min} 分钟</b>'
               f'（阈值 15 分钟 · 日志 mtime 口径）</p>')
    # QAS-v1 体系质量 (快照表投影; 缺表不渲染 — 与检索降权同源)
    _q = ctx.get("quality") or {}
    if _q:
        _g = _q.get("grades", {})
        _gsum = ' · '.join(f'{g}×{_g[g]}' for g in ("A", "B", "C", "D", "E") if _g.get(g))
        yield (f'<div style="margin-top:10px;border-top:1px dashed var(--edge);padding-top:8px">'
               f'<p class="count-note" style="margin:2px 0 4px">📊 体系质量（QAS-v1 · '
               f'{_q.get("n")} 体系 · {_gsum} · {_q.get("computed_at", "")[:8]}）</p>')
        for row in (_q.get("worst") or []):
            _c = "var(--moss)" if row["grade"] in ("A", "B") else (
                "var(--amber)" if row["grade"] == "C" else "var(--seal)")
            yield (f'<p style="font-size:11.5px;margin:2px 0">'
                   f'<b style="color:{_c}">{row["grade"]}</b> '
                   f'<span style="font-family:var(--mono)">{row["score"]:5.1f}</span> '
                   f'{escape(row["system"])}'
                   f'<span style="color:var(--ink3)"> · 最低三体系（检索降权待触发面）</span></p>')
        for row in (_q.get("top") or [])[:1]:
            yield (f'<p style="font-size:11.5px;margin:2px 0;color:var(--ink3)">'
                   f'最高 {row["grade"]} {row["score"]:5.1f} {escape(row["system"])}</p>')
        yield '</div>'
    # 告警史 + 24h FAIL 轮明细 (探针 3-FAIL 连击门记录)
    _alerts = hb.get("alerts") or []
    _fails = hb.get("fails") or []
    if _alerts or _fails:
        yield '<div style="margin-top:10px;border-top:1px dashed var(--edge);padding-top:8px">'
        yield '<p class="count-note" style="margin:2px 0 4px">🚨 告警史（3-FAIL 连击触发）</p>'
        for a in _alerts[:6]:
            yield (f'<p style="font-size:11.5px;margin:2px 0">'
                   f'<span style="font-family:var(--mono);color:var(--ink3)">{escape(a["at"])}</span> '
                   f'<b style="color:var(--seal)">{escape(a["probe"])}</b> '
                   f'<span style="color:var(--ink2)">{escape(a["detail"])}</span></p>')
        if _fails:
            yield '<p class="count-note" style="margin:6px 0 4px">24h FAIL 轮</p>'
            for f_ in _fails:
                yield (f'<p style="font-size:11.5px;margin:2px 0">'
                       f'<span style="font-family:var(--mono);color:var(--ink3)">{escape(f_["ts"])}</span> '
                       f'<span style="color:var(--ink2)">{escape(f_["detail"])}</span></p>')
        yield "</div>"
    else:
        yield '<p class="count-note" style="margin:6px 0 0">🚨 24h 无告警无 FAIL</p>'
    yield "</div></div>"
    yield '<aside class="side">'
    # 7 日检索趋势 sparkline（零 JS，纸感 indigo 竖条）
    daily = ctx.get("daily", [])
    yield "<section><h4>检 索 趋 势 · 7 日</h4>"
    if daily:
        peak = max(d.get("calls", 0) for d in daily) or 1
        total_c = sum(d.get("calls", 0) for d in daily)
        yield '<div style="display:flex;align-items:flex-end;gap:3px;height:40px;margin:8px 0 4px">'
        for d in daily:
            c = d.get("calls", 0)
            h = max(6, round(c / peak * 100))
            yield (f'<div style="flex:1;background:var(--indigo,#3d5a80);opacity:.62;'
                   f'border-radius:2px 2px 0 0;height:{h}%" title="{escape(d.get("d", ""))} · {c} 次"></div>')
        yield "</div>"
        yield (f'<p style="font-size:10.5px;color:var(--ink3);margin:0">'
               f'峰值 <b>{peak}</b> 次 · 合计 <b>{total_c}</b> 次 · 每日 {escape(daily[0].get("d", ""))} 起</p>')
    else:
        yield '<p style="font-size:10.5px;color:var(--ink3);margin:0">暂无数据（计量自 12-15 起入库）</p>'
    yield "</section>"
    yield '<section><h4>服 务 计 量</h4><ul>'
    for u in usage:
        yield f'<li><b>{u.get("service","")}</b><br><span style="color:var(--ink3)">{u.get("calls",0)} 次</span></li>'
    if not usage:
        yield '<li style="color:var(--ink3)">暂无计量</li>'
    yield "</ul></section></aside></div>"


_CTX_SEC_TYPE = {"entity": "实体", "doc": "文档", "relation": "关系", "error": "错误"}


def _render_context(ctx) -> Iterator[str]:  # type: ignore[no-untyped-def]
    q, budget = ctx.get("q", ""), int(ctx.get("budget", 2000) or 2000)
    sections, mode = ctx.get("sections", []), ctx.get("mode", "")
    yield "<h1>🧱 上下文工厂</h1>"
    yield '<p class="count-note">输入查询与预算, 预览 ContextEngine 组装的 LLM 上下文</p>'
    yield '<form method="get"><div class="row">'
    yield f'<input name="q" value="{escape(q)}" placeholder="查询…" autofocus style="flex:3">'
    yield f'<input name="budget" type="number" value="{budget}" min="200" max="8000" style="flex:1">'
    yield '<button type="submit">组装</button></div></form>'
    if not q:
        # 空态: 示例查询芯片 (库内真实主题)
        yield '<div class="card"><h2 style="margin-top:0">试着组一段</h2>'
        yield '<div style="display:flex;flex-wrap:wrap;gap:6px">'
        for ex in ("判例", "白皮书", "kos 部署", "SSOT 映射", "检索质量"):
            yield f'<a class="chip" href="/context?q={quote(ex)}">{escape(ex)}</a>'
        yield "</div>"
        yield ('<p class="count-note" style="margin-top:10px">上下文工厂把检索命中按 token 预算裁剪成 '
               'LLM 可直接消费的段——调试 RAG 注入、评估信息密度时用。</p></div>')
        return
    total = sum(int(s_.get("tokens", 0) or 0) for s_ in sections)
    pct = min(100, round(total / max(1, budget) * 100))
    yield f'<p class="count-note">模式: {escape(mode or "—")} · {len(sections)} 段</p>'
    # 预算刻度条: 总消耗 vs 预算 (满格 amber)
    bar_c = "var(--amber)" if pct >= 100 else "var(--indigo)"
    yield (f'<div class="card" style="padding:10px 14px"><div style="display:flex;'
           f'justify-content:space-between;font-size:12px;margin-bottom:4px">'
           f'<span>Σ {total} tokens</span><span style="color:var(--ink3)">预算 {budget}</span></div>'
           f'<div style="height:6px;background:var(--paper);border:1px solid var(--edge);border-radius:3px">'
           f'<div style="height:100%;width:{pct}%;background:{bar_c};border-radius:2px"></div></div></div>')
    for sec in sections:
        t_zh = _CTX_SEC_TYPE.get(str(sec.get("type", "?")), str(sec.get("type", "?")))
        tokens = sec.get("tokens", 0)
        content = str(sec.get("content", ""))[:1200].replace("<", "&lt;")
        yield (f'<div class="card"><h2 style="margin:0 0 6px;font-size:15px">{escape(t_zh)} '
               f'<span class="tag">{tokens} tokens</span></h2><pre class="body-text">{content}</pre></div>')
    # 复制面: 全文拼接 textarea (浏览器原生全选复制, 零 JS)
    full = "\n\n".join(str(s_.get("content", "")) for s_ in sections)
    yield ('<details style="margin-top:10px"><summary style="cursor:pointer;font-size:13px">'
           '📋 复制完整上下文 (全选复制)</summary>'
           f'<textarea readonly style="width:100%;height:180px;margin-top:8px;font-family:var(--mono);'
           f'font-size:11.5px;padding:10px;border:1px solid var(--edge);border-radius:3px;'
           f'background:var(--paper)">{escape(full)}</textarea></details>')

def _render_about(ctx) -> Iterator[str]:  # type: ignore[no-untyped-def]
    api_rows = ctx.get("api_rows", [])
    health = ctx.get("health", {})
    docs = ctx.get("docs", "—")
    checks = health.get("checks", {})
    yield "<h1>📇 关于 KOS</h1>"
    yield '<div class="layout"><div>'
    yield '<div class="card"><h2 style="margin-top:0">5 分钟上手</h2>'
    yield '<ol class="quickstart">'
    yield "<li><b>装</b> — <code class=\"cmd\">python3 scripts/kos_install.py --kos-home &lt;数据目录&gt; --kairon &lt;kairon 根&gt;</code>，一条命令装好查询、索引、巡检三个服务。</li>"
    yield "<li><b>验</b> — <code class=\"cmd\">curl \"http://127.0.0.1:8766/api/v1/health\"</code> 返回 healthy 即在役。</li>"
    yield "<li><b>搜</b> — 打开 <code class=\"cmd\">http://127.0.0.1:8766</code>，输入第一个关键词，三臂检索即刻出结果。</li>"
    yield "</ol></div>"
    yield f'<div class="card"><p><span class="stat">{docs}</span> <span class="stat-label">已索引文档</span></p>'
    integ = checks.get("integrity", {})
    yield f'<p style="margin-top:8px">库状态 <b class="{"status-ok" if integ.get("status")=="pass" else "status-warn"}">{integ.get("status", "—")}</b> · 检索/巡检/增量三服务由 launchd 常驻</p>'
    lic = ctx.get("license_state") or {}
    if lic.get("activated"):
        yield f'<p style="margin-top:6px">授权 <b>Pro</b>（买断已激活）· 指纹 <code class="cmd">{lic.get("user_id", "")}</code></p></div>'
    else:
        yield '<p style="margin-top:6px">授权 <b>Free</b> · 本地全功能免费；买断激活：<code class="cmd">kos --license-activate &lt;key&gt;</code></p></div>'
    yield '<div class="card"><h2 style="margin-top:0">API 端点</h2>'
    for path, desc in api_rows:
        yield f'<div style="display:flex;gap:12px;padding:5px 0;border-bottom:1px solid var(--edge)"><code style="font-family:var(--mono);font-size:12px;color:var(--indigo)">{path}</code><span style="color:var(--ink2);font-size:12.5px">{desc}</span></div>'
    yield "</div></div>"
    yield '<aside class="side"><section><h4>部 署</h4><ul>'
    yield "<li><b>MBP</b> 写主 · 活库</li><li><b>mac04</b> 服务主 · VIP</li><li><b>NAS</b> 归档快照</li></ul></section>"
    yield '<section><h4>更 多</h4><ul><li><a href="/api/v1/health">health JSON</a></li><li><a href="/api/v1/stats">stats JSON</a></li></ul></section></aside></div>'


def _render_onboarding(ctx) -> Iterator[str]:  # type: ignore[no-untyped-def]
    """首运向导 (wizard-w4): 空库横幅 + 四步路径卡 + 示例库侧栏.

    完成态 (状态色只表状态): 第 1 步勾选 = docs>0, 第 2 步 = 向量库非空;
    第 3/4 步是即时体验步骤 (搜索/浏览), 无库侧可检测的完成态.
    """
    doc_count = int(ctx.get("doc_count", 0) or 0)
    vec_ready = bool(ctx.get("vec_ready", False))
    yield "<h1>🧭 首运向导</h1>"
    yield '<p class="hero-sub" style="margin:-12px 0 18px">四步走完 5 分钟路径——从空库到第一搜</p>'
    if doc_count == 0:
        yield '<div class="onb-banner">你的库是空的——先跑第 1 步</div>'
    yield '<div class="layout"><div>'
    # 第 1 步: 导入
    yield f'<div class="step{" done" if doc_count > 0 else ""}">'
    yield '<span class="step-no">1</span><div>'
    yield "<h3>导入你的库</h3>"
    yield "<p>把本地 Markdown 笔记扫进 KOS——先加 --dry-run 预览将要导入的文件，确认无误后去掉 --dry-run 真导入。</p>"
    yield '<code class="cmd">kos ingest --dir ~/你的笔记目录 --zone 我的笔记 --dry-run</code>'
    yield "</div></div>"
    # 第 2 步: 建索引
    yield f'<div class="step{" done" if vec_ready else ""}">'
    yield '<span class="step-no">2</span><div>'
    yield "<h3>建索引</h3>"
    yield "<p>为导入的文档建检索索引——本地计算嵌入，视库大小需要几分钟到几十分钟。</p>"
    yield '<code class="cmd">kos index --incremental</code>'
    yield "</div></div>"
    # 第 3 步: 第一搜
    yield '<div class="step">'
    yield '<span class="step-no">3</span><div>'
    yield "<h3>第一搜</h3>"
    yield "<p>导入示例库后，用下面三个词试试三臂检索（点击直达结果页）：</p>"
    yield '<div class="zone-chips" style="margin:4px 0 2px">'
    for word, enc in _ONBOARDING_QUERIES:
        yield f'<a class="chip" href="/search?q={enc}">{word}</a>'
    yield "</div></div>"
    # 第 4 步: 看实体
    yield '<div class="step">'
    yield '<span class="step-no">4</span><div>'
    yield "<h3>看实体</h3>"
    yield "<p>浏览 KOS 自动抽取的实体网络。</p>"
    yield '<p style="margin:6px 0 0"><a href="/entities">打开实体索引 →</a></p>'
    yield "</div></div>"
    yield "</div>"
    # 侧栏: 示例库入口 + 库状态
    yield '<aside class="side"><section><h4>示 例 库</h4>'
    yield '<p style="font-size:12.5px;color:var(--ink2);margin:0 0 8px">先用内置示例内容试跑全流程：</p>'
    yield '<code class="cmd" style="display:inline-block;overflow-wrap:anywhere">kos ingest --dir packages/kos/seeds --zone 示例库</code>'
    yield "</section>"
    yield '<section><h4>库 状 态</h4><ul>'
    yield f'<li>文档 <b class="{"status-ok" if doc_count else "status-warn"}">{doc_count}</b> 份</li>'
    yield f'<li>向量索引 <b class="{"status-ok" if vec_ready else "status-warn"}">{"已建" if vec_ready else "未建"}</b></li>'
    yield "</ul></section></aside></div>"


def render_raw(title: str, content_html: str) -> str:
    """带导航的裸内容页 (doc 页无专用模板的轻渲染)."""
    return f"""<!DOCTYPE html><html lang="zh"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>{title}</title><style>{CSS}</style></head><body>
<a class="skip" href="#main">跳到主内容</a>
<nav class="catalog-nav"><span class="logo">KOS<em> · 知识索引</em></span><span class="drawer"><a href="/" class="tab">检索</a><a href="/graph" class="tab">图谱</a></span></nav>
<main id="main">{content_html}</main></body></html>"""


@app.get("/api/search")
async def api_search_legacy(q: str, zone: str = "", limit: int = 10):  # type: ignore[no-untyped-def]
    """Search API endpoint (legacy stub; primary is /api/v1/search)."""
    return {"results": []}


@app.get("/health")
async def health():  # type: ignore[no-untyped-def]
    """Minimal health endpoint for the KOS web surface."""
    return get_health_status()


@app.post("/api/collab/callback")
async def collab_callback(request: Request):  # type: ignore[no-untyped-def]
    """Webhook receiver: agentmesh task status callback → update KOS collab task.

    Expects JSON body: {agentmesh_task_id, status, output, error}
    """
    try:
        try:
            body = await request.json()
        except Exception:
            # 坏 JSON → 400 (而非落进外层 500)
            return JSONResponse(
                {"detail": "invalid JSON body"},
                status_code=400,
            )
        agentmesh_task_id = body.get("agentmesh_task_id")
        if not agentmesh_task_id:
            return JSONResponse(
                {"detail": "missing agentmesh_task_id"},
                status_code=400,
            )

        from kos.collab.api import update_task_by_agentmesh_id  # type: ignore[import-not-found]

        # Map agentmesh status to KOS collab status
        am_status = body.get("status", "")
        kos_status: str | None = None
        if am_status == "completed":
            kos_status = "done"
        elif am_status in ("failed", "cancelled"):
            kos_status = "failed"

        data: dict[str, object] = {}
        if kos_status:
            data["status"] = kos_status
        if body.get("output") is not None:
            data["resource_usage"] = str(body["output"])[:500]
        if body.get("error") is not None:
            data.setdefault("resource_usage", "")
            existing = data.get("resource_usage", "")
            data["resource_usage"] = f"{existing} | error: {body['error']}"[:500]

        updated = update_task_by_agentmesh_id(agentmesh_task_id, data) if data else None
        return {
            "status": "ok",
            "agentmesh_task_id": agentmesh_task_id,
            "updated": updated is not None,
        }
    except Exception as e:  # noqa: BLE001
        logger.warning("collab callback failed: %s", e)
        return JSONResponse({"detail": str(e)}, status_code=500)
