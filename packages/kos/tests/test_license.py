"""Tests for kos.license — MVP 买断档验签壳."""

import hashlib
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

TEST_SECRET = "9f1c2a4b6e8d0f3a5c7b9d1e3f5a7c9b"  # noqa: S105 — 测试夹具假 secret，非真实凭据


def _make(monkeypatch):
    monkeypatch.setenv("KOS_LICENSE_SECRET", TEST_SECRET)
    import kos.license as lic

    return lic


def test_valid_key_verifies(monkeypatch):
    lic = _make(monkeypatch)
    key = lic.generate_license("user-xia-001")
    result = lic.verify_license(key)
    assert result["valid"] is True
    assert result["user_id"] == hashlib.sha256(b"user-xia-001").hexdigest()[:16]
    # 同一 user_id 签发确定性 (指纹稳定)
    assert lic.generate_license("user-xia-001") == key


def test_tampered_key_fails(monkeypatch):
    lic = _make(monkeypatch)
    key = lic.generate_license("user-xia-001")
    prefix, hex16, mac = key.split("-")
    flip = "0" if mac[0] != "0" else "1"
    tampered = f"{prefix}-{hex16}-{flip}{mac[1:]}"
    assert lic.verify_license(tampered)["valid"] is False


def test_garbage_format_invalid(monkeypatch):
    lic = _make(monkeypatch)
    for bad in ["hello", "KOS-xyz", "KOS-0123456789abcdef-only7", "KOS-0123456789abcdef-deadbeef-extra"]:
        assert lic.verify_license(bad)["valid"] is False, bad
    assert lic.verify_license("")["valid"] is False


def test_not_activated_defaults_to_free(monkeypatch, tmp_path):
    monkeypatch.setenv("KOS_HOME", str(tmp_path))
    lic = _make(monkeypatch)
    assert lic.is_activated() == {"activated": False, "user_id": None, "plan": "Free"}


def test_activated_key_file_upgrades_to_pro(monkeypatch, tmp_path):
    monkeypatch.setenv("KOS_HOME", str(tmp_path))
    lic = _make(monkeypatch)
    key = lic.generate_license("user-xia-001")
    license_dir = tmp_path / "config"
    license_dir.mkdir()
    (license_dir / "license.key").write_text(key + "\n", encoding="utf-8")
    state = lic.is_activated()
    assert state["activated"] is True
    assert state["plan"] == "Pro"
    assert state["user_id"] == hashlib.sha256(b"user-xia-001").hexdigest()[:16]


def test_verify_without_secret_is_invalid(monkeypatch):
    monkeypatch.delenv("KOS_LICENSE_SECRET", raising=False)
    import kos.license as lic

    key = "KOS-0123456789abcdef-deadbeef0"  # 格式合法但无密钥可验
    assert lic.verify_license(key)["valid"] is False


def test_activate_writes_key_and_upgrades(monkeypatch, tmp_path):
    monkeypatch.setenv("KOS_HOME", str(tmp_path))
    lic = _make(monkeypatch)
    key = lic.generate_license("user-act-001")
    res = lic.activate_license(key)
    assert res["activated"] is True
    assert res["plan"] == "Pro"
    assert res["user_id"] == hashlib.sha256(b"user-act-001").hexdigest()[:16]
    assert (tmp_path / "config" / "license.key").is_file()
    assert lic.is_activated()["plan"] == "Pro"


def test_activate_rejects_bad_key_without_writing(monkeypatch, tmp_path):
    monkeypatch.setenv("KOS_HOME", str(tmp_path))
    lic = _make(monkeypatch)
    res = lic.activate_license("KOS-0000000000000000-00000000")
    assert res["activated"] is False
    assert res["plan"] == "Free"
    assert "error" in res
    assert not (tmp_path / "config" / "license.key").exists()
    assert lic.is_activated() == {"activated": False, "user_id": None, "plan": "Free"}
