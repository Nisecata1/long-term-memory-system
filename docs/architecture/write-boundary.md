# 数据与向量的修改入口

## 要保证的行为

Agent、网页客户端、维护任务都通过长期记忆主程序提供的入口保存、更新、删除或恢复数据。一次业务修改统一处理公开记忆、原始消息、内部检索切片、向量及编号映射。外部的自由查库保留只读权限。

```mermaid
flowchart TD
    A[Agent MCP 客户端] --> E[Python 主程序的业务入口]
    G[网页客户端] --> E
    C[主程序维护命令] --> E
    E --> J[将预写日志刷盘并登记未完成的操作]
    J --> T[数据库事务：记忆 / 消息 / 切片 / 数据版本]
    T --> V[将四份派生文件写入临时文件并记录 SHA-256]
    V --> H[替换正式文件，核对映射和哈希，登记检查点并清理 WAL]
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

每个修改请求经过参数校验并取得记录编号后，主程序在跨进程写锁内将带 SHA-256 校验和的 `<operation_id>.json` 写入 `paths.wal_dir`，然后在 MongoDB 登记 `pending`。日志包含操作编号、数据库标识、受影响的记录编号、数据库版本和文件摘要。聊天正文保存在 MongoDB。业务事务同时写入主记录、消息、切片、操作编号和新的数据版本。事务和检查点使用 `w="majority"` 和 `j=true` 确认写入。

时间线、向量矩阵、FAISS 索引和行号映射先写入各自目标目录的临时文件并强制刷盘。后端把四个目标文件的预期 SHA-256 写入 WAL，再逐个替换正式文件。空索引的三个向量文件在清单中登记为不存在。文件内容、记录顺序、条数和维度核对通过后，后端在 `_schema.index_integrity` 登记 `ready` 并清理日志。

启动时，后端先核实 MongoDB 中的操作编号和版本。对于未提交的事务，后端核验旧文件并取消该次操作。对于已提交的事务，后端继续发布符合目标摘要的文件。如果缺少可信的临时文件，后端从已提交的记录和切片重新生成派生文件。对于已完成的检查点，后端复核摘要后清理残留日志。恢复可以重复执行。恢复期间允许查询数据库详情，搜索和新写入在校验完成后开放。日志校验失败或版本存在冲突时，状态接口会报告原因并保留恢复证据。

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
python src/application.py verify --config config/settings.yaml
python src/application.py migrate --config config/settings.yaml --source <旧SQLite>
python src/application.py migrate --config config/settings.yaml --resume-pending
python src/application.py migrate --config config/settings.yaml --export-sqlite <独立归档目录\memory.db>
python src/application.py repair-index --config config/settings.yaml
python src/application.py refresh-timeline --config config/settings.yaml
python src/application.py rebuild-fields --config config/settings.yaml
```

正常迁移会复制并核对原向量。首次启用 WAL 时，后端核对已有的三个向量文件，并从数据库生成时间线。`repair-index` 从已提交数据重建派生文件，适用于旧版遗留的未完成状态或派生文件损坏。`rebuild-fields` 在需要重新生成数据库中的切片时使用。迁移和清理证据按北京时间日期保存在正式数据目录外。

## 验证依据

真实 MCP 和 MongoDB 集成测试覆盖：合法工具修改成功、匿名读写拒绝、只读账号修改/删除拒绝、普通脚本导入写库拒绝、向量文件被改后检索拒绝、未完成状态下检索拒绝，以及主程序维护命令恢复。

实现采用 MongoDB 的 [keyFile 与访问控制](https://www.mongodb.com/docs/v8.0/tutorial/enforce-keyfile-access-control-in-existing-replica-set/)、Windows 的 [DPAPI](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata) 和 [文件权限机制](https://learn.microsoft.com/en-us/windows/win32/fileio/file-security-and-access-rights)。数据库账号权限、应用调用边界、文件完整性检测与操作系统账号隔离的保证不同，不能互相替代。
