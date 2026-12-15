"""订阅匹配的时间戳口径测试 (INC-20261215e).

根因: documents.updated_at 是紧凑 14 位 (20261215114031), kos_subscriptions.last_check
是 ISO (2026-12-15T16:55:41.072869). 直接字符串比较时 '1' (0x31) > '-' (0x2d) 恒真,
全部 3 万篇文档都被算作 "新文档", 订阅每轮刷出 10 条幻影匹配.
"""

from __future__ import annotations

import sqlite3

from kos.agent.subscription import SubscriptionService

SCHEMA = """
CREATE TABLE documents (
    doc_id TEXT PRIMARY KEY,
    title TEXT,
    zone TEXT,
    canonical_path TEXT,
    updated_at TEXT
);
CREATE VIRTUAL TABLE documents_fts USING fts5(doc_id UNINDEXED, title);
CREATE TABLE kos_subscriptions (
    sub_id TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    subscriber_id TEXT NOT NULL,
    threshold REAL DEFAULT 0.5,
    created_at TEXT NOT NULL,
    last_check TEXT NOT NULL,
    active INTEGER DEFAULT 1
);
"""


def _mkdb(tmp_path) -> str:
    p = str(tmp_path / "sub.sqlite")
    c = sqlite3.connect(p)
    c.executescript(SCHEMA)
    c.execute(
        "INSERT INTO documents VALUES (?,?,?,?,?)",
        ("doc-1", "knowledge management overview", "default", "kos::default::a.md", "20261215114031"),
    )
    c.execute("INSERT INTO documents_fts(doc_id, title) VALUES (?,?)", ("doc-1", "knowledge management overview"))
    c.commit()
    c.close()
    return p


def _sub_last_check(db: str, last_check: str) -> str:
    c = sqlite3.connect(db)
    c.execute(
        "INSERT INTO kos_subscriptions(sub_id, topic, subscriber_id, threshold, created_at, last_check, active)"
        " VALUES ('s1','knowledge','tester',0.5,'2026-12-15T00:00:00','" + last_check + "',1)"
    )
    c.commit()
    c.close()
    return "s1"


def test_iso_last_check_does_not_produce_phantom_matches(tmp_path):
    """ISO last_check (晚于文档时间) 不应把旧文档当新匹配."""
    db = _mkdb(tmp_path)
    _sub_last_check(db, "2026-12-15T16:55:41.072869")

    out = SubscriptionService(db_path=db).check_matches("s1")

    assert out["new_matches"] == 0, out
    assert out["documents"] == []


def test_old_last_check_still_matches(tmp_path):
    """真正更早的 last_check 仍需正常命中 (修复不能把功能改死)."""
    db = _mkdb(tmp_path)
    _sub_last_check(db, "2024-01-01T00:00:00.000000")

    out = SubscriptionService(db_path=db).check_matches("s1")

    assert out["new_matches"] == 1, out
    assert out["documents"][0]["doc_id"] == "doc-1"