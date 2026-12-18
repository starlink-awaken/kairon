# KOS 用户指南（v2.0）

> KOS — Knowledge Operating System：本地优先的个人知识操作系统。
> 把你的 Markdown 库变成可检索、可关联、可喂养 AI 的知识资产。全部数据留在本机，零云依赖。

---

## 1. KOS 是什么

- **三臂检索**：关键词（FTS5 中文分词）/ 语义（本地向量）/ 图谱（实体关系），hybrid 融合排序
- **知识图谱**：从笔记自动抽取实体与关系，可视化浏览你的知识结构
- **上下文工厂**：按 token 预算把检索结果组装成 LLM 可直接吃的上下文
- **体系质量评估（QAS）**：六维给你的知识体系打分，低质量体系自动降权
- **Web 界面**：零 JS 服务端渲染，纸感设计，打开浏览器就能用

**环境要求**：macOS / Linux，Python ≥ 3.10，约 500MB 磁盘（1 万篇笔记规模）。

---

## 2. 部署

### 方式一：一条命令安装（推荐）

```bash
# 在 kairon 仓库根目录
python3 packages/kos/scripts/kos_install.py --kos-home ~/kos-data
```

安装器会：自检环境（Python/jieba/lancedb/sqlite3/KOS_HOME 可写）→ 建数据目录 → 注册三个 launchd 常驻服务（web 检索 / 索引器 / 巡检）→ 打印访问地址。

装完打开 **http://localhost:8766**，首访进 `/onboarding` 首运向导。

```bash
# 只自检不安装（零写入）
python3 packages/kos/scripts/kos_install.py --kos-home ~/kos-data --check
```

已有同名 launchd 服务时安装器一律跳过不覆盖（本机在役服务安全）。

### 方式二：手动跑（试用/开发）

```bash
cd kairon && uv sync            # 建虚拟环境
export KOS_HOME=~/kos-data      # 数据目录（库/向量/配置全在这）
.venv/bin/kos ingest --dir ~/你的笔记目录 --dry-run   # 预览
.venv/bin/kos ingest --dir ~/你的笔记目录             # 实跑导入
.venv/bin/kos index --incremental                      # 建索引
.venv/bin/uvicorn kos.web.app:app --port 8766          # 起 web（前台）
```

### 环境变量

| 变量 | 作用 | 缺省 |
|---|---|---|
| `KOS_HOME` | 数据目录（sqlite 库/向量/快照/配置） | `~/.kos` |
| `KOS_EMBED_URL` | 语义臂嵌入端点（OpenAI 兼容） | 无则语义臂降级，关键词臂照常 |
| `OMLX_EMBED_MODEL` | 嵌入模型名 | 按端点定 |
| `KOS_LICENSE_SECRET` | License 签发密钥（运营用，普通用户不需要） | — |

### 语义臂（可选）

语义检索需要本地/内网嵌入服务（如 oMLX、Ollama 的 OpenAI 兼容端点）。没有也能用：hybrid 自动降级为纯关键词+图谱，功能不缺，召回少一臂。

---

## 3. 首运 5 分钟（/onboarding）

浏览器打开 `http://localhost:8766/onboarding`，四步卡带你走完：

1. **导入**：`kos ingest --dir ~/你的笔记目录 --zone 我的笔记`（先加 `--dry-run` 预览）
2. **建索引**：`kos index --incremental`
3. **第一搜**：首页输入关键词（页内给了三个示例查询芯片）
4. **看实体**：打开实体索引页看自动抽取的知识结构

空库时页面有醒目横幅提示。不想用你自己的库？侧栏有示例库命令：

```bash
kos ingest --dir packages/kos/seeds --zone 示例库   # 6 篇示例笔记
```

---

## 4. 导入笔记

### Obsidian vault 一键直迁

```bash
kos ingest --dir ~/obsidian-vault --zone 我的笔记            # 实跑
kos ingest --dir ~/obsidian-vault --dry-run                  # 预览：篇数/字数/tags/zone 推断/别名候选
```

- 递归吃全部 `*.md`；自动跳过 `.obsidian`/`.trash`/一切隐藏目录
- **frontmatter 语义映射**：

| frontmatter 字段 | 去向 |
|---|---|
| `tags: [proj/kos, 论证]` | 检索面（FTS tags 列，可按 tag 搜） |
| `zone: work` | 目标体系（CLI `--zone` 优先） |
| `aliases: [知识库, KOS]` | 预览报告候选 + 存入 metadata（不建实体） |

- 无 frontmatter 的裸 Markdown 照常导入（走通用通道）

### 其他格式

```bash
kos ingest ~/some/dir          # 混收模式：Markdown/JSON/TXT
kos ingest --files a.md b.json # 白名单文件（source=绝对路径，供撤回反查）
```

### 撤回

```bash
kos withdraw --source /abs/path    # 按来源撤回
kos withdraw --zone 试验区          # 按体系撤回
```

---

## 5. 检索

### Web（首页 http://localhost:8766）

- 输入即搜，联想下拉（suggest），最近检索芯片化留存
- 三臂模式可切：keyword / semantic / graph / hybrid（默认 hybrid）
- `/search` 的参数形态：`http://localhost:8766/?q=关键词&mode=hybrid`

### CLI

```bash
kos search '信息化' --mode hybrid        # 混合检索
kos search '信息化' --mode semantic      # 语义臂
kos search --json                        # JSON 输出（喂脚本）
kos suggest '信息'                       # 联想补全
kos related '某实体'                     # 共现实体推荐
kos history                             # 检索历史
```

### 检索质量机制（QAS 自动降权）

`kos quality` 或 `/patrol` 页可看六维体系评分：密度/结构/连通/洁净/可检索/**时效**。低分体系（C/D/E 档）在 hybrid 排序中自动降权——老资料、垃圾实体堆不会被当一等公民排序。

---

## 6. 上下文工厂（喂 LLM）

Web `/context` 页：输入问题 + token 预算，组装检索结果为结构化上下文（标题/正文/实体关联），复制即可粘贴给任何 LLM。

```bash
kos context 'KOS 检索架构' --budget 2000   # CLI 形态，输出带 token 计数
```

---

## 7. 知识图谱与本体

### Web

- `/graph`：关系全景 + 类型层级 + 谓词分布 + 实体列表（四锚分节导航）
- `/entities`：实体索引卡，canonical 名过滤，支持跳页
- `/modeling`：元模型漂移监控（类型/谓词注册面）

### CLI 本体工具族

```bash
kos onto list            # 实体列表
kos onto card <实体ID>   # 实体卡（关系/文档/路径）
kos onto graph <实体ID>  # 局部图谱
kos onto extract         # 从文档抽取实体
kos evolve               # 去重/归一/问题检测
```

**实体类型体系**（11 类）：Concept / Person / Organization / Project / Event / Document / Technology / Method / Metric / location / **Section**（文档章节锚，自动归类不污染概念池）。

---

## 8. 体系与质量运维

```bash
kos status               # 系统状态
kos monitor              # 健康检查
kos quality              # QAS 六维快照（重算并落盘）
kos quality --report     # 只读报告
kos snapshot             # 数据目录一致性热备
kos rebuild-fts          # 重建全文索引（CJK 统一分词）
kos cache --clear        # 清检索缓存
kos memory               # 记忆分层管理
kos multimodal           # 图片/音视频转可检索内容
```

`/patrol` 页：库规模三联趋势（docs/ents/rels spark 线）+ 告警史 + 体系质量卡。

---

## 9. License（Free / Pro）

- **Free**：本地全功能免费——检索/图谱/上下文/导入，全部可用
- **Pro（$99 买断）**：激活未来云同步/云嵌入/多设备能力（上线自动解锁）

```bash
kos --license-verify KOS-XXXX-XXXX     # 验证 key
kos --license-activate KOS-XXXX-XXXX   # 激活（写入 {KOS_HOME}/config/license.key）
```

激活状态看 `/about` 页（授权 Pro·买断已激活·指纹，或 Free + 激活提示）。离线验签，不联网。

---

## 10. 常见问题

**Q：语义检索没结果？**
嵌入服务未配（`KOS_EMBED_URL`）时语义臂自动降级。配好端点后跑 `kos index --incremental` 补向量。

**Q：导入重复了？**
文档按内容指纹去重；`withdraw --source` 撤回后重导即可。

**Q：服务怎么重启？**
launchd 方式：`launchctl kickstart -k gui/$(id -u)/com.kos.web`（indexer/cycle 同理）。手动方式：杀 uvicorn 进程重跑。

**Q：数据在哪？怎么备份？**
全在 `KOS_HOME`。`kos snapshot` 出一致性热备；直接拷目录前先停服务。

**Q：支持 Windows 吗？**
v1 面向 macOS/Linux。Windows 建议 WSL2。

---

*KOS v2.0 · 本地优先 · AGPL 内核 · 2026-12*
