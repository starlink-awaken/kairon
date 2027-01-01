#!/usr/bin/env python3
# ruff: noqa
"""
KOS Incremental Indexer — 增量索引服务

检测文件变更并增量更新 SQLite FTS5 + LanceDB 向量索引。

Usage:
    from kos.maintenance.indexer import IncrementalIndexer

    indexer = IncrementalIndexer()
    result = indexer.run()  # Run incremental update

    # Or via CLI:
    # kos index --incremental
    # kos index --watch     # continuous watching
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from kos.config import get_artifact_path
from kos.db import get_connection
from kos.indexer.pdf import extract_pdf, legacy_pdf_reason
from kos.tokenize import fts_text
from kos.semantic import _chunk_text


class IncrementalIndexer:
    """增量索引器。

    检测文件系统变更，仅对新增/变更的文档重新索引。
    使用 SHA-256 指纹对比判断文件是否变更。
    """

    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or get_artifact_path("retrievalDatabase")
        self.now = datetime.now().strftime("%Y%m%d%H%M%S")
        self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = get_connection(self.db_path)
        return self._conn

    # ── 核心 API ────────────────────────────────────────────

    def run(self, embed: bool = True, force_embed: bool = False) -> dict[str, Any]:
        """运行增量索引更新。

        Args:
            embed: 是否更新向量索引 (False 仅更新 FTS5)

        Returns:
            更新统计 dict。
        """
        t0 = time.time()
        # INC-20261215a: daemon 长期进程里 self.now 曾在 __init__ 一次性赋值 →
        # 每轮 stats.timestamp / last_indexed / absent_since 全部冻结为进程启动时间
        # (13 轮同值实证)。每轮刷新, 7 天宽限与时间戳语义才成立.
        self.now = datetime.now().strftime("%Y%m%d%H%M%S")
        stats = {
            "scanned": 0,
            "added": 0,
            "updated": 0,
            "removed": 0,
            "unchanged": 0,
            "errors": 0,
            "legacy_pdf_review": 0,
        }

        try:
            # 1. 获取所有域配置
            zones = self._get_zones()

            # 2. 扫描每个域的文件
            for zone_id, zone_config in zones.items():
                zone_stats = self._scan_zone(zone_id, zone_config)
                for k in stats:
                    stats[k] += zone_stats.get(k, 0)

            # 3. 清理已删除文档
            # INC-20261213a 空扫描守卫: zones 展开错误时 scanned=0, 若照常跑
            # cleanup 会把全库 7 天未更新的行误标 absent (事故实录: 29,700 行
            # 误标, 靠 absent_since 时间戳手工回滚). scanned=0 且库非空视为
            # zones 配置异常, 跳过 cleanup 并显式报错.
            _active_fps = self.conn.execute(
                "SELECT COUNT(*) FROM file_fingerprints WHERE absent_since IS NULL"
            ).fetchone()[0]
            if stats["scanned"] == 0 and _active_fps > 100:
                stats["cleanup_skipped"] = (  # type: ignore[reportArgumentType]
                    "empty-scan guard: scanned=0 with {} active fingerprints; "
                    "zones path expansion likely broken".format(_active_fps)
                )
                print(
                    "[indexer] ERROR: scanned 0 files but {} active fingerprints "
                    "exist; skipping absent-marking (check KOS_HOME / zone paths)".format(_active_fps),
                    file=sys.stderr,
                )
            else:
                stats["removed"] += self._cleanup_deleted()

            # 4. 更新向量索引 (如果启用). force_embed 回灌模式忽略 added/updated 触发.
            if embed and (force_embed or stats["added"] > 0 or stats["updated"] > 0):
                vector_stats = self._update_vector_index(full=force_embed)
                stats["vector"] = vector_stats  # type: ignore[reportArgumentType]

        except Exception as e:
            stats["errors"] += 1
            stats["error_msg"] = str(e)  # type: ignore[reportArgumentType]

        stats["elapsed_seconds"] = round(time.time() - t0, 1)  # type: ignore[reportArgumentType]
        stats["timestamp"] = self.now  # type: ignore[reportArgumentType]
        return stats

    # ── 域扫描 ──────────────────────────────────────────────

    def _get_zones(self) -> dict[str, dict]:
        """获取所有 indexable 域配置。"""
        from kos.config import get_workspace_manifest

        manifest = get_workspace_manifest()
        zones = manifest.get("zones", {})
        return {zid: zcfg for zid, zcfg in zones.items() if zcfg.get("indexable") and zcfg.get("authoritative")}

    def _scan_zone(self, zone_id: str, zone_config: dict) -> dict[str, int]:
        """扫描单个域的文件变更。"""
        stats = {"scanned": 0, "added": 0, "updated": 0, "removed": 0, "unchanged": 0, "errors": 0, "legacy_pdf_review": 0}

        # 获取扫描根目录
        scan_roots = zone_config.get("path", "")
        if not scan_roots:
            return stats

        scan_path = Path(scan_roots).expanduser().resolve()
        if not scan_path.exists():
            return stats

        # 获取文件模式
        file_patterns = zone_config.get("filePatterns", ["*.md", "*.txt", "*.json"])
        exclude_prefixes = zone_config.get("excludePrefixes", [])

        # 获取已索引文件的最后时间戳 (用于快速跳过)
        last_index = self.conn.execute(
            "SELECT MAX(last_indexed) FROM file_fingerprints WHERE zone = ?", (zone_id,)
        ).fetchone()
        last_index_ts = last_index[0] if last_index and last_index[0] else "20000101000000"

        # 扫描文件
        for root, dirs, files in os.walk(str(scan_path)):
            # 过滤排除目录
            dirs[:] = [
                d
                for d in dirs
                if not d.startswith(".") and not any(d == ep or d.startswith(ep + os.sep) for ep in exclude_prefixes)
            ]

            for fname in files:
                if fname.startswith("."):
                    continue

                # 检查文件模式
                if not any(self._match_pattern(fname, p) for p in file_patterns):
                    continue

                fpath = Path(root) / fname
                # INC-20261222b: 非常规文件守卫。pytest 夹具可能造出 *.md 的 FIFO
                # (实证: @管理域 21 个 0o10644), open() 读哈希会永久阻塞拖死整轮
                # daemon。只索引常规文件。
                try:
                    if not stat.S_ISREG(fpath.stat().st_mode):
                        continue
                except OSError:
                    continue
                rel_path = str(fpath.relative_to(scan_path))
                stats["scanned"] += 1

                try:
                    is_pdf = fpath.suffix.lower() == ".pdf"
                    strategy = "full_text"
                    if is_pdf:
                        canonical = f"kos::{zone_id}::{rel_path}"
                        doc_id = hashlib.sha1(canonical.encode()).hexdigest()
                        row = self.conn.execute(
                            "SELECT body, metadata_json FROM documents WHERE doc_id=? AND zone=? AND canonical_path=?",
                            (doc_id, zone_id, canonical),
                        ).fetchone()
                        if row and legacy_pdf_reason(row["body"], row["metadata_json"], fpath.name):
                            stats["legacy_pdf_review"] += 1
                            stats["unchanged"] += 1
                            continue
                        from kos.config import get_workspace_manifest
                        strategies = get_workspace_manifest().get("indexing", {}).get("indexingStrategies", {}).get(zone_id, {})
                        strategy = next((v for k, v in strategies.items() if rel_path.startswith(k)), strategies.get("default", "full_text"))
                        if strategy == "skip":
                            continue
                    # 快速检查: mtime 是否晚于上次索引
                    fmtime = datetime.fromtimestamp(fpath.stat().st_mtime).strftime("%Y%m%d%H%M%S")
                    existing_fp = self.conn.execute(
                        "SELECT sha256_hash, absent_since FROM file_fingerprints WHERE canonical_path = ?",
                        (f"kos::{zone_id}::{rel_path}",),
                    ).fetchone()
                    # INC-20261222c: mtime 快速路径只对已入库且未标记消失的行生效。
                    # 首轮中断重跑时, 未入库文件 mtime 早于 zone 级 MAX(last_indexed) 会被永久跳过
                    # (实证: @管理域 07-存储 973 篇全漏); 标记消失后重现的文件即使旧 mtime 也必须走更新。
                    if not is_pdf and existing_fp and existing_fp["absent_since"] is None and fmtime <= last_index_ts:
                        # 文件未修改，跳过
                        stats["unchanged"] += 1
                        continue

                    # 计算文件指纹
                    fhash = (f"{fmtime}_{fpath.stat().st_size}" if is_pdf and strategy == "filename_only" else self._compute_hash(fpath))

                    # 检查是否已索引
                    existing = existing_fp

                    if not existing:
                        # 新增文档
                        if is_pdf:
                            self._index_document(fpath, zone_id, rel_path, fhash, fmtime, strategy=strategy)
                        else:
                            self._index_document(fpath, zone_id, rel_path, fhash, fmtime)
                        stats["added"] += 1
                    elif existing["sha256_hash"] != fhash or existing["absent_since"] is not None:
                        # 文档变更
                        if is_pdf:
                            self._update_document(fpath, zone_id, rel_path, fhash, fmtime, strategy=strategy)
                        else:
                            self._update_document(fpath, zone_id, rel_path, fhash, fmtime)
                        stats["updated"] += 1
                    else:
                        stats["unchanged"] += 1

                except Exception as e:
                    stats["errors"] += 1
                    if stats["errors"] <= 3:
                        print(f"  Error indexing {fpath}: {e}", file=sys.stderr)

        return stats

    def _index_document(self, fpath: Path, zone_id: str, rel_path: str, fhash: str, fmtime: str, *, strategy: str = "full_text"):
        """索引新文档。"""
        canonical = f"kos::{zone_id}::{rel_path}"
        doc_id = hashlib.sha1(canonical.encode()).hexdigest()

        # 提取文本
        meta = {"source_path": str(fpath)}
        if fpath.suffix.lower() == ".pdf":
            extraction = extract_pdf(fpath, filename_only=strategy == "filename_only")
            text = extraction.require_text()
            if strategy != "filename_only" and (fhash == "ERROR" or self._compute_hash(fpath) != fhash):
                raise ValueError("PDF fingerprint unavailable or changed during extraction")
            title = extraction.title
            meta["extraction_status"] = extraction.status
        else:
            text = self._extract_text(fpath)
            if not text.strip():
                return
            title = self._extract_title(text, fpath.stem)
        body = text[:8000]

        # 插入 FTS5
        self.conn.execute("DELETE FROM documents WHERE doc_id=?", (doc_id,))
        self.conn.execute("DELETE FROM documents_fts WHERE doc_id=?", (doc_id,))
        self.conn.execute(
            """INSERT INTO documents VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                doc_id,
                title,
                "note",
                zone_id,
                "active",
                "auto-index",
                "",
                self.now,
                self.now,
                "working",
                "active",
                "pending",
                "1.0",
                canonical,
                str(fpath),
                "managed",
                json.dumps(meta),
                body,
                len(body.encode("utf-8")),
                fmtime,
            ),
        )
        self.conn.execute(
            "INSERT INTO documents_fts (doc_id,title,body,tags,canonical_path) VALUES (?,?,?,?,?)",
            (doc_id, fts_text(title), fts_text(body), "", canonical),
        )

        # 记录指纹
        self.conn.execute(
            "INSERT OR REPLACE INTO file_fingerprints VALUES (?,?,?,?,?,?,?,?)",
            (canonical, zone_id, fhash, len(body.encode("utf-8")), fmtime, self.now, None, fpath.suffix),
        )
        self.conn.commit()

    def _update_document(self, fpath: Path, zone_id: str, rel_path: str, fhash: str, fmtime: str, *, strategy: str = "full_text"):
        """更新已索引文档。"""
        canonical = f"kos::{zone_id}::{rel_path}"
        doc_id = hashlib.sha1(canonical.encode()).hexdigest()

        # 提取文本
        meta = {"source_path": str(fpath)}
        if fpath.suffix.lower() == ".pdf":
            extraction = extract_pdf(fpath, filename_only=strategy == "filename_only")
            text = extraction.require_text()
            if strategy != "filename_only" and (fhash == "ERROR" or self._compute_hash(fpath) != fhash):
                raise ValueError("PDF fingerprint unavailable or changed during extraction")
            title = extraction.title
            meta["extraction_status"] = extraction.status
        else:
            text = self._extract_text(fpath)
            if not text.strip():
                return
            title = self._extract_title(text, fpath.stem)
        body = text[:8000]

        # 更新 FTS5
        self.conn.execute("DELETE FROM documents WHERE doc_id=?", (doc_id,))
        self.conn.execute("DELETE FROM documents_fts WHERE doc_id=?", (doc_id,))
        self.conn.execute(
            """INSERT INTO documents VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                doc_id,
                title,
                "note",
                zone_id,
                "active",
                "auto-index",
                "",
                self.now,
                self.now,
                "working",
                "active",
                "pending",
                "1.0",
                canonical,
                str(fpath),
                "managed",
                json.dumps(meta),
                body,
                len(body.encode("utf-8")),
                fmtime,
            ),
        )
        self.conn.execute(
            "INSERT INTO documents_fts (doc_id,title,body,tags,canonical_path) VALUES (?,?,?,?,?)",
            (doc_id, fts_text(title), fts_text(body), "", canonical),
        )

        # 更新指纹
        self.conn.execute(
            """UPDATE file_fingerprints SET sha256_hash=?, file_size=?, file_mtime=?,
               last_indexed=?, absent_since=NULL WHERE canonical_path=?""",
            (fhash, len(body.encode("utf-8")), fmtime, self.now, canonical),
        )
        self.conn.commit()

    # ── 向量索引更新 ───────────────────────────────────────

    def _update_vector_index(self, full: bool = False) -> dict[str, int]:
        """更新向量索引.

        Args:
            full: True=回灌全量 (LIMIT 5000, 忽略时间窗口, 历史文档回灌);
                  False=最近1小时增量 (默认).

        增量更新必须同时满足模型、物理维度和覆盖元数据一致。对已更新文档先删旧向量
        再写新向量，避免同一文档的旧 chunk 长期累积。
        """
        stats = {"embedded": 0, "errors": 0}

        try:
            from kos.semantic import _embed_texts, _write_embed_meta, embed_meta_matches

            # 获取需要向量化的文档 (full=回灌全量; 默认=最近增量)
            if full:
                docs = self.conn.execute(
                    "SELECT doc_id, title, body FROM documents WHERE body != '' ORDER BY updated_at DESC LIMIT 5000"
                ).fetchall()
            else:
                docs = self.conn.execute("""
                    SELECT doc_id, title, body FROM documents
                    WHERE updated_at >= strftime('%Y%m%d%H%M%S', 'now', '-1 hour')
                    AND body != ''
                    LIMIT 100
                """).fetchall()

            if not docs:
                return stats

            lancedb_dir = Path(self.db_path).parent / "vectors"
            import lancedb

            db = lancedb.connect(str(lancedb_dir))
            try:
                existing_table = db.open_table("kos_documents")
            except Exception:
                existing_table = None

            if existing_table is not None and not embed_meta_matches():
                raise ValueError(
                    "embedding metadata or vector dimension mismatch; rebuild required before incremental embedding"
                )

            all_texts = []
            all_doc_ids = []
            all_chunk_indices = []

            for d in docs:
                text = f"{d['title'] or ''}\n{d['body'] or ''}"
                chunks = _chunk_text(text)
                if not chunks:
                    chunks = [d["title"] or ""]
                for chunk_idx, chunk in enumerate(chunks):
                    all_texts.append(chunk[:2000])
                    all_doc_ids.append(d["doc_id"])
                    all_chunk_indices.append(chunk_idx)

            if not all_texts:
                return stats

            # 本地嵌入
            embeddings = _embed_texts(all_texts, task="document")

            # The embedding gateway may return a short batch without raising.
            # Never delete the old rows unless every requested chunk has a
            # corresponding vector.  A partial response must fail closed so a
            # transient gateway defect cannot turn an upsert into data loss.
            if len(embeddings) != len(all_texts):
                raise ValueError(
                    f"embedding batch incomplete: expected={len(all_texts)} received={len(embeddings)}; "
                    "refusing partial vector replacement"
                )

            # 存储到 LanceDB
            table_data = []
            dimensions = set()
            for i, doc_id in enumerate(all_doc_ids):
                if i < len(embeddings) and embeddings[i]:
                    vector = embeddings[i]
                    dimensions.add(len(vector))
                    table_data.append(
                        {
                            "vector": vector,
                            "doc_id": doc_id,
                            "chunk_idx": all_chunk_indices[i],
                        }
                    )

            if not table_data:
                return stats
            if len(dimensions) != 1:
                raise ValueError(f"embedding batch has inconsistent dimensions: {sorted(dimensions)}")

            actual_dim = next(iter(dimensions))
            if existing_table is None:
                db.create_table("kos_documents", table_data, mode="overwrite")
            else:
                existing_dim = getattr(existing_table.schema.field("vector").type, "list_size", None)
                if existing_dim is not None and existing_dim != actual_dim:
                    raise ValueError(
                        f"vector dimension mismatch: existing={existing_dim}, incoming={actual_dim}; "
                        "rebuild required before incremental embedding"
                    )

                affected_doc_ids = sorted({str(doc_id) for doc_id in all_doc_ids})
                quoted_ids = ", ".join(f"'{doc_id}'" for doc_id in affected_doc_ids)
                existing_table.delete(f"doc_id IN ({quoted_ids})")
                existing_table.add(table_data)

            # 增量写入后同步覆盖元数据，避免下一轮把正常增量误判为漂移。
            table = db.open_table("kos_documents")
            _write_embed_meta(table.count_rows())
            stats["embedded"] = len(table_data)

        except Exception as e:
            stats["errors"] += 1
            stats["error_msg"] = str(e)  # type: ignore[reportArgumentType]

        return stats

    # ── 清理 ────────────────────────────────────────────────

    def _cleanup_deleted(self) -> int:
        """清理已删除文档的索引。

        INC-20261213d 根因修复 (独立复核方发现): 旧逻辑只按 last_indexed>7天
        标记 absent, 从不真查文件存在性 ("简化处理"); 而 mtime 快速跳过与
        指纹相同两条路径均不刷新 last_indexed —— 静态库上全员落入 7 天+
        候选, 大规模误标是旧逻辑的必然 (2026-12-13 事故只是让它暴露).

        新逻辑:
        - 真做 Path.exists() 检查: 文件存在 → 刷新 last_indexed (时间戳不再
          腐化); 文件不存在 且 超 7 天宽限 → 标 absent.
        - zone 未在 manifest 配置的行 (如历史 zone) 跳过, 不标不刷.
        - INC-20261213b 比例防线后置: 标记完成后 removed > active 50% 视为
          源大面积失联 (zone 根解析错/unmount 时 exists 全 False), 回滚本次
          全部标记并报错.
        """
        from kos.config import get_workspace_manifest

        zones = get_workspace_manifest().get("zones", {})
        zone_roots: dict[str, Path] = {}
        for zid, zcfg in zones.items():
            p = zcfg.get("path", "")
            if p:
                zone_roots[zid] = Path(str(p)).expanduser()

        rows = self.conn.execute(
            "SELECT canonical_path, last_indexed FROM file_fingerprints WHERE absent_since IS NULL"
        ).fetchall()
        _active = len(rows)

        removed = 0
        refreshed = 0
        now = datetime.now()
        for row in rows:
            canonical = row["canonical_path"]
            parts = canonical.split("::", 2)  # kos::zone::rel
            if len(parts) < 3:
                continue
            _, zone_id, rel_path = parts
            root = zone_roots.get(zone_id)
            if root is None:
                continue  # zone 未配置 (历史 zone/误扫残留) — 不标 absent
            fpath = root / rel_path
            if fpath.exists():
                self.conn.execute(
                    "UPDATE file_fingerprints SET last_indexed=? WHERE canonical_path=?",
                    (self.now, canonical),
                )
                refreshed += 1
                continue
            try:
                last = datetime.strptime(row["last_indexed"] or "19700101000000", "%Y%m%d%H%M%S")
            except ValueError:
                continue
            if (now - last).days > 7:
                self.conn.execute(
                    "UPDATE file_fingerprints SET absent_since=? WHERE canonical_path=?",
                    (self.now, canonical),
                )
                removed += 1

        # INC-20261213b 后置比例防线: 半库消失是事故不是常态.
        if _active > 100 and removed * 2 > _active:
            self.conn.execute(
                "UPDATE file_fingerprints SET absent_since=NULL WHERE absent_since=?",
                (self.now,),
            )
            self.conn.commit()
            print(
                "[indexer] ERROR: would mark {} absent (>50% of {} active); "
                "rolled back — source likely unavailable".format(removed, _active),
                file=sys.stderr,
            )
            return 0

        self.conn.commit()
        return removed

    # ── 工具方法 ────────────────────────────────────────────

    @staticmethod
    def _compute_hash(file_path: Path) -> str:
        """计算文件 SHA-256 指纹 (前 64KB + 文件大小)。"""
        h = hashlib.sha256()
        try:
            with open(file_path, "rb") as f:
                h.update(f.read(65536))
        except Exception:
            return "ERROR"
        h.update(str(file_path.stat().st_size).encode())
        return h.hexdigest()

    @staticmethod
    def _match_pattern(filename: str, pattern: str) -> bool:
        """简单的 glob 匹配。"""
        import fnmatch

        return fnmatch.fnmatch(filename, pattern) or fnmatch.fnmatch(filename.lower(), pattern.lower())

    @staticmethod
    def _extract_text(fpath: Path) -> str:
        """从文件提取文本。"""
        if fpath.suffix.lower() == ".pdf":
            return extract_pdf(fpath).require_text()
        try:
            if fpath.suffix.lower() in (".md", ".txt", ".markdown", ".mdx"):
                return fpath.read_text(encoding="utf-8")[:8000]
            elif fpath.suffix.lower() == ".json":
                data = json.loads(fpath.read_text(encoding="utf-8"))
                return json.dumps(data, ensure_ascii=False)[:8000]
            else:
                return fpath.read_text(encoding="utf-8", errors="ignore")[:8000]
        except Exception:
            return ""

    @staticmethod
    def _extract_title(text: str, fallback: str) -> str:
        """从文本提取标题。"""
        import re

        m = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
        if m:
            return m.group(1).strip()
        return fallback

    def close(self):
        """关闭数据库连接。"""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


# ── CLI 入口 ──────────────────────────────────────────────


def main():
    import argparse

    parser = argparse.ArgumentParser(description="KOS Incremental Indexer")
    parser.add_argument("--no-embed", action="store_true", help="Skip vector index update")
    parser.add_argument("--daemon", action="store_true", help="Run as daemon (loop until killed)")
    parser.add_argument("--interval", type=int, default=300, help="Daemon loop interval seconds (default 300)")
    parser.add_argument(
        "--full-embed", action="store_true", help="Force embed all docs (backfill, ignores added/updated trigger)"
    )
    args = parser.parse_args()

    indexer = IncrementalIndexer()
    if args.daemon:
        # 守护模式: 循环 run 直到被 kill. daemon.py DAEMONS["indexer"] 传 --daemon 依赖此模式.
        while True:
            try:
                result = indexer.run(embed=not args.no_embed, force_embed=args.full_embed)
                print(json.dumps(result, ensure_ascii=False), flush=True)
            except Exception as e:  # noqa: BLE001
                print(json.dumps({"error": str(e)}), flush=True)
            time.sleep(args.interval)
    else:
        result = indexer.run(embed=not args.no_embed, force_embed=args.full_embed)
        indexer.close()
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
