# Agent 的 MCP 适配入口

适配器在 MCP 握手时报告服务名 `long-term-memory-system`。客户端注册名由各客户端的配置决定。启动 `python -u <项目目录>/mcp/server.py`，工作目录不限。此入口向 Agent 提供五个 stdio MCP 工具，将调用转换为主程序要求的 HTTP JSON 请求。

默认本机模式通过 `app_runtime.ensure_application()` 读取配置、检查 `/health` 并按需启动主程序。启动器优先使用项目 `.venv`，也可通过 `MEMORY_BACKEND_PYTHON` 指定后端解释器。`MEMORY_RAG_CONFIG` 指定完整配置文件。

配置 `MEMORY_API_URL` 后，适配器直接请求该地址，支持 HTTP、HTTPS、域名及部署路径前缀。业务路由见 [HTTP API](../api/http-api.md)。工具名称、输入描述和 JSON Schema 保存于 `mcp/tools.json`，自动检查与业务输入契约的一致性。

适配器使用 `frontend/client.py` 中的纯 HTTP 客户端。Agent 断开后主程序继续运行，响应中断的写请求由调用者核实实际结果。网页与适配器各自持有客户端连接。

本目录作为可执行适配程序目录，保留 `mcp` SDK 的导入解析方式。历史基线版本在 benchmark 中独立维护。
