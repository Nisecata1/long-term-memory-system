"""Record normalization, validation, dialogue chunking, and field-record planning."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from pydantic import BeforeValidator

import memory_domain
from process_locking import now_iso as _default_now_iso
from runtime_config import (
    CHAT_DIALOGUE_ROLES,
    CHAT_DIALOGUE_SCHEMA_VERSION,
    CONVERSATION_DIALOGUE_FIELD_NAME,
    FIELD_RECORD_CANDIDATE_FIELDS,
    SUPPORTED_FIELD_RECORD_SOURCE_FIELDS,
    UPDATE_ALLOWED_FIELDS,
    UPDATE_LIST_FIELDS,
    UPDATE_NULL_CLEARABLE_FIELDS,
    UPDATE_SYSTEM_FIELDS,
    StoredMemoryKind,
)


def _facade_attr(name: str) -> Any:
    facade = sys.modules.get("server_utils")
    if facade is not None and hasattr(facade, name):
        return getattr(facade, name)
    raise RuntimeError(f"Runtime attribute '{name}' is unavailable; call configure_runtime() first.")


def collapse_text(value: str | None) -> str:
    """Collapse internal runs of whitespace into single spaces."""
    return memory_domain.collapse_text(value)


def normalize_text_block(value: str | None) -> str:
    """Normalize multi-line text while preserving paragraph breaks."""
    return memory_domain.normalize_text_block(value)


def normalize_json_metadata(value: dict[str, Any], field_path: str) -> dict[str, Any]:
    """Validate and round-trip JSON-compatible dialogue metadata."""
    return memory_domain.normalize_json_metadata(value, field_path)


def resolve_message_top_k(message_top_k: int | None = None) -> int:
    """Validate ``message_top_k`` or return the configured default."""
    return memory_domain.resolve_message_top_k(
        message_top_k,
        default_message_top_k=_facade_attr("MESSAGE_TOP_K"),
    )


def select_matched_messages(
    message_scores: dict[str, tuple[float, int]],
    message_top_k: int | None = None,
) -> list[dict[str, Any]]:
    """Select representative matched messages using score gap and window distance rules."""
    return memory_domain.select_matched_messages(
        message_scores,
        message_top_k,
        default_message_top_k=_facade_attr("MESSAGE_TOP_K"),
        message_score_gap=_facade_attr("MESSAGE_SCORE_GAP"),
        return_message_num=_facade_attr("RETURN_MESSAGE_NUM"),
    )


def build_dialogue_context(
    dialogue: Any,
    matched_message_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Build a read-only context window projection around anchor message IDs."""
    return memory_domain.build_dialogue_context(
        dialogue,
        matched_message_ids,
        return_message_num=_facade_attr("RETURN_MESSAGE_NUM"),
    )


def normalize_raw_dialogue(value: Any, *, allow_legacy: bool = False) -> str | dict[str, Any]:
    """Validate and normalize structured ``raw_dialogue`` or allow legacy plain text."""
    return memory_domain.normalize_raw_dialogue(
        value,
        allow_legacy=allow_legacy,
        schema_version=CHAT_DIALOGUE_SCHEMA_VERSION,
        roles=CHAT_DIALOGUE_ROLES,
    )


def try_parse_json_string_list(value: str) -> list[str] | None:
    """Parse a JSON array literal string into cleaned non-empty strings if valid."""
    stripped = str(value or "").strip()
    if not stripped or not stripped.startswith("[") or not stripped.endswith("]"):
        return None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, list):
        return None
    return [str(item).strip() for item in parsed if str(item).strip()]


def coerce_tag_list_input(value: Any) -> Any:
    """Coerce flexible tag input (list, JSON array string, comma-separated text) into a list."""
    if value is None:
        return None
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        parsed = try_parse_json_string_list(value)
        if parsed is not None:
            return parsed
        stripped = value.strip()
        if not stripped:
            return []
        return [item.strip() for item in re.split(r"[\n,，；;]+", stripped) if item.strip()]
    return value


def coerce_source_path_list_input(value: Any) -> Any:
    """Coerce single path string, delimiter-separated text, or JSON array into a list."""
    if value is None:
        return None
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        parsed = try_parse_json_string_list(value)
        if parsed is not None:
            return parsed
        stripped = value.strip()
        if not stripped:
            return []
        if re.search(r"[\n；;]+", stripped):
            return [item.strip() for item in re.split(r"[\n；;]+", stripped) if item.strip()]
        return [stripped]
    return value


TagListInput = Annotated[
    list[str] | None,
    BeforeValidator(coerce_tag_list_input),
]

SourcePathListInput = Annotated[
    list[str] | None,
    BeforeValidator(coerce_source_path_list_input),
]


def normalize_list(values: list[str] | None) -> list[str]:
    """Deduplicate non-empty string values while preserving order."""
    return memory_domain.normalize_list(values)


def normalize_source_paths(values: list[str] | None) -> list[str]:
    """Normalize source path separators and deduplicate while preserving order."""
    return memory_domain.normalize_source_paths(values)


def resolve_record_timestamp(value: str | None, fallback: str | None = None) -> str:
    """Parse ISO date/timestamp strings into second-precision local ISO timestamps."""
    last_error: ValueError | None = None
    for raw_candidate in (value, fallback):
        candidate = collapse_text(raw_candidate)
        if not candidate:
            continue
        try:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", candidate):
                return datetime.strptime(candidate, "%Y-%m-%d").strftime("%Y-%m-%dT00:00:00")
            return datetime.fromisoformat(candidate).isoformat(timespec="seconds")
        except ValueError as exc:
            last_error = exc
            continue
    if last_error is not None:
        raise ValueError("timestamp must use YYYY-MM-DDTHH:MM:SS format") from last_error
    facade = sys.modules.get("server_utils")
    now_fn = getattr(facade, "now_iso", _default_now_iso) if facade is not None else _default_now_iso
    return str(now_fn())


def normalize_memory_kind(value: str | None) -> StoredMemoryKind:
    """Validate and normalize ``memory_kind`` against configured enum values."""
    normalized = collapse_text(value)
    if normalized not in _facade_attr("MEMORY_KIND_VALUES"):
        raise ValueError("memory_kind must be one of 'conversation' or 'field_record'")
    return normalized  # type: ignore[return-value]


def is_field_record_entry(entry: dict[str, Any]) -> bool:
    """Return True when ``entry`` represents an internal ``field_record`` asset."""
    return str(entry.get("memory_kind") or "").strip() == "field_record"


def get_update_allowed_fields_for_memory_kind(memory_kind: str) -> tuple[str, ...]:
    """Return the business fields eligible for patching on a memory record."""
    del memory_kind
    return UPDATE_ALLOWED_FIELDS


def validate_update_changes_for_entry(
    source_entry: dict[str, Any],
    changes: dict[str, Any],
) -> dict[str, Any]:
    """Ensure every key in ``changes`` is supported by the target record's ``memory_kind``."""
    resolved_memory_kind = str(source_entry.get("memory_kind") or "").strip()
    allowed_fields = set(get_update_allowed_fields_for_memory_kind(resolved_memory_kind))
    unsupported_fields = [field_name for field_name in changes if field_name not in allowed_fields]
    if unsupported_fields:
        unsupported_fields_text = ", ".join(sorted(unsupported_fields))
        raise ValueError(
            f"changes contains fields unsupported for {resolved_memory_kind}: {unsupported_fields_text}"
        )
    return changes


def get_field_record_candidate_fields_for_memory_kind(memory_kind: str) -> tuple[str, ...]:
    """Return the scalar/list business fields expanded into derived ``field_record`` entries."""
    del memory_kind
    return FIELD_RECORD_CANDIDATE_FIELDS


def get_retrieval_field_candidates_for_memory_kind(memory_kind: str) -> tuple[str, ...]:
    """Return the ordered field names used to render full-entity retrieval text."""
    del memory_kind
    return tuple(_facade_attr("RETRIEVAL_FIELD_CANDIDATES"))


def list_public_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter out internal ``field_record`` items, keeping only public memory records."""
    return [entry for entry in entries if not is_field_record_entry(entry)]


def resolve_reference_doc_path(value: str | None, require_exists: bool = True) -> str:
    """Validate an optional reference document file path."""
    resolved = str(value or "").strip()
    if not resolved:
        return ""
    candidate = Path(resolved)
    if not require_exists:
        return str(candidate)
    if not candidate.exists():
        raise ValueError(f"reference_doc_path does not exist: {resolved}")
    if not candidate.is_file():
        raise ValueError(f"reference_doc_path must be a file: {resolved}")
    if not os.access(candidate, os.R_OK):
        raise ValueError(f"reference_doc_path is not readable: {resolved}")
    return str(candidate)


def extract_tag_candidates(text: str) -> list[str]:
    """Extract fallback identifier and CJK phrase candidates for omitted tags."""
    pattern = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{1,31}|[\u4e00-\u9fff]{2,8}")
    candidates: list[str] = []
    for raw in pattern.findall(text):
        token = raw.strip("._- ")
        if token:
            candidates.append(token)
    return candidates


def build_fallback_tags(memory_kind: StoredMemoryKind, title: str, detailed_summary: str) -> list[str]:
    """Generate fallback tags when a caller supplies none."""
    limit = int(_facade_attr("TAG_FALLBACK_LIMIT"))
    generated: list[str] = ["conversation" if memory_kind == "conversation" else "field-record"]
    for token in extract_tag_candidates(f"{title}\n{detailed_summary}"):
        if len(generated) >= limit:
            break
        if token not in generated:
            generated.append(token)
    return generated


def resolve_embedding_model_max_tokens(tokenizer: Any, model_path: str) -> int:
    """Determine the minimum effective token length supported by tokenizer and model config."""
    candidates: list[int] = []
    tokenizer_model_max_length = getattr(tokenizer, "model_max_length", None)
    try:
        parsed_tokenizer_limit = int(tokenizer_model_max_length or 0)
    except (TypeError, ValueError, OverflowError):
        parsed_tokenizer_limit = 0
    if 0 < parsed_tokenizer_limit < 1_000_000:
        candidates.append(parsed_tokenizer_limit)

    model_dir = Path(str(model_path or "").strip())
    metadata_fields = (
        ("sentence_bert_config.json", "max_seq_length"),
        ("tokenizer_config.json", "model_max_length"),
        ("config.json", "max_position_embeddings"),
    )
    for relative_name, field_name in metadata_fields:
        target_path = model_dir / relative_name
        if not target_path.is_file():
            continue
        try:
            parsed_metadata = json.loads(target_path.read_text(encoding="utf-8"))
            parsed_limit = int(parsed_metadata.get(field_name) or 0)
        except (OSError, json.JSONDecodeError, TypeError, ValueError, OverflowError):
            continue
        if 0 < parsed_limit < 1_000_000:
            candidates.append(parsed_limit)

    if not candidates:
        raise RuntimeError(
            "Cannot determine the embedding model token limit from the tokenizer or model metadata."
        )
    return min(candidates)


def split_dialogue_message_content(
    role: str,
    content: str,
    tokenizer: Any,
    model_path: str,
) -> list[str]:
    """Split a dialogue message into overlapping token chunks bounded by config and model limits."""
    chunk_max_tokens = int(_facade_attr("CONVERSATION_CHUNK_MAX_TOKENS"))
    chunk_overlap_tokens = int(_facade_attr("CONVERSATION_CHUNK_OVERLAP_TOKENS"))
    model_max_tokens = resolve_embedding_model_max_tokens(tokenizer, model_path)
    effective_max_tokens = min(chunk_max_tokens, model_max_tokens)
    try:
        special_token_count = int(tokenizer.num_special_tokens_to_add(pair=False))
    except (AttributeError, TypeError, ValueError):
        special_token_count = 0
    prefix = f"{role}: "
    prefix_token_ids = list(tokenizer.encode(prefix, add_special_tokens=False, verbose=False))
    content_token_ids = list(tokenizer.encode(content, add_special_tokens=False, verbose=False))
    content_token_limit = effective_max_tokens - special_token_count - len(prefix_token_ids)
    if content_token_limit <= 0:
        raise RuntimeError(
            "conversation_chunk_max_tokens is too small for the current tokenizer's role prefix and special tokens"
        )
    if chunk_overlap_tokens >= content_token_limit:
        raise RuntimeError(
            "conversation_chunk_overlap_tokens must be smaller than the effective dialogue content token limit"
        )
    if len(content_token_ids) <= content_token_limit:
        return [content]

    chunks: list[str] = []
    step = content_token_limit - chunk_overlap_tokens
    for start_index in range(0, len(content_token_ids), step):
        chunk_token_ids = content_token_ids[start_index : start_index + content_token_limit]
        if not chunk_token_ids:
            break
        chunk_text = str(
            tokenizer.decode(
                chunk_token_ids,
                skip_special_tokens=True,
                clean_up_tokenization_spaces=False,
            )
            or ""
        ).strip()
        if chunk_text:
            chunks.append(chunk_text)
        if start_index + content_token_limit >= len(content_token_ids):
            break
    if not chunks:
        raise RuntimeError("The embedding tokenizer produced no usable chunks for a dialogue message")
    return chunks


def normalize_field_record_field_value(field_name: str, raw_value: Any) -> str | list[str]:
    """Normalize a single field value according to its derived ``field_record`` storage type."""
    if field_name == "tags":
        return normalize_list(coerce_tag_list_input(raw_value))
    if field_name in {"title", "short_summary"}:
        return collapse_text(raw_value)
    if field_name == "reference_doc_path":
        return resolve_reference_doc_path(raw_value, require_exists=False)
    return normalize_text_block(raw_value)


def resolve_field_record_value(
    entry: dict[str, Any],
    source_field_name: str,
) -> str | list[str] | dict[str, Any]:
    """Decode the effective source value of an internal ``field_record`` entry."""
    return _facade_attr("load_field_record_value_json")(
        source_field_name,
        entry.get("source_field_value_json"),
        entry.get("source_field_value_text"),
    )


def build_one_hot_field_record_entry(
    source_memory_id: str,
    source_field_name: str,
    field_value: str | list[str],
    created_at: str,
    updated_at: str,
) -> dict[str, Any]:
    """Construct an internal one-hot ``field_record`` for a scalar or list business field."""
    if source_field_name not in FIELD_RECORD_CANDIDATE_FIELDS:
        raise ValueError(f"unsupported field_record source field: {source_field_name}")

    payload: dict[str, Any] = {
        "memory_kind": "field_record",
        "title": "",
        "short_summary": "",
        "raw_dialogue": "",
        "tags": [],
        "source_paths": [],
        "reference_doc_path": "",
        "retrieval_fields": [source_field_name],
        "source_field_value_text": _facade_attr("render_field_record_value_text")(field_value),
        "source_field_value_json": _facade_attr("dump_field_record_value_json")(field_value),
    }
    payload[source_field_name] = list(field_value) if isinstance(field_value, list) else field_value
    return {
        "id": build_field_record_id(source_memory_id, source_field_name),
        "created_at": created_at,
        "updated_at": updated_at,
        "source_memory_id": source_memory_id,
        "source_field_name": source_field_name,
        **payload,
    }


def build_chat_dialogue_field_record_entries(
    source_entry: dict[str, Any],
    tokenizer: Any,
    model_path: str,
) -> list[dict[str, Any]]:
    """Expand structured ``raw_dialogue`` messages into chunked ``field_record`` entries."""
    if str(source_entry.get("memory_kind") or "").strip() != "conversation":
        return []
    raw_dialogue = source_entry.get("raw_dialogue")
    if not isinstance(raw_dialogue, dict):
        return []

    source_memory_id = str(source_entry.get("id") or "").strip()
    if not source_memory_id:
        raise ValueError("conversation dialogue field records require a source memory id")
    raw_messages = raw_dialogue.get("messages")
    if not isinstance(raw_messages, list):
        raise ValueError("structured raw_dialogue must contain a messages array")

    created_at = str(source_entry.get("created_at") or "").strip()
    updated_at = str(source_entry.get("updated_at") or "").strip()
    field_entries: list[dict[str, Any]] = []
    for message_index, message in enumerate(raw_messages):
        if not isinstance(message, dict):
            raise ValueError(f"raw_dialogue.messages[{message_index}] must be an object")
        message_id = str(message.get("message_id") or "").strip()
        role = str(message.get("role") or "").strip()
        content = str(message.get("content") or "")
        chunks = split_dialogue_message_content(role, content, tokenizer, model_path)
        chunk_count = len(chunks)
        for chunk_index, chunk_text in enumerate(chunks):
            segment_payload = {
                "message_id": message_id,
                "role": role,
                "message_index": message_index,
                "chunk_index": chunk_index,
                "chunk_count": chunk_count,
                "content": chunk_text,
            }
            field_entries.append(
                build_chat_dialogue_field_record_entry(
                    source_memory_id=source_memory_id,
                    segment_payload=segment_payload,
                    created_at=created_at,
                    updated_at=updated_at,
                )
            )
    return field_entries


def build_chat_dialogue_field_record_entry(
    source_memory_id: str,
    segment_payload: dict[str, Any],
    created_at: str,
    updated_at: str,
) -> dict[str, Any]:
    """Construct a single message-chunk ``field_record`` entry from validated metadata."""
    message_id = str(segment_payload.get("message_id") or "").strip()
    role = str(segment_payload.get("role") or "").strip()
    content = str(segment_payload.get("content") or "").strip()
    raw_message_index = segment_payload.get("message_index")
    raw_chunk_index = segment_payload.get("chunk_index")
    raw_chunk_count = segment_payload.get("chunk_count")
    if raw_message_index is None or raw_chunk_index is None or raw_chunk_count is None:
        raise RuntimeError("dialogue field_record indices must be integers")
    try:
        message_index = int(raw_message_index)
        chunk_index = int(raw_chunk_index)
        chunk_count = int(raw_chunk_count)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("dialogue field_record indices must be integers") from exc
    if not source_memory_id or not message_id or role not in CHAT_DIALOGUE_ROLES or not content:
        raise RuntimeError("dialogue field_record contains invalid source, message, role or content")
    if message_index < 0 or chunk_index < 0 or chunk_count <= 0 or chunk_index >= chunk_count:
        raise RuntimeError("dialogue field_record contains invalid message or chunk indices")

    normalized_segment_payload = {
        "message_id": message_id,
        "role": role,
        "message_index": message_index,
        "chunk_index": chunk_index,
        "chunk_count": chunk_count,
        "content": content,
    }
    return {
        "id": build_dialogue_field_record_id(source_memory_id, message_id, chunk_index),
        "memory_kind": "field_record",
        "title": "",
        "short_summary": "",
        "raw_dialogue": "",
        "tags": [],
        "source_paths": [],
        "reference_doc_path": "",
        "retrieval_fields": [CONVERSATION_DIALOGUE_FIELD_NAME],
        "source_memory_id": source_memory_id,
        "source_field_name": CONVERSATION_DIALOGUE_FIELD_NAME,
        "source_field_value_text": f"{role}: {content}",
        "source_field_value_json": _facade_attr("dump_field_record_value_json")(normalized_segment_payload),
        "created_at": created_at,
        "updated_at": updated_at,
    }


def build_field_record_entry_for_field(
    source_entry: dict[str, Any],
    field_name: str,
) -> dict[str, Any] | None:
    """Build a single-field ``field_record`` from a public memory record if non-empty."""
    if is_field_record_entry(source_entry):
        raise ValueError("field_record source entry must be a public main memory")
    if field_name not in FIELD_RECORD_CANDIDATE_FIELDS:
        raise ValueError(f"unsupported field_record source field: {field_name}")

    source_memory_id = str(source_entry.get("id") or "").strip()
    if not source_memory_id:
        raise ValueError("field_record source entry must have a non-empty id")

    field_value = normalize_field_record_field_value(field_name, source_entry.get(field_name))
    if not field_value:
        return None

    return build_one_hot_field_record_entry(
        source_memory_id=source_memory_id,
        source_field_name=field_name,
        field_value=field_value,
        created_at=str(source_entry.get("created_at") or "").strip(),
        updated_at=str(source_entry.get("updated_at") or "").strip(),
    )


def build_short_summary(title: str, detailed_summary: str, short_summary: str | None = None) -> str:
    """Produce a normalized short summary bounded by the configured maximum length."""
    return memory_domain.build_short_summary(
        title,
        detailed_summary,
        short_summary,
        max_length=int(_facade_attr("SHORT_SUMMARY_MAX_LENGTH")),
    )


def build_retrieval_fields(entry: dict[str, Any]) -> list[str]:
    """Compute the ordered list of non-empty fields contributing to vector retrieval."""
    memory_kind = str(entry.get("memory_kind") or "").strip()
    if memory_kind == "field_record":
        source_field_name = str(entry.get("source_field_name") or "").strip()
        if source_field_name not in SUPPORTED_FIELD_RECORD_SOURCE_FIELDS:
            return []
        if source_field_name == CONVERSATION_DIALOGUE_FIELD_NAME:
            return [source_field_name] if collapse_text(entry.get("source_field_value_text")) else []
        field_value = resolve_field_record_value(entry, source_field_name)
        return [source_field_name] if field_value else []

    field_candidates = get_retrieval_field_candidates_for_memory_kind(memory_kind)
    fields: list[str] = []
    for field_name in field_candidates:
        value = entry.get(field_name)
        if field_name == "tags":
            if isinstance(value, list) and value:
                fields.append(field_name)
            continue
        if normalize_text_block(value):
            fields.append(field_name)
    return fields


def build_retrieval_text(entry: dict[str, Any]) -> str:
    """Render an entry's retrieval text using human-readable labels for embeddings."""
    if str(entry.get("memory_kind") or "").strip() == "field_record":
        source_field_name = str(entry.get("source_field_name") or "").strip()
        if source_field_name not in SUPPORTED_FIELD_RECORD_SOURCE_FIELDS:
            return ""
        if source_field_name == CONVERSATION_DIALOGUE_FIELD_NAME:
            return str(entry.get("source_field_value_text") or "")
        field_value = resolve_field_record_value(entry, source_field_name)
        if isinstance(field_value, list):
            return "，".join(field_value)
        return str(field_value or "")

    field_labels: dict[str, str] = _facade_attr("FIELD_LABELS")
    parts: list[str] = []
    for field_name in build_retrieval_fields(entry):
        value = entry.get(field_name)
        rendered = "，".join(value or []) if field_name == "tags" else normalize_text_block(value)
        if rendered:
            parts.append(f"{field_labels[field_name]}：{rendered}")
    return "\n".join(parts)


def build_indexable_entry_payloads(
    entries: list[dict[str, Any]],
) -> list[tuple[str, dict[str, Any], str]]:
    """Pair each non-empty indexable entry with its ID and rendered retrieval text."""
    payloads: list[tuple[str, dict[str, Any], str]] = []
    for entry in entries:
        entry_id = str(entry.get("id") or "").strip()
        if not entry_id:
            continue
        retrieval_text = build_retrieval_text(entry)
        if not collapse_text(retrieval_text):
            continue
        payloads.append((entry_id, entry, retrieval_text))
    return payloads


def preview_text(value: str | None, limit: int = 160) -> str:
    """Collapse text to a single line and truncate with ellipsis when exceeding ``limit``."""
    single_line = collapse_text(value)
    if len(single_line) <= limit:
        return single_line
    return f"{single_line[:limit].rstrip()}..."


def build_payload(
    memory_kind: str,
    title: str,
    short_summary: str | None = None,
    raw_dialogue: Any = None,
    tags: list[str] | str | None = None,
    source_paths: list[str] | str | None = None,
    reference_doc_path: str | None = None,
    require_short_summary: bool = True,
    validate_reference_doc_path: bool = True,
    allow_legacy_raw_dialogue: bool = False,
) -> dict[str, Any]:
    """Validate and normalize public conversation fields into a canonical payload."""
    resolved_memory_kind = normalize_memory_kind(memory_kind)
    if resolved_memory_kind != "conversation":
        raise ValueError("memory_kind must be 'conversation'")
    resolved_title = collapse_text(title)
    resolved_raw_dialogue = normalize_raw_dialogue(
        raw_dialogue,
        allow_legacy=allow_legacy_raw_dialogue,
    )
    resolved_source_paths = normalize_source_paths(coerce_source_path_list_input(source_paths))
    resolved_reference_doc_path = resolve_reference_doc_path(
        reference_doc_path,
        require_exists=validate_reference_doc_path,
    )
    resolved_tags = normalize_list(coerce_tag_list_input(tags))

    if not resolved_title:
        raise ValueError("title is required")
    if not resolved_raw_dialogue:
        raise ValueError("raw_dialogue is required for conversation")
    if require_short_summary and not collapse_text(short_summary):
        raise ValueError("short_summary is required")

    resolved_short_summary = build_short_summary(
        title=resolved_title,
        detailed_summary="",
        short_summary=short_summary,
    )
    if not resolved_tags:
        resolved_tags = build_fallback_tags(
            memory_kind=resolved_memory_kind,
            title=resolved_title,
            detailed_summary=resolved_short_summary,
        )

    payload: dict[str, Any] = {
        "memory_kind": resolved_memory_kind,
        "title": resolved_title,
        "short_summary": resolved_short_summary,
        "raw_dialogue": resolved_raw_dialogue,
        "tags": resolved_tags,
        "source_paths": resolved_source_paths,
        "reference_doc_path": resolved_reference_doc_path,
    }
    payload["retrieval_fields"] = build_retrieval_fields(payload)
    return payload


def generate_memory_id(memory_kind: str) -> str:
    """Generate a prefixed random hexadecimal ID for a newly created memory record."""
    normalized_kind = str(memory_kind or "").strip()
    uuid_suffix = uuid.uuid4().hex[:12]
    if normalized_kind == "conversation":
        return f"convMemId-{uuid_suffix}"
    return f"pmem-{uuid_suffix}"


def build_field_record_id(source_memory_id: str, source_field_name: str) -> str:
    """Generate a deterministic internal ID for a scalar/list ``field_record``."""
    id_seed = f"{source_memory_id}|{source_field_name}"
    return f"fmem-{hashlib.sha256(id_seed.encode('utf-8')).hexdigest()[:12]}"


def build_dialogue_field_record_id(
    source_memory_id: str,
    message_id: str,
    chunk_index: int,
) -> str:
    """Generate a deterministic internal ID for a chunked dialogue message ``field_record``."""
    id_seed = f"{source_memory_id}|{CONVERSATION_DIALOGUE_FIELD_NAME}|{message_id}|{int(chunk_index)}"
    return f"fmem-{hashlib.sha256(id_seed.encode('utf-8')).hexdigest()[:12]}"


def normalize_store_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Normalize either a public conversation entry or internal ``field_record`` to canonical form."""
    if not isinstance(entry, dict):
        sqlite_name = _facade_attr("SQLITE_PATH").name
        raise RuntimeError(f"Every entry in {sqlite_name} must be an object")

    normalized_created_at = resolve_record_timestamp(str(entry.get("created_at") or ""))
    normalized_updated_at = resolve_record_timestamp(str(entry.get("updated_at") or ""))
    raw_memory_kind = entry.get("memory_kind") or "conversation"
    resolved_memory_kind = normalize_memory_kind(str(raw_memory_kind))

    if resolved_memory_kind == "field_record":
        source_memory_id = str(entry.get("source_memory_id") or "").strip()
        source_field_name = str(entry.get("source_field_name") or "").strip()
        if not source_memory_id or not source_field_name:
            raise RuntimeError("field_record entries must contain source_memory_id and source_field_name")
        field_value = resolve_field_record_value(entry, source_field_name)
        if not field_value:
            raise RuntimeError("field_record entries must contain a non-empty source field value")
        if source_field_name == CONVERSATION_DIALOGUE_FIELD_NAME:
            if not isinstance(field_value, dict):
                raise RuntimeError("dialogue field_record must contain a structured source field value")
            normalized_dialogue_field_entry = build_chat_dialogue_field_record_entry(
                source_memory_id=source_memory_id,
                segment_payload=field_value,
                created_at=normalized_created_at,
                updated_at=normalized_updated_at,
            )
            provided_id = str(entry.get("id") or "").strip()
            if provided_id and provided_id != normalized_dialogue_field_entry["id"]:
                raise RuntimeError("dialogue field_record id does not match its source payload")
            return normalized_dialogue_field_entry
        if not isinstance(field_value, (str, list)):
            raise RuntimeError("scalar/list field_record must decode to str or list[str]")
        return build_one_hot_field_record_entry(
            source_memory_id=source_memory_id,
            source_field_name=source_field_name,
            field_value=field_value,
            created_at=normalized_created_at,
            updated_at=normalized_updated_at,
        )

    payload = build_payload(
        memory_kind=str(raw_memory_kind),
        title=str(entry.get("title") or ""),
        short_summary=str(entry.get("short_summary") or ""),
        raw_dialogue=entry.get("raw_dialogue"),
        tags=entry.get("tags"),
        source_paths=entry.get("source_paths"),
        reference_doc_path=str(entry.get("reference_doc_path") or ""),
        require_short_summary=False,
        validate_reference_doc_path=False,
        allow_legacy_raw_dialogue=True,
    )
    normalized_id = str(entry.get("id") or "").strip() or generate_memory_id(str(raw_memory_kind))
    return {
        "id": normalized_id,
        "created_at": normalized_created_at,
        "updated_at": normalized_updated_at,
        **payload,
    }


def validate_update_changes(changes: dict[str, Any]) -> dict[str, Any]:
    """Validate an update patch dictionary against allowed, system, list, and nullable fields."""
    if not isinstance(changes, dict):
        raise ValueError("changes must be an object")
    if not changes:
        raise ValueError("changes must not be empty")

    normalized_changes: dict[str, Any] = {}
    for raw_field_name, raw_field_value in changes.items():
        field_name = str(raw_field_name or "").strip()
        if not field_name:
            raise ValueError("changes contains an empty field name")
        if field_name == "memory_kind":
            raise ValueError("changes.memory_kind is not supported")
        if field_name in UPDATE_SYSTEM_FIELDS:
            raise ValueError(f"changes must not contain system field '{field_name}'")
        if field_name not in UPDATE_ALLOWED_FIELDS:
            raise ValueError(f"changes contains unsupported field '{field_name}'")
        if field_name in UPDATE_LIST_FIELDS and raw_field_value is None:
            raise ValueError(f"changes.{field_name} must use [] to clear the list")
        if raw_field_value is None and field_name not in UPDATE_NULL_CLEARABLE_FIELDS:
            raise ValueError(f"changes.{field_name} does not support null")
        normalized_changes[field_name] = raw_field_value

    if not normalized_changes:
        raise ValueError("changes must not be empty")
    return normalized_changes


def build_update_candidate_record(source_entry: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """Merge validated patch changes onto an existing record and rebuild its canonical payload."""
    payload_inputs: dict[str, Any] = {}
    for field_name in get_update_allowed_fields_for_memory_kind(str(source_entry.get("memory_kind") or "")):
        payload_inputs[field_name] = (
            changes[field_name] if field_name in changes else source_entry.get(field_name)
        )

    payload = build_payload(
        memory_kind=str(source_entry.get("memory_kind") or ""),
        title=str(payload_inputs["title"] or ""),
        short_summary=payload_inputs.get("short_summary"),
        raw_dialogue=payload_inputs.get("raw_dialogue"),
        tags=payload_inputs.get("tags"),
        source_paths=payload_inputs.get("source_paths"),
        reference_doc_path=payload_inputs.get("reference_doc_path"),
        allow_legacy_raw_dialogue="raw_dialogue" not in changes,
    )
    return {
        "id": str(source_entry.get("id") or "").strip(),
        "created_at": str(source_entry.get("created_at") or "").strip(),
        "updated_at": str(source_entry.get("updated_at") or "").strip(),
        **payload,
    }


def build_field_record_entries(
    source_entry: dict[str, Any],
    dialogue_tokenizer: Any | None = None,
    model_path: str | None = None,
) -> list[dict[str, Any]]:
    """Derive all scalar/list and dialogue message ``field_record`` entries for a public record."""
    if is_field_record_entry(source_entry):
        return []

    source_memory_id = str(source_entry.get("id") or "").strip()
    if not source_memory_id:
        raise ValueError("field_record source entry must have a non-empty id")

    field_entries: list[dict[str, Any]] = []
    for field_name in get_field_record_candidate_fields_for_memory_kind(
        str(source_entry.get("memory_kind") or "")
    ):
        field_entry = build_field_record_entry_for_field(source_entry, field_name)
        if field_entry is not None:
            field_entries.append(field_entry)
    if str(source_entry.get("memory_kind") or "").strip() == "conversation" and isinstance(
        source_entry.get("raw_dialogue"), dict
    ):
        resolved_model_path = model_path or _facade_attr("resolve_embed_model_path")()
        resolved_tokenizer = dialogue_tokenizer or _facade_attr("get_embedding_tokenizer")(
            resolved_model_path
        )
        field_entries.extend(
            build_chat_dialogue_field_record_entries(
                source_entry,
                resolved_tokenizer,
                resolved_model_path,
            )
        )
    return field_entries


def save_fieldRecord(
    source_entry: dict[str, Any],
    field_name: str,
    connection: sqlite3.Connection | Any | None = None,
) -> dict[str, Any] | None:
    """Persist a single-field ``field_record`` into the store if non-empty."""
    field_entry = build_field_record_entry_for_field(source_entry, field_name)
    if field_entry is None:
        return None
    _facade_attr("upsert_store_entries")([field_entry], connection=connection)
    return field_entry


def plan_field_record_delta(
    previous_entry: dict[str, Any],
    updated_entry: dict[str, Any],
    touched_field_names: set[str] | list[str] | tuple[str, ...],
) -> dict[str, Any]:
    """Compute which scalar/list ``field_record`` entries must be deleted or upserted on update."""
    if is_field_record_entry(previous_entry) or is_field_record_entry(updated_entry):
        raise ValueError("plan_field_record_delta only accepts public main memories")

    normalized_touched_fields = {
        str(field_name or "").strip() for field_name in touched_field_names if str(field_name or "").strip()
    }
    prev_candidates = get_field_record_candidate_fields_for_memory_kind(
        str(previous_entry.get("memory_kind") or "")
    )
    next_candidates = get_field_record_candidate_fields_for_memory_kind(
        str(updated_entry.get("memory_kind") or "")
    )
    candidate_field_names = {
        field_name
        for field_name in normalized_touched_fields
        if field_name in set(next_candidates) or field_name in set(prev_candidates)
    }

    ordered_candidate_fields = [
        *[f for f in prev_candidates if f in candidate_field_names],
        *[f for f in next_candidates if f in candidate_field_names and f not in prev_candidates],
    ]
    delta_plan: dict[str, Any] = {
        "unchanged_fields": set(),
        "created_fields": set(),
        "updated_fields": set(),
        "deleted_fields": set(),
        "fields_to_delete": [],
        "fields_to_upsert": [],
        "removed_field_record_ids": [],
    }
    for field_name in ordered_candidate_fields:
        previous_field_entry = build_field_record_entry_for_field(previous_entry, field_name)
        updated_field_entry = build_field_record_entry_for_field(updated_entry, field_name)

        if (
            previous_field_entry is None
            and updated_field_entry is None
            or (
                previous_field_entry is not None
                and updated_field_entry is not None
                and field_name not in normalized_touched_fields
            )
        ):
            delta_plan["unchanged_fields"].add(field_name)
        elif previous_field_entry is None and updated_field_entry is not None:
            delta_plan["created_fields"].add(field_name)
            delta_plan["fields_to_upsert"].append(field_name)
        elif previous_field_entry is not None and updated_field_entry is None:
            delta_plan["deleted_fields"].add(field_name)
            delta_plan["fields_to_delete"].append(field_name)
            delta_plan["removed_field_record_ids"].append(str(previous_field_entry.get("id") or "").strip())
        elif previous_field_entry is not None:
            delta_plan["updated_fields"].add(field_name)
            delta_plan["fields_to_delete"].append(field_name)
            delta_plan["fields_to_upsert"].append(field_name)
            delta_plan["removed_field_record_ids"].append(str(previous_field_entry.get("id") or "").strip())

    return delta_plan


def synchronize_field_records(
    entries: list[dict[str, Any]],
    appended_source_ids: set[str] | None = None,
    deleted_source_ids: set[str] | None = None,
    updated_source_ids: set[str] | None = None,
    full_regenerate: bool = False,
) -> list[dict[str, Any]]:
    """Synchronize derived ``field_record`` entries with in-memory public entry mutations."""
    public_entries = list_public_entries(entries)
    public_entry_map = build_store_entry_map(public_entries)
    existing_field_entries = [
        entry
        for entry in entries
        if is_field_record_entry(entry)
        and str(entry.get("source_memory_id") or "").strip() in public_entry_map
    ]
    normalized_appended = {
        str(s or "").strip() for s in set(appended_source_ids or set()) if str(s or "").strip()
    }
    normalized_deleted = {
        str(s or "").strip() for s in set(deleted_source_ids or set()) if str(s or "").strip()
    }
    normalized_updated = {
        str(s or "").strip() for s in set(updated_source_ids or set()) if str(s or "").strip()
    }
    covered_source_ids = {
        str(entry.get("source_memory_id") or "").strip()
        for entry in existing_field_entries
        if str(entry.get("source_memory_id") or "").strip()
    }
    missing_covered_source_ids = [
        source_id
        for source_id in public_entry_map
        if source_id not in normalized_appended
        and source_id not in normalized_updated
        and source_id not in covered_source_ids
    ]
    if full_regenerate or missing_covered_source_ids:
        rebuilt_all: list[dict[str, Any]] = []
        for entry in public_entries:
            rebuilt_all.extend(build_field_record_entries(entry))
        return public_entries + rebuilt_all

    retained_field_entries = [
        entry
        for entry in existing_field_entries
        if str(entry.get("source_memory_id") or "").strip() not in normalized_appended
        and str(entry.get("source_memory_id") or "").strip() not in normalized_deleted
        and str(entry.get("source_memory_id") or "").strip() not in normalized_updated
    ]
    rebuilt_field_entries: list[dict[str, Any]] = []
    for entry in public_entries:
        entry_id = str(entry.get("id") or "").strip()
        if entry_id in normalized_appended or entry_id in normalized_updated:
            rebuilt_field_entries.extend(build_field_record_entries(entry))
    return public_entries + retained_field_entries + rebuilt_field_entries


def build_store_entry_map(entries: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Index memory records by their stripped non-empty ``id``."""
    return {str(entry.get("id")): entry for entry in entries if str(entry.get("id") or "").strip()}


def normalize_record_ids(record_ids: list[str] | None) -> list[str]:
    """Strip, deduplicate while preserving order, and require at least one record ID."""
    normalized_ids: list[str] = []
    seen_ids: set[str] = set()
    for record_id in list(record_ids or []):
        normalized_record_id = str(record_id or "").strip()
        if not normalized_record_id or normalized_record_id in seen_ids:
            continue
        normalized_ids.append(normalized_record_id)
        seen_ids.add(normalized_record_id)
    if not normalized_ids:
        raise ValueError("ids is required")
    return normalized_ids
