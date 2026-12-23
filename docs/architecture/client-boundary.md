# 外部客户端与长期记忆主程序

浏览器连接独立 NiceGUI 网页进程。网页进程和 MCP stdio 适配器均以 HTTP JSON 请求主程序的 `/api/v1` 接口。数据库、模型及向量协调在主程序进程中执行。

```mermaid
flowchart TD
    Browser[浏览器] --> GUI[frontend 网页进程]
    Agent[Agent] --> MCP[mcp/server.py 适配器]
    GUI -->|HTTP JSON| API[src/api_http.py /api/v1]
    MCP -->|HTTP JSON| API
    API --> Main[src/application.py 主程序]
    Main --> Service[src/memory_service.py 业务函数]
    Service --> Store[MongoDB / 检索切片]
    Service --> Vector[模型 / FAISS / 缓存 / 编号映射]
```

## 请求与启动

1. 网页由 `python -m frontend` 独立启动，使用页面内的 HTTP 客户端完成查询和操作。连接失败时显示状态并允许重新连接。
2. MCP 显式配置 `MEMORY_API_URL` 时连接指定的 HTTP 或 HTTPS 地址。默认本机模式调用 `app_runtime.ensure_application()`，通过 `/health` 核对配置并按需启动主程序。
3. 主程序通过 FastAPI 提供业务路由。输入模型复用业务函数的类型与校验描述，OpenAPI 文档由接口层生成。
4. 所有业务调用进入同一个应用操作锁。保存、修改和删除继续经过索引协调器，执行数据库事务、消息切片和外部向量文件更新。
5. 网页编辑通过完整记录指纹发现冲突。原文查看使用消息锚点或显式全文请求，写入响应中断时先核实结果。
6. 客户端退出后主程序继续运行。Windows 桌面启动使用独立进程生命周期，覆盖虚拟环境启动器和 MCP 客户端 Job Object 回收场景。

## 契约与配置

- 业务端口默认 `18761`，网页端口默认 `18762`，前后端分别安装依赖。
- 接口清单和错误格式见 [http-api.md](../api/http-api.md)，网页操作见 [frontend.md](../guides/frontend.md)。
- `/health` 和 `/shutdown` 供生命周期命令使用，`/api/v1/status` 供网页显示业务与检索状态。
- 主程序启动读取 `config/settings.yaml` 或 `MEMORY_RAG_CONFIG` 指定的完整配置。外部客户端通过 `MEMORY_API_URL` 选择服务。
- 当前身份为本机个人模式。互联网服务阶段同时落实登录、数据库数据归属、向量候选隔离、HTTPS 和服务器凭据管理。
- 当前 MongoDB 及向量文件边界见 [write-boundary.md](write-boundary.md)。
