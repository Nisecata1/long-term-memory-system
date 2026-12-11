"""底层运行时门面模块。

负责显式加载/刷新 ``RuntimeConfig``、持有当前活跃存储连接工厂，并将
配置、锁、记录规范化、时间线渲染、向量编码与 FAISS 索引重建模块统一导出给
应用层与测试用例。
"""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Any

from dialogue_records import (
    SourcePathListInput,
    TagListInput,
    build_chat_dialogue_field_record_entries,
    build_chat_dialogue_field_record_entry,
    build_dialogue_context,
    build_dialogue_field_record_id,
    build_fallback_tags,
    build_field_record_entries,
    build_field_record_entry_for_field,
    build_field_record_id,
    build_indexable_entry_payloads,
    build_one_hot_field_record_entry,
    build_payload,
    build_retrieval_fields,
    build_retrieval_text,
    build_short_summary,
    build_store_entry_map,
    build_update_candidate_record,
    coerce_source_path_list_input,
    coerce_tag_list_input,
    collapse_text,
    extract_tag_candidates,
    generate_memory_id,
    get_field_record_candidate_fields_for_memory_kind,
    get_retrieval_field_candidates_for_memory_kind,
    get_update_allowed_fields_for_memory_kind,
    is_field_record_entry,
    list_public_entries,
    normalize_field_record_field_value,
    normalize_json_metadata,
    normalize_list,
    normalize_memory_kind,
    normalize_raw_dialogue,
    normalize_record_ids,
    normalize_source_paths,
    normalize_store_entry,
    normalize_text_block,
    plan_field_record_delta,
    preview_text,
    resolve_embedding_model_max_tokens,
    resolve_field_record_value,
    resolve_message_top_k,
    resolve_record_timestamp,
    resolve_reference_doc_path,
    save_fieldRecord,
    select_matched_messages,
    split_dialogue_message_content,
    synchronize_field_records,
    try_parse_json_string_list,
    validate_update_changes,
    validate_update_changes_for_entry,
)
from embedding_utils import l2_normalize, release_cuda_cache
from memory_store import (
    ALL_MEMORY_VIEW,
    DETAIL_COLUMNS_BY_MEMORY_KIND,
    DETAIL_MEMORY_KIND_BY_ID_PREFIX,
    DETAIL_TABLE_BY_MEMORY_KIND,
    PUBLIC_MEMORY_VIEW,
    SQLITE_CONVERSATION_DETAIL_COLUMNS,
    SQLITE_ENTRY_COLUMNS,
    SQLITE_ENTRY_ORDER_BY,
    SQLITE_FIELD_RECORD_COLUMNS,
    SQLITE_REBUILD_BATCH_SIZE,
    SQLITE_REGISTRY_COLUMNS,
    SQLITE_SCHEMA_VERSION,
    MemoryStore,
    SQLiteMemoryStore,
    StorePolicy,
    StoreTransaction,
    unwrap_connection,
)
from process_locking import (
    cross_process_write_lock,
    is_process_alive,
    is_write_lock_held,
    now_iso,
    serialized_write,
    write_embeddings_atomic,
    write_json_atomic,
    write_text_atomic,
)
from process_locking import ensure_memory_dir as _ensure_memory_dir
from runtime_config import (
    BACKGROUND_REBUILD_MODE,
    CHAT_DIALOGUE_ROLES,
    CHAT_DIALOGUE_SCHEMA_VERSION,
    CONFIG_DIR,
    CONVERSATION_DIALOGUE_FIELD_NAME,
    FIELD_RECORD_CANDIDATE_FIELDS,
    INTERNAL_MEMORY_KIND_VALUES,
    MATCHED_FIELDS_LIMIT,
    PUBLIC_MEMORY_KIND_VALUES,
    REBUILD_STALE_GRACE_SECONDS,
    SUPPORTED_FIELD_RECORD_SOURCE_FIELDS,
    UPDATE_ALLOWED_FIELDS,
    UPDATE_LIST_FIELDS,
    UPDATE_NULL_CLEARABLE_FIELDS,
    UPDATE_SYSTEM_FIELDS,
    MemoryKind,
    RuntimeConfig,
    StoredMemoryKind,
    default_config_path,
    parse_dialogue_return_config,
)
from runtime_config import load_project_config as _load_project_config
from runtime_config import parse_min_similarity as _parse_min_similarity
from runtime_config import resolve_configured_path as _resolve_configured_path
from runtime_config import validate_project_config as _validate_project_config
from timeline_renderer import (
    build_timeline_markdown,
    build_timeline_markdown_from_batches,
    sort_entries,
    store_location_label,
)
from vector_encoder import (
    EMBED_MAX_BATCH_CHARS,
    EMBED_MAX_BATCH_SIZE,
    build_embedding_model_fingerprint,
    encode_texts,
    get_embedder,
    get_embedding_tokenizer,
    resolve_embed_device,
    resolve_embed_model_path,
)
from vector_index import (
    build_background_rebuild_notice,
    build_rebuild_state_snapshot,
    collect_missing_indexable_payloads,
    ensure_write_operations_allowed,
    launch_background_full_rebuild,
    load_current_index_stats,
    load_rebuild_state,
    load_reusable_embedding_cache,
    load_reusable_embedding_cache_with_reason,
    rebuild_committed_index,
    rebuild_index_from_embeddings,
    rebuild_snapshot_is_stale,
    rebuild_vector_index,
    regenerate_all_field_records_for_current_policy,
    run_background_full_rebuild,
    update_store_and_rebuild,
    write_rebuild_state,
    write_vector_meta,
)

CURRENT_DIR = Path(__file__).resolve().parent

__all__ = [
    "ALL_MEMORY_VIEW",
    "AI_MEMORY_DIR",
    "BACKGROUND_REBUILD_MODE",
    "CHAT_DIALOGUE_ROLES",
    "CHAT_DIALOGUE_SCHEMA_VERSION",
    "CONFIG_DIR",
    "CONFIG_PATH",
    "CONVERSATION_CHUNK_MAX_TOKENS",
    "CONVERSATION_CHUNK_OVERLAP_TOKENS",
    "CONVERSATION_DIALOGUE_FIELD_NAME",
    "CURRENT_DIR",
    "DATA_DIR",
    "DETAIL_COLUMNS_BY_MEMORY_KIND",
    "DETAIL_MEMORY_KIND_BY_ID_PREFIX",
    "DETAIL_TABLE_BY_MEMORY_KIND",
    "EMBEDDINGS_PATH",
    "EMBED_DEVICE",
    "EMBED_MAX_BATCH_CHARS",
    "EMBED_MAX_BATCH_SIZE",
    "EMBED_MODEL_PATH",
    "FIELD_LABELS",
    "FIELD_RECORD_CANDIDATE_FIELDS",
    "FIELD_RECORD_DERIVATION_SIGNATURE",
    "INDEX_PATH",
    "INTERNAL_MEMORY_KIND_VALUES",
    "MATCHED_FIELDS_LIMIT",
    "MAX_TOP_K",
    "MEMORY_KIND_VALUES",
    "MESSAGE_SCORE_GAP",
    "MESSAGE_TOP_K",
    "META_PATH",
    "MemoryKind",
    "MemoryStore",
    "PROJECT_CONFIG",
    "PUBLIC_MEMORY_KIND_VALUES",
    "PUBLIC_MEMORY_VIEW",
    "REBUILD_STALE_GRACE_SECONDS",
    "REBUILD_STATE_PATH",
    "RETRIEVAL_FIELD_CANDIDATES",
    "RETRIEVAL_FIELD_SIGNATURE",
    "RETURN_MESSAGE_NUM",
    "RUNTIME_CONFIG",
    "RuntimeConfig",
    "SEARCH_MIN_SIMILARITY",
    "SEARCH_RESULT_FIELDS",
    "SERVER_NAME",
    "SHORT_SUMMARY_MAX_LENGTH",
    "SQLITE_CONVERSATION_DETAIL_COLUMNS",
    "SQLITE_ENTRY_COLUMNS",
    "SQLITE_ENTRY_ORDER_BY",
    "SQLITE_FIELD_RECORD_COLUMNS",
    "SQLITE_PATH",
    "SQLITE_REBUILD_BATCH_SIZE",
    "SQLITE_REGISTRY_COLUMNS",
    "SQLITE_SCHEMA_VERSION",
    "STORAGE_BACKEND",
    "SUPPORTED_FIELD_RECORD_SOURCE_FIELDS",
    "SourcePathListInput",
    "StoredMemoryKind",
    "TAG_FALLBACK_LIMIT",
    "TIMELINE_PATH",
    "TagListInput",
    "UPDATE_ALLOWED_FIELDS",
    "UPDATE_LIST_FIELDS",
    "UPDATE_NULL_CLEARABLE_FIELDS",
    "UPDATE_SYSTEM_FIELDS",
    "WAL_DIR",
    "WRITE_LOCK_PATH",
    "build_background_rebuild_notice",
    "build_chat_dialogue_field_record_entries",
    "build_chat_dialogue_field_record_entry",
    "build_detail_record_from_sqlite_row",
    "build_dialogue_context",
    "build_dialogue_field_record_id",
    "build_embedding_model_fingerprint",
    "build_entry_from_sqlite_row",
    "build_fallback_tags",
    "build_field_record_entries",
    "build_field_record_entry_for_field",
    "build_field_record_id",
    "build_indexable_entry_payloads",
    "build_one_hot_field_record_entry",
    "build_payload",
    "build_rebuild_state_snapshot",
    "build_retrieval_fields",
    "build_retrieval_text",
    "build_short_summary",
    "build_sqlite_entry_row",
    "build_store_entry_map",
    "build_timeline_markdown",
    "build_timeline_markdown_from_batches",
    "build_update_candidate_record",
    "coerce_source_path_list_input",
    "coerce_tag_list_input",
    "collapse_text",
    "collect_missing_indexable_payloads",
    "configure_runtime",
    "count_public_store_entries",
    "create_split_sqlite_schema_objects",
    "cross_process_write_lock",
    "delete_field_records_by_source_and_fields",
    "delete_field_records_by_source_ids",
    "delete_store_entries_by_ids",
    "dump_field_record_value_json",
    "dump_json_string_list",
    "dump_raw_dialogue",
    "encode_texts",
    "ensure_memory_dir",
    "ensure_sqlite_store_ready",
    "ensure_store_ready",
    "ensure_supported_sqlite_schema_version",
    "ensure_write_operations_allowed",
    "extract_tag_candidates",
    "fetch_detail_records_by_ids",
    "fetch_entry_family_by_source_ids",
    "fetch_field_record_entries_by_ids",
    "fetch_field_record_ids_by_source_and_fields",
    "fetch_ordered_store_entry_ids",
    "fetch_public_memory_entries_by_ids",
    "fetch_public_timeline_summary_entries",
    "fetch_search_entries_by_ids",
    "fetch_search_parents_by_ids",
    "fetch_store_entries_by_ids",
    "fetch_store_entry_by_id",
    "generate_memory_id",
    "get_embedder",
    "get_embedding_tokenizer",
    "get_field_record_candidate_fields_for_memory_kind",
    "get_memory_store",
    "get_retrieval_field_candidates_for_memory_kind",
    "get_sqlite_connection",
    "get_update_allowed_fields_for_memory_kind",
    "initialize_sqlite_schema",
    "is_field_record_entry",
    "is_process_alive",
    "is_write_lock_held",
    "iter_index_entries_in_batches",
    "iter_public_entries_for_timeline",
    "iter_store_entries_in_batches",
    "l2_normalize",
    "launch_background_full_rebuild",
    "list_public_entries",
    "load_current_index_stats",
    "load_field_record_value_json",
    "load_json_string_list",
    "load_project_config",
    "load_raw_dialogue",
    "load_rebuild_state",
    "load_reusable_embedding_cache",
    "load_reusable_embedding_cache_with_reason",
    "load_store",
    "normalize_field_record_field_value",
    "normalize_json_metadata",
    "normalize_list",
    "normalize_memory_kind",
    "normalize_raw_dialogue",
    "normalize_record_ids",
    "normalize_source_paths",
    "normalize_store_entry",
    "normalize_text_block",
    "now_iso",
    "os",
    "parse_dialogue_return_config",
    "parse_min_similarity",
    "plan_field_record_delta",
    "preview_text",
    "rebuild_committed_index",
    "rebuild_index_from_embeddings",
    "rebuild_snapshot_is_stale",
    "rebuild_vector_index",
    "regenerate_all_field_records_for_current_policy",
    "release_cuda_cache",
    "render_field_record_value_text",
    "resolve_configured_path",
    "resolve_embed_device",
    "resolve_embed_model_path",
    "resolve_embedding_model_max_tokens",
    "resolve_field_record_value",
    "resolve_memory_kind_from_record_id",
    "resolve_message_top_k",
    "resolve_record_timestamp",
    "resolve_reference_doc_path",
    "run_background_full_rebuild",
    "save_fieldRecord",
    "select_matched_messages",
    "serialized_write",
    "sort_entries",
    "split_dialogue_message_content",
    "store_location_label",
    "synchronize_field_records",
    "try_parse_json_string_list",
    "update_store_and_rebuild",
    "upsert_field_record_rows",
    "upsert_memory_registry",
    "upsert_public_memory_details",
    "upsert_store_entries",
    "validate_project_config",
    "validate_update_changes",
    "validate_update_changes_for_entry",
    "write_embeddings_atomic",
    "write_json_atomic",
    "write_rebuild_state",
    "write_text_atomic",
    "write_vector_meta",
]

CURRENT_DIR = Path(__file__).resolve().parent

CONFIG_PATH: Path = default_config_path()

_BACKGROUND_REBUILD_LOCK = threading.Lock()
_BACKGROUND_REBUILD_THREAD: threading.Thread | None = None
_SQLITE_INIT_LOCK = threading.Lock()
_MONGO_STORES: dict[tuple[str, str], Any] = {}

RUNTIME_CONFIG: RuntimeConfig
PROJECT_CONFIG: dict[str, Any]
SERVER_NAME: str
AI_MEMORY_DIR: Path
DATA_DIR: Path
TIMELINE_PATH: Path
EMBEDDINGS_PATH: Path
INDEX_PATH: Path
META_PATH: Path
WAL_DIR: Path
REBUILD_STATE_PATH: Path
WRITE_LOCK_PATH: Path
EMBED_MODEL_PATH: Path
EMBED_DEVICE: str
STORAGE_BACKEND: str
SQLITE_PATH: Path
MAX_TOP_K: int
SEARCH_MIN_SIMILARITY: float | None
MESSAGE_SCORE_GAP: float
RETURN_MESSAGE_NUM: int
MESSAGE_TOP_K: int
CONVERSATION_CHUNK_MAX_TOKENS: int
CONVERSATION_CHUNK_OVERLAP_TOKENS: int
TAG_FALLBACK_LIMIT: int
SHORT_SUMMARY_MAX_LENGTH: int
RETRIEVAL_FIELD_CANDIDATES: list[str]
RETRIEVAL_FIELD_SIGNATURE: str
FIELD_RECORD_DERIVATION_SIGNATURE: str
FIELD_LABELS: dict[str, str]
MEMORY_KIND_VALUES: set[str]
SEARCH_RESULT_FIELDS: tuple[str, ...]


def resolve_configured_path(path_value: str) -> Path:
    """Resolve a YAML path value relative to the project root."""
    return _resolve_configured_path(path_value, base_dir=CURRENT_DIR, config_path=CONFIG_PATH)


def parse_min_similarity(value: Any) -> float | None:
    """Validate ``search.min_similarity`` against the active ``CONFIG_PATH``."""
    return _parse_min_similarity(value, config_name=CONFIG_PATH.name)


def validate_project_config(raw_config: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a configuration dictionary against ``CONFIG_PATH``."""
    return _validate_project_config(raw_config, config_path=CONFIG_PATH, base_dir=CURRENT_DIR)


def load_project_config() -> dict[str, Any]:
    """Load and validate YAML configuration from ``CONFIG_PATH``."""
    return _load_project_config(CONFIG_PATH, base_dir=CURRENT_DIR)


def _sync_service_module(runtime: RuntimeConfig) -> None:
    """Propagate refreshed runtime attributes into ``memory_service`` when loaded."""
    service_mod = sys.modules.get("memory_service")
    if service_mod is None:
        return
    sync_fields = {
        "INDEX_PATH": runtime.values["index_path"],
        "META_PATH": runtime.values["meta_path"],
        "MAX_TOP_K": runtime.values["max_top_k"],
        "SEARCH_MIN_SIMILARITY": runtime.values["min_similarity"],
        "RETURN_MESSAGE_NUM": runtime.values["return_message_num"],
        "STORAGE_BACKEND": runtime.values["storage_backend"],
        "SEARCH_RESULT_FIELDS": runtime.values["search_result_fields"],
        "SERVER_NAME": runtime.values["server_name"],
        "RETRIEVAL_FIELD_SIGNATURE": runtime.retrieval_field_signature,
        "FIELD_RECORD_DERIVATION_SIGNATURE": runtime.field_record_derivation_signature,
    }
    for attr_name, attr_value in sync_fields.items():
        if hasattr(service_mod, attr_name):
            setattr(service_mod, attr_name, attr_value)


def configure_runtime(
    config_or_path: Path | str | dict[str, Any] | RuntimeConfig | None = None,
) -> RuntimeConfig:
    """Explicitly load and bind runtime configuration across ``server_utils``."""
    global CONFIG_PATH, RUNTIME_CONFIG, PROJECT_CONFIG
    global SERVER_NAME, AI_MEMORY_DIR, DATA_DIR, TIMELINE_PATH, EMBEDDINGS_PATH
    global INDEX_PATH, META_PATH, WAL_DIR, REBUILD_STATE_PATH, WRITE_LOCK_PATH
    global EMBED_MODEL_PATH, EMBED_DEVICE, STORAGE_BACKEND, SQLITE_PATH
    global MAX_TOP_K, SEARCH_MIN_SIMILARITY, MESSAGE_SCORE_GAP, RETURN_MESSAGE_NUM
    global MESSAGE_TOP_K, CONVERSATION_CHUNK_MAX_TOKENS, CONVERSATION_CHUNK_OVERLAP_TOKENS
    global TAG_FALLBACK_LIMIT, SHORT_SUMMARY_MAX_LENGTH
    global RETRIEVAL_FIELD_CANDIDATES, RETRIEVAL_FIELD_SIGNATURE
    global FIELD_RECORD_DERIVATION_SIGNATURE, FIELD_LABELS, MEMORY_KIND_VALUES, SEARCH_RESULT_FIELDS

    if isinstance(config_or_path, RuntimeConfig):
        runtime = config_or_path
    elif isinstance(config_or_path, dict):
        runtime = RuntimeConfig.from_dict(config_or_path, config_path=CONFIG_PATH, base_dir=CURRENT_DIR)
    else:
        target_path = Path(config_or_path).resolve() if config_or_path is not None else default_config_path()
        CONFIG_PATH = target_path
        runtime = RuntimeConfig.from_file(target_path)

    CONFIG_PATH = runtime.config_path
    RUNTIME_CONFIG = runtime
    PROJECT_CONFIG = runtime.values
    cfg = runtime.values

    SERVER_NAME = cfg["server_name"]
    AI_MEMORY_DIR = cfg["ai_memory_dir"]
    DATA_DIR = cfg["data_dir"]
    TIMELINE_PATH = cfg["timeline_path"]
    EMBEDDINGS_PATH = cfg["embeddings_path"]
    INDEX_PATH = cfg["index_path"]
    META_PATH = cfg["meta_path"]
    WAL_DIR = cfg["wal_dir"]
    REBUILD_STATE_PATH = runtime.rebuild_state_path
    WRITE_LOCK_PATH = runtime.write_lock_path
    EMBED_MODEL_PATH = cfg["embed_model_path"]
    EMBED_DEVICE = cfg["embed_device"]
    STORAGE_BACKEND = cfg["storage_backend"]
    SQLITE_PATH = cfg["sqlite_path"]

    MAX_TOP_K = cfg["max_top_k"]
    SEARCH_MIN_SIMILARITY = cfg["min_similarity"]
    MESSAGE_SCORE_GAP = cfg["message_score_gap"]
    RETURN_MESSAGE_NUM = cfg["return_message_num"]
    MESSAGE_TOP_K = cfg["message_top_k"]
    CONVERSATION_CHUNK_MAX_TOKENS = cfg["conversation_chunk_max_tokens"]
    CONVERSATION_CHUNK_OVERLAP_TOKENS = cfg["conversation_chunk_overlap_tokens"]
    TAG_FALLBACK_LIMIT = cfg["tag_fallback_limit"]
    SHORT_SUMMARY_MAX_LENGTH = cfg["short_summary_max_length"]
    RETRIEVAL_FIELD_CANDIDATES = cfg["retrieval_field_candidates"]
    RETRIEVAL_FIELD_SIGNATURE = runtime.retrieval_field_signature
    FIELD_RECORD_DERIVATION_SIGNATURE = runtime.field_record_derivation_signature
    FIELD_LABELS = cfg["field_labels"]
    MEMORY_KIND_VALUES = cfg["memory_kind_values"]
    SEARCH_RESULT_FIELDS = cfg["search_result_fields"]

    _sync_service_module(runtime)
    return runtime


def ensure_memory_dir() -> None:
    """Ensure active memory and data directories exist."""
    _ensure_memory_dir(ai_memory_dir=AI_MEMORY_DIR, data_dir=DATA_DIR, sqlite_path=SQLITE_PATH)


def get_memory_store() -> Any:
    """Return the configured primary storage adapter (MongoDB singleton or SQLite)."""
    from app_security import mongo_client_options, require_managed_runtime

    require_managed_runtime(PROJECT_CONFIG)
    policy = StorePolicy(
        normalize_list=normalize_list,
        normalize_raw_dialogue=normalize_raw_dialogue,
        normalize_record_ids=normalize_record_ids,
        build_short_summary=build_short_summary,
        collapse_text=collapse_text,
        sort_entries=sort_entries,
        build_indexable_entry_payloads=build_indexable_entry_payloads,
        is_field_record_entry=is_field_record_entry,
        supported_field_names=SUPPORTED_FIELD_RECORD_SOURCE_FIELDS,
    )
    if STORAGE_BACKEND == "mongodb":
        from mongo_store import MongoMemoryStore

        mongo_cfg = PROJECT_CONFIG["mongodb"]
        key = (mongo_cfg["uri"], mongo_cfg["database"])
        if key not in _MONGO_STORES:
            security_config = {"security": PROJECT_CONFIG["security"], "storage": {"mongodb": mongo_cfg}}
            _MONGO_STORES[key] = MongoMemoryStore(
                *key,
                policy,
                client_options=mongo_client_options(security_config),
            )
        return _MONGO_STORES[key]
    return SQLiteMemoryStore(
        SQLITE_PATH,
        policy,
        directories=(AI_MEMORY_DIR, DATA_DIR),
        init_lock=_SQLITE_INIT_LOCK,
        schema_version=SQLITE_SCHEMA_VERSION,
    )


def get_sqlite_connection() -> sqlite3.Connection:
    """Open a WAL-configured SQLite connection on the active store."""
    return get_memory_store().get_sqlite_connection()


def dump_json_string_list(values: list[str] | None) -> str:
    return str(get_memory_store().dump_json_string_list(values))


def load_json_string_list(value: Any) -> list[str]:
    return list(get_memory_store().load_json_string_list(value))


def dump_raw_dialogue(value: str | dict[str, Any] | None) -> str:
    return str(get_memory_store().dump_raw_dialogue(value))


def load_raw_dialogue(value: Any) -> str | dict[str, Any]:
    result: str | dict[str, Any] = get_memory_store().load_raw_dialogue(value)
    return result


def dump_field_record_value_json(field_value: str | list[str] | dict[str, Any]) -> str:
    return str(get_memory_store().dump_field_record_value_json(field_value))


def render_field_record_value_text(field_value: str | list[str] | dict[str, Any]) -> str:
    return str(get_memory_store().render_field_record_value_text(field_value))


def load_field_record_value_json(
    source_field_name: str,
    json_text: Any,
    fallback_text: Any,
) -> str | list[str] | dict[str, Any]:
    result: str | list[str] | dict[str, Any] = get_memory_store().load_field_record_value_json(
        source_field_name,
        json_text,
        fallback_text,
    )
    return result


def build_sqlite_entry_row(entry: dict[str, Any]) -> dict[str, Any]:
    row: dict[str, Any] = get_memory_store().build_sqlite_entry_row(entry)
    return row


def build_entry_from_sqlite_row(
    row: sqlite3.Row | dict[str, Any],
    *,
    include_dialogue: bool = True,
) -> dict[str, Any]:
    entry: dict[str, Any] = get_memory_store().build_entry_from_sqlite_row(
        row,
        include_dialogue=include_dialogue,
    )
    return entry


def ensure_supported_sqlite_schema_version(
    connection: sqlite3.Connection,
    allowed_versions: set[int] | list[int] | tuple[int, ...] | None = None,
) -> int:
    return int(
        get_memory_store().ensure_supported_sqlite_schema_version(
            unwrap_connection(connection),
            allowed_versions,
        )
    )


def create_split_sqlite_schema_objects(connection: sqlite3.Connection) -> None:
    get_memory_store().create_split_sqlite_schema_objects(unwrap_connection(connection))


def initialize_sqlite_schema(connection: sqlite3.Connection) -> None:
    get_memory_store().initialize_sqlite_schema(unwrap_connection(connection))


def upsert_memory_registry(entries: list[dict[str, Any]], connection: sqlite3.Connection) -> None:
    get_memory_store().upsert_memory_registry(entries, unwrap_connection(connection))


def upsert_public_memory_details(entries: list[dict[str, Any]], connection: sqlite3.Connection) -> None:
    get_memory_store().upsert_public_memory_details(entries, unwrap_connection(connection))


def upsert_field_record_rows(entries: list[dict[str, Any]], connection: sqlite3.Connection) -> None:
    get_memory_store().upsert_field_record_rows(entries, unwrap_connection(connection))


def fetch_public_memory_entries_by_ids(
    record_ids: list[str],
    connection: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = get_memory_store().fetch_public_memory_entries_by_ids(
        record_ids,
        unwrap_connection(connection),
    )
    return rows


def resolve_memory_kind_from_record_id(record_id: str) -> str | None:
    kind: str | None = get_memory_store().resolve_memory_kind_from_record_id(record_id)
    return kind


def build_detail_record_from_sqlite_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    record: dict[str, Any] = get_memory_store().build_detail_record_from_sqlite_row(row)
    return record


def fetch_detail_records_by_ids(record_ids: list[str]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = get_memory_store().fetch_detail_records_by_ids(record_ids)
    return records


def fetch_field_record_entries_by_ids(
    record_ids: list[str],
    connection: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = get_memory_store().fetch_field_record_entries_by_ids(
        record_ids,
        unwrap_connection(connection),
    )
    return entries


def upsert_store_entries(
    entries: list[dict[str, Any]],
    connection: sqlite3.Connection | StoreTransaction | None = None,
) -> None:
    get_memory_store().upsert_store_entries(entries, unwrap_connection(connection))


def delete_store_entries_by_ids(
    record_ids: list[str],
    connection: sqlite3.Connection | StoreTransaction | None = None,
) -> None:
    get_memory_store().delete_store_entries_by_ids(record_ids, unwrap_connection(connection))


def delete_field_records_by_source_ids(
    source_ids: list[str],
    connection: sqlite3.Connection | StoreTransaction | None = None,
) -> None:
    get_memory_store().delete_field_records_by_source_ids(source_ids, unwrap_connection(connection))


def delete_field_records_by_source_and_fields(
    source_memory_id: str,
    field_names: list[str] | tuple[str, ...] | set[str],
    connection: sqlite3.Connection | StoreTransaction | None = None,
) -> None:
    get_memory_store().delete_field_records_by_source_and_fields(
        source_memory_id,
        field_names,
        unwrap_connection(connection),
    )


def fetch_field_record_ids_by_source_and_fields(
    source_memory_id: str,
    field_names: list[str] | tuple[str, ...] | set[str],
    connection: sqlite3.Connection | StoreTransaction,
) -> list[str]:
    ids: list[str] = get_memory_store().fetch_field_record_ids_by_source_and_fields(
        source_memory_id,
        field_names,
        unwrap_connection(connection),
    )
    return ids


def fetch_store_entries_by_ids(record_ids: list[str]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = get_memory_store().fetch_store_entries_by_ids(record_ids)
    return entries


def fetch_search_entries_by_ids(record_ids: list[str]) -> list[dict[str, Any]]:
    """Read search metadata and field slices without loading complete dialogues."""
    entries: list[dict[str, Any]] = get_memory_store().fetch_search_entries_by_ids(record_ids)
    return entries


def fetch_search_parents_by_ids(record_ids: list[str]) -> list[dict[str, Any]]:
    parents: list[dict[str, Any]] = get_memory_store().fetch_search_parents_by_ids(record_ids)
    return parents


def iter_index_entries_in_batches(batch_size: int = SQLITE_REBUILD_BATCH_SIZE) -> Any:
    return get_memory_store().iter_index_entries_in_batches(batch_size)


def fetch_store_entry_by_id(record_id: str) -> dict[str, Any] | None:
    entry: dict[str, Any] | None = get_memory_store().fetch_store_entry_by_id(record_id)
    return entry


def fetch_entry_family_by_source_ids(source_ids: set[str]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = get_memory_store().fetch_entry_family_by_source_ids(source_ids)
    return entries


def fetch_ordered_store_entry_ids() -> list[str]:
    ids: list[str] = get_memory_store().fetch_ordered_store_entry_ids()
    return ids


def count_public_store_entries() -> int:
    return int(get_memory_store().count_public_store_entries())


def fetch_public_timeline_summary_entries(limit: int = 3) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = get_memory_store().fetch_public_timeline_summary_entries(limit)
    return entries


def iter_store_entries_in_batches(batch_size: int = SQLITE_REBUILD_BATCH_SIZE) -> Any:
    return get_memory_store().iter_store_entries_in_batches(batch_size)


def iter_public_entries_for_timeline(batch_size: int = SQLITE_REBUILD_BATCH_SIZE) -> Any:
    return get_memory_store().iter_public_entries_for_timeline(batch_size)


def ensure_store_ready() -> None:
    """Initialize backing tables, collections, and indexes for the active store."""
    store = get_memory_store()
    if hasattr(store, "ensure_store_ready"):
        store.ensure_store_ready()
    else:
        store.ensure_sqlite_store_ready()


def ensure_sqlite_store_ready() -> None:
    """Compatibility alias for storage initialization."""
    ensure_store_ready()


def load_store() -> dict[str, Any]:
    """Load all normalized store entries sequentially from the active primary store."""
    ensure_sqlite_store_ready()
    normalized_entries: list[dict[str, Any]] = []
    for entry_batch in iter_store_entries_in_batches():
        normalized_entries.extend(entry_batch)
    return {"entries": normalized_entries}


configure_runtime()
