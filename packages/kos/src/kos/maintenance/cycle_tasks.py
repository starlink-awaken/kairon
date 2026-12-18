#!/usr/bin/env python3
"""kos 周期任务 — 订阅检查 / 共识过期巡检 / 知识陈旧扫描.

此前三者全部"实现闲置" (探子实证): subscription.check_matches 无人调,
consensus 表从未建, freshness TTL 零消费者. 本模块提供统一入口, 由
launchd (com.kos.cycle, 600s) 驱动, 亦可手动:

    python -m kos.maintenance.cycle_tasks [--subscriptions] [--consensus] [--freshness]

语义: 只读巡检 + 轻量写 (建表/推进 last_check), 输出 JSON 摘要,
任何子任务失败不拖垮其余 (独立 try/except).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path


def _kos_db() -> sqlite3.Connection:
    home = Path(__import__("os").environ.get("KOS_HOME", str(Path.home() / ".kos")))
    conn = sqlite3.connect(home / "kos-index.sqlite")
    conn.row_factory = sqlite3.Row
    return conn


def run_subscriptions() -> dict:
    """遍历活跃订阅, 推进 last_check, 汇总新匹配."""
    from kos.agent.subscription import SubscriptionService

    svc = SubscriptionService()
    conn = svc.conn if hasattr(svc, "conn") else None
    rows = (conn or _kos_db()).execute(
        "SELECT sub_id, topic FROM kos_subscriptions WHERE active=1"
    ).fetchall()
    matched, checked = 0, 0
    for r in rows:
        try:
            out = svc.check_matches(r["sub_id"])
            checked += 1
            matched += len(out.get("matches", []) if isinstance(out, dict) else [])
        except Exception as e:
            print(f"[cycle] subscription {r['sub_id']}: {type(e).__name__}", file=sys.stderr)
    return {"checked": checked, "new_matches": matched}


def run_consensus() -> dict:
    """过期共识清单 (确认流的候选输入) + 库内活跃共识总数."""
    from kos.consensus.api import list_expired_consensus

    expired = list_expired_consensus()
    out: dict = {"expired": len(expired), "items": [str(e.get("entity_id", e))[:40] for e in expired[:5]]}
    # 只报"过期 0"看不出库里有几条共识, 面板需要活跃总数才能读
    try:
        from kos.db import get_connection

        conn = get_connection()
        out["total"] = int(
            conn.execute("SELECT COUNT(*) FROM kos_consensus WHERE status='active'").fetchone()[0]
        )
        conn.close()
    except Exception:
        out["total"] = 0
    return out


def run_snapshot(keep: int = 2, min_interval_hours: float = 20.0) -> dict:
    """每日一致性快照 — 距上次快照不足 min_interval_hours 则跳过 (幂等).

    cycle 每 1800s 一跳, 该守卫让它实际每天只做一次; keep=2 限制占用.
    """
    import time as _time

    from kos.commands.snapshot import snapshot_command

    home = Path(__import__("os").environ.get("KOS_HOME", str(Path.home() / ".kos")))
    snaps = sorted((home / "snapshots").glob("kos-snapshot-*"))
    if snaps:
        newest = max(p.stat().st_mtime for p in snaps)
        age_h = (_time.time() - newest) / 3600
        if age_h < min_interval_hours:
            return {"skipped": True, "newest": snaps[-1].name, "age_hours": round(age_h, 1)}
    r = snapshot_command(keep=keep)
    return {
        "skipped": False,
        "snapshot": Path(r["snapshot"]).name,
        "pruned": r["pruned"],
        "items_mb": {k: round(v / 1048576, 1) for k, v in r["items"].items()},
    }


def run_freshness() -> dict:
    """陈旧知识扫描 — 直查 documents.updated_at (FreshnessManager 的
    eidos MemoryGraph 依赖断裂, 探子实证无法独立实例化; 语义等价的
    SQL 降级版, eidos 恢复后切回 TTL 分类口径)."""
    from datetime import timedelta

    cutoff = (datetime.now() - timedelta(days=90)).strftime("%Y%m%d%H%M%S")
    conn = _kos_db()
    stale = conn.execute(
        "SELECT COUNT(*) FROM documents WHERE updated_at < ?", (cutoff,)
    ).fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
    pct = round(stale / total * 100, 1) if total else 0
    # 按 zone 拆: 单一 75% 只说明"库老", 分域才能指向可行动的部分
    by_zone = [
        {"zone": str(z), "total": int(t), "stale": int(s), "pct": round(int(s) / int(t) * 100, 1) if t else 0.0}
        for z, t, s in conn.execute(
            "SELECT zone, COUNT(*), SUM(CASE WHEN updated_at < ? THEN 1 ELSE 0 END) "
            "FROM documents GROUP BY zone ORDER BY 2 DESC", (cutoff,)).fetchall()
    ]
    return {"stale_count": stale, "total": total, "stale_pct": pct,
            "window_days": 90, "by_zone": by_zone}


def run_meta_drift() -> dict:
    """元模型漂移检查 — 库内谓词/实体类型 vs kos_*_meta 注册表。

    只读报告不阻断: 新谓词出现说明某条写面绕过了元模型注册
    (或元模型落后于业务), 提醒补 PREDICATE_META / ENTITY_TYPE_META。
    """
    conn = _kos_db()
    try:
        registered_pred = {str(r[0]) for r in conn.execute(
            "SELECT predicate FROM kos_predicate_meta").fetchall()}
    except sqlite3.OperationalError:
        registered_pred = set()  # 元模型表未初始化 (--metamodel 未跑)
    pred_drift = [
        {"predicate": str(rt), "count": int(n)}
        for rt, n in conn.execute(
            "SELECT relation_type, COUNT(*) FROM kos_relations "
            "GROUP BY relation_type ORDER BY 2 DESC").fetchall()
        if str(rt) not in registered_pred
    ][:5]
    try:
        registered_type = {str(r[0]) for r in conn.execute(
            "SELECT type FROM kos_entity_type_meta").fetchall()}
    except sqlite3.OperationalError:
        registered_type = set()
    type_drift = [
        {"type": str(et), "count": int(n)}
        for et, n in conn.execute(
            "SELECT entity_type, COUNT(*) FROM kos_entities "
            "GROUP BY entity_type ORDER BY 2 DESC").fetchall()
        if str(et) not in registered_type
    ][:5]
    return {"unregistered_predicates": pred_drift,
            "unregistered_entity_types": type_drift}


def run_quality_recompute() -> dict:
    """QAS-v1 质量快照重算 — 体系评分物化, 检索降权随之刷新 (QAS 设计 §5)."""
    from kos.quality import run_quality_snapshot

    conn = _kos_db()
    try:
        report = run_quality_snapshot(conn)
    finally:
        conn.close()
    return {
        "evaluated": report["evaluated"],
        "total_docs": report["total_docs"],
        "computed_at": report["computed_at"],
        "worst": [
            {"system": s["system"], "score": s["score"], "grade": s["grade"]}
            for s in report["systems"][-3:]
        ],
    }


def run_knowledge_reflux() -> dict:
    """知识回流 — 工程产物目录周期索引入 _engineering zone (三通道全建).

    LLM 视角审核 (2026-12-18): 工程产出 (设计文档/SOP/审核报告) 不回流库,
    LLM 消费者拿不到最新知识 — 时效断层. 本任务把 KOS_REFLUX_DIRS 指定
    目录经 IncrementalIndexer 摄入 (documents + FTS + 向量三通道; 与
    indexer 守护进程同一套逻辑, doc_id = sha1(kos::_engineering::rel)
    稳定幂等, 重复跑只推进 updated).

    实体抽取不在本任务 (auto_builder/evolve 独立周期). 目录列表走
    KOS_REFLUX_DIRS (冒号分隔, 绝对路径), 未配置则 no-op — 开源仓零硬编码
    本机路径. 摄入后跑 _update_vector_index 增量窗口; 单文件失败不拖垮
    整轮.
    """
    import os

    dirs = [d for d in os.environ.get("KOS_REFLUX_DIRS", "").split(":") if d.strip()]
    if not dirs:
        return {"skipped": "KOS_REFLUX_DIRS 未配置 (no-op)"}

    from kos.maintenance.indexer import IncrementalIndexer

    idx = IncrementalIndexer()
    # 空库保障: IncrementalIndexer 不建 schema (生产库由历史初始化持有),
    # 新装 KOS_HOME 首轮 reflux 会 no-such-table — 三表 IF NOT EXISTS 幂等
    # 兜底, 对已有库零影响 (列序与 maintenance/indexer INSERT 严格一致).
    idx.conn.executescript("""
        CREATE TABLE IF NOT EXISTS documents (
            doc_id TEXT PRIMARY KEY, title TEXT, kind TEXT, zone TEXT, status TEXT,
            source TEXT, owner TEXT, created_at TEXT, updated_at TEXT, trust_level TEXT,
            freshness TEXT, review_status TEXT, schema_version TEXT, canonical_path TEXT,
            source_url TEXT, write_policy TEXT, metadata_json TEXT, body TEXT,
            file_size INTEGER, file_mtime TEXT);
        CREATE TABLE IF NOT EXISTS documents_fts (
            doc_id TEXT PRIMARY KEY, title TEXT, body TEXT, tags TEXT, canonical_path TEXT);
        CREATE TABLE IF NOT EXISTS file_fingerprints (
            canonical_path TEXT PRIMARY KEY, zone TEXT, sha256_hash TEXT, file_size INTEGER,
            file_mtime TEXT, last_indexed TEXT, absent_since TEXT, file_format TEXT);
    """)
    idx.conn.commit()
    out: dict = {"added": 0, "updated": 0, "unchanged": 0, "errors": 0, "dirs": []}
    try:
        for d in dirs:
            root = Path(d).expanduser().resolve()
            entry: dict = {"dir": d}
            if not root.is_dir():
                entry["error"] = "not_a_directory"
                out["dirs"].append(entry)
                continue
            for fpath in sorted(root.rglob("*.md")):
                # 隐藏目录跳过 (vault 惯例: .obsidian/.trash/...
                if any(p.startswith(".") for p in fpath.relative_to(root).parts[:-1]):
                    continue
                try:
                    rel = fpath.relative_to(root).as_posix()
                    fhash = idx._compute_hash(fpath)
                    canonical = f"kos::_engineering::{rel}"
                    existing = idx.conn.execute(
                        "SELECT sha256_hash FROM file_fingerprints WHERE canonical_path = ?",
                        (canonical,),
                    ).fetchone()
                    fmtime = datetime.fromtimestamp(fpath.stat().st_mtime).strftime("%Y%m%d%H%M%S")
                    if existing is None:
                        idx._index_document(fpath, "_engineering", rel, fhash, fmtime)
                        out["added"] += 1
                    elif existing["sha256_hash"] != fhash:
                        idx._update_document(fpath, "_engineering", rel, fhash, fmtime)
                        out["updated"] += 1
                    else:
                        out["unchanged"] += 1
                except Exception as e:  # 单文件失败不拖垮整轮
                    out["errors"] += 1
                    if out["errors"] <= 3:
                        entry.setdefault("file_errors", []).append(f"{fpath.name}: {e}")
            out["dirs"].append(entry)
        vec = idx._update_vector_index()
        out["vectors"] = vec
    finally:
        idx.close()
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="kos cycle tasks")
    ap.add_argument("--subscriptions", action="store_true")
    ap.add_argument("--consensus", action="store_true")
    ap.add_argument("--freshness", action="store_true")
    ap.add_argument("--snapshot", action="store_true")
    ap.add_argument("--drift", action="store_true")
    ap.add_argument("--quality", action="store_true")
    ap.add_argument("--reflux", action="store_true", help="知识回流: KOS_REFLUX_DIRS 目录周期索引")
    args = ap.parse_args()
    run_all = not (args.subscriptions or args.consensus or args.freshness
                   or args.snapshot or args.drift or args.quality)

    out: dict = {"timestamp": datetime.now().isoformat(timespec="seconds")}
    if args.subscriptions or run_all:
        try:
            out["subscriptions"] = run_subscriptions()
        except Exception as e:
            out["subscriptions"] = {"error": f"{type(e).__name__}: {e}"}
    if args.consensus or run_all:
        try:
            out["consensus"] = run_consensus()
        except Exception as e:
            out["consensus"] = {"error": f"{type(e).__name__}: {e}"}
    if args.freshness or run_all:
        try:
            out["freshness"] = run_freshness()
        except Exception as e:
            out["freshness"] = {"error": f"{type(e).__name__}: {e}"}
    if args.snapshot or run_all:
        try:
            out["snapshot"] = run_snapshot()
        except Exception as e:
            out["snapshot"] = {"error": f"{type(e).__name__}: {e}"}
    if args.drift or run_all:
        try:
            out["meta_drift"] = run_meta_drift()
        except Exception as e:
            out["meta_drift"] = {"error": f"{type(e).__name__}: {e}"}
    if args.quality or run_all:
        try:
            out["quality_recompute"] = run_quality_recompute()
        except Exception as e:
            out["quality_recompute"] = {"error": f"{type(e).__name__}: {e}"}
    if args.reflux or run_all:
        try:
            out["knowledge_reflux"] = run_knowledge_reflux()
        except Exception as e:
            out["knowledge_reflux"] = {"error": f"{type(e).__name__}: {e}"}

    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
