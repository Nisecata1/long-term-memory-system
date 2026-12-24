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
                "id": "convMemId-original",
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
            fact = {
                "id": "factMemId-original",
                "memory_kind": "fact",
                "created_at": "2020-01-03",
                "updated_at": "2020-01-04",
                "title": "原始事实",
                "short_summary": "事实摘要",
                "content": "长期事实正文内容",
                "tags": ["事实"],
                "source_paths": [],
                "reference_doc_path": "",
                "retrieval_fields": ["title", "short_summary", "content"],
            }
            conv_chunk = utils.build_one_hot_field_record_entry(
                entry["id"], "title", entry["title"], entry["created_at"], entry["updated_at"]
            )
            fact_chunk = utils.build_one_hot_field_record_entry(
                fact["id"], "content", fact["content"], fact["created_at"], fact["updated_at"]
            )
            sql.upsert_store_entries([entry, fact, conv_chunk, fact_chunk])
            run = directory / "history/2001-01-01/old-unfinished-run"

            def execute(*arguments):
                result = subprocess.run(
                    [
                        sys.executable,
                        str(root / "src/migration.py"),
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
                    state = json.loads((run / "state.json").read_text(encoding="utf8"))
                    state.update(status="failed", last_id="", migrated_records=0)
                    (run / "state.json").write_text(json.dumps(state), encoding="utf8")
                    client[name]["_system_state"].update_one(
                        {"_id": "migration"}, {"$set": {"status": "running"}}
                    )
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
                    self.assertEqual(client[name].conversations.count_documents({}), 1)
                    self.assertEqual(client[name].facts.count_documents({}), 1)
                    self.assertNotIn("memory_registry", client[name].list_collection_names())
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
                    self.assertEqual(
                        restored.fetch_store_entry_by_id(fact["id"]),
                        sql.fetch_store_entry_by_id(fact["id"]),
                    )
                finally:
                    client.drop_database(name)


if __name__ == "__main__":
    unittest.main()
