import asyncio
import json
import os
import socket
import sys
import tempfile
import time
import unittest
import urllib.request
import uuid
from datetime import timedelta
from pathlib import Path

import yaml
from mcp.client.stdio import stdio_client

from app_runtime import load_config, status
from mcp import ClientSession, StdioServerParameters


class ApplicationIntegrationTests(unittest.TestCase):
    def test_bootstrap_shared_app_mcp_contract_and_real_write_read_delete(self):
        root = Path(__file__).resolve().parents[1]
        original = {k: v for k, v in load_config().items() if not k.startswith("_")}
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            config = original
            config["storage"]["backend"] = "mongodb"
            name = "memory_rag_app_test_" + uuid.uuid4().hex
            config["storage"]["mongodb"]["database"] = name
            config["application"].update(
                port=port, runtime_dir=str(directory / "app"), visible_console=False, preload_model=False
            )
            for k, v in list(config["paths"].items()):
                config["paths"][k] = str(directory / "data" / Path(v).name)
            config["paths"]["ai_memory_dir"] = str(directory)
            config["paths"]["data_dir"] = str(directory / "data")
            path = directory / "settings.yaml"
            path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf8")
            loaded = load_config(path)
            params = StdioServerParameters(
                command=sys.executable,
                args=["-u", str(root / "mcp/server.py")],
                cwd=str(directory),
                env={**os.environ, "MEMORY_RAG_CONFIG": str(path), "PYTHONIOENCODING": "utf-8"},
            )
            try:

                async def exercise():
                    async with (
                        stdio_client(params) as (read, write),
                        ClientSession(read, write, read_timeout_seconds=timedelta(seconds=240)) as session,
                    ):
                        initialized = await session.initialize()
                        self.assertEqual(initialized.serverInfo.name, config["server"]["name"])
                        tools = (await session.list_tools()).tools
                        self.assertEqual(
                            {t.name for t in tools},
                            {
                                "save_conversation",
                                "save_fact",
                                "update",
                                "search",
                                "get_details_by_ids",
                                "delete_by_ids",
                            },
                        )
                        pid = status(loaded)["pid"]
                        async with (
                            stdio_client(params) as (r2, w2),
                            ClientSession(r2, w2, read_timeout_seconds=timedelta(seconds=240)) as other,
                        ):
                            await other.initialize()
                            await other.list_tools()
                            self.assertEqual(status(loaded)["pid"], pid)
                        self.assertEqual(status(loaded)["pid"], pid)
                        chat = await session.call_tool(
                            "save_conversation",
                            {
                                "title": "临时会话",
                                "short_summary": "结构化消息读写",
                                "raw_dialogue": {
                                    "schema_version": 1,
                                    "metadata": {"session_id": "isolated-source"},
                                    "messages": [
                                        {
                                            "message_id": "m-user",
                                            "role": "user",
                                            "content": "检查长期记忆接口",
                                        },
                                        {
                                            "message_id": "m-assistant",
                                            "role": "assistant",
                                            "content": "记录测试结果",
                                        },
                                    ],
                                },
                            },
                        )
                        self.assertFalse(chat.isError, chat.content)
                        chat_id = chat.structuredContent["id"]
                        detail = await session.call_tool("get_details_by_ids", {"ids": [chat_id]})
                        self.assertFalse(detail.isError, detail.content)
                        self.assertEqual(detail.structuredContent["records"][0]["title"], "临时会话")
                        deadline = time.monotonic() + 120
                        rebuild = directory / "data/rebuild_state.json"
                        while (
                            rebuild.exists()
                            and json.loads(rebuild.read_text(encoding="utf8")).get("state") == "running"
                        ):
                            if time.monotonic() > deadline:
                                raise TimeoutError("Initial index did not become ready")
                            await asyncio.sleep(0.1)
                        changed = await session.call_tool(
                            "update", {"id": chat_id, "changes": {"title": "更新后的临时会话"}}
                        )
                        self.assertFalse(changed.isError, changed.content)
                        chat_detail = await session.call_tool(
                            "get_details_by_ids", {"ids": [chat_id], "full_dialogue": True}
                        )
                        self.assertFalse(chat_detail.isError, chat_detail.content)
                        self.assertEqual(
                            chat_detail.structuredContent["records"][0]["raw_dialogue"]["messages"][0][
                                "message_id"
                            ],
                            "m-user",
                        )
                        hits = await session.call_tool("search", {"query": "长期记忆接口", "top_k": 5})
                        self.assertFalse(hits.isError, hits.content)
                        deleted = await session.call_tool("delete_by_ids", {"ids": [chat_id]})
                        self.assertFalse(deleted.isError, deleted.content)
                        self.assertEqual(deleted.structuredContent["deleted_ids"], [chat_id])
                        fact = await session.call_tool(
                            "save_fact",
                            {
                                "title": "临时事实",
                                "short_summary": "长期事实读写验证",
                                "content": "用户已验证 facts 独立集合读写链路。",
                                "tags": ["fact", "test"],
                            },
                        )
                        self.assertFalse(fact.isError, fact.content)
                        fact_id = fact.structuredContent["id"]
                        self.assertTrue(fact_id.startswith("factMemId-"))
                        deadline = time.monotonic() + 120
                        while True:
                            current = status(loaded)
                            rebuilding = (
                                rebuild.exists()
                                and json.loads(rebuild.read_text(encoding="utf8")).get("state") == "running"
                            )
                            if current and current["index_integrity"] == "ready" and not rebuilding:
                                break
                            if time.monotonic() > deadline:
                                raise TimeoutError("Fact index rebuild did not complete")
                            await asyncio.sleep(0.1)
                        fact_detail = await session.call_tool("get_details_by_ids", {"ids": [fact_id]})
                        self.assertFalse(fact_detail.isError, fact_detail.content)
                        self.assertEqual(fact_detail.structuredContent["records"][0]["memory_kind"], "fact")
                        self.assertEqual(
                            fact_detail.structuredContent["records"][0]["content"],
                            "用户已验证 facts 独立集合读写链路。",
                        )
                        fact_del = await session.call_tool("delete_by_ids", {"ids": [fact_id]})
                        self.assertFalse(fact_del.isError, fact_del.content)
                        self.assertEqual(fact_del.structuredContent["deleted_ids"], [fact_id])
                    after_disconnect = status(loaded)
                    log_path = directory / "app" / "application.log"
                    self.assertIsNotNone(
                        after_disconnect,
                        log_path.read_text(encoding="utf-8", errors="replace")
                        if log_path.exists()
                        else "No application log",
                    )
                    self.assertEqual(after_disconnect["pid"], pid)

                asyncio.run(exercise())
            finally:
                running = status(loaded)
                if running:
                    request = urllib.request.Request(
                        f"http://127.0.0.1:{port}/shutdown", data=b"{}", method="POST"
                    )
                    with urllib.request.urlopen(request, timeout=5) as response:
                        response.read()
                    deadline = time.monotonic() + 15
                    while status(loaded) and time.monotonic() < deadline:
                        time.sleep(0.1)
                    from server_utils import is_process_alive

                    while is_process_alive(running["pid"]) and time.monotonic() < deadline:
                        time.sleep(0.1)
                    self.assertFalse(is_process_alive(running["pid"]))
                from pymongo import MongoClient

                with MongoClient(config["storage"]["mongodb"]["uri"]) as client:
                    client.drop_database(name)


if __name__ == "__main__":
    unittest.main()
