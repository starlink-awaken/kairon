"""Keyword HTTP availability must distinguish unavailable from a genuine empty result."""
from __future__ import annotations

import importlib
import sqlite3
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator


@pytest.fixture
def keyword_index(monkeypatch, tmp_path):
    monkeypatch.setenv("KOS_HOME", str(tmp_path))
    from kos.config import get_artifact_path
    from kos.hybrid_search import HybridSearchEngine
    from kos.indexer import KosIndexer
    from kos.web import app as web

    def no_model(*args, **kwargs):
        pytest.fail("keyword fixture must not invoke a vector or model")

    monkeypatch.setattr(HybridSearchEngine, "_vector_search", no_model)
    assert Path(str(get_artifact_path("retrievalDatabase"))).resolve().is_relative_to(tmp_path)
    indexer = KosIndexer()
    conn = indexer._connect()
    try:
        indexer._init_schema(conn)
        conn.execute(
            "INSERT INTO documents(doc_id,title,kind,zone,status,canonical_path,trust_level,"
            "updated_at,metadata_json,body) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("fixture-1", "Orchard", "note", "beta", "active", "fixture/orchard.md",
             "trusted", "2026-12-30", "{}", "orchard fixture"),
        )
        conn.execute(
            "INSERT INTO documents_fts(doc_id,title,body,tags,canonical_path) VALUES(?,?,?,?,?)",
            ("fixture-1", "Orchard", "orchard fixture", "", "fixture/orchard.md"),
        )
        conn.commit()
    finally:
        conn.close()
    web = importlib.reload(web)
    monkeypatch.setattr(web, "_meter", lambda *args: None)
    return indexer, web


def test_keyword_http_empty_vs_missing_schema_and_warm_cache(keyword_index):
    idx, web = keyword_index
    with TestClient(web.app) as client:
        assert client.get("/api/v1/health").status_code == 200
        warm = {"q": "orchard", "mode": "keyword", "limit": 1, "zone": "beta"}
        response = client.get("/api/v1/search", params=warm)
        assert response.status_code == 200 and response.json()["count"] == 1
        empty = client.get("/api/v1/search", params={**warm, "q": "pear"})
        assert empty.status_code == 200 and empty.json()["count"] == 0
        conn = idx._connect()
        try:
            conn.execute("DROP TABLE documents_fts")
            conn.commit()
        finally:
            conn.close()
        assert client.get("/api/v1/health").status_code == 503
        for params in (warm, {**warm, "q": "pear"}, {"q": "pear", "mode": "keyword"}):
            failure = client.get("/api/v1/search", params=params)
            assert failure.status_code == 503
            assert failure.json() == {"error": "keyword index unavailable"}


def test_actual_keyword_query_error_after_readiness_does_not_become_empty(keyword_index, monkeypatch):
    _, web = keyword_index
    from kos.hybrid_search import HybridSearchEngine

    def fail_query(self, query):
        raise sqlite3.OperationalError("synthetic failure after schema probe")

    monkeypatch.setattr(HybridSearchEngine, "_prepare_fts_query", fail_query)
    with TestClient(web.app) as client:
        assert client.get("/api/v1/health").status_code == 200
        response = client.get("/api/v1/search", params={"q": "orchard", "mode": "keyword"})
        assert response.status_code == 503
        assert response.json() == {"error": "keyword index unavailable"}
    # Legacy direct callers retain their existing best-effort behavior.
    engine = HybridSearchEngine()
    try:
        assert engine.search("orchard", mode="keyword", use_cache=False)["count"] == 0
    finally:
        engine.close()


def test_published_keyword_unavailable_schema(keyword_index):
    idx, web = keyword_index
    conn = idx._connect()
    try:
        conn.execute("DROP TABLE documents_fts")
        conn.commit()
    finally:
        conn.close()
    spec = yaml.safe_load((Path(__file__).resolve().parents[1] / "docs/openapi.yaml").read_text())
    schema = spec["paths"]["/api/v1/search"]["get"]["responses"]["503"]["content"]["application/json"]["schema"]
    with TestClient(web.app) as client:
        response = client.get("/api/v1/search", params={"q": "pear", "mode": "keyword"})
        assert response.status_code == 503
        validator = Draft202012Validator({"$schema": "https://json-schema.org/draft/2020-12/schema",
                                         "$ref": schema["$ref"], "components": spec["components"]})
        validator.validate(response.json())


def test_keyword_missing_index_returns_unavailable_without_creation(monkeypatch, tmp_path):
    monkeypatch.setenv("KOS_HOME", str(tmp_path))
    from kos.config import get_artifact_path
    from kos.hybrid_search import HybridSearchEngine
    from kos.web import app as web

    def no_model(*args, **kwargs):
        pytest.fail("keyword fixture must not invoke a vector or model")

    monkeypatch.setattr(HybridSearchEngine, "_vector_search", no_model)
    path = Path(str(get_artifact_path("retrievalDatabase"))).resolve()
    assert path.is_relative_to(tmp_path) and not path.exists()
    web = importlib.reload(web)
    monkeypatch.setattr(web, "_meter", lambda *args: None)
    with TestClient(web.app) as client:
        for params in ({"q": "pear", "mode": "keyword"},
                       {"q": "pear", "mode": "keyword", "zone": "beta"}):
            response = client.get("/api/v1/search", params=params)
            assert response.status_code == 503
            assert response.json() == {"error": "keyword index unavailable"}
            assert not path.exists()
