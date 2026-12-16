"""kos 检索质量评估集 (2026-12-16).

真实 query × 期望命中, 防检索质量回归。锚点用 title 断言 (doc_id 是内容
hash, 文档重写即漂移; title 稳定且人可读)。

默认跳过 (不动 CI/无库环境): 带 KOS_EVAL_LIVE=1 跑真评估::

    KOS_EVAL_LIVE=1 uv run pytest packages/kos/tests/test_search_eval_set.py -v

背景 (2026-12-16 两臂对比实测):
- 语义臂对实体/年份/主题词类查询显著优 (车辆保险题 FTS 全是数字碰撞垃圾);
- 长问句专名类 (如「Bark 告警通道」) 库内无答案文档属数据面缺口, 不入集;
- 本轮修复: RRF 同 doc 多 chunk 只计臂内最高位一次 + 语义臂 doc/title 两级
  折叠 — D1/D2 是其行为守恒断言。
"""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("KOS_EVAL_LIVE"),
    reason="评估集需生产库: KOS_EVAL_LIVE=1 时运行",
)

# (query, 期望出现在 hybrid top10 的 title 子串, 备注)
EVAL_CASES: list[tuple[str, str, str]] = [
    (
        "家庭车辆 2026-2027 年度投保了哪些保险？",
        "理想i6车辆保险 — 2026-2027年度",
        "语义臂完胜案例: FTS 命中年份词碰撞垃圾",
    ),
    (
        "快照 回滚",
        "快照",
        "同名系列文档五连曾占满 top10 (V1 数字快照×5)",
    ),
    (
        "数据治理",
        "治理",
        "短词 FTS 主场: OMO 债务治理应命中",
    ),
    (
        "家庭健康",
        "",
        "订阅主题词: 只验多样性与规模, 不锚具体文档",
    ),
    (
        "孩子教育",
        "",
        "订阅主题词: 只验多样性与规模, 不锚具体文档",
    ),
    (
        "SSOT 本体模型",
        "",
        "本体域词: 只验多样性与规模",
    ),
]


def _engine():
    os.environ.setdefault("KOS_HOME", os.path.expanduser("~/Workspace/data/kos"))
    from kos.hybrid_search import HybridSearchEngine

    return HybridSearchEngine()


@pytest.mark.parametrize("query,anchor,note", EVAL_CASES, ids=[c[0][:12] for c in EVAL_CASES])
def test_eval_hybrid_top10(query: str, anchor: str, note: str):
    e = _engine()
    r = e.search(query, mode="hybrid", limit=10, use_cache=False)
    results = r.get("results") or []
    # D2 多样性守恒: top10 不允许重复 title (doc/title 两级折叠的行为不变量)
    titles = [x.get("title", "") for x in results]
    assert len(titles) == len(set(titles)), f"top10 出现重复 title: {titles}"
    assert len(results) >= 5, f"命中过少 ({len(results)}): {[t[:16] for t in titles]}"
    if anchor:
        hit = any(anchor in t for t in titles)
        assert hit, f"期望锚点「{anchor}」未进 top10 ({note}): {[t[:20] for t in titles]}"


def test_eval_semantic_no_dup_title():
    """语义臂单模式输出同样不允许重复 title (折叠层在臂内, 不在融合层)."""
    e = _engine()
    r = e.search("快照 回滚", mode="semantic", limit=10, use_cache=False)
    titles = [x.get("title", "") for x in (r.get("results") or [])]
    assert len(titles) == len(set(titles)), f"语义臂重复 title: {titles}"
