---
title: README
type: doc
status: active
last-reviewed: 2026-12-14
---

# KOS — 个人知识库检索中枢

> **你的知识散落在备忘录、文档、代码和聊天记录里——KOS 让它们一次搜索全部现身。**
> KOS（kairon 系 Knowledge Operating System）在你的文件之上建一层只读索引：不搬文件、不改目录，用三臂检索（关键词 + 向量语义 + 知识图谱）把分散的个人知识接成一个可检索、可漫游、可组装的整体，并替你盯着它的新鲜度。

---

## 5 分钟上手

三条命令，从安装到第一次检索：

```bash
# 1. 安装并启动三服务（web 查询面 + indexer 增量索引 + cycle 巡检）
#    前置: kairon monorepo 可达（含 .venv），KOS_HOME 数据目录已初始化
python3 scripts/kos_install.py --kos-home <数据目录绝对路径> --kairon <kairon 根>

# 2. 验证服务在役
curl "http://127.0.0.1:8766/api/v1/health"

# 3. 打开五页 UI，输入第一个关键词
open "http://127.0.0.1:8766"
```

看到检索页出结果，就完成了第一次检索。想走得更深，读 [docs/quickstart.md](docs/quickstart.md)（15 分钟版：图谱漫游 → 上下文组装 → 常见问题）。

命令行党同样一行搞定：

```bash
kos search "体检报告"      # 三臂混合检索，CLI 直出
```

## 核心概念

| 概念 | 一句话 | 详见 |
|---|---|---|
| 三臂检索 | 关键词、向量语义、图谱三路并发，RRF 融合排序 | [glossary · 三臂检索](docs/glossary.md#三臂检索) |
| zone 分域 | 个人 / 家庭 / 默认 / 创世候选，知识各有归属 | [glossary · zone](docs/glossary.md#zone) |
| 记忆闭环 | 检索行为沉淀为 L1/L2/L3 三层记忆，越用越懂你 | [glossary · 记忆闭环](docs/glossary.md#记忆闭环) |
| 巡检 | 订阅、共识、陈旧度三项周期体检 | [glossary · 巡检](docs/glossary.md#巡检) |
| 上下文工厂 | 把检索结果压装成 LLM 可直接消费的上下文 | [glossary · 上下文工厂](docs/glossary.md#上下文工厂) |
| 索引器 | SHA-256 指纹增量索引，每 300 秒追平文件变化 | [glossary · 索引器](docs/glossary.md#索引器) |

## 架构一图流

```
你的文件夹（原地不动）
  ~/Documents/@个人          ~/Documents/@家庭生活      genesis 候选域
        │  personal zone           │  family zone             │  genesis zone
        └────────────┬─────────────┴─────────────────────────┘
                     ▼
        ┌─────────────────────────┐
        │  indexer（300s 增量）    │   SHA-256 指纹 diff → SQLite + LanceDB 向量
        └────────────┬────────────┘
                     ▼
        ┌─────────────────────────┐      ┌──────────────────────┐
        │  三臂检索引擎            │◄────►│  本体图谱             │
        │  keyword / semantic /   │      │  实体 + 关系（桥）     │
        │  graph → RRF 融合       │      └──────────────────────┘
        └────────────┬────────────┘
                     ▼
     ┌───────────────┼────────────────┐
     ▼               ▼                ▼
  五页 UI         上下文工厂        记忆闭环 L1/L2/L3
  :8766           （token 预算）    （搜索历史→图谱）
                     ▼
     ┌───────────────────────────────┐
     │  cycle 巡检（1800s）           │  订阅匹配 · 共识过期 · 陈旧度扫描
     └───────────────────────────────┘
```

## 服务与命令面

| 服务 | launchd label | 职责 |
|---|---|---|
| 查询面 | `com.kos.web` | 127.0.0.1:8766 五页 UI + REST API |
| 索引器 | `com.kos.indexer` | 300s 指纹增量索引 |
| 巡检 | `com.kos.cycle` | 1800s 订阅 / 共识 / 陈旧三巡检 |

```bash
kos search "关键词"     # 检索          kos status   # 系统状态
kos digest              # 每日摘要       kos report   # 周报
launchctl list | grep kos.              # 服务在役检查
```

## 深入文档

- [docs/quickstart.md](docs/quickstart.md) — 15 分钟上手：安装 → 检索 → 图谱 → 上下文 → FAQ
- [docs/glossary.md](docs/glossary.md) — 术语表：每个词一句白话 + 源码出处
- [docs/API.md](docs/API.md) — REST API 参考
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — 架构设计
- [docs/OPERATIONS.md](docs/OPERATIONS.md) — 运维手册（服务 / 备份 / 故障）
- [docs/USER-GUIDE.md](docs/USER-GUIDE.md) — 功能全景
