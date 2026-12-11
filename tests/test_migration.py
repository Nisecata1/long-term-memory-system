"""Test lossless migration, crash replay, cross-date discovery and rollback export."""

import json
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

import yaml
from pymongo import MongoClient

import server_utils as utils
from memory_store import SQLiteMemoryStore


class MigrationIntegrationTests(unittest.TestCase):
    def test_resume_across_dates_and_verified_reverse_export(self):
        root = Path(__file__).resolve().parents[1]
        from app_runtime import load_config

        config = {k: v for k, v in load_config().items() if not k.startswith("_")}
        name = "memory_rag_migration_test_" + uuid.uuid4().hex
        config["storage"]["backend"] = "mongodb"
        config["storage"]["mongodb"]["database"] = name
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            source = directory / "source/memory.db"
            config["migration"] = {"artifacts_dir": str(directory / "history")}
            config_path = directory / "settings.yaml"
            config_path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf8")
            from mongo_store import MongoMemoryStore

            policy = utils.get_memory_store().policy
            sql = SQLiteMemoryStore(source, policy)
            entry = {
                "id": "eventMemId-original",
                "memory_kind": "conversation",
                "created_at": "2020-01-01",
                "updated_at": "2020-01-02",
                "title": "原始标题",
                "short_summary": "摘要",
                "tags": ["原始"],
                "source_paths": [],
                "reference_doc_path": "",
                "retrieval_fields": ["title"],
                "raw_dialogue": {
                    "schema_version": 1,
                    "metadata": {"session_id": "same-source"},
                    "messages": [
                        {
                            "message_id": "m-1",
                            "role": "user",
                            "content": "原始正文\n第二行",
                            "metadata": {"nested": [1, True]},
                        },
                        {
                            "message_id": "m-2",
                            "role": "assistant",
                            "content": "原始回答",
                            "timestamp": "old-time",
                        },
                    ],
                },
            }
            sql.upsert_store_entries([entry])
            run = directory / "history/2001-01-01/old-unfinished-run"

            def execute(*arguments):
                result = subprocess.run(
                    [
                        sys.executable,
                        str(root / "migration.py"),
                        "--config",
                        str(config_path),
                        *map(str, arguments),
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf8",
                    timeout=120,
                )
                self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)
                return result.stdout

            with MongoClient(config["storage"]["mongodb"]["uri"]) as client:
                try:
                    execute("--source", source, "--run-dir", run)
                    report = json.loads((run / "verification.json").read_text(encoding="utf8"))
                    self.assertEqual(report["message_count"], 2)
                    # Crash after committing the batch but before saving its checkpoint.
                    state = json.loads((run / "state.json").read_text(encoding="utf8"))
                    state.update(status="failed", last_id="", migrated_records=0)
                    (run / "state.json").write_text(json.dumps(state), encoding="utf8")
                    client[name]["_schema"].update_one({"_id": "migration"}, {"$set": {"status": "running"}})
                    guarded = MongoMemoryStore(config["storage"]["mongodb"]["uri"], name, policy)
                    with self.assertRaisesRegex(RuntimeError, "unfinished migration"):
                        guarded.ensure_store_ready()
                    pending = json.loads(execute("--list-pending"))
                    self.assertEqual(len(pending), 1)
                    execute("--resume-pending")
                    self.assertEqual(client[name].chat_messages.count_documents({}), 2)
                    migrated = client[name].conversations.find_one({"_id": entry["id"]})
                    self.assertEqual(migrated["session_id"], "same-source")
                    self.assertIn("session_id_1", client[name].conversations.index_information())
                    self.assertEqual(client[name].memory_registry.count_documents({}), 1)
                    self.assertEqual(
                        json.loads((run / "state.json").read_text(encoding="utf8"))["status"], "complete"
                    )
                    target = directory / "rollback/memory.db"
                    execute("--export-sqlite", target)
                    restored = SQLiteMemoryStore(target, policy)
                    self.assertEqual(
                        restored.fetch_store_entry_by_id(entry["id"]),
                        sql.fetch_store_entry_by_id(entry["id"]),
                    )
                finally:
                    client.drop_database(name)


if __name__ == "__main__":
    unittest.main()
