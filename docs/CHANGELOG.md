# 变更日志

按时间倒序记录 `long-term-memory-system` 的主要架构与契约里程碑。现行架构与接口说明以 [architecture.md](architecture.md) 与 [api.md](api.md) 为准。

---

## 2026-12-24：拆分 `facts`、淘汰 `eventMemId-`、`chunks_only_v2` 收口与 A-Mem `fact.links`

### 第一轮：拆出独立 `facts` 集合与集合语义化重命名
- 新增公开记忆类型 `fact`（前缀 `factMemId-*`，正文 `content`），将 14 条历史迁移事实（结合 `2026-12-11` 备份还原原始 ID 与内容）与 1 条教工号记录共 15 条迁入 `facts`。
- 移除冗余 `memory_registry` 目录集合（MongoDB 与 SQLite 同步移除），公开记录按 ID 前缀直查对应集合，混合分页使用 `$unionWith`。
- 物理集合重命名：`field_records` -> `retrieval_chunks`（内部 `memory_kind` 保留 `"field_record"`，编号保留 `fmem-*`），`_schema` -> `_system_state`。
- 新增 `save_fact` 业务函数、`POST /api/v1/facts` 与同名 MCP 工具（工具总数收口为 6 个）；NiceGUI 前端新增「事实」视图与 Markdown 编辑。
- 向量统计（`store_revision = 1159`）：总条目 36,188，复用 36,113 条，仅增量编码 75 条。备份目录：`long-term-memory-system-data-backups/2026-12-24-facts-split-and-rename-backup`。

### 第二轮：全面淘汰 `eventMemId-` 遗留前缀
- 移除 `DETAIL_MEMORY_KIND_BY_ID_PREFIX` 中的 `("eventMemId-", "conversation")`，仅保留 `convMemId-` 与 `factMemId-`。
- 经 30 个分批 MongoDB 事务将 738 条 `eventMemId-<hex>` 会话改名为 `convMemId-<hex>`，同步重算 25,285 条 `chat_messages` 与 33,239 条 `retrieval_chunks` 主键；保留历史审计字段原值。
- 按精确白名单原子更新 `chat-archive-agent/reviews/` 中的 1,618 个工单 JSON 文件（4,227 处替换）。
- 向量统计（`store_revision = 1189`）：36,188 条向量 **100% 复用（新编码 0 条）**。备份目录：`long-term-memory-system-data-backups/2026-12-24-eventid-to-convid-backup`。

### 第三轮：移除非语义字段向量化，实现 FAISS 与 `retrieval_chunks` 严格 1:1
- 从向量化范围移除 `tags` 与 `reference_doc_path`，清理 `config/settings.yaml` 中残留的历史废弃字段；`retrieval_field_signature` 更新为 `title|short_summary`，`field_record_derivation_signature` 升级为 `chunks_only_v2|conv=title,short_summary,raw_dialogue|fact=title,short_summary,content|roles=user,assistant|chunk_max=1024|chunk_overlap=128`。
- 移除主记录拼接复合向量，更新 `tags`、`source_paths`、`reference_doc_path` 时跳过编码（0 次推理）；`config_service.py` 将 `retrieval.field_candidates` 纳入 `RESEGMENT`。
- 单事务删除 816 条非语义切片（`store_revision = 1190`），向量总数缩减为 34,556，**100% 复用（新编码 0 条）**。备份目录：`long-term-memory-system-data-backups/2026-12-24-semantic-chunks-only-backup`。

### 第四轮：`search` 类型过滤（`kind`）与 A-Mem `fact.links` 语义链接
- `search_records`、`search`、`POST /api/v1/search` 与 MCP `search` 工具新增可选参数 `kind: Literal["conversation", "fact"] | None = None`（省略默认全库混合检索），不改变索引签名与向量文件。
- `facts` 新增可选 `links: list[str]`（SQLite 升级至 `PRAGMA user_version = 6`，支持从 `v5` 自动补列 `links_json`；MongoDB 缺省读作 `[]`）；拒绝 `fmem-*`、自动去重与剔除自环；不参与向量化，仅更新 `links` 时 0 次推理。
- `search` 命中 `fact` 时返回 `results[].links` 与顶层 `linked_facts` 轻量一跳关联事实列表（上限 `MAX_LINKED_FACTS = 10`；无非空 `links` 时不增加数据库查询）；前端新增搜索类型筛选、详情 `links` 跳转与按行编辑。
- 同步更新 `mcp/tools.json`、测试套件与文档；新建全局人工终审维护技能 `fact-memory-maintainer`。
- 验收：`ruff check .` 与 `mypy src frontend mcp`（31 个文件）零错误通过；隔离回归 121 项及修正后 `test_mongodb.py` 9 项通过；`src/application.py verify` 返回 `records: 816, index_integrity: ready`；三份向量文件大小与修改时间前后完全一致。

---

## 2026-11-12：网页前端与标准 HTTP API

- 后端改由 FastAPI 提供 `/api/v1` JSON 接口（文档在 `/docs`），新增独立 NiceGUI 网页进程（默认 `:18762`），原 stdio MCP 程序改为基于 `frontend/client.py` 的 REST 适配器。
- 前后端分离管理 Python 依赖；支持 `MEMORY_API_URL` 连接远程 HTTP/HTTPS 服务地址与部署前缀。
- 新增完整公开记录规范 JSON SHA-256 指纹（`record_hash`）实现乐观并发编辑，支持消息编辑、全文分段、删除确认与冲突草稿保留。
- Windows 自动启动改为独立于 MCP 宿主 Job Object 的桌面进程生命周期。
- 验收：隔离临时 MongoDB 完整回归 94 项通过、HTTP 专项 8 项通过、Edge Playwright 多宽度检查通过；正式后端当时公开记忆数为 1,423，向量文件哈希保持不变。

---

## 2026-11-03：整理 MCP 客户端入口与调用边界

- 将 stdio 转接入口从根目录移至 `mcp/server.py`，按自身位置加载共享生命周期模块，支持从任意工作目录启动，不自行加载数据库、FAISS 或模型。
- 同步本机 Codex、Gemini 与 Antigravity 的 MCP 注册路径，明确客户端与主程序的进程调用边界（完整说明现已合并至 [architecture.md](architecture.md)）。
- 验收：application 集成测试 2 项通过；正式环境只读检查通过，生产数据写入为 0，三份向量文件 SHA-256 未变。

---

## 2026-11-02：正式存储迁移至 MongoDB 与写入边界加固

- 将活动主库从 SQLite `memory.db` 迁至本机 MongoDB `memory_rag` 单节点副本集（当时公开记忆 1,396 条、原始消息 22,104 条、内部检索切片 31,298 条，逐条核验 32,694 条逻辑记录，迁移期间重新向量化 0 次）。具体连接与路径见 [settings.yaml](../config/settings.yaml)。
- 清理旧 SQLite、副本与备份共 21 项至正式目录外的 `archives/memory-rag-mcp/2026-11-02/173254-cutover`；迁移验证报告见同日 `173254-migration`。
- 启用 MongoDB 三账号认证（管理、写、只读）、`keyFile` 与 Windows DPAPI 凭据保护，启用 `security.managed_writes_only` 与应用级 WAL 检查点机制。明确同一 Windows 账号下尚未配置操作系统文件级隔离。
- 验收：隔离测试入口通过 86 项测试；LoCoMo 派生 792 题检索排序、分数与原文同 SQLite 基线逐题一致。

---

## 2026-10-29：数据访问分层与聊天读取优化

- 从 `server_utils.py` 拆分出 `memory_domain.py`（纯业务规则）、`memory_store.py`（存储与事务）和 `memory_access.py`（读取协调），默认搜索、时间线与索引 ID 扫描不再读取或解码 `raw_dialogue`。
- `search` 增加可选 `message_top_k` 与带评分的 `matched_messages` / `matched_message_ids`；详情展开有效锚点窗口并取消固定 40 条上限，无锚点返回带 `context.mode=tail_preview` 标记的末尾预览；默认上下文视图禁止直接回写。
- 验收：76 项核心测试及 6 项读取兼容差分测试通过；SQLite 列级 authorizer 验证轻读路径禁止访问聊天原文列；不改变向量签名与表结构版本。
