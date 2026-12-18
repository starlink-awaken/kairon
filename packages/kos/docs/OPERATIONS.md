---
title: OPERATIONS
type: doc
status: active
last-reviewed: 2026-09-18
---

# KOS 运维手册

> 版本: v2.0 | 日期: 2026-07-08

---

## 部署

### 系统要求

| 资源 | 最低 | 推荐 |
|------|------|------|
| 磁盘 | 1GB | 5GB (含向量索引) |
| 内存 | 512MB | 2GB |
| Python | 3.10+ | 3.12+ |
| 依赖 | sqlite3, lancedb | + sentence-transformers |

### 安装

```bash
# 1. 克隆
cd projects/kairon/packages/kos

# 2. 安装依赖
pip install -e .
pip install lancedb sentence-transformers

# 3. 设置环境变量
export KOS_HOME=~/.kos
export KOS_WORKSPACE=~/Workspace

# 4. 首次构建索引
kos index

# 5. 构建向量索引
PYTHONPATH=src python3 kos_index_local.py
```

### 验证

```bash
# 搜索测试
kos search "测试"

# 健康检查
kos monitor health

# 向量索引状态
kos-semantic status
```

---

## 日常运维

### 索引维护

#### 增量索引 (推荐每日)

```bash
kos index --incremental
```

输出示例:
```json
{
  "scanned": 31944,
  "added": 5,
  "updated": 12,
  "unchanged": 31927,
  "removed": 0,
  "elapsed_seconds": 12.3
}
```

#### 全量重建 (每月或异常时)

```bash
# FTS5 全量重建
kos index

# 向量索引全量重建
PYTHONPATH=src python3 kos_index_local.py
```

#### 实时监控模式

```bash
kos index --watch  # 持续监控文件变更
```

### 缓存管理

```bash
# 查看缓存状态
kos cache stats

# 清理过期缓存
kos cache clear

# 性能基准测试
kos cache benchmark
```

### 本体维护

```bash
# 本体统计
kos evolve stats

# 运行演化 (去重 + 关系推导)
kos evolve evolve

# 获取改进建议
kos evolve recommend
```

---

## 监控

### 健康检查

```bash
kos monitor health
```

检查项:
- 索引完整性 (FTS vs 文档数一致性)
- 向量索引对齐
- 实体-文档关联

### 质量监控

```bash
kos monitor quality
```

检查项:
- 中文查询命中率
- 搜索延迟
- 实体搜索可用性

### 性能监控

```bash
kos monitor performance
```

指标:
- 数据库大小
- 文档数量
- 域分布
- 文档年龄分布

### 告警

```bash
# 查看告警
kos monitor alerts

# 告警 + 通知推送
kos monitor alerts --notify
```

告警阈值:

| 检查项 | 阈值 | 级别 |
|--------|------|------|
| 索引完整性 | diff > 0 | CRITICAL |
| 向量滞后 | >100 chunks | WARNING |
| 搜索延迟 P99 | >500ms | WARNING |
| 缓存命中率 | <50% | INFO |
| 孤立实体 | >50 | INFO |
| 数据库大小 | >10GB | WARNING |

---

## 故障排查

### 搜索问题

#### 问题: 搜索无结果

**可能原因**:
1. 文档未索引
2. 向量索引未构建
3. 域过滤错误

**排查步骤**:
```bash
# 1. 检查索引状态
kos monitor health

# 2. 检查向量索引
kos-semantic status

# 3. 尝试不同模式
kos search "查询" --mode keyword
kos search "查询" --mode semantic

# 4. 不限制域
kos search "查询" --domains ""
```

#### 问题: 语义搜索慢

**可能原因**:
1. 使用 omlx 远程模型
2. 向量索引过大

**解决方案**:
```bash
# 切换到本地模型重建索引
PYTHONPATH=src python3 kos_index_local.py

# 或使用 omlx (首次加载慢)
OMLX_URL=http://100.96.126.35:4000 kos search "查询" --mode semantic
```

### 索引问题

#### 问题: 索引不一致

**症状**: `kos monitor health` 显示 FTS ≠ 文档数

**解决方案**:
```bash
# 全量重建 FTS5
kos index

# 或增量更新
kos index --incremental
```

#### 问题: 向量索引滞后

**症状**: 新文档搜索不到 (语义模式)

**解决方案**:
```bash
# 增量向量索引
PYTHONPATH=src python3 kos_index_local.py --batch 500

# 或重建
PYTHONPATH=src python3 -c "from kos.semantic import build_index; build_index()"
```

### 缓存问题

#### 问题: 缓存不更新

**解决方案**:
```bash
# 清理缓存
kos cache clear

# 使用 --no-cache 跳过缓存
kos search "查询" --no-cache
```

### 内存/磁盘问题

#### 问题: 数据库过大

**排查**:
```bash
# 查看数据库大小
ls -lh ~/.kos/kos-index.sqlite

# 查看向量索引大小
ls -lh ~/.kos/vectors/
```

**解决方案**:
```bash
# 清理旧缓存
kos cache clear

# 清理调试日志
rm -rf ~/.kos/debug-logs/
```

---

## 备份与恢复

### 备份

```bash
# 备份索引数据库
cp ~/.kos/kos-index.sqlite ~/.kos/backups/kos-index-$(date +%Y%m%d).sqlite

# 备份向量索引
cp -r ~/.kos/vectors ~/.kos/backups/vectors-$(date +%Y%m%d)

# 备份配置
cp ~/.kos/manifest.json ~/.kos/backups/manifest-$(date +%Y%m%d).json
```

### 恢复

```bash
# 恢复索引数据库
cp ~/.kos/backups/kos-index-YYYYMMDD.sqlite ~/.kos/kos-index.sqlite

# 恢复向量索引
cp -r ~/.kos/backups/vectors-YYYYMMDD ~/.kos/vectors

# 恢复后验证
kos monitor health
```

---

## 安全

### 只读保护

SQLite 连接默认强制只读 (`mode=ro`)，防止意外写入。

### 写操作拦截

正则拦截危险 SQL:
- INSERT, UPDATE, DELETE
- DROP, ALTER, CREATE
- REPLACE, VACUUM

### MCP 操作确认

L2 级别操作 (索引重建、全量同步) 需显式 `confirmed=true`。

---

## 性能调优

### 搜索优化

| 场景 | 优化 |
|------|------|
| 热查询 | 缓存命中 <1ms |
| 精确术语 | 使用 `--mode keyword` |
| 中文查询 | 确保 jieba 分词正常 |
| 域过滤 | 指定 `--domains` 减少扫描 |

### 索引优化

| 场景 | 优化 |
|------|------|
| 增量更新 | 使用 mtime 快速跳过 |
| 向量构建 | 本地模型快于 omlx |
| 大规模构建 | 分批处理 (batch=500) |

### 缓存优化

| 场景 | 优化 |
|------|------|
| 热查询 | L1 内存缓存 |
| 持久缓存 | L2 SQLite |
| 缓存失效 | TTL 自动过期 |

---

## 附录

### 定时任务配置

```json
{
  "cron": {
    "kos-daily-incremental-index": {
      "schedule": "0 2 * * *",
      "command": "kos index --incremental"
    },
    "kos-weekly-health-check": {
      "schedule": "0 9 * * 1",
      "command": "kos monitor full"
    },
    "kos-monthly-full-rebuild": {
      "schedule": "0 3 1 * *",
      "command": "kos-semantic build"
    }
  }
}
```

### 环境变量速查

```bash
export KOS_HOME=~/.kos
export KOS_WORKSPACE=~/Workspace
export OMLX_URL=http://100.96.126.35:4000
export OMLX_API_KEY=sk-omlx-admin
export OMLX_EMBED_MODEL=embed
```

### 磁盘使用参考

| 组件 | 大小 (32K docs) |
|------|----------------|
| SQLite 索引 | ~200MB |
| 向量索引 (384d) | ~150MB |
| 向量索引 (4096d) | ~500MB |
| 缓存 | ~10MB |
| **总计** | ~400MB-700MB |

## 运维判例卡（J 系列，2026-12 增补）

> 真实事故提炼，脱敏口径：主机以「本机 / 远端镜像」代称，不含内网地址与人名。新判例按 J 编号追加，一卡一事：现象 → 根因 → 处置 → 预防。

### J28 LLM 长批标签漂移（2026-12-18）

- **现象**：1 万条级离线标注批跑完后，~2% 输出标签脱离枚举（`?`、`json`、`thought`、小写变体、任务标题整句）。
- **根因**：自由文本字段当枚举用，提示词未钉死输出域，后处理无归一化。
- **处置**：标签白名单归一化 + 脱标项落 PARSE_ERROR 桶不进结果。
- **预防**：任何长批前，提示词里显式给出枚举与"只输出枚举值"；收尾脚本必带标签分布直方图，漂移 >1% 报警。

### J29 远端无人值守机的 LaunchAgent 重启陷阱（2026-12-18）

- **现象**：ssh 会话里 `launchctl kickstart -k gui/<uid>/...` 返回 125「Domain does not support specified action」，但服务进程已被杀且未 respawn；`launchctl load -w` / `start` 静默无效。
- **根因**：gui domain 需要活跃登录会话，无人值守机没有；kill 成功 + respawn 失败 = 半死状态。
- **处置**：按 plist 原命令手动拉起服务；launchd 键留待属主下次登录时 kickstart 归位。
- **预防**：远程部署清单必须含「服务重启步」且先验证重启通道可行；跨机同步按 import 闭包算文件集（漏同步 `license.py` 导致新页面 import 崩，是同一事故链的第二根雷）。

### J30 批量 UPDATE 的双条件圈定（2026-12-18）

- **现象**：按内容模式（章节样式标题）圈定 7464 条做类型迁移，19 条已被细分为 Event/Method/Project/Technology 的实体因 label 恰好同模式被误迁。
- **根因**：WHERE 只按内容模式，没限定起点类型。
- **处置**：行级备份里有迁移前类型，按备份类型差集 3 分钟纠偏恢复。
- **预防**：批量 UPDATE 目标集 =「内容模式 × 起点类型」双条件；备份先行（库级 + 行级 JSON）是最后一道保险，任何手术级写前不可省。

### J31 语义臂「满池坍缩到 1」：空字段 × 去重键交互（2026-12-18）

- **现象**：语义检索多数查询只回 1 hit；诊断显示 `semantic_search(limit=30)` 原始返回 30 条满池、距离正常，30 chunks 折叠到 13 文档后进入融合仅剩 1 条。
- **根因**（三层洋葱）：① 向量行缺 `canonical_path` → 后处理 path 去重把全部空串互为同键，首条占位后其余 12 条全被砍；② 字段回查的触发条件错挂在「title 空」上——title 有值即跳过回查，path 永远补不上；③ `setdefault` 对「键存在但值为空串」不覆盖，兜底形同虚设。
- **处置**：回查条件扩为「title 或 canonical_path 任一为空」，空串直赋覆盖；path 去重键兜底 `doc:{doc_id}`。三查询全 1→10 hits。
- **预防**：去重键绝不允许空值参与（空串互为同键是无声坍缩）；字段补齐的触发条件必须覆盖所有消费该字段的下游路径；「XX setdefault 就行」这类兜底要用真实空值用例测过再信。

### J32 增量写入的 overwrite 自杀开关 + 窗口格式错配（2026-12-18）

- **现象**：手动回流任务与 indexer 守护并发跑一轮后，生产向量库 4.3 万 chunk 只剩 222——全表被本轮增量覆盖。
- **根因**（两雷连锁）：① LanceDB 写入的 `except` 分支用 `mode=overwrite` 兜底——`add` 失败（并发写冲突即触发）时不是报错，而是把整表覆盖成本轮 222 行增量；② 增量窗口 `updated_at >= datetime('now','-1 hour')` 格式错配——库存 `YYYYMMDDHHMMSS` 与 sqlite `YYYY-MM-DD HH:MM:SS` 字符串比较恒真，守护每轮都在嵌 LIMIT 100 截断的任意文档，`add` 频率被放大直至撞并发。
- **处置**：overwrite 仅限「表不存在」的初次创建（open 失败才 create，add 失败抛错保留现场）；窗口改 `strftime('%Y%m%d%H%M%S','now','-1 hour')` 同格式比较；守护 kickstart 重启吃新代码后全量回灌重建。
- **预防**：任何「except 里建表/写表」的兜底分支，先问一句「这个分支被触发时原表还在吗」——overwrite/create 是不可逆覆盖，永远不该当错误处理路径；时间窗口比较两侧格式必须实测同型；长跑写入进程与守护并存时，add 的并发失败路径就是数据安全边界。
- **延伸发现（同日）**：indexer 嵌库走 `_embed_texts_st`（本地 sentence-transformers，512 维），查询端 `semantic_search` 走 `_embed_texts(task="query")` 的 omlx 后端（768 维）——嵌库与查询两条通道维度分裂，indexer 增量嵌的向量查询端永远查不到。修复：indexer 统一走 `_embed_texts(all_texts, task="document")` 与查询同源；重建向量库必须用与查询相同的 embed 通道。
- **更阴险的第三层**：LanceDB `add` 不校验维度——768 维行能静默 add 进 512 维表，混维表在 search 时才炸（报「no vector column」这类误导性错误）。重建库必须 drop 旧表后由首批 create 定型 schema，绝不往既有表 add 不同来源的向量。
