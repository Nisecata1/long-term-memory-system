"""Exercise configuration endpoints on a temporary YAML, private MongoDB and real index files."""

import shutil
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import test_http_api
import yaml
from fastapi.testclient import TestClient

import memory_service as service
import server_utils as utils
from api_http import create_app
from app_runtime import load_config
from config_service import complete_startup_change
from config_settings import ARTIFACTS, HOT


class ConfigAPITests(unittest.TestCase):
    def setUp(self):
        self.http = test_http_api.HTTPAPITests()
        self.http.setUp()
        self.addCleanup(self.http.doCleanups)
        fixture = self.http.fixture.fixture
        self.root = fixture.db_path.parent
        self.source = fixture.data_dir
        self.path = self.root / "settings.yaml"
        disk = {k: v for k, v in load_config().items() if not k.startswith("_")}
        disk["paths"] = {k: str(getattr(utils, k.upper())) for k in disk["paths"]}
        disk["storage"]["sqlite_path"] = str(fixture.db_path)
        disk["storage"]["mongodb"]["database"] = self.http.fixture.name
        disk["embedding"]["model_path"] = str(self.http.model)
        self.path.write_text(
            "# 私有测试配置\n" + yaml.safe_dump(disk, allow_unicode=True, sort_keys=False), encoding="utf8"
        )
        self.config = load_config(self.path)
        stack = self.http.fixture.stack
        stack.enter_context(patch.object(utils, "PROJECT_CONFIG", deepcopy(utils.PROJECT_CONFIG)))
        for attr in {*HOT.values(), *fixture.artifact_paths}:
            for module in (utils, service):
                if hasattr(module, attr):
                    stack.enter_context(patch.object(module, attr, getattr(module, attr)))
        for module in (utils, service):
            stack.enter_context(
                patch.object(module, "resolve_embed_model_path", return_value=str(self.http.model))
            )
        self.app = create_app(service, utils, self.config, self.http.lock, self.http.coordinator)
        self.client = TestClient(self.app, base_url="http://127.0.0.1")
        self.addCleanup(self.client.close)

    def settings(self):
        response = self.client.get("/api/v1/config")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def save(self, changes, **options):
        return self.client.patch(
            "/api/v1/config",
            json={
                "expected_revision": self.settings()["revision"],
                "changes": changes,
                **options,
            },
        )

    def finished(self):
        self.app.state.config_editor.worker.join(timeout=25)
        self.assertFalse(self.app.state.config_editor.worker.is_alive())
        return self.settings()["change"]

    def test_save_and_read_back_with_validation_hot_values_and_restart(self):
        original = self.settings()
        self.assertEqual(original["fields"]["storage.backend"]["value"], "mongodb")
        self.assertEqual(len(original["fields"]), 42)
        response = self.save(
            {
                "search.max_top_k": 1,
                "results.returnMessageNum": 2,
                "summary.short_summary_max_length": 4,
                "application.port": 18770,
            }
        )
        self.assertEqual(response.status_code, 200, response.text)
        view = response.json()
        self.assertEqual(
            view["fields"]["application.port"]["effective_value"], self.config["application"]["port"]
        )
        self.assertEqual(view["fields"]["application.port"]["state"], "pending_restart")
        self.assertEqual(utils.RETURN_MESSAGE_NUM, 2)
        self.assertEqual(service.RETURN_MESSAGE_NUM, 2)
        ids = [self.http.conversation(t) for t in ("配置接口 A", "配置接口 B")]
        record = self.client.get(f"/api/v1/memories/{ids[0]}").json()["record"]
        self.assertLessEqual(len(record["short_summary"]), 7)
        found = self.client.post("/api/v1/search", json={"query": "配置接口"}).json()
        self.assertEqual(len(found["results"]), 1, found)
        self.assertEqual(self.client.get("/health").json()["config_fingerprint"], view["revision"])
        self.assertEqual(load_config(self.path)["search"]["max_top_k"], 1)
        self.assertIn("# 私有测试配置", self.path.read_text(encoding="utf8"))
        self.assertEqual(
            self.save({"search.message_top_k": 0, "summary.tag_fallback_limit": 1}).status_code, 422
        )
        self.assertEqual(self.save({"unknown.option": "value"}).status_code, 422)
        self.assertEqual(self.save({"search.max_top_k": True}).status_code, 422)
        self.assertEqual(
            self.save({"paths.data_dir": "anything"}, move_existing_data="false").status_code, 422
        )
        stale = self.client.patch(
            "/api/v1/config",
            json={"expected_revision": original["revision"], "changes": {"search.max_top_k": 99}},
        )
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.settings()["revision"], view["revision"])
        self.assertEqual(
            self.client.get("/api/v1/config", headers={"Origin": "https://example.org"}).status_code, 403
        )

    def test_switch_empty_directory_without_copy_and_reuse_verified_directory(self):
        fact = self.http.conversation("MongoDB 中的事实")
        new = self.root / "new"
        new.mkdir()
        (new / "own.txt").write_text("keep")
        with patch("config_directory.shutil.copyfile", wraps=shutil.copyfile) as copies:
            response = self.save({"paths.data_dir": str(new)})
            self.assertEqual(response.status_code, 202, response.text)
            result = self.finished()
            self.assertEqual(result["state"], "succeeded", result)
            self.assertFalse(result["move_existing_data"])
            self.assertFalse(any(Path(args.args[0]).parent == self.source for args in copies.call_args_list))
        self.http.coordinator.check(force=True)
        self.assertEqual(utils.DATA_DIR, new)
        self.assertEqual(service.INDEX_PATH.parent, new)
        self.assertEqual((new / "own.txt").read_text(), "keep")
        self.assertEqual(self.client.get(f"/api/v1/memories/{fact}").json()["record"]["id"], fact)
        self.assertEqual(len(self.client.post("/api/v1/search", json={"query": "事实"}).json()["results"]), 1)
        copy_dir = self.root / "verified"
        copy_dir.mkdir()
        for path in self.http.coordinator.paths.values():
            shutil.copyfile(path, copy_dir / path.name)
        with patch.object(utils, "rebuild_committed_index", side_effect=AssertionError("unexpected rebuild")):
            self.assertEqual(
                self.save({"paths.data_dir": str(copy_dir)}, move_existing_data=False).status_code, 202
            )
            self.assertEqual(self.finished()["state"], "succeeded")
        self.http.coordinator.check(force=True)
        second = self.http.conversation("切换后还能写入")
        self.assertEqual(self.save({"paths.data_dir": str(self.source)}).status_code, 202)
        self.assertEqual(self.finished()["state"], "succeeded")
        self.http.coordinator.check(force=True)
        self.assertEqual(self.client.get(f"/api/v1/memories/{second}").status_code, 200)

    def test_simultaneous_saves_and_redacted_connection_credentials(self):
        token = self.settings()["revision"]

        def save_limit(value):
            return self.client.patch(
                "/api/v1/config", json={"expected_revision": token, "changes": {"search.max_top_k": value}}
            ).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(save_limit, [6, 7])), [200, 409])
        response = self.save({"storage.mongodb.uri": "mongodb://reader:sample-password@127.0.0.1:27017/"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("sample-password", response.text)
        field = response.json()["fields"]["storage.mongodb.uri"]
        self.assertTrue(field["redacted"])
        self.assertIsNone(field["value"])

    def test_restart_completes_a_switch_after_yaml_was_saved(self):
        self.http.conversation("恢复目录切换")
        target = self.root / "resumed"
        with patch("config_service.commit_checkpoint", side_effect=OSError("simulated interruption")):
            self.assertEqual(self.save({"paths.data_dir": str(target)}).status_code, 202)
            self.assertEqual(self.finished()["state"], "needs_recovery")
        saved = load_config(self.path)
        self.assertEqual(saved["paths"]["data_dir"], str(target))
        utils.DATA_DIR = target
        utils.WRITE_LOCK_PATH = target / ".memory-rag-write.lock"
        self.http.coordinator.paths = {key: Path(saved["paths"][leaf]) for key, leaf in ARTIFACTS.items()}
        complete_startup_change(saved, self.http.coordinator)
        self.assertEqual(self.settings()["change"]["state"], "succeeded")
        self.http.coordinator._verify_ready(force=True)

    def test_explicit_move_preserves_source_conflicts_leave_effective_config_intact(self):
        self.http.conversation("移动文件")
        original = {k: p.read_bytes() for k, p in self.http.coordinator.paths.items()}
        old_paths = dict(self.http.coordinator.paths)
        destination = self.root / "copy"
        with patch.object(utils, "rebuild_committed_index", side_effect=AssertionError("unexpected rebuild")):
            request = {
                "expected_revision": self.settings()["revision"],
                "changes": {"paths.data_dir": str(destination)},
                "move_existing_data": True,
            }
            response = self.client.patch(
                "/api/v1/config", json=request, headers={"Idempotency-Key": "move-1"}
            )
            self.assertEqual(response.status_code, 202, response.text)
            self.assertEqual(self.finished()["state"], "succeeded")
            replay = self.client.patch("/api/v1/config", json=request, headers={"Idempotency-Key": "move-1"})
            self.assertEqual(replay.json()["change"]["id"], response.json()["change"]["id"])
        for name, src in old_paths.items():
            self.assertEqual(src.read_bytes(), original[name])
            self.assertEqual((destination / src.name).read_bytes(), original[name])
        conflict = self.root / "occupied"
        conflict.mkdir()
        other_index = conflict / self.http.coordinator.paths["memory.faiss"].name
        other_index.write_bytes(b"unrelated")
        before = self.path.read_bytes()
        self.assertEqual(self.save({"paths.data_dir": str(conflict)}).status_code, 202)
        error = self.finished()
        self.assertEqual(error["error_code"], "DIRECTORY_CONFLICT", error)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(other_index.read_bytes(), b"unrelated")
        self.assertEqual(utils.DATA_DIR, destination)
        self.http.coordinator.check(force=True)
