"""test_semantic_mismatch_fail_loud.py — 语义查询空间失配必须显式失败(2026-12-09 整改)。

现网事故: 查询侧嵌入端点换模型(1024 维)打 768 维表, hybrid_search 静默吞错 →
语义零命中无任何标记。整改后语义查询路径在检索前比对:
  1. 查询向量维度 vs LanceDB 表 schema 维度
  2. 嵌入三元组指纹(backend/model/dim) vs 表侧 __embed_meta.json

失配时 semantic_search 返回 degraded 结构化标记, HybridSearchEngine.search()
透传 degraded 且不再缓存失配结果——CLI 打 json / HTTP 序列化均天然可见。

零真实模型调用: 全部嵌入请求走本文件内嵌的 loopback mock 网关(与工件
mock_embed_gateway.py 同构: sha256 确定性向量, 维度按模型配置)。
"""

from __future__ import annotations

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from kos import semantic as sem

_SEED = "kos-semantic-recovery-verify-20261209"


# ── 内嵌 mock 嵌入网关(127.0.0.1, 标准库, 用后即关) ──────────────


def _det_vec(model: str, text: str, dim: int) -> list[float]:
    # 字节映射 [-1,1](不 unpack float, 避免 NaN/Inf 位模式被 LanceDB 拒收)
    out: list[float] = []
    counter = 0
    while len(out) < dim:
        block = hashlib.sha256(f"{_SEED}|{model}|{text}|{counter}".encode()).digest()
        out.extend(b / 255.0 * 2.0 - 1.0 for b in block)
        counter += 1
    vec = out[:dim]
    norm = sum(x * x for x in vec) ** 0.5 or 1.0
    return [x / norm for x in vec]


class _MockEmbedGateway:
    """POST /v1/embeddings + GET /v1/models; 维度按模型名配置。"""

    def __init__(self, models: dict[str, int]):
        self.models = models
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                del format, args

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/v1/models":
                    outer.requests.append({"method": "GET", "path": self.path, "model": None})
                    self._send(200, {"object": "list", "data": [{"id": m} for m in outer.models]})
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    self._send(400, {"error": "bad json"})
                    return
                outer.requests.append(
                    {"method": "POST", "path": self.path, "model": body.get("model"),
                     "input_count": len(body.get("input") or [])}
                )
                dim = outer.models.get(body.get("model") or "")
                if dim is None:
                    self._send(404, {"error": "model not found"})
                    return
                data = [
                    {"object": "embedding", "index": i, "embedding": _det_vec(body["model"], t, dim)}
                    for i, t in enumerate(body.get("input") or [])
                ]
                self._send(200, {"object": "list", "data": data})

            def _send(self, code: int, payload: dict) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def shutdown(self) -> None:
        self._server.shutdown()
        self._server.server_close()


# ── 夹具: 隔离 KOS_HOME + mock 网关 + 模块级缓存复位 ──────────────


@pytest.fixture()
def mock_gw():
    gw = _MockEmbedGateway({"model_a": 768, "model_b": 1024, "model_c": 768})
    yield gw
    gw.shutdown()


@pytest.fixture()
def isolated_sem(tmp_path, monkeypatch, mock_gw):
    """隔离 KOS_HOME + KOS_EMBED_URL→mock + 复位 semantic/config 模块级缓存。"""
    home = tmp_path / "kos-home"
    home.mkdir()
    monkeypatch.setenv("KOS_HOME", str(home))
    monkeypatch.setenv("KOS_EMBED_URL", mock_gw.url)
    import kos.config as kc

    monkeypatch.setattr(kc, "_mod", None)  # KOS_HOME 变更后强制重载 root config
    monkeypatch.setattr(sem, "_lancedb", None)
    monkeypatch.setattr(sem, "_embed_backend", None)
    monkeypatch.setattr(sem, "_probed_dim", None)
    monkeypatch.setattr(sem, "OMLX_EMBED_MODEL", "model_a")
    return home


# ── 建表 helpers ──────────────────────────────────────────


_DOCS = [
    "向量空间失配会导致语义检索完全失效",
    "embedding 模型切换后必须重建整库索引",
    "正常同三元组的检索应当照常返回结果",
]


def _build_table(home, model: str, dim: int) -> None:
    import lancedb

    vectors_dir = home / "vectors"
    vectors_dir.mkdir(parents=True, exist_ok=True)
    db = lancedb.connect(str(vectors_dir))
    rows = [
        {
            "vector": _det_vec(model, text, dim),
            "doc_id": f"doc-{i}",
            "title": text[:16],
            "zone": "test",
            "kind": "note",
            "canonical_path": f"/test/{i}.md",
            "chunk_idx": 0,
        }
        for i, text in enumerate(_DOCS)
    ]
    db.create_table(sem.VECTOR_TABLE, rows)


def _write_meta(home, fingerprint: str) -> None:
    meta_path = home / "vectors" / "__embed_meta.json"
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(json.dumps({"fingerprint": fingerprint, "chunks": len(_DOCS)}))


# ── 用例 ──────────────────────────────────────────────────


class TestSemanticMismatchFailLoud:
    def test_dimension_mismatch_degrades_loudly(self, isolated_sem, monkeypatch, mock_gw):
        """a) 表 768 + 查询 1024 → 显式 degraded 标记, 不再静默零命中。"""
        _build_table(isolated_sem, "model_a", 768)
        _write_meta(isolated_sem, sem.embed_fingerprint(dim=768))

        monkeypatch.setattr(sem, "OMLX_EMBED_MODEL", "model_b")  # 1024 维模型
        result = sem.semantic_search(_DOCS[0], limit=3)

        assert result.get("degraded"), f"维度失配必须返回 degraded 标记, got: {result}"
        d = result["degraded"]
        assert d["reason"] == "dimension_mismatch"
        assert d["table_dim"] == 768 and d["query_dim"] == 1024
        assert result["count"] == 0 and result["results"] == []
        # 留证: mock 确实收到 1024 维模型的查询嵌入请求
        embed_posts = [r for r in mock_gw.requests if r["method"] == "POST" and r["model"] == "model_b"]
        assert embed_posts, "查询应打到 mock 网关的 model_b"

    def test_model_change_detected_by_fingerprint(self, isolated_sem, monkeypatch):
        """b) 同维度(768)下模型名变更 → 指纹失配检出(维度检查查不出来的场景)。"""
        _build_table(isolated_sem, "model_a", 768)
        _write_meta(isolated_sem, sem.embed_fingerprint(dim=768))

        monkeypatch.setattr(sem, "OMLX_EMBED_MODEL", "model_c")  # 同 768 维, 不同名
        result = sem.semantic_search(_DOCS[0], limit=3)

        assert result.get("degraded"), f"同维度模型变更必须检出指纹失配, got: {result}"
        d = result["degraded"]
        assert d["reason"] == "fingerprint_mismatch"
        assert d["table_fingerprint"] != d["query_fingerprint"]
        assert result["count"] == 0

    def test_same_triple_retrieval_unchanged(self, isolated_sem):
        """c) 正常同三元组 → 检索照常, 无 degraded 标记。"""
        _build_table(isolated_sem, "model_a", 768)
        _write_meta(isolated_sem, sem.embed_fingerprint(dim=768))

        result = sem.semantic_search(_DOCS[0], limit=3)

        assert "degraded" not in result, f"同三元组不应有 degraded: {result.get('degraded')}"
        assert result["count"] >= 1, f"确定性向量下同文本必命中, got: {result}"
        assert result["results"][0]["doc_id"] == "doc-0"

    def test_hybrid_search_degraded_passthrough(self, isolated_sem, monkeypatch):
        """hybrid 引擎: 语义通道失配时 degraded 随 search() 返回透出(不静默)。"""
        from kos.hybrid_search import HybridSearchEngine

        _build_table(isolated_sem, "model_a", 768)
        _write_meta(isolated_sem, sem.embed_fingerprint(dim=768))
        monkeypatch.setattr(sem, "OMLX_EMBED_MODEL", "model_b")  # 1024 维查询

        engine = HybridSearchEngine(db_path=str(isolated_sem / "kos-index.sqlite"))
        result = engine.search(_DOCS[0], mode="semantic", limit=3, use_cache=False)

        assert result.get("degraded", {}).get("semantic"), (
            f"hybrid 检索必须透传语义通道 degraded, got: {result}"
        )
        assert result["degraded"]["semantic"]["reason"] == "dimension_mismatch"
