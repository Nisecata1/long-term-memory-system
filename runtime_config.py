"""Runtime configuration schema, validation, and domain constants.

This module intentionally performs no file IO at import time. Callers load and
validate a YAML configuration explicitly via ``load_project_config`` or
``RuntimeConfig.from_file``.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

CURRENT_DIR = Path(__file__).resolve().parent
CONFIG_DIR = CURRENT_DIR / "config"

PUBLIC_MEMORY_KIND_VALUES: tuple[str, ...] = ("conversation",)
INTERNAL_MEMORY_KIND_VALUES: tuple[str, ...] = ("field_record",)

UPDATE_ALLOWED_FIELDS: tuple[str, ...] = (
    "title",
    "short_summary",
    "raw_dialogue",
    "tags",
    "source_paths",
    "reference_doc_path",
)
UPDATE_SYSTEM_FIELDS: tuple[str, ...] = (
    "id",
    "created_at",
    "updated_at",
    "retrieval_fields",
)
UPDATE_LIST_FIELDS: set[str] = {"tags", "source_paths"}
UPDATE_NULL_CLEARABLE_FIELDS: set[str] = {"reference_doc_path"}

FIELD_RECORD_CANDIDATE_FIELDS: tuple[str, ...] = (
    "title",
    "short_summary",
    "tags",
    "reference_doc_path",
)
CONVERSATION_DIALOGUE_FIELD_NAME = "raw_dialogue"
SUPPORTED_FIELD_RECORD_SOURCE_FIELDS: tuple[str, ...] = (
    *FIELD_RECORD_CANDIDATE_FIELDS,
    CONVERSATION_DIALOGUE_FIELD_NAME,
)

CHAT_DIALOGUE_SCHEMA_VERSION = 1
CHAT_DIALOGUE_ROLES: tuple[str, ...] = ("user", "assistant")
MATCHED_FIELDS_LIMIT = 3
BACKGROUND_REBUILD_MODE = "background_full_rebuild"
REBUILD_STALE_GRACE_SECONDS = 30.0

MemoryKind = Literal["conversation"]
StoredMemoryKind = Literal["conversation", "field_record"]


def default_config_path() -> Path:
    """Resolve the active configuration path from ``MEMORY_RAG_CONFIG`` or default."""
    raw = os.environ.get("MEMORY_RAG_CONFIG", str(CONFIG_DIR / "settings.yaml"))
    return Path(raw).resolve()


def resolve_configured_path(
    path_value: str,
    *,
    base_dir: Path = CURRENT_DIR,
    config_path: Path | None = None,
) -> Path:
    """Resolve a configured path string relative to ``base_dir`` if not absolute."""
    active_config = config_path or default_config_path()
    normalized_path = str(path_value or "").strip()
    if not normalized_path:
        raise RuntimeError(f"Path value in {active_config} must not be empty.")
    candidate_path = Path(normalized_path)
    if not candidate_path.is_absolute():
        candidate_path = (base_dir / candidate_path).resolve()
    return candidate_path


def parse_dialogue_return_config(
    search_config: dict[str, Any],
    results_config: dict[str, Any],
) -> tuple[float, int, int]:
    """Validate and extract dialogue return window and message ranking thresholds."""
    gap = search_config.get("message_score_gap", 0.2)
    if isinstance(gap, bool) or not isinstance(gap, (int, float)) or not math.isfinite(gap) or gap < 0:
        raise RuntimeError("search.message_score_gap must be a non-negative finite number.")
    radius = results_config.get("returnMessageNum", 10)
    if type(radius) is not int or radius < 0:
        raise RuntimeError("results.returnMessageNum must be an integer >= 0.")
    message_top_k = search_config.get("message_top_k", 3)
    if type(message_top_k) is not int or message_top_k <= 0:
        raise RuntimeError("search.message_top_k must be a positive integer.")
    return float(gap), radius, message_top_k


def parse_min_similarity(value: Any, *, config_name: str = "settings.yaml") -> float | None:
    """Validate the optional entity-level search score floor from settings.yaml."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuntimeError(
            f"search.min_similarity in {config_name} must be null or a number between 0 and 1."
        )
    parsed_value = float(value)
    if not math.isfinite(parsed_value) or not 0.0 <= parsed_value <= 1.0:
        raise RuntimeError(
            f"search.min_similarity in {config_name} must be null or a number between 0 and 1."
        )
    return parsed_value


def _validate_security_and_runtime(
    raw_config: dict[str, Any],
    storage_backend: str,
    mongodb_config: Any,
    application_config: Any,
) -> dict[str, Any]:
    security_config = raw_config.get("security") or {}
    if not isinstance(security_config, dict):
        raise RuntimeError("security must be an object")
    for flag in ("managed_writes_only", "mongodb_auth"):
        if flag in security_config and type(security_config[flag]) is not bool:
            raise RuntimeError(f"security.{flag} must be a boolean")
    if security_config.get("managed_writes_only") and (
        storage_backend != "mongodb" or not security_config.get("mongodb_auth")
    ):
        raise RuntimeError("The managed write profile requires MongoDB authentication")
    if security_config.get("mongodb_auth") and not isinstance(security_config.get("credentials_file"), str):
        raise RuntimeError("security.credentials_file is required for MongoDB authentication")
    if not isinstance(mongodb_config, dict) or not isinstance(application_config, dict):
        raise RuntimeError("storage.mongodb and application must be objects")
    if storage_backend == "mongodb":
        if not isinstance(mongodb_config.get("uri"), str) or not mongodb_config["uri"].strip():
            raise RuntimeError("storage.mongodb.uri is required")
        if not isinstance(mongodb_config.get("database"), str) or not mongodb_config["database"].strip():
            raise RuntimeError("storage.mongodb.database is required")
        if not isinstance(mongodb_config.get("local", {}), dict):
            raise RuntimeError("storage.mongodb.local must be an object")
    if application_config:
        if application_config.get("host", "127.0.0.1") not in {"127.0.0.1", "localhost"}:
            raise RuntimeError("application.host must be localhost")
        port = application_config.get("port", 18761)
        if type(port) is not int or not 1 <= port <= 65535:
            raise RuntimeError("application.port must be an integer between 1 and 65535")
        for flag in ("visible_console", "preload_model"):
            if flag in application_config and type(application_config[flag]) is not bool:
                raise RuntimeError(f"application.{flag} must be a boolean")
    return security_config


def validate_project_config(
    raw_config: dict[str, Any],
    *,
    config_path: Path | None = None,
    base_dir: Path = CURRENT_DIR,
) -> dict[str, Any]:
    """Validate and normalize a complete configuration without activating it."""
    active_config = config_path or default_config_path()
    config_name = active_config.name
    if not isinstance(raw_config, dict):
        raise RuntimeError(f"{config_name} must contain a top-level object.")

    required_names = (
        "server",
        "paths",
        "embedding",
        "memory",
        "summary",
        "search",
        "retrieval",
        "results",
    )
    sections: dict[str, dict[str, Any]] = {}
    for section_name in required_names:
        section_value = raw_config.get(section_name)
        if not isinstance(section_value, dict):
            raise RuntimeError(f"Section '{section_name}' in {config_name} must be an object.")
        sections[section_name] = section_value

    raw_storage = raw_config.get("storage")
    if raw_storage is not None and not isinstance(raw_storage, dict):
        raise RuntimeError(f"Section 'storage' in {config_name} must be an object when present.")
    storage_config: dict[str, Any] = raw_storage or {}

    server_name = str(sections["server"].get("name") or "").strip()
    if not server_name:
        raise RuntimeError(f"server.name in {config_name} must not be empty.")

    def _path(key: str) -> Path:
        return resolve_configured_path(
            str(sections["paths"].get(key) or ""),
            base_dir=base_dir,
            config_path=active_config,
        )

    ai_memory_dir = _path("ai_memory_dir")
    data_dir = _path("data_dir")
    timeline_path = _path("timeline_path")
    embeddings_path = _path("embeddings_path")
    index_path = _path("index_path")
    meta_path = _path("meta_path")
    wal_dir = resolve_configured_path(
        str(sections["paths"].get("wal_dir") or str(data_dir / "wal")),
        base_dir=base_dir,
        config_path=active_config,
    )

    embed_model_path = resolve_configured_path(
        str(sections["embedding"].get("model_path") or ""),
        base_dir=base_dir,
        config_path=active_config,
    )
    embed_device = str(sections["embedding"].get("device") or "").strip()
    if not embed_device:
        raise RuntimeError(f"embedding.device in {config_name} must not be empty.")

    storage_backend = str(storage_config.get("backend") or "sqlite").strip().lower()
    if storage_backend not in {"sqlite", "mongodb"}:
        raise RuntimeError(f"storage.backend in {config_name} must be 'sqlite' or 'mongodb'.")
    sqlite_path = resolve_configured_path(
        str(storage_config.get("sqlite_path") or data_dir / "memory.db"),
        base_dir=base_dir,
        config_path=active_config,
    )

    mongodb_config = storage_config.get("mongodb") or {}
    application_config = raw_config.get("application") or {}
    security_config = _validate_security_and_runtime(
        raw_config,
        storage_backend,
        mongodb_config,
        application_config,
    )

    kind_values = sections["memory"].get("kind_values")
    if not isinstance(kind_values, list) or not kind_values:
        raise RuntimeError(f"memory.kind_values in {config_name} must be a non-empty list.")
    normalized_kind_values = tuple(str(item or "").strip() for item in kind_values if str(item or "").strip())
    if not normalized_kind_values:
        raise RuntimeError(f"memory.kind_values in {config_name} must contain valid values.")

    tag_fallback_limit = int(sections["summary"].get("tag_fallback_limit") or 0)
    short_summary_max_length = int(sections["summary"].get("short_summary_max_length") or 0)
    if tag_fallback_limit <= 0 or short_summary_max_length <= 0:
        raise RuntimeError(f"summary section in {config_name} must contain positive integers.")

    max_top_k = int(sections["search"].get("max_top_k") or 0)
    if max_top_k <= 0:
        raise RuntimeError(f"search.max_top_k in {config_name} must be a positive integer.")
    min_similarity = parse_min_similarity(sections["search"].get("min_similarity"), config_name=config_name)
    message_score_gap, return_message_num, message_top_k = parse_dialogue_return_config(
        sections["search"],
        sections["results"],
    )

    retrieval_config = sections["retrieval"]
    raw_chunk_max = retrieval_config.get("conversation_chunk_max_tokens")
    if raw_chunk_max is None:
        raw_chunk_max = retrieval_config.get("chat_event_chunk_max_tokens")
    raw_chunk_overlap = retrieval_config.get("conversation_chunk_overlap_tokens")
    if raw_chunk_overlap is None:
        raw_chunk_overlap = retrieval_config.get("chat_event_chunk_overlap_tokens")
    chunk_max_tokens = int(raw_chunk_max or 0)
    chunk_overlap_tokens = int(raw_chunk_overlap or 0)
    if chunk_max_tokens <= 0:
        raise RuntimeError(
            f"retrieval.conversation_chunk_max_tokens in {config_name} must be a positive integer."
        )
    if chunk_overlap_tokens < 0 or chunk_overlap_tokens >= chunk_max_tokens:
        raise RuntimeError(
            f"retrieval.conversation_chunk_overlap_tokens in {config_name} "
            "must be non-negative and smaller than conversation_chunk_max_tokens."
        )

    field_candidates = retrieval_config.get("field_candidates")
    field_labels = retrieval_config.get("field_labels")
    if not isinstance(field_candidates, list) or not field_candidates:
        raise RuntimeError(f"retrieval.field_candidates in {config_name} must be a non-empty list.")
    if not isinstance(field_labels, dict) or not field_labels:
        raise RuntimeError(f"retrieval.field_labels in {config_name} must be an object.")
    normalized_candidates = [str(item or "").strip() for item in field_candidates if str(item or "").strip()]
    if not normalized_candidates:
        raise RuntimeError(f"retrieval.field_candidates in {config_name} must contain valid values.")
    normalized_labels = {
        str(key or "").strip(): str(value or "").strip()
        for key, value in field_labels.items()
        if str(key or "").strip() and str(value or "").strip()
    }
    for field_name in normalized_candidates:
        if field_name not in normalized_labels:
            raise RuntimeError(
                f"retrieval.field_labels in {config_name} must contain a label for '{field_name}'."
            )

    search_fields = sections["results"].get("search_fields")
    if not isinstance(search_fields, list) or not search_fields:
        raise RuntimeError(f"results.search_fields in {config_name} must be a non-empty list.")
    normalized_search_fields = tuple(
        str(item or "").strip() for item in search_fields if str(item or "").strip()
    )
    if not normalized_search_fields:
        raise RuntimeError(f"results.search_fields in {config_name} must contain valid field names.")

    return {
        "server_name": server_name,
        "ai_memory_dir": ai_memory_dir,
        "data_dir": data_dir,
        "wal_dir": wal_dir,
        "timeline_path": timeline_path,
        "embeddings_path": embeddings_path,
        "index_path": index_path,
        "meta_path": meta_path,
        "embed_model_path": embed_model_path,
        "embed_device": embed_device,
        "storage_backend": storage_backend,
        "mongodb": mongodb_config,
        "application": application_config,
        "security": security_config,
        "sqlite_path": sqlite_path,
        "memory_kind_values": set(normalized_kind_values),
        "tag_fallback_limit": tag_fallback_limit,
        "short_summary_max_length": short_summary_max_length,
        "max_top_k": max_top_k,
        "min_similarity": min_similarity,
        "message_score_gap": message_score_gap,
        "return_message_num": return_message_num,
        "message_top_k": message_top_k,
        "conversation_chunk_max_tokens": chunk_max_tokens,
        "conversation_chunk_overlap_tokens": chunk_overlap_tokens,
        "retrieval_field_candidates": normalized_candidates,
        "field_labels": normalized_labels,
        "search_result_fields": normalized_search_fields,
    }


def load_project_config(
    config_path: Path | None = None,
    *,
    base_dir: Path = CURRENT_DIR,
) -> dict[str, Any]:
    """Read, parse, and validate settings YAML into a normalized dictionary."""
    target = config_path or default_config_path()
    if not target.exists():
        raise RuntimeError(f"Project config file does not exist: {target}")
    with target.open("r", encoding="utf-8") as handle:
        raw_config = yaml.safe_load(handle) or {}
    return validate_project_config(raw_config, config_path=target, base_dir=base_dir)


@dataclass
class RuntimeConfig:
    """Explicit runtime configuration bundle replacing implicit import-time reads."""

    config_path: Path
    values: dict[str, Any]

    @classmethod
    def from_file(cls, config_path: Path | str | None = None) -> RuntimeConfig:
        """Load and validate a ``RuntimeConfig`` from a YAML file path."""
        resolved = Path(config_path).resolve() if config_path is not None else default_config_path()
        return cls(config_path=resolved, values=load_project_config(resolved))

    @classmethod
    def from_dict(
        cls,
        raw_config: dict[str, Any],
        *,
        config_path: Path | None = None,
        base_dir: Path = CURRENT_DIR,
    ) -> RuntimeConfig:
        """Validate and construct a ``RuntimeConfig`` from an in-memory dictionary."""
        resolved = config_path.resolve() if config_path is not None else default_config_path()
        return cls(
            config_path=resolved,
            values=validate_project_config(raw_config, config_path=resolved, base_dir=base_dir),
        )

    @property
    def rebuild_state_path(self) -> Path:
        return self.values["data_dir"] / "rebuild_state.json"

    @property
    def write_lock_path(self) -> Path:
        return self.values["data_dir"] / ".memory-rag-write.lock"

    @property
    def retrieval_field_signature(self) -> str:
        return "|".join(self.values["retrieval_field_candidates"])

    @property
    def field_record_derivation_signature(self) -> str:
        return (
            "chat_dialogue_v1"
            "|roles=user,assistant"
            f"|chunk_max={self.values['conversation_chunk_max_tokens']}"
            f"|chunk_overlap={self.values['conversation_chunk_overlap_tokens']}"
        )
