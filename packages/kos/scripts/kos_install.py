#!/usr/bin/env python3
"""kos 产品化安装器 — 新机从零到服务在役 (macOS launchd 全套).

沉淀 2026-12-12/13 两日全部部署判例 (INC-20261213a-f + plist/env/cache 系列):
  1. bash -lc 内联 env (plist EnvironmentVariables 曾静默丢失 — 命令串内联最可靠)
  2. OMLX_EMBED_MODEL 必须显式 (丢失 → semantic status=model_mismatch → 向量臂静默禁用)
  3. KOS_HOME 显式绝对路径 (占位符耦合事故根源, 见 indexer 守卫注释)
  4. venv python 直连 (uv run 在 launchd 下有环境锁挂死风险)
  5. 三服务分离: web / indexer / cycle 互不拖累
  6. 安装后验证: health + 新词检索 (固定词会命中 search_cache 假阴性)

幂等 (生产键保护): 已存在的 com.kos.* plist 一律「已安装, 跳过」, 绝不覆盖/重启
在役服务; 只有首次落地 (plist 不存在) 才写入并 bootstrap.

用法 (目标机):
    python3 kos_install.py --kos-home ~/kos-hub/data            # --kairon 默认按脚本位置推导
    python3 kos_install.py --check --kos-home ~/kos-hub/data    # 只环境自检, 零写入
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

PLIST_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key><string>{label}</string>
	<key>ProgramArguments</key>
	<array>
		<string>/bin/bash</string>
		<string>-lc</string>
		<string>export KOS_HOME={kos_home} KOS_EMBED_URL={embed_url} OMLX_EMBED_MODEL={embed_model}; cd {pkg_dir}; exec {python} {extra_args}</string>
	</array>
	<key>RunAtLoad</key><true/>
	<key>KeepAlive</key><true/>{interval_xml}
	<key>StandardOutPath</key><string>{kos_home}/logs/{name}.out.log</string>
	<key>StandardErrorPath</key><string>{kos_home}/logs/{name}.err.log</string>
</dict>
</plist>
"""

SERVICES = {
    "web": {"label": "com.kos.web", "extra": "-m uvicorn kos.web.app:app --host 127.0.0.1 --port {port}", "interval": None},
    "indexer": {"label": "com.kos.indexer", "extra": "-m kos.maintenance.indexer --daemon --interval 300", "interval": None},
    "cycle": {"label": "com.kos.cycle", "extra": "-m kos.maintenance.cycle_tasks", "interval": 1800},
}

# 环境自检: (名称, 判定函数, 失败修复建议)
def _probe_imports(python: Path) -> dict[str, bool]:
    """用目标 venv python 一次性探测三个依赖可导入 (冷启动只付一次)."""
    probe = (
        "import importlib.util as u, json;"
        "print(json.dumps({m: bool(u.find_spec(m)) for m in ['jieba', 'lancedb', 'sqlite3']}))"
    )
    try:
        r = subprocess.run(
            [str(python), "-c", probe], capture_output=True, text=True, timeout=120
        )
        if r.returncode == 0:
            parsed = json.loads(r.stdout.strip())
            if isinstance(parsed, dict):
                return {str(k): bool(v) for k, v in parsed.items()}
    except Exception:
        pass
    return {"jieba": False, "lancedb": False, "sqlite3": False}


def preflight(kos_home: Path, python: Path) -> list[tuple[bool, str, str]]:
    """环境自检, 返回 [(ok, 名称, 失败修复建议)]; 只读, 零写入."""
    results: list[tuple[bool, str, str]] = []

    py_ok = sys.version_info >= (3, 10)
    results.append((py_ok, f"Python >= 3.10 (当前 {sys.version.split()[0]})", "安装 Python 3.10+: brew install python@3.12"))

    results.append((python.is_file(), f"venv python ({python})", "在 kairon 根执行 uv sync 重建 .venv"))

    if python.is_file():
        mods = _probe_imports(python)
        results.append((mods["jieba"], "jieba 可导入", f"{python} -m pip install jieba"))
        results.append((mods["lancedb"], "lancedb 可导入", f"{python} -m pip install lancedb"))
        results.append((mods["sqlite3"], "sqlite3 可导入", "标准库缺失 — Python 安装损坏, 重装 Python"))
    else:
        for name in ("jieba", "lancedb", "sqlite3"):
            results.append((False, f"{name} 可导入", "先修复 venv python (uv sync), 再复查"))

    if kos_home.is_dir():
        writable = _dir_writable(kos_home)
    else:
        parent = kos_home.parent
        writable = parent.is_dir() and _dir_writable(parent)
    results.append((writable, f"KOS_HOME 可写 ({kos_home})", f"mkdir -p {kos_home} 并检查属主/权限"))

    return results


def _dir_writable(path: Path) -> bool:
    return os.access(path, os.W_OK)


def sh(cmd: list[str]) -> tuple[int, str]:
    r = subprocess.run(cmd, capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def _default_kairon_root() -> Path:
    """从脚本位置向上找含 packages/kos 的祖先目录 (monorepo 根)."""
    for ancestor in Path(__file__).resolve().parents:
        if (ancestor / "packages" / "kos").is_dir():
            return ancestor
    return Path(__file__).resolve().parents[3]


def main() -> int:
    default_kairon = _default_kairon_root()
    ap = argparse.ArgumentParser(description="kos 产品化安装器")
    ap.add_argument("--kos-home", required=True, help="数据目录 (KOS_HOME, 绝对路径)")
    ap.add_argument("--kairon", default=str(default_kairon), help=f"kairon monorepo 根 (默认按脚本位置: {default_kairon})")
    ap.add_argument("--check", action="store_true", help="只环境自检, 零写入零安装")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--embed-url", default="http://127.0.0.1:8710")
    ap.add_argument("--embed-model", default="embeddinggemma-2")
    ap.add_argument("--services", default="web,indexer,cycle", help="逗号分隔 (默认全三件)")
    args = ap.parse_args()

    kos_home = Path(args.kos_home).expanduser().absolute()
    kairon = Path(args.kairon).expanduser().absolute()
    pkg_dir = kairon / "packages" / "kos"
    python = kairon / ".venv" / "bin" / "python"

    # ---- 环境自检 (只读) ----
    print("== kos 环境自检 ==")
    results = preflight(kos_home, python)
    failed = 0
    for ok, desc, advice in results:
        mark = "✓" if ok else "✗"
        print(f"  {mark} {desc}" + ("" if ok else f"\n      修复建议: {advice}"))
        failed += 0 if ok else 1

    if args.check:
        print(f"\n--check 模式: 自检完成, {'全部通过' if failed == 0 else f'{failed} 项未过'} (零写入).")
        return 0 if failed == 0 else 1

    for check, desc in [(pkg_dir, "kos 包目录")]:
        if not check.exists():
            print(f"✗ {desc} 不存在: {check}")
            return 1
    if failed:
        print(f"✗ 自检有 {failed} 项未过 — 先按修复建议处理, 再重跑安装")
        return 1

    # ---- launchd 安装 (已存在键一律跳过, 不覆盖生产服务) ----
    (kos_home / "logs").mkdir(parents=True, exist_ok=True)
    uid = subprocess.run(["id", "-u"], capture_output=True, text=True).stdout.strip()
    installed_now: list[str] = []

    for name in args.services.split(","):
        svc = SERVICES[name]
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{svc['label']}.plist"
        if plist_path.exists():
            # 幂等 + 生产键保护: 已装即跳过, 不 bootout 不覆盖
            print(f"  ✓ {name} ({svc['label']}) 已安装, 跳过 (不覆盖既有键)")
            continue
        interval_xml = (
            f"\n\t<key>StartInterval</key><integer>{svc['interval']}</integer>" if svc["interval"] else ""
        )
        extra = svc["extra"].format(port=args.port)
        plist = PLIST_TEMPLATE.format(
            label=svc["label"], kos_home=kos_home, embed_url=args.embed_url,
            embed_model=args.embed_model, pkg_dir=pkg_dir, python=python,
            extra_args=extra, interval_xml=interval_xml, name=name,
        )
        plist_path.write_text(plist)
        rc, out = sh(["plutil", "-lint", str(plist_path)])
        if rc != 0:
            print(f"✗ {name} plist lint 失败: {out}")
            return 1
        # 首次落地也可能撞上残留半状态: bootout 清残留后 bootstrap
        # (plist 之前不存在, bootout 只会失败/无操作, 不影响在役服务)
        sh(["launchctl", "bootout", f"gui/{uid}", svc["label"]])
        import time as _t
        _t.sleep(2)
        rc, out = sh(["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)])
        if rc != 0:
            lst_rc, lst = sh(["launchctl", "list", svc["label"]])
            if lst_rc == 0:
                rc, out = sh(["launchctl", "kickstart", "-k", f"gui/{uid}/{svc['label']}"])
                out = "已在役, kickstart 重载: " + out
        status = "✓" if rc == 0 else f"✗ {out}"
        cadence = "常驻" if not svc["interval"] else f"每 {svc['interval']}s"
        print(f"  {status} {name} ({svc['label']}) 已安装 ({cadence})")
        installed_now.append(name)

    # ---- 安装后验证 (判例 6: 新词绕缓存) — 仅本次实际新装 web 时 ----
    if "web" in installed_now:
        import time
        ok = False
        for _ in range(30):
            try:
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                    f"http://127.0.0.1:{args.port}/api/v1/health", timeout=3
                ) as resp:
                    if b"healthy" in resp.read(200):
                        ok = True
                        break
            except Exception:
                time.sleep(2)
        print("✓ health 验证通过" if ok else "⚠ health 60s 未就绪 — 查 logs/")
        probe = f"install-probe-{int(time.time()) % 100000}"
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                f"http://127.0.0.1:{args.port}/api/v1/search?q={probe}&limit=2", timeout=60
            ) as resp:
                print("✓ 检索路径验证通过" if resp.status == 200 else f"⚠ 检索 {resp.status}")
        except Exception as e:
            print(f"⚠ 检索验证失败: {type(e).__name__}")

    print(f"\n✓ 安装完成 — 浏览器打开 http://localhost:{args.port}")
    print(f"  首次使用: 打开 http://localhost:{args.port}/onboarding 进入首运向导")
    print("  服务状态: launchctl list | grep kos")
    return 0


if __name__ == "__main__":
    sys.exit(main())
