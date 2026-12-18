"""kos quality — 体系质量评估 CLI (QAS-v1)."""

from __future__ import annotations

import argparse
import json
import sqlite3
from typing import Any

from kos.config import get_artifact_path


def quality_command(args: argparse.Namespace) -> int:
    """体系质量评估: 默认物化快照 (检索降权生效), --report 只读打印."""
    from kos.quality import compute_quality, run_quality_snapshot

    conn = sqlite3.connect(str(get_artifact_path("retrievalDatabase")))
    conn.row_factory = sqlite3.Row
    try:
        if args.report:
            report = compute_quality(conn)
        else:
            report = run_quality_snapshot(conn)
    finally:
        conn.close()

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print(f"体系质量评估 (QAS-v1) — 共 {report['total_docs']} 篇, "
          f"评卷 {report['evaluated']} 个体系 (≥{report['min_docs']} 篇), "
          f"{'只读报告' if args.report else '快照已物化 → 检索降权已生效'}")
    print(f"{'档':<3}{'综合':>6} {'qf':<5}{'篇数':>6}{'实体':>6}  体系")
    for s in report["systems"]:
        print(f"{s['grade']:<3}{s['score']:>6.1f} {s['qf']:<5}{s['docs']:>6}{s['entities']:>6}  {s['system']}")
    grades: dict[str, int] = {}
    for s in report["systems"]:
        grades[s["grade"]] = grades.get(s["grade"], 0) + 1
    print(f"档位分布: {dict(sorted(grades.items()))}")
    return 0


def register(sub: Any) -> None:
    p = sub.add_parser(
        "quality", help="体系质量评估 (QAS-v1): 五维打分 + 检索降权快照")
    p.add_argument("--report", action="store_true",
                   help="只读报告 (不写快照表, 不影响检索)")
    p.add_argument("--json", action="store_true", help="JSON 机器面输出")
    p.set_defaults(func=quality_command)
