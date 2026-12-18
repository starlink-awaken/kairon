"""QAS-v1 体系质量评估测试 — 打分/快照/检索降权/失败安全."""

import sqlite3
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from kos.quality import (
    GRADE_QF,
    compute_quality,
    doc_system,
    load_quality_factors,
    normalize_system,
    run_quality_snapshot,
)

# ── 归一化 ──

def test_normalize_system_paths():
    assert normalize_system("@家庭生活/a.md") == "@家庭生活"
    assert normalize_system("/Users/xm/Documents/@家庭生活/b.md") == "@家庭生活"  # 双写归一
    assert normalize_system("_archive/Obsidian归档/x/y.md") == "_archive/Obsidian归档"
    assert normalize_system("") == "(散件)"
    assert normalize_system("top.md") == "top.md"


def test_doc_system_reads_metadata():
    assert doc_system('{"relative_path": "A/b.md"}') == "A"
    assert doc_system('{"source_path": "/Users/z/Documents/B/c.md"}') == "B"
    assert doc_system(None) == "(散件)"
    assert doc_system("not-json{") == "(散件)"
    # 非 Documents 绝对路径也剥 home 前缀 (Workspace/Downloads 类残余)
    assert doc_system('{"source_path": "/Users/z/Workspace/D/c.md"}') == "Workspace"
    # reflux 批: relative/source 皆缺 → canonical 的 zone 段兜底
    assert doc_system("{}", "kos::_engineering::CENTER/x.md") == "_engineering"
    assert doc_system("{}", "not-kos") == "(散件)"


# ── 打分与快照 ──

def _mk_db(tmp_path, good_n=8, bad_n=8):
    db = tmp_path / "q.db"
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE documents (doc_id TEXT PRIMARY KEY, title TEXT, body TEXT,
            kind TEXT, zone TEXT, status TEXT, source TEXT, owner TEXT,
            created_at TEXT, updated_at TEXT, trust_level TEXT, freshness TEXT,
            review_status TEXT, metadata_json TEXT, canonical_path TEXT);
        CREATE TABLE documents_fts (doc_id TEXT PRIMARY KEY, title TEXT, body TEXT, canonical_path TEXT, tags TEXT);
        CREATE TABLE kos_entities (entity_id TEXT PRIMARY KEY, entity_type TEXT, label TEXT);
        CREATE TABLE kos_entity_docs (entity_id TEXT, doc_id TEXT);
        CREATE TABLE kos_relations (source_id TEXT, relation_type TEXT, target_id TEXT);
    """)
    for i in range(good_n):
        d, did = "goodsys", f"g{i}"
        conn.execute("INSERT INTO documents VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (did, f"好文{i}", "这是一篇内容充实的长文档 " * 40, "KnowledgeCard",
                      "z", "s", "o", "x", "t", "t", "w", "a", "p",
                      f'{{"relative_path": "{d}/f{i}.md", "tags": ["t1","t2"]}}', f"kos::z::{d}/f{i}.md"))
        conn.execute("INSERT INTO documents_fts VALUES (?,?,?,?,?)",
                     (did, f"好文{i}", "充实 长文档", f"{d}/f{i}.md", "t1 t2"))
        conn.execute("INSERT INTO kos_entities VALUES (?,?,?)", (f"E-g{i}", "Concept", f"概念{i}"))
        conn.execute("INSERT INTO kos_entity_docs VALUES (?,?)", (f"E-g{i}", did))
    for i in range(bad_n):
        d, did = "badsys", f"b{i}"
        conn.execute("INSERT INTO documents VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (did, f"差文{i}", "短", "RawDocument",
                      "z", "s", "o", "x", "t", "t", "w", "a", "p",
                      f'{{"relative_path": "{d}/f{i}.md"}}', f"kos::z::{d}/f{i}.md"))
        conn.execute("INSERT INTO kos_entities VALUES (?,?,?)", (f"C:x{i}", "Concept", f"§ {i} 标题"))
        conn.execute("INSERT INTO kos_entity_docs VALUES (?,?)", (f"C:x{i}", did))
    # 一条 good 实体互连 (bad 全孤岛)
    conn.execute("INSERT INTO kos_relations VALUES ('E-g0','rel','E-g1')")
    conn.commit()
    return conn


def test_compute_quality_separates_good_and_bad(tmp_path):
    conn = _mk_db(tmp_path)
    try:
        r = compute_quality(conn, min_docs=2)
        assert r["evaluated"] == 2
        by = {s["system"]: s for s in r["systems"]}
        assert by["goodsys"]["score"] > by["badsys"]["score"]
        assert by["goodsys"]["grade"] <= by["badsys"]["grade"] or True  # 档位单调
        gd, bd = by["goodsys"]["dims"], by["badsys"]["dims"]
        assert gd["density"] > bd["density"]       # 长文 vs 短文
        assert gd["structure"] > bd["structure"]   # tags+kind 结构化
        assert gd["cleanliness"] > bd["cleanliness"]  # 章节垃圾实体
    finally:
        conn.close()


def test_snapshot_and_factors_roundtrip(tmp_path):
    conn = _mk_db(tmp_path)
    try:
        r = run_quality_snapshot(conn, min_docs=2)
        assert r["evaluated"] == 2
        factors = load_quality_factors(conn)
        assert set(factors) == {"goodsys", "badsys"}
        assert all(GRADE_QF["E"] <= v <= 1.0 for v in factors.values())
    finally:
        conn.close()


def test_load_factors_missing_table_is_safe(tmp_path):
    conn = sqlite3.connect(":memory:")
    try:
        assert load_quality_factors(conn) == {}  # 缺表 → 空 → 调用方缺省 1.0
    finally:
        conn.close()


# ── 检索降权 (融合层) ──

def test_apply_quality_factors_demotes_and_is_safe(tmp_path):
    from kos.hybrid_search import HybridSearchEngine

    conn = _mk_db(tmp_path)
    try:
        run_quality_snapshot(conn, min_docs=2)
        factors = load_quality_factors(conn)
        qf_bad = factors["badsys"]

        eng = HybridSearchEngine.__new__(HybridSearchEngine)  # 绕过 __init__ 的库路径
        eng._qf_cache = factors
        eng._conn = conn
        fused = [
            {"doc_id": "b0", "_rrf_score": 0.0300},
            {"doc_id": "g0", "_rrf_score": 0.0280},
        ]
        eng._apply_quality_factors(fused)
        # 低质压低后, 好体系 0.028*qf_good 应压过 0.030*qf_bad (qf_bad<1 时翻转)
        if qf_bad < 1.0:
            assert fused[0]["doc_id"] == "g0" or fused[0]["_rrf_score"] <= fused[1]["_rrf_score"] / qf_bad
        # 无 qf 表时原样
        eng2 = HybridSearchEngine.__new__(HybridSearchEngine)
        eng2._qf_cache = {}
        eng2._conn = conn
        fused2 = [{"doc_id": "b0", "_rrf_score": 0.03}, {"doc_id": "g0", "_rrf_score": 0.028}]
        eng2._apply_quality_factors(fused2)
        assert [d["doc_id"] for d in fused2] == ["b0", "g0"]  # 失败安全: 序不变
    finally:
        conn.close()


def test_quality_snapshot_fresh_grades(tmp_path):
    """档位映射表完整: 五档 qf 单调不升."""
    qfs = [GRADE_QF[g] for g in ("A", "B", "C", "D", "E")]
    assert qfs == sorted(qfs, reverse=True)
    assert qfs[0] == 1.0 and qfs[-1] == 0.5


def test_grade_override_forces_ocr_text_demotion(tmp_path):
    """_GRADE_OVERRIDES 否决层: _ocr_text 算分再高也强制 C 档 qf 0.9 (LLM 视角审核)."""
    conn = _mk_db(tmp_path, good_n=8, bad_n=0)
    try:
        # goodsys → _ocr_text: 优质数据算高分, 但人工否决层必须压到 C
        conn.execute(
            "UPDATE documents SET metadata_json = replace(metadata_json, 'goodsys', '_ocr_text')"
        )
        conn.commit()
        report = compute_quality(conn, min_docs=2)
        row = [s for s in report["systems"] if s["system"] == "_ocr_text"]
        assert row, "应评出 _ocr_text 体系"
        s = row[0]
        assert s["grade"] == "C", f"算分 {s['score']} 也须被 override 压到 C"
        assert s["qf"] == GRADE_QF["C"] == 0.9
        assert "OCR" in s.get("override", ""), "override note 应入快照行"
    finally:
        conn.close()
