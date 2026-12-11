"""Real MongoDB contract tests; uses an isolated database and deterministic vectors."""

import copy
import unittest
import uuid
from contextlib import ExitStack
from unittest.mock import patch

import test_chat_event as fixtures

import memory_service as service
import server_utils as utils
from memory_domain import build_dialogue_context
from memory_store import SQLiteMemoryStore
from mongo_store import MongoMemoryStore


class MongoDBTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ChatEventTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.addCleanup(self.fixture.doCleanups)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        policy = utils.get_memory_store().policy
        self.name = "memory_rag_test_" + uuid.uuid4().hex
        self.store = MongoMemoryStore(utils.PROJECT_CONFIG["mongodb"]["uri"], self.name, policy)
        self.store.ensure_store_ready()
        self.addCleanup(lambda: self.store.client.drop_database(self.name))
        self.sqlite = SQLiteMemoryStore(self.fixture.db_path, policy)

    def chat(self, count=80, record_id="eventMemId-mongo"):
        return {
            "id": record_id,
            "memory_kind": "conversation",
            "created_at": "2026-01-01T00:00:00",
            "updated_at": "2026-01-01T00:00:00",
            "title": "原始中文标题",
            "short_summary": "摘要",
            "tags": ["中文"],
            "source_paths": ["C:/original"],
            "reference_doc_path": "",
            "retrieval_fields": ["title"],
            "raw_dialogue": {
                "schema_version": 1,
                "metadata": {"session_id": "original-session", "nested": {"x": [1, True]}},
                "messages": [
                    {
                        "message_id": f"m-{i}",
                        "role": "user" if i % 2 == 0 else "assistant",
                        "content": f"原始内容 {i}\n第二行",
                        "timestamp": f"time-{i}",
                        "metadata": {"position": i},
                    }
                    for i in range(count)
                ],
            },
        }

    def use_mongo(self):
        self.stack.enter_context(patch.object(utils, "STORAGE_BACKEND", "mongodb"))
        self.stack.enter_context(patch.object(service, "STORAGE_BACKEND", "mongodb"))
        self.stack.enter_context(patch.object(utils, "get_memory_store", return_value=self.store))
        self.stack.enter_context(patch.object(service, "get_memory_store", return_value=self.store))
        self.stack.enter_context(patch.object(service, "INDEX_PATH", utils.INDEX_PATH))
        self.stack.enter_context(patch.object(service, "META_PATH", utils.META_PATH))

    def test_all_types_and_full_details_match_sqlite(self):
        legacy = self.chat(2, "eventMemId-legacy-str")
        legacy["raw_dialogue"] = "历史非结构化文本"
        entries = [self.chat(), legacy]
        self.sqlite.upsert_store_entries(entries)
        self.store.upsert_store_entries(entries)
        ids = [e["id"] for e in entries]
        self.assertEqual(
            self.store.fetch_detail_records_by_ids(ids), self.sqlite.fetch_detail_records_by_ids(ids)
        )
        self.assertEqual(
            self.store.fetch_search_entries_by_ids(ids), self.sqlite.fetch_search_entries_by_ids(ids)
        )
        self.assertEqual(
            list(self.store.iter_public_entries_for_timeline()),
            list(self.sqlite.iter_public_entries_for_timeline()),
        )

    def test_sparse_windows_metadata_and_omissions_match_existing_policy(self):
        entry = self.chat(120)
        self.store.upsert_store_entries([entry])
        self.use_mongo()
        for anchors in [
            [],
            ["m-0"],
            ["m-55"],
            ["m-119"],
            ["m-4", "m-14"],
            ["m-2", "m-60", "m-110"],
            ["unknown"],
            ["m-5", "m-5", "unknown"],
        ]:
            result = service.get_detail_records_by_ids(
                [entry["id"]], matched_message_ids={entry["id"]: anchors}
            )["records"][0]["raw_dialogue"]
            self.assertEqual(result, build_dialogue_context(entry["raw_dialogue"], anchors))
        self.assertNotIn("raw_dialogue", self.store.db.conversations.find_one({"_id": entry["id"]}))
        self.assertEqual(self.store.db.chat_messages.count_documents({}), 120)
        with patch.object(self.store, "_message", wraps=self.store._message) as decoded:
            service.get_detail_records_by_ids([entry["id"]])
            self.assertEqual(decoded.call_count, 21)
        full = service.get_detail_records_by_ids([entry["id"]], full_dialogue=True)["records"][0][
            "raw_dialogue"
        ]
        self.assertEqual(full, entry["raw_dialogue"])

    def test_transaction_rollback_and_reordering(self):
        entry = self.chat(4)
        self.store.upsert_store_entries([entry])
        changed = copy.deepcopy(entry)
        changed["raw_dialogue"]["messages"].reverse()
        with self.assertRaisesRegex(RuntimeError, "abort"), self.store.transaction() as tx:
            self.store.upsert_store_entries([changed], tx)
            raise RuntimeError("abort")
        self.assertEqual(
            self.store.fetch_store_entry_by_id(entry["id"])["raw_dialogue"], entry["raw_dialogue"]
        )
        self.store.upsert_store_entries([changed])
        self.assertEqual(
            self.store.fetch_store_entry_by_id(entry["id"])["raw_dialogue"], changed["raw_dialogue"]
        )
        bad = copy.deepcopy(changed)
        bad["raw_dialogue"]["messages"][0]["content"] = "x" * (16 * 1024 * 1024)
        with self.assertRaisesRegex(ValueError, "16 MiB"):
            self.store.upsert_store_entries([bad])
        self.assertEqual(
            self.store.fetch_store_entry_by_id(entry["id"])["raw_dialogue"], changed["raw_dialogue"]
        )

    def test_save_update_delete_and_embedding_reuse(self):
        self.use_mongo()
        model = self.fixture._create_fake_model()
        embedder = fixtures.RecordingEmbedder()
        self.stack.enter_context(patch.object(utils, "get_embedder", return_value=embedder))
        self.stack.enter_context(
            patch.object(utils, "get_embedding_tokenizer", return_value=embedder.tokenizer)
        )
        utils.rebuild_vector_index(entries=[], embedder=embedder, model_path=str(model))
        entry = self.chat(6)
        saved = service.save_record(
            memory_kind="conversation",
            title=entry["title"],
            short_summary=entry["short_summary"],
            raw_dialogue=entry["raw_dialogue"],
            embedder=embedder,
            model_path=str(model),
        )
        if utils._BACKGROUND_REBUILD_THREAD is not None:
            utils._BACKGROUND_REBUILD_THREAD.join(timeout=15)
            self.assertFalse(utils._BACKGROUND_REBUILD_THREAD.is_alive())
            self.assertNotEqual(utils.load_rebuild_state().get("state"), "failed", utils.load_rebuild_state())
        record_id = saved["id"]
        before = len(embedder.texts)
        service.update_record(record_id, {"title": "改过的标题"}, embedder=embedder, model_path=str(model))
        self.assertLess(len(embedder.texts) - before, 6)
        self.assertEqual(self.store.db.chat_messages.count_documents({"conversation_id": record_id}), 6)
        hits = service.search_records("原始内容", embedder=embedder, model_path=str(model))
        self.assertEqual(hits[0]["id"], record_id)
        service.delete_records_by_ids([record_id], embedder=embedder, model_path=str(model))
        self.assertEqual(self.store.count_public_store_entries(), 0)
        self.assertEqual(self.store.db.chat_messages.count_documents({}), 0)
        self.assertEqual(self.store.db.field_records.count_documents({}), 0)

    def test_source_session_duplicates_remain_separate_records(self):
        entries = [self.chat(2, "eventMemId-a"), self.chat(3, "eventMemId-b")]
        self.store.upsert_store_entries(entries)
        self.assertEqual(self.store.db.conversations.count_documents({"session_id": "original-session"}), 2)
        self.assertEqual(self.store.db.chat_messages.count_documents({}), 5)
        self.assertIn("session_id_1", self.store.db.conversations.index_information())
        msg_indexes = self.store.db.chat_messages.index_information()
        self.assertTrue(msg_indexes["conversation_id_1_message_id_1"].get("unique"))
        self.assertTrue(msg_indexes["conversation_id_1_seq_1"].get("unique"))

    def test_session_id_index_lifecycle_and_legacy_safety(self):
        self.use_mongo()
        model = self.fixture._create_fake_model()
        embedder = fixtures.RecordingEmbedder()
        self.stack.enter_context(patch.object(utils, "get_embedder", return_value=embedder))
        self.stack.enter_context(
            patch.object(utils, "get_embedding_tokenizer", return_value=embedder.tokenizer)
        )
        utils.rebuild_vector_index(entries=[], embedder=embedder, model_path=str(model))
        entry = self.chat(4)
        saved = service.save_record(
            memory_kind="conversation",
            title=entry["title"],
            short_summary=entry["short_summary"],
            raw_dialogue=entry["raw_dialogue"],
            embedder=embedder,
            model_path=str(model),
        )
        if utils._BACKGROUND_REBUILD_THREAD is not None:
            utils._BACKGROUND_REBUILD_THREAD.join(timeout=15)
        record_id = saved["id"]
        self.assertEqual(
            self.store.db.conversations.find_one({"_id": record_id})["session_id"], "original-session"
        )
        service.update_record(record_id, {"title": "仅更新标题"}, embedder=embedder, model_path=str(model))
        self.assertEqual(
            self.store.db.conversations.find_one({"_id": record_id})["session_id"], "original-session"
        )
        updated = copy.deepcopy(entry["raw_dialogue"])
        updated["metadata"] = {"session_id": "updated-session"}
        service.update_record(record_id, {"raw_dialogue": updated}, embedder=embedder, model_path=str(model))
        self.assertEqual(
            self.store.db.conversations.find_one({"_id": record_id})["session_id"], "updated-session"
        )
        stripped = copy.deepcopy(entry["raw_dialogue"])
        stripped["metadata"] = {"nested": {"x": [1, True]}}
        service.update_record(record_id, {"raw_dialogue": stripped}, embedder=embedder, model_path=str(model))
        self.assertNotIn("session_id", self.store.db.conversations.find_one({"_id": record_id}))
        legacy = self.chat(1, "eventMemId-legacy")
        legacy["raw_dialogue"] = "历史非结构化文本"
        self.store.upsert_store_entries([legacy])
        legacy_doc = self.store.db.conversations.find_one({"_id": "eventMemId-legacy"})
        self.assertNotIn("session_id", legacy_doc)
        self.assertEqual(legacy_doc["legacy_raw_dialogue"], "历史非结构化文本")

    def test_list_public_entries_filters_regex_and_pagination(self):
        conv_regex = {
            "id": "convMemId-regex",
            "created_at": "2026-01-01T00:00:01",
            "updated_at": "2026-01-01T00:00:01",
            **utils.build_payload(
                memory_kind="conversation",
                title="Regex [v1.0]?",
                short_summary="命中标题",
                raw_dialogue={
                    "schema_version": 1,
                    "messages": [{"message_id": "m-1", "role": "user", "content": "完整内容"}],
                },
                tags=["TagOne"],
                source_paths=["C:/f1"],
                reference_doc_path="",
                validate_reference_doc_path=False,
            ),
        }
        conv_plain = {
            "id": "convMemId-plain",
            "created_at": "2026-01-01T00:00:02",
            "updated_at": "2026-01-01T00:00:02",
            **utils.build_payload(
                memory_kind="conversation",
                title="v10 plain only",
                short_summary="常规",
                raw_dialogue={
                    "schema_version": 1,
                    "messages": [{"message_id": "m-2", "role": "user", "content": "完整内容"}],
                },
                tags=["other"],
                source_paths=["C:/f2"],
                reference_doc_path="",
                validate_reference_doc_path=False,
            ),
        }
        conv_summary = {
            "id": "convMemId-summary",
            "created_at": "2026-01-01T00:00:03",
            "updated_at": "2026-01-01T00:00:03",
            **utils.build_payload(
                memory_kind="conversation",
                title="测试会话",
                short_summary="会话摘要 [v1.0]",
                raw_dialogue={
                    "schema_version": 1,
                    "messages": [{"message_id": "m-3", "role": "user", "content": "上下文"}],
                },
                tags=["proj"],
                source_paths=["C:/p1"],
                reference_doc_path="",
                validate_reference_doc_path=False,
            ),
        }
        chat = self.chat(3, "eventMemId-list")
        chat["created_at"] = "2026-01-01T00:00:05"
        chat["updated_at"] = "2026-01-01T00:00:05"
        chat["tags"] = ["chat-[V1.0]"]
        field = utils.build_one_hot_field_record_entry(
            "convMemId-regex", "title", "Regex [v1.0]?", "2026-01-01T00:00:01", "2026-01-01T00:00:01"
        )
        self.store.upsert_store_entries([conv_regex, conv_plain, conv_summary, chat, field])
        all_rows = self.store.list_public_entries(page=1, page_size=2)
        self.assertEqual(all_rows["total"], 4)
        self.assertEqual(len(all_rows["items"]), 2)
        self.assertTrue(all("raw_dialogue" not in item for item in all_rows["items"]))
        only_chat = self.store.list_public_entries(kind="conversation")
        self.assertEqual(only_chat["total"], 4)
        chat_row = next(item for item in only_chat["items"] if item["id"] == "eventMemId-list")
        self.assertNotIn("raw_dialogue", chat_row)
        self.assertEqual(chat_row["message_count"], 3)
        literal_match = self.store.list_public_entries(keyword="  [V1.0]  ")
        self.assertEqual(literal_match["total"], 3)
        self.assertEqual(
            {item["id"] for item in literal_match["items"]},
            {"convMemId-regex", "convMemId-summary", "eventMemId-list"},
        )
        empty = self.store.list_public_entries(keyword="no-such-keyword-xyz")
        self.assertEqual(empty, {"items": [], "total": 0, "page": 1, "page_size": 20})

    def test_batch_iterators_leave_no_idle_cursors_between_batches(self):
        # Exceed MongoDB's default 101-document first batch size so live cursors would stay open across yields.
        entries = []
        for index in range(110):
            ts = f"2026-01-01T00:{index // 60:02d}:{index % 60:02d}"
            conv = {
                "id": f"convMemId-cursor-{index:03d}",
                "created_at": ts,
                "updated_at": ts,
                **utils.build_payload(
                    memory_kind="conversation",
                    title=f"conv-{index}",
                    short_summary=f"summary-{index}",
                    raw_dialogue={
                        "schema_version": 1,
                        "messages": [
                            {"message_id": f"m-{index}", "role": "user", "content": f"detail-{index}"}
                        ],
                    },
                    tags=["cursor"],
                    source_paths=["C:/cursor"],
                    reference_doc_path="",
                    validate_reference_doc_path=False,
                ),
            }
            entries.append(conv)
            entries.append(utils.build_one_hot_field_record_entry(conv["id"], "title", conv["title"], ts, ts))
        self.store.upsert_store_entries(entries)

        it = self.store.iter_index_entries_in_batches(batch_size=10)
        first = next(it)
        idle = list(
            self.store.client.admin.aggregate(
                [
                    {"$currentOp": {"allUsers": True, "idleCursors": True}},
                    {"$match": {"type": "idleCursor", "ns": {"$regex": f"^{self.name}\\."}}},
                ]
            )
        )
        self.assertEqual(idle, [])
        collected = [entry["id"] for batch in [first, *it] for entry in batch]
        self.assertEqual(len(collected), 220)
        self.assertEqual(collected, self.store.fetch_ordered_store_entry_ids())


if __name__ == "__main__":
    unittest.main()
