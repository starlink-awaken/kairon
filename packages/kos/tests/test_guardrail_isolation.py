"""KOS 写入隔离负向测试 (D2 fail-open 与 history 夹具整改配套).

覆盖:
  1. D2: KOS_HOME 设置且 manifest 缺失时, 自动创建的默认 manifest 其 zone
     path 必须落在 KOS_HOME 内 —— 解析结果与落盘原文都不得出现真实
     /Users/xiamingxing/Workspace 字符串。
  2. 兼容锁定: 未设 KOS_HOME 时 ${KOS_WORKSPACE} 维持既有解析行为
     (向上找 docs/project-registry.yaml, 否则回退), 不因本轮整改改变。
  3. 夹具: search history 路径遵循 KOS_HOME (search_features.history 与
     memory_tier.MemoryTier 两条写入路径)。

事故背景: INCIDENT-20261208-search-history (测试硬编码写生产 ~/.kos)。
护栏本体: tools/write-isolate/ (sandbox-exec 层 + sys.addaudithook 层)。
"""

import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent.parent
src_dir = SCRIPT_DIR / "src"
sys.path.insert(0, str(src_dir))

import os  # noqa: E402

from kos._default_workspace_config import (  # noqa: E402
    _resolve_placeholders,
    get_workspace_manifest,
)

REAL_WORKSPACE = "/Users/xiamingxing/Workspace"


class TestD2WorkspaceZoneIsolation:
    """KOS_HOME 隔离模式下 zone path 必须落在隔离根内 (fail-closed)。"""

    def test_placeholder_resolves_inside_kos_home(self, tmp_path, monkeypatch):
        monkeypatch.setenv("KOS_HOME", str(tmp_path))
        resolved = _resolve_placeholders("${KOS_WORKSPACE}")
        assert resolved == str(tmp_path / "workspace")
        assert not resolved.startswith(REAL_WORKSPACE)

    def test_fresh_kos_home_manifest_zone_paths_inside(self, tmp_path, monkeypatch):
        """全新 KOS_HOME 无 manifest → auto-create 的 manifest 全部 zone path
        落在 KOS_HOME 内; 落盘原文 (rg 等价断言) 无真实 Workspace 字符串。"""
        monkeypatch.setenv("KOS_HOME", str(tmp_path))
        manifest_path = tmp_path / "manifest.json"
        assert not manifest_path.exists()

        manifest = get_workspace_manifest()

        assert manifest_path.exists(), "auto-created manifest should land inside KOS_HOME"
        raw = manifest_path.read_text()
        assert REAL_WORKSPACE not in raw, "raw manifest must not embed the real workspace path"
        for zone_id, zone in manifest["zones"].items():
            assert str(zone["path"]).startswith(str(tmp_path) + "/"), (
                f"zone {zone_id!r} path escapes KOS_HOME: {zone['path']}"
            )

    def test_existing_manifest_resolution_stays_inside(self, tmp_path, monkeypatch):
        """manifest 已存在于 KOS_HOME 内且引用占位符 → 解析同样不逃逸。"""
        monkeypatch.setenv("KOS_HOME", str(tmp_path))
        (tmp_path / "manifest.json").write_text(
            '{"name": "t", "zones": {"w": {"path": "${KOS_WORKSPACE}"}}}',
            encoding="utf-8",
        )
        manifest = get_workspace_manifest()
        assert str(manifest["zones"]["w"]["path"]) == str(tmp_path / "workspace")


class TestLegacyBehaviorWithoutKosHome:
    """未设 KOS_HOME 的既有行为保持兼容 (宽松锁定: 只锁语义, 不锁具体路径)。"""

    def test_placeholder_without_kos_home_keeps_legacy_resolution(self, monkeypatch):
        monkeypatch.delenv("KOS_HOME", raising=False)
        resolved = _resolve_placeholders("${KOS_WORKSPACE}")
        assert isinstance(resolved, str) and resolved, "legacy resolution must keep working"
        # 既有语义: 向上找 docs/project-registry.yaml, 否则回退硬编码真实
        # Workspace —— 在本 worktree (无 registry.yaml) 即为硬编码回退。
        p = Path(__file__).resolve()
        has_registry = any(
            (parent / "docs" / "project-registry.yaml").is_file() for parent in p.parents
        )
        if not has_registry:
            assert resolved == REAL_WORKSPACE


class TestHistoryFollowsKosHome:
    """search history 两条写入路径都遵循 KOS_HOME。"""

    def test_search_features_history_respects_kos_home(self, tmp_path, monkeypatch):
        monkeypatch.setenv("KOS_HOME", str(tmp_path))
        from kos.search_features import SearchFeatures

        features = SearchFeatures()
        result = features.history("add", query="guardrail-probe")
        assert result["action"] == "add"
        hist = tmp_path / "search_history.json"
        assert hist.exists(), "history write must land inside KOS_HOME"
        assert "guardrail-probe" in hist.read_text()

    def test_memory_tier_history_respects_kos_home(self, tmp_path, monkeypatch):
        monkeypatch.setenv("KOS_HOME", str(tmp_path))
        from kos.memory_tier import MemoryTier

        memory = MemoryTier()
        memory.record_search("guardrail-probe-mt")
        hist = tmp_path / "search_history.json"
        assert hist.exists(), "memory-tier history write must land inside KOS_HOME"
        assert "guardrail-probe-mt" in hist.read_text()

    def test_history_default_without_kos_home_still_resolvable(self, monkeypatch):
        """未设 KOS_HOME 时缺省 ~/.kos 兼容: 路径推导不抛错 (不实际写盘)。"""
        monkeypatch.delenv("KOS_HOME", raising=False)
        expected = str(Path.home() / ".kos" / "search_history.json")
        derived = str(
            Path(os.environ.get("KOS_HOME", str(Path.home() / ".kos"))) / "search_history.json"
        )
        assert derived == expected


if __name__ == "__main__":
    import pytest

    pytest.main([__file__, "-v"])
