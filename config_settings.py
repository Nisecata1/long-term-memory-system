"""The editable YAML schema and lossless edits for ordinary scalar settings."""

from __future__ import annotations

import hashlib
import math
import os
from copy import deepcopy
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import parse_qsl, urlsplit

import yaml

from write_ahead_log import write_file


class ConfigError(Exception):
    """HTTP-mappable configuration validation or conflict error."""

    def __init__(self, status: int, code: str, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.field = field


GROUPS: dict[str, dict[str, type[Any]]] = {
    "server": {"name": str},
    "paths": dict.fromkeys(
        (
            "data_dir",
            "ai_memory_dir",
            "wal_dir",
            "timeline_path",
            "embeddings_path",
            "index_path",
            "meta_path",
        ),
        str,
    ),
    "storage": {"backend": str, "sqlite_path": str},
    "storage.mongodb": {"uri": str, "database": str},
    "storage.mongodb.local": {
        "auto_start": bool,
        "executable": str,
        "db_path": str,
        "log_path": str,
        "replica_set": str,
    },
    "embedding": {"device": str, "model_path": str},
    "memory": {"kind_values": list},
    "summary": {"tag_fallback_limit": int, "short_summary_max_length": int},
    "search": {"max_top_k": int, "min_similarity": float, "message_score_gap": float, "message_top_k": int},
    "retrieval": {
        "conversation_chunk_max_tokens": int,
        "conversation_chunk_overlap_tokens": int,
        "field_candidates": list,
        "field_labels": dict,
    },
    "results": {"returnMessageNum": int, "search_fields": list},
    "application": {
        "host": str,
        "port": int,
        "runtime_dir": str,
        "visible_console": bool,
        "startup_timeout_seconds": int,
        "preload_model": bool,
    },
    "migration": {"artifacts_dir": str},
    "security": {"managed_writes_only": bool, "mongodb_auth": bool, "credentials_file": str},
}
FIELD_TYPES = {f"{group}.{key}": kind for group, fields in GROUPS.items() for key, kind in fields.items()}
HOT = {
    "search.max_top_k": "MAX_TOP_K",
    "search.min_similarity": "SEARCH_MIN_SIMILARITY",
    "search.message_score_gap": "MESSAGE_SCORE_GAP",
    "search.message_top_k": "MESSAGE_TOP_K",
    "results.returnMessageNum": "RETURN_MESSAGE_NUM",
    "results.search_fields": "SEARCH_RESULT_FIELDS",
    "summary.tag_fallback_limit": "TAG_FALLBACK_LIMIT",
    "summary.short_summary_max_length": "SHORT_SUMMARY_MAX_LENGTH",
}
# The names on the left are the names used in MongoDB's verified file manifest.
ARTIFACTS = {
    "timeline.md": "timeline_path",
    "memory_embeddings.npy": "embeddings_path",
    "memory.faiss": "index_path",
    "meta_NpyRow-to-id.json": "meta_path",
}
DIRECTORY_FIELDS = {"paths.data_dir", "paths.wal_dir", *("paths." + leaf for leaf in ARTIFACTS.values())}


def get_field(document: dict[str, Any], name: str) -> Any:
    """Read a nested dotted configuration path or return None when absent."""
    current: Any = document
    for key in name.split("."):
        if not isinstance(current, dict) or key not in current:
            return None
        current = current[key]
    return current


def set_fields(document: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``document`` with dotted keys updated and YAML aliases detached."""

    def detach(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: detach(v) for k, v in value.items()}
        if isinstance(value, list):
            return [detach(v) for v in value]
        return value

    result: dict[str, Any] = detach(document)
    for field, value in updates.items():
        section = result
        *parents, key = field.split(".")
        for parent in parents:
            section = section.setdefault(parent, {})
        section[key] = deepcopy(value)
    return result


def visible_value(key: str, value: Any) -> Any:
    """Redact credentials embedded in MongoDB URIs before returning settings to clients."""
    if key == "storage.mongodb.uri" and isinstance(value, str):
        # URI options can also carry passwords or authentication tokens. Only display plain options.
        safe_options = {"replicaset", "directconnection", "retrywrites", "tls", "serverselectiontimeoutms"}
        if "@" in value or any(
            k.lower() not in safe_options for k, _ in parse_qsl(urlsplit(value).query, keep_blank_values=True)
        ):
            return None
    return value


def validate_updates(changes: dict[str, Any]) -> None:
    """Validate incoming configuration patch keys, types, and semantic constraints."""

    def invalid(message: str, field_key: str) -> NoReturn:
        raise ConfigError(422, "INVALID_CONFIG", message, field_key)

    for key, value in changes.items():
        expected = FIELD_TYPES.get(key)
        if expected is None:
            invalid("未知配置项。", key)
        if expected is float:
            if value is None and key == "search.min_similarity":
                continue
            try:
                finite = type(value) in (int, float) and math.isfinite(value)
            except OverflowError:
                finite = False
            if not finite:
                invalid("请填写有限数值。", key)
        elif type(value) is not expected:
            invalid("配置项的数据类型不正确。", key)
        if expected is str and (not value.strip() or "\x00" in value or "\n" in value or "\r" in value):
            invalid("请填写非空的单行文本。", key)
        if expected is list and (
            not value
            or any(type(v) is not str or not v.strip() for v in value)
            or len(set(value)) != len(value)
        ):
            invalid("请填写非空且不重复的名称列表。", key)
        if expected is dict and (
            not value
            or any(not isinstance(v, str) or not v.strip() or not k.strip() for k, v in value.items())
        ):
            invalid("每个字段都需要名称和标签。", key)
        if key == "application.startup_timeout_seconds" and value <= 0:
            invalid("启动等待时间必须大于零。", key)
        if key == "results.search_fields" and not {"id", "memory_kind"}.issubset(value):
            invalid("搜索结果必须包含 id 和 memory_kind。", key)
        if key == "memory.kind_values":
            supported = {"conversation", "field_record"}
            if (
                not set(value) <= supported
                or "field_record" not in value
                or not set(value) - {"field_record"}
            ):
                invalid("请选择已实现的记忆类型，并保留内部搜索所需的 field_record。", key)
        if key == "storage.mongodb.uri":
            try:
                uri = urlsplit(value)
                valid = bool(uri.scheme in {"mongodb", "mongodb+srv"} and uri.hostname)
            except ValueError:
                valid = False
            if not valid:
                invalid("请填写有效的 MongoDB 连接地址。", key)


def read_document(path: Path) -> tuple[bytes, dict[str, Any]]:
    """Read raw YAML bytes and parsed top-level mapping from ``path``."""
    raw = path.read_bytes()
    try:
        document = yaml.safe_load(raw)
    except (yaml.YAMLError, UnicodeError) as exc:
        raise ConfigError(422, "INVALID_CONFIG", "当前配置文件不是可解析的 YAML。") from exc
    if not isinstance(document, dict):
        raise ConfigError(422, "INVALID_CONFIG", "配置文件的顶层应为对象。")
    return raw, document


def revision(raw: bytes) -> str:
    """Compute SHA-256 revision token for raw YAML bytes."""
    return hashlib.sha256(raw).hexdigest()


def encode_updates(raw: bytes, updates: dict[str, Any], candidate: dict[str, Any]) -> bytes:
    """Keep unrelated comments, quoting and formatting when replacing existing YAML nodes."""
    source = raw.decode("utf-8-sig")
    root = yaml.compose(source, Loader=yaml.SafeLoader)
    spans: list[tuple[int, int, str]] = []
    for field, value in updates.items():
        node: yaml.Node | None = root
        for part in field.split("."):
            if not isinstance(node, yaml.MappingNode):
                node = None
                break
            node = next((child for label, child in node.value if label.value == part), None)
        if node is None:
            break
        start, end = node.start_mark.index, node.end_mark.index
        old = source[start:end]
        replacement = (
            yaml.safe_dump(value, allow_unicode=True, default_flow_style=True, sort_keys=False, width=100000)
            .rstrip()
            .removesuffix("\n...")
            .rstrip()
        )
        spans.append((start, end, replacement + old[len(old.rstrip()) :]))
    else:
        edited = source
        for start, end, replacement in sorted(spans, reverse=True):
            edited = edited[:start] + replacement + edited[end:]
        try:
            if yaml.safe_load(edited) == candidate:
                return (b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b"") + edited.encode("utf-8")
        except yaml.YAMLError:
            pass
    # Older configs may omit optional sections; serialize the complete merged document in this case.
    return yaml.safe_dump(candidate, allow_unicode=True, sort_keys=False).encode("utf-8")


def persist(path: Path, content: bytes) -> None:
    """Atomically replace ``path`` while preserving restrictive permissions."""

    def write_private(staging: Path) -> None:
        with os.fdopen(os.open(staging, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
            stream.write(content)
        if path.is_file():
            os.chmod(staging, path.stat().st_mode & 0o777)

    write_file(path, write_private)
