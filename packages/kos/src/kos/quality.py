"""KOS 知识与数据质量评估 (QAS-v1, 2026-12-18).

体系 = metadata_json.relative_path 一级目录 (归一化绝对/相对双写);
五维打分 (内容密度/结构化度/连接度/洁净度/检索有效性) → 综合分 → 档位 → 检索降权因子 qf.

设计: reports/KOS-质量评估体系QAS-v1设计-20261218.md
快照表 kos_quality_system 由 run_quality_snapshot() 物化; 检索层读快照, 缺表时 qf=1.0 (失败安全向下).
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime, timezone
from typing import Any

GRADE_QF = {"A": 1.0, "B": 1.0, "C": 0.9, "D": 0.75, "E": 0.5}
# 体系级档位否决 (人工 override, 在算分之上): LLM 视角审核 (2026-12-18)
# 判定 _ocr_text 整体系 OCR 乱码噪声 — context 工厂实测 top chunks 纯噪声
# ~300 tokens 浪费. 降 C 档 = qf 0.9 检索重排降权 (context 仍可达, 不硬
# 过滤 — 保留真知识 OCR 文档的可达性). 值: (grade, note).
_GRADE_OVERRIDES: dict[str, tuple[str, str]] = {
    "_ocr_text": ("C", "OCR 噪声体系强制降权 (LLM 视角审核)"),
}
_DIM_WEIGHTS = {
    "density": 0.15, "structure": 0.15, "connectivity": 0.20,
    "cleanliness": 0.25, "retrievability": 0.10, "freshness": 0.15,
}
_MIN_DOCS = 30  # 低于此数不评卷, 聚入散件
_HOME_PREFIX_RE = re.compile(r"^/Users/[^/]+/(Documents/)?")
_SECTION_GARBAGE_RE = re.compile(r"^(?:§|[0-9]+(?:\.[0-9]+)*[.、\s]?|[一二三四五六七八九十]+、)")


def normalize_system(path: str) -> str:
    """路径 → 体系 key: 归一化绝对/相对双写, _archive 取二级, 无路径散件."""
    p = (path or "").strip()
    if not p:
        return "(散件)"
    p = _HOME_PREFIX_RE.sub("", p)
    seg = [s for s in p.split("/") if s]
    if not seg:
        return "(散件)"
    if seg[0] == "_archive" and len(seg) > 1:
        return "/".join(seg[:2])
    return seg[0]


def doc_system(metadata_json: str | None, canonical_path: str | None = None) -> str:
    try:
        m = json.loads(metadata_json or "{}")
    except Exception:
        m = {}
    rel = m.get("relative_path") or ""
    cpath = canonical_path or ""
    if not rel and cpath.startswith("kos::"):
        # reflux 批: relative 缺 → canonical 的 zone 段优先于绝对 source_path (J32 后遗症兜底)
        parts = cpath.split("::", 2)
        if len(parts) == 3 and parts[1]:
            rel = parts[1]
    return normalize_system(rel or m.get("source_path") or "")


def _rel_to_median(value: float, median: float, cap: float = 2.0) -> float:
    """相对全库中位数归一 → [30,100]: ratio≥cap→100, ==1→70, →0→30 (设计 §3)."""
    if median <= 0:
        return 70.0 if value > 0 else 30.0
    ratio = value / median
    if ratio >= cap:
        return 100.0
    if ratio >= 1:
        return 70.0 + 30.0 * (ratio - 1) / (cap - 1)
    return 30.0 + 40.0 * ratio


_NOW = time.time()


def _age_score(updated_at: Any) -> float:
    """时效分: updated_at (YYYYMMDDHHMMSS) 距今 — 半年内 100, 十年 40, 线性.

    温和曲线 (知识库语义: 老资料仍有效, 时效是信号不是判决); 解析失败给中位 70.
    """
    s = str(updated_at or "")
    try:
        ts = time.mktime(time.strptime(s[:14], "%Y%m%d%H%M%S"))
    except ValueError:
        return 70.0
    age_days = (_NOW - ts) / 86400
    if age_days <= 180:
        return 100.0
    if age_days >= 3650:
        return 40.0
    return 100.0 - (age_days - 180) * (100.0 - 40.0) / (3650 - 180)


def _pct_score(good_pct: float) -> float:
    """比例型指标 (越高越好) → 分数: 100%→100, 50%→~62, 0%→20."""
    ratio: float = max(0.0, min(good_pct, 1.0))
    return 20.0 + 80.0 * float(ratio**1.2)


def compute_quality(conn: sqlite3.Connection, min_docs: int = _MIN_DOCS) -> dict[str, Any]:
    """全库评估: 返回 {systems: [...], computed_at, meta} (不落盘). min_docs 测试面注入."""
    docs = conn.execute(
        "SELECT doc_id, metadata_json, canonical_path, LENGTH(body) AS blen, kind, updated_at FROM documents"
    ).fetchall()
    doc2sys = {d["doc_id"]: doc_system(d["metadata_json"], d["canonical_path"]) for d in docs}

    # FTS 可检索 (正文有 token)
    fts_ids = {r[0] for r in conn.execute(
        "SELECT doc_id FROM documents_fts WHERE body != ''").fetchall()}

    # 桥接/实体面: 实体体系 = 挂靠文档的主体系 (先建映射再算孤岛)
    doc_ents: Counter = Counter()
    ent_sys: dict[str, str] = {}
    for eid, did in conn.execute("SELECT entity_id, doc_id FROM kos_entity_docs"):
        doc_ents[did] += 1
        ent_sys.setdefault(eid, doc2sys.get(did, "(散件)"))

    linked: set[str] = set()
    for row in conn.execute("SELECT source_id, target_id FROM kos_relations"):
        linked.add(row["source_id"])
        linked.add(row["target_id"])

    sys_ents: dict[str, list[str]] = defaultdict(list)
    for eid, s in ent_sys.items():
        sys_ents[s].append(eid)

    # 洁净度: 残留章节标题实体 + 空 label 实体 (按体系)
    garbage_resid: Counter = Counter()
    empty_label: Counter = Counter()
    for eid, label, _etype in conn.execute(
        "SELECT entity_id, label, entity_type FROM kos_entities "
        "WHERE entity_id LIKE 'C:%' AND entity_type = 'Concept'"
    ):
        s = ent_sys.get(eid, "(散件)")
        if _SECTION_GARBAGE_RE.match(str(label or "")):
            garbage_resid[s] += 1
        if not str(label or "").strip():
            empty_label[s] += 1

    # 全库中位数 (归一基准)
    def _median(vals: list[float]) -> float:
        if not vals:
            return 0.0
        s = sorted(vals)
        return s[len(s) // 2]

    med_len = _median([d["blen"] or 0 for d in docs])
    med_tags = _median([_tag_len(d["metadata_json"]) for d in docs]) or 0.5
    med_ent = _median([doc_ents.get(d["doc_id"], 0) for d in docs])

    sys_docs: dict[str, list[Any]] = defaultdict(list)
    for d in docs:
        sys_docs[doc2sys[d["doc_id"]]].append(d)

    systems: list[dict[str, Any]] = []
    for sys_name, dlist in sys_docs.items():
        n = len(dlist)
        if sys_name == "(散件)" or n < min_docs:
            continue
        avg_len = sum(d["blen"] or 0 for d in dlist) / n
        thin = sum(1 for d in dlist if (d["blen"] or 0) < 50) / n
        has_tags = sum(1 for d in dlist if _tag_len(d["metadata_json"]) > 0) / n
        structured = sum(1 for d in dlist if (d["kind"] or "") in ("KnowledgeCard", "note")) / n
        avg_tags = sum(_tag_len(d["metadata_json"]) for d in dlist) / n
        avg_ents = sum(doc_ents.get(d["doc_id"], 0) for d in dlist) / n
        fts_ok = sum(1 for d in dlist if d["doc_id"] in fts_ids) / n
        e_total = len(sys_ents.get(sys_name, ()))
        island_pct = (sum(1 for e in sys_ents.get(sys_name, ()) if e not in linked) / e_total) if e_total else 1.0
        resid_pct = garbage_resid.get(sys_name, 0) / e_total if e_total else 1.0
        empty_pct = empty_label.get(sys_name, 0) / e_total if e_total else 1.0

        dims = {
            "density": 0.6 * _rel_to_median(avg_len, med_len) + 0.4 * _pct_score(1 - thin),
            "structure": 0.5 * _pct_score(has_tags) + 0.3 * _pct_score(structured)
                         + 0.2 * _rel_to_median(avg_tags, med_tags),
            "connectivity": 0.5 * _rel_to_median(avg_ents, med_ent) + 0.5 * _pct_score(1 - island_pct),
            "cleanliness": 0.5 * _pct_score(1 - min(resid_pct, 1)) + 0.5 * _pct_score(1 - min(empty_pct, 1)),
            "retrievability": _pct_score(fts_ok),
            "freshness": sum(_age_score(d["updated_at"]) for d in dlist) / n,
        }
        score = round(sum(dims[k] * w for k, w in _DIM_WEIGHTS.items()), 1)
        grade = "A" if score >= 85 else "B" if score >= 70 else "C" if score >= 55 else "D" if score >= 40 else "E"
        override_note = ""
        if sys_name in _GRADE_OVERRIDES:
            # 人工否决层: 算分之上的体系级强制降档 (LLM 视角审核判定的
            # 噪声体系, 算分维度拉不平 — 如 OCR 乱码档信噪比灾难).
            grade, override_note = _GRADE_OVERRIDES[sys_name]
        systems.append({
            "system": sys_name, "docs": n, "entities": e_total,
            "score": score, "grade": grade, "qf": GRADE_QF[grade],
            "dims": {k: round(v, 1) for k, v in dims.items()},
            **({"override": override_note} if override_note else {}),
        })

    systems.sort(key=lambda s: -s["score"])
    return {
        "computed_at": datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"),
        "total_docs": len(docs), "evaluated": len(systems),
        "min_docs": min_docs,
        "systems": systems,
    }


def _tag_len(mj: str | None) -> int:
    try:
        m = json.loads(mj or "{}")
    except Exception:
        return 0
    t = m.get("tags")
    return len(t) if isinstance(t, list) else 0


def run_quality_snapshot(conn: sqlite3.Connection, min_docs: int = _MIN_DOCS) -> dict[str, Any]:
    """评估 + 物化 kos_quality_system 快照表 (全量重建)."""
    report = compute_quality(conn, min_docs=min_docs)
    conn.execute("DROP TABLE IF EXISTS kos_quality_system")
    conn.execute(
        "CREATE TABLE kos_quality_system ("
        "system TEXT PRIMARY KEY, docs INTEGER, entities INTEGER, score REAL,"
        "grade TEXT, qf REAL, dims_json TEXT, computed_at TEXT)")
    for s in report["systems"]:
        conn.execute(
            "INSERT INTO kos_quality_system VALUES (?,?,?,?,?,?,?,?)",
            (s["system"], s["docs"], s["entities"], s["score"], s["grade"],
             s["qf"], json.dumps(s["dims"], ensure_ascii=False), report["computed_at"]))
    conn.commit()
    return report


def load_quality_factors(conn: sqlite3.Connection) -> dict[str, float]:
    """检索降权面: {system: qf}. 缺表/异常 → {} (调用方缺省 1.0, 失败安全向下)."""
    try:
        rows = conn.execute("SELECT system, qf FROM kos_quality_system").fetchall()
        return {r["system"]: float(r["qf"]) for r in rows}
    except sqlite3.Error:
        return {}
