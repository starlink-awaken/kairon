"""ingest _build_record 的 body 分词判例 (2026-12-16).

fts5 unicode61 把连续汉字当一个 token — 不分词的中文正文检索恒不可达
(「杀不死」零命中判例)。md 卡的 body 必须过 jieba 空格分词; title 保留
原文保 web 展示可读性。
"""

from __future__ import annotations

from pathlib import Path

from kos.commands.ingest import _build_record


def test_build_record_body_is_tokenized(tmp_path: Path):
    src = tmp_path / "card.md"
    src.write_text(
        "# 运维判例\n\nkickstart 不带 -k 杀不死旧进程，必须重启。\n",
        encoding="utf-8",
    )
    rec = _build_record(src, tmp_path, zone="test")
    # title 保留原文 (人读)
    assert rec["title"] == "运维判例"
    # body 是分词形态: 含空格分隔的中文 token, 且不再含连续「杀不死旧进程」
    assert " " in rec["body"]
    assert "杀不死旧进程" not in rec["body"]
    # 英文 token 原样可达
    assert "kickstart" in rec["body"]


def test_build_record_txt_body_tokenized(tmp_path: Path):
    src = tmp_path / "note.txt"
    src.write_text("家庭健康档案的年度更新记录", encoding="utf-8")
    rec = _build_record(src, tmp_path, zone="test")
    assert " " in rec["body"] and "家庭健康档案" not in rec["body"]
