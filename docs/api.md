# HTTP API 与检索契约

业务后端由 `src/application.py` 启动，默认地址为 `http://127.0.0.1:18761`。交互式文档位于 `/docs`，OpenAPI 契约位于 `/openapi.json`。NiceGUI 网页客户端与 `mcp/server.py` stdio 适配器共用同一套 `/api/v1` 接口。集合与字段字典见 [architecture.md](architecture.md)，快速启动见 [README.md](../README.md)。

---

## 一、HTTP API 路由总览

| 方法 | 路径 | 请求与返回说明 |
| --- | --- | --- |
| `GET` | `/api/v1/status` | 运行状态、公开记录数、`index_integrity`、`search_available`、`waiting_for_index` |
| `GET` | `/api/v1/config` | 返回当前实例配置版本、`fields`（已保存值与生效值）及最近变更进度 |
| `PATCH` | `/api/v1/config` | 提交配置修改（支持热更新项与目录切换）；仅限本机访问 |
| `GET` | `/api/v1/memories` | `kind`（`conversation` 或 `fact`）、`keyword`、`page`、`page_size`（默认 20，上限 100）；返回 `items`、`total`、`page`、`page_size` |
| `POST` | `/api/v1/search` | `query`、`top_k`、`message_top_k`、可选 `kind`；返回 `results`、`linked_facts` 与消息锚点 |
| `GET` | `/api/v1/memories/{id}` | `full_dialogue`、重复 `message_ids` 参数；返回 `record`、`record_hash` |
| `POST` | `/api/v1/memories/details` | `ids`、`matched_message_ids`、`full_dialogue`；返回 `ids`、`records`、`missing_ids` |
| `POST` | `/api/v1/conversations` | 新建会话记录（结构化 `raw_dialogue`） |
| `POST` | `/api/v1/facts` | 新建长期事实记录（完整 `content` 与可选 `links`） |
| `PATCH` | `/api/v1/memories/{id}` | `changes` 与可选 `expected_record_hash` 乐观锁 |
| `DELETE` | `/api/v1/memories/{id}` | 删除单条记录及其切片 |
| `POST` | `/api/v1/memories/batch-delete` | `ids` 批量硬删除 |

创建和修改成功返回 HTTP `200`。列表按 `updated_at`、`created_at`、`id` 倒序；未指定 `kind` 时在 MongoDB 侧通过 `$unionWith` 合并 `conversations` 与 `facts`。关键词按普通字面文本匹配标题、摘要和标签。`fact` 列表项含 `links`，`conversation` 列表项不含 `links`。

---

## 二、检索与详情契约（`search` 与 `get_details_by_ids`）

### 先区分三种读取方式

对于 `conversation`（默认 `results.returnMessageNum=10`）：

| 详情请求 | 返回内容 | `raw_dialogue.context` |
| --- | --- | --- |
| 只传 `ids`，未传消息定位 | 每条会话末尾最多 21 条消息；不足则全部返回 | `mode=tail_preview`，`reason=no_anchors` |
| 传 `ids` 和分组的 `matched_message_ids` | 每个有效锚点前后各 10 条，窗口并集去重 | `mode=matched_context`，`reason=matched_messages` |
| 传 `full_dialogue=true` | 完整原始对话，忽略锚点和数量限制 | 不添加 `context` 或省略项 |

**只传主记忆 ID 不会沿用上一次 `search` 的命中消息，也不会默认返回长会话全文。** `ids` 仅接受主记忆 ID（`convMemId-*`、`factMemId-*`），不接受 `msg-*`；内部 `fmem-*` 会被明确拒绝。对于 `fact`，`get_details_by_ids` 始终返回完整 `content` 与 `links`，不受 `matched_message_ids` 或 `full_dialogue` 影响。

### `search` 参数与配置

| 参数 | 默认值 | 含义 |
| --- | --- | --- |
| `query` | 必填 | 查询文本，优先使用保留关键实体、关系与时间条件的简洁自然语言 |
| `top_k` | `5` | 主记忆数量上限（范围 `1` 至 `search.max_top_k`，当前配置上限 `20`） |
| `message_top_k` | `null` | 每条会话记忆的代表消息上限（必须为正整数，拒绝布尔/小数/字符串/非正数）；缺省使用配置值 `3` |
| `kind` | `null` | 可选类型过滤（`"conversation"` 或 `"fact"`）；省略或 `null` 默认全库混合检索 |

相关配置位于 `config/settings.yaml`：`search.max_top_k`（`20`）、`search.min_similarity`（`null` 关闭过滤）、`search.message_score_gap`（`0.2`）、`search.message_top_k`（`3`）、`results.returnMessageNum`（`10`）。这些参数支持通过 `PATCH /api/v1/config` 热更新，且不改变索引签名。

### 消息选择规则

1. 同一消息多个切片取最高分，排除非有限分数；
2. 每条会话保留与该会话最高消息分差不超过 `message_score_gap` 的候选（不与标题等其他字段分混比）；
3. 按分数降序、同分按位置和消息 ID 排序；
4. 仅保留与所有已选锚点位置距离均大于 `returnMessageNum` 的候选，最多 `message_top_k` 个（不足不凑数）。

主记忆 `score` 是其所属全部 `retrieval_chunks` 切片中的最高相似度。

### `search` 返回字段

| 字段 | 含义 |
| --- | --- |
| `query` / `top_k` / `message_top_k` / `kind` | 实际生效的查询文本、上限与过滤类型（不可用状态返回同样包含） |
| `results` | 轻量候选列表（字段由 `results.search_fields` 控制，不含消息正文） |
| `results[].score` | 主记忆最高相似度 |
| `results[].matched_fields` | 命中字段名（按贡献度排序，最多 3 个） |
| `results[].links` | 仅 `fact` 返回，该事实关联的长期记忆 ID 列表 |
| `results[].matched_messages` | 仅 `conversation` 返回，代表消息 `message_id` 与原始 `score`（降序） |
| `results[].matched_message_ids` | 仅 `conversation` 返回，与 `matched_messages` 顺序和数量一致 |
| `linked_facts` | 由命中 `fact` 的 `links` 一跳扩展的轻量关联事实列表（排除已直接命中项与悬空/内部 ID，上限 `10` 条），每项含 `id`、`memory_kind`、`created_at`、`updated_at`、`title`、`short_summary`、`tags`、`links`、`linked_from` |

索引后台重建中或上次重建失败时，返回 `results=[]`、`linked_facts=[]`、`search_available=false`、`rebuild_state`（`running` 或 `failed`）、`index_refresh_reason` 与 `message`（失败时另附 `last_error`）。调用方必须将其视为“检索暂不可用”，而非“无匹配记忆”。

### `get_details_by_ids` 定位、窗口与只读保护

- 未传定位、`null`、空映射或空列表 -> 末尾预览（`reason=no_anchors`）；
- 至少一个有效消息 ID -> 使用全部有效锚点，失效项写入 `unresolved_message_ids`；
- 传入的消息 ID 全部失效 -> 末尾预览（`reason=anchors_not_found`），并显式列出失效项。

跳过区间插入 `{"type": "omission", "omitted_count": N, "content": "[... 省略 N 条消息 ...]"}`，不计入 `returned_messages`。`raw_dialogue.context` 字段包括 `mode`、`reason`、`total_messages`、`returned_messages`、`truncated`、`anchor_message_ids`、`unresolved_message_ids` 和 `omitted_anchor_count`（固定为 `0`）。

**默认详情始终是只读视图，即使 `truncated=false` 也禁止直接回写 `update`。** 修改或合并会话前必须显式传 `full_dialogue=true` 并核实不含 `context` 或省略项。旧的非结构化纯文本记录需使用 `full_dialogue=true` 读取。

### 检索后按锚点读取示例

第一步调用 `search`：

```json
{"query": "某项目的故障排查过程", "top_k": 5, "message_top_k": 3}
```

第二步根据返回的 `matched_messages` 选取锚点并分组传入详情接口：

```json
{
  "ids": ["convMemId-example"],
  "matched_message_ids": {"convMemId-example": ["msg-A"]},
  "full_dialogue": false
}
```

调用者检查要点：检索不可用时不可把空结果当无证据；收到 `tail_preview` 时需核对是否漏传定位；相似度不等于事实正确概率，历史命中不代表当前状态。

---

## 三、后端配置热更新与目录迁移

先调用 `GET /api/v1/config` 获取当前 `revision` 与字段状态，再通过 `PATCH /api/v1/config` 提交修改：

```json
{
  "expected_revision": "<上次 GET 返回的 revision>",
  "changes": {"search.max_top_k": 10}
}
```

- `fields` 中 `value` 为已保存值，`effective_value` 为当前后端运行值；搜索、结果与摘要参数从下次请求起生效，启动参数标记为 `pending_restart` 待重启生效，含凭据的连接串脱敏返回为 `null`（`redacted: true`）。
- 更换数据目录时提交 `{"paths.data_dir": "D:\\MemoryData"}`（默认仅扫描目标目录复用或按库重建；如需复制原文件，在请求最外层加 `"move_existing_data": true`）。普通保存返回 `200`，目录切换返回 `202` 并可通过 `GET /api/v1/config` 轮询 `change.state` 与 `change.phase`。
- 版本过期返回 `409`，非法字段返回 `422`；网络重试可携带同一 `Idempotency-Key` 防止重复操作。

---

## 四、乐观并发编辑、错误格式与服务器演进

- **乐观并发锁**：调用 `GET /api/v1/memories/{id}?full_dialogue=true`（或 `fact` 详情）可取得顶层 `record_hash`（对规范化 UTF-8 JSON 计算的 SHA-256）。`PATCH /api/v1/memories/{id}` 携带 `expected_record_hash` 时，在与业务写入同一应用锁内校验，可识别同一秒内的并发修改；不匹配返回 `409 RECORD_CHANGED`。上下文预览视图的 `record_hash` 为 `null`。
- **统一错误体**：`{"error": {"code": "...", "message": "...", "details": ...}}`。常用状态码：`400` 业务/关联约束错误，`403` 非本机访问配置或权限拒绝，`404` 记录不存在，`409` 乐观锁或配置版本冲突，`422` 请求体校验错误，`503` 存储或索引未就绪。
- **中断恢复原则**：写入响应中断时客户端保留草稿并先只读核实实际落库状态，不盲目重发 `POST`。
- **服务器演进边界**：当前路由经 `current_identity` 返回本机个人身份。开放公网多用户服务前，需同时补齐登录认证、数据归属隔离、MongoDB 权限与 FAISS 候选范围隔离、HTTPS 及凭据托管方案适配。
