---
title: README
type: doc
status: active
last-reviewed: 2026-09-18
---

# kairon-observability

> Monitoring and observability toolkit for kairon

从 `shared-lib` 拆出的独立包（2026-06-06）。

## 模块

| 模块 | 功能 |
|------|------|
| `metrics` | Prometheus 风格指标收集器（计数器/仪表/直方图） |
| `alerts` | 基于规则的告警引擎 |
| `anomaly` | 滑动窗口 Welford 在线异常检测 |
| `dashboard` | 健康仪表板数据提供者 |
| `slo` | SLO 跟踪器（p99 延迟 + 可用性） |
| `monitoring_metrics` | D-Harvest 特定指标收集 |

## 依赖

- 基础监控依赖 OpenTelemetry（见 `pyproject.toml`）。
- 语义评估模块 `vibeops` 使用独立的 `evaluation` extra；仅在评估环境安装，基础监控和驾驶舱不应加载 DeepEval。
- 开发依赖保留 DeepEval，以便单独运行现有 evaluator 测试。
- Python >= 3.10

## 测试

```bash
uv run --package kairon-observability pytest tests/ -v
```
