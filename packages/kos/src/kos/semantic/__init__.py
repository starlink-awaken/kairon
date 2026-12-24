#!/usr/bin/env python3
# ruff: noqa
"""
KOS Semantic Search — LanceDB vector index for cross-domain semantic retrieval.

Usage:
    kos-semantic build              # Build/rebuild vector index
    kos-semantic build --incremental # Incremental build (only new/changed docs)
    kos-semantic build --domain X   # Build for single domain
    kos-semantic search "query"     # Semantic search
    kos-semantic hybrid "query"     # Hybrid FTS5 + semantic search
    kos-semantic status             # Index stats

Embedding backends:
    - omlx:     Local omlx gateway (qwen3-embedding-8b, default)
    - st:       Sentence-transformers (all-MiniLM-L6-v2, fallback)
"""

from kos.tokenize import fts_query  # 全文检索式统一分词
import json
import logging
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from kos.config import get_artifact_path
from kos.llm_gateway import auth_headers, gateway_url

logger = logging.getLogger(__name__)

# ── Configuration ──────────────────────────────────────

# Primary embedding backend: aetherforge gateway 别名 "embedding"(oMLX 常驻 Qwen3-Embedding-8B, 4096d)。
# 地址与密钥统一由 kos.llm_gateway 解析; 不要在这里再写死 IP 或 key。
def _embed_model_setting() -> str:
    # 产品化 (INC-20261213g): KOS_HOME/config.json 的 embed.model 优先于 env —
    # 服务进程 (plist env) 与 CLI 会话 (无 env) 口径统一, 消灭跨会话
    # model_mismatch 假象 (12-13 实录: CLI status 误报向量臂失效).
    try:
        import json as _json
        from pathlib import Path as _P
        _cfg = _P(os.environ.get("KOS_HOME", str(_P.home() / ".kos"))) / "config.json"
        if _cfg.exists():
            _m = (_json.loads(_cfg.read_text()).get("embed") or {}).get("model")
            if _m:
                return str(_m)
    except Exception:
        pass
    return os.environ.get("OMLX_EMBED_MODEL", "embedding")


OMLX_EMBED_MODEL = _embed_model_setting()

# ── Model Registry ─────────────────────────────────────
# Available embedding models with auto-switching support.
# Switch model via: kos-semantic build --model <name>
# Or environment: KOS_EMBED_MODEL=<name>

EMBED_MODEL_REGISTRY = {
    # Local models (sentence-transformers)
    "all-MiniLM-L6-v2": {
        "source": "st",
        "dim": 384,
        "description": "General purpose, fast, multilingual (default fallback)",
        "chinese_quality": "medium",
        "speed": "~5ms/text",
    },
    "BAAI/bge-small-zh-v1.5": {
        "source": "st",
        "dim": 512,
        "description": "Chinese-optimized, fast, good quality (recommended)",
        "chinese_quality": "excellent",
        "speed": "~24ms/text",
    },
    "BAAI/bge-base-zh-v1.5": {
        "source": "st",
        "dim": 768,
        "description": "Chinese-optimized, balanced quality/speed",
        "chinese_quality": "excellent",
        "speed": "~50ms/text",
    },
    "BAAI/bge-large-zh-v1.5": {
        "source": "st",
        "dim": 1024,
        "description": "Chinese-optimized, highest quality, slower",
        "chinese_quality": "excellent",
        "speed": "~150ms/text",
    },
    # Remote models (omlx gateway)
    "embed": {
        "source": "omlx",
        "dim": 4096,
        "description": "Qwen3-Embedding-8B via omlx (high quality, slower)",
        "chinese_quality": "excellent",
        "speed": "~174ms/text",
    },
    "embed-bge": {
        "source": "omlx",
        "dim": 1024,
        "description": "BGE via omlx gateway",
        "chinese_quality": "excellent",
        "speed": "~50ms/text",
    },
}

# Active model selection (override with KOS_MODEL env or --model CLI)
ACTIVE_MODEL = os.environ.get("KOS_EMBED_MODEL", "BAAI/bge-small-zh-v1.5")

# Legacy fallback config (kept for backward compatibility)
ST_MODEL_NAME = ACTIVE_MODEL if EMBED_MODEL_REGISTRY.get(ACTIVE_MODEL, {}).get("source") == "st" else "all-MiniLM-L6-v2"
ST_EMBEDDING_DIM = EMBED_MODEL_REGISTRY.get(ST_MODEL_NAME, {}).get("dim", 384)

# Vector storage
VECTOR_TABLE = "kos_documents"
VECTOR_CHUNK_TABLE = "kos_chunks"  # Chunked documents
# 批大小可调: omlx 嵌入端点在持续大批量下阵发 502(全链路实测 802 次失败/160 批跳过),
# 小批 + 重试的存活率高得多; 默认降为 32, KOS_EMBED_BATCH 可覆盖
BATCH_SIZE = int(os.environ.get("KOS_EMBED_BATCH", "32") or 32)
CHUNK_SIZE = 1024  # Larger chunks = fewer embeddings needed
CHUNK_OVERLAP = 128

# Lazy imports
_embedder = None
_lancedb = None
_embed_backend = None  # "omlx" | "st"
_probed_dim: int | None = None  # 网关侧真实维度(探测一次缓存, 见 _get_embedding_dim)

# ── Embedding Backends ─────────────────────────────────


def _get_embed_backend() -> str:
    """Detect available embedding backend."""
    global _embed_backend
    if _embed_backend is not None:
        return _embed_backend

    # Try omlx first (faster, better Chinese support)
    try:
        import urllib.request

        req = urllib.request.Request(
            f"{_embed_gateway_url()}/v1/models",
            headers=auth_headers(),
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            if resp.status == 200:
                _embed_backend = "omlx"
                return "omlx"
    except Exception as exc:
        # 降级换的是另一套向量空间(维度不同), 必须留痕, 否则索引会悄悄混用两种向量
        logger.warning(
            "KOS embedding: gateway %s unavailable (%s); falling back to sentence-transformers", _embed_gateway_url(), exc
        )

    # Fallback to sentence-transformers
    try:
        import sentence_transformers  # noqa: F401

        _embed_backend = "st"
        return "st"
    except ImportError:
        pass

    return "none"


def _get_embedder() -> Any:
    """Get sentence-transformers embedder (fallback backend)."""
    global _embedder
    if _embedder is None:
        from sentence_transformers import SentenceTransformer

        _embedder = SentenceTransformer(ST_MODEL_NAME)
    return _embedder


def _embed_gateway_url() -> str:
    """嵌入专用网关地址: EG2(8710)与 LLM 门面(:4000)分离部署。

    gateway_url() 被 ontology/multimodal 的 LLM 调用共用, 嵌入若借道
    LLM_GATEWAY_URL 切到嵌入服务会把它们一起打死; 故独立变量独立回落。
    """
    # 产品化 (INC-20261213g 续): embed URL 同模型名一并下沉 config —
    # CLI 会话无 plist env 时不再回落 llm 网关 4000 (探测 503 → 指纹漂移
    # → status 误报 model_mismatch).
    try:
        import json as _json
        from pathlib import Path as _P
        _cfg = _P(os.environ.get("KOS_HOME", str(_P.home() / ".kos"))) / "config.json"
        if _cfg.exists():
            _u = (_json.loads(_cfg.read_text()).get("embed") or {}).get("url")
            if _u:
                return str(_u)
    except Exception:
        pass
    return os.environ.get("KOS_EMBED_URL") or gateway_url()


_OMLX_EMBED_BATCH = 32  # 网关单请求上限 (6600+ 条一次发会被 400 拒, 2026-12-18 实测)


def _embed_texts_omlx(texts: list[str], task: str = "document") -> list[list[float]]:
    """Embed texts via omlx gateway.

    task: 非对称嵌入模型(如 EG2/EmbeddingGemma-2)需要 query/document 前缀区分;
    "document" 是多数网关默认, 不发送以保持对现有后端的字节级兼容。
    内部自动分批 (_OMLX_EMBED_BATCH): 调用方无需关心网关单请求上限。
    """
    if len(texts) > _OMLX_EMBED_BATCH:
        out: list[list[float]] = []
        for i in range(0, len(texts), _OMLX_EMBED_BATCH):
            out.extend(_embed_texts_omlx(texts[i:i + _OMLX_EMBED_BATCH], task=task))
        return out
    # 小批 + 重试: 网关/服务闪断(如 EG2 长跑 MPS 抖动)不该击穿整个构建;
    # RemoteDisconnected 属 http.client.HTTPException, 不在 URLError 体系内, 必须显式捕获。
    import http.client
    import urllib.request
    import urllib.error

    # EG2 accepts the OpenAI-compatible model/input payload. It accepts the
    # optional ``query`` selector, but rejects the internal ``probe`` value
    # with HTTP 400. Dimension probing must use the same endpoint without
    # leaking an internal task name into the wire contract.
    payload = json.dumps(
        {
            "model": OMLX_EMBED_MODEL,
            "input": texts,
            **({"task": task} if task == "query" else {}),
        }
    ).encode("utf-8")

    last_exc: Exception | None = None
    # Query traffic must fail fast so a degraded embedding gateway cannot
    # stall keyword/graph consumers. Indexing keeps bounded retries, while a
    # query uses one short attempt and lets the hybrid caller fall back.
    is_fast = task in {"query", "probe"}
    timeout_key = "KOS_EMBED_QUERY_TIMEOUT_SECONDS" if task == "query" else (
        "KOS_EMBED_PROBE_TIMEOUT_SECONDS" if task == "probe" else "KOS_EMBED_TIMEOUT_SECONDS"
    )
    timeout_default = "3" if task == "query" else ("2" if task == "probe" else "120")
    timeout = float(os.environ.get(timeout_key, timeout_default))
    attempts = 1 if is_fast else 3
    for attempt in range(attempts):
        req = urllib.request.Request(
            f"{_embed_gateway_url()}/v1/embeddings",
            data=payload,
            headers={
                "Content-Type": "application/json",
                **auth_headers(),
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return [item["embedding"] for item in sorted(data["data"], key=lambda x: x["index"])]
        except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            last_exc = exc
            logger.warning(
                "KOS embedding attempt %d/3 to %s failed: %s", attempt + 1, _embed_gateway_url(), exc
            )
            time.sleep(2 ** attempt)
    logger.warning("KOS embedding gave up after 3 attempts: %s", last_exc)
    return []


def _embed_texts_st(texts: list[str]) -> list[list[float]]:
    """Embed texts via sentence-transformers."""
    embedder = _get_embedder()
    return embedder.encode(texts, show_progress_bar=False).tolist()


def embed_fingerprint() -> str:
    """当前嵌入后端+模型的指纹: 与向量库旁的 __embed_meta.json 比对, 模型换过则整库失配。

    2026-09-29 实测: 9-26 建的向量库与当前端点的模型不一致(同一文档现场算距离 0.52,
    库内向量 1.03), 全部失配——向量库对模型漂移是全有或全无的, 必须可检测。
    """
    import hashlib

    backend = _get_embed_backend()
    model = OMLX_EMBED_MODEL if backend == "omlx" else os.environ.get("KOS_EMBED_MODEL", "bge-small-zh")
    dim = _get_embedding_dim() if backend == "omlx" else 384
    return hashlib.sha1(f"{backend}/{model}/{dim}".encode()).hexdigest()[:12]


CHECKPOINT_TABLE = "kos_build_checkpoint"
_CHECKPOINT_EVERY = 50  # 每 50 批(批16≈800 块)落一次盘


def _load_checkpoint(db) -> dict[tuple[str, int], list]:
    """断点: 已嵌入的 (doc_id, chunk_idx) → 向量。表不在或坏则空。"""
    try:
        if CHECKPOINT_TABLE not in db.table_names():
            return {}
        arrow = db.open_table(CHECKPOINT_TABLE).to_arrow()
        return {(str(k), int(c)): v for k, c, v in
                zip(arrow.column("doc_id").to_pylist(), arrow.column("chunk_idx").to_pylist(),
                    arrow.column("vector").to_pylist())}
    except Exception:
        return {}


def _append_checkpoint(db, rows: list) -> None:
    if not rows:
        return
    try:
        if CHECKPOINT_TABLE in db.table_names():
            db.open_table(CHECKPOINT_TABLE).add(rows)
        else:
            db.create_table(CHECKPOINT_TABLE, rows)
    except Exception as exc:  # 检查点失败不阻断嵌入
        print(f"    checkpoint append failed: {exc}", file=sys.stderr)


def _drop_checkpoint(db) -> None:
    try:
        if CHECKPOINT_TABLE in db.table_names():
            db.drop_table(CHECKPOINT_TABLE)
    except Exception:
        pass


def _embed_meta_path():
    from pathlib import Path

    return Path(get_artifact_path("retrievalDatabase")).parent / "vectors" / "__embed_meta.json"


def _table_vector_dimension(table: Any) -> int | None:
    """Return the physical vector width declared by a LanceDB table.

    The embed fingerprint alone cannot prove that the table was built with the
    current model.  Older builds can carry a stale fingerprint while the table
    still stores vectors from a different dimension.  Read the schema before
    advertising semantic search as active and fail closed when it is missing or
    unreadable.
    """
    try:
        field = table.schema.field("vector")
        width = getattr(field.type, "list_size", None)
        return int(width) if width is not None and int(width) > 0 else None
    except Exception:
        return None


def embed_meta_matches() -> bool:
    """Return whether metadata and the physical vector table share the model and coverage."""
    try:
        payload = json.loads(_embed_meta_path().read_text())
        if payload.get("fingerprint") != embed_fingerprint():
            return False

        db = _get_lancedb()
        if VECTOR_TABLE not in db.table_names():
            return True
        table = db.open_table(VECTOR_TABLE)
        table_dim = _table_vector_dimension(table)
        if table_dim != _get_embedding_dim():
            return False
        expected_chunks = payload.get("chunks")
        if expected_chunks is not None and int(expected_chunks) != table.count_rows():
            return False
        return True
    except Exception:
        return False


def _write_embed_meta(chunks: int) -> None:
    import json as _json

    p = _embed_meta_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(_json.dumps({"fingerprint": embed_fingerprint(), "chunks": chunks, "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))


def _embed_texts(texts: list[str], task: str = "document") -> list[list[float]]:
    """Embed texts using available backend."""
    backend = _get_embed_backend()

    if backend == "omlx":
        return _embed_texts_omlx(texts, task=task)
    elif backend == "st":
        return _embed_texts_st(texts)
    else:
        return []


def _get_embedding_dim() -> int:
    """Get embedding dimension based on backend."""
    global _probed_dim
    backend = _get_embed_backend()
    if backend == "omlx":
        if _probed_dim is None:
            # 网关背后可能是 qwen3-8b(4096d)也可能是 EG2(768d)等, 写死必错;
            # 真实探测一次并缓存, fingerprint/建表列都依赖它。
            probe = _embed_texts_omlx(["dim probe"], task="probe")
            _probed_dim = len(probe[0]) if probe and probe[0] else 4096
            logger.info("KOS embedding dim probed: %d", _probed_dim)
        return _probed_dim
    return ST_EMBEDDING_DIM


# ── LanceDB ────────────────────────────────────────────


def _get_lancedb() -> Any:
    """Get LanceDB connection."""
    global _lancedb
    if _lancedb is None:
        import lancedb

        db_path = Path(get_artifact_path("retrievalDatabase"))
        lancedb_dir = db_path.parent / "vectors"
        lancedb_dir.mkdir(parents=True, exist_ok=True)
        _lancedb = lancedb.connect(str(lancedb_dir))
    return _lancedb


# ── Document Chunking ──────────────────────────────────


def _chunk_text(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split text into overlapping chunks for better embedding."""
    if len(text) <= chunk_size:
        return [text] if text.strip() else []

    chunks = []
    for i in range(0, len(text), chunk_size - overlap):
        chunk = text[i : i + chunk_size]
        if chunk.strip():
            # Merge very small last chunk with previous
            if len(chunk) < 50 and chunks:
                chunks[-1] += chunk
            else:
                chunks.append(chunk)
    return chunks


# ── Build ──────────────────────────────────────────────


def build_index(domain: str | None = None, incremental: bool = False) -> dict:
    """Build/rebuild vector index.

    Args:
        domain: Optional domain filter.
        incremental: If True, only embed new/changed documents.
    """
    t0 = time.time()

    backend = _get_embed_backend()
    if backend == "none":
        return {
            "error": "No embedding backend available. Install lancedb + sentence-transformers or start omlx gateway."
        }

    try:
        db = _get_lancedb()
    except ImportError as e:
        return {"error": f"LanceDB import failed: {e}"}

    # Get documents from SQLite
    db_path = Path(get_artifact_path("retrievalDatabase"))
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row

    where = ""
    params: list[Any] = []
    if domain:
        where = "WHERE zone = ?"
        params.append(domain)

    docs = [
        dict(r)
        for r in conn.execute(
            f"SELECT doc_id, title, body, zone, kind, canonical_path FROM documents {where}", params
        ).fetchall()
    ]  # Row → dict: 下游 d.get("status") 在 sqlite3.Row 上会 AttributeError
    conn.close()

    total_docs = len(docs)
    if total_docs == 0:
        return {"error": "No documents indexed. Run 'kos index' first.", "count": 0}

    # For incremental: filter out already-indexed docs
    # 前提是表与当前嵌入模型同源: 指纹不匹配的旧表在增量下会"0 条需处理"假成功
    # (2026-09-30 实测: 旧模型表 + incremental → 全跳过 → 循环误判完成)
    if incremental and VECTOR_TABLE in db.table_names() and not embed_meta_matches():
        print("  向量表由别的嵌入模型构建, 增量退化为全量重建", file=sys.stderr)
        incremental = False
    existing_counts: dict[str, int] = {}
    if incremental and VECTOR_TABLE in db.table_names():
        try:
            tbl = db.open_table(VECTOR_TABLE)
            # Batch fetch existing doc_ids (limit to avoid memory issues)
            existing_rows = tbl.search().select(["doc_id"]).to_list()
            # 内容变更检测: 同 doc_id 重灌 (upsert) 后 chunk 计数变化 = 内容变
            # 了 = 需要重嵌。旧判定只看 doc_id 存在 → 文档更新后语义向量永久
            # 陈旧 (2026-12-16 判例: 手册卡 J8-J12 追加后增量 build 全 skip)。
            # 已知边界: 小改文本 chunk 数不变时漏检 — 彻底修需向量表存内容
            # hash, 另立任务。
            from collections import Counter
            existing_counts = dict(Counter(r["doc_id"] for r in existing_rows))
        except Exception:
            pass

    def _expected_chunks(d: dict) -> int:
        return len(_chunk_text(f"{d['title'] or ''}\n{d['body'] or ''}"))

    # Filter to process: 新 doc 或 chunk 计数变化的 doc (内容变更)
    docs_to_process = [
        d for d in docs
        if existing_counts.get(d["doc_id"]) != _expected_chunks(d)
        and d.get("status") != "garbled"]
    skipped = total_docs - len(docs_to_process)

    # 变更 doc 先删旧行, 避免新旧 chunk 并存导致同 doc 多版本向量
    if incremental and docs_to_process and existing_counts:
        stale_ids = [d["doc_id"] for d in docs_to_process if d["doc_id"] in existing_counts]
        if stale_ids:
            try:
                tbl = db.open_table(VECTOR_TABLE)
                for sid in stale_ids:
                    tbl.delete(f'doc_id = "{sid}"')
            except Exception as exc:  # noqa: BLE001
                print(f"    stale vector delete failed: {exc}", file=sys.stderr)

    if not docs_to_process:
        return {
            "embedded": 0,
            "skipped": skipped,
            "total": total_docs,
            "message": "No new documents to embed",
            "backend": backend,
        }

    # Prepare texts for embedding (chunked)
    all_texts: list[str] = []
    all_meta: list[dict] = []

    for d in docs_to_process:
        title = d["title"] or ""
        body = d["body"] or ""
        full_text = f"{title}\n{body}"

        chunks = _chunk_text(full_text)
        if not chunks:
            chunks = [title]  # Fallback to title only

        for chunk_idx, chunk_text in enumerate(chunks):
            all_texts.append(chunk_text[:2000])  # Cap at 2000 chars per chunk
            all_meta.append(
                {
                    "doc_id": d["doc_id"],
                    "title": title,
                    "zone": d["zone"],
                    "kind": d["kind"],
                    "canonical_path": d["canonical_path"],
                    "chunk_idx": chunk_idx,
                }
            )

    # Embed in batches
    total_chunks = len(all_texts)
    print(
        f"  Backend: {backend}  ·  Embedding {total_chunks} chunks from {len(docs_to_process)} docs...", file=sys.stderr
    )

    # incremental: 旧表有效向量先并入 checkpoint, 之后 checkpoint 即完整宇宙 ——
    # 建表永远从 checkpoint 全量重建, incremental 的意义只剩"少嵌"(不丢旧向量)
    if incremental and VECTOR_TABLE in db.table_names() and embed_meta_matches():
        try:
            arrow = db.open_table(VECTOR_TABLE).to_arrow()
            old_rows = [
                {"vector": v, "doc_id": str(k), "chunk_idx": int(c),
                 "title": t, "zone": z, "kind": kd, "canonical_path": cp}
                for v, k, c, t, z, kd, cp in zip(
                    arrow.column("vector").to_pylist(), arrow.column("doc_id").to_pylist(),
                    arrow.column("chunk_idx").to_pylist(), arrow.column("title").to_pylist(),
                    arrow.column("zone").to_pylist(), arrow.column("kind").to_pylist(),
                    arrow.column("canonical_path").to_pylist())
            ]
            known = _load_checkpoint(db)
            _append_checkpoint(db, [r for r in old_rows if (r["doc_id"], r["chunk_idx"]) not in known])
        except Exception as exc:
            print(f"    旧表向量导入 checkpoint 失败: {exc}", file=sys.stderr)
    done_map = _load_checkpoint(db)
    if done_map:
        print(f"    断点恢复: {len(done_map)} 块已嵌入, 跳过", file=sys.stderr)
    batch_size = BATCH_SIZE
    pending: list[tuple[int, list]] = []  # (全局下标, 向量) 未落盘段
    for i in range(0, total_chunks, batch_size):
        batch = all_texts[i : i + batch_size]
        batch_vecs = _embed_texts(batch)
        for attempt in range(3):  # 瞬时 502/超时直接弃批会留窟窿: 重试, 间隔递增
            if len(batch_vecs) == len(batch):
                break
            time.sleep(2 * (attempt + 1))
            batch_vecs = _embed_texts(batch)
        if len(batch_vecs) != len(batch):
            # 窟窿比停掉更糟: 静默跳批的库查询时看不出缺失(全链路实测 160 批/2 万块被跳)。
            # 重试 3 次仍失败 → 中止前把未落盘的已嵌段落盘(续跑只丢失败批), 由调用方重试。
            if pending:
                _append_checkpoint(db, [
                    {"vector": v, "doc_id": all_meta[gi].get("doc_id", ""), "chunk_idx": all_meta[gi].get("chunk_idx", 0),
                     "title": all_meta[gi].get("title", ""), "zone": all_meta[gi].get("zone", ""),
                     "kind": all_meta[gi].get("kind", ""), "canonical_path": all_meta[gi].get("canonical_path", "")}
                    for gi, v in pending])
            raise RuntimeError(
                f"embedding batch {i // batch_size} failed after retries ({len(batch)} chunks); aborting build"
            )
        for j, v in enumerate(batch_vecs):
            meta = all_meta[i + j]
            if (str(meta.get("doc_id", "")), int(meta.get("chunk_idx", 0))) in done_map:
                continue  # 断点已嵌
            pending.append((i + j, v))
        at_end = i + batch_size >= total_chunks
        if pending and (at_end or (i // batch_size) % _CHECKPOINT_EVERY == _CHECKPOINT_EVERY - 1):
            _append_checkpoint(db, [
                {"vector": v, "doc_id": all_meta[gi].get("doc_id", ""), "chunk_idx": all_meta[gi].get("chunk_idx", 0),
                 "title": all_meta[gi].get("title", ""), "zone": all_meta[gi].get("zone", ""),
                 "kind": all_meta[gi].get("kind", ""), "canonical_path": all_meta[gi].get("canonical_path", "")}
                for gi, v in pending])
            pending = []
        if (i + batch_size) % 200 == 0 or at_end:
            print(f"    {min(i + batch_size, total_chunks)}/{total_chunks}", file=sys.stderr)

    # 尾段落盘后, 从 checkpoint 读回全量; all_meta 之外的孤儿(增量时未列入
    # docs_to_process 的旧文档向量)也要带上, 否则统一重建会丢旧文档
    done_map = _load_checkpoint(db)
    meta_keys = {(str(m.get("doc_id", "")), int(m.get("chunk_idx", 0))) for m in all_meta}
    table_data = []
    for meta in all_meta:
        v = done_map.get((str(meta.get("doc_id", "")), int(meta.get("chunk_idx", 0))))
        if v:
            table_data.append({"vector": v, **meta})
    for (did, cidx), v in done_map.items():
        if (did, cidx) not in meta_keys and did:
            table_data.append({"vector": v, "doc_id": did, "chunk_idx": cidx,
                               "title": "", "zone": "", "kind": "", "canonical_path": ""})

    if not table_data:
        return {"error": "No valid embeddings produced", "count": 0}

    # 统一从 checkpoint 全量重建(checkpoint 已含旧表向量与各轮累计), 原子替换
    try:
        db.drop_table(VECTOR_TABLE)
    except Exception:
        pass
    tbl = db.create_table(VECTOR_TABLE, table_data)
    count = tbl.count_rows()
    _drop_checkpoint(db)  # 正式表落成, 断点使命结束
    _write_embed_meta(count)

    elapsed = round(time.time() - t0, 1)

    return {
        "embedded": count,
        "documents": len(docs_to_process),
        "skipped": skipped,
        "total": total_docs,
        "dimensions": len(table_data[0]["vector"]) if table_data else 0,
        "backend": backend,
        "elapsed_seconds": elapsed,
        "incremental": incremental,
        "domain": domain or "all",
    }


# ── Search ─────────────────────────────────────────────


def semantic_search(query: str, limit: int = 10, domain: str | None = None) -> dict:
    """Semantic vector search with optional domain filter."""
    try:
        db = _get_lancedb()
    except ImportError as e:
        return {"error": f"LanceDB import failed: {e}", "results": [], "count": 0}

    if VECTOR_TABLE not in db.table_names():
        # 不在查询路径里同步建库: 全量构建是小时级, 会把一次搜索卡死。
        return {
            "error": "Vector index not built. Run: kos-semantic build --incremental",
            "results": [],
            "count": 0,
        }

    backend = _get_embed_backend()
    if backend == "none":
        return {"error": "No embedding backend available", "results": [], "count": 0}

    # Embed query(非对称模型用 SearchQuery 前缀, 见 _embed_texts_omlx)
    query_vecs = _embed_texts([query], task="query")
    if not query_vecs:
        return {"error": "Query embedding failed", "results": [], "count": 0}
    q_vec = query_vecs[0]

    # Search
    tbl = db.open_table(VECTOR_TABLE)

    if domain:
        results = tbl.search(q_vec).limit(limit * 3).to_list()
        results = [r for r in results if r.get("zone") == domain][:limit]
    else:
        results = tbl.search(q_vec).limit(limit).to_list()

    return {
        "query": query,
        "results": [
            {
                "doc_id": r["doc_id"],
                "title": r.get("title", ""),
                "zone": r.get("zone", ""),
                "kind": r.get("kind", ""),
                "canonical_path": r.get("canonical_path", ""),
                "chunk_idx": r.get("chunk_idx", 0),
                "_distance": r.get("_distance", 0),
            }
            for r in results
        ],
        "count": len(results),
        "backend": backend,
    }


def hybrid_search(query: str, limit: int = 10) -> dict:
    """Combine FTS5 + LanceDB results via RRF fusion."""
    # FTS5 results
    db_path = Path(get_artifact_path("retrievalDatabase"))
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row

    try:
        fts_results = conn.execute(
            """SELECT d.doc_id, d.title, d.zone, d.kind, d.canonical_path
               FROM documents_fts f JOIN documents d ON f.doc_id = d.doc_id
               WHERE documents_fts MATCH ? ORDER BY rank LIMIT ?""",
            (fts_query(query), limit * 2),
        ).fetchall()
    except sqlite3.OperationalError:
        fts_results = []
    conn.close()

    # Semantic results
    sem = semantic_search(query, limit=limit * 2)
    sem_results = sem.get("results", [])

    # RRF fusion
    k = 60
    scores: dict[str, float] = {}
    docs: dict[str, Any] = {}

    for rank, r in enumerate(fts_results):
        d = dict(r)
        doc_id = d["doc_id"]
        docs[doc_id] = d
        scores[doc_id] = scores.get(doc_id, 0) + 1.0 / (k + rank + 1)

    for rank, r in enumerate(sem_results):
        doc_id = r["doc_id"]
        if doc_id not in docs:
            docs[doc_id] = {
                "doc_id": doc_id,
                "title": r["title"],
                "zone": r["zone"],
                "kind": r["kind"],
                "canonical_path": r["canonical_path"],
            }
        scores[doc_id] = scores.get(doc_id, 0) + 1.2 / (k + rank + 1)

    ranked = sorted(scores.items(), key=lambda x: -x[1])[:limit]
    results = [{**docs[doc_id], "_score": round(score, 4)} for doc_id, score in ranked]

    return {
        "query": query,
        "results": results,
        "count": len(results),
        "backend": "hybrid (FTS5 + LanceDB)",
    }


def list_models() -> dict:
    """List all available embedding models."""
    return {
        "active": ACTIVE_MODEL,
        "models": {name: {**cfg, "selected": name == ACTIVE_MODEL} for name, cfg in EMBED_MODEL_REGISTRY.items()},
    }


def status() -> dict:
    """Get vector index status."""
    try:
        db = _get_lancedb()
        tables = db.table_names()
        if VECTOR_TABLE in tables:
            tbl = db.open_table(VECTOR_TABLE)
            count = tbl.count_rows()
            backend = _get_embed_backend()
            current_dim = _get_embedding_dim()
            table_dim = _table_vector_dimension(tbl)
            st = {
                "status": "active",
                "documents": count,
                "backend": backend,
                "dimensions": current_dim,
            }
            if table_dim is None:
                st["status"] = "model_mismatch"
                st["detail"] = "向量表缺少可读的 vector 列, 需重建(kos-semantic build)"
            elif table_dim != current_dim:
                st["status"] = "model_mismatch"
                st["table_dimensions"] = table_dim
                st["detail"] = f"向量表维度 {table_dim} 与当前嵌入维度 {current_dim} 不一致, 需重建(kos-semantic build)"
            elif not embed_meta_matches():
                st["status"] = "model_mismatch"
                st["detail"] = "向量库元数据与物理表不一致, 需重建(kos-semantic build)"
                try:
                    metadata = json.loads(_embed_meta_path().read_text())
                    expected_chunks = metadata.get("chunks")
                    if expected_chunks is not None and int(expected_chunks) != count:
                        st["detail"] = (
                            f"向量元数据 chunks={expected_chunks} 与物理行数={count} 不一致, "
                            "需重建(kos-semantic build)"
                        )
                except Exception:
                    pass
            return st
        return {"status": "not_built", "documents": 0}
    except ImportError:
        return {"status": "unavailable", "error": "lancedb not installed"}


# ── Main ───────────────────────────────────────────────


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    domain = None
    limit = 10
    incremental = "--incremental" in sys.argv
    model = None
    for i, a in enumerate(sys.argv):
        if a == "--domain" and i + 1 < len(sys.argv):
            domain = sys.argv[i + 1]
        if a == "--limit" and i + 1 < len(sys.argv):
            try:
                limit = int(sys.argv[i + 1])
            except ValueError:
                pass
        if a == "--model" and i + 1 < len(sys.argv):
            model = sys.argv[i + 1]

    # Override active model if specified
    global ACTIVE_MODEL
    if model:
        if model in EMBED_MODEL_REGISTRY:
            ACTIVE_MODEL = model
        else:
            print(f"Warning: Unknown model '{model}'. Available: {list(EMBED_MODEL_REGISTRY.keys())}")

    if cmd == "build":
        result = build_index(domain=domain, incremental=incremental)
    elif cmd == "search":
        query = sys.argv[2] if len(sys.argv) > 2 else ""
        result = semantic_search(query, limit=limit, domain=domain)
    elif cmd == "hybrid":
        query = sys.argv[2] if len(sys.argv) > 2 else ""
        result = hybrid_search(query, limit=limit)
    elif cmd == "status":
        result = status()
    elif cmd == "list-models":
        result = list_models()
    else:
        result = {
            "error": f"Unknown: {cmd}",
            "usage": "build|search|hybrid|status|list-models",
        }

    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
