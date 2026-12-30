"""Real local keyword lookup must scope candidates before applying result limits."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def indexed_orchard(monkeypatch, tmp_path):
    monkeypatch.setenv("KOS_HOME", str(tmp_path))
    from kos.config import get_artifact_path
    from kos.hybrid_search import HybridSearchEngine
    from kos.indexer import KosIndexer

    def no_vector(*args, **kwargs):
        pytest.fail("keyword-only fixture must not invoke the vector/model path")

    monkeypatch.setattr(HybridSearchEngine, "_vector_search", no_vector)
    assert str(get_artifact_path("retrievalDatabase")).startswith(str(tmp_path))
    conn = KosIndexer()._connect()
    try:
        KosIndexer()._init_schema(conn)
        for doc_id, title, zone, path, body in [
            ("alpha-1", "Orchard design", "alpha", "CARDS/alpha.md", "orchard orchard alpha fixture"),
            ("beta-1", "Orchard maintenance", "beta", "fixture/beta.md", "orchard beta fixture"),
        ]:
            conn.execute(
                "INSERT INTO documents(doc_id,title,kind,zone,status,canonical_path,"
                "trust_level,updated_at,metadata_json,body) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (doc_id, title, "note", zone, "active", path, "trusted", "2026-12-30", "{}", body),
            )
            conn.execute(
                "INSERT INTO documents_fts(doc_id,title,body,tags,canonical_path) VALUES(?,?,?,?,?)",
                (doc_id, title, body, "", path),
            )
        conn.commit()
    finally:
        conn.close()
    return tmp_path


def ids(result):
    return [r["doc_id"] for r in result["results"]]


def test_scoped_keyword_prelimit_and_cache_isolation(indexed_orchard):
    from kos.hybrid_search import HybridSearchEngine

    engine = HybridSearchEngine()
    try:
        assert ids(engine.search("orchard", mode="keyword", limit=1)) == ["alpha-1"]
        assert ids(engine.search("orchard", mode="keyword", limit=1, zone="beta")) == ["beta-1"]
        assert ids(engine.search("orchard", mode="keyword", limit=1, zone="alpha")) == ["alpha-1"]
        assert ids(engine.search("orchard", mode="keyword", limit=1, zone="beta")) == ["beta-1"]
        assert ids(engine.search("orchard", mode="keyword", limit=1)) == ["alpha-1"]
        assert ids(engine.search("pear", mode="keyword", limit=1, zone="beta")) == []
    finally:
        engine.close()
    # A separate instance exercises durable cache keys as well as in-process keys.
    reopened = HybridSearchEngine()
    try:
        result = reopened.search("orchard", mode="keyword", limit=1, zone="beta")
        assert ids(result) == ["beta-1"]
        assert result["cache_hit"] == "L2"
    finally:
        reopened.close()


def test_graph_arm_never_reintroduces_other_zone(indexed_orchard):
    from kos.hybrid_search import HybridSearchEngine
    from kos.indexer import KosIndexer

    conn = KosIndexer()._connect()
    try:
        conn.execute("INSERT INTO kos_entities(entity_id,entity_type,label) VALUES ('concept-1','concept','orchard')")
        conn.execute("INSERT INTO kos_entity_docs(entity_id,doc_id,relevance) VALUES ('concept-1','alpha-1',1.0)")
        conn.execute("INSERT INTO kos_entity_docs(entity_id,doc_id,relevance) VALUES ('concept-1','beta-1',0.5)")
        conn.commit()
    finally:
        conn.close()
    engine = HybridSearchEngine()
    try:
        result = engine.search("orchard", mode="keyword", limit=1, zone="beta", use_cache=False)
        assert ids(result) == ["beta-1"]
        assert all(row["zone"] == "beta" for row in result["results"])
        assert result["sources"]["graph"] == 1
    finally:
        engine.close()


def test_web_keyword_zone_returns_actual_match_for_top_one(indexed_orchard, monkeypatch):
    import importlib

    from kos.web import app as web
    web = importlib.reload(web)
    # Accounting and history persistence are not the feature under test.
    monkeypatch.setattr(web, "_meter", lambda *args: None)
    with TestClient(web.app) as client:
        base = {"q": "orchard", "mode": "keyword", "limit": 1}
        unscoped = client.get("/api/v1/search", params=base)
        assert unscoped.status_code == 200 and ids(unscoped.json()) == ["alpha-1"]
        scoped = client.get("/api/v1/search", params={**base, "zone": "beta"})
        assert scoped.status_code == 200 and ids(scoped.json()) == ["beta-1"]
        actual_empty = client.get("/api/v1/search", params={**base, "zone": "beta", "q": "pear"})
        assert actual_empty.status_code == 200 and actual_empty.json()["count"] == 0
        unknown = client.get("/api/v1/search", params={**base, "zone": "missing-fixture-zone"})
        assert unknown.status_code == 422
