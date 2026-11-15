"""Serve a private real MongoDB fixture for browser acceptance checks."""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import uvicorn
from test_http_api import HTTPAPITests


def main():
    fixture = HTTPAPITests()
    fixture.setUp()
    try:
        fixture.write("facts", {"title": "已确认的部署约定", "short_summary": "https://example.invalid/" + "long-summary-" * 25,
                                "detailed_summary": "本机网页通过 HTTP 请求独立业务后端。"})
        project = fixture.write("projects", {"title": "长期记忆系统", "overview_summary": "用 MongoDB 保存消息，通过 HTTP 提供检索和管理接口。"})["id"]
        fixture.write(f"projects/{project}/records", {"title": "完成消息存储迁移", "short_summary": "将会话头和原始消息分开保存。",
            "detailed_summary": "迁移后核对原始消息、编号与元数据。", "problem_background": "长会话的局部读取", "analysis": "按消息顺序定位",
            "action_steps": "迁移并校验原始消息", "validation_result": "已通过隔离测试"})
        raw = fixture.fixture.chat(85)["raw_dialogue"]
        raw["messages"][30]["content"] = "如何通过 HTTP 调用长期记忆服务？\n\n```python\nrequests.get(url)\n```"
        fixture.write("chat-events", {"title": "讨论 HTTP 接口与原始消息读取", "short_summary": "通过消息锚点定位并读取上下文。", "raw_dialogue": raw})
        server = uvicorn.Server(uvicorn.Config(fixture.client.app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning"))
        fixture.client.app.state.shutdown = lambda: setattr(server, "should_exit", True)
        server.run()
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    main()
