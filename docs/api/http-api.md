# 长期记忆 HTTP API

业务后端由 `src/application.py` 启动，默认地址为 `http://127.0.0.1:18761`。交互式接口文档位于 `/docs`，机器可读契约位于 `/openapi.json`。数据库、模型、消息切片和 FAISS 文件由该进程统一管理。

浏览器连接 NiceGUI 网页进程，网页进程用异步 HTTP 客户端请求业务后端。MCP stdio 适配器调用同一套 HTTP 接口。`src/memory_service.py` 提供普通业务函数。

从旧版接口升级时，重新启动主程序，并重新连接已经启动的 MCP 适配进程，使其加载最新路由与工具契约。Agent 使用的五个工具名称和业务参数详见 `/docs` 与 [database-schema.md](../architecture/database-schema.md)。

## 路由

| 方法 | 路径 | 请求及返回 |
| --- | --- | --- |
| GET | `/api/v1/status` | 运行信息、记录数、`search_available`、`waiting_for_index` |
| GET | `/api/v1/config` | 返回当前实例的配置版本、各项已保存值及实际使用值、最近一次修改的状态 |
| PATCH | `/api/v1/config` | 提交要修改的字段。在本机保存一次即可，后台进度通过同一个 GET 查询 |
| GET | `/api/v1/memories` | `kind`（`conversation`）、`keyword`、`page`、`page_size`；返回 `items`、`total`、`page`、`page_size` |
| POST | `/api/v1/search` | `query`、`top_k`、`message_top_k`；返回现有搜索结果与消息锚点 |
| GET | `/api/v1/memories/{id}` | `full_dialogue`、重复的 `message_ids` 参数；返回 `record`、`record_hash` |
| POST | `/api/v1/memories/details` | `ids`、`matched_message_ids`、`full_dialogue`；返回 `ids`、`records`、`missing_ids` |
| POST | `/api/v1/conversations` | `save_conversation` 的字段与结构化原始消息 |
| PATCH | `/api/v1/memories/{id}` | `changes`，可选 `expected_record_hash` |
| DELETE | `/api/v1/memories/{id}` | 删除单条，返回删除编号及缺失编号 |
| POST | `/api/v1/memories/batch-delete` | `ids`；返回原批量删除结果 |

创建和修改成功返回 HTTP 200 与原业务结果。列表默认每页 20 条，上限 100 条，按更新时间、创建时间及编号倒序。关键词按普通文本匹配标题、摘要和标签。筛选与分页在 MongoDB 中执行，概要读取覆盖会话头，原始消息在详情请求时读取。

搜索、代表消息评分、默认上下文窗口和全文契约见 [retrieval-api.md](retrieval-api.md)。部分主记忆缺失时，批量详情继续返回其他记录并列出 `missing_ids`。单条详情缺失返回 404。

## 查询和保存后端配置

前端打开设置页时先 GET，保存时把返回的 `revision` 作为 `expected_revision`。例如把搜索上限改为 10，发送下面这段 JSON 到 `PATCH /api/v1/config`。

```json
{
  "expected_revision": "<上次 GET 返回的 revision>",
  "changes": {"search.max_top_k": 10}
}
```

`fields` 以完整字段名为键。`value` 是已保存的值，`effective_value` 是当前后端使用的值。搜索、结果和摘要设置从下一次相关操作起生效。启动设置显示 `pending_restart`，待下一次启动采用。更改模型或检索规则后，后端会在下次启动时按需重建搜索数据。配置编辑作用于本实例的 YAML，数据库连接设置在下次启动时读取。含凭据的连接串隐藏为 `null`，对应字段标有 `redacted`。

换应用数据目录时，`changes` 传 `{"paths.data_dir":"D:\\MemoryData"}`。默认扫描目标，能复用的索引直接用，空目录从当前 MongoDB 生成搜索文件。要复制原有文件，在请求最外层加 `"move_existing_data": true`。旧目录的副本会保留。原本位于数据目录下的时间线和索引路径跟随移动，另行指定的外部路径按原配置使用。MongoDB 聊天原文仍保存在数据库自己的目录。

普通保存返回 `200`。目录处理返回 `202`，页面刷新后可以通过 GET 的 `change.state` 和 `change.phase` 继续看进度。遇到其他数据的同名文件会保留原件，`change.message` 给出原因。修改期间版本过期返回 `409`，错误的字段或值返回 `422`。网络重试可原样带上同一个 `Idempotency-Key`，后端会识别最近一次保存。

## 编辑与错误处理

网页编辑先请求 `full_dialogue=true` 获取完整公开记录及 SHA-256 指纹。规范化哈希采用 UTF-8 JSON、键排序、紧凑分隔符，覆盖原始消息与元数据，能够识别同一秒内发生的内容变化。PATCH 的指纹检查和后续业务写入使用同一应用操作锁。

聊天上下文响应的 `record_hash` 为 null。完整会话及历史字符串原文会返回可用于编辑的指纹。更新会话时保留旧消息编号、时间戳、顺序和元数据。服务端仍会拒绝把带省略标记的上下文回写为全文。

统一错误结构为 `{"error":{"code":"...","message":"...","details":null}}`。参数模型错误返回 422，业务字段或关联约束错误返回 400，缺失记录返回 404，旧编辑指纹冲突返回 409，写入权限错误返回 403，存储或索引未就绪返回 503。

写入响应中断时，客户端保留草稿并先查询实际结果。客户端的一次操作只发送一次请求。索引正在后台更新时，界面显示状态并在等待期间刷新；详情读取继续用于核实。

## 身份与服务器演进

业务路由经统一 `current_identity` 依赖取得本机个人身份。当前验收针对本机单人数据。互联网账号阶段需要同时完成登录及令牌验证、历史数据归属、MongoDB 权限过滤和 FAISS 向量候选范围隔离，再开放公网业务。

前端和 MCP 使用 `MEMORY_API_URL`，可连接 HTTP、HTTPS、域名和带路径前缀的服务。网页后端与业务后端地址独立。显式指定地址时，MCP 直接请求该服务；默认本机模式通过生命周期模块检查或启动主程序。

后端的监听地址、端口、运行目录和配置文件由现有应用配置确定。`/health`、`/shutdown` 继续供本机生命周期命令使用。服务器部署需要进一步适配 Windows DPAPI 凭据、本机 MongoDB 启动方式、HTTPS、账号认证和受信任的反向代理。配置地址本身不构成这些部署工作的验收。
