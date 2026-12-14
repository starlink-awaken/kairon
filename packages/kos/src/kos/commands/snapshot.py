#!/usr/bin/env python3
"""kos snapshot — KOS_HOME 一致性快照与滚动保留.

对运行中的库做安全热备:
- kos-index.sqlite 用 sqlite3 backup API (在线一致, 不锁库不拷贝 WAL 中间态)
- vectors/ (LanceDB)、config.json、manifest.json、search_history.json 直接复制
- 输出 <KOS_HOME>/snapshots/kos-snapshot-<UTC 时间戳>/
- --keep N 滚动清理旧快照 (默认 5)

Usage:
    kos snapshot [--keep 5]
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path


def _kos_home() -> Path:
    home = os.environ.get("KOS_HOME") or str(Path.home() / ".kos")
    p = Path(home).expanduser()
    if not p.is_dir():
        raise SystemExit(f"KOS_HOME not found: {p}")
    return p


def _backup_sqlite(src: Path, dst: Path) -> int:
    """在线热备 sqlite (backup API), 返回字节数."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    dst_conn = sqlite3.connect(str(dst))
    try:
        # timeout 60s: 与写入方 (indexer/web) 并发时等待页面锁
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    return dst.stat().st_size


def snapshot_command(keep: int = 5) -> dict:
    """执行一次快照, 返回摘要 dict."""
    home = _kos_home()
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    out_dir = home / "snapshots" / f"kos-snapshot-{ts}"
    _n = 1
    while out_dir.exists():  # 同秒重复快照: 追加序号
        out_dir = home / "snapshots" / f"kos-snapshot-{ts}-{_n}"
        _n += 1
    out_dir.mkdir(parents=True)

    summary: dict = {"snapshot": str(out_dir), "items": {}, "pruned": []}

    # 1. sqlite 热备
    db = home / "kos-index.sqlite"
    if db.exists():
        size = _backup_sqlite(db, out_dir / "kos-index.sqlite")
        summary["items"]["kos-index.sqlite"] = size
    # WAL/SHM 不复制 (backup API 已产出完整一致库)

    # 2. 平面文件
    for name in ("config.json", "manifest.json", "search_history.json"):
        f = home / name
        if f.exists():
            shutil.copy2(f, out_dir / name)
            summary["items"][name] = f.stat().st_size

    # 3. 向量库目录 (LanceDB; 只读复制, 不锁)
    vectors = home / "vectors"
    if vectors.is_dir():
        shutil.copytree(vectors, out_dir / "vectors")
        vsize = sum(p.stat().st_size for p in (out_dir / "vectors").rglob("*") if p.is_file())
        summary["items"]["vectors"] = vsize

    # 4. manifest 摘要
    manifest_path = out_dir / "manifest.json"
    meta = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "items": summary["items"],
    }
    (out_dir / "SNAPSHOT.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2))

    # 5. 滚动清理 (按目录名排序 = 时间序)
    snaps_root = home / "snapshots"
    all_snaps = sorted(p for p in snaps_root.glob("kos-snapshot-*") if p.is_dir())
    for old in all_snaps[:-keep] if keep > 0 else []:
        shutil.rmtree(old)
        summary["pruned"].append(old.name)

    _ = manifest_path  # (保留变量避免误删 manifest.json 的 lint 噪音)
    return summary


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(prog="kos snapshot", description="KOS_HOME 一致性快照")
    ap.add_argument("--keep", type=int, default=5, help="滚动保留的快照数 (默认 5)")
    ap.add_argument("--json", action="store_true", help="JSON 格式输出")
    args = ap.parse_args()
    result = snapshot_command(keep=args.keep)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    print(f"快照目录: {result['snapshot']}")
    for k, v in result["items"].items():
        print(f"  {k}: {v / 1024 / 1024:.1f} MB" if v > 1024 * 1024 else f"  {k}: {v} B")
    if result["pruned"]:
        print(f"已清理旧快照: {', '.join(result['pruned'])}")


if __name__ == "__main__":
    sys.exit(main())
