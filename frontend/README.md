# 长期记忆网页客户端

NiceGUI 3.13.0，Python 3.10。页面逻辑与 HTTP 请求使用独立 Python 环境，业务后端运行在另一个进程。UI 默认地址为 `http://127.0.0.1:18762`，业务 API 默认地址为 `http://127.0.0.1:18761`。

## 安装与启动

在项目根目录执行以下命令。后端环境安装根目录的固定依赖，前端环境安装本目录依赖。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
python -m venv frontend/.venv
.\frontend\.venv\Scripts\python.exe -m pip install -r frontend/requirements.txt

# 后端终端
.\run.ps1 start

# 网页端（Windows 可直接双击 frontend\run.bat 启动并自动打开浏览器）
.\frontend\run.bat
# 或使用 PowerShell 参数脚本
.\frontend\run.ps1
```

双击 `frontend\run.bat` 会保留控制台窗口运行网页服务并自动打开浏览器访问 `http://127.0.0.1:18762`；若前端端口已在运行，则直接打开浏览器页面。关闭控制台窗口或按 `Ctrl+C` 可停止前端服务。后端使用当前 MongoDB 配置与本地 embedding 模型，启动准备见根目录 README。

也可以用独立的入口指定服务地址。

```powershell
.\frontend\.venv\Scripts\python.exe -m frontend --backend-url http://127.0.0.1:18761 --port 18762
```

`MEMORY_API_URL` 供网页客户端和 MCP 适配器读取。后续 HTTPS 部署时可填写域名与部署前缀。当前本机模式使用已有个人记忆库，互联网账号和用户数据隔离属于下一阶段。

## 操作

- 搜索页输入问题，调整记忆数与代表消息数，选择结果查看命中消息上下文。
- 会话、项目和事实页面提供概要分页与关键词筛选，关键词匹配标题、摘要和标签。
- 在项目详情选择“查看项目记录”浏览经验，选择“新增经验”在该项目下新增记录。
- “查看全文”获取完整原文，长会话按段显示。编辑结构化会话时消息按组显示，可修改角色、正文、新增和删除消息。
- 编辑从完整记录开始，保存携带记录指纹。发生冲突时保留草稿，可在新标签页核对最新记录后合并修改。
- 删除需确认，项目关联保护由后端执行。
- 后端离线时可以重新连接。页面关闭后主程序继续服务其他客户端。

## 验收

根目录运行 ` .\.venv\Scripts\python.exe -B tests/run.py` 执行隔离数据库回归。快速运行时可设置 `MEMORY_RAG_CONCURRENCY_ROUNDS=2`，默认压力轮数为 20。

真实浏览器验收使用独立临时 MongoDB 和确定性测试向量，在两个终端启动测试服务。

```powershell
.\.venv\Scripts\python.exe -B tests/run.py --serve-web-fixture 18771
.\frontend\run.ps1 -BackendUrl http://127.0.0.1:18771 -Port 18772
```

安装 Node.js Playwright 与 Edge 后运行 `node tests/frontend_browser.cjs`。它检查创建、更新、冲突草稿、删除、搜索定位、全文、消息元数据、标签页隔离和窄屏布局。截图写入忽略提交的 `output/playwright/`。测试服务退出时清理其临时数据库环境。
