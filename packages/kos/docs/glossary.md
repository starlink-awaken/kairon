# KOS 术语表

每个词一句白话，定义均从源码实读（标注出处），随代码演进以源码为准。

---

## zone

**知识的归属地。** 每个文档、实体都隶属于一个 zone，检索结果按 zone 标色（朱砂 personal / 苔绿 family / 靛蓝 default）。当前运行清单见 `KOS_HOME/manifest.json`：`personal`（个人域文本面）、`family`（家庭生活域文本面）、`genesis-engineering-candidate`（创世工程候选，仅显式文件）、`workspace`（KOS 自身，不参与索引）。

- 源码：`src/kos/web/app.py`（ZONE_COLOR、结果 zone 字段）；zone 清单读 `KOS_HOME/manifest.json`
- 延伸：[quickstart · 五页 UI](quickstart.md)

## 三臂检索

**关键词、向量语义、图谱三路并发搜，RRF 融合排出一个榜单。** keyword 臂走 SQLite FTS5（jieba 中文分词）；semantic 臂走 LanceDB 向量（本地嵌入服务生成）；graph 臂走本体图谱多跳遍历。默认模式 `hybrid` 三臂全开，可指定单臂。结果卡片右上角的单字徽章（关/语/图）标明每条命中来自哪条臂。

- 源码：`src/kos/hybrid_search.py`（`HybridSearchEngine`，mode: keyword|semantic|graph|hybrid）
- 延伸：[RRF 融合](#rrf-融合)

## RRF 融合

**多路榜单的合并规则。** Reciprocal Rank Fusion——每条结果按它在各臂榜单里的名次贡献分数（`_rrf_score`），三臂都命中的文档自然排前。不需要调权重，名次说话。

- 源码：`src/kos/hybrid_search.py`（结果字段 `_rrf_score`）

## 桥（关系）

**连接两个实体的带谓词的边。** 存于 `kos_relations` 表（source_id → predicate → target_id），谓词描述关系类型，如 `reports_to`（汇报给）、`manages`（管理）、`member_of`（属于）、`works_on`（参与）。图谱页的关系连线、多跳推理的路径，走的都是桥。

- 源码：`src/kos/web/app.py`（graph 页 `SELECT ... FROM kos_relations`）；谓词模式见 `manifest.json` 的 `predicatePatterns`
- 延伸：[图谱问答](#图谱问答)

## 记忆闭环

**检索行为沉淀成记忆，记忆反过来喂检索。** 三层：L1 短期记忆（当前会话，内存 dict，关了就没了）；L2 中期记忆（搜索历史 JSON 文件，LRU 淘汰，上限 200 条——"你最近常搜什么"）；L3 长期记忆（本体图谱 SQLite，永久——"你的知识结构里有什么"）。每次搜索会记入 L1/L2，首页的「热门查询」就来自 L2。

- 源码：`src/kos/memory_tier.py`（`MemoryTier`，L1/L2/L3 三层）
- 延伸：[quickstart · 上下文组装](quickstart.md)

## 陈旧度

**知识也有保质期。** 按 TTL 规则给文档/知识标新鲜程度：news 类 24 小时、technical 类 7 天、concept 类 30 天、fact 类永不过期。巡检周期性扫描，超龄的进陈旧清单提醒复核。

- 源码：`src/kos/freshness.py`（TTL 规则 news:24h / technical:7d / concept:30d / fact:永不过期）

## 巡检

**三项周期体检：订阅、共识、陈旧度。** 由 launchd `com.kos.cycle` 每 1800 秒驱动：遍历活跃订阅推新匹配；列出过期共识（确认流候选输入）；扫描知识陈旧。只读巡检 + 轻量写，任何子任务失败不拖垮其余。巡检页（/patrol）可视化三任务结果。

- 源码：`src/kos/maintenance/cycle_tasks.py`；服务节奏 `scripts/kos_install.py`（cycle interval 1800s）
- 延伸：[订阅](#订阅)、[共识](#共识)、[陈旧度](#陈旧度)

## 订阅

**让 Agent 替你盯主题。** 订阅一个关键词主题后，巡检周期里检查是否有新文档匹配，有就推送通知。存于 `kos_subscriptions` 表。

- 源码：`src/kos/agent/subscription.py`（`SubscriptionService.subscribe / check_matches / unsubscribe`）

## 共识

**一条知识被确认到什么等级。** 三级模型：L1 Agent 自检（30 天有效期，可自动续签）、L2 用户确认（90 天，需用户参与）、L3 红队验证（365 天，需红队参与）。过期共识由巡检列出，进入确认流。

- 源码：`src/kos/consensus/api.py`（`EXPIRY_DAYS = {1: 30, 2: 90, 3: 365}`）

## 上下文工厂

**把检索结果压装成 LLM 能直接吃的上下文。** 输入一个查询，按 token 预算控制召回量、压缩长文档（智能摘要/裁剪）、组装成结构化上下文，还能融合三层记忆和历史查询。给 AI 编程助手喂背景材料的标准姿势。上下文页（/context）可视化这个过程。

- 源码：`src/kos/context_engine.py`（`ContextEngine.build_context`，检索预算控制/结果压缩/上下文组装/分层记忆）
- 延伸：[检索预算](#检索预算)

## 检索预算

**按查询复杂度动态分配召回量。** 简单查询少召回省 token，复杂查询多召回保覆盖。`/api/v1/context?q=...&budget=...` 的 budget 参数就是它。

- 源码：`src/kos/context_engine.py`；API 见 `src/kos/web/app.py`（/api/v1/context）

## 索引器

**让索引追上你的文件。** SHA-256 指纹驱动的增量索引：只对内容变化的文件重建（秒级），支持 .md/.txt/.docx/.pdf/.xlsx 可插拔格式处理器。守护进程模式每 300 秒跑一轮——这就是"刚写的文件最长 5 分钟后才搜得到"的原因。三层误标防护挡住误归类。

- 源码：`src/kos/indexer/engine.py`（fingerprint-driven incremental indexing）；节奏 `scripts/kos_install.py`（indexer `--daemon --interval 300`）

## 图谱问答

**在关系网里找答案。** 基于本体图谱的多跳推理：BFS/DFS 遍历、按关系置信度评分、最短路径查找、隐含关联发现（两个看似无关的实体其实有路径相连）。检索"Principal"时 graph 臂命中"个人时间线/家族谱系"就是它在工作。

- 源码：`src/kos/graphrag.py`（`GraphRAG.multi_hop_search / find_path / discover_implicit`）

## KOS_HOME

**KOS 的数据目录，一切状态的家。** 索引库（kos-index.sqlite）、向量库（vectors/）、配置（config.json / manifest.json）、搜索历史（search_history.json）都在这。默认 `~/.kos`，用环境变量 `KOS_HOME` 指定。备份知识库 = 备份这个目录 + 你的原始文件不动。

- 源码：`src/kos/config.py`（`os.environ.get("KOS_HOME", ...)` 兜底 `~/.kos`）
