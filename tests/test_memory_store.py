from __future__ import annotations

import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import server_utils as utils


class MemoryStoreTransactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._sqlite_backend_patch = patch.object(utils, "STORAGE_BACKEND", "sqlite")
        self._sqlite_backend_patch.start()
        self.addCleanup(self._sqlite_backend_patch.stop)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        for name, value in {
            "SQLITE_PATH": self.root / "memory.db",
            "AI_MEMORY_DIR": self.root,
            "DATA_DIR": self.root / "data",
        }.items():
            self.stack.enter_context(patch.object(utils, name, value))
        self.store = utils.get_memory_store()

    def entries(self) -> list[dict]:
        common = {"created_at": "2026-01-01T00:00:00", "updated_at": "2026-01-01T00:00:00"}
        return [
            {
                **common,
                "id": "convMemId-transaction",
                "memory_kind": "conversation",
                "title": "transaction title",
                "short_summary": "transaction summary",
                "raw_dialogue": {
                    "schema_version": 1,
                    "messages": [{"message_id": "m-1", "role": "user", "content": "original body"}],
                },
                "tags": [],
                "source_paths": [],
                "reference_doc_path": "",
                "retrieval_fields": ["title"],
            },
            {
                **common,
                "id": "fmem-transaction",
                "memory_kind": "field_record",
                "source_memory_id": "convMemId-transaction",
                "source_field_name": "title",
                "source_field_value_text": "transaction title",
                "source_field_value_json": '"transaction title"',
            },
        ]

    def test_main_and_derived_records_commit_together(self) -> None:
        with self.store.transaction() as transaction:
            utils.upsert_store_entries(self.entries(), connection=transaction)
        found = utils.fetch_store_entries_by_ids([entry["id"] for entry in self.entries()])
        self.assertEqual([entry["id"] for entry in found], [entry["id"] for entry in self.entries()])

    def test_main_and_derived_records_rollback_together(self) -> None:
        with (
            self.assertRaisesRegex(RuntimeError, "abort after both writes"),
            self.store.transaction() as transaction,
        ):
            utils.upsert_store_entries(self.entries(), connection=transaction)
            raise RuntimeError("abort after both writes")
        self.assertEqual(utils.fetch_store_entries_by_ids([entry["id"] for entry in self.entries()]), [])

    def test_factory_uses_current_explicit_database_path(self) -> None:
        first_path = self.store.path
        second_path = self.root / "another.db"
        with patch.object(utils, "SQLITE_PATH", second_path):
            other_store = utils.get_memory_store()
            with other_store.transaction() as transaction:
                utils.upsert_store_entries(self.entries(), connection=transaction)
        self.assertEqual(self.store.path, first_path)
        self.assertEqual(other_store.path, second_path)
        self.assertEqual(utils.fetch_store_entries_by_ids(["convMemId-transaction"]), [])

    def test_search_projection_excludes_raw_dialogue(self) -> None:
        entry = {
            **self.entries()[0],
            "id": "convMemId-light",
            "tags": ["alpha"],
            "source_paths": ["/repo/a.py"],
            "reference_doc_path": "docs/a.md",
        }
        with self.store.transaction() as transaction:
            utils.upsert_store_entries([entry], connection=transaction)
        found = utils.fetch_search_parents_by_ids([entry["id"]])
        self.assertEqual(found[0]["raw_dialogue"], "")
        stored = utils.fetch_store_entries_by_ids([entry["id"]])[0]
        self.assertIsInstance(stored["raw_dialogue"], dict)
        for key in (
            "id",
            "memory_kind",
            "title",
            "short_summary",
            "tags",
            "source_paths",
            "reference_doc_path",
        ):
            self.assertEqual(found[0][key], stored[key])


if __name__ == "__main__":
    unittest.main()
