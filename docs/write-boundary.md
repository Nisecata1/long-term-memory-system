# 数据与向量的修改入口

## 要保证的行为

Agent、网页客户端、维护任务都通过长期记忆主程序提供的入口保存、更新、删除或恢复数据。一次业务修改统一处理公开记忆、原始消息、内部检索切片、向量及编号映射。外部的自由查库保留只读权限。

```mermaid
flowchart TD
    A[Agent MCP 客户端] --> E[Python 主程序的业务入口]
    G[网页客户端] --> E
    C[主程序维护命令] --> E
    E --> J[写入未完成标记与统一协调]
    J --> T[数据库事务：记忆 / 消息 / 切片 / 数据版本]
    T --> V[更新向量及行号映射]
    V --> H[核对映射、数量与文件哈希后标记完成]
    R[外部自由查询] --> RO[MongoDB 只读账号]
    RO --> D[读取数据库]
```

GUI 作为客户端调用同一套接口；不要在 GUI 内另建写账号、连接底层写库或自行更新 FAISS。当前 MCP 保留原来的八个工具，不提供任意数据库写命令。

## 当前已实现的限制

| 访问方式 | 正式配置下的结果 |
| --- | --- |
| 未登录直接读写 MongoDB | 受 MongoDB 认证和授权限制 |
| 外部只读账号执行修改、删除 | MongoDB 拒绝，错误码 13 |
| 普通外部脚本导入核心存储或向量写函数 | 运行时检查拒绝，提示使用主程序入口 |
| MCP 保存、更新、删除 | 主程序串行协调数据库和向量 |
| 迁移、检查、重建、导出 | 主程序维护命令，要求先停止服务并持有运行锁及写锁 |
| 向量文件被外部直接改动 | 文件核验失败，搜索及后续业务写入拒绝继续 |
| 数据库提交后索引更新未完成 | 数据版本或未完成标记不匹配，搜索及后续写入拒绝继续 |

MongoDB 的管理账号、主程序写账号、外部查询只读账号分开。管理和写账号的密码不放进 YAML、命令行或代码库，使用 Windows DPAPI 加密保存在配置指定的本机私有文件；目录仅授予当前 Windows 账号及 SYSTEM 访问。单节点副本集通过 keyFile 启用认证。主程序日常存储使用目标库的 `readWrite` 权限，不使用管理账号处理业务工具。

## 为什么数据库事务还不够

MongoDB 事务覆盖会话头、消息和检索切片，同时在同一事务中递增数据版本；FAISS、NumPy 和 JSON 映射是外部文件，不能一起提交到该数据库事务。

主程序在业务写入前保存 `pending` 标记。数据库与向量更新完成后，核对有序记录编号、向量矩阵行数、FAISS 条数/维度，并把数据版本和三个文件的 SHA-256 写入数据库的 `_schema.index_integrity`。正常搜索检查数据版本及文件状态；发现文件变化后重新核对哈希。磁盘文件被破坏或上一次写入中断时，不能继续用旧行号解释新数据。

仅参数验证失败或事务已回滚，并且数据库版本与文件仍保持原状的错误，可以恢复为 `ready`。后台索引重建结束后由协调器完成核验；失败保留未完成状态。完整详情仍用于核实数据库原文；搜索和新写入不会跳过损坏状态。

## 文件级强制隔离尚未配置

目前主程序与 Agent 使用同一 Windows 账号。Python 的进程检查是调用边界，文件哈希是变更检测，DPAPI 是按 Windows 账号保护的本机凭据存储。这些机制不能让同账号下的一个进程天然拥有另一进程没有的文件权限，也不能阻止该账号的程序故意解密凭据、修改程序代码或直接写文件。

要做到普通 Agent/GUI 进程在操作系统层面也不能改向量及数据库运行文件，部署结构应为：

1. 主程序和 MongoDB 使用专用 Windows 服务账号运行。
2. 数据、向量和写凭据目录只授予服务账号写权限；Agent/GUI 的日常账号不授予写权限。
3. GUI/PowerShell 窗口显示服务状态并通过本机接口请求操作；不持有服务账号凭据。
4. 保留独立的管理维护入口，停止服务后执行迁移、恢复或升级。

当前执行环境没有管理员权限，因此本轮没有安装系统服务或配置独立服务账号，不能声称已实现文件级强制隔离。将来采用服务部署时，PowerShell 窗口可继续作为状态与操作窗口。

## 维护与恢复

先停止主程序，再执行：

```powershell
python application.py verify --config config/settings.yaml
python application.py migrate --config config/settings.yaml --source <旧SQLite>
python application.py migrate --config config/settings.yaml --resume-pending
python application.py migrate --config config/settings.yaml --export-sqlite <独立归档目录\memory.db>
python application.py repair-index --config config/settings.yaml
python application.py refresh-timeline --config config/settings.yaml
```

正常迁移复制并核对原向量，不重新向量化。`repair-index` 则从数据库重建切片与向量，可能耗时；不能通过手改完成标记来绕过恢复。迁移和清理证据按北京时间日期放在正式数据目录外，恢复扫描所有日期的未完成批次。

## 验证依据

真实 MCP 和 MongoDB 集成测试覆盖：合法工具修改成功、匿名读写拒绝、只读账号修改/删除拒绝、普通脚本导入写库拒绝、向量文件被改后检索拒绝、未完成状态下检索拒绝，以及主程序维护命令恢复。

实现采用 MongoDB 的 [keyFile 与访问控制](https://www.mongodb.com/docs/v8.0/tutorial/enforce-keyfile-access-control-in-existing-replica-set/)、Windows 的 [DPAPI](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata) 和 [文件权限机制](https://learn.microsoft.com/en-us/windows/win32/fileio/file-security-and-access-rights)。数据库账号权限、应用调用边界、文件完整性检测与操作系统账号隔离的保证不同，不能互相替代。
