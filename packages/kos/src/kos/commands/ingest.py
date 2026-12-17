# ruff: noqa
"""KOS bulk ingest command."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sys

from kos.tokenize import tokenize_cn
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from kos.eidos import validate_object, KnowledgeCard, Fact, OntologyNode  # type: ignore[import-not-found]
from kos.meta_types import infer_meta_type  # type: ignore[import-not-found]
from kos.tokenize import fts_text  # noqa: E402

from typing import Callable, Any

try:
    from eidos.protocols.contracts import validate_contract_payload  # type: ignore[no-redef]
except ImportError:
    validate_contract_payload = None  # type: ignore[no-redef]

EIDOS_AVAILABLE = True


# ---- Optional Eidos schema validation ----
def _validate_eidos(file_path, schema_type=None) -> tuple[bool, list]:  # type: ignore[no-untyped-def]
    """Validate a JSON file against Eidos schema. Returns (is_valid, errors)."""
    try:
        import json
        import sys

        with open(file_path, encoding="utf-8") as f:
            data = json.load(f)
        st = (schema_type or "").upper()
        contract_name = {
            "KNOWLEDGECARD": "knowledge-card-v0.3",
            "FACT": "fact-v0.3",
        }.get(st)
        if contract_name and callable(validate_contract_payload):
            contract_errors = validate_contract_payload(contract_name, data)
            if contract_errors:
                return False, contract_errors
        if "CARD" in st or "KNOWLEDGE" in st:
            if KnowledgeCard is None:
                return True, []
            card = KnowledgeCard.from_dict(data)
            errors = card.validate()
            return len(errors) == 0, errors
        elif "FACT" in st:
            if Fact is None:
                return True, []
            fact = Fact.from_dict(data)
            errors = fact.validate()
            return len(errors) == 0, errors
        elif "NODE" in st or "ONTOLOGY" in st:
            if OntologyNode is None:
                return True, []
            node = OntologyNode.from_dict(data)
            errors = node.validate()
            return len(errors) == 0, errors
        return True, []
    except ImportError:
        return True, []
    except Exception as e:  # noqa: BLE001
        return False, [str(e)]


SUPPORTED_EXTENSIONS = {".md", ".json", ".txt"}
DEFAULT_ZONE = "default"


def time_to_timestamp(value: float) -> str:
    return datetime.fromtimestamp(value).strftime("%Y%m%d%H%M%S")


def _iter_supported_files(root: Path) -> Iterable[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for filename in filenames:
            if filename.startswith("."):
                continue
            path = Path(dirpath) / filename
            if path.suffix.lower() in SUPPORTED_EXTENSIONS and path.is_file():
                yield path


def _first_heading(text: str, fallback: str) -> str:
    match = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
    return match.group(1).strip() if match else fallback


def _load_kos_indexer_class() -> type:
    from kos.indexer.engine import KosIndexer  # type: ignore[import-not-found]

    return KosIndexer


# GBK→Latin1 错码特征 n-gram(实测 zip 目录索引类文档): 语义向量对这类噪声距离
# 碰巧近(2026-10-01 实测 zip_scan 混入「信创替代」语义 top), 检出即标 garbled 不入检索
GBK_GARBLED_NGRAMS = ("Ω┐╝", "─Ω", "║▓", "╣╪", "┐╝║")


def _is_garbled(text: str) -> bool:
    return any(n in (text or "") for n in GBK_GARBLED_NGRAMS)


DEFAULT_ZONE = "default"
DEFAULT_SOURCE = "ingest-command"


def _build_record(
    file_path: Path,
    root: Path,
    zone: str = DEFAULT_ZONE,
    source: str | None = None,
) -> dict[str, Any]:
    rel_path = str(file_path.relative_to(root))
    ext = file_path.suffix.lower()
    canonical_path = f"kos::{zone}::{rel_path}"
    doc_id = hashlib.sha1(canonical_path.encode()).hexdigest()
    raw_text = file_path.read_text(encoding="utf-8", errors="replace")
    metadata: dict[str, Any] = {
        "source_format": ext.lstrip("."),
        "relative_path": rel_path,
    }

    if ext == ".md":
        kind = "KnowledgeCard"
        title = _first_heading(raw_text, file_path.stem)
        # body 过 jieba 空格分词 — fts5 unicode61 把连续汉字当一个 token,
        # 不分词的中文正文检索恒不可达 (2026-12-16 判例: 新卡「杀不死」零
        # 命中而历史 ingest-command 29682 篇全是分词形态)。title 保留原文
        # 保 web 展示可读性。
        body = tokenize_cn(raw_text[:8000])
    elif ext == ".txt":
        kind = "RawDocument"
        title = file_path.stem
        # 同 md 分支: fts5 unicode61 下不分词中文正文检索恒不可达
        body = tokenize_cn(raw_text[:8000])
    else:
        kind = "RawDocument"
        title = file_path.stem
        body = tokenize_cn(raw_text[:8000])
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            metadata["json_error"] = str(exc)
        else:
            metadata["json_type"] = type(parsed).__name__
            if isinstance(parsed, dict):
                metadata["json_keys"] = sorted(parsed.keys())[:50]
                title = parsed.get("title") or parsed.get("name") or title
            if EIDOS_AVAILABLE and validate_object is not None:
                try:
                    metadata["eidos_validated"] = bool(validate_object(parsed))
                except Exception as exc:  # graceful fallback  # noqa: BLE001
                    metadata["eidos_error"] = str(exc)
                    metadata["eidos_validated"] = False
                if metadata.get("eidos_validated"):
                    kind = "KnowledgeCard"

    file_stat = file_path.stat()
    file_mtime = time_to_timestamp(file_stat.st_mtime)
    return {
        "doc_id": doc_id,
        "title": title,
        "kind": kind,
        "zone": zone,
        "status": "garbled" if _is_garbled(body) else "active",
        "source": source or DEFAULT_SOURCE,
        "owner": "",
        "created_at": file_mtime,
        "updated_at": file_mtime,
        "trust_level": "working",
        "freshness": "active",
        "review_status": "pending",
        "schema_version": "1.0",
        "canonical_path": canonical_path,
        "source_url": "",
        "write_policy": "managed",
        "metadata_json": json.dumps(metadata, ensure_ascii=False),
        "body": body,
        "file_size": len(body.encode("utf-8")),
        "file_mtime": file_mtime,
        "source_path": str(file_path),
    }


def _store_document(record: dict[str, Any]) -> None:
    KosIndexer = _load_kos_indexer_class()  # type: ignore[no-untyped-call]
    indexer = KosIndexer()
    conn = indexer._connect()
    indexer._init_schema(conn)
    try:
        conn.execute("DELETE FROM documents WHERE doc_id=?", (record["doc_id"],))
        conn.execute("DELETE FROM documents_fts WHERE doc_id=?", (record["doc_id"],))
        conn.execute(
            """INSERT INTO documents VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            tuple(
                record[k]
                for k in [
                    "doc_id",
                    "title",
                    "kind",
                    "zone",
                    "status",
                    "source",
                    "owner",
                    "created_at",
                    "updated_at",
                    "trust_level",
                    "freshness",
                    "review_status",
                    "schema_version",
                    "canonical_path",
                    "source_url",
                    "write_policy",
                    "metadata_json",
                    "body",
                    "file_size",
                    "file_mtime",
                ]
            ),
        )
        conn.execute(
            "INSERT INTO documents_fts (doc_id,title,body,tags,canonical_path) VALUES (?,?,?,?,?)",
            (
                record["doc_id"],
                fts_text(record["title"]),
                fts_text(record["body"]),
                # tags 通道: --dir vault 直迁从 frontmatter 映射; 旧路径无 tags 键 -> 空串, 行为不变
                fts_text(record.get("tags", "")),
                record["canonical_path"],
            ),
        )
        conn.execute(
            """INSERT OR REPLACE INTO file_fingerprints
                (canonical_path,zone,sha256_hash,file_size,file_mtime,last_indexed,absent_since,file_format)
                VALUES (?,?,?,?,?,?,NULL,?)""",
            (
                record["canonical_path"],
                record["zone"],
                hashlib.sha256(record["body"].encode("utf-8")).hexdigest(),
                record["file_size"],
                record["file_mtime"],
                record["updated_at"],
                Path(record["source_path"]).suffix.lower().lstrip("."),
            ),
        )
        conn.commit()
    finally:
        conn.close()


# ---- markdown 目录直迁 (Obsidian vault 一键导入) ----
# 产品验收线: Obsidian 用户导入自己的库 5 分钟内出检索结果。
# --dir dry-run 预览报告是这条 5 分钟路径的第一屏; 实跑复用 _build_record/_store_document 逐文件落库。


def _parse_frontmatter(raw_text: str) -> dict[str, str]:
    """手写 frontmatter 解析 (不引 yaml 依赖)。

    只认首行 `---` 到下一个 `---` 之间的平面 `key: value` 行; 缩进嵌套行
    (YAML 列表 `- item`、多行字符串) 不匹配即忽略 — Obsidian 常用的
    tags/aliases/zone 都是平面字段, 够用 (YAGNI)。
    """
    lines = raw_text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}
    kv: dict[str, str] = {}
    for line in lines[1:]:
        stripped = line.strip()
        if stripped == "---":
            break
        match = re.match(r"^([A-Za-z][A-Za-z0-9_-]*)\s*:\s*(.*)$", stripped)
        if match:
            value = match.group(2).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            if value.startswith("[") and value.endswith("]"):
                value = value[1:-1]
            kv[match.group(1).lower()] = value.strip()
    return kv


def _split_frontmatter_list(value: str) -> list[str]:
    """拆 frontmatter 列表值: 逗号/空格分隔; 剥 # 前缀 (Obsidian `#java` 惯用法 -> `java`), 不丢词。"""
    return [t.lstrip("#") for t in re.split(r"[,\s]+", value or "") if t.strip("#")]


def _iter_vault_markdown(root: Path) -> list[Path]:
    """Obsidian vault 收集器: Path.rglob *.md, 跳过隐藏目录 (.obsidian/.trash 等皆以 . 开头)。"""
    collected: list[Path] = []
    for path in sorted(root.rglob("*.md")):
        rel_parts = path.relative_to(root).parts
        if any(part.startswith(".") for part in rel_parts[:-1]):
            continue
        if path.name.startswith("."):
            continue
        collected.append(path)
    return collected


def _ingest_vault_dir(args: Any, dir_target: str) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    """--dir 模式: 递归摄入 vault 下全部 *.md, frontmatter 语义映射。

    - tags -> documents_fts.tags (检索面)
    - zone -> 目标域 (CLI --zone 优先; 缺省回落 frontmatter zone, 再回落 default)
    - aliases -> dry-run 预览报告的实体别名候选 (不建实体; 实跑存 metadata 供反查)
    """
    root = Path(dir_target).expanduser().resolve()
    if not root.is_dir():
        print(f"Error: --dir path is not a directory: {root}", file=sys.stderr)
        return {"ok": False, "error": "not_a_directory", "found": 0, "indexed": 0}

    dry_run = bool(getattr(args, "dry_run", False))
    verbose = bool(getattr(args, "verbose", False))
    cli_zone = getattr(args, "zone", None)
    if cli_zone is not None and (not cli_zone or "::" in cli_zone):
        print("Error: --zone must be a non-empty name without '::'", file=sys.stderr)
        return {"ok": False, "error": "invalid_zone", "found": 0, "indexed": 0}

    files = _iter_vault_markdown(root)

    # 预扫描: 读文本 + frontmatter, 统计与 dry-run 报告共用 (读盘无写入)
    total_chars = 0
    tag_counts: dict[str, int] = {}
    zone_counts: dict[str, int] = {}
    alias_candidates: dict[str, list[str]] = {}
    titles: list[str] = []
    items: list[dict[str, Any]] = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        fm = _parse_frontmatter(text)
        fm_zone = fm.get("zone") or ""
        if not fm_zone or "::" in fm_zone:
            fm_zone = DEFAULT_ZONE
        zone = cli_zone or fm_zone
        tags = _split_frontmatter_list(fm.get("tags", ""))
        aliases = _split_frontmatter_list(fm.get("aliases", ""))
        title = _first_heading(text, path.stem)
        items.append({"path": path, "text": text, "zone": zone, "tags": tags, "aliases": aliases})
        total_chars += len(text)
        for tag in tags:
            tag_counts[tag] = tag_counts.get(tag, 0) + 1
        zone_counts[zone] = zone_counts.get(zone, 0) + 1
        if aliases:
            alias_candidates[title] = aliases
        titles.append(title)

    if dry_run:
        print(f"[vault dry-run] 发现 {len(files)} 篇 markdown (root: {root})")
        print(f"[vault dry-run] 总字数: {total_chars}")
        top_tags = sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        tag_line = ", ".join(f"{tag}({count})" for tag, count in top_tags) or "(无)"
        print(f"[vault dry-run] tags top10: {tag_line}")
        zone_line = ", ".join(f"{z}({count})" for z, count in sorted(zone_counts.items())) or "(无)"
        print(f"[vault dry-run] zone 推断: {zone_line}")
        if titles:
            print("[vault dry-run] 标题样例:")
            for sample in titles[:5]:
                print(f"  - {sample}")
        if alias_candidates:
            print("[vault dry-run] 实体别名候选 (仅报告, 不建实体):")
            for title, aliases in list(alias_candidates.items())[:5]:
                print(f"  - {title}: {', '.join(aliases)}")
        return {
            "ok": True,
            "dry_run": True,
            "found": len(files),
            "indexed": 0,
            "total_chars": total_chars,
            "tags_top": top_tags,
            "zones": sorted(zone_counts.items()),
            "aliases": dict(list(alias_candidates.items())[:10]),
        }

    indexed = 0
    for item in items:
        record = _build_record(item["path"], root, zone=item["zone"], source=str(item["path"]))
        if item["tags"]:
            record["tags"] = " ".join(item["tags"])
        if item["aliases"]:
            metadata = json.loads(record["metadata_json"])
            metadata["frontmatter_aliases"] = item["aliases"]
            record["metadata_json"] = json.dumps(metadata, ensure_ascii=False)
        _store_document(record)
        indexed += 1
        if verbose:
            print(f"indexed {item['path'].relative_to(root)} -> zone={item['zone']}")
    print(f"[vault] indexed {indexed}/{len(files)} markdown files from {root}")
    return {"ok": True, "dry_run": False, "found": len(files), "indexed": indexed, "skipped": 0}


def ingest_command(args) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    dir_target = getattr(args, "dir_mode", None)
    if dir_target and getattr(args, "files", None):
        print("Error: --dir 与 --files 互斥, 二选一", file=sys.stderr)
        return {"ok": False, "error": "dir_files_mutually_exclusive", "found": 0, "indexed": 0, "skipped": 0}
    if dir_target:
        return _ingest_vault_dir(args, dir_target)

    root = Path(getattr(args, "path", None) or ".").expanduser().resolve()
    dry_run = bool(getattr(args, "dry_run", False))
    verbose = bool(getattr(args, "verbose", False))
    zone = getattr(args, "zone", None)
    files = getattr(args, "files", None)

    if zone is not None:
        if not zone or "::" in zone:
            print("Error: --zone must be a non-empty name without '::'", file=sys.stderr)
            return {"ok": False, "found": 0, "indexed": 0, "skipped": 0}
    record_zone = zone or DEFAULT_ZONE

    # --files 白名单模式: 仅摄入显式文件, source=绝对路径 (withdraw --files 反查依据)
    explicit_files: list[Path] | None = None
    if files:
        explicit_files = []
        for f in files:
            p = Path(f).expanduser().resolve()
            if not p.exists() or not p.is_file():
                print(f"Error: file not found: {p}", file=sys.stderr)
                return {"ok": False, "found": 0, "indexed": 0, "skipped": 0}
            explicit_files.append(p)

    if explicit_files is not None:
        candidates: list[Path] = list(explicit_files)
    else:
        if not root.exists():
            print(f"Error: path not found: {root}", file=sys.stderr)
            return {"ok": False, "found": 0, "indexed": 0, "skipped": 0}
        if not root.is_dir():
            print(f"Error: path is not a directory: {root}", file=sys.stderr)
            return {"ok": False, "found": 0, "indexed": 0, "skipped": 0}
        candidates = list(_iter_supported_files(root))
    found = len(candidates)
    indexed = 0
    skipped = 0

    if verbose:
        if explicit_files is not None:
            mode = "dry-run" if dry_run else "ingest"
            print(f"Whitelist mode ({mode}): {len(explicit_files)} files, zone={record_zone}")
        else:
            mode = "dry-run" if dry_run else "ingest"
            print(f"Scanning {root} ({mode})")

    for file_path in candidates:
        rel_path = file_path.name if explicit_files is not None else str(file_path.relative_to(root))
        ext = file_path.suffix.lower()
        try:
            record = _build_record(
                file_path,
                file_path.parent if explicit_files is not None else root,
                zone=record_zone,
                source=str(file_path) if explicit_files is not None else None,
            )
        except Exception as exc:  # noqa: BLE001
            skipped += 1
            if verbose:
                print(f"skip {rel_path}: {exc}", file=sys.stderr)
            continue

        schema_type = record["kind"]
        if getattr(args, "schema", None) and ext == ".json":
            is_valid, errors = _validate_eidos(file_path, args.schema)  # type: ignore[no-untyped-call]
            if not is_valid:
                print(f"  ⚠ {file_path}: Eidos validation failed: {errors}")
                schema_type = "raw"
                record["kind"] = "RawDocument"
            elif verbose:
                print(f"  ✓ {file_path}: validated as {args.schema}")

        metadata = json.loads(record["metadata_json"])
        metadata["meta_type"] = infer_meta_type(schema_type, record["source_path"])
        record["metadata_json"] = json.dumps(metadata, ensure_ascii=False)

        if dry_run:
            skipped += 1
            if verbose:
                print(f"dry-run {record['kind']}: {rel_path}")
            continue

        try:
            _store_document(record)
        except Exception as exc:  # noqa: BLE001
            skipped += 1
            if verbose:
                print(f"skip {rel_path}: {exc}", file=sys.stderr)
            continue

        indexed += 1
        if verbose:
            print(f"indexed {record['kind']}: {rel_path}")

    result = {"ok": True, "found": found, "indexed": indexed, "skipped": skipped}
    if hasattr(args, "pipeline_output") and args.pipeline_output:
        total_files = found
        Path(args.pipeline_output).write_text(
            json.dumps(
                {"status": "done", "files": total_files or 0, "schema": getattr(args, "schema", "auto")}, indent=2
            )
        )
        if not args.verbose:
            return result  # Suppress normal output in pipeline mode

    print(f"Found {found} files, indexed {indexed}, skipped {skipped}")
    return result


def import_schema_command(args: argparse.Namespace) -> int:
    """Import an Eidos Schema definition into KOS storage.

    This creates the storage tables/indices based on the schema's field definitions.
    """
    import json
    from pathlib import Path

    schema_path = args.schema_file
    try:
        with open(schema_path, "r", encoding="utf-8") as f:
            schema_def = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError) as e:
        print(f"Error loading schema: {e}")
        return 1

    schema_name = schema_def.get("title", "untitled")
    fields = list(schema_def.get("properties", {}).keys())

    print(f"Imported schema: {schema_name}")
    print(f"Fields ({len(fields)}): {', '.join(fields)}")

    store_path = Path.home() / ".kos" / "schemas"
    store_path.mkdir(parents=True, exist_ok=True)
    output_path = store_path / f"{schema_name}.json"
    output_path.write_text(json.dumps(schema_def, indent=2), encoding="utf-8")
    print(f"Schema stored at: {output_path}")
    return 0
