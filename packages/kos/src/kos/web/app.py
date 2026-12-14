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
    ("Principal", "%E5%A4%8F%E6%98%8E%E6%98%9F"),
    ("知识管理", "%E7%9F%A5%E8%AF%86%E7%AE%A1%E7%90%86"),
    ("孩子教育", "%E5%AD%A9%E5%AD%90%E6%95%99%E8%82%B2"),
    ("家庭旅行", "%E5%AE%B6%E5%BA%AD%E6%97%85%E8%A1%8C"),
    ("读书方法", "%E8%AF%BB%E4%B9%A6%E6%96%B9%E6%B3%95"),
    ("体检报告", "%E4%BD%93%E6%A3%80%E6%8A%A5%E5%91%8A"),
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
    q = q or query
    if not q:
        from fastapi import HTTPException

        raise HTTPException(status_code=422, detail=_vdetail("q or query is required"))
    if len(q) > 200:
        from fastapi import HTTPException

        raise HTTPException(status_code=422, detail=_vdetail("q too long: max 200 chars"))
    if zone:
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
        result = engine.search(q, mode=mode, limit=limit)
        engine.close()
        if zone:
            # 与页面同口径: 结果后过滤 (先取 limit 再滤, 召回可能少于 limit)
            result["results"] = [r for r in result.get("results", []) if r.get("zone") == zone]
            result["count"] = len(result["results"])
        _meter("kos.search_knowledge", q, result)
        try:  # 记忆闭环 (INC: record_search 生产零调用 → 主链接入)
            from kos.memory_tier import MemoryTier
            MemoryTier().record_search(q, result.get("results"))
        except Exception:
            pass
        return JSONResponse(content=result)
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
        conn = sqlite3.connect(str(get_artifact_path("retrievalDatabase")))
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
    """Check knowledge base health."""
    try:
        from kos.monitoring import KosMonitor

        monitor = KosMonitor()
        result = monitor.index_health()
        return JSONResponse(content=result)
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=500)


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
.entity-card:hover{border-color:var(--seal)}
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
/* ── 移动端 (≤768px): 单栏 + 目录柜横排 + 图谱横滚 ── */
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
  .graph-scroll{overflow-x:auto;-webkit-overflow-scrolling:touch}
  .graph-scroll svg{min-width:540px}
}
"""

def get_db() -> sqlite3.Connection:  # type: ignore[no-untyped-def]
    db_path = get_artifact_path("retrievalDatabase")
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def get_health_status() -> dict[str, object]:
    manifest = get_workspace_manifest() or {}
    db_path = Path(get_artifact_path("retrievalDatabase"))
    db_path.parent.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(str(db_path)) as conn:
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


def render(template: str, **ctx) -> str:  # type: ignore[no-untyped-def]
    html = f"""<!DOCTYPE html><html lang="zh"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>KOS Dashboard</title><style>{CSS}</style></head><body>
<nav class="catalog-nav">
<span class="logo">KOS<em> · 知识索引</em></span>
<span class="drawer">
<a href="/" class="tab {"active" if template == "search" else ""}">检索</a>
<a href="/graph" class="tab {"active" if template == "graph" else ""}">图谱</a>
<a href="/patrol" class="tab {"active" if template == "patrol" else ""}">巡检</a>
<a href="/context" class="tab {"active" if template == "context" else ""}">上下文</a>
<a href="/about" class="tab {"active" if template == "about" else ""}">关于</a>
</span></nav>"""
    for line in _render_content(template, ctx):  # type: ignore[no-untyped-call, func-returns-value, attr-defined]
        html += line + "\n"
    html += "</body></html>"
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
            yield " · ".join(f'<a href="/?q={quote(str(it.get("query", "")))}">{escape(str(it.get("query", ""))[:18])}</a>' for it in popular[:8])
            yield "</div>"
        yield '<p class="count-note" style="margin-top:18px">试试从这些开始</p>'
        yield '<div class="zone-chips" style="margin-top:8px">'
        for _w, _enc in _ONBOARDING_CHIPS:
            yield f'<a class="chip" href="/?q={_enc}">{_w}</a>'
        yield "</div>"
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
        z = r.get("zone", "default")
        src = r.get("source", "keyword")
        arm_ch, arm_cls = _ARM.get(src, ("关", "arm-keyword"))
        snippet = (r.get("snippet") or "")[:400].replace("<", "&lt;")
        title = str(r.get("title", ""))[:120].replace("<", "&lt;")
        yield f'<div class="index-card z-{z}">'
        yield '<span class="punch p1" aria-hidden="true"></span><span class="punch p2" aria-hidden="true"></span>'
        yield f'<span class="arm-badge {arm_cls}" title="检索来源: {src}">{arm_ch}</span>'
        yield f'<h3 class="card-title"><a href="/doc/{r.get("doc_id", "")}">{title}</a></h3>'
        yield '<div class="meta-row">'
        for t in (r.get("kind"), z, r.get("trust_level")):
            if t:
                yield f'<span class="tag">{t}</span>'
        if r.get("_distance") is not None:
            yield f'<span class="dist">Δ{r["_distance"]:.3f}</span>'
        yield "</div>"
        yield f'<div class="path">{r.get("canonical_path", "")}</div>'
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
            desc = (e.get("description") or "").replace("\n", " ")[:60]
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
    doc_count = ctx.get("doc_count", 0)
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
    yield f'<h1 style="margin:0">{escape(e.get("label", ""))}</h1>'
    yield f'<span style="color:var(--ink2);font-size:13px">{e.get("entity_type", "")} · {e.get("primary_zone", "")} · {doc_count} docs</span>'
    yield "</div></div>"

    desc = (e.get("description") or "").strip()
    if desc:
        yield '<div class="card" style="margin-bottom:16px">'
        for line in desc.split("\n")[:15]:
            line = line.strip()
            if not line:
                continue
            # Make entity references clickable
            line = re.sub(r"\[person-(\w+)\]\(#person-\w+\)", r'<a href="/entity/P:\1">P:\1</a>', line)
            line = re.sub(r"\[org-(\w+)\]\(#org-\w+\)", r'<a href="/entity/O:\1">O:\1</a>', line)
            yield f'<p style="margin:4px 0;font-size:13px;line-height:1.6;color:var(--ink)">{line}</p>'
        yield "</div>"

    if outgoing:
        yield "<h2>▸ 对外关系</h2>"
        yield '<div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:12px">'
        for r in outgoing:
            target = r.get("target_id", "")
            pred = r.get("predicate", "related_to")
            # Get target label
            t_label = _get_entity_label(target)
            yield f'<a href="/entity/{quote(target)}" class="rel-link"><span class="rel-key">{escape(pred)}</span> → {escape(t_label or target)}</a>'
        yield "</div>"

    if incoming:
        yield "<h2>▸ 被引用</h2>"
        yield '<div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:16px">'
        for r in incoming:
            source = r.get("source_id", "")
            pred = r.get("predicate", "related_to")
            s_label = _get_entity_label(source)
            yield f'<a href="/entity/{quote(source)}" class="rel-link">{escape(s_label or source)} <span class="rel-key">{escape(pred)}</span> →</a>'
        yield "</div>"

    yield '<p style="margin-top:24px"><a href="/ontology">← Back to Ontology</a></p>'


# Cache for entity labels (in-memory, resets on server restart)
_entity_label_cache: dict[str, str] = {}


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
    conn = None
    try:
        conn = _db_conn()
        total = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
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
    ctx = {"q": q, "zone": zone, "results": results, "count": count, "zones": zones,
           "total": total, "popular": popular, "related": related, "zone_dist": zone_dist,
           "error": error, "zone_unknown": zone_unknown}
    return render("search", **ctx)


def _db_conn() -> sqlite3.Connection:
    """Web UI 用的只读连接 (KOS_HOME 解析与 config 下沉判例一致)."""
    import os as _os
    from pathlib import Path as _P

    home = _P(_os.environ.get("KOS_HOME", str(_P.home() / ".kos")))
    # 判例 (12-14): mode=ro 的 URI 在 WAL 库上于 launchd 服务进程里静默查空
    # (手跑同 SQL 63 行) — 普通连接读写皆可 (本机自有库), 保持 Row 工厂.
    conn = sqlite3.connect(str(home / "kos-index.sqlite"))
    conn.row_factory = sqlite3.Row
    return conn


@app.get("/graph", response_class=HTMLResponse, response_model=None)
async def graph_page(q: str = "") -> Any:
    """图谱页 — 实体同心环 SVG + 类型卡阵 (12-14 UI 产品化: /ontology 升级迁入)."""
    conn = None
    entities: list[dict[str, Any]] = []
    relations: list[dict[str, Any]] = []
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
        relations = [dict(r) for r in conn.execute(
            "SELECT source_id, target_id, predicate FROM kos_relations LIMIT 400").fetchall()]
    except Exception:
        entities, relations = [], []
    finally:
        if conn is not None:
            conn.close()
    # SVG 同心环: 类型分环, 关系画线 (服务端算坐标, 无 JS)
    import math
    TYPE_RING = {"Person": 1, "Organization": 1, "Project": 2, "Concept": 2, "Event": 3, "Document": 3}
    ZONE_COLOR = {"personal": "var(--seal)", "family": "var(--moss)", "default": "var(--indigo)", "genesis-engineering-candidate": "#8a7a66"}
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
    idset = set(by_id)
    for rel in relations:
        a = by_id.get(rel.get("source_id", ""))
        b = by_id.get(rel.get("target_id", ""))
        if a and b:
            svg.append(f'<line x1="{a[0]:.0f}" y1="{a[1]:.0f}" x2="{b[0]:.0f}" y2="{b[1]:.0f}" stroke="var(--indigo)" stroke-opacity=".35" stroke-width="1"/>')
    for e in entities:
        col = ZONE_COLOR.get(e.get("primary_zone", "default"), "#3d5a80")
        lbl = str(e.get("label", ""))[:10].replace("<", "&lt;")
        svg.append(f'<circle cx="{e["_x"]}" cy="{e["_y"]}" r="{4 + min(e.get("rel_total", 0), 6)}" fill="{col}" fill-opacity=".85"/>')
        svg.append(f'<text x="{e["_x"] + 7}" y="{e["_y"] + 3}" font-size="9" fill="#6b6357">{lbl}</text>')
    svg.append("</svg>")
    ctx = {"entities": entities, "q": q, "svg": "".join(svg)}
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
            uconn.close()
    except Exception:
        usage = []
    return render("patrol", subs=subs, cons=cons, fres=fres, usage=usage)


@app.get("/context", response_class=HTMLResponse, response_model=None)
async def context_page(q: str = "", budget: int = 2000) -> Any:
    """上下文工厂预览 — LLM 调试面 (12-14 UI 产品化)."""
    sections: list[dict[str, Any]] = []
    mode = ""
    if q:
        try:
            from kos.context_engine import ContextEngine
            out = ContextEngine().build_context(q, budget=budget)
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
    return render("about", api_rows=api_rows, health=health, docs=docs)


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
    """Entity detail — 2026-12-14 UI 产品化 (原路由缺失)."""
    conn = None
    try:
        conn = _db_conn()
        row = conn.execute("SELECT * FROM kos_entities WHERE entity_id=?", (entity_id,)).fetchone()
        entity = dict(row) if row else {}
        outgoing = [dict(r) for r in conn.execute(
            "SELECT target_id, predicate FROM kos_relations WHERE source_id=?", (entity_id,)).fetchall()]
        incoming = [dict(r) for r in conn.execute(
            "SELECT source_id, predicate FROM kos_relations WHERE target_id=?", (entity_id,)).fetchall()]
        doc_count = conn.execute(
            "SELECT COUNT(*) FROM kos_entity_docs WHERE entity_id=?", (entity_id,)).fetchone()[0]
    except Exception:
        entity, outgoing, incoming, doc_count = {}, [], [], 0
    finally:
        if conn is not None:
            conn.close()
    if not entity:
        # 与 /doc 对齐: 不存在 → 404 (而非 200 空卡)
        return HTMLResponse("<h1>Entity not found</h1>", status_code=404)
    return render("entity", entity=entity, outgoing=outgoing, incoming=incoming, doc_count=doc_count)


@app.get("/doc/{doc_id}", response_class=HTMLResponse, response_model=None)
async def doc_page(doc_id: str) -> Any:
    """Document detail — 2026-12-14 UI 产品化: 搜索结果可点开全文 (原错链 entity)."""
    conn = None
    body_lines: list[str] = []
    doc: dict[str, Any] = {}
    linked: list[dict[str, Any]] = []
    try:
        conn = _db_conn()
        row = conn.execute(
            "SELECT doc_id, title, zone, kind, canonical_path, updated_at, trust_level, body FROM documents WHERE doc_id=?",
            (doc_id,)).fetchone()
        if row:
            doc = dict(row)
            linked = [dict(r) for r in conn.execute(
                """SELECT e.entity_id, e.label FROM kos_entity_docs ed
                   JOIN kos_entities e ON e.entity_id=ed.entity_id WHERE ed.doc_id=?""",
                (doc_id,)).fetchall()]
    except Exception:
        doc = {}
    finally:
        if conn is not None:
            conn.close()
    if not doc:
        return HTMLResponse("<h1>Document not found</h1>", status_code=404)
    yield_title = doc.get("title", "")
    body = (doc.get("body") or "")[:8000]
    out = ['<div class="card" style="margin-bottom:16px">',
           f'<h1 style="margin:0 0 8px">{yield_title}</h1>',
           f'<div class="zone">{doc.get("zone","")} · {doc.get("kind","")} · {doc.get("trust_level","")} · {doc.get("updated_at","")}</div>',
           f'<div class="path">{doc.get("canonical_path","")}</div></div>']
    if linked:
        out.append("<h2>🔗 关联实体</h2><div>")
        for e in linked:
            out.append(f'<a href="/entity/{e["entity_id"]}" class="rel-link">{e["label"]}</a>')
        out.append("</div>")
    out.append('<div class="card"><pre style="white-space:pre-wrap;font-size:13px;line-height:1.7;color:var(--ink)">' + body.replace("&", "&amp;").replace("<", "&lt;") + "</pre></div>")
    return HTMLResponse(render_raw("📄 " + yield_title, "".join(out)))


def _render_graph(ctx) -> Iterator[str]:  # type: ignore[no-untyped-def]
    entities = ctx.get("entities", [])
    q = ctx.get("q", "")
    yield "<h1>🕸 知识图谱</h1>"
    yield '<form method="get"><div class="row">'
    yield f'<input name="q" value="{escape(q)}" placeholder="过滤实体…" autofocus>'
    yield '<button type="submit">过滤</button></div></form>'
    yield f'<p class="count-note">{len(entities)} 实体 · 同心环 = 实体类型 · 点大小 = 关联度</p>'
    if not entities:
        # 图谱空态 (文案取自 docs/onboarding-content.md)
        yield '<div class="state-card"><span class="state-stamp" aria-hidden="true">空</span>'
        yield '<h3 class="state-title">这里还没有可检索的文档</h3>'
        yield '<p class="state-body">把要检索的目录配进 zone（<code class="cmd">kos init</code> 交互式向导），索引器 300 秒内会追上第一批文件。</p></div>'
        return
    if ctx.get("svg"):
        yield '<div class="graph-scroll">' + ctx["svg"] + "</div>"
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
        yield '<div class="entity-grid">'
        for e in items:
            desc = (e.get("description") or "").replace("\n", " ")[:60]
            yield f'<a href="/entity/{e["entity_id"]}" class="entity-card" style="text-decoration:none">'
            yield f'<div class="ename">{icon} {e["label"]}</div>'
            if desc and t != "Document":
                yield f'<div class="edesc">{desc}</div>'
            yield f'<div class="emeta">{e.get("primary_zone", "")} · {e.get("rel_total", 0)} 关系</div>'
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
    yield f'<p>过期共识 <b>{cons.get("expired", cons.get("error", "—"))}</b> 项待确认</p></div>'
    yield '<div class="card"><h2>知识陈旧度</h2>'
    if "stale_pct" in fres:
        yield f'<p><span class="stat">{fres.get("stale_pct")}%</span> <span class="stat-label">陈旧 ({fres.get("stale_count")}/{fres.get("total")} 份 · 90 天窗)</span></p>'
        pct = int(float(fres.get("stale_pct", 0)))
        yield f'<div class="bar"><div class="bar-fill" style="width:{pct}%"></div></div>'
    else:
        yield f'<p>{fres.get("error", "—")}</p>'
    yield "</div></div>"
    yield '<aside class="side"><section><h4>服 务 计 量</h4><ul>'
    for u in usage:
        yield f'<li><b>{u.get("service","")}</b><br><span style="color:var(--ink3)">{u.get("calls",0)} 次</span></li>'
    if not usage:
        yield '<li style="color:var(--ink3)">暂无计量</li>'
    yield "</ul></section></aside></div>"


def _render_context(ctx) -> Iterator[str]:  # type: ignore[no-untyped-def]
    q, budget = ctx.get("q", ""), ctx.get("budget", 2000)
    sections, mode = ctx.get("sections", []), ctx.get("mode", "")
    yield "<h1>🧱 上下文工厂</h1>"
    yield '<p class="count-note">输入查询与预算, 预览 ContextEngine 组装的 LLM 上下文</p>'
    yield '<form method="get"><div class="row">'
    yield f'<input name="q" value="{escape(q)}" placeholder="查询…" autofocus style="flex:3">'
    yield f'<input name="budget" type="number" value="{budget}" min="200" max="8000" style="flex:1">'
    yield '<button type="submit">组装</button></div></form>'
    if q:
        yield f'<p class="count-note">模式: {escape(mode or "—")} · {len(sections)} 段</p>'
        for sec in sections:
            t = sec.get("type", "?")
            tokens = sec.get("tokens", 0)
            content = str(sec.get("content", ""))[:1200].replace("<", "&lt;")
            yield f'<div class="card"><h2 style="margin:0 0 6px;font-size:15px">{t} <span class="tag">{tokens} tokens</span></h2><pre class="body-text">{content}</pre></div>'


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
    yield f'<p style="margin-top:8px">库状态 <b class="{"status-ok" if integ.get("status")=="pass" else "status-warn"}">{integ.get("status", "—")}</b> · 检索/巡检/增量三服务由 launchd 常驻</p></div>'
    yield '<div class="card"><h2 style="margin-top:0">API 端点</h2>'
    for path, desc in api_rows:
        yield f'<div style="display:flex;gap:12px;padding:5px 0;border-bottom:1px solid var(--edge)"><code style="font-family:var(--mono);font-size:12px;color:var(--indigo)">{path}</code><span style="color:var(--ink2);font-size:12.5px">{desc}</span></div>'
    yield "</div></div>"
    yield '<aside class="side"><section><h4>部 署</h4><ul>'
    yield "<li><b>MBP</b> 写主 · 活库</li><li><b>mac04</b> 服务主 · VIP</li><li><b>NAS</b> 归档快照</li></ul></section>"
    yield '<section><h4>更 多</h4><ul><li><a href="/api/v1/health">health JSON</a></li><li><a href="/api/v1/stats">stats JSON</a></li></ul></section></aside></div>'


def render_raw(title: str, content_html: str) -> str:
    """带导航的裸内容页 (doc 页无专用模板的轻渲染)."""
    return f"""<!DOCTYPE html><html lang="zh"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>{title}</title><style>{CSS}</style></head><body>
<nav class="catalog-nav"><span class="logo">KOS<em> · 知识索引</em></span><span class="drawer"><a href="/" class="tab">检索</a><a href="/graph" class="tab">图谱</a></span></nav>
{content_html}</body></html>"""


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
