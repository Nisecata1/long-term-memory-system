# 系统架构、数据库字段字典与写入边界

本文档合并说明 `long-term-memory-system` 的系统调用边界、模块职责、MongoDB 与 SQLite 回退存储结构、受管理写入与 WAL 崩溃恢复机制，以及外部归档 Agent 的原生只读查询方式。接口路由与检索契约见 [api.md](api.md)，网页客户端操作见 [frontend.md](frontend.md)。

---

## 一、系统架构与客户端调用边界

浏览器连接独立 NiceGUI 网页进程，Agent 连接 stdio MCP 适配器 `mcp/server.py`；两类客户端均以 HTTP JSON 请求主程序的 `/api/v1` 接口。数据库、嵌入模型、检索切片与 FAISS 文件全部由主程序进程统一管理。

```mermaid
flowchart TD
    Browser["浏览器"] --> GUI["frontend 网页进程 (:18762)"]
    Agent["Codex / Antigravity"] --> MCP["mcp/server.py stdio 适配器"]
    GUI -->|HTTP JSON| API["src/api_http.py (/api/v1)"]
    MCP -->|HTTP JSON| API
    API --> Main["src/application.py 主程序 (:18761)"]
    Main --> Service["src/memory_service.py 业务服务"]
    Service --> Store["MongoDB 5 集合 / SQLite 回退"]
    Service --> Vector["bge-m3 / FAISS / 向量缓存 / 映射"]
```

### 核心模块职责

| 文件 | 职责 |
| --- | --- |
| `src/app_runtime.py` | 本机 MongoDB 启动、主程序单实例启动、状态检查与进程生命周期 |
| `src/application.py` | PowerShell 常驻主程序、FastAPI 服务托管、模型初始化与维护命令入口 |
| `src/api_http.py` | `/api/v1` REST 路由、OpenAPI 契约、统一错误体与乐观锁校验 |
| `mcp/server.py` | stdio MCP 适配器，复用了 `frontend/client.py`，不自行加载数据库和模型 |
| `src/memory_service.py` | 六个公开工具（`save_conversation`、`save_fact`、`update`、`search`、`get_details_by_ids`、`delete_by_ids`）对应的业务函数 |
| `src/memory_domain.py` | 消息规范化、稳定编号、代表消息筛选、上下文窗口与摘要处理等纯规则 |
| `src/memory_access.py` | 搜索和详情读取协调，仅依赖纯业务字典接口 |
| `src/mongo_store.py` | MongoDB 文档、索引、双公开集合（`conversations` / `facts`）路由、消息范围查询与事务 |
| `src/memory_store.py` | SQLite 表结构（`PRAGMA user_version = 6`）、SQL、升级兼容与事务，用于回退环境 |
| `src/record_codec.py` | 两种存储共用的逻辑记录编解码 |
| `src/migration.py` | 迁移、核验、断点续跑与 SQLite 反向导出 |

### 请求与启动约定

1. 网页由 `python -m frontend` 独立启动（默认 `http://127.0.0.1:18762`），业务后端默认监听 `http://127.0.0.1:18761`，两者分别管理 Python 依赖。
2. 外部客户端可通过 `MEMORY_API_URL` 指定 HTTP 或 HTTPS 服务地址（支持路径前缀）。未显式配置时，MCP 默认本机模式调用 `app_runtime.ensure_application()`，经 `/health` 核对配置并按需拉起主程序（可通过 `MEMORY_BACKEND_PYTHON` 指定后端解释器）。
3. 主程序启动读取 [settings.yaml](../config/settings.yaml) 或 `MEMORY_RAG_CONFIG` 指定的配置文件。`/health` 与 `/shutdown` 供生命周期命令使用，`/api/v1/status` 供客户端检测业务与索引就绪状态。
4. 所有业务调用进入同一个应用操作锁；写操作经过索引协调器串行执行数据库事务、切片更新、WAL 日志与外部向量文件替换。
5. 客户端退出后主程序继续运行；Windows 桌面自动启动采用独立于 MCP 宿主 Job Object 的进程生命周期。

---

## 二、数据存储布局与集合字段字典

正式 MongoDB 数据库（默认库名 `memory_rag`）维护 **5 个物理集合**；原先冗余的 `memory_registry` 目录集合与历史 `eventMemId-*` 前缀均已移除。公开记录查询按 ID 前缀直接路由（`convMemId-` 查 `conversations`，`factMemId-` 查 `facts`，未知前缀探测全部公开集合），混合分页采用 MongoDB `$unionWith` 聚合，全局时间线与索引扫描使用有序归并。

### 集合总览

| 集合名 | 角色定位 | 主键格式 | 说明 |
| --- | --- | --- | --- |
| `conversations` | 会话顶层文档 | `convMemId-*` | 保存会话标题、摘要、标签、来源路径、参考文档、消息总数与对话头元信息 |
| `chat_messages` | 会话原始消息明细 | `SHA-256([conversation_id, message_id])` | 按单条消息独立存储原始发言，通过 `conversation_id` 与 `seq` 关联父会话 |
| `facts` | 长期事实记忆 | `factMemId-*` | 保存独立提取、需动态高频维护的结构化事实正文与 `links` 语义链接 |
| `retrieval_chunks` | 内部检索切片 | `fmem-<12位十六进制哈希>` | 服务端自动派生的语义检索资产，禁止对外直接读写，与 FAISS 严格一对一 |
| `_system_state` | 系统控制元数据 | 固定字符串键名 | 保存模式版本、单调数据版本、实例 UUID、索引检查点与迁移状态 |

### 1. `conversations`（会话顶层文档）

原始消息数组在 MongoDB 模式下拆出存放在 `chat_messages` 中，避免单会话膨胀触及单文档限制。

| 字段名 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `_id` | `string` | 是 | 会话主记录编号（前缀 `convMemId-`） |
| `memory_kind` | `string` | 是 | 固定为 `"conversation"` |
| `created_at` / `updated_at` | `string` | 是 | 本地 ISO 8601 时间字符串（精确到秒） |
| `title` | `string` | 是 | 会话标题，经单行空白压缩 |
| `short_summary` | `string` | 是 | 简短摘要，受 `summary.short_summary_max_length` 限制（默认 120 字符） |
| `reference_doc_path` | `string` | 是 | 外部参考文档路径；常规归档为空字符串 `""` |
| `tags` | `list[string]` | 是 | 去重保序的标签数组（不参与向量化） |
| `source_paths` | `list[string]` | 是 | 规范化去重后的来源路径或链接数组（Windows 统一正斜杠并去除 `\\?\`） |
| `retrieval_fields` | `list[string]` | 是 | 内部字段（详情不返回）；候选为 `title`、`short_summary` |
| `dialogue_header` | `object` | 结构化必填 | 原始 `raw_dialogue` 去除 `messages` 后的头部对象；与 `legacy_raw_dialogue` 互斥 |
| `dialogue_header.schema_version` | `int` | 是 | 对话协议版本，当前固定为 `1` |
| `dialogue_header.metadata` | `object` | 否 | 只存不向量化的会话级 JSON 元数据（如 `session_id`、`source_kind`） |
| `message_count` | `int` | 是 | 原始消息总条数（旧版纯文本记录为 `0`） |
| `session_id` | `string` | 否 | 当 `dialogue_header.metadata.session_id` 为字符串时自动提升至顶层便于查询 |
| `legacy_raw_dialogue` | `string` | 否 | 仅早期非结构化纯文本兼容记录存在；与 `dialogue_header` 互斥 |

索引：`("updated_at", -1), ("created_at", -1), ("_id", -1)`；`"session_id"`。

### 2. `chat_messages`（会话原始消息明细）

每条发言独立存储；单条文档超出 MongoDB BSON 16 MiB 限制时拒绝整个写事务，不截断正文。

| 字段名 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `_id` | `string` | 是 | `SHA-256(json([conversation_id, message_id]))` 的 64 位十六进制摘要 |
| `conversation_id` | `string` | 是 | 所属会话主记录编号，关联 `conversations._id` |
| `seq` | `int` | 是 | 该会话内的 0 基顺序编号（`0, 1, 2, ...`），不按 QA 分组，不以时间戳替代顺序 |
| `message_id` | `string` | 是 | 会话内唯一标识（缺省由服务端生成 `msg-<12位十六进制哈希>`） |
| `role` | `string` | 是 | 仅允许 `"user"` 或 `"assistant"` |
| `content` | `string` | 是 | 规范化换行符（`\r\n` 统一为 `\n`）并去除首尾空白后的非空正文 |
| `timestamp` | `string` | 否 | 消息时间字符串，仅输入非空时写入 |
| `metadata` | `object` | 否 | 消息级 JSON 元数据，仅输入非空时写入 |

唯一联合索引：`("conversation_id", 1), ("message_id", 1)` 与 `("conversation_id", 1), ("seq", 1)`。

### 3. `facts`（长期事实记忆）

| 字段名 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `_id` | `string` | 是 | 事实主记录编号（前缀 `factMemId-`） |
| `memory_kind` | `string` | 是 | 固定为 `"fact"` |
| `created_at` / `updated_at` | `string` | 是 | ISO 8601 时间字符串 |
| `title` | `string` | 是 | 事实标题，经单行空白压缩 |
| `short_summary` | `string` | 是 | 简短摘要，受 `summary.short_summary_max_length` 限制 |
| `content` | `string` | 是 | 规范化换行符后的完整事实正文（对应检索标签 `"内容"`） |
| `reference_doc_path` | `string` | 是 | 参考文档路径；未指定时为 `""` |
| `tags` | `list[string]` | 是 | 去重保序的标签数组（不参与向量化） |
| `links` | `list[string]` | 否（默认 `[]`） | A-Mem 语义链接 ID 列表（拒绝 `fmem-*`、自动去重与剔除自环；不参与向量化） |
| `source_paths` | `list[string]` | 是 | 规范化去重后的来源路径或链接数组 |
| `retrieval_fields` | `list[string]` | 是 | 内部字段（详情不返回）；候选为 `title`、`short_summary`、`content` |

索引：`("updated_at", -1), ("created_at", -1), ("_id", -1)`。

### 4. `retrieval_chunks`（内部细粒度检索切片）

`chunks_only_v2` 策略下，FAISS 索引、`memory_embeddings.npy` 与 `meta_NpyRow-to-id.json` **仅收录 `retrieval_chunks` 并与其严格一对一对应**（全部为 `fmem-*`）。公开主记录不再生成拼接复合向量，`tags`、`reference_doc_path`、`source_paths`、`links` 与 `session_id` 不参与向量化（仅更新这些非语义字段时跳过模型推理）。命中切片后经 `source_memory_id` 折叠回所属公开主记录。

| 字段名 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `_id` | `string` | 是 | 普通字段按 `source_memory_id\|source_field_name` 哈希；消息分片按 `source_memory_id\|raw_dialogue\|message_id\|chunk_index` 哈希（均加前缀 `fmem-`） |
| `memory_kind` | `string` | 是 | 固定为 `"field_record"` |
| `source_memory_id` | `string` | 是 | 所属主记录编号，关联 `conversations._id` 或 `facts._id` |
| `source_field_name` | `string` | 是 | `title`、`short_summary`、`content` 或 `raw_dialogue` |
| `source_field_value_text` | `string` | 是 | 参与编码的纯文本（消息分片为 `"{role}: {content}"`） |
| `value` | `string \| object` | 是 | 普通字段为 `string`；`raw_dialogue` 分片含 `message_id`、`role`、`message_index`、`chunk_index`、`chunk_count`、`content` |
| `created_at` / `updated_at` | `string` | 是 | 继承自所属主记录 |

索引：`("source_memory_id", 1), ("source_field_name", 1)` 与 `("updated_at", -1), ("created_at", -1), ("_id", -1)`。

### 5. `_system_state`（系统控制与恢复元数据）

| 文档 `_id` | 核心字段 | 说明 |
| --- | --- | --- |
| `schema` | `version: int` | 存储结构版本号（当前为 `1`） |
| `store_revision` | `value: int`, `last_operation_id: string` | 每次受管业务写事务提交时原子递增，与向量检查点对齐 |
| `wal_identity` | `uuid: string` | 32 位数据库身份标识，防止跨库误用 WAL 或索引文件 |
| `index_integrity` | `status`, `wal_format`, `revision`, `committed_revision`, `token`, `operation`, `field_policy`, `last_operation_id`, `last_aborted_operation_id`, `files_sha256` | 最近一次已验证的时间线与三份向量文件 SHA-256 及提交栅栏状态 |
| `migration` | `status`, `run_dir`, `verified_entries` | 由 SQLite 迁入 MongoDB 的批次目录与核验条数 |

### SQLite 回退表结构与各功能读取范围

当 `storage.backend` 为 `sqlite` 时，`src/memory_store.py` 维护 3 张物理表（`conversations`、`facts`、`retrieval_chunks`）与 2 个只读视图（`public_memory_view`、`all_memory_view`），`PRAGMA user_version = 6`（支持从 `v5` 自动补列 `facts.links_json`）。其中 `conversations` 不含 `links_json`，`facts` 含 `content` 与 `links_json`。

| 功能 | 实际读取范围 |
| --- | --- |
| 默认 `search` | 命中切片及主记录轻量字段；仅命中 `fact` 且存在非空 `links` 时才额外查询 `linked_facts` 父记录 |
| Markdown 时间线 | 标题、摘要、时间、标签等汇总字段，不加载消息 |
| 默认详情 | 主记录；`conversation` 仅查锚点 `seq` 及选中范围消息，`fact` 始终返回完整 `content` 与 `links` |
| `full_dialogue=true` | 读取该会话全部 `chat_messages` 并组装完整 `raw_dialogue` |
| 写入 / 更新 | 事务内同步对应公开集合、`chat_messages`（仅会话）与 `retrieval_chunks` |

接口映射差异：MongoDB `_id` 统一映射为 `id`；内部字段 `retrieval_fields` 不对外返回；`conversation` 默认详情返回带 `context` 与 `omission` 占位项的只读视图，禁止直接回写。

---

## 三、受管理写入边界、WAL 与崩溃恢复

所有数据修改统一经过主程序业务入口或维护命令；外部自由查询仅使用只读账号。

```mermaid
flowchart TD
    A["Agent MCP / 网页客户端 / 维护命令"] --> E["主程序业务入口 (应用写锁)"]
    E --> J["写 WAL (<operation_id>.json) 刷盘并登记 pending"]
    J --> T["MongoDB 事务：主记录 / 消息 / 切片 / store_revision+1"]
    T --> V["生成临时时间线与三份向量文件并计算 SHA-256"]
    V --> H["原子替换正式文件，校验映射/维度/哈希，标记 ready 并清理 WAL"]
    R["外部归档 Agent"] --> RO["MongoDB reader 只读账号"]
    RO --> D["读取数据库 (写操作拒绝)"]
```

### 访问限制与账号隔离

| 访问方式 | 正式配置下的结果 |
| --- | --- |
| 未登录直接读写 MongoDB | 受认证和授权拒绝（单节点副本集启用 `keyFile`） |
| 只读账号执行写/删 | MongoDB 拒绝（错误码 13） |
| 外部脚本导入核心写函数 | `security.managed_writes_only` 运行时检查拒绝 |
| MCP / HTTP 业务写操作 | 主程序串行协调数据库事务、切片与向量文件 |
| 向量文件被外部篡改或版本不一致 | 完整性核验失败，搜索及后续业务写入拒绝继续 |

管理账号、程序写账号与外部只读账号分离；管理和写账号凭据使用 Windows DPAPI 加密保存在配置指定的本机私有文件中，不写入 YAML、命令行或仓库。

### 应用级 WAL 恢复机制

MongoDB 事务无法覆盖外部 FAISS、NumPy 与 JSON 文件。因此每次修改在跨进程写锁内执行：写入 `<operation_id>.json` 到 `paths.wal_dir` 并刷盘 -> 在 MongoDB `_system_state.index_integrity` 登记 `pending` -> 事务提交主记录、消息、切片及 `store_revision + 1`（`w="majority"`, `j=true`）-> 将四份派生文件写入临时文件并刷盘 -> 记录目标 SHA-256 到 WAL 后原子替换正式文件 -> 核验通过后标记 `ready` 并清理 WAL。

启动恢复时：若事务未提交则核验旧文件并中止操作；若事务已提交则继续发布目标临时文件，或从已提交的数据库记录与切片重新生成派生文件。恢复期间允许读取详情核实，校验通过后开放检索和写入。

### 文件级操作系统隔离边界

目前主程序与 Agent 运行在同一 Windows 账号下。Python 运行时检查、DPAPI 与文件哈希可限制普通误操作并检测篡改，但无法从操作系统层面阻止同一账号的任意进程故意解密凭据或直接修改数据目录。要实现严格文件级隔离，需要将主程序与 MongoDB 部署到独立 Windows 服务账号并收紧数据目录写权限（当前无管理员权限，尚未安装此层）。

### 离线维护与恢复命令

执行以下命令前先停止主程序：

```powershell
python src/application.py verify --config config/settings.yaml
python src/application.py migrate --config config/settings.yaml --source <旧SQLite>
python src/application.py migrate --config config/settings.yaml --resume-pending
python src/application.py migrate --config config/settings.yaml --export-sqlite <独立目录\memory.db>
python src/application.py repair-index --config config/settings.yaml
python src/application.py refresh-timeline --config config/settings.yaml
python src/application.py rebuild-fields --config config/settings.yaml
```

`repair-index` 从数据库重新生成向量、映射与时间线；`refresh-timeline` 仅刷新时间线；`rebuild-fields` 在切片规则变更时重建数据库切片并重新派生向量。集成测试已覆盖合法工具写入、匿名与只读拒绝、脚本直写拒绝、篡改检测、断电恢复及维护命令修复。

---

## 四、外部归档 Agent 原生只读查询

归档 Agent 只需读取 [settings.yaml](../config/settings.yaml) 中的连接参数，经 `app_security.mongo_client_options(full_config, "reader")` 取得只读凭据后即可自由编写 `find` 或聚合查询：

```python
import sys
import yaml
from pymongo import MongoClient

sys.path.insert(0, "src")
from app_runtime import load_config
from app_security import mongo_client_options

config = yaml.safe_load(open("config/settings.yaml", encoding="utf-8"))
settings = config["storage"]["mongodb"]
full_config = load_config()
db = MongoClient(settings["uri"], **mongo_client_options(full_config, "reader"))[settings["database"]]

cards = list(
    db.conversations.find(
        {"session_id": source_session_id},
        {"title": 1, "created_at": 1, "updated_at": 1, "tags": 1, "source_paths": 1},
    )
)
messages = list(db.chat_messages.find({"conversation_id": selected_record_id}).sort("seq", 1))
```

`session_id` 只是查重线索之一，历史记录还可能将来源信息保存在 `tags`、`source_paths` 或 `dialogue_header.metadata` 中。所有数据修改必须仍通过官方 HTTP API 或 MCP 工具执行，严禁原生写库。
