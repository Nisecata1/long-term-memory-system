# 存储、消息读取与 Agent 自由查询

长期记忆主程序是 `src/application.py`；`mcp/server.py` 是供 Agent 连接它的 stdio MCP 适配器。未来独立 GUI 也应连接主程序端口，而非导入业务函数运行另一套后端。`src/memory_service.py` 的业务函数通过 `server_utils.get_memory_store()` 获取配置选择的存储。数据库语句集中在存储实现里，归档 Agent 的临时只读探索可以直接使用原生查询，不必为每种查法添加业务函数或 MCP 工具。

## 模块与职责

| 文件 | 职责 |
| --- | --- |
| `src/app_runtime.py` | 本机 MongoDB 启动、主程序单实例启动、状态和进程生命周期 |
| `src/application.py` | PowerShell 常驻主程序、HTTP MCP 接口、模型初始化和请求协调 |
| `mcp/server.py` | stdio MCP 与主程序 HTTP MCP 的连接，不自行加载数据库和模型 |
| `src/memory_service.py` | 五个公开工具及其业务函数 |
| `src/memory_domain.py` | 消息规范化、编号、代表消息和上下文等纯规则 |
| `src/memory_access.py` | 搜索和详情的读取协调，接受普通业务字典 |
| `src/mongo_store.py` | MongoDB 文档、索引、消息范围查询及事务 |
| `src/memory_store.py` | SQLite 表结构、SQL、迁移及事务；用于旧版本与回退 |
| `src/record_codec.py` | 两种存储共同使用的逻辑记录编解码 |
| `src/migration.py` | 不改变检索文本和向量的迁移、核验、续跑及 SQLite 导出 |

## MongoDB 如何保存消息

`conversations._id` 保留库内会话记录编号，保存标题、摘要、标签、来源、消息数及 `dialogue_header`。`dialogue_header` 是原始 `raw_dialogue` 除 `messages` 外的字段。每条原始消息保存在 `chat_messages`，有 `conversation_id`、`seq`、原 `message_id`、`role`、`content`，以及原有可选时间戳/元数据。消息文档 `_id` 由库内会话编号与原消息编号稳定计算。

`seq` 从 0 开始，只表示消息在该记录中的顺序。不按 QA 分组，不以时间戳替代消息顺序，不改原消息编号。消息表关联的是库内记录编号；历史多份记录可以有相同来源 `session_id`，不强行合并。

两个唯一联合索引分别是 `(conversation_id, message_id)` 与 `(conversation_id, seq)`。查询某消息先定位 `seq`，再读取前后范围；完整读取按 `seq` 排序并还原原始正文对象。

检索切片在 `field_records`，轻量目录在 `memory_registry`，系统状态在 `_schema`。MongoDB 原生保存标签数组、消息元数据和切片值，不把全部消息重新塞入一个大字符串。完整字段字典见 [database-schema.md](database-schema.md)。

## 各功能实际读取什么

| 功能 | 读取范围 |
| --- | --- |
| 默认 `search` | 命中检索切片和主记录的轻量字段，不加载全部消息 |
| Markdown 时间线 | 标题、摘要、时间和标签等汇总字段，不加载消息 |
| 默认详情 | 主记录、消息锚点序号及选中范围内的消息 |
| `full_dialogue=true` | 读取该记录全部消息，重组完整原文 |
| 保存或更新会话 | 在既有完整正文接口下重建该会话消息与有关检索切片 |

这里“时间线”指按更新时间排列的 `RAG记忆库时间线.md` 文本清单。默认详情中的省略项和 `context` 是读取视图，不能当完整正文回写。若明确配置搜索返回 `raw_dialogue`，兼容路径会按需要读取完整正文。

## 一致性与恢复

主记录、消息和检索切片在一个 MongoDB 事务中提交，本机服务使用单节点副本集。消息重排在事务内删除旧消息并按原编号重写，避免唯一序号冲突；失败回滚。单条文档超过 16 MiB 时整次写入失败，不截断正文。

应用通过跨进程写锁协调预写日志、数据库事务和外部文件更新。MongoDB 提交操作编号和数据版本后，应用发布同一版本的 Markdown 时间线和三份向量文件。重启时，应用依据 WAL 和数据库提交记录恢复文件。重复恢复只读取已提交的业务数据。

迁移在写锁内冻结 SQLite 与对应向量，分批提交、保存检查点，再核验全部逻辑记录、消息、检索文本和索引 ID。文件按北京时间日期隔离，恢复查找所有历史日期，使用原批次快照。未经核验完成的 MongoDB 库拒绝正常服务。反向导出也持有应用写锁，核验 SQLite 并复制匹配向量，生成报告。

## 归档 Agent 原生只读查询

先读取当前主项目 `config/settings.yaml`，使用其中的后端、地址和库名。MongoDB 示例：

```python
import sys
import yaml
from pymongo import MongoClient

sys.path.insert(0, "src")
from app_security import mongo_client_options
from app_runtime import load_config

config = yaml.safe_load(open('config/settings.yaml', encoding='utf-8'))
settings = config['storage']['mongodb']
full_config = load_config()
db = MongoClient(settings['uri'], **mongo_client_options(full_config, 'reader'))[settings['database']]
cards = list(db.conversations.find(
    {'session_id': source_session_id},
    {'title': 1, 'created_at': 1, 'updated_at': 1, 'tags': 1, 'source_paths': 1}
))
# Agent 根据多条证据选择候选，不按“最新一条”自动替代判断。
messages = list(db.chat_messages.find(
    {'conversation_id': selected_record_id}
).sort('seq', 1))
```

`session_id` 是一种查询线索，历史记录可能只在标签、来源路径或 `dialogue_header.metadata` 中留有来源信息。Agent 自行组合 `find` / 只读聚合与现有 `search` 核对候选。正式环境使用 MongoDB 只读账号，数据库层拒绝该账号写入。不得用原生写命令更改核心记忆，写入统一使用现有 MCP 工具，以同步检索切片与向量。

归档恢复沿用 `chat-archive-agent/reviews/YYYY-MM-DD/<session_id>/<review_id>/`。先检查所有日期的未完成项与最后成功来源位置；只挂起有疑问的会话，其余继续处理。更新前获取目标的最新完整正文，写结果不明时先核实，再决定重试。

## 受管理的正式写入

正式配置开启 `security.managed_writes_only` 与 `mongodb_auth`。内部存储工厂及向量写入帮助函数仅在主程序或其维护进程中使用。MongoDB 后端在完成 WAL 恢复和文件校验后开放检索及后续写入。数据库角色控制数据库权限，同一 Windows 账号下的进程通过运行时检查和文件哈希检测不一致。文件权限隔离需要独立的服务账号。详见 `write-boundary.md`。
