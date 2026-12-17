"""KOS License — MVP 买断档验签壳 (零新依赖).

本地共享密钥验签: stdlib hmac + hashlib, 防手滑输错 + 防随机编造, 不防逆向.

Key 格式: KOS-<hex16>-<hmac8>
  - hex16: user_id 的 SHA-256 指纹前 16 位 (稳定匿名标识, 同一 user_id 签发同一 key)
  - hmac8: HMAC-SHA256(KOS_LICENSE_SECRET, "kos-license-v1:<hex16>") 前 8 位

激活文件: {KOS_HOME}/config/license.key (单行 key 文本)
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import sys
from pathlib import Path

SECRET_ENV = "KOS_LICENSE_SECRET"  # noqa: S105 — 环境变量名, 非密钥值
_PLAN_PRO = "Pro"
_PLAN_FREE = "Free"
_KEY_RE = re.compile(r"^KOS-([0-9a-f]{16})-([0-9a-f]{8})$")


def _user_digest(user_id: str) -> str:
    return hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:16]


def _mac(secret: bytes, hex16: str) -> str:
    return hmac.new(secret, f"kos-license-v1:{hex16}".encode(), hashlib.sha256).hexdigest()[:8]


def _load_secret() -> bytes | None:
    val = os.environ.get(SECRET_ENV, "").strip()
    return val.encode("utf-8") if val else None


def generate_license(user_id: str) -> str:
    """为 user_id 签发 license key (开发工具).

    KOS_LICENSE_SECRET 未设置时生成新密钥并打印保存提示 (密钥不入 git).
    """
    secret = _load_secret()
    if secret is None:
        import secrets

        secret = secrets.token_hex(32).encode("utf-8")
        print(
            f"[license] 未设置 {SECRET_ENV}, 已生成新密钥 (请妥善保存, 之后签发/验证均需它):\n"
            f"export {SECRET_ENV}={secret.decode()}",
            file=sys.stderr,
        )
    hex16 = _user_digest(user_id)
    return f"KOS-{hex16}-{_mac(secret, hex16)}"


def verify_license(key: str) -> dict:
    """验证 key: 格式 + HMAC. 返回 {valid: bool, user_id: str | None}.

    user_id 为 key 携带的指纹标识 (hex16); 无 KOS_LICENSE_SECRET 时一律 invalid.
    """
    if not isinstance(key, str):
        return {"valid": False, "user_id": None}
    m = _KEY_RE.match(key.strip())
    if not m:
        return {"valid": False, "user_id": None}
    secret = _load_secret()
    if secret is None:
        return {"valid": False, "user_id": None}
    hex16, mac = m.group(1), m.group(2)
    if not hmac.compare_digest(mac, _mac(secret, hex16)):
        return {"valid": False, "user_id": None}
    return {"valid": True, "user_id": hex16}


def _license_key_path() -> Path:
    kos_home = Path(os.environ.get("KOS_HOME", str(Path.home() / ".kos")))
    return kos_home / "config" / "license.key"


def activate_license(key: str) -> dict:
    """验证并激活: 通过则写 {KOS_HOME}/config/license.key, 失败不落盘.

    返回 {activated, user_id, plan, error?} — error 仅在 key 无效时出现.
    """
    result = verify_license(key)
    if not result["valid"]:
        return {
            "activated": False,
            "user_id": None,
            "plan": _PLAN_FREE,
            "error": "invalid key (格式/HMAC 不符, 或未设置 KOS_LICENSE_SECRET)",
        }
    path = _license_key_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(key.strip() + "\n", encoding="utf-8")
    return {"activated": True, "user_id": result["user_id"], "plan": _PLAN_PRO}


def is_activated() -> dict:
    """读 {KOS_HOME}/config/license.key 判定激活档位.

    返回 {activated: bool, user_id: str | None, plan: "Pro" | "Free"}.
    """
    path = _license_key_path()
    if not path.is_file():
        return {"activated": False, "user_id": None, "plan": _PLAN_FREE}
    try:
        key = path.read_text(encoding="utf-8").strip()
    except OSError:
        return {"activated": False, "user_id": None, "plan": _PLAN_FREE}
    result = verify_license(key)
    if result["valid"]:
        return {"activated": True, "user_id": result["user_id"], "plan": _PLAN_PRO}
    return {"activated": False, "user_id": None, "plan": _PLAN_FREE}
