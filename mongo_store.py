"""MongoDB storage. A conversation header and its individual messages are separate.

All persistent public IDs, message IDs and field-record IDs retain their meaning.
The record codec preserves the existing Python/API shapes at this boundary.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from bson import BSON
from pymongo import MongoClient, ReplaceOne
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from memory_domain import assemble_dialogue_context, plan_dialogue_context
from memory_store import DETAIL_COLUMNS_BY_MEMORY_KIND, DETAIL_TABLE_BY_MEMORY_KIND, StorePolicy
from record_codec import RecordCodec

_CLIENTS: dict[tuple[str, tuple[tuple[str, Any], ...]], MongoClient[Any]] = {}
ORDER: list[tuple[str, int]] = [("updated_at", -1), ("created_at", -1), ("_id", -1)]


@dataclass
class MongoTransaction:
    session: Any
    dirty: bool = False


def _session(transaction: Any) -> Any:
    return transaction.session if isinstance(transaction, MongoTransaction) else transaction


class MongoMemoryStore(RecordCodec):
    """MongoDB persistence backend supporting replica-set transactions and range message reads."""

    def __init__(
        self,
        uri: str,
        database: str,
        policy: StorePolicy,
        *,
        timeout_ms: int = 10000,
        allow_incomplete_migration: bool = False,
        client_options: dict[str, Any] | None = None,
    ) -> None:
        self.policy = policy
        options = client_options or {}
        client_key = (uri, tuple(sorted(options.items())))
        cached_client = _CLIENTS.get(client_key)
        if cached_client is None:
            cached_client = MongoClient(
                uri,
                serverSelectionTimeoutMS=timeout_ms,
                connectTimeoutMS=timeout_ms,
                **options,
            )
            _CLIENTS[client_key] = cached_client
        self.client: MongoClient[Any] = cached_client
        self.db = self.client[database]
        self._ready = False
        self.allow_incomplete_migration = allow_incomplete_migration

    def existing_memory_kinds(self) -> set[str]:
        return set(self.db.memory_registry.distinct("memory_kind"))

    def ensure_store_ready(self) -> None:
        if self._ready:
            return
        self.client.admin.command("ping")
        hello = self.client.admin.command("hello")
        if not hello.get("setName"):
            raise RuntimeError("MongoDB must run as a replica set to preserve multi-document transactions.")
        for name in [
            "memory_registry",
            *DETAIL_TABLE_BY_MEMORY_KIND.values(),
            "field_records",
            "chat_messages",
            "_schema",
        ]:
            if name not in self.db.list_collection_names():
                try:
                    self.db.create_collection(name)
                except Exception:
                    if name not in self.db.list_collection_names():
                        raise
        current = self.db["_schema"].find_one({"_id": "schema"})
        if current and current.get("version") != 1:
            raise RuntimeError("Unsupported MongoDB storage schema")
        migration = self.db["_schema"].find_one({"_id": "migration"})
        if migration and migration.get("status") != "complete" and not self.allow_incomplete_migration:
            raise RuntimeError(
                "This database has an unfinished migration; resume and verify it before serving requests."
            )
        self.db.memory_registry.create_index(ORDER)
        self.db.memory_registry.create_index("memory_kind")
        self.db.chat_messages.create_index([("conversation_id", 1), ("message_id", 1)], unique=True)
        self.db.chat_messages.create_index([("conversation_id", 1), ("seq", 1)], unique=True)
        self.db.conversations.create_index("session_id")
        self.db.field_records.create_index([("source_memory_id", 1), ("source_field_name", 1)])
        self.db.field_records.create_index(ORDER)
        self.db["_schema"].update_one({"_id": "schema"}, {"$setOnInsert": {"version": 1}}, upsert=True)
        self._ready = True

    # Compatibility for old maintenance callers. New callers use the neutral name.
    ensure_sqlite_store_ready = ensure_store_ready

    @contextmanager
    def transaction(
        self,
        *,
        operation_id: str | None = None,
        base_revision: int | None = None,
    ) -> Iterator[MongoTransaction]:
        self.ensure_store_ready()
        with (
            self.client.start_session() as session,
            session.start_transaction(
                read_concern=ReadConcern("snapshot"), write_concern=WriteConcern("majority", j=True)
            ),
        ):
            transaction = MongoTransaction(session)
            yield transaction
            if transaction.dirty:
                schema = self.db["_schema"]
                revision_filter: dict[str, Any] = {"_id": "store_revision"}
                increment: dict[str, Any] = {"$inc": {"value": 1}}
                if operation_id is not None:
                    if base_revision is None:
                        raise ValueError("base_revision is required when operation_id is specified")
                    claimed = schema.update_one(
                        {
                            "_id": "index_integrity",
                            "status": "pending",
                            "token": operation_id,
                            "revision": base_revision,
                            "committed_revision": {"$exists": False},
                        },
                        {"$set": {"committed_revision": base_revision + 1}},
                        session=session,
                    )
                    if claimed.matched_count != 1:
                        raise RuntimeError("The WAL no longer owns this database transaction")
                    revision_filter["value"] = base_revision
                    increment["$set"] = {"last_operation_id": operation_id}
                changed = schema.update_one(
                    revision_filter, increment, upsert=base_revision in (None, 0), session=session
                )
                if not changed.matched_count and changed.upserted_id is None:
                    raise RuntimeError("The database revision changed before the transaction committed")

    @staticmethod
    def _mark_dirty(connection: Any) -> None:
        if isinstance(connection, MongoTransaction):
            connection.dirty = True

    @staticmethod
    def message_document_id(conversation_id: str, message_id: str) -> str:
        return hashlib.sha256(
            json.dumps([conversation_id, message_id], ensure_ascii=False).encode()
        ).hexdigest()

    @staticmethod
    def _check_size(doc: dict[str, Any]) -> None:
        if len(BSON.encode(doc)) > 16 * 1024 * 1024:
            raise ValueError(f"Document exceeds MongoDB's 16 MiB limit: {doc.get('_id')}")

    def _document(self, entry: dict[str, Any]) -> dict[str, Any]:
        row = self.build_sqlite_entry_row(entry)
        doc = {"_id": row.pop("id"), **row}
        for key in ("tags", "source_paths", "retrieval_fields"):
            raw = doc.pop(key + "_json", None)
            if raw is not None:
                doc[key] = json.loads(raw)
        if entry["memory_kind"] == "field_record":
            doc["value"] = json.loads(doc.pop("source_field_value_json"))
            doc["memory_kind"] = "field_record"
        return doc

    def _row(self, doc: dict[str, Any], *, dialogue: bool = False, session: Any = None) -> dict[str, Any]:
        row = {"id": doc["_id"], **{k: v for k, v in doc.items() if k != "_id"}}
        for key in ("tags", "source_paths", "retrieval_fields"):
            row[key + "_json"] = row.pop(key, [])
        if row.get("memory_kind") == "field_record":
            row["source_field_value_json"] = json.dumps(
                row.pop("value"), ensure_ascii=False, separators=(",", ":")
            )
        if row.get("memory_kind") == "conversation":
            if dialogue:
                if "legacy_raw_dialogue" in row:
                    row["raw_dialogue"] = row["legacy_raw_dialogue"]
                else:
                    messages = [
                        self._message(m)
                        for m in self.db.chat_messages.find(
                            {"conversation_id": row["id"]}, session=session
                        ).sort("seq", 1)
                    ]
                    row["raw_dialogue"] = self.dump_raw_dialogue(
                        {**row["dialogue_header"], "messages": messages}
                    )
            else:
                row["raw_dialogue"] = ""
        return row

    @staticmethod
    def _message(doc: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in doc.items() if k not in {"_id", "conversation_id", "seq"}}

    def _entry(self, doc: dict[str, Any], *, dialogue: bool = False, session: Any = None) -> dict[str, Any]:
        return self.build_entry_from_sqlite_row(
            self._row(doc, dialogue=dialogue, session=session), include_dialogue=dialogue
        )

    def upsert_store_entries(self, entries: list[dict[str, Any]], connection: Any = None) -> None:
        if connection is None:
            with self.transaction() as tx:
                return self.upsert_store_entries(entries, tx)
        self._mark_dirty(connection)
        session = _session(connection)
        fields = [self._document(e) for e in entries if e["memory_kind"] == "field_record"]
        for doc in fields:
            self._check_size(doc)
        if fields:
            self.db.field_records.bulk_write(
                [ReplaceOne({"_id": d["_id"]}, d, upsert=True) for d in fields], session=session
            )
        for entry in entries:
            doc = self._document(entry)
            kind = entry["memory_kind"]
            if kind == "field_record":
                continue
            collection = self.db[DETAIL_TABLE_BY_MEMORY_KIND[kind]]
            if kind == "conversation":
                raw = entry.get("raw_dialogue")
                doc.pop("raw_dialogue", None)
                message_docs = []
                if isinstance(raw, dict):
                    doc["dialogue_header"] = {k: v for k, v in raw.items() if k != "messages"}
                    doc["message_count"] = len(raw["messages"])
                    source_id = raw.get("metadata", {}).get("session_id")
                    if isinstance(source_id, str):
                        doc["session_id"] = source_id
                    for seq, message in enumerate(raw["messages"]):
                        m = {
                            "_id": self.message_document_id(doc["_id"], message["message_id"]),
                            "conversation_id": doc["_id"],
                            "seq": seq,
                            **message,
                        }
                        self._check_size(m)
                        message_docs.append(m)
                else:
                    doc["legacy_raw_dialogue"] = raw or ""
                    doc["message_count"] = 0
                self.db.chat_messages.delete_many({"conversation_id": doc["_id"]}, session=session)
                if message_docs:
                    self.db.chat_messages.insert_many(message_docs, ordered=True, session=session)
            self._check_size(doc)
            collection.replace_one({"_id": doc["_id"]}, doc, upsert=True, session=session)
            registry = {k: doc[k] for k in ("_id", "memory_kind", "created_at", "updated_at")}
            self.db.memory_registry.replace_one({"_id": doc["_id"]}, registry, upsert=True, session=session)

    def upsert_field_record_rows(self, entries: list[dict[str, Any]], connection: Any) -> None:
        self.upsert_store_entries(entries, connection)

    def upsert_public_memory_details(self, entries: list[dict[str, Any]], connection: Any) -> None:
        self.upsert_store_entries(entries, connection)

    def _public_docs(self, ids: list[str], session: Any = None) -> dict[str, dict[str, Any]]:
        ids_by_kind: dict[str, list[str]] = {}
        for r in self.db.memory_registry.find({"_id": {"$in": ids}}, session=session):
            ids_by_kind.setdefault(r["memory_kind"], []).append(r["_id"])
        result: dict[str, dict[str, Any]] = {}
        for kind, batch in ids_by_kind.items():
            for doc in self.db[DETAIL_TABLE_BY_MEMORY_KIND[kind]].find(
                {"_id": {"$in": batch}}, session=session
            ):
                result[doc["_id"]] = doc
        return result

    def _public_entries(
        self,
        ids: list[str],
        *,
        dialogue: bool = False,
        session: Any = None,
    ) -> list[dict[str, Any]]:
        normalized = self.policy.normalize_record_ids(ids) if ids else []
        docs = self._public_docs(normalized, session)
        return [self._entry(docs[i], dialogue=dialogue, session=session) for i in normalized if i in docs]

    def fetch_public_memory_entries_by_ids(
        self,
        record_ids: list[str],
        connection: Any = None,
    ) -> list[dict[str, Any]]:
        self.ensure_store_ready()
        if connection is None:
            with self.transaction() as tx:
                return self.fetch_public_memory_entries_by_ids(record_ids, tx)
        return self._public_entries(record_ids, dialogue=True, session=_session(connection))

    def fetch_search_parents_by_ids(self, record_ids: list[str]) -> list[dict[str, Any]]:
        self.ensure_store_ready()
        return self._public_entries(record_ids)

    def fetch_field_record_entries_by_ids(
        self,
        record_ids: list[str],
        connection: Any = None,
    ) -> list[dict[str, Any]]:
        self.ensure_store_ready()
        ids = self.policy.normalize_record_ids(record_ids) if record_ids else []
        docs = {
            d["_id"]: d
            for d in self.db.field_records.find({"_id": {"$in": ids}}, session=_session(connection))
        }
        return [self._entry(docs[i]) for i in ids if i in docs]

    def fetch_search_entries_by_ids(self, record_ids: list[str]) -> list[dict[str, Any]]:
        ids = self.policy.normalize_record_ids(record_ids) if record_ids else []
        result = {
            e["id"]: e
            for e in self.fetch_search_parents_by_ids(ids) + self.fetch_field_record_entries_by_ids(ids)
        }
        return [result[i] for i in ids if i in result]

    def fetch_store_entries_by_ids(self, record_ids: list[str]) -> list[dict[str, Any]]:
        ids = self.policy.normalize_record_ids(record_ids) if record_ids else []
        result = {
            e["id"]: e
            for e in self.fetch_public_memory_entries_by_ids(ids)
            + self.fetch_field_record_entries_by_ids(ids)
        }
        return [result[i] for i in ids if i in result]

    def fetch_store_entry_by_id(self, record_id: str) -> dict[str, Any] | None:
        result = self.fetch_store_entries_by_ids([record_id])
        return result[0] if result else None

    def _detail(self, doc: dict[str, Any], *, dialogue: bool = False, session: Any = None) -> dict[str, Any]:
        row = self._row(doc, dialogue=dialogue, session=session)
        columns = (
            "id",
            "memory_kind",
            "created_at",
            "updated_at",
            *DETAIL_COLUMNS_BY_MEMORY_KIND[doc["memory_kind"]],
        )
        return self.build_detail_record_from_sqlite_row({k: row.get(k, "") for k in columns})

    def fetch_detail_records_by_ids(self, record_ids: list[str]) -> list[dict[str, Any]]:
        return self.fetch_detail_views(record_ids, full_dialogue=True)

    def fetch_detail_views(
        self,
        record_ids: list[str],
        matched_message_ids: dict[str, list[str]] | None = None,
        full_dialogue: bool = False,
        radius: int = 10,
    ) -> list[dict[str, Any]]:
        ids = self.policy.normalize_record_ids(record_ids) if record_ids else []
        if any(i.startswith("fmem-") for i in ids):
            raise ValueError("field_record is an internal index asset and cannot be read directly")
        anchors = matched_message_ids or {}
        with self.transaction() as tx:
            session = tx.session
            docs = self._public_docs(ids, session)
            result = []
            for i in ids:
                if i not in docs:
                    continue
                doc = docs[i]
                is_chat = doc["memory_kind"] == "conversation"
                record = self._detail(doc, dialogue=is_chat and full_dialogue, session=session)
                if is_chat and not full_dialogue:
                    if "legacy_raw_dialogue" in doc:
                        raise ValueError(
                            "raw_dialogue is not structured; request full_dialogue=true to read it."
                        )
                    requested = anchors.get(i) or []
                    positions = (
                        {
                            m["message_id"]: m["seq"]
                            for m in self.db.chat_messages.find(
                                {"conversation_id": i, "message_id": {"$in": requested}},
                                {"message_id": 1, "seq": 1},
                                session=session,
                            )
                        }
                        if requested
                        else {}
                    )
                    selected, context = plan_dialogue_context(
                        doc["message_count"], positions, requested, return_message_num=radius
                    )
                    # Convert selected positions to contiguous ranges, keeping DB requests bounded.
                    ranges: list[list[int]] = []
                    for seq in sorted(selected):
                        if ranges and seq == ranges[-1][1] + 1:
                            ranges[-1][1] = seq
                        else:
                            ranges.append([seq, seq])
                    query = {
                        "conversation_id": i,
                        "$or": [{"seq": {"$gte": a, "$lte": b}} for a, b in ranges],
                    }
                    messages = (
                        {
                            m["seq"]: self._message(m)
                            for m in self.db.chat_messages.find(query, session=session).sort("seq", 1)
                        }
                        if ranges
                        else {}
                    )
                    record["raw_dialogue"] = assemble_dialogue_context(
                        doc["dialogue_header"], messages, context
                    )
                result.append(record)
            return result

    def delete_store_entries_by_ids(self, record_ids: list[str], connection: Any = None) -> None:
        if connection is None:
            with self.transaction() as tx:
                self.delete_store_entries_by_ids(record_ids, tx)
                return
        self._mark_dirty(connection)
        ids = self.policy.normalize_record_ids(record_ids) if record_ids else []
        session = _session(connection)
        for name in DETAIL_TABLE_BY_MEMORY_KIND.values():
            self.db[name].delete_many({"_id": {"$in": ids}}, session=session)
        self.db.memory_registry.delete_many({"_id": {"$in": ids}}, session=session)
        self.db.chat_messages.delete_many({"conversation_id": {"$in": ids}}, session=session)
        self.db.field_records.delete_many({"_id": {"$in": ids}}, session=session)

    def delete_field_records_by_source_ids(self, source_ids: list[str], connection: Any = None) -> None:
        if connection is None:
            with self.transaction() as tx:
                self.delete_field_records_by_source_ids(source_ids, tx)
                return
        self._mark_dirty(connection)
        self.ensure_store_ready()
        self.db.field_records.delete_many(
            {"source_memory_id": {"$in": list(source_ids)}}, session=_session(connection)
        )

    def delete_field_records_by_source_and_fields(
        self,
        source_memory_id: str,
        field_names: list[str] | tuple[str, ...] | set[str],
        connection: Any = None,
    ) -> None:
        if connection is None:
            with self.transaction() as tx:
                self.delete_field_records_by_source_and_fields(source_memory_id, field_names, tx)
                return
        self._mark_dirty(connection)
        self.ensure_store_ready()
        self.db.field_records.delete_many(
            {"source_memory_id": source_memory_id, "source_field_name": {"$in": list(field_names)}},
            session=_session(connection),
        )

    def fetch_field_record_ids_by_source_and_fields(
        self,
        source_memory_id: str,
        field_names: list[str] | tuple[str, ...] | set[str],
        connection: Any = None,
    ) -> list[str]:
        return [
            d["_id"]
            for d in self.db.field_records.find(
                {"source_memory_id": source_memory_id, "source_field_name": {"$in": list(field_names)}},
                {"_id": 1},
                session=_session(connection),
            )
        ]

    def fetch_entry_family_by_source_ids(self, source_ids: set[str]) -> list[dict[str, Any]]:
        entries = self.fetch_public_memory_entries_by_ids(sorted(source_ids))
        entries.extend(
            self._entry(d)
            for d in self.db.field_records.find({"source_memory_id": {"$in": list(source_ids)}})
        )
        return self.policy.sort_entries(entries)

    def count_public_store_entries(self) -> int:
        self.ensure_store_ready()
        return int(self.db.memory_registry.count_documents({}))

    def list_public_entries(
        self,
        *,
        kind: str | None = None,
        keyword: str = "",
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        """Filter and paginate public summaries without reading chat messages."""
        self.ensure_store_ready()
        pipeline: list[dict[str, Any]] = []
        if kind:
            pipeline.append({"$match": {"memory_kind": kind}})
        fields = {name: 1 for name in ("title", "short_summary", "tags", "source_paths", "message_count")}
        aliases = []
        for memory_kind, collection in DETAIL_TABLE_BY_MEMORY_KIND.items():
            alias = "detail_" + memory_kind
            aliases.append("$" + alias)
            pipeline.append(
                {
                    "$lookup": {
                        "from": collection,
                        "localField": "_id",
                        "foreignField": "_id",
                        "pipeline": [{"$project": fields}],
                        "as": alias,
                    }
                }
            )
        pipeline.append({"$set": {"detail": {"$arrayElemAt": [{"$concatArrays": aliases}, 0]}}})
        if keyword.strip():
            regex = {"$regex": re.escape(keyword.strip()), "$options": "i"}
            pipeline.append(
                {
                    "$match": {
                        "$or": [{"detail." + field: regex} for field in ("title", "short_summary", "tags")]
                    }
                }
            )
        projection = {"_id": 0, "id": "$_id", "memory_kind": 1, "created_at": 1, "updated_at": 1}
        projection.update(
            {
                name: {"$ifNull": ["$detail." + name, [] if name in ("tags", "source_paths") else ""]}
                for name in fields
                if name != "_id"
            }
        )
        pipeline.append(
            {
                "$facet": {
                    "items": [
                        {"$sort": dict(ORDER)},
                        {"$skip": (page - 1) * page_size},
                        {"$limit": page_size},
                        {"$project": projection},
                    ],
                    "count": [{"$count": "total"}],
                }
            }
        )
        result = next(self.db.memory_registry.aggregate(pipeline))
        return {
            "items": result["items"],
            "total": result["count"][0]["total"] if result["count"] else 0,
            "page": page,
            "page_size": page_size,
        }

    def _ordered_id_batches(
        self,
        collection: Any,
        batch_size: int = 200,
        *,
        session: Any = None,
    ) -> Iterator[list[str]]:
        """Materialize sorted IDs once so slow consumers never hold idle cursors."""
        size = max(1, int(batch_size or 200))
        ids = [row["_id"] for row in collection.find({}, {"_id": 1}, session=session).sort(ORDER)]
        for start in range(0, len(ids), size):
            yield ids[start : start + size]

    def _public_batches(
        self,
        batch_size: int = 200,
        *,
        dialogue: bool = False,
        session: Any = None,
    ) -> Iterator[list[dict[str, Any]]]:
        for ids in self._ordered_id_batches(self.db.memory_registry, batch_size, session=session):
            yield self._public_entries(ids, dialogue=dialogue, session=session)

    def _field_batches(self, batch_size: int = 200) -> Iterator[list[dict[str, Any]]]:
        for ids in self._ordered_id_batches(self.db.field_records, batch_size):
            docs = {d["_id"]: d for d in self.db.field_records.find({"_id": {"$in": ids}})}
            yield [self._entry(docs[i]) for i in ids if i in docs]

    def iter_public_entries_for_timeline(self, batch_size: int = 200) -> Iterator[list[dict[str, Any]]]:
        self.ensure_store_ready()
        columns = {
            "id",
            "memory_kind",
            "created_at",
            "updated_at",
            "title",
            "short_summary",
            "reference_doc_path",
            "tags_json",
            "source_paths_json",
        }
        for batch in self._public_batches(max(1, batch_size)):
            projected = []
            for entry in batch:
                row = {
                    **entry,
                    "tags_json": entry.get("tags", []),
                    "source_paths_json": entry.get("source_paths", []),
                }
                projected.append(
                    self.build_entry_from_sqlite_row(
                        {k: v for k, v in row.items() if k in columns}, include_dialogue=False
                    )
                )
            yield projected

    def fetch_public_timeline_summary_entries(self, limit: int = 3) -> list[dict[str, Any]]:
        self.ensure_store_ready()
        if limit <= 0:
            return []
        ids = [r["_id"] for r in self.db.memory_registry.find({}).sort(ORDER).limit(limit)]
        return [
            {k: e[k] for k in ("id", "memory_kind", "created_at", "updated_at", "title")}
            for e in self._public_entries(ids)
        ]

    @staticmethod
    def _merge_sort_key(entry: dict[str, Any]) -> tuple[str, str, str]:
        return (str(entry.get("updated_at", "")), str(entry.get("created_at", "")), str(entry["id"]))

    def _iter_entries(self, batch_size: int, dialogue: bool) -> Iterator[list[dict[str, Any]]]:
        self.ensure_store_ready()
        size = max(1, int(batch_size or 200))
        public = (e for batch in self._public_batches(size, dialogue=dialogue) for e in batch)
        fields = (e for batch in self._field_batches(size) for e in batch)
        batch: list[dict[str, Any]] = []
        for e in heapq.merge(public, fields, key=self._merge_sort_key, reverse=True):
            batch.append(e)
            if len(batch) >= size:
                yield batch
                batch = []
        if batch:
            yield batch

    def iter_index_entries_in_batches(self, batch_size: int = 200) -> Iterator[list[dict[str, Any]]]:
        yield from self._iter_entries(batch_size, False)

    def iter_store_entries_in_batches(self, batch_size: int = 200) -> Iterator[list[dict[str, Any]]]:
        yield from self._iter_entries(batch_size, True)

    def fetch_ordered_store_entry_ids(self) -> list[str]:
        return [
            i
            for batch in self.iter_index_entries_in_batches()
            for i, _, _ in self.policy.build_indexable_entry_payloads(batch)
        ]

    def fetch_all_public_entries(self, connection: Any) -> list[dict[str, Any]]:
        return [
            e for batch in self._public_batches(dialogue=True, session=_session(connection)) for e in batch
        ]

    def clear_field_records(self, connection: Any) -> None:
        self._mark_dirty(connection)
        self.db.field_records.delete_many({}, session=_session(connection))
