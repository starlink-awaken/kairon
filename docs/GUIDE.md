# Kairon 引导与使用手册

> 知识工程 monorepo：多包协作的知识引擎（KOS、Minerva、Eidos、Sophia 等）。

## 这是什么

Kairon 是一个 uv workspace，把知识摄取、索引、检索、本体推导、评估等能力拆成多个包：

| 包 | 职责 |
|---|---|
| `kos` | 知识操作系统（索引 / 检索 / 本体 / 搜索） |
| `minerva` | 检索与知识服务 |
| `eidos` | 感知与信号接入 |
| `sophia` | 方法编译与评估 |
| `ontoderive` | 本体推导 |
| `core-models` | 共享模型 |

## 安装

```bash
uv sync
```

## 快速开始

```bash
# 全量测试
make test-diff

# 跑单个包
uv run pytest packages/kos/tests -q
```

## 命令参考

| 命令 | 用途 |
|---|---|
| `make test-diff` | 差异测试 |
| `make lint` | 静态检查 |
| `uv run python -m kos --help` | KOS CLI |

## 示例

- [`../examples/kairon_demo.sh`](../examples/kairon_demo.sh)

## 延伸阅读

- [README.md](../README.md) · [docs/ARCHITECTURE.md](ARCHITECTURE.md) · [docs/API.md](API.md)
