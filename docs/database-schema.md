# 数据库集合与字段字典

本文档记录 `long-term-memory-system` 在正式 MongoDB 数据库（默认库名 `memory_rag`）中维护的全部 5 个集合及其所有字段、数据类型、索引规则、ID 命名约定，以及数据库物理字段与 HTTP/MCP 接口返回结构之间的映射关系。

## 集合总览

| 集合名 | 角色定位 | 主键格式 | 说明 |
| --- | --- | --- | --- |
| `memory_registry` | 公开记忆主目录 | `convMemId-*` 或历史 `eventMemId-*` | 保存所有公开会话记忆的编号、类型与时间戳，用于排序、分页与类型过滤 |
| `conversations` | 会话顶层文档 | 与 `memory_registry._id` 一致 | 保存会话标题、摘要、标签、来源路径、参考文档、消息总数与对话头元信息 |
| `chat_messages` | 会话原始消息明细 | `SHA-256([conversation_id, message_id])` | 按单条消息独立存储原始发言，通过 `conversation_id` 与 `seq` 关联父会话 |
| `field_records` | 内部检索切片 | `fmem-<12位十六进制哈希>` | 由服务端自动派生的字段级与消息分片检索资产，禁止对外直接读写 |
| `_schema` | 系统控制元数据 | 固定字符串键名 | 保存存储模式版本、单调数据版本、实例 UUID、索引检查点与迁移状态 |

---

## 1. `memory_registry`（公开记忆主目录）

所有公开记忆（当前仅包含 `conversation`）在写入 `conversations` 的同一事务内，都会在 `memory_registry` 中同步写入或替换一条轻量目录文档。

| 字段名 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `_id` | `string` | 是 | 主记忆唯一编号（新记录前缀为 `convMemId-`，历史兼容记录前缀为 `eventMemId-`） |
| `memory_kind` | `string` | 是 | 固定为 `"conversation"` |
| `created_at` | `string` | 是 | 创建时间，本地 ISO 8601 字符串（精确到秒，例如 `"2026-12-11T17:30:00"`） |
| `updated_at` | `string` | 是 | 最近更新时间，本地 ISO 8601 字符串（精确到秒） |

### 索引定义
- `("updated_at", -1), ("created_at", -1), ("_id", -1)`：默认倒序排序索引
- `"memory_kind"`：按记忆类型过滤索引

---

## 2. `conversations`（会话顶层文档）

`conversations` 保存每条会话记忆的顶层属性和会话头元信息。在 MongoDB 模式下，原始消息数组不直接内嵌在该文档中，而是拆出存放在 `chat_messages` 集合中。

| 字段名 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `_id` | `string` | 是 | 会话主记录编号，与 `memory_registry._id` 一致 |
| `memory_kind` | `string` | 是 | 固定为 `"conversation"` |
| `created_at` | `string` | 是 | 创建时间（ISO 8601） |
| `updated_at` | `string` | 是 | 最近更新时间（ISO 8601） |
| `title` | `string` | 是 | 会话标题，经单行空白压缩处理 |
| `short_summary` | `string` | 是 | 简短摘要，受 `summary.short_summary_max_length` 限制（默认 120 字符，超长截断并附加 `...`） |
| `reference_doc_path` | `string` | 是 | 参考文档路径字符串；未指定时为空字符串 `""` |
| `tags` | `list[string]` | 是 | 去重保序的标签字符串数组；调用方未传时由服务端兜底生成 |
| `source_paths` | `list[string]` | 是 | 规范化并去重后的来源文件路径或链接数组（Windows 路径统一正斜杠并去除 `\\?\` 前缀） |
| `retrieval_fields` | `list[string]` | 是 | 参与主记录向量文本拼接的字段名数组（内部字段，详情接口不对外返回） |
| `dialogue_header` | `object` | 结构化会话必填 | 原始 `raw_dialogue` 去除 `messages` 后的头部对象；与 `legacy_raw_dialogue` 互斥 |
| `dialogue_header.schema_version` | `int` | 是 | 结构化对话协议版本，当前固定为 `1` |
| `dialogue_header.metadata` | `object` | 否 | 会话级只存不向量化的 JSON 元数据（例如 `session_id`、`source_kind`、`rollout_path`、`migrated_from` 等） |
| `message_count` | `int` | 是 | 该会话包含的原始消息总条数（旧版纯文本记录为 `0`） |
| `session_id` | `string` | 否 | 当 `dialogue_header.metadata.session_id` 为字符串时自动提升至顶层，便于原生查询 |
| `legacy_raw_dialogue` | `string` | 否 | 仅早期非结构化纯文本兼容记录存在；与 `dialogue_header` 互斥 |

### 索引定义
- `"session_id"`：按外部客户端会话 UUID 检索候选会话

---

## 3. `chat_messages`（会话原始消息明细）

`chat_messages` 将每条结构化会话中的每一轮发言存为独立文档。单条文档大小受 MongoDB BSON 16 MiB 限制，超出时拒绝整个写事务。

| 字段名 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `_id` | `string` | 是 | 稳定主键，计算公式为 `SHA-256(json([conversation_id, message_id]))` 的 64 位十六进制摘要 |
| `conversation_id` | `string` | 是 | 所属会话主记录编号，关联 `conversations._id` |
| `seq` | `int` | 是 | 消息在该会话内的 0 基顺序编号（`0, 1, 2, ...`），用于按原序分页和区间读取 |
| `message_id` | `string` | 是 | 消息在所属会话内的唯一标识（未提供时由服务端生成 `msg-<12位十六进制哈希>`） |
| `role` | `string` | 是 | 发言角色，仅允许 `"user"` 或 `"assistant"` |
| `content` | `string` | 是 | 规范化换行符（`\r\n` 统一为 `\n`）并去除首尾空白后的非空正文 |
| `timestamp` | `string` | 否 | 消息时间字符串，仅在输入非空时写入 |
| `metadata` | `object` | 否 | 消息级 JSON 元数据（例如 `legacy_id`、`legacy_memory_kind` 等），仅在输入非空时写入 |

### 索引定义
- `("conversation_id", 1), ("message_id", 1)`（唯一联合索引）：按会话与消息标识精确定位 `seq`
- `("conversation_id", 1), ("seq", 1)`（唯一联合索引）：按会话顺序或锚点前后窗口范围读取消息

---

## 4. `field_records`（内部细粒度检索切片）

`field_records` 由服务端在写入或更新 `conversation` 时自动派生，并进入 FAISS 向量索引。命中切片后，检索阶段通过 `source_memory_id` 折叠回所属会话主记录。

| 字段名 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `_id` | `string` | 是 | 内部切片编号（前缀为 `fmem-`）；普通字段按 `source_memory_id\|source_field_name` 哈希生成，消息分片按 `source_memory_id\|raw_dialogue\|message_id\|chunk_index` 哈希生成 |
| `memory_kind` | `string` | 是 | 固定为 `"field_record"` |
| `source_memory_id` | `string` | 是 | 所属会话主记录编号，关联 `conversations._id` |
| `source_field_name` | `string` | 是 | 派生来源字段名：`title`、`short_summary`、`tags`、`reference_doc_path` 或 `raw_dialogue` |
| `source_field_value_text` | `string` | 是 | 参与向量编码或展示的纯文本（标签以中文逗号拼接；消息分片格式为 `"{role}: {content}"`） |
| `value` | `string \| list[string] \| object` | 是 | 原始结构化字段值：普通文本字段为 `string`；`tags` 为 `list[string]`；`raw_dialogue` 分片为下表所示对象 |
| `created_at` | `string` | 是 | 继承自所属主记录的 `created_at` |
| `updated_at` | `string` | 是 | 继承自所属主记录的 `updated_at` |

### `field_records.value` 在 `source_field_name == "raw_dialogue"` 时的结构

| 子字段名 | 类型 | 说明 |
| --- | --- | --- |
| `message_id` | `string` | 所属消息的 `message_id` |
| `role` | `string` | 发言角色（`"user"` 或 `"assistant"`） |
| `message_index` | `int` | 该消息在会话中的 0 基位置序号（对应 `chat_messages.seq`） |
| `chunk_index` | `int` | 当前消息分片的 0 基序号 |
| `chunk_count` | `int` | 该条消息切分后的总分片数 |
| `content` | `string` | 当前分片的解码后正文 |

### 索引定义
- `("source_memory_id", 1), ("source_field_name", 1)`：按主记录与字段精确更新或清理切片
- `("updated_at", -1), ("created_at", -1), ("_id", -1)`：全量索引扫描排序

---

## 5. `_schema`（系统控制与恢复元数据）

`_schema` 存储数据库模式版本、检查点以及 WAL 一致性状态，包含以下固定 `_id` 文档：

| 文档 `_id` | 核心字段 | 说明 |
| --- | --- | --- |
| `schema` | `version: int` | 存储结构版本号（当前为 `1`） |
| `store_revision` | `value: int`, `last_operation_id: string` | 在每次受管业务写事务提交时原子递增，与向量文件检查点对齐 |
| `wal_identity` | `uuid: string` | 32 位十六进制数据库身份标识，防止跨库误用 WAL 日志或索引文件 |
| `index_integrity` | `status`, `wal_format`, `revision`, `committed_revision`, `token`, `operation`, `field_policy`, `last_operation_id`, `last_aborted_operation_id`, `files_sha256` | 记录最近一次已验证的时间线与三份向量文件的 SHA-256 哈希，以及崩溃恢复所需的提交栅栏状态 |
| `migration` | `status`, `run_dir`, `verified_entries` | 由 SQLite 迁入 MongoDB 的库记录迁移状态、归档批次目录与核验条数 |

---

## SQLite 回退模式对应表结构

当 `storage.backend` 配置为 `sqlite` 时，[memory_store.py](file:///C:/Projects/AI-memory/long-term-memory-system/memory_store.py) 维护 3 张物理表与 2 个只读视图（`PRAGMA user_version = 4`）：

| SQLite 对象 | 类型 | 与 MongoDB 的差异说明 |
| --- | --- | --- |
| `memory_registry` | 表 | 列为 `id`、`memory_kind`、`created_at`、`updated_at` |
| `conversations` | 表 | 列为 `id`、`title`、`short_summary`、`raw_dialogue`（完整对话 JSON 字符串）、`reference_doc_path`、`tags_json`、`source_paths_json`、`retrieval_fields_json` |
| `field_records` | 表 | 列为 `id`、`source_memory_id`、`source_field_name`、`source_field_value_text`、`source_field_value_json`、`created_at`、`updated_at` |
| `public_memory_view` | 视图 | 联合 `memory_registry` 与 `conversations` |
| `all_memory_view` | 视图 | 联合 `public_memory_view` 与 `field_records` |

---

## 数据库字段与接口返回字段的映射差异

1. **主键命名**：MongoDB 文档使用 `_id`，HTTP/MCP 接口返回值统一映射为 `id`。
2. **内部字段过滤**：详情接口（`GET /api/v1/memories/{id}` 与 `POST /api/v1/memories/details`）不返回内部字段 `retrieval_fields`。
3. **对话动态组装与裁剪**：
   - 存储层将会话头保存在 `conversations.dialogue_header`，将消息保存在 `chat_messages`。
   - 调用详情接口传入 `full_dialogue=true` 时，后端按 `seq` 升序组装完整 `raw_dialogue: {schema_version, metadata?, messages}`。
   - 传入 `full_dialogue=false` 时，后端仅查询所需范围的 `chat_messages`，组装只读上下文视图并在 `raw_dialogue` 中附加 `context` 字段以及 `{"type": "omission", "omitted_count": N, "content": "..."}` 占位项。
4. **搜索轻量投影**：`POST /api/v1/search` 仅返回 `config/settings.yaml` 中 `results.search_fields` 指定的轻量字段（当前为 `id`、`memory_kind`、`updated_at`、`created_at`、`title`、`short_summary`、`tags`、`reference_doc_path`），并动态附加 `score`、`matched_fields`、`matched_messages` 和 `matched_message_ids`。
