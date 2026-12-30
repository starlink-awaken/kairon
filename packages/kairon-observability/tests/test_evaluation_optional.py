"""Base telemetry must not pull an independent semantic evaluation runtime."""

from __future__ import annotations

import builtins
import importlib.util
import tomllib
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1]


def test_evaluation_dependency_is_explicit_and_dev_tests_retained():
    config = tomllib.loads((PACKAGE / "pyproject.toml").read_text())
    assert all(not value.startswith("deepeval") for value in config["project"]["dependencies"])
    assert "deepeval>=4.0.6" in config["project"]["optional-dependencies"]["evaluation"]
    assert "deepeval>=4.0.6" in config["dependency-groups"]["dev"]


def test_missing_evaluator_has_actionable_error(monkeypatch):
    original = builtins.__import__

    def blocked(name, *args, **kwargs):
        if name == "deepeval" or name.startswith("deepeval."):
            raise ModuleNotFoundError("fixture: evaluator unavailable", name="deepeval")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked)
    spec = importlib.util.spec_from_file_location(
        "vibeops_without_extra", PACKAGE / "src/kairon_observability/vibeops.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with pytest.raises(ImportError, match=r"kairon-observability\[evaluation\]"):
        spec.loader.exec_module(module)
