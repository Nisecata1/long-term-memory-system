# 文档索引

本仓库已将**代码**与**文档**分离存放：业务实现、客户端、测试与配置位于各自的顶层目录，所有架构说明、接口契约、使用指南、变更日志及可视化资源集中归口至 `docs/`。

## 仓库目录总览

| 目录 / 文件 | 类别 | 说明 |
| --- | --- | --- |
| `src/` | 代码 | 后端主程序、HTTP API、业务服务、存储适配、向量编码与 FAISS 索引协调（26 个模块） |
| `frontend/` | 代码 | 独立 NiceGUI 网页客户端、纯 HTTP 客户端（`client.py`）与启动脚本 |
| `mcp/` | 代码 | stdio MCP 适配器（`server.py`）与工具 JSON Schema（`tools.json`） |
| `tests/` | 代码 | 隔离环境回归测试与集成测试（`tests/run.py` 为统一入口） |
| `config/` | 配置 | 正式运行参数配置（`settings.yaml`） |
| `benchmark/` | 独立子项目 | 历史评测基线与检索 benchmark 框架（独立维护） |
| `docs/` | 文档 | 全部项目文档、设计说明、变更日志与可视化资源 |
| `run.ps1` | 入口脚本 | 调用 `src/application.py` 的 PowerShell 启动/状态/停止入口 |
| `README.md` | 入口文档 | 项目概览、快速启动与目录指引 |

## 文档分类索引

### 架构与存储（`docs/architecture/`）

- [client-boundary.md](architecture/client-boundary.md)：外部客户端（网页、MCP）与主程序的调用边界和启动顺序
- [storage-access.md](architecture/storage-access.md)：模块职责、MongoDB 消息存储布局与 Agent 只读查询说明
- [write-boundary.md](architecture/write-boundary.md)：受管理写边界、WAL 预写日志、文件完整性核验与恢复流程
- [database-schema.md](architecture/database-schema.md)：MongoDB 全部集合与 SQLite 回退表的完整字段字典

### 接口契约（`docs/api/`）

- [http-api.md](api/http-api.md)：`/api/v1` HTTP JSON 路由、错误码与配置读写示例
- [retrieval-api.md](api/retrieval-api.md)：`search` 与 `get_details_by_ids` 检索召回、消息锚点与上下文窗口契约
- [config-api-plan.md](api/config-api-plan.md)：后端配置变更接口设计与目录迁移语义

### 使用与评测指南（`docs/guides/`）

- [frontend.md](guides/frontend.md)：NiceGUI 网页客户端的安装、启动、操作与浏览器验收
- [mcp-adapter.md](guides/mcp-adapter.md)：Agent MCP stdio 适配器配置与工作方式
- [benchmark-v0.md](guides/benchmark-v0.md)：早期检索评估基础与第一轮 benchmark 方案

### 变更日志（`docs/changelog/`）

- [2026-11-12.md](changelog/2026-11-12.md)：网页前端与标准 HTTP API
- [2026-11-03.md](changelog/2026-11-03.md)：整理 MCP 客户端入口与调用边界
- [2026-11-02.md](changelog/2026-11-02.md)：正式存储迁移与写入边界
- [2026-10-29.md](changelog/2026-10-29.md)：数据访问分层与聊天读取优化

### 可视化与静态资源（`docs/assets/`）

- [架构快照mermaid-diagram.svg](assets/架构快照mermaid-diagram.svg)：系统架构快照图
- [readme-overview.png](assets/readme-overview.png)：项目概览图
- [memory-schema-and-debt-visualizer.html](assets/memory-schema-and-debt-visualizer.html)：记忆模式与技术债可视化页面
