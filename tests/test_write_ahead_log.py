"""Crash a real writer at WAL boundaries. Use tests/run.py for a private MongoDB."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if sys.argv[1:2] == ["--crash"]:
    # Crash workers supply deterministic embeddings and do not need a GPU runtime.
    for optional_model_package in ("sentence_transformers", "transformers", "torch"):
        sys.modules[optional_model_package] = None
import faiss  # noqa: E402
import numpy as np  # noqa: E402
import test_mongodb  # noqa: E402
import yaml  # noqa: E402
from test_chat_event import RecordingEmbedder  # noqa: E402

import index_integrity  # noqa: E402
import memory_service as service  # noqa: E402
import server_utils as utils  # noqa: E402
from app_runtime import load_config  # noqa: E402
from index_integrity import IndexCoordinator  # noqa: E402
from write_ahead_log import file_hash, stage_path  # noqa: E402

CRASH = 81


def crash_writer(action, boundary, value):
    # This entry point is only ever directed at a temporary test database.
    assert utils.PROJECT_CONFIG["mongodb"]["database"].startswith("memory_rag_test_")
    embedder = RecordingEmbedder()
    utils.get_embedder = service.get_embedder = lambda *args, **kwargs: embedder
    utils.get_embedding_tokenizer = lambda *args, **kwargs: embedder.tokenizer
    utils.ensure_store_ready()
    owner = IndexCoordinator(utils, threading.RLock())
    if action != "recover":
        owner.initialize()

    def interrupt(*args, **kwargs):
        os._exit(CRASH)

    if boundary == "wal":
        owner._mark_pending = interrupt
    elif boundary == "pending":
        old = owner._mark_pending

        def claim(record):
            old(record)
            interrupt()

        owner._mark_pending = claim
    elif boundary in ("transaction", "commit"):
        original = owner.store.transaction

        @contextmanager
        def transaction(**kwargs):
            with original(**kwargs) as tx:
                yield tx
                if boundary == "transaction":
                    interrupt()
            interrupt()

        owner.store.transaction = transaction
    elif boundary == "manifest":
        owner._publish = interrupt
    elif boundary == "checkpoint":
        owner.wal.discard = interrupt
    else:
        replace = index_integrity.durable_replace

        def publish(source, destination):
            replace(source, destination)
            if destination == owner.paths[boundary]:
                interrupt()

        index_integrity.durable_replace = publish

    if action == "recover":
        owner.initialize()
    elif action == "save":
        owner.execute(
            "save_conversation",
            service.save_conversation,
            title=value,
            short_summary=value,
            raw_dialogue=service.ChatRawDialogueInput(
                messages=[service.ChatDialogueMessageInput(role="user", content=value)]
            ),
        )
    elif action == "update":
        owner.execute("update", service.update, id=value, changes={"title": "updated content"})
    elif action == "delete":
        owner.execute("delete_by_ids", service.delete_by_ids, ids=[value])
    if utils._BACKGROUND_REBUILD_THREAD:
        utils._BACKGROUND_REBUILD_THREAD.join(timeout=30)
    raise AssertionError(f"Crash boundary was not reached: {action} {boundary}")


class WriteAheadLogTests(unittest.TestCase):
    def setUp(self):
        fixtures = test_mongodb.MongoDBTests()
        fixtures.setUp()
        self.addCleanup(fixtures.doCleanups)
        fixtures.use_mongo()
        self.store = fixtures.store
        self.embedder = RecordingEmbedder()
        model_dir = fixtures.fixture._create_fake_model()
        fixtures.stack.enter_context(patch.object(utils, "EMBED_MODEL_PATH", model_dir))
        for module in (utils, service):
            fixtures.stack.enter_context(patch.object(module, "get_embedder", return_value=self.embedder))
        fixtures.stack.enter_context(
            patch.object(utils, "get_embedding_tokenizer", return_value=self.embedder.tokenizer)
        )
        self.coordinator = IndexCoordinator(utils, threading.RLock())
        self.coordinator.initialize()
        directory = fixtures.fixture.db_path.parent
        config = {key: value for key, value in load_config().items() if not key.startswith("_")}
        config["paths"] = {
            key: str(getattr(utils, key.upper()))
            for key in (
                "ai_memory_dir",
                "data_dir",
                "wal_dir",
                "timeline_path",
                "embeddings_path",
                "index_path",
                "meta_path",
            )
        }
        config["security"] = {"managed_writes_only": False, "mongodb_auth": False}
        config["storage"]["sqlite_path"] = str(fixtures.fixture.db_path)
        config["storage"]["mongodb"]["database"] = self.store.db.name
        config["embedding"]["model_path"] = str(model_dir)
        config["application"].update(runtime_dir=str(directory / "app"), preload_model=False)
        self.config = directory / "settings.yaml"
        self.config.write_text(yaml.safe_dump(config), encoding="utf8")

    def crash(self, action, boundary, value=""):
        result = subprocess.run(
            [sys.executable, __file__, "--crash", action, boundary, value],
            cwd=ROOT,
            env={**os.environ, "MEMORY_RAG_CONFIG": str(self.config)},
            capture_output=True,
            timeout=120,
            encoding="utf8",
            errors="replace",
        )
        self.assertEqual(result.returncode, CRASH, result.stdout + result.stderr)

    def recover(self):
        self.coordinator = IndexCoordinator(utils, threading.RLock())
        self.coordinator.start()
        if self.coordinator.recovery_thread:
            self.coordinator.recovery_thread.join(45)
        self.assertFalse(self.coordinator.recovering)
        self.assertIsNone(self.coordinator.recovery_error)
        self.coordinator.check(force=True)
        self.assertIsNone(self.coordinator.wal.load())

    def assert_files_match_database(self):
        ordered = [
            row
            for batch in utils.iter_index_entries_in_batches()
            for row in utils.build_indexable_entry_payloads(batch)
        ]
        if ordered:
            meta = json.loads(utils.META_PATH.read_bytes())
            self.assertEqual(meta["row_to_id"], [row[0] for row in ordered])
            expected = utils.l2_normalize(self.embedder.encode([row[2] for row in ordered]))
            np.testing.assert_allclose(np.load(utils.EMBEDDINGS_PATH), expected, atol=1e-6)
            idx = faiss.read_index(str(utils.INDEX_PATH))
            np.testing.assert_allclose(idx.reconstruct_n(0, idx.ntotal), expected, atol=1e-6)
        else:
            for path in (utils.META_PATH, utils.EMBEDDINGS_PATH, utils.INDEX_PATH):
                self.assertFalse(path.exists())
        timeline = utils.TIMELINE_PATH.read_text(encoding="utf8")
        for entry in self.store.db.conversations.find():
            self.assertIn(entry["title"], timeline)

    def test_crash_before_and_after_commit_and_each_file(self):
        self.assertEqual(self.store.count_public_store_entries(), 0)
        for boundary in (
            "wal",
            "pending",
            "transaction",
            "commit",
            "manifest",
            *self.coordinator.paths,
            "checkpoint",
        ):
            with self.subTest(boundary=boundary):
                before = self.coordinator._revision_doc()["value"]
                title = "test " + boundary
                self.crash("save", boundary, title)
                self.recover()
                committed = boundary not in ("wal", "pending", "transaction")
                self.assertEqual(
                    self.store.db.conversations.count_documents({"title": title}), int(committed)
                )
                self.assertEqual(self.coordinator._revision_doc()["value"], before + int(committed))
                self.assert_files_match_database()
                self.recover()
                self.assertEqual(self.coordinator._revision_doc()["value"], before + int(committed))

    def test_same_id_update_interrupted_recovery_and_delete_last_record(self):
        self.crash("save", "commit", "original content")
        self.recover()
        record_id = self.store.db.conversations.find_one()["_id"]
        old_ids = self.store.fetch_ordered_store_entry_ids()
        old_hash = file_hash(utils.EMBEDDINGS_PATH)
        self.crash("update", "manifest", record_id)
        operation = self.coordinator.wal.load()
        # Drop a staged file to force regeneration from the committed database.
        stage_path(utils.INDEX_PATH, operation["operation_id"]).unlink()
        self.crash("recover", "memory_embeddings.npy")
        self.recover()
        self.assertEqual(set(self.store.fetch_ordered_store_entry_ids()), set(old_ids))
        self.assertNotEqual(file_hash(utils.EMBEDDINGS_PATH), old_hash)
        self.assert_files_match_database()
        self.assertEqual(
            service.search_records("updated content", embedder=self.embedder)[0]["id"], record_id
        )
        self.assertEqual(self.store.db.conversations.find_one()["title"], "updated content")
        self.crash("delete", "manifest", record_id)
        self.recover()
        self.assert_files_match_database()
        self.assertEqual(self.store.count_public_store_entries(), 0)
        self.assertEqual(self.coordinator._revision_doc()["value"], 3)
        self.assertNotIn(record_id, utils.TIMELINE_PATH.read_text(encoding="utf8"))

    def test_corrupt_wal_blocks_search_preserves_evidence_and_allows_details(self):
        self.crash("save", "commit", "readable after commit")
        entry = self.store.db.conversations.find_one()
        journal = next(utils.WAL_DIR.glob("*.json"))
        raw = journal.read_bytes().replace(b'"format_version": 1', b'"format_version": 2')
        journal.write_bytes(raw)
        with self.assertRaisesRegex(RuntimeError, "Invalid WAL"):
            self.coordinator.initialize()
        with self.assertRaisesRegex(RuntimeError, "WAL"):
            self.coordinator.execute("search", service.search, query="content")
        details = self.coordinator.execute(
            "get_details_by_ids", service.get_details_by_ids, ids=[entry["_id"]]
        )
        self.assertEqual(details["records"][0]["title"], entry["title"])
        self.assertEqual(journal.read_bytes(), raw)

    def test_upgrade_legacy_checkpoint_and_refresh_timeline(self):
        self.crash("save", "commit", "verified existing data")
        self.recover()
        before = self.coordinator._hashes()
        state = self.store.db["_schema"]
        legacy_hashes = {name: digest for name, digest in before.items() if name != index_integrity.TIMELINE}
        state.update_one(
            {"_id": "index_integrity"},
            {"$unset": {"wal_format": "", "field_policy": ""}, "$set": {"files_sha256": legacy_hashes}},
        )
        with patch.object(utils, "get_embedder", side_effect=AssertionError("Unexpected vector rebuild")):
            self.coordinator.initialize()
            utils.TIMELINE_PATH.write_text("incomplete timeline", encoding="utf8")
            self.coordinator.maintain("refresh-timeline")
        self.assertEqual(self.coordinator._revision_doc()["value"], 1)
        for key, expected in before.items():
            if key != index_integrity.TIMELINE:
                self.assertEqual(file_hash(self.coordinator.paths[key]), expected)
        self.assert_files_match_database()

    def test_wal_write_and_file_replacement_failures(self):
        fields = {
            "title": "old content",
            "short_summary": "summary",
            "raw_dialogue": service.ChatRawDialogueInput(
                messages=[service.ChatDialogueMessageInput(role="user", content="details")]
            ),
        }
        with (
            patch.object(self.coordinator.wal, "save", side_effect=OSError("disk full")),
            self.assertRaisesRegex(OSError, "disk full"),
        ):
            self.coordinator.execute("save_conversation", service.save_conversation, **fields)
        self.assertEqual(self.coordinator._revision_doc()["value"], 0)
        self.assertEqual(self.store.count_public_store_entries(), 0)
        self.crash("save", "commit", "old content")
        self.recover()
        record_id = self.store.db.conversations.find_one()["_id"]
        previous = file_hash(utils.INDEX_PATH)
        replace = index_integrity.durable_replace

        def locked(source, target):
            if target == utils.INDEX_PATH:
                raise PermissionError("occupied FAISS file")
            replace(source, target)

        with (
            patch.object(index_integrity, "durable_replace", side_effect=locked),
            self.assertRaisesRegex(RuntimeError, "occupied FAISS"),
        ):
            self.coordinator.execute("update", service.update, id=record_id, changes={"title": "new content"})
        self.assertEqual(file_hash(utils.INDEX_PATH), previous)
        self.assertTrue(self.coordinator.wal.pending())
        self.recover()
        self.assertEqual(self.coordinator._revision_doc()["value"], 2)
        self.assert_files_match_database()

    def test_repair_preserves_fields_and_explicit_policy_change_updates_them_once(self):
        self.crash("save", "commit", "existing fact")
        self.recover()
        field_docs = list(self.store.db.field_records.find().sort("_id", 1))
        utils.INDEX_PATH.write_bytes(b"damaged")
        self.coordinator.maintain("repair-index")
        self.assertEqual(list(self.store.db.field_records.find().sort("_id", 1)), field_docs)
        self.assertEqual(self.coordinator._revision_doc()["value"], 1)
        with patch.object(utils, "FIELD_RECORD_DERIVATION_SIGNATURE", "test-updated-policy"):
            with self.assertRaisesRegex(RuntimeError, "rebuild-fields"):
                self.coordinator.check()
            self.coordinator.maintain("rebuild-fields")
            self.coordinator.verify()
            self.assertEqual(self.coordinator._revision_doc()["value"], 2)
            self.assertEqual(
                json.loads(utils.META_PATH.read_bytes())["field_record_derivation_signature"],
                "test-updated-policy",
            )
        self.assert_files_match_database()

    def test_startup_serves_details_while_recovery_blocks_search_and_writes(self):
        from fastapi.testclient import TestClient

        from api_http import create_app

        self.crash("save", "commit", "committed while offline")
        record_id = self.store.db.conversations.find_one()["_id"]
        lock = threading.RLock()
        owner = IndexCoordinator(utils, lock)
        entered = threading.Event()
        release = threading.Event()
        recover = owner._recover

        def paused(record):
            entered.set()
            if not release.wait(20):
                raise TimeoutError("Test did not release the recovery worker")
            recover(record)

        with patch.object(owner, "_recover", side_effect=paused):
            owner.start()
            try:
                self.assertTrue(entered.wait(10))
                with TestClient(create_app(service, utils, {}, lock, owner)) as client:
                    self.assertEqual(client.get("/health").json()["status"], "recovering")
                    status = client.get("/api/v1/status").json()
                    self.assertFalse(status["search_available"])
                    self.assertTrue(status["waiting_for_index"])
                    self.assertEqual(
                        client.get("/api/v1/memories/" + record_id).json()["record"]["title"],
                        "committed while offline",
                    )
                    self.assertEqual(
                        client.post("/api/v1/search", json={"query": "offline"}).status_code, 503
                    )
                    self.assertEqual(client.delete("/api/v1/memories/" + record_id).status_code, 503)
            finally:
                release.set()
                owner.recovery_thread.join(20)
        owner.check(force=True)
        self.assertEqual(owner._revision_doc()["value"], 1)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--crash"]:
        crash_writer(*sys.argv[2:])
    else:
        unittest.main()
