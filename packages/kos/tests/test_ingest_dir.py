"""--dir Obsidian vault 直迁测试 (frontmatter tags/zone/aliases 语义映射 + 零写入纪律).

纪律: 全部 tmp_path fixture, 绝不触生产库 — _load_kos_indexer_class 被
monkeypatch 成 db_path 钉死在 tmp_path 的隔离子类, 双保险。
"""

from pathlib import Path
from types import SimpleNamespace

import pytest
from kos.commands import ingest

NOTE_A = """---
tags: java, kotlin
aliases: JVM 笔记, Java 手记
---

# Java 学习笔记

正文内容 alpha。
"""

NOTE_B = """---
zone: personal
tags: diary sleep
---

# 睡眠记录

昨晚睡了八小时。
"""

NOTE_C = "# 无 frontmatter 的笔记\n\n普通内容。\n"


def _make_vault(root: Path) -> None:
    (root / "note-a.md").write_text(NOTE_A, encoding="utf-8")
    sub = root / "sub"
    sub.mkdir()
    (sub / "note-b.md").write_text(NOTE_B, encoding="utf-8")
    (root / "note-c.md").write_text(NOTE_C, encoding="utf-8")
    obsidian = root / ".obsidian"
    obsidian.mkdir()
    (obsidian / "app.json").write_text("{}", encoding="utf-8")
    (obsidian / "templates.md").write_text("# 模板\n不应被摄入\n", encoding="utf-8")
    trash = root / ".trash"
    trash.mkdir()
    (trash / "deleted.md").write_text("# 已删\n不应被摄入\n", encoding="utf-8")


def _ns(root: Path, **kwargs) -> SimpleNamespace:
    base = {"path": None, "dry_run": False, "verbose": False, "zone": None, "files": None, "dir_mode": str(root)}
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_vault_dry_run_reports_and_writes_nothing(tmp_path, capsys, monkeypatch):
    root = tmp_path / "vault"
    root.mkdir()
    _make_vault(root)

    def _no_store(record):  # pragma: no cover - dry-run 落库即测试失败
        raise AssertionError("dry-run must not store anything")

    monkeypatch.setattr(ingest, "_store_document", _no_store)

    result = ingest.ingest_command(_ns(root, dry_run=True))
    out = capsys.readouterr().out

    assert result["ok"] is True
    assert result["dry_run"] is True
    assert result["found"] == 3  # .obsidian/templates.md 与 .trash/deleted.md 被跳过
    assert result["indexed"] == 0
    assert "发现 3 篇" in out
    assert "tags top10" in out and "java(1)" in out and "kotlin(1)" in out
    assert "zone 推断" in out and "default(2)" in out and "personal(1)" in out
    assert "Java 学习笔记" in out  # 标题样例
    assert "JVM" in out  # 实体别名候选进报告
    assert result["total_chars"] > 0


def test_vault_ingest_stores_docs_tags_in_fts_and_skips_obsidian(tmp_path, monkeypatch):
    from kos.indexer import engine

    db_path = tmp_path / "isolated.sqlite"

    class _IsolatedKosIndexer(engine.KosIndexer):
        def __init__(self):
            super().__init__()
            self.db_path = db_path

    monkeypatch.setattr(ingest, "_load_kos_indexer_class", lambda: _IsolatedKosIndexer)

    root = tmp_path / "vault"
    root.mkdir()
    _make_vault(root)

    result = ingest.ingest_command(_ns(root))

    assert result["ok"] is True
    assert result["found"] == 3
    assert result["indexed"] == 3

    import sqlite3

    conn = sqlite3.connect(db_path)
    try:
        canonical = {row[0] for row in conn.execute("SELECT canonical_path FROM documents")}
        assert canonical == {
            "kos::default::note-a.md",
            "kos::personal::sub/note-b.md",  # frontmatter zone 生效
            "kos::default::note-c.md",
        }
        assert not any(".obsidian" in c or ".trash" in c for c in canonical)

        # tags 进了检索面: fts tags 列可 MATCH 命中
        hits = conn.execute(
            "SELECT doc_id FROM documents_fts WHERE documents_fts MATCH 'tags:java'"
        ).fetchall()
        doc_ids = {row[0] for row in conn.execute("SELECT doc_id FROM documents WHERE canonical_path='kos::default::note-a.md'")}
        assert [h[0] for h in hits] and set(h[0] for h in hits) == doc_ids

        # aliases 不建实体, 存 metadata 供反查
        meta_row = conn.execute(
            "SELECT metadata_json FROM documents WHERE canonical_path='kos::default::note-a.md'"
        ).fetchone()
        assert "JVM" in meta_row[0]
    finally:
        conn.close()


def test_vault_cli_zone_overrides_frontmatter(tmp_path, capsys, monkeypatch):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "note.md").write_text("---\nzone: personal\n---\n# 标题\n", encoding="utf-8")

    stored = []
    monkeypatch.setattr(ingest, "_store_document", lambda record: stored.append(record))

    result = ingest.ingest_command(_ns(root, zone="work"))
    assert result["indexed"] == 1
    assert stored[0]["zone"] == "work"
    assert stored[0]["canonical_path"] == "kos::work::note.md"


def test_vault_dir_and_files_are_mutually_exclusive(tmp_path, capsys):
    result = ingest.ingest_command(
        SimpleNamespace(path=None, dry_run=False, verbose=False, zone=None,
                        files=["x.md"], dir_mode=str(tmp_path))
    )
    assert result["ok"] is False
    assert "互斥" in capsys.readouterr().err


def test_vault_dir_missing_directory_fails_clean(tmp_path, capsys):
    result = ingest.ingest_command(_ns(tmp_path / "nope"))
    assert result["ok"] is False
    assert "not a directory" in capsys.readouterr().err


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("---\ntags: a, b\n---\n正文", {"tags": "a, b"}),
        ("---\ntags: [a, b]\n---\n", {"tags": "a, b"}),  # flow list 括号剥掉
        ("---\nzone: 'quoted'\n---\n", {"zone": "quoted"}),  # 引号剥掉
        ("---\nBROKEN\n---\n", {}),  # 非 key: value 行忽略
        ("# 没有 frontmatter\n", {}),
        ("---\n未闭合\n", {}),  # 没有第二个 ---, 整块不认
    ],
)
def test_parse_frontmatter_variants(raw, expected):
    assert ingest._parse_frontmatter(raw) == expected


def test_split_frontmatter_list_drops_hash_prefix():
    assert ingest._split_frontmatter_list("#java kotlin,  ") == ["java", "kotlin"]
    assert ingest._split_frontmatter_list("") == []
