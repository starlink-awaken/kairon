#!/usr/bin/env bash
# collect_evidence.sh — 容器外证据采集器 (container Phase A, item 42)
# ============================================================================
# 【Phase A 静态内容 — 本 Phase 零网络/零容器启停; 本脚本 Phase C 才执行】
#
# B07 MEDIUM②③ 纠偏落实 (容器外是唯一主证据, 容器内三面验证器仅交叉验证):
#   1. 同一容器 ID + 创建时间钉定 (podman inspect Id/Created);
#   2. 挂载全表闭合核对: 逐条比对 inspect 的 Mounts + HostConfig.Tmpfs,
#      仅允许 launch_container.sh 声明的挂载 (worktree ro / tmpfs /tmp-kos /
#      宿主证据目录 bind / tmpfs /tmp) — 其余任何挂载 = 证据不成立;
#   3. 进程与网络实况 (非仅 inspect 配置字段): podman top + 容器 netns 的
#      ip/接口实况, 交叉验证容器内验证器面2;
#   4. NetworkMode/NetworkDisabled 冲突拒绝 / Privileged=false / CapAdd 空 /
#      无宿主 pid ns;
#   5. 全部输出落 $KOS_EVIDENCE_DIR, 供 B07 沿链复核; 与容器内证据不一致
#      即停报 (双视角互证为必要条件).
#
# B07 REQUEST_CHANGES 整改 A (2026-12-13, 只收紧不放宽):
#   A1 网络冲突拒绝: 必须 NetworkMode==none; NetworkDisabled 取到非空非 null
#      时必须是 true; 二者冲突 (none+false / 非 none) 一律 FAIL, 不再用 OR 放行;
#   A2 挂载逐条+源校验: 重复 Destination 直接 FAIL; /work/kairon 源必须等于
#      $KOS_WORKTREE_MOUNT 且只读; /tmp-kos/evidence 源必须等于 $EVIDENCE_DIR、
#      可写且源目录在宿主存在; 白名单外任何 bind (尤其可写 bind) FAIL;
#   A3 汇总 JSON 的 mount_table_closed/netns_lo_only/no_default_route 改为
#      实际判定结果, 不再硬编码 true.
#
# B07 round2 整改 (2026-12-14, 仍只收紧不放宽):
#   B1 读写冲突: RW=True 且 Options 含 ro 一律 FAIL (不得用 ro 抵消 RW);
#      /work/kairon 必须 RW=False; /tmp-kos/evidence 必须 RW=True 且无 ro,
#      RW 缺失即 FAIL (不再回退 Options 判定);
#   B2 采集错误不忽略: inspect .Mounts/.HostConfig.Tmpfs, podman top,
#      接口/路由采集均记录 rc, 非零即 FAIL;
#   B3 默认路由按字段解析 (default / 0.0.0.0/0 / 00000000), 接口表与路由表
#      分开采集, 接口表必须恰为 lo;
#   B4 tmpfs 只读判定修正为「显式带 ro 才是只读」, 声明应可写的 tmpfs 若只读 FAIL.
#
# B07 round3 整改 (2026-12-14, 只收紧不放宽):
#   C1 双向冲突与未知一律 FAIL: RW=True+ro、RW=False+rw、RW 缺失(带 ro/rw)
#      均为冲突/无法判定; 仅 RW=False(无 rw) 判只读、RW=True(无 ro) 判可写.
#
# B07 round4 整改 (2026-12-14, 只收紧不放宽):
#   E1 RW 必须是真布尔: 只用 isinstance(rw, bool) / is 判定; JSON 数字 0/1、
#      字符串 "true" 等一律判「RW 类型非布尔」FAIL (0 == False、1 == True 不得放行).
# ============================================================================
set -euo pipefail

NAME="${1:?usage: collect_evidence.sh <container-name>}"
EVIDENCE_DIR="${KOS_EVIDENCE_DIR:-$(pwd)/.container-evidence}"
# 期望 bind 源之一: worktree (与 launch_container.sh 同一解析口径)
WORKTREE_MOUNT="${KOS_WORKTREE_MOUNT:-$(cd "$(dirname "$0")/../../.." && pwd)}"
mkdir -p "$EVIDENCE_DIR"
TS="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="$EVIDENCE_DIR/outside-evidence-$TS.json"
LOG="$EVIDENCE_DIR/outside-evidence-$TS.log"

echo "[collect] container=$NAME ts=$TS → $OUT" | tee -a "$LOG"
echo "[collect] 期望源: worktree=$WORKTREE_MOUNT evidence=$EVIDENCE_DIR" | tee -a "$LOG"

# ── 1. 容器身份钉定 (ID + 创建时间; 双视角必须是同一容器) ──
CID="$(podman inspect -f '{{.Id}}' "$NAME")"
CREATED="$(podman inspect -f '{{.Created}}' "$NAME")"
echo "[collect] Id=$CID Created=$CREATED" | tee -a "$LOG"

# ── 4. 配置面快照 (inspect 字段; 仅作快照, 裁决以实况为准) ──
# podman 6.2.1 的 inspect 已无 NetworkSettings.NetworkDisabled 字段 (模板求值直接
# 报错), 网络口径以 HostConfig.NetworkMode 为准; 旧字段仍可取到 (老版本 podman)
# 时保留核对: 取到非空非 null 时必须是 true, 与 NetworkMode 冲突即 FAIL
# (整改 A1, 不再用 OR 放行冲突字段).
NETMODE="$(podman inspect -f '{{.HostConfig.NetworkMode}}' "$NAME" 2>/dev/null || echo '')"
NETDIS="$(podman inspect -f '{{.NetworkSettings.NetworkDisabled}}' "$NAME" 2>/dev/null || echo 'null')"
PRIV="$(podman inspect -f '{{.HostConfig.Privileged}}' "$NAME")"
CAPADD="$(podman inspect -f '{{.HostConfig.CapAdd}}' "$NAME")"
PIDNS="$(podman inspect -f '{{.HostConfig.PidMode}}' "$NAME")"
echo "[collect] NetworkMode=$NETMODE NetworkDisabled=$NETDIS Privileged=$PRIV CapAdd=$CAPADD PidMode=$PIDNS" | tee -a "$LOG"
[ "$NETMODE" = "none" ] \
    || { echo "FAIL: NetworkMode != none (NetworkMode=$NETMODE)" | tee -a "$LOG"; exit 1; }
if [ -n "$NETDIS" ] && [ "$NETDIS" != "null" ]; then
    [ "$NETDIS" = "true" ] \
        || { echo "FAIL: 网络字段冲突 (NetworkMode=$NETMODE NetworkDisabled=$NETDIS; 冲突字段不得放行)" | tee -a "$LOG"; exit 1; }
fi
[ "$PRIV" = "false" ]    || { echo "FAIL: Privileged != false" | tee -a "$LOG"; exit 1; }
[ "$CAPADD" = "[]" ]     || { echo "FAIL: CapAdd 非空" | tee -a "$LOG"; exit 1; }
[ "$PIDNS" = "private" ] || { echo "FAIL: PidMode != private" | tee -a "$LOG"; exit 1; }

# ── 2. 挂载全表闭合核对 (逐条 + 源校验; 白名单外任何挂载 = 证据不成立) ──
# 预期挂载 (launch_container.sh 声明):
#   /work/kairon       bind  源=$WORKTREE_MOUNT   只读
#   /tmp-kos/evidence  bind  源=$EVIDENCE_DIR     可写 (容器内 run 快照落宿主)
#   /tmp-kos           tmpfs (空 HOME 在其下)
#   /tmp               tmpfs (token 目录 + pytest 临时根)
# podman 6.2.1 (libkrun) 实测: tmpfs 只出现在 HostConfig.Tmpfs, 不进 .Mounts —
# 故两处合并取实况; 合并后重复 Destination 直接 FAIL (不能用 set 吞掉).
# B07 round2: inspect 失败必须记录并 FAIL, 不得静默 (set -e 对重定向行不够显式).
MOUNTS_RC=0
podman inspect -f '{{json .Mounts}}' "$NAME" > "$EVIDENCE_DIR/mounts-$TS.json" || MOUNTS_RC=$?
TMPFS_RC=0
podman inspect -f '{{json .HostConfig.Tmpfs}}' "$NAME" > "$EVIDENCE_DIR/tmpfs-$TS.json" || TMPFS_RC=$?
[ "$MOUNTS_RC" -eq 0 ] \
    || { echo "FAIL: inspect .Mounts 采集失败 rc=$MOUNTS_RC" | tee -a "$LOG"; exit 1; }
[ "$TMPFS_RC" -eq 0 ] \
    || { echo "FAIL: inspect .HostConfig.Tmpfs 采集失败 rc=$TMPFS_RC" | tee -a "$LOG"; exit 1; }
python3 - "$EVIDENCE_DIR/mounts-$TS.json" "$EVIDENCE_DIR/tmpfs-$TS.json" \
         "$EVIDENCE_DIR/mountcheck-$TS.json" "$WORKTREE_MOUNT" "$EVIDENCE_DIR" <<'EOF' | tee -a "$LOG"
import json, os, sys

mounts_path, tmpfs_path, status_path, worktree_expected, evidence_expected = sys.argv[1:6]
mounts = json.load(open(mounts_path)) or []
tmpfs = json.load(open(tmpfs_path)) or {}

records = []
for m in mounts:
    opts = m.get("Options") or []
    if not isinstance(opts, list):
        opts = str(opts).split(",")
    opts = [o for o in opts if o]
    rw = m.get("RW")
    ro_opt = "ro" in opts
    rw_opt = "rw" in opts
    # 只读性的可信来源是 RW (podman 6.2.1 口径); Options 仅作一致性核对.
    # B07 round3: 双向冲突与未知一律 FAIL.
    # B07 round4: RW 必须是真布尔 —— JSON 0/1 在 Python 里 == False/True,
    #   用 ==/in 判会误放行 (判定书反例: RW=0 被当可写). 这里只用 is / isinstance.
    rw_is_bool = isinstance(rw, bool)
    conflict = None
    if rw is not None and not rw_is_bool:
        conflict = f"RW 类型非布尔: {rw!r} (type={type(rw).__name__})"
    elif rw is True and ro_opt:
        conflict = "RW=True 且 Options 含 ro"
    elif rw is False and rw_opt:
        conflict = "RW=False 且 Options 含 rw"
    elif rw is None and (ro_opt or rw_opt):
        conflict = "RW 缺失但 Options 声明 ro/rw (无法判定)"
    records.append({
        "destination": m.get("Destination", ""),
        "type": m.get("Type", ""),
        "source": m.get("Source", "") or "",
        "rw": rw,
        "rw_type": type(rw).__name__,
        "ro_option": ro_opt,
        "rw_option": rw_opt,
        "read_only": (not rw) if rw_is_bool else None,
        "read_only_known": rw_is_bool,
        "conflict": conflict,
        "options": opts,
    })
for dest, optstr in tmpfs.items():
    opts = [o for o in str(optstr).split(",") if o]
    ro_opt = "ro" in opts
    # 修正 0004 的取反错误: tmpfs 只有显式带 ro 选项才是只读 (B07 round2 MINOR).
    records.append({
        "destination": dest, "type": "tmpfs", "source": "",
        "rw": None, "ro_option": ro_opt, "rw_option": "rw" in opts,
        "read_only": ro_opt,
        "read_only_known": True,   # tmpfs 只读性完全由挂载选项决定
        "conflict": None,
        "options": opts,
    })

def norm(p):
    return os.path.realpath(p) if p else ""

ALLOWED = {
    "/work/kairon": "bind",        # worktree 只读
    "/tmp-kos/evidence": "bind",   # 宿主证据目录 (可写)
    "/tmp-kos": "tmpfs",           # 空 HOME / 证据落点
    "/tmp": "tmpfs",               # token 目录 + pytest 临时根
}
bad, duplicate, unexpected, missing = [], [], [], []
seen = {}
for r in records:
    dest = r["destination"]
    if dest in seen:
        duplicate.append(dest)          # 重复 Destination 直接判失败 (不吞)
    seen[dest] = r

for dest, r in seen.items():
    if dest not in ALLOWED:
        extra = ""
        if r["type"] == "bind":
            if r["read_only"] is None:
                extra = " 只读性未知"
            else:
                extra = " 可写" if not r["read_only"] else " 只读"
        unexpected.append(f"{dest}({r['type']}){extra}")
for dest, typ in ALLOWED.items():
    if dest not in seen:
        missing.append(f"{dest}({typ})")

wt = seen.get("/work/kairon")
if wt is not None:
    if wt["type"] != "bind":
        bad.append(f"/work/kairon 类型非 bind: {wt['type']}")
    if norm(wt["source"]) != norm(worktree_expected):
        bad.append(f"/work/kairon 源不符: {wt['source']!r} != {worktree_expected!r}")
    if wt["conflict"]:
        bad.append(f"/work/kairon 读写冲突: {wt['conflict']} Options={wt['options']!r}")
    elif not wt["read_only_known"]:
        bad.append(f"/work/kairon 只读性无法判定: RW 缺失 Options={wt['options']!r}")
    elif not wt["read_only"]:
        bad.append(f"/work/kairon 非只读: RW={wt['rw']!r} Options={wt['options']!r}")

ev = seen.get("/tmp-kos/evidence")
if ev is not None:
    if ev["type"] != "bind":
        bad.append(f"/tmp-kos/evidence 类型非 bind: {ev['type']}")
    if norm(ev["source"]) != norm(evidence_expected):
        bad.append(f"/tmp-kos/evidence 源不符: {ev['source']!r} != {evidence_expected!r}")
    # 必须 RW=True 且 Options 不含 ro; RW 缺失 → 无法判定 → FAIL (B07 round3).
    if ev["conflict"]:
        bad.append(f"/tmp-kos/evidence 读写冲突: {ev['conflict']} Options={ev['options']!r}")
    elif not ev["read_only_known"]:
        bad.append(f"/tmp-kos/evidence 可写性无法判定: RW 缺失 Options={ev['options']!r}")
    elif ev["read_only"]:
        bad.append(f"/tmp-kos/evidence 只读 (应为可写): RW={ev['rw']!r} Options={ev['options']!r}")
    if not os.path.isdir(norm(ev["source"])):
        bad.append(f"/tmp-kos/evidence 源目录不存在: {ev['source']!r}")

for dest in ("/tmp-kos", "/tmp"):
    r = seen.get(dest)
    if r is None:
        continue
    if r["type"] != "tmpfs":
        bad.append(f"{dest} 类型非 tmpfs: {r['type']}")
    elif r["read_only"]:
        bad.append(f"{dest} tmpfs 只读 (声明应可写; 若属有意须显式登记) Options={r['options']!r}")

ok = not (bad or duplicate or unexpected or missing)
json.dump({
    "mount_table_closed": ok,
    "worktree_expected": worktree_expected,
    "evidence_expected": evidence_expected,
    "records": records,
    "bad": bad,
    "duplicate_destination": duplicate,
    "unexpected": unexpected,
    "missing": missing,
}, open(status_path, "w"), indent=1, ensure_ascii=False)

if not ok:
    print("FAIL: 挂载闭合不成立 "
          f"duplicate={duplicate} bad={bad} unexpected={unexpected} missing={missing}")
    sys.exit(1)
print("OK: 挂载全表闭合 (逐条+源校验: /work/kairon bind ro src="
      f"{worktree_expected}; /tmp-kos/evidence bind rw src={evidence_expected}; "
      "/tmp-kos,/tmp tmpfs; 其余零挂载)")
EOF

# 挂载判定结果 (整改 A3: 汇总用实况, 不硬编码)
MOUNT_CLOSED="$(python3 - "$EVIDENCE_DIR/mountcheck-$TS.json" <<'PYEOF'
import json, sys
print("true" if json.load(open(sys.argv[1]))["mount_table_closed"] else "false")
PYEOF
)"

# ── 3. 进程/网络实况 (podman top, 非配置字段) ──
# B07 round2: 采集失败不得 || true 静默放过 — 记录 rc 并按失败处理.
TOP_RC=0
podman top "$NAME" > "$EVIDENCE_DIR/top-$TS.txt" 2>&1 || TOP_RC=$?
echo "[collect] podman top rc=$TOP_RC → top-$TS.txt" | tee -a "$LOG"
[ "$TOP_RC" -eq 0 ] \
    || { echo "FAIL: podman top 采集失败 rc=$TOP_RC (见 top-$TS.txt)" | tee -a "$LOG"; exit 1; }

# netns 实况: 接口表与路由表分开采集 (合并文件会让字段解析歧义).
IFACE_RC=0
podman exec "$NAME" sh -c 'ls /sys/class/net' \
    > "$EVIDENCE_DIR/netns-ifaces-$TS.txt" 2>&1 || IFACE_RC=$?
ROUTE_RC=0
podman exec "$NAME" sh -c 'command -v ip >/dev/null 2>&1 && ip -4 route show default || cat /proc/net/route' \
    > "$EVIDENCE_DIR/netns-route-$TS.txt" 2>&1 || ROUTE_RC=$?
echo "[collect] netns ifaces rc=$IFACE_RC route rc=$ROUTE_RC" | tee -a "$LOG"
[ "$IFACE_RC" -eq 0 ] \
    || { echo "FAIL: netns 接口采集失败 rc=$IFACE_RC (见 netns-ifaces-$TS.txt)" | tee -a "$LOG"; exit 1; }
[ "$ROUTE_RC" -eq 0 ] \
    || { echo "FAIL: netns 路由采集失败 rc=$ROUTE_RC (见 netns-route-$TS.txt)" | tee -a "$LOG"; exit 1; }

NETNS_LO_ONLY="false"
NO_DEFAULT_ROUTE="false"
# 接口表: 去空白后必须恰为 "lo"; 空表/多接口都判失败.
if [ "$(tr -d '[:space:]' < "$EVIDENCE_DIR/netns-ifaces-$TS.txt")" != "lo" ]; then
    echo "FAIL: netns 非 lo-only 实况 (ifaces=$(tr '\n' ',' < "$EVIDENCE_DIR/netns-ifaces-$TS.txt"))" | tee -a "$LOG"
    exit 1
fi
NETNS_LO_ONLY="true"
# 路由表: 按字段解析, 目标字段精确等于 default / 0.0.0.0/0 (ip 输出第1列)
# 或 /proc/net/route 的第2列 00000000 (第1列是接口名) — 不按首列子串匹配 (B07 round2).
if awk '($1 == "default") || ($1 == "0.0.0.0/0") || ($2 == "00000000" && NF >= 11) { found = 1 } END { exit !found }' \
        "$EVIDENCE_DIR/netns-route-$TS.txt"; then
    echo "FAIL: 存在默认路由实况 (见 netns-route-$TS.txt)" | tee -a "$LOG"
    exit 1
fi
NO_DEFAULT_ROUTE="true"

# ── 汇总 JSON (供 B07 复核机读; 三个布尔字段均取自实际判定) ──
python3 - "$OUT" "$CID" "$CREATED" "$NETMODE" "$NETDIS" "$PRIV" "$CAPADD" "$PIDNS" "$TS" \
         "$MOUNT_CLOSED" "$NETNS_LO_ONLY" "$NO_DEFAULT_ROUTE" \
         "$EVIDENCE_DIR/mountcheck-$TS.json" "$TOP_RC" "$IFACE_RC" "$ROUTE_RC" <<'PYEOF'
import json, sys
(out, cid, created, netmode, netdis, priv, capadd, pidns, ts,
 mount_closed, netns_lo_only, no_default_route, mountcheck_path,
 top_rc, iface_rc, route_rc) = sys.argv[1:17]
def as_bool(v):
    return str(v) == "true"
mountcheck = json.load(open(mountcheck_path))
json.dump({
    "container_id": cid, "created": created, "collected_at": ts,
    "network_mode": netmode, "network_disabled": netdis,
    "privileged": priv, "cap_add": capadd, "pid_mode": pidns,
    "collection_rcs": {"top": int(top_rc), "ifaces": int(iface_rc), "route": int(route_rc)},
    "mount_table_closed": as_bool(mount_closed),
    "netns_lo_only": as_bool(netns_lo_only),
    "no_default_route": as_bool(no_default_route),
    "mount_expected": {
        "worktree_bind_ro": mountcheck["worktree_expected"],
        "evidence_bind_rw": mountcheck["evidence_expected"],
    },
    "mount_records": mountcheck["records"],
    "note": "容器外主证据; 与容器内三面验证器(conftest/kos_linux_evidence)交叉, 不一致即停报",
}, open(out, "w"), indent=1, ensure_ascii=False)
print(f"[collect] OK → {out}")
PYEOF
echo "[collect] 保全提示: 裁决前不得删除容器/卷 (无 --rm, 无自动清理钩子); 删除属另批授权." | tee -a "$LOG"
