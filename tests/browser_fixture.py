import sys
from pathlib import Path

import uvicorn
from test_http_api import HTTPAPITests

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "src", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


def main():
    fixture = HTTPAPITests()
    fixture.setUp()
    try:
        intro = {
            "schema_version": 1,
            "messages": [{"role": "assistant", "content": "本机网页通过 HTTP 请求独立业务后端。"}],
        }
        fixture.write(
            "conversations",
            {
                "title": "已确认的部署约定",
                "short_summary": "https://example.invalid/" + "long-summary-" * 25,
                "raw_dialogue": intro,
            },
        )
        raw = fixture.fixture.chat(85)["raw_dialogue"]
        raw["messages"][30]["content"] = (
            "如何通过 HTTP 调用长期记忆服务？\n\n```python\nrequests.get(url)\n```"
        )
        fixture.write(
            "conversations",
            {
                "title": "讨论 HTTP 接口与原始消息读取",
                "short_summary": "通过消息锚点定位并读取上下文。",
                "raw_dialogue": raw,
            },
        )
        server = uvicorn.Server(
            uvicorn.Config(fixture.client.app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
        )
        fixture.client.app.state.shutdown = lambda: setattr(server, "should_exit", True)
        server.run()
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    main()
