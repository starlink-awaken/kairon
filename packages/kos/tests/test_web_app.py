"""Tests for KOS FastAPI web app."""

from __future__ import annotations

import importlib
import sqlite3
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient


def _load_web_app(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("KOS_HOME", str(tmp_path))
    sys.modules.pop("kos.web.app", None)
    module = importlib.import_module("kos.web.app")
    return importlib.reload(module)


def _init_db(db_path: Path) -> None:
    """Create minimal schema so stats queries don't fail."""
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE IF NOT EXISTS documents (id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE IF NOT EXISTS kos_entities (id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE IF NOT EXISTS kos_relations (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()


# ── existing tests ────────────────────────────────────────────


def test_health_endpoint_reports_workspace_and_database(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    response = client.get("/health")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["workspace"]["name"] == "kos-default"
    assert payload["workspace"]["zones"] == 1
    assert payload["database"]["reachable"] is True
    assert payload["database"]["path"] == str(tmp_path / "kos-index.sqlite")


def test_stats_endpoint_reports_uninitialized_database(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    response = client.get("/api/v1/stats")

    assert response.status_code == 503
    payload = response.json()
    assert payload["status"] == "unavailable"
    assert payload["data_quality"] == "unavailable"
    assert "documents" in payload["error"]


# ── /api/v1/stats with initialized DB ────────────────────────


def test_stats_endpoint_returns_counts(monkeypatch, tmp_path: Path):
    _init_db(tmp_path / "kos-index.sqlite")
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    response = client.get("/api/v1/stats")

    assert response.status_code == 200
    payload = response.json()
    assert payload["documents"] == 0
    assert payload["entities"] == 0
    assert payload["relations"] == 0


# ── /api/v1/search ───────────────────────────────────────────


def test_search_returns_results(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    mock_engine = MagicMock()
    mock_engine.search.return_value = {"count": 1, "results": [{"title": "test", "score": 0.9}]}
    mock_engine.close = MagicMock()

    with patch("kos.web.app.HybridSearchEngine", return_value=mock_engine, create=True):
        # Patch the lazy import inside the endpoint
        with patch.dict("sys.modules", {"kos.hybrid_search": MagicMock(HybridSearchEngine=lambda: mock_engine)}):
            response = client.get("/api/v1/search", params={"q": "test query"})

    assert response.status_code == 200
    payload = response.json()
    assert "count" in payload or "results" in payload or "error" in payload


def test_search_handles_engine_error(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    mock_module = MagicMock()
    mock_module.HybridSearchEngine.side_effect = RuntimeError("engine broken")

    with patch.dict("sys.modules", {"kos.hybrid_search": mock_module}):
        response = client.get("/api/v1/search", params={"q": "test"})

    assert response.status_code == 500
    payload = response.json()
    assert "error" in payload


# ── /api/v1/suggest ──────────────────────────────────────────


def test_suggest_returns_list(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    mock_features = MagicMock()
    mock_features.suggest.return_value = ["suggestion1", "suggestion2"]

    with patch.dict("sys.modules", {"kos.search_features": MagicMock(SearchFeatures=lambda: mock_features)}):
        response = client.get("/api/v1/suggest", params={"prefix": "test"})

    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload, list) or "error" in payload


def test_suggest_handles_engine_error(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    mock_module = MagicMock()
    mock_module.SearchFeatures.side_effect = RuntimeError("features broken")

    with patch.dict("sys.modules", {"kos.search_features": mock_module}):
        response = client.get("/api/v1/suggest", params={"prefix": "test"})

    assert response.status_code == 500
    payload = response.json()
    assert "error" in payload


# ── /api/v1/context ──────────────────────────────────────────


def test_context_returns_content(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    mock_engine = MagicMock()
    mock_engine.build_context.return_value = {"context": "some context", "tokens": 100}
    mock_engine.close = MagicMock()

    with patch.dict("sys.modules", {"kos.context_engine": MagicMock(ContextEngine=lambda: mock_engine)}):
        response = client.get("/api/v1/context", params={"q": "test query"})

    assert response.status_code == 200
    payload = response.json()
    assert "context" in payload or "error" in payload


def test_context_handles_engine_error(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    mock_module = MagicMock()
    mock_module.ContextEngine.side_effect = RuntimeError("context broken")

    with patch.dict("sys.modules", {"kos.context_engine": mock_module}):
        response = client.get("/api/v1/context", params={"q": "test"})

    assert response.status_code == 500
    payload = response.json()
    assert "error" in payload


# ── /api/v1/verify ───────────────────────────────────────────


def test_verify_returns_evidence(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    mock_engine = MagicMock()
    mock_engine.search.return_value = {"count": 2, "results": [{"title": "evidence1"}]}
    mock_engine.close = MagicMock()

    with patch.dict("sys.modules", {"kos.hybrid_search": MagicMock(HybridSearchEngine=lambda: mock_engine)}):
        response = client.post("/api/v1/verify", json={"claim": "the sky is blue"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["claim"] == "the sky is blue"
    assert "evidence_count" in payload


def test_verify_handles_missing_claim(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    mock_engine = MagicMock()
    mock_engine.search.return_value = {"count": 0, "results": []}
    mock_engine.close = MagicMock()

    with patch.dict("sys.modules", {"kos.hybrid_search": MagicMock(HybridSearchEngine=lambda: mock_engine)}):
        response = client.post("/api/v1/verify", json={})

    assert response.status_code == 200
    payload = response.json()
    assert payload["claim"] == ""


# ── /api/v1/clusters ─────────────────────────────────────────


def test_clusters_returns_grouped_results(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    mock_engine = MagicMock()
    mock_engine.search.return_value = {"count": 1, "results": [{"title": "r1"}]}
    mock_engine.close = MagicMock()

    mock_features = MagicMock()
    mock_features.cluster_by_topic.return_value = [{"topic": "general", "items": [{"title": "r1"}]}]

    modules = {
        "kos.hybrid_search": MagicMock(HybridSearchEngine=lambda: mock_engine),
        "kos.search_features": MagicMock(SearchFeatures=lambda: mock_features),
    }
    with patch.dict("sys.modules", modules):
        response = client.get("/api/v1/clusters", params={"q": "test"})

    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload, list) or "error" in payload


# ── /api/v1/health (via KosMonitor) ─────────────────────────


def test_health_v1_returns_monitor_data(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    mock_monitor = MagicMock()
    mock_monitor.index_health.return_value = {
        "status": "healthy",
        "checks": {"integrity": {"status": "pass"}, "index_schema": {"status": "pass"},
                   "document_count": {"status": "warn", "count": 0}},
    }

    with patch.dict("sys.modules", {"kos.monitoring": MagicMock(KosMonitor=lambda: mock_monitor)}):
        response = client.get("/api/v1/health")

    assert response.status_code == 200
    payload = response.json()
    assert payload["service"] == "kos"
    assert payload["api_version"] == "v1"
    assert payload["ready"] is True
    assert payload["data_state"] == "empty"


def test_health_v1_missing_and_invalid_schema_is_unready(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)
    response = client.get("/api/v1/health")
    assert response.status_code == 503
    assert response.json()["service"] == "kos"
    assert response.json()["ready"] is False
    assert response.json()["checks"]["document_count"]["status"] == "error"
    _init_db(tmp_path / "kos-index.sqlite")
    response = client.get("/api/v1/health")
    assert response.status_code == 503
    assert response.json()["checks"]["index_schema"]["status"] == "error"


def test_health_v1_empty_populated_and_missing_fts(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    from kos.indexer import KosIndexer

    indexer = KosIndexer()
    conn = indexer._connect()
    try:
        indexer._init_schema(conn)
        client = TestClient(web_app.app)
        response = client.get("/api/v1/health")
        assert response.status_code == 200
        assert response.json()["data_state"] == "empty"
        conn.execute("INSERT INTO documents(doc_id, title, zone) VALUES ('synthetic', 'Synthetic', 'test')")
        conn.commit()
        response = client.get("/api/v1/health")
        assert response.status_code == 200
        assert response.json()["data_state"] == "populated"
        assert response.json()["checks"]["document_count"]["count"] == 1
        conn.execute("DROP TABLE documents_fts")
        conn.commit()
        response = client.get("/api/v1/health")
        assert response.status_code == 503
        assert response.json()["checks"]["index_schema"]["status"] == "error"
    finally:
        conn.close()


def test_health_v1_published_openapi_validates_real_responses(monkeypatch, tmp_path: Path):
    import yaml
    from jsonschema import Draft202012Validator
    from kos.indexer import KosIndexer

    spec = yaml.safe_load((Path(__file__).resolve().parents[1] / "docs/openapi.yaml").read_text())
    responses = spec["paths"]["/api/v1/health"]["get"]["responses"]
    assert set(responses) == {"200", "503"}
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    def validate(response, code):
        assert response.status_code == code
        schema = responses[str(code)]["content"]["application/json"]["schema"]
        validator = Draft202012Validator({"$schema": "https://json-schema.org/draft/2020-12/schema",
                                         "$ref": schema["$ref"], "components": spec["components"]})
        validator.validate(response.json())

    validate(client.get("/api/v1/health"), 503)
    indexer = KosIndexer()
    conn = indexer._connect()
    try:
        indexer._init_schema(conn)
        validate(client.get("/api/v1/health"), 200)
        conn.execute("INSERT INTO documents(doc_id, title, zone) VALUES ('synthetic', 'Synthetic', 'test')")
        conn.commit()
        validate(client.get("/api/v1/health"), 200)
    finally:
        conn.close()
    with patch("kos.monitoring.KosMonitor.index_health", side_effect=OSError("synthetic error")):
        validate(client.get("/api/v1/health"), 503)


# ── / (HTML root) ────────────────────────────────────────────


def test_root_returns_html(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    response = client.get("/")

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "KOS · 检索" in response.text
    assert '<main id="main">' in response.text
    assert 'class="skip"' in response.text


# ── /api/search (legacy) ─────────────────────────────────────


def test_legacy_search_returns_empty(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    response = client.get("/api/search", params={"q": "test"})

    assert response.status_code == 200
    payload = response.json()
    assert payload == {"results": []}


# ── /api/collab/callback ─────────────────────────────────────


def test_collab_callback_missing_task_id(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    response = client.post("/api/collab/callback", json={"status": "completed"})

    assert response.status_code == 400
    payload = response.json()
    assert "agentmesh_task_id" in payload["detail"]


def test_collab_callback_invalid_json(monkeypatch, tmp_path: Path):
    """坏 JSON body → 400 (而非 500)."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    response = client.post(
        "/api/collab/callback",
        content=b"{not valid json",
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 400
    assert "invalid JSON" in response.json()["detail"]


def test_collab_callback_success(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    mock_update = MagicMock(return_value=True)
    with patch.dict("sys.modules", {"kos.collab.api": MagicMock(update_task_by_agentmesh_id=mock_update)}):
        response = client.post(
            "/api/collab/callback",
            json={"agentmesh_task_id": "am-123", "status": "completed", "output": "done"},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["updated"] is True


# ── / (search page states) ────────────────────────────────────


def test_root_empty_results_renders_empty_state_card(monkeypatch, tmp_path: Path):
    """/?q=… 无命中 → 纸感空态卡 (未检出 + 建议)."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    mock_engine = MagicMock()
    mock_engine.search.return_value = {"count": 0, "results": []}
    mock_engine.close = MagicMock()

    with patch("kos.web.app.HybridSearchEngine", return_value=mock_engine, create=True):
        with patch.dict("sys.modules", {"kos.hybrid_search": MagicMock(HybridSearchEngine=lambda: mock_engine)}):
            response = client.get("/", params={"q": "不存在的词xyz"})

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "未检出" in response.text
    assert "图谱漫游" in response.text
    # 空态卡是建议卡, 不是错误卡
    assert "检索异常" not in response.text


def test_root_engine_error_renders_error_state_card(monkeypatch, tmp_path: Path):
    """/?q=… 引擎异常 → 纸感错误卡 (不裸 traceback, 不伪造 Search error 结果卡)."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    mock_module = MagicMock()
    mock_module.HybridSearchEngine.side_effect = RuntimeError("engine broken")

    with patch.dict("sys.modules", {"kos.hybrid_search": mock_module}):
        response = client.get("/", params={"q": "test"})

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "检索异常" in response.text
    # 旧版把异常塞进假结果卡, 必须不再出现
    assert "Search error" not in response.text
    assert "engine broken" in response.text


def test_root_shared_url_executes_search(monkeypatch, tmp_path: Path):
    """URL 分享: /?q=…&zone=… 进页面即自动执行搜索."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    mock_engine = MagicMock()
    mock_engine.search.return_value = {
        "count": 1,
        "results": [{"title": "职业测试卡", "score": 0.9, "zone": "default", "doc_id": "d1"}],
    }
    mock_engine.close = MagicMock()

    with patch("kos.web.app.HybridSearchEngine", return_value=mock_engine, create=True):
        with patch.dict("sys.modules", {"kos.hybrid_search": MagicMock(HybridSearchEngine=lambda: mock_engine)}):
            response = client.get("/", params={"q": "职业", "zone": "default"})

    assert response.status_code == 200
    assert "职业测试卡" in response.text
    # 引擎被真实调用过 (URL 参数直达检索, 不只靠表单提交)
    mock_engine.search.assert_called_once()
    args, kwargs = mock_engine.search.call_args
    assert args[0] == "职业" or kwargs.get("q") == "职业"


def test_root_escapes_query_in_html(monkeypatch, tmp_path: Path):
    """反射型 XSS: q 中的 <script> 必须整体转义, 不出现在裸 HTML 中."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    mock_engine = MagicMock()
    mock_engine.search.return_value = {"count": 0, "results": []}
    mock_engine.close = MagicMock()

    with patch("kos.web.app.HybridSearchEngine", return_value=mock_engine, create=True):
        with patch.dict("sys.modules", {"kos.hybrid_search": MagicMock(HybridSearchEngine=lambda: mock_engine)}):
            response = client.get("/", params={"q": '<script>alert(1)</script>"'})

    assert response.status_code == 200
    assert "<script>alert(1)</script>" not in response.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in response.text
    # input value 属性内也必须转义 (含引号)
    assert 'value="<script' not in response.text


def test_root_rejects_overlong_query_with_422(monkeypatch, tmp_path: Path):
    """>200 字查询 → 422 + 纸感提示卡, 不进引擎."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    response = client.get("/", params={"q": "长" * 201})

    assert response.status_code == 422
    assert "查询词过长" in response.text


def test_api_search_rejects_overlong_query(monkeypatch, tmp_path: Path):
    """/api/v1/search >200 字 → 422, 不进引擎."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    response = client.get("/api/v1/search", params={"q": "x" * 201})

    assert response.status_code == 422


def test_root_filters_junk_popular_queries(monkeypatch, tmp_path: Path):
    """最近检索芯片: 脏数据模式展示层过滤, 正常词保留."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)
    _init_db(tmp_path / "kos-index.sqlite")

    mock_mt = MagicMock()
    mock_mt.get_popular.return_value = [
        {"query": "install-probe-123"},
        {"query": "debugtest-run"},
        {"query": "zzz-uniquetest-9"},
        {"query": "' OR '1'='1"},
        {"query": "职业"},
        {"query": "知识管理"},
    ]
    with patch.dict("sys.modules", {"kos.memory_tier": MagicMock(MemoryTier=lambda: mock_mt)}):
        response = client.get("/")

    assert response.status_code == 200
    assert "install-probe" not in response.text
    assert "debugtest" not in response.text
    assert "uniquetest" not in response.text
    assert "'1'='1" not in response.text
    assert "职业" in response.text


def test_suggest_accepts_q_param(monkeypatch, tmp_path: Path):
    """suggest 统一 q 参数 (prefix 向后兼容)."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    mock_features = MagicMock()
    mock_features.suggest.return_value = ["suggestion1"]

    with patch.dict("sys.modules", {"kos.search_features": MagicMock(SearchFeatures=lambda: mock_features)}):
        response = client.get("/api/v1/suggest", params={"q": "test"})

    assert response.status_code == 200
    assert response.json() == ["suggestion1"]
    mock_features.suggest.assert_called_once_with("test", limit=8)


def test_root_hero_shows_onboarding_chips(monkeypatch, tmp_path: Path):
    """首页 hero: 6 个 onboarding 示例芯片 (w3 内容接线)."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    client = TestClient(web_app.app)

    response = client.get("/")

    assert response.status_code == 200
    assert "试试从这些开始" in response.text
    for word in ("家庭健康", "知识管理", "孩子教育", "家庭旅行", "读书方法", "体检报告"):
        assert word in response.text
    assert 'href="/?q=%E5%AE%B6%E5%BA%AD%E5%81%A5%E5%BA%B7"' in response.text


# ── v2 页面测试 (onto-w2: graph 筛选 / entity 三区 / modeling / donut / 徽章) ──

_FULL_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (doc_id TEXT PRIMARY KEY, title TEXT, zone TEXT, updated_at TEXT,
    kind TEXT, canonical_path TEXT, trust_level TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS kos_entities (entity_id TEXT PRIMARY KEY, entity_type TEXT, label TEXT,
    aliases TEXT, description TEXT, zone TEXT, source TEXT, status TEXT DEFAULT 'active',
    version INTEGER, confidence REAL, created_at TEXT, updated_at TEXT, metadata TEXT);
CREATE TABLE IF NOT EXISTS kos_relations (source_id TEXT, relation_type TEXT, target_id TEXT,
    confidence REAL, source TEXT, updated_at TEXT, predicate TEXT,
    PRIMARY KEY (source_id, relation_type, target_id));
CREATE TABLE IF NOT EXISTS kos_entity_docs (entity_id TEXT, doc_id TEXT, relevance REAL DEFAULT 0.5,
    PRIMARY KEY (entity_id, doc_id));
CREATE TABLE IF NOT EXISTS kos_ontology_meta (key TEXT PRIMARY KEY, value TEXT);
"""


def _init_full_db(db_path: Path) -> None:
    """v2 页面所需真 schema + 种子数据."""
    conn = sqlite3.connect(str(db_path))
    conn.executescript(_FULL_SCHEMA)
    rows = [
        ("P:alice", "Person", "爱丽丝", "测试人物甲 — canonical at /Users/x/CARDS.md", "personal", 0.9),
        ("P:bob", "Person", "鲍勃", "测试人物乙", "personal", 0.8),
        ("O:acme", "Organization", "Acme 组织", "测试组织", "bos_registry", 0.7),
        ("C:iso", "Concept", "孤岛概念", "无文档关联, linked 筛选负向锚点", "personal", 0.5),
    ]
    conn.executemany(
        "INSERT INTO kos_entities (entity_id, entity_type, label, description, zone, confidence) "
        "VALUES (?, ?, ?, ?, ?, ?)", rows)
    conn.executemany(
        "INSERT INTO kos_relations (source_id, relation_type, target_id, predicate) VALUES (?, ?, ?, ?)",
        [("P:alice", "works_at", "O:acme", "works_at"),
         ("O:acme", "manages", "P:bob", "manages")])
    conn.executemany(
        "INSERT INTO documents (doc_id, title, zone, updated_at) VALUES (?, ?, ?, ?)",
        [("doc-1", "家书一封", "personal", "2026-12-01T10:00:00"),
         ("doc-2", "注册台账", "bos_registry", "2026-12-02T11:00:00")])
    conn.executemany(
        "INSERT INTO kos_entity_docs (entity_id, doc_id, relevance) VALUES (?, ?, ?)",
        [("P:alice", "doc-1", 0.9), ("P:alice", "doc-2", 0.5),
         ("O:acme", "doc-2", 0.6)])
    conn.execute(
        "INSERT INTO kos_ontology_meta (key, value) VALUES (?, ?)",
        ("auto_increment_run_test", '{"entities": 3}'))
    conn.commit()
    conn.close()


def test_graph_page_renders_svg_and_type_filter(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    _init_full_db(tmp_path / "kos-index.sqlite")
    client = TestClient(web_app.app)

    r = client.get("/graph")
    assert r.status_code == 200
    assert "<svg" in r.text
    assert "爱丽丝" in r.text
    assert 'href="/entity/P%3Aalice"' in r.text
    # id 自洽的关系必须画出连线 (0 连线回归锚点: w3 基线里生产库 0 连线是
    # 旧关系 slug id 与实体中文 id 悬挂的数据问题, 渲染路径用本断言钉死)
    assert 'class="grel' in r.text

    r_p = client.get("/graph", params={"type": "Person"})
    assert r_p.status_code == 200
    assert "爱丽丝" in r_p.text
    assert "Acme 组织" not in r_p.text  # Organization 被类型筛选排除

    r_z = client.get("/graph", params={"zone": "bos_registry"})
    assert r_z.status_code == 200
    assert "Acme 组织" in r_z.text
    assert "爱丽丝" not in r_z.text


def test_graph_page_limit_param_accepted(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    _init_full_db(tmp_path / "kos-index.sqlite")
    client = TestClient(web_app.app)
    for lim in (20, 60, 120, 240, 300):
        assert client.get("/graph", params={"limit": lim}).status_code == 200


def test_entity_page_three_zones_and_404(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    _init_full_db(tmp_path / "kos-index.sqlite")
    client = TestClient(web_app.app)

    r = client.get("/entity/P:alice")
    assert r.status_code == 200
    assert "属 性" in r.text
    assert "关 系" in r.text
    assert "works_at" in r.text          # 出向谓词
    assert 'href="/entity/O%3Aacme"' in r.text  # 关系链到对方实体
    assert "关 联 文 档" in r.text
    assert "家书一封" in r.text          # 桥接文档标题
    assert 'href="/doc/doc-1"' in r.text

    r_in = client.get("/entity/P:bob")
    assert r_in.status_code == 200
    assert "manages" in r_in.text        # 入向谓词

    r_404 = client.get("/entity/P:none")
    assert r_404.status_code == 404


def test_modeling_page_renders_tables(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    _init_full_db(tmp_path / "kos-index.sqlite")
    client = TestClient(web_app.app)

    r = client.get("/modeling")
    assert r.status_code == 200
    assert "类 型 系 统" in r.text
    assert "Person" in r.text
    assert "谓 词 表" in r.text
    assert "works_at" in r.text
    assert "本 体 元 信 息" in r.text
    assert "auto_increment_run_test" in r.text


def test_home_donut_renders_zone_distribution(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    _init_full_db(tmp_path / "kos-index.sqlite")
    client = TestClient(web_app.app)

    r = client.get("/")
    assert r.status_code == 200
    assert "域分布" in r.text
    assert "donut-legend" in r.text
    assert "personal" in r.text


def test_search_card_structured_badges(monkeypatch, tmp_path: Path):
    web_app = _load_web_app(monkeypatch, tmp_path)
    _init_full_db(tmp_path / "kos-index.sqlite")

    result = {
        "doc_id": "doc-1", "title": "家书一封", "zone": "personal",
        "matched": "正文命中", "source": "hybrid", "_rrf_score": 0.031,
    }
    engine = MagicMock()
    engine.search.return_value = {"results": [result], "count": 1}
    with patch.dict("sys.modules", {"kos.hybrid_search": MagicMock(HybridSearchEngine=lambda *a, **k: engine)}):
        client = TestClient(web_app.app)
        r = client.get("/", params={"q": "家书"})

    assert r.status_code == 200
    assert "src-badge" in r.text          # 匹配来源徽章
    assert "zone-badge" in r.text         # zone 徽章
    assert "score-bar" in r.text          # score 刻度条
    assert "ent-tag" in r.text            # 关联实体标签
    assert "爱丽丝" in r.text             # 桥接实体 label


def test_entities_page_lists_and_filters(monkeypatch, tmp_path: Path):
    """实体索引页: 全量列表 + type 筛选 + 名称搜索 + 详情链接."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    _init_full_db(tmp_path / "kos-index.sqlite")
    client = TestClient(web_app.app)

    r = client.get("/entities")
    assert r.status_code == 200
    assert "实体索引" in r.text
    # 默认 linked=1: 有文档关联实体可见, 孤岛被滤
    assert "爱丽丝" in r.text and "Acme 组织" in r.text
    assert "孤岛概念" not in r.text
    assert "仅关联" in r.text
    # linked=0: 孤岛视图, 只有无关联实体
    r_iso = client.get("/entities?linked=0")
    assert r_iso.status_code == 200
    assert "孤岛概念" in r_iso.text
    assert "爱丽丝" not in r_iso.text

    r2 = client.get("/entities", params={"type": "Organization"})
    assert r2.status_code == 200
    assert "Acme 组织" in r2.text
    assert "爱丽丝" not in r2.text

    r3 = client.get("/entities", params={"q": "爱丽"})
    assert r3.status_code == 200
    assert "爱丽丝" in r3.text
    assert "Acme 组织" not in r3.text
    # canonical 机器后缀展示层过滤 (J25 判例): 摘录有人读部分, 路径尾巴不进卡
    assert "测试人物甲" in r3.text
    assert "canonical at" not in r3.text

    # 实体 id 含冒号必须 URL 编码, 否则 /entity/{id} 路由解析不到
    assert "/entity/P%3Aalice" in r3.text


def test_entities_page_escapes_query(monkeypatch, tmp_path: Path):
    """q 参数回填进 input value 必须转义 (反射型 XSS 入口)."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    _init_full_db(tmp_path / "kos-index.sqlite")
    client = TestClient(web_app.app)

    r = client.get("/entities", params={"q": "<script>alert(1)</script>"})
    assert r.status_code == 200
    assert "<script>alert(1)</script>" not in r.text
    assert "&lt;script&gt;" in r.text


def test_doc_page_shows_entity_relations(monkeypatch, tmp_path: Path):
    """doc 详情页: 关联实体带类型色标 + 文档内实体关系三元组 + id 编码链接."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    _init_full_db(tmp_path / "kos-index.sqlite")
    # 补挂 doc-1 另两个实体, 使 works_at/manages 两端都在本文档实体集内
    conn = sqlite3.connect(str(tmp_path / "kos-index.sqlite"))
    conn.executemany(
        "INSERT INTO kos_entity_docs (entity_id, doc_id, relevance) VALUES (?, ?, ?)",
        [("O:acme", "doc-1", 0.6), ("P:bob", "doc-1", 0.4)])
    conn.commit()
    conn.close()
    client = TestClient(web_app.app)

    r = client.get("/doc/doc-1")
    assert r.status_code == 200
    assert "关联实体" in r.text
    assert "实体关系" in r.text
    # 三元组: 爱丽丝 —works_at→ Acme 组织; Acme —manages→ 鲍勃
    assert "—works_at→" in r.text
    assert "—manages→" in r.text
    # 实体 id 含冒号必须 URL 编码
    assert "/entity/P%3Aalice" in r.text
    assert "/entity/O%3Aacme" in r.text


def test_doc_page_toc_and_section_headers(monkeypatch, tmp_path: Path):
    """doc 详情页分节目录: body 带 >=3 个 ##/### 标题 → 目录卡 + sec-N 锚点."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    _init_full_db(tmp_path / "kos-index.sqlite")
    conn = sqlite3.connect(str(tmp_path / "kos-index.sqlite"))
    conn.execute(
        "INSERT INTO documents (doc_id, title, zone, updated_at, body) VALUES "
        "('doc-toc', '长文卡', 'personal', '2026-12-17T10:00:00', "
        "'## 甲节\n内容一\n## 乙节\n内容二\n## 丙节\n内容三')")
    conn.execute(
        "INSERT INTO kos_entity_docs (entity_id, doc_id, relevance) VALUES ('P:alice', 'doc-toc', 0.8)")
    conn.commit()
    conn.close()
    client = TestClient(web_app.app)
    r = client.get("/doc/doc-toc")
    assert r.status_code == 200
    assert "分节目录" in r.text
    assert 'href="#sec-' in r.text and 'id="sec-' in r.text
    # 短文 (无标题结构) 不渲染目录
    r2 = client.get("/doc/doc-1")
    assert r2.status_code == 200 and "分节目录" not in r2.text


def test_doc_page_no_sections_when_isolated(monkeypatch, tmp_path: Path):
    """负向: 单实体关联不渲染关系区; 零关联不渲染实体区 (不留空壳标题)."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    _init_full_db(tmp_path / "kos-index.sqlite")
    conn = sqlite3.connect(str(tmp_path / "kos-index.sqlite"))
    conn.execute(
        "INSERT INTO documents (doc_id, title, zone) VALUES ('doc-3', '孤文档', 'personal')")
    conn.commit()
    conn.close()
    client = TestClient(web_app.app)

    # doc-1 仅关联 P:alice 一个实体 → 无实体对 → 不渲染关系区
    r = client.get("/doc/doc-1")
    assert r.status_code == 200
    assert "关联实体" in r.text
    assert "实体关系" not in r.text

    # doc-3 零关联 → 实体区也不渲染
    r2 = client.get("/doc/doc-3")
    assert r2.status_code == 200
    assert "关联实体" not in r2.text
    assert "实体关系" not in r2.text


def test_spark_helpers_shape_and_colors():
    """sparkline 纯函数: 折线归一化 + 状态色带只表状态 (三铁律)."""
    from kos.web.app import _spark_band, _spark_path

    # 折线: 空输入空串; 单点退化不炸; 等差序列归一化上下边界 (28→2)
    assert _spark_path([], 260, 30) == ""
    assert _spark_path([5], 260, 30).startswith("M1.0,")
    assert _spark_path([0, 50, 100], 260, 30) == "M1.0,28.0 L130.0,15.0 L259.0,2.0"

    # 色带: ok=中性墨低透明, fail=seal 高亮; 格宽=总宽/轮数
    band = _spark_band([True, False, True], 90, 8)
    assert band.count("<rect") == 3
    assert 'fill="var(--ink3)"' in band and 'fill="var(--seal)"' in band
    assert 'width="30.00"' in band
    assert _spark_band([], 90, 8) == ""


def test_graph_ssot_view(monkeypatch, tmp_path: Path):
    """/graph ssot=1: SSOT 真实关系视图 — 实体限定关系两端, 共现关系不画 (INC-20261215g)."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    _init_full_db(tmp_path / "kos-index.sqlite")
    client = TestClient(web_app.app)
    conn = sqlite3.connect(str(tmp_path / "kos-index.sqlite"))
    # 追加: SSOT 关系两端 (Principal/房山区卫健委) + 非 SSOT 关系端点 (C:孤岛)
    conn.executemany(
        "INSERT INTO kos_entities (entity_id, entity_type, label, zone, confidence) VALUES (?,?,'x','default',0.9)",
        [("Principal", "Person"), ("房山区卫健委", "Organization"), ("C:孤岛", "Concept")])
    conn.execute(
        "UPDATE kos_entities SET label = entity_id WHERE entity_id IN ('Principal','房山区卫健委','C:孤岛')")
    conn.execute(
        "INSERT INTO kos_relations (source_id, relation_type, target_id, confidence, source, predicate) "
        "VALUES ('Principal', 'works_at', '房山区卫健委', 0.95, 'global-relations.md', 'works_at')")
    conn.execute(
        "INSERT INTO kos_relations (source_id, relation_type, target_id, confidence, source, predicate) "
        "VALUES ('Principal', 'related_to', 'C:孤岛', 0.48, 'auto', 'related_to')")
    conn.commit()
    conn.close()

    r = client.get("/graph", params={"ssot": 1})
    assert r.status_code == 200
    assert "SSOT 真实关系" in r.text
    assert "Principal" in r.text and "房山区卫健委" in r.text
    assert "C:孤岛" not in r.text  # 非 SSOT 关系两端被排除

    r2 = client.get("/graph")  # 关视图回归: 全部实体回来
    assert "C:孤岛" in r2.text
    # 谓词全景: SSOT 确认级 vs 共现派生 (全局口径, 两种视图都在)
    assert "SSOT 确认级" in r.text and "共现派生" in r2.text
    assert "works_at" in r.text and "related_to" in r2.text


def test_docs_index_page(monkeypatch, tmp_path: Path):
    """/doc 文档索引: 卡片/搜索/空态 (对齐 /entities 模式)."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    _init_full_db(tmp_path / "kos-index.sqlite")
    client = TestClient(web_app.app)

    r = client.get("/doc")
    assert r.status_code == 200
    assert "文档索引" in r.text and "按标题搜索文档" in r.text
    assert "家书一封" in r.text and "注册台账" in r.text
    assert 'href="/doc/doc-1"' in r.text

    r_q = client.get("/doc", params={"q": "家书"})
    assert "家书一封" in r_q.text and "注册台账" not in r_q.text

    r_none = client.get("/doc", params={"q": "不存在的词"})
    assert "没有匹配的文档" in r_none.text


def test_doc_page_markdown_structures(monkeypatch, tmp_path: Path):
    """doc 详情页 markdown 结构渲染: 列表/表格/引用/代码块/行内/链接白名单."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    _init_full_db(tmp_path / "kos-index.sqlite")
    body = ("## 甲节\n- 项一 **粗体**\n- 项二 `code`\n\n"
            "| a | b |\n|---|---|\n| 1 | 2 |\n"
            "> 引用一行\n\n"
            "```python\nprint(1)\n```\n"
            "[外链](https://example.com) 与 [坏链](javascript:alert(1))\n"
            "<script>alert(1)</script>")
    conn = sqlite3.connect(str(tmp_path / "kos-index.sqlite"))
    conn.execute(
        "INSERT INTO documents (doc_id, title, zone, updated_at, body) VALUES "
        "('doc-md', '渲染卡', 'personal', '2026-12-17T11:00:00', ?)", (body,))
    conn.commit()
    conn.close()
    client = TestClient(web_app.app)
    r = client.get("/doc/doc-md")
    assert r.status_code == 200
    h = r.text
    assert "<li" in h and "<b>粗体</b>" in h          # 列表 + 粗体
    assert "<table" in h and "<th>a</th>" in h        # 表格
    assert "blockquote" in h                          # 引用
    assert '<pre class="code">' in h                  # 围栏代码块
    assert 'href="https://example.com"' in h          # http(s) 链接放行
    assert 'href="javascript' not in h               # 非 http(s) 不进 href (文本可留)
    assert "<script>alert" not in h and "&lt;script&gt;" in h  # XSS 转义


# ── /onboarding 首运向导 + seeds 示例库 (wizard-w4) ──────────────


def test_onboarding_empty_db_banner(monkeypatch, tmp_path: Path):
    """向导空库态: documents=0 时顶部横幅提示先跑第 1 步, 步骤卡无完成勾选."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    _init_db(tmp_path / "kos-index.sqlite")  # 空 schema 零行
    client = TestClient(web_app.app)

    r = client.get("/onboarding")
    assert r.status_code == 200
    assert "首运向导" in r.text
    assert "你的库是空的——先跑第 1 步" in r.text
    # 四步卡都在 (空库也展示路径)
    for step in ("导入你的库", "建索引", "第一搜", "看实体"):
        assert step in r.text
    # 空库: 无完成态
    assert "step done" not in r.text
    # 建议查询芯片链到 /search (种子真实词汇)
    assert 'href="/search?q=' in r.text and "卡片盒笔记法" in r.text


def test_onboarding_full_db_steps_and_checkmark(monkeypatch, tmp_path: Path):
    """向导非空态: docs>0 时不显示空库横幅, 第 1 步显示完成勾选."""
    web_app = _load_web_app(monkeypatch, tmp_path)
    _init_full_db(tmp_path / "kos-index.sqlite")  # documents 2 行
    client = TestClient(web_app.app)

    r = client.get("/onboarding")
    assert r.status_code == 200
    assert "你的库是空的" not in r.text
    # docs>0 → 第 1 步完成 (class 含 done; 向量库未建 → 第 2 步仍待办)
    assert "step done" in r.text
    # 第 4 步实体入口
    assert 'href="/entities"' in r.text


def test_seeds_ingest_fts_smoke(monkeypatch, tmp_path: Path):
    """seeds/ 示例库: tmp KOS_HOME 经 kos ingest --dir 灌入后 FTS 能搜到种子词."""
    import os
    import subprocess

    pkg_dir = Path(__file__).resolve().parent.parent  # packages/kos
    seeds_dir = pkg_dir / "seeds"
    cli = pkg_dir / "kos-cli.py"
    assert seeds_dir.is_dir() and any(seeds_dir.glob("*.md")), "seeds 目录必须有示例 markdown"

    env = {**os.environ, "KOS_HOME": str(tmp_path)}
    r = subprocess.run(
        [sys.executable, str(cli), "ingest", "--dir", str(seeds_dir), "--zone", "示例库"],
        capture_output=True, text=True, timeout=120, cwd=str(pkg_dir), env=env)
    assert r.returncode == 0, f"ingest 失败: {r.stderr[-400:]}"

    conn = sqlite3.connect(str(tmp_path / "kos-index.sqlite"))
    n_docs = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
    assert n_docs >= 6, f"种子应灌入 >=6 篇, 实际 {n_docs}"
    # 写入与查询同一套 jieba 分词: 用实测 token 断言召回
    for token, least in (("卡片盒", 1), ("菜园", 2), ("纪要", 1)):
        hits = conn.execute(
            "SELECT COUNT(*) FROM documents_fts WHERE documents_fts MATCH ?",
            (f'"{token}"',)).fetchone()[0]
        assert hits >= least, f"FTS 搜 '{token}' 期望 >= {least}, 实际 {hits}"
    conn.close()
