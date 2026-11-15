# MongoDB 消息存储版本

本目录保存 MongoDB 消息存储版本的基准评测适配器与验证说明；评测目标直接指向主工程根目录（`config.json` 中 `project_dir` 为 `..`），不再重复复制一份工程源码副本。评测的公共评分代码仍在 `benchmark/benchlib/`。本轮已经通过测试、迁移核验与评测，并已更新到主项目。

本次实测见 [VALIDATION.md](VALIDATION.md)。正式主项目使用认证的 MongoDB 与受管理写入；本目录默认配置和 worker 保留为隔离评测环境。实际主库位置以主项目的 `config/settings.yaml` 为准。继续历史任务时检查 `runs/*/WORK_STATUS.json` 的所有日期，按状态选择未完成项。

## 运行结构

```mermaid
flowchart LR
    A[Codex / Antigravity] --> B[stdio MCP 接口 server.py]
    B --> C[独立记忆程序 application.py]
    P[PowerShell 窗口 run.ps1] --> C
    F[config/settings.yaml] --> C
    C --> D[本机 MongoDB]
    C --> V[BGE-M3 / FAISS 文件]
```

主程序负责启动本机 MongoDB、加载模型、读取和写入记忆。Agent 首次连接时自动确保主程序已启动；后续客户端连接同一个主程序。关闭 Agent 或其 MCP 连接不会停止主程序。手动启动时 PowerShell 窗口显示运行状态并保持打开；停止命令或 Ctrl+C 关闭主程序，本机 MongoDB 继续运行。后续 GUI 可以调用同一套业务函数。

目前提供 SQLite 和 MongoDB 两种存储实现，不提供 MySQL、GUI 或 Docker 启动。MongoDB 可执行文件需预先安装并填入配置；产品启动过程不下载软件。本机自动启动使用单节点副本集，以支持主记录、消息和检索切片的一致事务。

## 数据实际保存形式

| 集合 | 每份文档是什么 |
| --- | --- |
| `memory_registry` | 一条公开记忆的编号、类型、创建和更新时间 |
| `chat_events` | 一个会话记录的标题、摘要、来源、标签、消息数及原始正文元数据 |
| `chat_messages` | 一条原始消息：所属 `chat_event_id`、从 0 开始的 `seq`、原有 `message_id`、角色、正文、可选时间戳和元数据 |
| `project_registry` | 项目目录条目 |
| `project_records` | 项目下的一条问题或经验记录 |
| `facts` | 一条事实记忆 |
| `field_records` | 原有检索字段或消息切片，编号和内容保持兼容 |
| `_schema` | 存储版本、迁移完成状态 |

例如查询某会话的第 20–30 条消息：按 `chat_event_id` 和 `seq` 范围定位，利用两者的联合索引读取 11 份消息文档。指定消息编号则按 `chat_event_id + message_id` 的联合索引定位，再按序号读取邻近消息。默认详情不取出整段聊天；完整读取仍能还原原来的 `raw_dialogue` 对象。

不按 QA 分组，不增加 `turn_id`。时间戳只保留来源时间；消息顺序由 `seq` 决定。`chat_event_id` 标识库内记录，`session_id` 保留来源会话编号。历史上相同 `session_id` 的多条记录继续各自存在，不设唯一约束，也不自动合并。MongoDB 的单文档大小上限仍适用于单条消息；过大的单条消息会使整个写入事务失败，不静默截断。

## 启动与配置

在主工程根目录运行：

```powershell
.\run.ps1 start -Python 'C:\path\to\python.exe'
.\run.ps1 status -Python 'C:\path\to\python.exe'
.\run.ps1 stop -Python 'C:\path\to\python.exe'
```

主工程配置集中在根目录 `config/settings.yaml`：`storage.mongodb` 选择连接地址、库名和本机服务文件位置，`application` 选择主程序端口、窗口和模型预加载，`paths` 指定向量与时间线文件。评测运行时 `worker.py` 会将配置复制并隔离到本次实验运行目录中，使用独立端口 27027 与 `memory_rag_bench_*` 测试库，不读取或修改生产主库。

Agent 的 MCP 配置通过 Python 运行 `mcp/server.py` 适配层连接主程序。改配置后先停止旧主程序，再重新启动；相同端口上的配置指纹不一致时会明确报错。

## 迁移、暂停与恢复

```powershell
python application.py migrate --config <配置文件> --source <旧memory.db>
python application.py migrate --config <配置文件> --list-pending
python application.py migrate --config <配置文件> --resume-pending
python application.py migrate --config <配置文件> --resume <原批次目录>
python application.py migrate --config <配置文件> --export-sqlite <新目录\memory.db>
```

迁移文件位于配置 `migration.artifacts_dir` 下的北京时间 `YYYY-MM-DD/批次/`。每批保存 SQLite 一致快照、向量副本与哈希、进度 `state.json`、转换后的 JSONL 和逐条核验报告。断点在事务提交后更新；重复执行一批使用原编号覆盖，避免产生重复消息。恢复必须使用原批次冻结的快照，扫描所有日期的未完成批次；多个批次有歧义时要求指定目录。未完成迁移的目标库拒绝提供正常服务。

核验包含全部类型的数量、原始正文和元数据、检索文本、索引 ID 顺序、模型及派生签名。迁移不调用 embedding；已有向量不匹配时停止并报告。反向导出在应用写锁内生成 SQLite 与现有向量文件副本，逐条比较并输出 `sqlite_export.json`；切回 SQLite 时需要停止主程序、修改整份配置后重启。

## 测试与评测

在主工程根目录运行 `python tests/run.py`。原有回归测试显式使用临时 SQLite；`test_mongodb.py`、`test_application.py`、`test_migration.py` 使用配置中的真实本机 MongoDB，并建立、清理各自的临时数据库。应用集成测试覆盖八个 MCP 工具、多客户端共享及客户端断开后主程序存活。

在 `benchmark/` 运行 `python run_benchmark.py run --versions mongodb_messages_v1`，或用 `--config` 指定公共评测参数。每个场景使用独立的 `memory_rag_bench_*` 数据库和向量文件。可在私有运行配置的 `adapter_options.reuse_run` 指定已完成的 SQLite 基线目录；worker 会核对全部检索文本、模型和切片签名后复用向量。查询仍用同一模型生成查询向量。默认版本配置不依赖某次私人运行。

本版本比较的是原有 SQLite 会话正文与 MongoDB 单条消息存储两套实现；结果不能单独证明数据库引擎优劣。质量、原文一致性、局部读取和启动/运行开销应分别判断。

正式环境的修改入口、MongoDB 只读账号、写入完成标记与文件哈希核验，以及独立服务账号尚未配置的边界，见主项目 `docs/write-boundary.md`。正式迁移、核验、恢复与导出统一使用 `application.py` 维护命令。
