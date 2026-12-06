"""PITFALL-GAT-018 姊妹: agora stdio house-envelope 模式合同。

agora resolver 对 transport=stdio 的服务往子进程 **stdin** 写 house 信封
``{"args": [...], "kwargs": {...}}`` 且不传任何 argv。kos.cli 的
``--agora-stdin`` 模式必须:
1. 剥离该标志后正常完成 argparse (query 位置参数此时可缺省);
2. 把 envelope kwargs 直派给对应子命令函数 (search → cmd_search);
3. stdout 只输出裸 JSON result (resolver 契约: returncode==0 → json.loads(stdout))。
"""

from __future__ import annotations

import io
import json
import sys
from unittest import mock

import pytest
from kos.cli import __main__ as cli_main


@pytest.fixture
def _agora_stdin_argv(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sys, "argv", ["kos", "search", "--agora-stdin"])


def _feed_envelope(monkeypatch: pytest.MonkeyPatch, envelope: dict) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(envelope)))


def test_envelope_kwargs_dispatch_and_bare_json_stdout(
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    _agora_stdin_argv,
) -> None:
    _feed_envelope(
        monkeypatch,
        {"args": [], "kwargs": {"query": "probe", "limit": 1}},
    )
    fake = {"query": "probe", "limit": 1, "results": [{"title": "hit"}]}
    calls: dict = {}
    with mock.patch.object(cli_main, "cmd_search", side_effect=lambda **kw: (calls.update(kw=kw), fake)[1]):
        cli_main.main()

    out = capsys.readouterr().out.strip()
    assert json.loads(out) == fake  # 裸 result, 无包装
    assert calls["kw"] == {"query": "probe", "limit": 1}


def test_envelope_without_query_parses_positional_default(
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    _agora_stdin_argv,
) -> None:
    """envelope 不带 query → argparse nargs='?' 缺省 None → cmd_search 收 None。"""
    _feed_envelope(monkeypatch, {"args": [], "kwargs": {}})
    seen: dict = {}
    with mock.patch.object(
        cli_main, "cmd_search", side_effect=lambda **kw: (seen.update(kw=kw), {"results": []})[1]
    ):
        cli_main.main()

    assert seen["kw"] == {}  # 未注入任何多余 kwargs
    assert "error" not in capsys.readouterr().out  # 走的是正常分发


def test_unsupported_subcommand_returns_structured_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    monkeypatch.setattr(sys, "argv", ["kos", "status", "--agora-stdin"])
    _feed_envelope(monkeypatch, {"args": [], "kwargs": {}})

    cli_main.main()

    out = capsys.readouterr().out.strip()
    payload = json.loads(out)
    assert payload["error"].startswith("agora-stdin: subcommand 'status'")
    assert "cmd_search" not in out


def test_malformed_envelope_fails_closed(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """坏 JSON / 非 dict kwargs 必须 fail-closed, 不得静默按空 envelope 吞掉。"""
    monkeypatch.setattr(sys, "argv", ["kos", "search", "--agora-stdin"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("not-json-at-all"))

    calls: dict = {}
    with mock.patch.object(cli_main, "cmd_search", side_effect=lambda **kw: calls.update(kw=kw)):
        with pytest.raises(json.JSONDecodeError):
            cli_main.main()

    assert calls == {}  # 未分发


def test_positional_query_cli_path_unchanged(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """非 agora 模式: 位置 query 照常进路由链 (nargs='?' 不破坏既有用法)。"""
    monkeypatch.setattr(sys, "argv", ["kos", "search", "hello", "--json"])
    fake = {"query": "hello", "results": []}
    calls: dict = {}
    with mock.patch.object(
        cli_main,
        "cmd_search",
        side_effect=lambda *a, **kw: (calls.update(args=a, kw=kw), fake)[1],
    ):
        with mock.patch.object(cli_main, "_print_json_output") as pj:
            cli_main.main()

    assert calls["args"] and calls["args"][0] == "hello"
    pj.assert_called_once()  # --json 路径走 _print_json_output
