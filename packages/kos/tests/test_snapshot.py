"""kos snapshot 命令轻量测试 (不动真实 KOS_HOME)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from kos.commands.snapshot import _backup_sqlite, snapshot_command


def test_backup_sqlite_consistency(tmp_path: Path) -> None:
    src = tmp_path / "src.sqlite"
    conn = sqlite3.connect(str(src))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    conn.executemany("INSERT INTO t (v) VALUES (?)", [("x" * 10,) for _ in range(100)])
    conn.commit()
    conn.close()

    dst = tmp_path / "out" / "dst.sqlite"
    size = _backup_sqlite(src, dst)
    assert size > 0
    check = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
    assert check.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 100
    check.close()


def test_snapshot_and_prune(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "kos"
    home.mkdir()
    (home / "kos-index.sqlite").write_bytes(b"")  # 占位 (backup API 需要合法库, 换真库)
    conn = sqlite3.connect(str(home / "kos-index.sqlite"))
    conn.execute("CREATE TABLE t (id INTEGER)")
    conn.commit()
    conn.close()
    (home / "config.json").write_text("{}")
    monkeypatch.setenv("KOS_HOME", str(home))

    r1 = snapshot_command(keep=1)
    assert (Path(r1["snapshot"]) / "config.json").exists()
    assert (Path(r1["snapshot"]) / "SNAPSHOT.json").exists()

    # 第二次快照 + keep=1 → 第一次被清
    r2 = snapshot_command(keep=1)
    assert r1["snapshot"] != r2["snapshot"]
    assert any("kos-snapshot-" in p for p in r2["pruned"])
    assert not Path(r1["snapshot"]).exists()


def test_cycle_snapshot_guard_skips_recent(tmp_path: Path, monkeypatch) -> None:
    """cycle 快照守卫: 距上次快照 < 20h 则跳过 (每日一次语义)."""
    from kos.maintenance.cycle_tasks import run_snapshot

    home = tmp_path / "kos"
    (home / "snapshots" / "kos-snapshot-20260101T000000Z").mkdir(parents=True)
    monkeypatch.setenv("KOS_HOME", str(home))

    r = run_snapshot()
    assert r["skipped"] is True
    assert r["newest"].startswith("kos-snapshot-")


def test_cycle_snapshot_runs_when_none_exists(tmp_path: Path, monkeypatch) -> None:
    """无历史快照 → 执行一次并落盘."""
    from kos.maintenance.cycle_tasks import run_snapshot

    home = tmp_path / "kos"
    home.mkdir()
    monkeypatch.setenv("KOS_HOME", str(home))

    r = run_snapshot(keep=2)
    assert r["skipped"] is False
    assert (home / "snapshots" / r["snapshot"]).is_dir()
