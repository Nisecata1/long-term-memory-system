# long-term-memory-system

这是一个独立运行的长期记忆系统，使用 MongoDB 保存会话与长期事实记忆，通过标准 HTTP JSON API 提供业务能力。NiceGUI 网页客户端和 Agent 的 MCP 适配器共享同一个主程序。手动启动后保持 PowerShell 窗口运行，Agent 首次连接也可自动启动本机程序。

```mermaid
flowchart LR
    A[Codex / Antigravity] --> M[stdio MCP 适配器 mcp/server.py]
    M -->|HTTP JSON| P[独立程序 application.py / FastAPI]
    B[浏览器] --> G[独立 NiceGUI 网页进程 frontend]
    G -->|HTTP JSON| P
    W[PowerShell 窗口 run.ps1] --> P
    C[统一配置 settings.yaml] --> P
    P --> D[本机 MongoDB：会话、消息、事实]
    P --> F[本地模型及 FAISS 向量文件]
```

网页默认地址为 `http://127.0.0.1:18762`，业务后端默认地址为 `http://127.0.0.1:18761`。关闭网页或某个 Agent 的连接后，主程序继续运行。网页安装、操作和验收见 [docs/frontend.md](docs/frontend.md)，接口与检索契约见 [docs/api.md](docs/api.md)，系统架构与字段字典见 [docs/architecture.md](docs/architecture.md)，变更记录见 [docs/CHANGELOG.md](docs/CHANGELOG.md)。

## 目录结构（代码与文档分离）

| 目录 / 文件 | 说明 |
| --- | --- |
| `src/` | 后端全部 Python 模块（入口 `src/application.py`、HTTP 层 `src/api_http.py`、业务层 `src/memory_service.py`、存储层 `src/mongo_store.py` / `src/memory_store.py` 等） |
| `frontend/` | 独立 NiceGUI 网页客户端与共享 HTTP 客户端 `frontend/client.py` |
| `mcp/` | stdio MCP 适配器 `mcp/server.py` 与工具契约 `mcp/tools.json` |
| `tests/` | 隔离环境测试套件（入口 `tests/run.py`） |
| `config/` | 运行配置 `config/settings.yaml` |
| `docs/` | 四份精简核心文档：[architecture.md](docs/architecture.md)、[api.md](docs/api.md)、[frontend.md](docs/frontend.md)、[CHANGELOG.md](docs/CHANGELOG.md) |
| `benchmark/` | 独立维护的历史评测基线与 benchmark 框架 |
| `run.ps1` | 后端启动、状态查询与停止脚本（调用 `src/application.py`） |

## 启动

运行环境为 Windows x64、Python 3.10（支持 CUDA 或 CPU）；按 `requirements.txt` 安装依赖，准备本地 embedding 模型和 MongoDB `mongod.exe`。项目负责启动和连接配置好的本机数据库，不在启动过程中下载软件。

```powershell
python -m pip install -r requirements.txt
.\run.ps1 start -Python 'C:\path\to\python.exe'
.\run.ps1 status -Python 'C:\path\to\python.exe'
.\run.ps1 stop -Python 'C:\path\to\python.exe'
```

推荐分别建立后端 `.venv` 和网页 `frontend/.venv`，安装各自的依赖。已安装根目录 `.venv` 时，`run.ps1` 默认使用该环境。可直接双击 `frontend\run.bat` 启动网页端并自动打开浏览器，或在另一个终端运行 `frontend/run.ps1`（完整命令见网页说明）。

`start` 在当前窗口运行；窗口显示程序地址和日志。Ctrl+C 或 `stop` 停止主程序，MongoDB 服务保留。自动启动默认打开一个 PowerShell 窗口。Windows MCP 客户端断开后主程序继续运行的行为已有真实客户端集成测试。

Agent 通过项目中的 `mcp/server.py` 连接长期记忆系统。客户端注册名使用 `long-term-memory-system`（如果从旧注册名 `memory-rag-mcp` 迁移，重新加载配置后需要在客户端重新确认工具权限）。

```toml
[mcp_servers.long-term-memory-system]
command = "C:\\path\\to\\long-term-memory-system\\.venv\\Scripts\\python.exe"
args = ["-u", "C:\\path\\to\\long-term-memory-system\\mcp\\server.py"]
```

`mcp/server.py` 可从任意工作目录启动，复用 `frontend/client.py` 的纯 HTTP 客户端将六个工具映射到 `/api/v1` 下的 JSON 路由，不自行加载数据库和模型；工具契约保存在 `mcp/tools.json` 并由测试自动核对与业务输入的一致性。`/docs` 提供交互式文档，`/openapi.json` 提供机器可读契约，`/health` 及 `/shutdown` 供生命周期命令使用。`src/application.py` 负责应用启动，`src/api_http.py` 负责 HTTP 接口，`src/memory_service.py` 提供普通业务函数，`src/mongo_store.py` 与 `src/memory_store.py` 实现存储。详细架构边界、集合字段字典与写入安全说明见 [docs/architecture.md](docs/architecture.md)。

前端和 MCP 可通过 `MEMORY_API_URL` 指定 HTTP 或 HTTPS 服务地址及部署前缀。显式配置地址时直接连接该服务；MCP 的默认本机模式会通过 `src/app_runtime.py` 检查或尝试启动主程序（优先使用项目 `.venv`，也可通过 `MEMORY_BACKEND_PYTHON` 指定后端解释器）。

## 配置与文件

所有参数在 `config/settings.yaml`。相对路径以项目目录为基准；`MEMORY_RAG_CONFIG` 可以指定另一份完整配置文件。修改配置后需要停止、重新启动主程序；同一端口出现不同配置时会报错。

| 配置 | 用途 |
| --- | --- |
| `storage.backend` | `mongodb` 或保留的 `sqlite` 实现 |
| `storage.mongodb.uri` / `database` | MongoDB 连接与库名 |
| `storage.mongodb.local` | 本机自动启动、可执行文件、数据目录、日志、单节点副本集名 |
| `application` | 主程序端口、运行目录、可见窗口、模型预加载 |
| `paths` | 时间线 Markdown、embedding 缓存、FAISS 索引及 ID 映射 |
| `embedding` | 本地模型路径、设备 |
| `search` / `retrieval` / `results` | 现有评分、切片与消息窗口参数 |
| `migration.artifacts_dir` | 按北京时间日期保存迁移快照、进度及核验报告 |
| `security` | 受管理写入、MongoDB 账号权限、本机加密凭据文件 |

正式配置从仓库同级的 `long-term-memory-system-data` 读取向量文件和时间线，历史备份保存在同级的 `long-term-memory-system-data-backups`。从旧目录名升级时，先停止后端，将原有的 `memory-rag-mcp-data` 和 `memory-rag-mcp-backups` 分别改为上述名称，然后再启动后端。

本机 MongoDB 自动启动为单节点副本集，以便在一次事务中保存会话头、各条消息和检索切片。程序同时保留外部向量文件的写锁及重建恢复机制。数据库事务不覆盖 FAISS 文件。

生产运行数据放在配置的本机目录；数据库运行文件不跟随 OneDrive 同步。迁移证据和导出按日期保存到工作区。原始会话来源路径仍照常指向用户的本地文件。

## 数据形式

正式 MongoDB 数据库（默认库名 `memory_rag`）包含 5 个物理集合（原先冗余的 `memory_registry` 目录集合与历史 `eventMemId-*` 前缀均已移除）：

- `conversations`：主键前缀为 `convMemId-*`，保存会话标题、摘要、来源、标签、正文元数据和消息数。
- `chat_messages`：保存单条原始消息，包括所属 `conversation_id`、顺序 `seq`、原 `message_id`、角色、正文和可选时间戳/元数据；两者按会话编号关联，不按 QA 分组。
- `facts`：主键前缀为 `factMemId-*`，保存独立提取、需要动态高频维护的长期事实记忆，正文存储在 `content` 字段，支持 `links` 语义链接列表（不参与向量化）。
- `retrieval_chunks`：保存由服务端自动派生的内部检索切片（内部 `memory_kind` 保留 `"field_record"`，编号保留 `fmem-*`）。
- `_system_state`：保存存储模式版本、单调数据版本、实例 UUID、索引检查点与迁移状态。

读取指定消息使用 `conversation_id + message_id` 的联合索引，读取前后消息使用 `conversation_id + seq` 的联合索引。完整会话可按 `seq` 排序还原原来的 `raw_dialogue`。来源 `session_id` 不是库内记录主键，历史同源多记录保留、不自动合并。公开记录查询按 ID 前缀直查对应集合，混合分页使用 MongoDB `$unionWith` 聚合。完整字段字典见 [docs/architecture.md](docs/architecture.md)。MongoDB 单文档大小限制仍适用于单条消息；超过限制会拒绝整个事务，保留原记录。

## MCP 工具

| 工具 | 用途 |
| --- | --- |
| `save_conversation` | 保存完整结构化会话与原始消息 |
| `save_fact` | 保存独立提取、需动态维护的长期事实记忆 |
| `update` | 按编号更新允许的字段 |
| `search` | 向量召回并返回候选卡片、消息定位信息；支持可选 `kind` 过滤与 `fact` 一跳 `linked_facts` 关联召回 |
| `get_details_by_ids` | 读取详情、消息上下文或完整会话（事实始终返回完整 `content`） |
| `delete_by_ids` | 删除记忆及相关检索切片 |

具体参数由 MCP 工具列表提供。搜索、详情与 HTTP 接口的完整契约见 [docs/api.md](docs/api.md)；存储布局、自由查询与写入边界见 [docs/architecture.md](docs/architecture.md)。

对于 `conversation`，`get_details_by_ids` 默认返回上下文窗口，只有 `full_dialogue=true` 才返回完整聊天。更新会话前必须获取完整正文，保留旧消息、编号、顺序及元数据；带省略标记的窗口不能直接回写。对于 `fact`，`get_details_by_ids` 始终返回完整 `content` 字段。

归档 Agent 使用只读账号，自行编写 MongoDB 查询并筛选候选，无需新增专用查询 MCP 工具。保存、更新、删除仍通过既有工具，以同步检索切片与向量文件。

## 迁移与恢复

```powershell
python src/application.py migrate --config config/settings.yaml --source <旧SQLite文件>
python src/application.py migrate --config config/settings.yaml --list-pending
python src/application.py migrate --config config/settings.yaml --resume-pending
python src/application.py migrate --config config/settings.yaml --resume <原批次目录>
python src/application.py migrate --config config/settings.yaml --export-sqlite <独立目录\memory.db>
```

新迁移要求空目标库。批次保存冻结的 SQLite 快照、原向量副本和哈希、转换 JSONL、进度及逐条核验结果，不重新生成原有向量。恢复使用原批次快照，查找所有日期，不只处理当天。未完成迁移的库不会启动正常服务。切换前停止旧版写入进程；旧 SQLite 和匹配向量作为独立备份保留。

反向导出在应用写锁内生成新 SQLite、现有向量副本与 `sqlite_export.json`。切回 SQLite 前停止主程序，使用新导出路径修改整份配置后重启，不能只改一个数据库地址而继续使用不匹配的向量。

## 验证与版本比较

`python tests/run.py` 使用独立临时配置和数据库，运行原有 SQLite 回归，以及真实 MongoDB、迁移和多客户端 MCP 集成测试。MongoDB 集成用配置中的本机服务并建立独立测试库；测试临时数据结束后清理。

`benchmark/versions/project_v1/implementation` 保留 SQLite 基线；`benchmark/versions/mongodb_messages_v1` 保留直接连接主工程的 MongoDB 评测适配器与验证说明。每个版本有自己的 worker，复用公共评分协议。评测输出在 `benchmark/runs/<版本>/<批次>/`，私人迁移数据在日期目录中忽略提交。详细说明见 [MongoDB 版本说明](benchmark/versions/mongodb_messages_v1/README.md)。

## 写入边界与恢复

`security.managed_writes_only` 与 `security.mongodb_auth` 在正式配置中同时启用。MongoDB 使用三个分离账号：运行程序的写账号、外部查询的只读账号、启动维护使用的管理账号。未登录和只读账号的数据库写操作由 MongoDB 拒绝。写账号凭据不放在配置或命令行，使用 Windows DPAPI 加密保存在本机私有目录。该目录不放进 OneDrive 或代码仓库。

MCP 和网页都通过 HTTP 调用主程序业务入口，保存、更新和删除统一协调主记录、消息、切片和向量。普通外部脚本导入核心模块写入会被运行时检查拒绝；迁移、检查和修复使用 `src/application.py` 的维护命令。

MongoDB 后端在修改业务数据前，将应用级预写日志写入配置项 `paths.wal_dir` 指定的目录。正式配置使用项目根目录的 `wal`。MongoDB 在业务事务内登记操作编号和数据版本。后端在同一次检查点中核验 NumPy 向量文件、FAISS 索引、行号映射和时间线。程序中断或电脑断电后，正常启动即可触发恢复。后端保留已提交的数据，重新发布或生成未完成的文件。恢复期间可以查看记录详情和 `/api/v1/status`，通过校验后恢复搜索和写入。程序会自行清理已完成操作的 WAL。

需要手动检查、修复或重新生成检索切片时，先停止主程序，再执行对应命令。

```powershell
python src/application.py verify --config config/settings.yaml
python src/application.py repair-index --config config/settings.yaml
python src/application.py refresh-timeline --config config/settings.yaml
python src/application.py rebuild-fields --config config/settings.yaml
```

`verify` 核对已登记的检查点。`repair-index` 读取数据库中现有的记录和切片，重新生成向量、行号映射及时间线。`refresh-timeline` 单独更新时间线。切片规则改变时使用 `rebuild-fields`，该命令在独立的 MongoDB 事务中重新生成切片并递增数据版本，然后重新生成派生文件。

**文件权限边界：**目前主程序与 Agent 使用同一 Windows 账号。运行时检查、DPAPI 和文件哈希能限制普通调用并发现外部改动，不能阻止同账号程序故意绕过代码、解密凭据或任意写文件。要从操作系统层面限制向量文件的直接修改，需要让主程序和 MongoDB 使用独立服务账号，目录仅向该账号授予写权限，Agent/GUI 通过接口访问。这需要管理员安装服务，当前运行进程没有管理员权限，尚未配置此层隔离。详见 [docs/architecture.md](docs/architecture.md)。
