import copy
import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import test_chat_event as fixtures
import test_mongodb
from fastapi.testclient import TestClient

import memory_service as service
import server_utils as utils
from api_http import create_app, request_model
from index_integrity import IndexCoordinator


class HTTPAPITests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_mongodb.MongoDBTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.use_mongo()
        self.model = self.fixture.fixture._create_fake_model()
        self.embedder = fixtures.RecordingEmbedder()
        for target, name, value in (
            (utils, "get_embedder", self.embedder),
            (service, "get_embedder", self.embedder),
            (utils, "get_embedding_tokenizer", self.embedder.tokenizer),
        ):
            self.fixture.stack.enter_context(patch.object(target, name, return_value=value))
        utils.rebuild_vector_index(entries=[], embedder=self.embedder, model_path=str(self.model))
        self.lock = threading.RLock()
        self.coordinator = IndexCoordinator(utils, self.lock)
        self.coordinator.initialize()
        self.app = create_app(service, utils, {"_fingerprint": "private-test"}, self.lock, self.coordinator)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    def wait_for_index(self):
        worker = utils._BACKGROUND_REBUILD_THREAD
        if worker is not None and worker.is_alive():
            worker.join(timeout=15)
            self.assertFalse(worker.is_alive())
        deadline = time.monotonic() + 10
        while utils.load_rebuild_state().get("state") == "running":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.coordinator.check()

    def write(self, route, body):
        response = self.client.post("/api/v1/" + route, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.wait_for_index()
        return response.json()

    def conversation(self, title="HTTP 中文会话"):
        return self.write(
            "conversations",
            {
                "title": title,
                "short_summary": "测试摘要",
                "raw_dialogue": {
                    "schema_version": 1,
                    "messages": [{"role": "assistant", "content": "完整内容"}],
                },
                "tags": ["HTTP", "中文"],
            },
        )["id"]

    def test_conversation_crud_pagination_and_literal_filter(self):
        first_id = self.conversation("Literal [x].")
        second_id = self.conversation("常规标题 A")
        third_id = self.conversation("常规标题 B")
        raw = self.fixture.chat(4)["raw_dialogue"]
        chat = self.write(
            "conversations", {"title": "HTTP 会话", "short_summary": "摘要", "raw_dialogue": raw}
        )["id"]
        result = self.client.get("/api/v1/memories", params={"page_size": 2}).json()
        self.assertEqual(result["total"], 4)
        self.assertEqual(len(result["items"]), 2)
        second = self.client.get("/api/v1/memories", params={"page_size": 2, "page": 2}).json()
        self.assertEqual(len({row["id"] for row in result["items"] + second["items"]}), 4)
        self.assertTrue(all("raw_dialogue" not in row for row in result["items"] + second["items"]))
        matched = self.client.get("/api/v1/memories", params={"keyword": "[x]."}).json()
        self.assertEqual([row["id"] for row in matched["items"]], [first_id])
        filtered_kind = self.client.get("/api/v1/memories", params={"kind": "conversation"}).json()
        self.assertEqual(filtered_kind["total"], 4)
        full = self.client.get(f"/api/v1/memories/{chat}?full_dialogue=true").json()
        self.assertEqual(full["record"]["raw_dialogue"], raw)
        self.assertEqual(len(full["record_hash"]), 64)
        changed = self.client.patch(
            "/api/v1/memories/" + chat,
            json={"changes": {"title": "新标题"}, "expected_record_hash": full["record_hash"]},
        )
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(
            self.client.get(f"/api/v1/memories/{chat}?full_dialogue=true").json()["record"]["raw_dialogue"],
            raw,
        )
        for record_id in (third_id, second_id, chat, first_id):
            self.assertEqual(self.client.delete("/api/v1/memories/" + record_id).status_code, 200)
        self.assertEqual(self.client.get("/api/v1/memories").json()["total"], 0)

    def test_same_second_stale_edit_is_rejected_and_preserves_vectors(self):
        with patch.object(service, "now_iso", return_value="2026-11-12T12:00:00"):
            record_id = self.conversation()
            snapshot = self.client.get(f"/api/v1/memories/{record_id}?full_dialogue=true").json()
            first = self.client.patch(
                "/api/v1/memories/" + record_id,
                json={"changes": {"title": "另一个客户端"}, "expected_record_hash": snapshot["record_hash"]},
            )
            self.assertEqual(first.status_code, 200, first.text)
            hashes = self.coordinator._hashes()
            stale = self.client.patch(
                "/api/v1/memories/" + record_id,
                json={"changes": {"title": "旧草稿"}, "expected_record_hash": snapshot["record_hash"]},
            )
            self.assertEqual(stale.status_code, 409)
            self.assertEqual(stale.json()["error"]["code"], "RECORD_CHANGED")
            self.assertEqual(self.coordinator._hashes(), hashes)
            self.assertEqual(
                self.client.get("/api/v1/memories/" + record_id).json()["record"]["title"], "另一个客户端"
            )

    def test_context_full_and_message_edits_preserve_metadata(self):
        raw = self.fixture.chat(80)["raw_dialogue"]
        record_id = self.write(
            "conversations", {"title": "窗口测试", "short_summary": "摘要", "raw_dialogue": raw}
        )["id"]
        context = self.client.get("/api/v1/memories/" + record_id, params={"message_ids": "m-30"}).json()
        self.assertIsNone(context["record_hash"])
        window = context["record"]["raw_dialogue"]
        self.assertEqual(window["context"]["returned_messages"], 21)
        full = self.client.get(f"/api/v1/memories/{record_id}?full_dialogue=true").json()
        edited = copy.deepcopy(raw)
        edited["messages"][2]["content"] = "修改正文"
        edited["messages"].pop(4)
        edited["messages"].append({"role": "assistant", "content": "新增消息"})
        changed = self.client.patch(
            "/api/v1/memories/" + record_id,
            json={"changes": {"raw_dialogue": edited}, "expected_record_hash": full["record_hash"]},
        )
        self.assertEqual(changed.status_code, 200, changed.text)
        saved = self.client.get(f"/api/v1/memories/{record_id}?full_dialogue=true").json()["record"][
            "raw_dialogue"
        ]
        self.assertEqual(saved["metadata"], raw["metadata"])
        self.assertEqual(saved["messages"][:4], edited["messages"][:4])
        self.assertTrue(saved["messages"][-1]["message_id"])
        rejected = self.client.patch(
            "/api/v1/memories/" + record_id, json={"changes": {"raw_dialogue": window}}
        )
        self.assertEqual(rejected.status_code, 400)

    def test_legacy_validation_missing_and_index_failure(self):
        entry = self.fixture.chat(1)
        entry["raw_dialogue"] = "历史字符串内容"
        self.fixture.store.upsert_store_entries([entry])
        legacy = self.client.get("/api/v1/memories/" + entry["id"])
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertEqual(legacy.json()["record"]["raw_dialogue"], "历史字符串内容")
        self.assertEqual(self.client.get("/api/v1/memories/no-such-record").status_code, 404)
        unknown = self.client.get("/api/v1/unknown")
        self.assertEqual(unknown.json()["error"]["code"], "HTTP_404")
        for value in (True, "3", 3.0, 0, -1):
            invalid = self.client.post("/api/v1/search", json={"query": "q", "message_top_k": value})
            self.assertEqual(invalid.status_code, 422)
            self.assertEqual(invalid.json()["error"]["code"], "VALIDATION_ERROR")
        self.assertEqual(self.client.get("/api/v1/memories?page_size=101").status_code, 422)
        broken = self.client.post("/api/v1/search", json={"query": "q"})
        self.assertEqual(broken.status_code, 503)
        self.assertFalse(self.client.get("/api/v1/status").json()["search_available"])

    def test_health_search_batch_details_and_batch_delete_with_session_id(self):
        empty_health = self.client.get("/health")
        self.assertEqual(empty_health.status_code, 200, empty_health.text)
        self.assertEqual(empty_health.json()["application"], "memory-rag")
        self.assertEqual(empty_health.json()["status"], "ready")
        self.assertEqual(empty_health.json()["backend"], "mongodb")
        self.assertTrue(empty_health.json()["managed_writes_only"])
        self.assertEqual(empty_health.json()["index_integrity"], "ready")
        self.assertEqual(empty_health.json()["record_count"], 0)

        raw = copy.deepcopy(self.fixture.chat(30)["raw_dialogue"])
        for idx, msg in enumerate(raw["messages"]):
            msg["content"] = "检索锚点消息" if idx in (0, 12, 24) else f"无关占位内容-{idx}"
        chat_id = self.write(
            "conversations", {"title": "检索测试会话", "short_summary": "摘要", "raw_dialogue": raw}
        )["id"]
        self.assertEqual(
            self.fixture.store.db.conversations.find_one({"_id": chat_id})["session_id"], "original-session"
        )
        conv_id_2 = self.conversation("HTTP 检索事实")
        conv_id_3 = self.conversation("HTTP 检索项目")
        self.assertEqual(self.client.get("/health").json()["record_count"], 3)

        default_search = self.client.post("/api/v1/search", json={"query": "user: 检索锚点消息", "top_k": 5})
        self.assertEqual(default_search.status_code, 200, default_search.text)
        default_data = default_search.json()
        self.assertEqual(default_data["message_top_k"], 3)
        chat_hit = next(item for item in default_data["results"] if item["id"] == chat_id)
        self.assertEqual(len(chat_hit["matched_messages"]), 3)
        self.assertEqual(
            chat_hit["matched_message_ids"], [m["message_id"] for m in chat_hit["matched_messages"]]
        )
        self.assertTrue(all(isinstance(m["score"], float) for m in chat_hit["matched_messages"]))

        one_search = self.client.post(
            "/api/v1/search", json={"query": "user: 检索锚点消息", "top_k": 5, "message_top_k": 1}
        ).json()
        one_hit = next(item for item in one_search["results"] if item["id"] == chat_id)
        self.assertEqual(one_search["message_top_k"], 1)
        self.assertEqual(len(one_hit["matched_messages"]), 1)

        anchor_id = one_hit["matched_message_ids"][0]
        details = self.client.post(
            "/api/v1/memories/details",
            json={
                "ids": [chat_id, conv_id_2, "missing-id"],
                "matched_message_ids": {chat_id: [anchor_id]},
            },
        )
        self.assertEqual(details.status_code, 200, details.text)
        details_data = details.json()
        self.assertEqual(details_data["missing_ids"], ["missing-id"])
        self.assertEqual([row["id"] for row in details_data["records"]], [chat_id, conv_id_2])
        self.assertEqual(
            details_data["records"][0]["raw_dialogue"]["context"]["anchor_message_ids"], [anchor_id]
        )
        full_details = self.client.post(
            "/api/v1/memories/details", json={"ids": [chat_id], "full_dialogue": True}
        ).json()
        self.assertEqual(full_details["records"][0]["raw_dialogue"], raw)

        deleted_batch = self.client.post(
            "/api/v1/memories/batch-delete",
            json={
                "ids": [conv_id_2, chat_id, "missing-id"],
            },
        )
        self.assertEqual(deleted_batch.status_code, 200, deleted_batch.text)
        self.wait_for_index()
        self.assertEqual(deleted_batch.json()["deleted_count"], 2)
        self.assertEqual(deleted_batch.json()["missing_ids"], ["missing-id"])
        self.assertEqual(self.client.get("/health").json()["record_count"], 1)
        deleted_last = self.client.post("/api/v1/memories/batch-delete", json={"ids": [conv_id_3]})
        self.assertEqual(deleted_last.status_code, 200, deleted_last.text)
        self.wait_for_index()
        self.assertEqual(self.client.get("/health").json()["record_count"], 0)

    def test_concurrent_http_writes_and_optimistic_patch_race(self):
        raw = self.fixture.chat(3)["raw_dialogue"]
        write_barrier = threading.Barrier(4)

        def create_chat(idx):
            with TestClient(self.app) as worker_client:
                write_barrier.wait(timeout=10)
                return worker_client.post(
                    "/api/v1/conversations",
                    json={
                        "title": f"并发会话-{idx}",
                        "short_summary": "并发摘要",
                        "raw_dialogue": copy.deepcopy(raw),
                    },
                )

        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(create_chat, range(4)))
        self.wait_for_index()
        for response in responses:
            if response.status_code != 200:
                self.assertEqual(response.status_code, 503, response.text)
                self.assertEqual(response.json()["error"]["code"], "SERVICE_NOT_READY")
        created_ids = [response.json()["id"] for response in responses if response.status_code == 200]
        self.assertGreaterEqual(len(created_ids), 1)
        self.assertEqual(len(set(created_ids)), len(created_ids))
        self.assertEqual(self.client.get("/api/v1/memories").json()["total"], len(created_ids))
        self.assertEqual(
            self.fixture.store.db.conversations.count_documents({"session_id": "original-session"}),
            len(created_ids),
        )
        recovered_id = self.write(
            "conversations", {"title": "恢复后写入", "short_summary": "摘要", "raw_dialogue": raw}
        )["id"]
        self.assertEqual(self.client.get("/api/v1/memories").json()["total"], len(created_ids) + 1)

        target_id = recovered_id
        snapshot = self.client.get(f"/api/v1/memories/{target_id}?full_dialogue=true").json()
        patch_barrier = threading.Barrier(2)

        def patch_title(idx):
            with TestClient(self.app) as worker_client:
                patch_barrier.wait(timeout=10)
                return idx, worker_client.patch(
                    "/api/v1/memories/" + target_id,
                    json={
                        "changes": {"title": f"竞态标题-{idx}"},
                        "expected_record_hash": snapshot["record_hash"],
                    },
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            patch_results = list(pool.map(patch_title, range(2)))
        self.wait_for_index()
        by_status = {response.status_code: (idx, response) for idx, response in patch_results}
        self.assertEqual(sorted(response.status_code for _, response in patch_results), [200, 409])
        self.assertEqual(by_status[409][1].json()["error"]["code"], "RECORD_CHANGED")
        winner_idx = by_status[200][0]
        self.assertEqual(
            self.client.get("/api/v1/memories/" + target_id).json()["record"]["title"],
            f"竞态标题-{winner_idx}",
        )

    def test_openapi_and_mcp_input_contracts(self):
        schema = self.client.get("/openapi.json").json()
        self.assertIn("/api/v1/memories/{record_id}", schema["paths"])
        definitions = json.loads(
            (Path(__file__).resolve().parents[1] / "mcp/tools.json").read_text(encoding="utf-8")
        )
        self.assertEqual(len(definitions), 6)
        for definition in definitions:
            actual = request_model(getattr(service, definition["name"])).model_json_schema()
            self.assertEqual(set(actual["properties"]), set(definition["inputSchema"]["properties"]))
            self.assertEqual(actual["properties"], definition["inputSchema"]["properties"])
            self.assertEqual(actual.get("$defs"), definition["inputSchema"].get("$defs"))
            self.assertEqual(actual.get("required", []), definition["inputSchema"].get("required", []))

    def test_fact_http_crud_and_mixed_listing(self):
        conv_id = self.conversation("HTTP 混排会话")
        fact_saved = self.write(
            "facts",
            {
                "title": "HTTP 事实",
                "short_summary": "长期事实 HTTP 验证",
                "content": "独立 facts 集合通过 HTTP API 写入。",
                "tags": ["HTTP", "事实"],
            },
        )
        fact_id = fact_saved["id"]
        self.assertTrue(fact_id.startswith("factMemId-"))
        self.assertEqual(self.client.get("/api/v1/memories").json()["total"], 2)
        only_facts = self.client.get("/api/v1/memories", params={"kind": "fact"}).json()
        self.assertEqual(only_facts["total"], 1)
        self.assertEqual(only_facts["items"][0]["id"], fact_id)
        detail = self.client.get("/api/v1/memories/" + fact_id).json()
        self.assertEqual(detail["record"]["memory_kind"], "fact")
        self.assertEqual(detail["record"]["content"], "独立 facts 集合通过 HTTP API 写入。")
        self.assertEqual(len(detail["record_hash"]), 64)
        updated = self.client.patch(
            "/api/v1/memories/" + fact_id,
            json={"changes": {"content": "已更新的事实正文"}, "expected_record_hash": detail["record_hash"]},
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(
            self.client.get("/api/v1/memories/" + fact_id).json()["record"]["content"],
            "已更新的事实正文",
        )
        hits = self.client.post("/api/v1/search", json={"query": "已更新的事实正文"}).json()["results"]
        self.assertEqual(hits[0]["id"], fact_id)
        self.assertEqual(hits[0]["links"], [])

        linked_saved = self.write(
            "facts",
            {
                "title": "关联事实",
                "short_summary": "被语义链接引用的事实",
                "content": "另一条完全不同主题的关联内容。",
                "tags": ["关联"],
            },
        )
        linked_id = linked_saved["id"]
        dangling_id = "factMemId-deleted9999"
        detail = self.client.get("/api/v1/memories/" + fact_id).json()
        before_links_patch = len(self.embedder.texts)
        patched_links = self.client.patch(
            "/api/v1/memories/" + fact_id,
            json={
                "changes": {"links": [linked_id, fact_id, dangling_id, linked_id]},
                "expected_record_hash": detail["record_hash"],
            },
        )
        self.assertEqual(patched_links.status_code, 200, patched_links.text)
        self.wait_for_index()
        self.assertEqual(len(self.embedder.texts), before_links_patch)
        listed_facts = self.client.get("/api/v1/memories", params={"kind": "fact"}).json()["items"]
        listed_main = next(item for item in listed_facts if item["id"] == fact_id)
        self.assertEqual(listed_main["links"], [linked_id, dangling_id])
        listed_convs = self.client.get("/api/v1/memories", params={"kind": "conversation"}).json()["items"]
        self.assertTrue(all("links" not in item for item in listed_convs))

        default_resp = self.client.post("/api/v1/search", json={"query": "已更新的事实正文"}).json()
        self.assertIsNone(default_resp["kind"])
        fact_resp = self.client.post(
            "/api/v1/search",
            json={"query": "已更新的事实正文", "top_k": 1, "kind": "fact"},
        ).json()
        self.assertEqual(fact_resp["kind"], "fact")
        self.assertEqual([item["id"] for item in fact_resp["results"]], [fact_id])
        self.assertEqual(fact_resp["results"][0]["links"], [linked_id, dangling_id])
        self.assertEqual([item["id"] for item in fact_resp["linked_facts"]], [linked_id])
        self.assertEqual(fact_resp["linked_facts"][0]["linked_from"], [fact_id])

        both_direct = self.client.post(
            "/api/v1/search",
            json={"query": "已更新的事实正文", "top_k": 5, "kind": "fact"},
        ).json()
        direct_ids = {item["id"] for item in both_direct["results"]}
        self.assertTrue(all(item["id"] not in direct_ids for item in both_direct["linked_facts"]))

        conv_resp = self.client.post(
            "/api/v1/search",
            json={"query": "已更新的事实正文", "top_k": 5, "kind": "conversation"},
        ).json()
        self.assertEqual(conv_resp["kind"], "conversation")
        self.assertTrue(all(item["memory_kind"] == "conversation" for item in conv_resp["results"]))
        self.assertEqual(conv_resp["linked_facts"], [])

        invalid_resp = self.client.post("/api/v1/search", json={"query": "test", "kind": "unknown"})
        self.assertEqual(invalid_resp.status_code, 422)

        self.assertEqual(self.client.delete("/api/v1/memories/" + linked_id).status_code, 200)
        self.assertEqual(self.client.delete("/api/v1/memories/" + fact_id).status_code, 200)
        self.assertEqual(self.client.delete("/api/v1/memories/" + conv_id).status_code, 200)
        self.assertEqual(self.client.get("/api/v1/memories").json()["total"], 0)


if __name__ == "__main__":
    unittest.main()
