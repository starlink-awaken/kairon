# ruff: noqa
"""kos withdraw: 按来源撤回文档.

三种撤回模式 (与 kos ingest 写入的 documents.source/canonical_path/zone 对应):
  --source <id>   按 documents.source 精确撤回 (独占, 不可与 --files/--zone 同用)
  --files <f...>  按文件撤回: 匹配 ingest --files 写入的 source=绝对路径,
                  以及 canonical_path 变体 kos::<zone>::<文件名>; 可与 --zone 联用收窄
  --zone <name>   按 zone 撤回该域全部文档

删除范围同步覆盖 documents / documents_fts / file_fingerprints 三张表,
提交后对 FTS 执行 optimize (参考 rebuild-fts 路径), 输出受影响行数与前后计数.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Any

from kos.config import get_artifact_path  # type: ignore[import-not-found]


def _canonical_candidates(file_arg: str, zone: str | None) -> list[str]:
    """ingest 可能写出的 canonical_path 变体: kos::<zone>::<name> / kos::default::<name>."""
    name = Path(file_arg).name
    zones = [zone] if zone else []
    if not zone or zone != "default":
        zones.append("default")
    seen: list[str] = []
    for z in zones:
        candidate = f"kos::{z}::{name}"
        if candidate not in seen:
            seen.append(candidate)
    return seen


def _collect_targets(
    conn: sqlite3.Connection,
    source: str | None = None,
    files: list[str] | None = None,
    zone: str | None = None,
) -> tuple[set[str], set[str]]:
    """返回 (doc_ids, canonical_paths) 待撤回集合."""
    doc_ids: set[str] = set()
    canonical_paths: set[str] = set()

    def _absorb(rows: list[sqlite3.Row]) -> None:
        for row in rows:
            doc_ids.add(row["doc_id"])
            if row["canonical_path"]:
                canonical_paths.add(row["canonical_path"])

    if source is not None:
        _absorb(conn.execute("SELECT doc_id, canonical_path FROM documents WHERE source = ?", (source,)).fetchall())
    elif files:
        for f in files:
            resolved = str(Path(f).expanduser().resolve())
            candidates = _canonical_candidates(f, zone)
            placeholders = ",".join("?" for _ in candidates)
            sql = (
                "SELECT doc_id, canonical_path FROM documents "
                f"WHERE source = ? OR canonical_path IN ({placeholders})"
            )
            params: list[Any] = [resolved, *candidates]
            _absorb(conn.execute(sql, params).fetchall())
    else:
        _absorb(conn.execute("SELECT doc_id, canonical_path FROM documents WHERE zone = ?", (zone,)).fetchall())

    return doc_ids, canonical_paths


def _cache_table_exists(conn: sqlite3.Connection) -> bool:
    """search_cache 表是否已建 (cache.py 懒建, 从未检索过则不存在)."""
    try:
        conn.execute("SELECT 1 FROM search_cache LIMIT 1")
        return True
    except sqlite3.Error:
        return False


def _purge_search_cache(conn: sqlite3.Connection, doc_ids: set[str]) -> int:
    """清除 payload 含已撤 doc_id 的 search_cache 条目 (L2 陈旧缓存, cache.py:342).

    substring 预筛 + JSON 精确确认: data JSON 的 results[].doc_id 命中任一已撤 id 即删.
    表不存在 (懒建, 从未跑过 hybrid/semantic 检索) 视为 0 条, 不报错.
    """
    if not doc_ids:
        return 0
    try:
        rows = conn.execute("SELECT key, data FROM search_cache").fetchall()
    except sqlite3.Error:
        return 0
    deleted = 0
    for row in rows:
        data = row["data"] or ""
        if not any(d in data for d in doc_ids):
            continue
        try:
            import json

            payload = json.loads(data)
            hit_ids = {
                str(item.get("doc_id"))
                for item in (payload or {}).get("results", [])
                if isinstance(item, dict) and item.get("doc_id") in doc_ids
            }
            if not hit_ids:
                continue
        except (ValueError, AttributeError):
            # JSON 解析失败但 substring 命中: 保守删除 (宁可多删缓存可重建, 不可漏删已撤内容)
            pass
        conn.execute("DELETE FROM search_cache WHERE key = ?", (row["key"],))
        deleted += 1
    return deleted


VECTOR_TABLE_NAME = "kos_documents"
CHECKPOINT_TABLE_NAME = "kos_build_checkpoint"


def _purge_vectors(db_path: Path, doc_ids: set[str]) -> dict[str, Any]:
    """删除已撤 doc_id 的 LanceDB 向量行 (semantic/__init__.py 的 vectors/ 目录).

    防御性: lancedb 未安装 / vectors 目录或表不存在 → 不阻断撤回, 返回状态说明.
    向量表与 checkpoint 表都按 doc_id 清, 防断点续传复活已撤向量.
    """
    status: dict[str, Any] = {"status": "skipped", "deleted_vector_rows": 0, "deleted_checkpoint_rows": 0}
    if not doc_ids:
        status["status"] = "no-targets"
        return status
    vectors_dir = db_path.parent / "vectors"
    if not vectors_dir.exists():
        status["status"] = "no-vector-store"
        return status
    try:
        import lancedb
    except ImportError:
        status["status"] = "lancedb-unavailable"
        return status
    try:
        db = lancedb.connect(str(vectors_dir))
        tables = [t for t in (db.table_names() if hasattr(db, "table_names") else db.list_tables())]
        id_list = list(doc_ids)
        for table in (VECTOR_TABLE_NAME, CHECKPOINT_TABLE_NAME):
            if table not in tables:
                continue
            tbl = db.open_table(table)
            before = tbl.count_rows()
            tbl.delete(f"doc_id IN ({','.join(repr(i) for i in id_list)})")
            after = tbl.count_rows()
            removed = int(before - after)
            if table == VECTOR_TABLE_NAME:
                status["deleted_vector_rows"] = removed
            else:
                status["deleted_checkpoint_rows"] = removed
        status["status"] = "ok"
    except Exception as exc:  # 向量清理失败不回滚文档撤回, 但必须留痕
        status["status"] = f"error: {type(exc).__name__}: {exc}"
    return status


def withdraw_command(args) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    source = getattr(args, "source", None)
    files = getattr(args, "files", None)
    zone = getattr(args, "zone", None)
    dry_run = bool(getattr(args, "dry_run", False))

    provided = [name for name, val in (("source", source), ("files", files), ("zone", zone)) if val]
    if not provided:
        print("错误: 请指定撤回范围 (--source/--files/--zone 至少一个)", file=sys.stderr)
        return {"ok": False, "error": "no withdraw scope provided"}
    if source and (files or zone):
        print("错误: --source 不能与 --files/--zone 同用", file=sys.stderr)
        return {"ok": False, "error": "--source is mutually exclusive with --files/--zone"}

    db_path = Path(str(get_artifact_path("retrievalDatabase")))
    if not db_path.exists():
        print(f"错误: retrieval database not found: {db_path} (先运行 kos ingest)", file=sys.stderr)
        return {"ok": False, "error": "retrieval database not found", "db": str(db_path)}

    mode = "source" if source else ("files" if files else "zone")
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        documents_before = conn.execute("SELECT count(*) FROM documents").fetchone()[0]
        doc_ids, canonical_paths = _collect_targets(conn, source=source, files=files, zone=zone)

        result: dict[str, Any] = {
            "ok": True,
            "mode": mode,
            "db": str(db_path),
            "matched": len(doc_ids),
            "documents_before": documents_before,
        }

        if dry_run:
            # 只读预检: 报告将清理的 search_cache / 向量行数 (不删)
            cache_rows = conn.execute("SELECT key, data FROM search_cache").fetchall() if _cache_table_exists(conn) else []
            stale_cache = sum(
                1 for r in cache_rows if any(d in (r["data"] or "") for d in doc_ids)
            ) if doc_ids else 0
            vec_status = (
                "would-purge" if (db_path.parent / "vectors").exists() else "no-vector-store"
            )
            result.update(
                {
                    "dry_run": True,
                    "deleted_documents": 0,
                    "deleted_fts_rows": 0,
                    "deleted_fingerprints": 0,
                    "stale_cache_rows_matched": stale_cache,
                    "vector_cleanup": {"status": vec_status, "matched_doc_ids": len(doc_ids)},
                    "documents_after": documents_before,
                }
            )
            print(
                f"[dry-run] withdraw mode={mode} matched={len(doc_ids)} "
                f"(stale cache rows={stale_cache}, vectors={vec_status}; documents {documents_before} 不变)"
            )
            return result

        deleted_documents = deleted_fts = deleted_fps = deleted_cache = 0
        vector_cleanup: dict[str, Any] = {"status": "skipped", "deleted_vector_rows": 0, "deleted_checkpoint_rows": 0}
        if doc_ids:
            doc_qmarks = ",".join("?" for _ in doc_ids)
            conn.execute("BEGIN")
            cur = conn.execute(f"DELETE FROM documents WHERE doc_id IN ({doc_qmarks})", tuple(doc_ids))
            deleted_documents = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            cur = conn.execute(f"DELETE FROM documents_fts WHERE doc_id IN ({doc_qmarks})", tuple(doc_ids))
            deleted_fts = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            if canonical_paths:
                fp_qmarks = ",".join("?" for _ in canonical_paths)
                cur = conn.execute(
                    f"DELETE FROM file_fingerprints WHERE canonical_path IN ({fp_qmarks})", tuple(canonical_paths)
                )
                deleted_fps = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            # search_cache 陈旧条目与文档删除同事务 (cache.py:342 的 L2 缓存)
            deleted_cache = _purge_search_cache(conn, doc_ids)
            conn.commit()
            # LanceDB 向量行按 doc_id 清理 (独立存储, 事务外, 失败不回滚文档撤回)
            vector_cleanup = _purge_vectors(db_path, doc_ids)
            # 受影响范围的 FTS 收尾: optimize 合并删掉的 posting list 段 (参考 rebuild-fts)
            conn.execute("INSERT INTO documents_fts(documents_fts) VALUES('optimize')")
            conn.commit()

        documents_after = conn.execute("SELECT count(*) FROM documents").fetchone()[0]
        result.update(
            {
                "deleted_documents": deleted_documents,
                "deleted_fts_rows": deleted_fts,
                "deleted_fingerprints": deleted_fps,
                "deleted_cache_rows": deleted_cache,
                "vector_cleanup": vector_cleanup,
                "documents_after": documents_after,
            }
        )
        print(
            f"withdraw mode={mode}: deleted {deleted_documents} documents "
            f"(fts {deleted_fts}, fingerprints {deleted_fps}, cache {deleted_cache}); "
            f"documents {documents_before} -> {documents_after}; "
            f"vectors: {vector_cleanup['status']} "
            f"(vec {vector_cleanup.get('deleted_vector_rows', 0)}, "
            f"ckpt {vector_cleanup.get('deleted_checkpoint_rows', 0)})"
        )
        return result
    finally:
        conn.close()
