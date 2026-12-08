# ruff: noqa
"""KOS 路径审计: 枚举命令触及的持久化路径并验证隔离 (fail-closed).

用途: 在 KOS_HOME=<隔离目录> 下运行 ingest/search/withdraw/rebuild-fts 前,
枚举这些命令将读写的 DB/索引/manifest/zone 路径, 逐一验证解析结果都落在
隔离根内; 任一路径逃逸隔离根 (如 Path.home()/~/.kos 硬编码) 则 ok=False,
调用方必须停工, 不得运行任何摄入/索引命令.

注意: 本模块只做字符串/路径解析, 不写盘. get_zone_path 等仅返回路径字符串.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from kos.config import (  # type: ignore[import-not-found]
    get_artifact_path,
    get_documents_root,
    get_vault_ops_dir,
)


def _is_within(child: Path, root: Path) -> bool:
    try:
        child.relative_to(root)
        return True
    except ValueError:
        return False


def enumerate_workspace_paths() -> dict[str, str]:
    """枚举 ingest/search/withdraw/rebuild-fts 命令面触及的持久化路径 (只解析, 不写盘)."""
    vault = Path(str(get_vault_ops_dir()))
    paths: dict[str, str] = {
        "vault_ops_dir": str(vault),
        "retrieval_database": str(get_artifact_path("retrievalDatabase")),
        "manifest": str(vault / "manifest.json"),
        "documents_root": str(get_documents_root()),
    }
    try:
        from kos._default_workspace_config import get_zone_path  # type: ignore[import-not-found]

        paths["zone_dir"] = str(get_zone_path("audit-probe"))
    except Exception:
        pass
    return paths


def audit_isolation(expected_root: str | Path) -> dict[str, Any]:
    """验证全部枚举路径都位于 expected_root 内.

    fail-closed: KOS_HOME 未设置, 或任一路径 resolve 后逃逸隔离根 → ok=False.
    """
    root = Path(expected_root).expanduser().resolve()
    findings: dict[str, dict[str, Any]] = {}
    ok = True

    kos_home = os.environ.get("KOS_HOME")
    if not kos_home:
        ok = False
        findings["kos_home_env"] = {
            "path": None,
            "inside_isolation_root": False,
            "error": "KOS_HOME not set",
        }
    else:
        findings["kos_home_env"] = {
            "path": str(Path(kos_home).expanduser().resolve()),
            "inside_isolation_root": _is_within(Path(kos_home).expanduser().resolve(), root),
        }
        if not findings["kos_home_env"]["inside_isolation_root"]:
            ok = False

    for name, raw in enumerate_workspace_paths().items():
        resolved = Path(raw).expanduser().resolve()
        inside = _is_within(resolved, root)
        findings[name] = {"path": str(resolved), "inside_isolation_root": inside}
        if not inside:
            ok = False

    return {"ok": ok, "isolation_root": str(root), "paths": findings}
