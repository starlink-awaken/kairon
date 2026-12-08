#!/usr/bin/env bash
# run_isolated.sh — Layer A wrapper: run a command under the kos-write-isolate
# seatbelt profile (OS-level write isolation + loopback-only network).
#
# usage: run_isolated.sh <command> [args...]
#   run_isolated.sh python probe_home_write.py
#   run_isolated.sh python -m kos_write_isolate pytest packages/kos/tests   # A+B stacked
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PROFILE="$HERE/kos-write-isolate.sb"

if [ $# -lt 1 ]; then
    echo "usage: run_isolated.sh <command> [args...]" >&2
    exit 64
fi
if [ ! -x /usr/bin/sandbox-exec ]; then
    echo "run_isolated.sh: /usr/bin/sandbox-exec not available" >&2
    exit 69
fi

# No .pyc writes anywhere (the venv lives inside the read-only home tree).
export PYTHONDONTWRITEBYTECODE=1

exec /usr/bin/sandbox-exec -f "$PROFILE" "$@"
