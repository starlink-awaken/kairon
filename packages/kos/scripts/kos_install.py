#!/usr/bin/env python3
"""kos 产品化安装器 — 新机从零到服务在役 (macOS launchd 全套).

沉淀 2026-12-12/13 两日全部部署判例 (INC-20261213a-f + plist/env/cache 系列):
  1. bash -lc 内联 env (plist EnvironmentVariables 曾静默丢失 — 命令串内联最可靠)
  2. OMLX_EMBED_MODEL 必须显式 (丢失 → semantic status=model_mismatch → 向量臂静默禁用)
  3. KOS_HOME 显式绝对路径 (占位符耦合事故根源, 见 indexer 守卫注释)
  4. venv python 直连 (uv run 在 launchd 下有环境锁挂死风险)
  5. 三服务分离: web / indexer / cycle 互不拖累
  6. 安装后验证: health + 新词检索 (固定词会命中 search_cache 假阴性)

用法 (目标机):
    python3 kos_install.py --kos-home ~/kos-hub/data --source ~/path/to/kairon

幂等: 重复执行 = 更新 plist + 重启服务.
"""

from __future__ import annotations

import argparse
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


def sh(cmd: list[str]) -> tuple[int, str]:
    r = subprocess.run(cmd, capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def main() -> int:
    ap = argparse.ArgumentParser(description="kos 产品化安装器")
    ap.add_argument("--kos-home", required=True, help="数据目录 (KOS_HOME, 绝对路径)")
    ap.add_argument("--kairon", required=True, help="kairon monorepo 根 (含 .venv 与 packages/kos)")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--embed-url", default="http://127.0.0.1:8710")
    ap.add_argument("--embed-model", default="embeddinggemma-2")
    ap.add_argument("--services", default="web,indexer,cycle", help="逗号分隔 (默认全三件)")
    args = ap.parse_args()

    kos_home = Path(args.kos_home).expanduser().absolute()
    kairon = Path(args.kairon).expanduser().absolute()
    pkg_dir = kairon / "packages" / "kos"
    python = kairon / ".venv" / "bin" / "python"

    for check, desc in [(kos_home, "KOS_HOME"), (pkg_dir, "kos 包目录"), (python, "venv python")]:
        if not check.exists():
            print(f"✗ {desc} 不存在: {check}")
            return 1

    (kos_home / "logs").mkdir(parents=True, exist_ok=True)
    uid = subprocess.run(["id", "-u"], capture_output=True, text=True).stdout.strip()

    for name in args.services.split(","):
        svc = SERVICES[name]
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{svc['label']}.plist"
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
        # 幂等处置: bootout 后旧进程退出有竞态; bootstrap 失败时检查是否
        # "已在役" (旧实例存活) — 是则 kickstart -k 用已加载 job 重启加载新 plist
        # 语义, 仍失败才报错.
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
        print(f"{status} {name} ({svc['label']}) 已安装 ({cadence})")

    # 安装后验证 (判例 6: 新词绕缓存)
    if "web" in args.services:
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
    print("\n安装完成。状态: launchctl list | grep kos.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
