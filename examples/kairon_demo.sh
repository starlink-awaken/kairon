#!/usr/bin/env bash
# Kairon 入口演示。
# 运行：cd kairon && bash examples/kairon_demo.sh
set -euo pipefail
echo "== 包清单 =="
ls packages | head -20
echo
echo "== KOS CLI =="
uv run python -m kos --help | head -20 || true
echo
echo "== 单个包测试 =="
uv run pytest packages/kos/tests -q -x 2>&1 | tail -5 || true
