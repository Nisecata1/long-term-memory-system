from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from record_codec import RecordCodec

SQLITE_SCHEMA_VERSION = 6

RETRIEVAL_CHUNKS_COLLECTION = "retrieval_chunks"
SYSTEM_STATE_COLLECTION = "_system_state"
CHAT_MESSAGES_COLLECTION = "chat_messages"

CONVERSATION_DIALOGUE_FIELD_NAME = "raw_dialogue"


SQLITE_REBUILD_BATCH_SIZE = 200

SQLITE_ENTRY_ORDER_BY = "updated_at DESC, created_at DESC, id DESC"

SQLITE_ENTRY_COLUMNS = (
    "id",
    "memory_kind",
    "title",
    "short_summary",
    "content",
    "raw_dialogue",
    "reference_doc_path",
    "created_at",
    "updated_at",
    "source_memory_id",
    "source_field_name",
    "tags_json",
    "links_json",
    "source_paths_json",
    "retrieval_fields_json",
)

SQLITE_CONVERSATION_DETAIL_COLUMNS = (
    "id",
    "title",
    "short_summary",
    "reference_doc_path",
    "tags_json",
    "source_paths_json",
    "retrieval_fields_json",
    "created_at",
    "updated_at",
)

SQLITE_FACT_DETAIL_COLUMNS = (
    "id",
    "title",
    "short_summary",
    "content",
    "reference_doc_path",
    "tags_json",
    "links_json",
    "source_paths_json",
    "retrieval_fields_json",
    "created_at",
    "updated_at",
)

SQLITE_FIELD_RECORD_COLUMNS = (
    "id",
    "source_memory_id",
    "source_field_name",
    "source_field_value_text",
    "source_field_value_json",
    "created_at",
    "updated_at",
)

PUBLIC_MEMORY_VIEW = "public_memory_view"

ALL_MEMORY_VIEW = "all_memory_view"

DETAIL_MEMORY_KIND_BY_ID_PREFIX = (
    ("convMemId-", "conversation"),
    ("factMemId-", "fact"),
)

DETAIL_TABLE_BY_MEMORY_KIND = {
    "conversation": "conversations",
    "fact": "facts",
}

DETAIL_COLUMNS_BY_MEMORY_KIND = {
    "conversation": (
        "title",
        "short_summary",
        "raw_dialogue",
        "reference_doc_path",
        "tags_json",
        "source_paths_json",
    ),
    "fact": (
        "title",
        "short_summary",
        "content",
        "reference_doc_path",
        "tags_json",
        "links_json",
        "source_paths_json",
    ),
}


@dataclass(frozen=True)
class StorePolicy:
    normalize_list: Callable[..., list[str]]
    normalize_raw_dialogue: Callable[..., Any]
    normalize_record_ids: Callable[..., list[str]]
    build_short_summary: Callable[..., str]
    collapse_text: Callable[..., str]
    sort_entries: Callable[..., list[dict[str, Any]]]
    build_indexable_entry_payloads: Callable[..., Any]
    is_field_record_entry: Callable[..., bool]
    supported_field_names: tuple[str, ...]


@dataclass(frozen=True)
class StoreTransaction:
    _connection: sqlite3.Connection


def unwrap_connection(connection: sqlite3.Connection | StoreTransaction | None) -> sqlite3.Connection | None:
    return connection._connection if isinstance(connection, StoreTransaction) else connection


class MemoryStore(Protocol):
    def fetch_detail_records_by_ids(self, record_ids: list[str]) -> list[dict[str, Any]]: ...
    def fetch_search_entries_by_ids(self, record_ids: list[str]) -> list[dict[str, Any]]: ...
    def fetch_search_parents_by_ids(self, record_ids: list[str]) -> list[dict[str, Any]]: ...
    def iter_public_entries_for_timeline(self, batch_size: int = 200) -> Iterator[list[dict[str, Any]]]: ...
    def transaction(self) -> AbstractContextManager[Any]: ...
    def upsert_store_entries(self, entries: list[dict[str, Any]], connection: Any = None) -> None: ...
    def delete_store_entries_by_ids(self, record_ids: list[str], connection: Any = None) -> None: ...
    def fetch_store_entry_by_id(self, record_id: str) -> dict[str, Any] | None: ...
    def count_public_store_entries(self) -> int: ...


class SQLiteMemoryStore(RecordCodec):
    def __init__(
        self,
        path: Path,
        policy: StorePolicy,
        *,
        directories: tuple[Path, ...] = (),
        init_lock: Any = None,
        schema_version: int = SQLITE_SCHEMA_VERSION,
    ):
        self.path = Path(path)
        self.policy = policy
        self.directories = tuple(Path(directory) for directory in directories)
        self.init_lock = init_lock if init_lock is not None else threading.Lock()
        self.schema_version = schema_version

    def get_sqlite_connection(self) -> sqlite3.Connection:
        for directory in (*self.directories, self.path.parent):
            directory.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self.path))
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    @contextmanager
    def transaction(self) -> Iterator[StoreTransaction]:
        with closing(self.get_sqlite_connection()) as connection:
            try:
                self.initialize_sqlite_schema(connection)
                yield StoreTransaction(connection)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def _light_public_query(self, columns: tuple[str, ...] | None = None) -> str:
        columns = columns or tuple(name for name in SQLITE_ENTRY_COLUMNS if name != "raw_dialogue")
        conv_columns = set(SQLITE_CONVERSATION_DETAIL_COLUMNS)
        fact_columns = set(SQLITE_FACT_DETAIL_COLUMNS)

        def _branch(kind: str, table: str, available: set[str]) -> str:
            expressions = []
            for name in columns:
                if name == "memory_kind":
                    expression = f"'{kind}'"
                elif name in available:
                    expression = name
                elif name in {"tags_json", "links_json", "source_paths_json", "retrieval_fields_json"}:
                    expression = "'[]'"
                else:
                    expression = "''"
                expressions.append(f"{expression} AS {name}")
            expressions.extend(["'' AS source_field_value_text", "'' AS source_field_value_json"])
            return f"SELECT {', '.join(expressions)} FROM {table}"

        return (
            f"{_branch('conversation', 'conversations', conv_columns)}"
            " UNION ALL "
            f"{_branch('fact', 'facts', fact_columns)}"
        )

    def _light_field_query(self) -> str:
        columns = [name for name in SQLITE_ENTRY_COLUMNS if name != "raw_dialogue"]
        expressions = []
        for name in columns:
            if name == "memory_kind":
                expression = "'field_record'"
            elif name in SQLITE_FIELD_RECORD_COLUMNS:
                expression = name
            elif name in {"tags_json", "links_json", "source_paths_json", "retrieval_fields_json"}:
                expression = "'[]'"
            else:
                expression = "''"
            expressions.append(f"{expression} AS {name}")
        expressions.extend(["source_field_value_text", "source_field_value_json"])
        return f"SELECT {', '.join(expressions)} FROM {RETRIEVAL_CHUNKS_COLLECTION}"

    def fetch_search_parents_by_ids(self, record_ids: list[str]) -> list[dict[str, Any]]:
        normalized_ids = [
            record_id for record_id in self.policy.normalize_record_ids(record_ids)
            if not record_id.startswith("fmem-")
        ]
        if not normalized_ids:
            return []
        self.ensure_sqlite_store_ready()
        placeholders = ",".join("?" for _ in normalized_ids)
        with closing(self.get_sqlite_connection()) as connection:
            rows = connection.execute(
                f"SELECT * FROM ({self._light_public_query()}) WHERE id IN ({placeholders})",
                normalized_ids,
            ).fetchall()
        entries = [self.build_entry_from_sqlite_row(row, include_dialogue=False) for row in rows]
        by_id = {entry["id"]: entry for entry in entries}
        return [by_id[record_id] for record_id in normalized_ids if record_id in by_id]

    def fetch_search_entries_by_ids(self, record_ids: list[str]) -> list[dict[str, Any]]:
        normalized_ids = self.policy.normalize_record_ids(record_ids)
        if not normalized_ids:
            return []
        public_entries = self.fetch_search_parents_by_ids(normalized_ids)
        field_entries = self.fetch_field_record_entries_by_ids(normalized_ids)
        by_id = {entry["id"]: entry for entry in [*public_entries, *field_entries]}
        return [by_id[record_id] for record_id in normalized_ids if record_id in by_id]

    def iter_index_entries_in_batches(
        self, batch_size: int = SQLITE_REBUILD_BATCH_SIZE
    ) -> Iterator[list[dict[str, Any]]]:
        self.ensure_sqlite_store_ready()
        offset = 0
        size = max(1, int(batch_size or SQLITE_REBUILD_BATCH_SIZE))
        query = self._light_field_query()
        while True:
            with closing(self.get_sqlite_connection()) as connection:
                rows = connection.execute(
                    f"SELECT * FROM ({query}) ORDER BY {SQLITE_ENTRY_ORDER_BY} LIMIT ? OFFSET ?",
                    (size, offset),
                ).fetchall()
            if not rows:
                return
            yield [self.build_entry_from_sqlite_row(row, include_dialogue=False) for row in rows]
            offset += size

    def fetch_all_public_entries(
        self, connection: sqlite3.Connection | StoreTransaction
    ) -> list[dict[str, Any]]:
        db = unwrap_connection(connection)
        assert db is not None
        rows = db.execute(
            f"SELECT {', '.join(SQLITE_ENTRY_COLUMNS)}, source_field_value_text, source_field_value_json "
            f"FROM {PUBLIC_MEMORY_VIEW} ORDER BY {SQLITE_ENTRY_ORDER_BY}"
        ).fetchall()
        return [self.build_entry_from_sqlite_row(row) for row in rows]

    def clear_field_records(self, connection: sqlite3.Connection | StoreTransaction) -> None:
        db = unwrap_connection(connection)
        assert db is not None
        db.execute(f"DELETE FROM {RETRIEVAL_CHUNKS_COLLECTION}")

    def ensure_supported_sqlite_schema_version(
        self,
        connection: sqlite3.Connection,
        allowed_versions: set[int] | list[int] | tuple[int, ...] | None = None,
    ) -> int:
        resolved_allowed_versions = (
            {0, self.schema_version}
            if allowed_versions is None
            else {int(version) for version in allowed_versions}
        )
        current_schema_version = int(connection.execute("PRAGMA user_version").fetchone()[0] or 0)
        if current_schema_version not in resolved_allowed_versions:
            expected_versions = ", ".join(str(version) for version in sorted(resolved_allowed_versions))
            raise RuntimeError(
                f"Unsupported SQLite schema version {current_schema_version}; expected one of: {expected_versions}."
            )
        return current_schema_version

    def create_split_sqlite_schema_objects(self, connection: sqlite3.Connection) -> None:
        connection.execute("""
        CREATE TABLE IF NOT EXISTS conversations (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            short_summary TEXT NOT NULL,
            raw_dialogue TEXT NOT NULL DEFAULT '',
            reference_doc_path TEXT NOT NULL,
            tags_json TEXT NOT NULL,
            source_paths_json TEXT NOT NULL,
            retrieval_fields_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """)
        connection.execute("""
        CREATE TABLE IF NOT EXISTS facts (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            short_summary TEXT NOT NULL,
            content TEXT NOT NULL,
            reference_doc_path TEXT NOT NULL,
            tags_json TEXT NOT NULL,
            links_json TEXT NOT NULL DEFAULT '[]',
            source_paths_json TEXT NOT NULL,
            retrieval_fields_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """)
        connection.execute(f"""
        CREATE TABLE IF NOT EXISTS {RETRIEVAL_CHUNKS_COLLECTION} (
            id TEXT PRIMARY KEY,
            source_memory_id TEXT NOT NULL,
            source_field_name TEXT NOT NULL,
            source_field_value_text TEXT NOT NULL,
            source_field_value_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_conversations_order ON conversations(updated_at, created_at, id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_facts_order ON facts(updated_at, created_at, id)"
        )
        connection.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{RETRIEVAL_CHUNKS_COLLECTION}_source_memory_id ON {RETRIEVAL_CHUNKS_COLLECTION}(source_memory_id)"
        )
        connection.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{RETRIEVAL_CHUNKS_COLLECTION}_source_field_name ON {RETRIEVAL_CHUNKS_COLLECTION}(source_field_name)"
        )
        connection.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{RETRIEVAL_CHUNKS_COLLECTION}_memory_and_field ON {RETRIEVAL_CHUNKS_COLLECTION}(source_memory_id, source_field_name)"
        )
        connection.execute(f"DROP VIEW IF EXISTS {PUBLIC_MEMORY_VIEW}")
        connection.execute(f"""
        CREATE VIEW {PUBLIC_MEMORY_VIEW} AS
        SELECT
            id AS id,
            'conversation' AS memory_kind,
            title AS title,
            short_summary AS short_summary,
            '' AS content,
            raw_dialogue AS raw_dialogue,
            reference_doc_path AS reference_doc_path,
            created_at AS created_at,
            updated_at AS updated_at,
            '' AS source_memory_id,
            '' AS source_field_name,
            tags_json AS tags_json,
            '[]' AS links_json,
            source_paths_json AS source_paths_json,
            retrieval_fields_json AS retrieval_fields_json,
            '' AS source_field_value_text,
            '' AS source_field_value_json
        FROM conversations
        UNION ALL
        SELECT
            id AS id,
            'fact' AS memory_kind,
            title AS title,
            short_summary AS short_summary,
            content AS content,
            '' AS raw_dialogue,
            reference_doc_path AS reference_doc_path,
            created_at AS created_at,
            updated_at AS updated_at,
            '' AS source_memory_id,
            '' AS source_field_name,
            tags_json AS tags_json,
            links_json AS links_json,
            source_paths_json AS source_paths_json,
            retrieval_fields_json AS retrieval_fields_json,
            '' AS source_field_value_text,
            '' AS source_field_value_json
        FROM facts
        """)
        connection.execute(f"DROP VIEW IF EXISTS {ALL_MEMORY_VIEW}")
        connection.execute(f"""
        CREATE VIEW {ALL_MEMORY_VIEW} AS
        SELECT
            id,
            memory_kind,
            title,
            short_summary,
            content,
            raw_dialogue,
            reference_doc_path,
            created_at,
            updated_at,
            source_memory_id,
            source_field_name,
            tags_json,
            links_json,
            source_paths_json,
            retrieval_fields_json,
            source_field_value_text,
            source_field_value_json
        FROM {PUBLIC_MEMORY_VIEW}
        UNION ALL
        SELECT
            id AS id,
            'field_record' AS memory_kind,
            '' AS title,
            '' AS short_summary,
            '' AS content,
            '' AS raw_dialogue,
            '' AS reference_doc_path,
            created_at AS created_at,
            updated_at AS updated_at,
            source_memory_id AS source_memory_id,
            source_field_name AS source_field_name,
            '[]' AS tags_json,
            '[]' AS links_json,
            '[]' AS source_paths_json,
            json_array(source_field_name) AS retrieval_fields_json,
            source_field_value_text AS source_field_value_text,
            source_field_value_json AS source_field_value_json
        FROM {RETRIEVAL_CHUNKS_COLLECTION}
        """)

    def initialize_sqlite_schema(self, connection: sqlite3.Connection) -> None:
        current_schema_version = self.ensure_supported_sqlite_schema_version(
            connection, allowed_versions={0, 5, self.schema_version}
        )
        if current_schema_version == 5:
            fact_columns = {row[1] for row in connection.execute("PRAGMA table_info(facts)").fetchall()}
            if "links_json" not in fact_columns:
                connection.execute("ALTER TABLE facts ADD COLUMN links_json TEXT NOT NULL DEFAULT '[]'")
        self.create_split_sqlite_schema_objects(connection)
        if current_schema_version != self.schema_version:
            connection.execute(f"PRAGMA user_version = {self.schema_version}")

    def upsert_public_memory_details(
        self, entries: list[dict[str, Any]], connection: sqlite3.Connection
    ) -> None:
        if not entries:
            return
        conversation_rows = []
        fact_rows = []
        for entry in entries:
            memory_kind = str(entry.get("memory_kind") or "").strip()
            if memory_kind == "conversation":
                conversation_rows.append(self.build_sqlite_entry_row(entry))
            elif memory_kind == "fact":
                fact_rows.append(self.build_sqlite_entry_row(entry))
            else:
                raise RuntimeError(f"Unsupported public memory_kind for detail upsert: {memory_kind}")
        if conversation_rows:
            connection.executemany(
                """
            INSERT OR REPLACE INTO conversations (
                id, title, short_summary, raw_dialogue, reference_doc_path,
                tags_json, source_paths_json, retrieval_fields_json, created_at, updated_at
            ) VALUES (
                :id, :title, :short_summary, :raw_dialogue, :reference_doc_path,
                :tags_json, :source_paths_json, :retrieval_fields_json, :created_at, :updated_at
            )
            """,
                conversation_rows,
            )
        if fact_rows:
            connection.executemany(
                """
            INSERT OR REPLACE INTO facts (
                id, title, short_summary, content, reference_doc_path,
                tags_json, links_json, source_paths_json, retrieval_fields_json, created_at, updated_at
            ) VALUES (
                :id, :title, :short_summary, :content, :reference_doc_path,
                :tags_json, :links_json, :source_paths_json, :retrieval_fields_json, :created_at, :updated_at
            )
            """,
                fact_rows,
            )

    def upsert_field_record_rows(self, entries: list[dict[str, Any]], connection: sqlite3.Connection) -> None:
        if not entries:
            return
        connection.executemany(
            f"""
        INSERT OR REPLACE INTO {RETRIEVAL_CHUNKS_COLLECTION} (
            id, source_memory_id, source_field_name, source_field_value_text, source_field_value_json, created_at, updated_at
        ) VALUES (
            :id, :source_memory_id, :source_field_name, :source_field_value_text,
            :source_field_value_json, :created_at, :updated_at
        )
        """,
            [self.build_sqlite_entry_row(entry) for entry in entries],
        )

    def fetch_public_memory_entries_by_ids(
        self, record_ids: list[str], connection: sqlite3.Connection | None = None
    ) -> list[dict[str, Any]]:
        normalized_ids = self.policy.normalize_record_ids(record_ids)
        if not normalized_ids:
            return []
        placeholders = ",".join("?" for _ in normalized_ids)
        owned_connection = connection is None
        if owned_connection:
            self.ensure_sqlite_store_ready()
        db = connection or self.get_sqlite_connection()
        try:
            rows = db.execute(
                f"SELECT {', '.join(SQLITE_ENTRY_COLUMNS)}, source_field_value_text, source_field_value_json FROM {PUBLIC_MEMORY_VIEW} WHERE id IN ({placeholders})",
                normalized_ids,
            ).fetchall()
        finally:
            if owned_connection:
                db.close()
        entry_map = {
            str(entry.get("id") or "").strip(): entry
            for entry in (self.build_entry_from_sqlite_row(row) for row in rows)
        }
        return [entry_map[record_id] for record_id in normalized_ids if record_id in entry_map]

    def resolve_memory_kind_from_record_id(self, record_id: str) -> str | None:
        normalized_record_id = str(record_id or "").strip()
        for id_prefix, memory_kind in DETAIL_MEMORY_KIND_BY_ID_PREFIX:
            if normalized_record_id.startswith(id_prefix):
                return memory_kind
        return None

    def fetch_detail_records_by_ids(self, record_ids: list[str]) -> list[dict[str, Any]]:
        self.ensure_sqlite_store_ready()
        normalized_ids = self.policy.normalize_record_ids(record_ids)
        if not normalized_ids:
            return []
        field_record_ids = [record_id for record_id in normalized_ids if record_id.startswith("fmem-")]
        if field_record_ids:
            raise ValueError(
                f"field_record is an internal index asset and cannot be read directly: {field_record_ids[0]}"
            )
        memory_kind_by_id = {
            record_id: self.resolve_memory_kind_from_record_id(record_id) for record_id in normalized_ids
        }
        ids_by_memory_kind: dict[str, list[str]] = {
            memory_kind: [] for memory_kind in DETAIL_TABLE_BY_MEMORY_KIND
        }
        for record_id, resolved_kind in memory_kind_by_id.items():
            if resolved_kind is not None and resolved_kind in ids_by_memory_kind:
                ids_by_memory_kind[resolved_kind].append(record_id)
            else:
                for kind_ids in ids_by_memory_kind.values():
                    kind_ids.append(record_id)
        detail_record_map: dict[str, dict[str, Any]] = {}
        with closing(self.get_sqlite_connection()) as connection:
            for memory_kind, ids_for_kind in ids_by_memory_kind.items():
                if not ids_for_kind:
                    continue
                table_name = DETAIL_TABLE_BY_MEMORY_KIND[memory_kind]
                detail_columns = DETAIL_COLUMNS_BY_MEMORY_KIND[memory_kind]
                selected_detail_columns = ", ".join(column_name for column_name in detail_columns)
                placeholders = ",".join("?" for _ in ids_for_kind)
                rows = connection.execute(
                    f"""
                SELECT
                    id,
                    '{memory_kind}' AS memory_kind,
                    created_at,
                    updated_at,
                    {selected_detail_columns}
                FROM {table_name}
                WHERE id IN ({placeholders})
                """,
                    ids_for_kind,
                ).fetchall()
                for row in rows:
                    detail_record = self.build_detail_record_from_sqlite_row(row)
                    detail_record_map[detail_record["id"]] = detail_record
        return [
            detail_record_map[record_id] for record_id in normalized_ids if record_id in detail_record_map
        ]

    def fetch_field_record_entries_by_ids(
        self, record_ids: list[str], connection: sqlite3.Connection | None = None
    ) -> list[dict[str, Any]]:
        normalized_ids = self.policy.normalize_record_ids(record_ids)
        if not normalized_ids:
            return []
        placeholders = ",".join("?" for _ in normalized_ids)
        owned_connection = connection is None
        if owned_connection:
            self.ensure_sqlite_store_ready()
        db = connection or self.get_sqlite_connection()
        try:
            rows = db.execute(
                f"""
            SELECT
                id,
                'field_record' AS memory_kind,
                '' AS title,
                '' AS short_summary,
                '' AS content,
                '' AS raw_dialogue,
                '' AS reference_doc_path,
                created_at,
                updated_at,
                source_memory_id,
                source_field_name,
                '[]' AS tags_json,
                '[]' AS links_json,
                '[]' AS source_paths_json,
                json_array(source_field_name) AS retrieval_fields_json,
                source_field_value_text,
                source_field_value_json
            FROM {RETRIEVAL_CHUNKS_COLLECTION}
            WHERE id IN ({placeholders})
            """,
                normalized_ids,
            ).fetchall()
        finally:
            if owned_connection:
                db.close()
        entry_map = {
            str(entry.get("id") or "").strip(): entry
            for entry in (self.build_entry_from_sqlite_row(row) for row in rows)
        }
        return [entry_map[record_id] for record_id in normalized_ids if record_id in entry_map]

    def upsert_store_entries(
        self, entries: list[dict[str, Any]], connection: sqlite3.Connection | None = None
    ) -> None:
        if not entries:
            return
        owned_connection = connection is None
        if owned_connection:
            self.ensure_sqlite_store_ready()
        db = connection or self.get_sqlite_connection()
        try:
            public_entries = [entry for entry in entries if not self.policy.is_field_record_entry(entry)]
            field_entries = [entry for entry in entries if self.policy.is_field_record_entry(entry)]
            if public_entries:
                self.upsert_public_memory_details(public_entries, connection=db)
            if field_entries:
                self.upsert_field_record_rows(field_entries, connection=db)
            if owned_connection:
                db.commit()
        finally:
            if owned_connection:
                db.close()

    def delete_store_entries_by_ids(
        self, record_ids: list[str], connection: sqlite3.Connection | None = None
    ) -> None:
        normalized_ids = self.policy.normalize_record_ids(record_ids)
        if not normalized_ids:
            return
        placeholders = ",".join("?" for _ in normalized_ids)
        owned_connection = connection is None
        if owned_connection:
            self.ensure_sqlite_store_ready()
        db = connection or self.get_sqlite_connection()
        try:
            for table_name in DETAIL_TABLE_BY_MEMORY_KIND.values():
                db.execute(f"DELETE FROM {table_name} WHERE id IN ({placeholders})", normalized_ids)
            if owned_connection:
                db.commit()
        finally:
            if owned_connection:
                db.close()

    def delete_field_records_by_source_ids(
        self, source_ids: list[str], connection: sqlite3.Connection | None = None
    ) -> None:
        normalized_source_ids = self.policy.normalize_record_ids(source_ids)
        placeholders = ",".join("?" for _ in normalized_source_ids)
        owned_connection = connection is None
        if owned_connection:
            self.ensure_sqlite_store_ready()
        db = connection or self.get_sqlite_connection()
        try:
            db.execute(
                f"""
            DELETE FROM {RETRIEVAL_CHUNKS_COLLECTION}
            WHERE source_memory_id IN ({placeholders})
            """,
                normalized_source_ids,
            )
            if owned_connection:
                db.commit()
        finally:
            if owned_connection:
                db.close()

    def delete_field_records_by_source_and_fields(
        self,
        source_memory_id: str,
        field_names: list[str] | tuple[str, ...] | set[str],
        connection: sqlite3.Connection | None = None,
    ) -> None:
        normalized_source_memory_id = str(source_memory_id or "").strip()
        normalized_field_name_set = {
            str(field_name or "").strip()
            for field_name in field_names
            if str(field_name or "").strip() in self.policy.supported_field_names
        }
        normalized_field_names = [
            field_name
            for field_name in self.policy.supported_field_names
            if field_name in normalized_field_name_set
        ]
        if not normalized_source_memory_id or not normalized_field_names:
            return
        placeholders = ",".join("?" for _ in normalized_field_names)
        owned_connection = connection is None
        if owned_connection:
            self.ensure_sqlite_store_ready()
        db = connection or self.get_sqlite_connection()
        try:
            db.execute(
                f"""
            DELETE FROM {RETRIEVAL_CHUNKS_COLLECTION}
            WHERE source_memory_id = ?
              AND source_field_name IN ({placeholders})
            """,
                [normalized_source_memory_id, *normalized_field_names],
            )
            if owned_connection:
                db.commit()
        finally:
            if owned_connection:
                db.close()

    def fetch_field_record_ids_by_source_and_fields(
        self,
        source_memory_id: str,
        field_names: list[str] | tuple[str, ...] | set[str],
        connection: sqlite3.Connection,
    ) -> list[str]:
        normalized_source_memory_id = str(source_memory_id or "").strip()
        normalized_field_names = [
            field_name
            for field_name in self.policy.supported_field_names
            if field_name in {str(item or "").strip() for item in field_names}
        ]
        if not normalized_source_memory_id or not normalized_field_names:
            return []
        placeholders = ",".join("?" for _ in normalized_field_names)
        rows = connection.execute(
            f"""
        SELECT id
        FROM {RETRIEVAL_CHUNKS_COLLECTION}
        WHERE source_memory_id = ?
          AND source_field_name IN ({placeholders})
        ORDER BY id
        """,
            [normalized_source_memory_id, *normalized_field_names],
        ).fetchall()
        return [str(row["id"] or "").strip() for row in rows if str(row["id"] or "").strip()]

    def fetch_store_entries_by_ids(self, record_ids: list[str]) -> list[dict[str, Any]]:
        self.ensure_sqlite_store_ready()
        normalized_ids = self.policy.normalize_record_ids(record_ids)
        if not normalized_ids:
            return []
        public_entries = self.fetch_public_memory_entries_by_ids(normalized_ids)
        field_entries = self.fetch_field_record_entries_by_ids(normalized_ids)
        entry_map = {str(entry.get("id") or "").strip(): entry for entry in [*public_entries, *field_entries]}
        return [entry_map[record_id] for record_id in normalized_ids if record_id in entry_map]

    def fetch_store_entry_by_id(self, record_id: str) -> dict[str, Any] | None:
        self.ensure_sqlite_store_ready()
        normalized_record_id = str(record_id or "").strip()
        if not normalized_record_id:
            return None
        fetched_entries = self.fetch_store_entries_by_ids([normalized_record_id])
        return fetched_entries[0] if fetched_entries else None

    def fetch_entry_family_by_source_ids(self, source_ids: set[str]) -> list[dict[str, Any]]:
        self.ensure_sqlite_store_ready()
        normalized_source_ids = [
            str(source_id or "").strip() for source_id in sorted(source_ids) if str(source_id or "").strip()
        ]
        if not normalized_source_ids:
            return []
        placeholders = ",".join("?" for _ in normalized_source_ids)
        public_entries = self.fetch_public_memory_entries_by_ids(normalized_source_ids)
        with closing(self.get_sqlite_connection()) as connection:
            field_rows = connection.execute(
                f"""
            SELECT
                id,
                'field_record' AS memory_kind,
                '' AS title,
                '' AS short_summary,
                '' AS content,
                '' AS raw_dialogue,
                '' AS reference_doc_path,
                created_at,
                updated_at,
                source_memory_id,
                source_field_name,
                '[]' AS tags_json,
                '[]' AS links_json,
                '[]' AS source_paths_json,
                json_array(source_field_name) AS retrieval_fields_json,
                source_field_value_text,
                source_field_value_json
            FROM {RETRIEVAL_CHUNKS_COLLECTION}
            WHERE source_memory_id IN ({placeholders})
            ORDER BY {SQLITE_ENTRY_ORDER_BY}
            """,
                normalized_source_ids,
            ).fetchall()
        family_entries = [*public_entries, *(self.build_entry_from_sqlite_row(row) for row in field_rows)]
        return self.policy.sort_entries(family_entries)

    def fetch_ordered_store_entry_ids(self) -> list[str]:
        ordered_ids: list[str] = []
        for batch in self.iter_index_entries_in_batches():
            ordered_ids.extend(
                entry_id for entry_id, _, _ in self.policy.build_indexable_entry_payloads(batch)
            )
        return ordered_ids

    def count_public_store_entries(self) -> int:
        self.ensure_sqlite_store_ready()
        with closing(self.get_sqlite_connection()) as connection:
            row = connection.execute(
                "SELECT (SELECT COUNT(1) FROM conversations) + (SELECT COUNT(1) FROM facts) AS count_value"
            ).fetchone()
        return int(row["count_value"] or 0) if row is not None else 0

    def fetch_public_timeline_summary_entries(self, limit: int = 3) -> list[dict[str, Any]]:
        self.ensure_sqlite_store_ready()
        columns = ("id", "memory_kind", "created_at", "updated_at", "title")
        with closing(self.get_sqlite_connection()) as connection:
            rows = connection.execute(
                f"SELECT * FROM ({self._light_public_query(columns)}) ORDER BY {SQLITE_ENTRY_ORDER_BY} LIMIT ?",
                (max(0, int(limit or 0)),),
            ).fetchall()
        return [self.build_entry_from_sqlite_row(row, include_dialogue=False) for row in rows]

    def iter_store_entries_in_batches(self, batch_size: int = SQLITE_REBUILD_BATCH_SIZE) -> Any:
        self.ensure_sqlite_store_ready()
        offset = 0
        resolved_batch_size = max(1, int(batch_size or SQLITE_REBUILD_BATCH_SIZE))
        while True:
            with closing(self.get_sqlite_connection()) as connection:
                rows = connection.execute(
                    f"""
                SELECT {", ".join(SQLITE_ENTRY_COLUMNS)}, source_field_value_text, source_field_value_json
                FROM {ALL_MEMORY_VIEW}
                ORDER BY {SQLITE_ENTRY_ORDER_BY}
                LIMIT ? OFFSET ?
                """,
                    (resolved_batch_size, offset),
                ).fetchall()
            if not rows:
                return
            yield [self.build_entry_from_sqlite_row(row) for row in rows]
            offset += resolved_batch_size

    def iter_public_entries_for_timeline(
        self, batch_size: int = SQLITE_REBUILD_BATCH_SIZE
    ) -> Iterator[list[dict[str, Any]]]:
        self.ensure_sqlite_store_ready()
        offset = 0
        size = max(1, int(batch_size or SQLITE_REBUILD_BATCH_SIZE))
        columns = (
            "id",
            "memory_kind",
            "created_at",
            "updated_at",
            "title",
            "short_summary",
            "reference_doc_path",
            "tags_json",
            "source_paths_json",
        )
        while True:
            with closing(self.get_sqlite_connection()) as connection:
                rows = connection.execute(
                    f"SELECT * FROM ({self._light_public_query(columns)}) ORDER BY {SQLITE_ENTRY_ORDER_BY} LIMIT ? OFFSET ?",
                    (size, offset),
                ).fetchall()
            if not rows:
                return
            yield [self.build_entry_from_sqlite_row(row, include_dialogue=False) for row in rows]
            offset += size

    def ensure_sqlite_store_ready(self) -> None:
        with self.init_lock, closing(self.get_sqlite_connection()) as connection:
            self.initialize_sqlite_schema(connection)
            connection.commit()
