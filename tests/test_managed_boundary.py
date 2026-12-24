import asyncio
import contextlib
import json
import os
import socket
import subprocess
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
from pymongo import MongoClient
from pymongo.errors import AutoReconnect, OperationFailure

import app_security
from app_runtime import load_config, status
from mcp import ClientSession, StdioServerParameters


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ManagedBoundaryTests(unittest.TestCase):
    def test_authenticated_readonly_external_access_tamper_and_application_repair(self):
        root = Path(__file__).resolve().parents[1]
        config = {k: v for k, v in load_config().items() if not k.startswith("_")}
        previous_authority = app_security._WRITER_PID
        self.addCleanup(setattr, app_security, "_WRITER_PID", previous_authority)
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            port = free_port()
            mongo_port = free_port()
            config["security"] = {
                "managed_writes_only": True,
                "mongodb_auth": True,
                "credentials_file": str(directory / "private/accounts.dpapi"),
            }
            config["application"].update(
                port=port, runtime_dir=str(directory / "app"), visible_console=False, preload_model=False
            )
            config["storage"]["backend"] = "mongodb"
            config["storage"]["mongodb"].update(
                uri=f"mongodb://127.0.0.1:{mongo_port}/?replicaSet=memory-rag-boundary&directConnection=true",
                database="boundary_" + uuid.uuid4().hex,
            )
            config["storage"]["mongodb"]["local"].update(
                auto_start=True,
                db_path=str(directory / "mongo/db"),
                log_path=str(directory / "mongo/mongod.log"),
                replica_set="memory-rag-boundary",
            )
            for key, value in list(config["paths"].items()):
                config["paths"][key] = str(directory / "data" / Path(value).name)
            config["paths"].update(ai_memory_dir=str(directory), data_dir=str(directory / "data"))
            path = directory / "settings.yaml"
            path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf8")
            loaded = load_config(path)
            pythonpath = os.pathsep.join(
                item for item in (str(root / "src"), str(root), os.environ.get("PYTHONPATH", "")) if item
            )
            environment = {
                **os.environ,
                "MEMORY_RAG_CONFIG": str(path),
                "PYTHONIOENCODING": "utf-8",
                "PYTHONPATH": pythonpath,
            }
            params = StdioServerParameters(
                command=sys.executable,
                args=["-u", str(root / "mcp/server.py")],
                cwd=str(directory),
                env=environment,
            )
            mongo_pid = None
            try:

                async def exercise():
                    async with (
                        stdio_client(params) as (read, write),
                        ClientSession(read, write, read_timeout_seconds=timedelta(seconds=240)) as client,
                    ):
                        await client.initialize()
                        await client.list_tools()
                        health = status(loaded)
                        self.assertTrue(health["database_auth"])
                        self.assertTrue(health["managed_writes_only"])
                        saved = await client.call_tool(
                            "save_conversation",
                            {
                                "title": "受管理会话",
                                "short_summary": "权限测试",
                                "raw_dialogue": {
                                    "schema_version": 1,
                                    "messages": [
                                        {"message_id": "original-1", "role": "user", "content": "原文"}
                                    ],
                                },
                            },
                        )
                        self.assertFalse(saved.isError, saved.content)
                        record_id = saved.structuredContent["id"]
                        deadline = time.monotonic() + 180
                        while True:
                            current = status(loaded)
                            if current and current["index_integrity"] == "ready":
                                break
                            if time.monotonic() > deadline:
                                raise TimeoutError("Managed vector update did not complete")
                            await asyncio.sleep(0.1)
                        changed = await client.call_tool(
                            "update", {"id": record_id, "changes": {"title": "通过程序修改的标题"}}
                        )
                        self.assertFalse(changed.isError, changed.content)
                        other_chat = await client.call_tool(
                            "save_conversation",
                            {
                                "title": "待删除会话",
                                "short_summary": "删除校验",
                                "raw_dialogue": {
                                    "schema_version": 1,
                                    "messages": [
                                        {"message_id": "del-1", "role": "user", "content": "待删除原文"}
                                    ],
                                },
                            },
                        )
                        self.assertFalse(other_chat.isError, other_chat.content)
                        removed = await client.call_tool(
                            "delete_by_ids", {"ids": [other_chat.structuredContent["id"]]}
                        )
                        self.assertFalse(removed.isError, removed.content)
                        uri = config["storage"]["mongodb"]["uri"]
                        name = config["storage"]["mongodb"]["database"]
                        with MongoClient(
                            uri, **app_security.mongo_client_options(config, "reader")
                        ) as reader:
                            self.assertEqual(
                                reader[name].conversations.find_one({"_id": record_id})["title"],
                                "通过程序修改的标题",
                            )
                            with self.assertRaises(OperationFailure) as denied:
                                reader[name].conversations.update_one(
                                    {"_id": record_id}, {"$set": {"title": "非法直写"}}
                                )
                            self.assertEqual(denied.exception.code, 13)
                            with self.assertRaises(OperationFailure):
                                reader[name].retrieval_chunks.delete_many({})
                        with MongoClient(uri) as anonymous:
                            with self.assertRaises(OperationFailure):
                                anonymous[name].conversations.find_one({})
                            with self.assertRaises(OperationFailure):
                                anonymous[name].conversations.delete_many({})
                        direct = subprocess.run(
                            [sys.executable, "-c", "import server_utils as u; u.get_memory_store()"],
                            env=environment,
                            capture_output=True,
                            text=True,
                            timeout=30,
                        )
                        self.assertNotEqual(direct.returncode, 0)
                        self.assertIn("PermissionError", direct.stderr)
                        with self.assertRaises(PermissionError):
                            app_security.mongo_client_options(config, "writer")
                        self.assertTrue(
                            (directory / "private/accounts.dpapi").read_bytes().startswith(b"DPAPI1")
                        )
                        index = Path(config["paths"]["index_path"])
                        original = index.read_bytes()
                        index.write_bytes(b"external change")
                        corrupt = await client.call_tool("search", {"query": "权限测试"})
                        self.assertTrue(corrupt.isError)
                        self.assertIn("modified outside", str(corrupt.content))
                        detail = await client.call_tool("get_details_by_ids", {"ids": [record_id]})
                        self.assertFalse(detail.isError, detail.content)
                        index.write_bytes(original)
                        healthy = await client.call_tool("search", {"query": "权限测试"})
                        self.assertFalse(healthy.isError, healthy.content)
                        app_security.activate_managed_runtime(config)
                        with MongoClient(uri, **app_security.mongo_client_options(config, "admin")) as admin:
                            nonlocal mongo_pid
                            mongo_pid = admin.admin.command("serverStatus")["pid"]
                            admin[name]["_system_state"].update_one(
                                {"_id": "index_integrity"}, {"$set": {"status": "pending"}}
                            )
                        interrupted = await client.call_tool("search", {"query": "权限测试"})
                        self.assertTrue(interrupted.isError)
                    self.assertIsNotNone(status(loaded))

                asyncio.run(exercise())
                self.stop_app(loaded, port)
                repair = subprocess.run(
                    [sys.executable, str(root / "src/application.py"), "repair-index", "--config", str(path)],
                    env=environment,
                    capture_output=True,
                    text=True,
                    encoding="utf8",
                    timeout=180,
                )
                self.assertEqual(repair.returncode, 0, repair.stdout + "\n" + repair.stderr)
                verified = subprocess.run(
                    [sys.executable, str(root / "src/application.py"), "verify", "--config", str(path)],
                    env=environment,
                    capture_output=True,
                    text=True,
                    encoding="utf8",
                    timeout=60,
                )
                self.assertEqual(verified.returncode, 0, verified.stdout + "\n" + verified.stderr)
                self.assertEqual(
                    json.loads(verified.stdout.strip().splitlines()[-1])["index_integrity"], "ready"
                )
            finally:
                self.stop_app(loaded, port)
                app_security.activate_managed_runtime(config)
                if (directory / "private/accounts.dpapi").exists():
                    with (
                        MongoClient(
                            config["storage"]["mongodb"]["uri"],
                            **app_security.mongo_client_options(config, "admin"),
                            serverSelectionTimeoutMS=2000,
                        ) as admin,
                        contextlib.suppress(AutoReconnect),
                    ):
                        admin.admin.command("shutdown", force=True)
                if mongo_pid:
                    from server_utils import is_process_alive

                    deadline = time.monotonic() + 15
                    while is_process_alive(mongo_pid) and time.monotonic() < deadline:
                        time.sleep(0.1)

    def stop_app(self, config, port):
        health = status(config)
        if not health:
            return
        request = urllib.request.Request(f"http://127.0.0.1:{port}/shutdown", data=b"{}", method="POST")
        with urllib.request.urlopen(request, timeout=5) as response:
            response.read()
        from server_utils import is_process_alive

        deadline = time.monotonic() + 20
        while is_process_alive(health["pid"]) and time.monotonic() < deadline:
            time.sleep(0.1)


if __name__ == "__main__":
    unittest.main()
