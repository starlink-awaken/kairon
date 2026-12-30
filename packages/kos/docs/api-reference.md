# KOS Web API Reference

> 依据源码 `src/kos/web/app.py` 实读提取 + 本地服务实测（2026-12-14，`http://127.0.0.1:8766`，
> 实测时服务状态 healthy，document_count=30819）。原始响应示例来自当日 curl 实测。T401 于 2026-12-30 复核了健康契约并使用隔离合成数据，以下健康示例为新契约示意，不代表生产库。

## 服务信息

| 项 | 值 |
|---|---|
| Base URL | `http://127.0.0.1:8766` |
| 启动命令（已安装 KOS Web 依赖的 Python） | `python -m uvicorn kos.web.app:app --host 127.0.0.1 --port 8766` |
| 架构 | FastAPI + uvicorn（`app.py` 为 FastAPI 应用；`fastapi` 为可选导入，源码含无框架降级分支，但当前运行实例为 FastAPI——实测 422/404/405 响应均为 FastAPI 默认格式） |
| API 前缀 | `/api/v1/`（7 个端点）+ 遗留 `/api/search`、`/health` 与 webhook `/api/collab/callback` |
| 路由总数 | 18（JSON API 10 + HTML 页面 8），与 `app.py` 中路由装饰器数一致 |

## 通用约定

- 所有 API 响应为 JSON（UTF-8）；HTML 页面路由返回 `text/html`。
- 通用错误响应存在以下格式（详见末尾审计章节）；就绪性端点 503 保留类型化健康信封：
  - 手写错误：`{"error": "<消息>"}` 或 `{"detail": "<字符串>"}`
  - FastAPI 框架校验错误：`{"detail": [{"type": "...", "loc": [...], "msg": "..."}]}`
- 计量：每次 `/api/v1/` 检索类调用会向 `usage.db` 落一条用量记录（失败静默，不影响响应）。
- 本文档 curl 示例均使用 `--noproxy '*'`（本机代理会劫持 127.0.0.1 请求）。

---

## v1 API 端点

### 1. GET /api/v1/search — 知识库混合检索

主检索端点（cockpit proxy 等跨项目集成在用）。支持 BM25 + 向量混合模式。

**查询参数**

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `q` | string | 与 `query` 二选一 | — | 检索词 |
| `query` | string | 与 `q` 二选一 | — | `q` 的别名 |
| `mode` | string | 否 | `hybrid` | 检索模式 |
| `zone` | string | 否 | — | 域过滤：未知域 422；已知域结果后过滤（与页面同口径，召回可能少于 limit） |
| `limit` | int | 否 | `10` | 返回条数上限 |

**响应 200**

```json
{
  "query": "知识",
  "mode": "hybrid",
  "results": [
    {
      "doc_id": "948bebb24b1ccc4f8a1533a91a21873ef295d116",
      "title": "Minerva Vault Sink 实现: 按设计文档创建 sinks/vault_sink.py, 研究publish阶段自动归档到Vault",
      "zone": "default",
      "kind": "KnowledgeCard",
      "canonical_path": "kos::default::@驾驶舱/CARDS/tasks/TASK-2026-06-06-004.md",
      "snippet": "...py : +-- vault - sink 标志 ### 使用 minerva research \" 你 的 问题 \" -- vault-sink ...",
      "updated_at": "20260917153013",
      "source": "keyword",
      "_rrf_score": 0.01639344262295082
    }
  ],
  "count": 10,
  "query_plan": {},
  "sources": {},
  "elapsed_ms": 15.3
}
```

**错误**

| 状态码 | 触发条件 | 响应体 |
|---|---|---|
| 422 | `q` 与 `query` 均缺失 | 数组信封：`{"detail": [{"type": "value_error", "loc": ["query", "q"], "msg": "q or query is required", "input": null}]}` |
| 422 | `q` 超过 200 字符 | 数组信封（msg: `q too long: max 200 chars`）。`q`/`query` 长度上限 200 字符，页面与 API 同门 |
| 422 | `zone` 不是已知域 | 数组信封（msg: `unknown zone: <值>; valid: [...]`，param=zone） |
| 500 | 检索引擎内部异常 | `{"error": "<异常消息>"}` |

```bash
curl --noproxy '*' "http://127.0.0.1:8766/api/v1/search?q=知识&limit=3"
curl --noproxy '*' "http://127.0.0.1:8766/api/v1/search"
# → 422 {"detail":[{"type":"value_error","loc":["query","q"],"msg":"q or query is required","input":null}]}
```

### 2. GET /api/v1/suggest — 搜索建议

前缀补全建议（基于知识库文档标题/实体标签）。推荐用 `q`；`prefix` 为兼容别名（`q` 优先），长度上限 200 字符。

**查询参数**

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `q` | string | 是（或 `prefix`） | — | 查询前缀，≤200 字符 |
| `prefix` | string | 否 | — | 兼容别名（旧客户端） |
| `limit` | int | 否 | `8` | 建议条数上限 |

**响应 200**

```json
{
  "prefix": "知",
  "suggestions": [
    {"text": "知识订阅", "type": "zone"},
    {"text": "知识库", "type": "title"}
  ],
  "count": 8
}
```

**错误**

| 状态码 | 触发条件 | 响应体 |
|---|---|---|
| 422 | `q` 与 `prefix` 均缺失 | 数组信封：`{"detail": [{"type": "value_error", "loc": ["query", "q"], "msg": "q or prefix is required", "input": null}]}` |
| 422 | 超过 200 字符 | 数组信封（msg: `q too long: max 200 chars`） |
| 500 | 内部异常 | `{"error": "<异常消息>"}` |

实测注意：`prefix=`（空字符串）**不报错**，返回 `200 {"suggestions": [], "prefix": ""}`。

```bash
curl --noproxy '*' "http://127.0.0.1:8766/api/v1/suggest?prefix=知&limit=5"
```

### 3. GET /api/v1/context — LLM 上下文构建

把检索结果组装成 LLM-ready 分段上下文。

**查询参数**

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `q` | string | 是 | — | 检索词 |
| `mode` | string | 否 | `balanced` | 构建模式 |

**响应 200**

```json
{
  "query": "知识",
  "mode": "balanced",
  "persona": null,
  "sections": [
    {"type": "overview", "content": "…", "tokens": 320}
  ],
  "total_tokens": 1955,
  "sources_count": 14,
  "truncated": false,
  "elapsed_ms": 2.2
}
```

**错误**

| 状态码 | 触发条件 | 响应体 |
|---|---|---|
| 422 | `q` 缺失 | FastAPI 数组格式（同 suggest） |
| 500 | 内部异常 | `{"error": "<异常消息>"}` |

```bash
curl --noproxy '*' "http://127.0.0.1:8766/api/v1/context?q=知识"
```

### 4. POST /api/v1/verify — 主张验证

对一条 claim 在知识库中检索佐证，返回证据列表。

**请求体**（JSON）

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `claim` | string | 否（缺省为 `""`） | 待验证的主张 |

**响应 200**

```json
{
  "claim": "",
  "evidence_count": 0,
  "results": []
}
```

`results` 元素结构同 `/api/v1/search` 的 `results` 元素。

**错误**

| 状态码 | 触发条件 | 响应体 |
|---|---|---|
| 400 | body 不是合法 JSON | `{"detail": "invalid JSON body"}` |
| 400 | 缺 `agentmesh_task_id` | `{"detail": "missing agentmesh_task_id"}` |
| 422 | 无 body | `{"detail": [{"type": "missing", "loc": ["body"], "msg": "Field required"}]}` |
| 500 | 内部异常 | `{"error": "<异常消息>"}` |

实测注意：`{}`（claim 缺省为空串）**不报错**，返回 `200 {"claim":"","evidence_count":0,"results":[]}`。

```bash
curl --noproxy '*' -X POST -H "Content-Type: application/json" \
  -d '{"claim": "KOS 是知识操作系统"}' "http://127.0.0.1:8766/api/v1/verify"
```

### 5. GET /api/v1/stats — 知识库统计

文档/实体/关系三个计数。

**查询参数**：无。

**响应 200**

```json
{"documents": 30819, "entities": 63, "relations": 88}
```

**错误**

| 状态码 | 触发条件 | 响应体 |
|---|---|---|
| 503 | retrievalDatabase 未初始化（sqlite3.OperationalError） | `{"status": "unavailable", "data_quality": "unavailable", "error": "...", "next_action": "初始化 KOS retrievalDatabase 后再刷新统计。"}` |
| 500 | 其他异常 | `{"error": "<异常消息>"}` |

```bash
curl --noproxy '*' "http://127.0.0.1:8766/api/v1/stats"
```

### 6. GET /api/v1/health — 知识库健康检查

浅层关键词索引就绪性（走 `KosMonitor().index_health()`）。
它检查数据库活性、必需检索索引结构及文档数，不运行完整性全库扫描，
不证明向量服务、检索质量或生产部署已就绪；深层检查仍由维护窗口的 `kos monitor` 执行。
`/health` 仅为 Web/SQLite 活性探针，不能替代本端点。

**查询参数**：无。

**响应 200**（已就绪；合成空索引示意）

```json
{
  "service": "kos",
  "api_version": "v1",
  "version": "2.0",
  "status": "healthy",
  "ready": true,
  "data_state": "empty",
  "checks": {
    "integrity": {"status": "pass", "detail": "alive (full check via `kos monitor` in maintenance window)"},
    "document_count": {"status": "warn", "count": 0},
    "index_schema": {"status": "pass"}
  },
  "timestamp": "2026-12-30T00:00:00"
}
```

有数据时 `data_state=populated`；有效空索引 `ready=true, data_state=empty`，
并不表示已有可检索文档。

**响应 503**：索引缺失、结构异常或检查失败。保持服务身份及 `ready=false`、
`data_state=unavailable`，诊断项可能为空（例如连接本身失败）。消费者不得将连通性、
通用 `version` 字段或遗留 API 的 HTTP 200 当成 KOS v1 就绪。

```json
{
  "service": "kos",
  "api_version": "v1",
  "version": "2.0",
  "status": "error",
  "ready": false,
  "data_state": "unavailable",
  "checks": {}
}
```

```bash
curl --noproxy '*' --fail-with-body "http://127.0.0.1:8766/api/v1/health"
```


### 7. GET /api/v1/clusters — 检索结果聚类

先执行 hybrid 检索，再按主题把结果分簇。

**查询参数**

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `q` | string | 是 | — | 检索词 |
| `limit` | int | 否 | `10` | 检索条数上限 |

**响应 200**

```json
{
  "clusters": [
    {"label": "默认", "icon": "📋", "results": [], "count": 5, "zone": "default"}
  ],
  "ungrouped": []
}
```

**错误**

| 状态码 | 触发条件 | 响应体 |
|---|---|---|
| 422 | `q` 缺失 | FastAPI 数组格式 |
| 422 | `limit` 非整数 | `{"detail": [{"type": "int_parsing", "loc": ["query", "limit"], "msg": "Input should be a valid integer..."}]}` |
| 500 | 内部异常 | `{"error": "<异常消息>"}` |

```bash
curl --noproxy '*' "http://127.0.0.1:8766/api/v1/clusters?q=知识&limit=5"
```

---

## 遗留与杂项 API

### 8. GET /api/search — 检索（遗留 stub）

**⚠️ 遗留端点**：恒返回空结果，不做任何检索。主端点是 `/api/v1/search`。

**查询参数**：`q`、`zone`、`limit`（默认 10）。

**响应 200（恒定）**

```json
{"results": []}
```

### 9. GET /health — Web 面最小健康

**注意**：与 `/api/v1/health` 是**两个不同端点、不同响应结构**（本端点走 `get_health_status()`）。

**查询参数**：无。

**响应 200**

```json
{
  "status": "ok",
  "workspace": {"name": "kos-default", "zones": 4},
  "database": {"path": "~/.kos/kos-index.sqlite", "reachable": true}
}
```

### 10. POST /api/collab/callback — AgentMesh 任务回调 webhook

接收 agentmesh 任务状态回调并更新 KOS 协作任务。

**请求体**（JSON）

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `agentmesh_task_id` | string | 是 | AgentMesh 任务 ID |
| `status` | string | 否 | `completed`→KOS `done`；`failed`/`cancelled`→KOS `failed` |
| `output` | any | 否 | 写入 `resource_usage`（截断 500 字符） |
| `error` | any | 否 | 追加到 `resource_usage` |

**响应 200**

```json
{"status": "ok", "agentmesh_task_id": "task-123", "updated": true}
```

**错误**

| 状态码 | 触发条件 | 响应体 |
|---|---|---|
| 400 | 缺 `agentmesh_task_id` | `{"error": "missing agentmesh_task_id"}` |
| 500 | body 不是合法 JSON | `{"status": "error", "detail": "Expecting value: line 1 column 1 (char 0)"}` |

---

## Web UI 页面路由（HTML，非 JSON API）

以下 9 个路由为服务端渲染页面，返回 `text/html`，一并列出以保持路由清单完整：

| 方法与路径 | 实测状态码 | 说明 |
|---|---|---|
| `GET /` | 200 | 搜索页（参数 `q`、`zone`、`limit` 默认 20） |
| `GET /entities` | 200 | 实体索引页：全量本体实体浏览（参数 `type` 类型筛选、`q` 名称搜索、`page` 分页，每页 60；零 JS） |
| `GET /graph` | 200 | 图谱页：实体同心环 SVG + 类型卡阵（参数 `q` 过滤） |
| `GET /patrol` | 200 | 巡检页 |
| `GET /context` | 200 | 上下文页（参数 `q`、`budget`） |
| `GET /about` | 200 | 关于页 |
| `GET /ontology` | 301 | 永久重定向至 `/graph` |
| `GET /entity/{entity_id}` | 200 | 实体详情页（如 `P:xxx` / `O:xxx`；不存在的实体渲染空卡片，不返回 404） |
| `GET /doc/{doc_id}` | 200 / 404 | 文档详情页；**不存在的 doc_id 返回 404**（HTML） |

**通用路径错误（实测）**

| 状态码 | 触发 | 响应体 |
|---|---|---|
| 404 | 未知 API 路径（如 `/api/v1/nothing`） | `{"detail": "Not Found"}` |
| 405 | 方法不匹配（如 `POST /api/v1/stats`） | `{"detail": "Method Not Allowed"}` |

---

## 错误码审计（2026-12-14 实测）

对每个端点实测错误路径（缺参 / 空参 / 坏 JSON / 不存在资源），全部实际 HTTP 码与响应体如下。
**本审计只记录，不改代码**；修复由 lead 后续派发。

### 实测错误路径全表

| # | 端点 | 错误输入 | 实测状态码 | 响应体（原文） |
|---|---|---|---|---|
| 1 | `GET /api/v1/search` | 无 `q`/`query` | 422 | `{"detail":"q or query is required"}` |
| 2 | `GET /api/v1/suggest` | 无 `prefix` | 422 | `{"detail":[{"type":"missing","loc":["query","prefix"],"msg":"Field required","input":null}]}` |
| 3 | `GET /api/v1/suggest` | `prefix=`（空串） | 200 | `{"suggestions":[],"prefix":""}` |
| 4 | `GET /api/v1/context` | 无 `q` | 422 | `{"detail":[{"type":"missing","loc":["query","q"],"msg":"Field required","input":null}]}` |
| 5 | `GET /api/v1/clusters` | 无 `q` | 422 | `{"detail":[{"type":"missing","loc":["query","q"],"msg":"Field required","input":null}]}` |
| 6 | `GET /api/v1/clusters` | `limit=abc` | 422 | `{"detail":[{"type":"int_parsing","loc":["query","limit"],"msg":"Input should be a valid integer..."}]}` |
| 7 | `POST /api/v1/verify` | body `{}` | 200 | `{"claim":"","evidence_count":0,"results":[]}` |
| 8 | `POST /api/v1/verify` | body `not-json` | 422 | `{"detail":[{"type":"json_invalid","loc":["body",0],"msg":"JSON decode error","input":{},"ctx":{"error":"Expecting value"}}]}` |
| 9 | `POST /api/v1/verify` | 无 body | 422 | `{"detail":[{"type":"missing","loc":["body"],"msg":"Field required","input":null}]}` |
| 10 | `POST /api/collab/callback` | body `{}` | 400 | `{"error":"missing agentmesh_task_id"}` |
| 11 | `POST /api/collab/callback` | body `not-json` | 500 | `{"status":"error","detail":"Expecting value: line 1 column 1 (char 0)"}` |
| 12 | `GET /api/v1/nothing` | 未知路径 | 404 | `{"detail":"Not Found"}` |
| 13 | `POST /api/v1/stats` | 方法不匹配 | 405 | `{"detail":"Method Not Allowed"}` |
| 14 | `GET /doc/nonexistent-doc-id` | 不存在资源 | 404 | HTML 错误页 |
| 15 | `GET /entity/P:nonexistent` | 不存在资源 | 200 | HTML 空卡片（**非 404**） |

500（引擎内部异常）路径无法在不破坏数据的前提下稳定复现，错误码系源码 `except Exception` 分支实读确认（`JSONResponse(content={"error": str(e)}, status_code=500)`）；`/api/v1/stats` 的 503 分支同理。

### 不一致与语义可疑处

1. **422 响应双格式**：同为"缺必填参数"，`/api/v1/search` 返回字符串 `{"detail": "q or query is required"}`（手写 HTTPException），而 `suggest`/`context`/`clusters` 返回 FastAPI 数组格式 `{"detail": [...]}`。客户端若按一种格式解析会踩坑。
2. **`/api/collab/callback` 坏 JSON 返回 500**：客户端错误（非法 JSON）按语义应为 400/422，实测返回 500 且响应体为 `{"status":"error","detail":...}`——与同端点 400 路径的 `{"error":"missing agentmesh_task_id"}` 是**两套不同的错误信封**。
3. **`/entity/{id}` 对不存在实体返回 200 空卡片**，而 `/doc/{id}` 对不存在文档返回 404——同类"资源不存在"行为不一致。
4. **`POST /api/v1/verify` 空 claim（`{}`）返回 200**：不校验空串，静默返回 0 证据；`suggest` 空 prefix 同样 200。语义可疑但无害，至少应在文档中明示。
5. **双健康端点、双 schema**：集成方使用 `/api/v1/health` 的类型化 200/503 就绪性（service / api_version / ready / data_state）；`/health` 仅为 Web/SQLite 活性，不证明索引可用。
6. **错误信封键名混用**（跨端点盘点）：500 统一用 `{"error": ...}`；stats 503 用 `{"status":"unavailable",...}`；collab 500 用 `{"status":"error","detail":...}`；框架 422/404/405 用 `{"detail": ...}`。四种风格并存。

---

*生成方式：源码实读（`app.py` 路由装饰器 18 个）+ 本地服务 curl 实测全部响应。文档中的每个状态码与响应体均来自实测或源码对应分支实读。*
