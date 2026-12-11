"""FAISS vector indexing, incremental embedding cache reuse, and rebuild lifecycle."""

from __future__ import annotations

import json
import os
import sys
import threading
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import faiss
import numpy as np

from dialogue_records import (
    build_chat_dialogue_field_record_entries,
    build_field_record_entries,
    build_indexable_entry_payloads,
    build_retrieval_text,
    is_field_record_entry,
    normalize_store_entry,
    plan_field_record_delta,
    save_fieldRecord,
)
from embedding_utils import l2_normalize, release_cuda_cache
from process_locking import (
    cross_process_write_lock,
    is_process_alive,
    is_write_lock_held,
    write_embeddings_atomic,
    write_json_atomic,
)
from runtime_config import (
    BACKGROUND_REBUILD_MODE,
    CONVERSATION_DIALOGUE_FIELD_NAME,
    REBUILD_STALE_GRACE_SECONDS,
)
from timeline_renderer import build_timeline_markdown_from_batches, sort_entries
from write_ahead_log import artifact_path as wal_artifact_path
from write_ahead_log import current_write, durable_remove, write_file


def _facade_attr(name: str) -> Any:
    facade = sys.modules.get("server_utils")
    if facade is not None and hasattr(facade, name):
        return getattr(facade, name)
    raise RuntimeError(f"Runtime attribute '{name}' is unavailable; call configure_runtime() first.")


def _now_iso() -> str:
    return str(_facade_attr("now_iso")())


def _release_cuda_cache() -> None:
    facade = sys.modules.get("server_utils")
    hook = getattr(facade, "release_cuda_cache", None) if facade is not None else None
    if callable(hook):
        hook()
        return
    release_cuda_cache()


def build_rebuild_state_snapshot(
    state: str,
    mode: str = "",
    started_at: str = "",
    finished_at: str = "",
    last_error: str = "",
    target_entry_count: int = 0,
    worker_pid: int = 0,
    index_refresh_reason: str = "",
    missing_entry_count: int = 0,
) -> dict[str, Any]:
    """Create a canonical ``rebuild_state.json`` status dictionary."""
    return {
        "state": str(state or "").strip() or "idle",
        "mode": str(mode or "").strip(),
        "index_refresh_reason": str(index_refresh_reason or "").strip(),
        "started_at": str(started_at or "").strip(),
        "finished_at": str(finished_at or "").strip(),
        "last_error": str(last_error or "").strip(),
        "target_entry_count": int(target_entry_count or 0),
        "missing_entry_count": int(missing_entry_count or 0),
        "worker_pid": int(worker_pid or 0),
    }


def write_rebuild_state(snapshot: dict[str, Any]) -> None:
    """Persist ``snapshot`` atomically to ``REBUILD_STATE_PATH``."""
    write_json_atomic(_facade_attr("REBUILD_STATE_PATH"), snapshot)


def rebuild_snapshot_is_stale(snapshot: dict[str, Any]) -> bool:
    """Return True when a ``running`` snapshot has exceeded the grace window."""
    started_at = str(snapshot.get("started_at") or "").strip()
    if not started_at:
        return True
    try:
        started_time = datetime.fromisoformat(started_at)
    except ValueError:
        return True
    return (datetime.now() - started_time).total_seconds() >= REBUILD_STALE_GRACE_SECONDS


def load_rebuild_state() -> dict[str, Any]:
    """Load the index rebuild snapshot and auto-mark orphaned worker runs as failed."""
    rebuild_state_path: Path = _facade_attr("REBUILD_STATE_PATH")
    if not rebuild_state_path.exists():
        return build_rebuild_state_snapshot(state="idle", finished_at=_now_iso())

    try:
        with rebuild_state_path.open("r", encoding="utf-8") as handle:
            raw_snapshot = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        failed_snapshot = build_rebuild_state_snapshot(
            state="failed",
            mode=BACKGROUND_REBUILD_MODE,
            finished_at=_now_iso(),
            last_error=f"rebuild_state.json is unreadable: {exc}",
            worker_pid=os.getpid(),
        )
        write_rebuild_state(failed_snapshot)
        return failed_snapshot

    if not isinstance(raw_snapshot, dict):
        failed_snapshot = build_rebuild_state_snapshot(
            state="failed",
            mode=BACKGROUND_REBUILD_MODE,
            finished_at=_now_iso(),
            last_error="rebuild_state.json must contain an object.",
            worker_pid=os.getpid(),
        )
        write_rebuild_state(failed_snapshot)
        return failed_snapshot

    snapshot = build_rebuild_state_snapshot(
        state=str(raw_snapshot.get("state") or "idle"),
        mode=str(raw_snapshot.get("mode") or ""),
        index_refresh_reason=str(raw_snapshot.get("index_refresh_reason") or ""),
        started_at=str(raw_snapshot.get("started_at") or ""),
        finished_at=str(raw_snapshot.get("finished_at") or ""),
        last_error=str(raw_snapshot.get("last_error") or ""),
        target_entry_count=int(raw_snapshot.get("target_entry_count") or 0),
        missing_entry_count=int(raw_snapshot.get("missing_entry_count") or 0),
        worker_pid=int(raw_snapshot.get("worker_pid") or 0),
    )
    worker_pid = int(snapshot.get("worker_pid") or 0)
    if (
        snapshot["state"] == "running"
        and worker_pid != os.getpid()
        and not is_process_alive(worker_pid)
        and not is_write_lock_held()
        and rebuild_snapshot_is_stale(snapshot)
    ):
        failed_snapshot = build_rebuild_state_snapshot(
            state="failed",
            mode=str(snapshot.get("mode") or BACKGROUND_REBUILD_MODE),
            index_refresh_reason=str(snapshot.get("index_refresh_reason") or ""),
            started_at=str(snapshot.get("started_at") or ""),
            finished_at=_now_iso(),
            last_error="Previous process exited while background index rebuild was still running.",
            target_entry_count=int(snapshot.get("target_entry_count") or 0),
            missing_entry_count=int(snapshot.get("missing_entry_count") or 0),
            worker_pid=os.getpid(),
        )
        write_rebuild_state(failed_snapshot)
        return failed_snapshot
    return snapshot


def ensure_write_operations_allowed() -> None:
    """Reject mutating operations while a background full rebuild is running."""
    rebuild_state = load_rebuild_state()
    if str(rebuild_state.get("state") or "").strip() == "running":
        raise RuntimeError(
            "Index rebuild is still running. Save, update, and delete are temporarily unavailable; retry later."
        )


def load_current_index_stats() -> dict[str, int]:
    """Read entry count and vector dimensionality from the current ``meta`` JSON file."""
    current_stats = {"count": 0, "dim": 0}
    meta_path: Path = _facade_attr("META_PATH")
    if not meta_path.exists():
        return current_stats
    try:
        with meta_path.open("r", encoding="utf-8") as handle:
            current_meta = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return current_stats
    if not isinstance(current_meta, dict):
        return current_stats
    row_to_id = current_meta.get("row_to_id")
    if isinstance(row_to_id, list) and all(
        isinstance(row_item, str) and str(row_item or "").strip() for row_item in row_to_id
    ):
        current_stats["count"] = len(row_to_id)
    current_stats["dim"] = int(current_meta.get("dim") or 0)
    return current_stats


def build_background_rebuild_notice(
    index_refresh_reason: str = "cache_unavailable",
    missing_entry_count: int = 0,
) -> dict[str, Any]:
    """Build the API response notice indicating an asynchronous index rebuild is active."""
    notice: dict[str, Any] = {
        "index_refresh_state": "rebuilding",
        "index_refresh_mode": BACKGROUND_REBUILD_MODE,
        "index_refresh_reason": str(index_refresh_reason or "").strip(),
        "search_available": False,
        "message": "主数据已写入，向量索引正在后台重建；重建完成前 search 不可用。",
    }
    if missing_entry_count:
        notice["missing_entry_count"] = int(missing_entry_count)
    return notice


def run_background_full_rebuild(
    started_at: str,
    model_path: str,
    target_entry_count: int,
    index_refresh_reason: str = "cache_unavailable",
    missing_entry_count: int = 0,
) -> None:
    """Execute a full vector index rebuild inside a background worker thread."""
    scope = current_write.get()
    with cross_process_write_lock(timeout_seconds=180) if scope else nullcontext():
        try:
            if scope and scope.record is not None:
                scope.coordinator.assert_committed(scope.record)
                rebuild_stats = _facade_attr("rebuild_committed_index")(model_path=model_path)
            else:
                rebuild_stats = _facade_attr("rebuild_vector_index")(model_path=model_path)
            completed = build_rebuild_state_snapshot(
                state="idle",
                mode=BACKGROUND_REBUILD_MODE,
                index_refresh_reason=index_refresh_reason,
                started_at=started_at,
                finished_at=_now_iso(),
                target_entry_count=int(rebuild_stats["count"]),
                missing_entry_count=missing_entry_count,
                worker_pid=os.getpid(),
            )
            if scope and scope.record is not None:
                scope.coordinator.finish(scope.record, completed)
            else:
                write_rebuild_state(completed)
        except Exception as exc:
            if (
                scope
                and scope.record is not None
                and scope.coordinator.state.find_one(
                    {"_id": "index_integrity", "status": "pending", "token": scope.record["operation_id"]}
                )
                is None
            ):
                return
            write_rebuild_state(
                build_rebuild_state_snapshot(
                    state="failed",
                    mode=BACKGROUND_REBUILD_MODE,
                    index_refresh_reason=index_refresh_reason,
                    started_at=started_at,
                    finished_at=_now_iso(),
                    last_error=f"{type(exc).__name__}: {exc}",
                    target_entry_count=target_entry_count,
                    missing_entry_count=missing_entry_count,
                    worker_pid=os.getpid(),
                )
            )


def launch_background_full_rebuild(
    model_path: str,
    target_entry_count: int,
    index_refresh_reason: str = "cache_unavailable",
    missing_entry_count: int = 0,
) -> dict[str, Any]:
    """Start the background rebuild thread and immediately return a status notice."""
    from contextvars import copy_context

    facade = sys.modules.get("server_utils")
    rebuild_lock = _facade_attr("_BACKGROUND_REBUILD_LOCK")
    with rebuild_lock:
        current_state = load_rebuild_state()
        if str(current_state.get("state") or "").strip() == "running":
            raise RuntimeError("Index rebuild is already running. Retry after it finishes.")

        started_at = _now_iso()
        running_snapshot = build_rebuild_state_snapshot(
            state="running",
            mode=BACKGROUND_REBUILD_MODE,
            index_refresh_reason=index_refresh_reason,
            started_at=started_at,
            target_entry_count=target_entry_count,
            missing_entry_count=missing_entry_count,
            worker_pid=os.getpid(),
        )
        write_rebuild_state(running_snapshot)

        worker = threading.Thread(
            target=copy_context().run,
            args=(
                run_background_full_rebuild,
                started_at,
                model_path,
                target_entry_count,
                index_refresh_reason,
                missing_entry_count,
            ),
            name="long-term-memory-system-background-rebuild",
            daemon=True,
        )
        try:
            worker.start()
        except Exception as exc:
            failed_snapshot = build_rebuild_state_snapshot(
                state="failed",
                mode=BACKGROUND_REBUILD_MODE,
                index_refresh_reason=index_refresh_reason,
                started_at=started_at,
                finished_at=_now_iso(),
                last_error=f"Failed to start background rebuild thread: {exc}",
                target_entry_count=target_entry_count,
                missing_entry_count=missing_entry_count,
                worker_pid=os.getpid(),
            )
            write_rebuild_state(failed_snapshot)
            raise RuntimeError("Failed to start background index rebuild.") from exc

        if facade is not None:
            cast(Any, facade)._BACKGROUND_REBUILD_THREAD = worker
    return build_background_rebuild_notice(index_refresh_reason, missing_entry_count)


def write_vector_meta(
    entry_ids: list[str],
    model_path: str,
    embedding_model_fingerprint: str,
    dim: int,
    *,
    output: Path | None = None,
) -> None:
    """Write ``meta_NpyRow-to-id.json`` capturing model fingerprint, policy signatures, and row order."""
    scope = current_write.get()
    derivation_sig = (
        scope.record["field_policy"]
        if scope and scope.record is not None
        else _facade_attr("FIELD_RECORD_DERIVATION_SIGNATURE")
    )
    meta = {
        "model": model_path,
        "embedding_model_fingerprint": embedding_model_fingerprint,
        "dim": int(dim),
        "normalized": True,
        "retrieval_field_signature": _facade_attr("RETRIEVAL_FIELD_SIGNATURE"),
        "field_record_derivation_signature": derivation_sig,
        "row_to_id": list(entry_ids),
    }
    write_json_atomic(output or _facade_attr("META_PATH"), meta)


def load_reusable_embedding_cache_with_reason(
    embedding_model_fingerprint: str,
) -> tuple[tuple[np.ndarray, list[str]] | None, str]:
    """Validate and load the persisted ``.npy`` matrix + ``row_to_id`` list for reuse."""
    embeddings_path: Path = _facade_attr("EMBEDDINGS_PATH")
    meta_path: Path = _facade_attr("META_PATH")
    if not embeddings_path.exists() or not meta_path.exists():
        return None, "cache_unavailable"

    try:
        with embeddings_path.open("rb") as handle:
            embeddings = np.load(handle, allow_pickle=False)
    except (OSError, ValueError):
        return None, "cache_unavailable"

    if not isinstance(embeddings, np.ndarray) or embeddings.ndim != 2:
        return None, "payload_invalid"

    try:
        with meta_path.open("r", encoding="utf-8") as handle:
            meta = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None, "cache_unavailable"

    if not isinstance(meta, dict):
        return None, "payload_invalid"
    if (
        str(meta.get("embedding_model_fingerprint") or "").strip()
        != str(embedding_model_fingerprint or "").strip()
    ):
        return None, "signature_mismatch"
    if str(meta.get("retrieval_field_signature") or "") != _facade_attr("RETRIEVAL_FIELD_SIGNATURE"):
        return None, "signature_mismatch"
    if str(meta.get("field_record_derivation_signature") or "") != _facade_attr(
        "FIELD_RECORD_DERIVATION_SIGNATURE"
    ):
        return None, "signature_mismatch"

    row_to_id = meta.get("row_to_id")
    if not isinstance(row_to_id, list):
        return None, "payload_invalid"
    if not all(isinstance(row_item, str) and str(row_item or "").strip() for row_item in row_to_id):
        return None, "payload_invalid"
    row_ids = [str(row_item or "").strip() for row_item in row_to_id]

    normalized_embeddings = np.asarray(embeddings, dtype="float32")
    if normalized_embeddings.shape[0] != len(row_ids):
        return None, "payload_invalid"

    dim = int(meta.get("dim") or 0)
    if not dim or normalized_embeddings.shape[1] != dim:
        return None, "payload_invalid"

    return (normalized_embeddings, row_ids), ""


def load_reusable_embedding_cache(
    embedding_model_fingerprint: str,
) -> tuple[np.ndarray, list[str]] | None:
    """Return ``(embeddings, row_to_id)`` when cache validation passes, else ``None``."""
    cache_state, _ = load_reusable_embedding_cache_with_reason(embedding_model_fingerprint)
    return cache_state


def collect_missing_indexable_payloads(
    current_entry_ids: list[str],
    cached_vector_by_id: dict[str, np.ndarray],
    pending_entry_ids: set[str] | None = None,
) -> tuple[list[tuple[str, dict[str, Any], str]], list[str]]:
    """Fetch entries required by the index that are missing from the vector cache."""
    known_entry_ids = set(cached_vector_by_id)
    known_entry_ids.update(pending_entry_ids or set())
    missing_entry_ids = [
        entry_id for entry_id in current_entry_ids if entry_id and entry_id not in known_entry_ids
    ]
    if not missing_entry_ids:
        return [], []
    missing_entries = _facade_attr("fetch_store_entries_by_ids")(missing_entry_ids)
    return build_indexable_entry_payloads(missing_entries), missing_entry_ids


def rebuild_index_from_embeddings(
    entry_ids: list[str],
    embeddings: np.ndarray,
    model_path: str,
    embedding_model_fingerprint: str,
    *,
    output_paths: dict[str, Path] | None = None,
) -> dict[str, Any]:
    """Write ``memory_embeddings.npy``, ``memory.faiss``, and ``meta_NpyRow-to-id.json`` atomically."""
    from app_security import require_managed_runtime

    require_managed_runtime(_facade_attr("PROJECT_CONFIG"))
    paths = output_paths or {
        "memory_embeddings.npy": _facade_attr("EMBEDDINGS_PATH"),
        "memory.faiss": _facade_attr("INDEX_PATH"),
        "meta_NpyRow-to-id.json": _facade_attr("META_PATH"),
    }
    if not entry_ids:
        for artifact_path in paths.values():
            durable_remove(wal_artifact_path(artifact_path))
        return {"count": 0, "dim": 0}

    normalized_embeddings = l2_normalize(np.asarray(embeddings, dtype="float32")).astype("float32")
    if normalized_embeddings.ndim != 2:
        raise RuntimeError("Embedding cache must be a 2D float32 matrix.")
    if normalized_embeddings.shape[0] != len(entry_ids):
        raise RuntimeError("Embedding cache row count does not match current entry count.")

    dim = int(normalized_embeddings.shape[1])
    write_embeddings_atomic(paths["memory_embeddings.npy"], normalized_embeddings)
    index = faiss.IndexFlatIP(dim)
    index.add(normalized_embeddings)
    write_file(paths["memory.faiss"], lambda destination: faiss.write_index(index, str(destination)))
    write_vector_meta(
        entry_ids,
        model_path,
        embedding_model_fingerprint,
        dim,
        output=paths["meta_NpyRow-to-id.json"],
    )
    return {"count": len(entry_ids), "dim": dim}


def regenerate_all_field_records_for_current_policy(
    model_path: str,
    dialogue_tokenizer: Any | None = None,
) -> None:
    """Regenerate all internal ``field_record`` entries from public records under active policy."""
    store = _facade_attr("get_memory_store")()
    scope = current_write.get()
    transaction_context = scope.coordinator.transaction(scope, []) if scope else store.transaction()
    with transaction_context as transaction:
        public_entries = store.fetch_all_public_entries(transaction)
        regenerated_field_entries: list[dict[str, Any]] = []
        for public_entry in public_entries:
            regenerated_field_entries.extend(
                build_field_record_entries(
                    public_entry,
                    dialogue_tokenizer=dialogue_tokenizer,
                    model_path=model_path,
                )
            )
        store.clear_field_records(transaction)
        if regenerated_field_entries:
            _facade_attr("upsert_field_record_rows")(regenerated_field_entries, connection=transaction)


def rebuild_committed_index(
    embedder: Any | None = None,
    model_path: str | None = None,
    *,
    output_paths: dict[str, Path] | None = None,
) -> dict[str, Any]:
    """Build vector files from committed database entries in batches."""
    resolved_model_path = model_path or _facade_attr("resolve_embed_model_path")()
    fingerprint = _facade_attr("build_embedding_model_fingerprint")(resolved_model_path)
    ordered_entry_ids: list[str] = []
    embedding_batches: list[np.ndarray] = []
    resolved_embedder = embedder
    try:
        for entry_batch in _facade_attr("iter_index_entries_in_batches")():
            indexable_payloads = build_indexable_entry_payloads(entry_batch)
            if not indexable_payloads:
                continue
            if resolved_embedder is None:
                resolved_embedder = _facade_attr("get_embedder")(
                    resolved_model_path,
                    _facade_attr("resolve_embed_device")(),
                )
            ordered_entry_ids.extend([entry_id for entry_id, _, _ in indexable_payloads])
            batch_embeddings = _facade_attr("encode_texts")(
                [retrieval_text for _, _, retrieval_text in indexable_payloads],
                resolved_embedder,
            )
            embedding_batches.append(batch_embeddings)
    finally:
        _release_cuda_cache()

    if not ordered_entry_ids:
        return rebuild_index_from_embeddings(
            [],
            np.empty((0, 0), dtype="float32"),
            resolved_model_path,
            fingerprint,
            output_paths=output_paths,
        )
    rebuilt_embeddings = np.vstack(embedding_batches).astype("float32")
    return rebuild_index_from_embeddings(
        ordered_entry_ids,
        rebuilt_embeddings,
        resolved_model_path,
        fingerprint,
        output_paths=output_paths,
    )


def rebuild_vector_index(
    entries: list[dict[str, Any]] | None = None,
    embedder: Any | None = None,
    model_path: str | None = None,
) -> dict[str, Any]:
    """Rebuild FAISS/NumPy index either from the live store or a supplied entry list."""
    resolved_model_path = model_path or _facade_attr("resolve_embed_model_path")()
    fingerprint = _facade_attr("build_embedding_model_fingerprint")(resolved_model_path)
    if entries is None:
        dialogue_tokenizer = getattr(embedder, "tokenizer", None) if embedder is not None else None
        regenerate_all_field_records_for_current_policy(
            resolved_model_path,
            dialogue_tokenizer=dialogue_tokenizer,
        )
        return rebuild_committed_index(embedder=embedder, model_path=resolved_model_path)
    if not entries:
        return rebuild_index_from_embeddings(
            [],
            np.empty((0, 0), dtype="float32"),
            resolved_model_path,
            fingerprint,
        )

    resolved_embedder = embedder or _facade_attr("get_embedder")(
        resolved_model_path,
        _facade_attr("resolve_embed_device")(),
    )
    ordered = sort_entries(entries)
    indexable_payloads = build_indexable_entry_payloads(ordered)
    if not indexable_payloads:
        return rebuild_index_from_embeddings(
            [],
            np.empty((0, 0), dtype="float32"),
            resolved_model_path,
            fingerprint,
        )
    embeddings = _facade_attr("encode_texts")(
        [retrieval_text for _, _, retrieval_text in indexable_payloads],
        resolved_embedder,
    )
    return rebuild_index_from_embeddings(
        [entry_id for entry_id, _, _ in indexable_payloads],
        embeddings,
        resolved_model_path,
        fingerprint,
    )


def _apply_store_mutations(
    *,
    resolved_model_path: str,
    dialogue_tokenizer: Any,
    normalized_appended_entry: dict[str, Any] | None,
    normalized_previous_entry: dict[str, Any] | None,
    normalized_updated_entry: dict[str, Any] | None,
    deleted_id_set: set[str],
    normalized_updated_source_ids: set[str],
    normalized_updated_field_names: set[str],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Persist main-record mutations and affected derived ``field_record`` entries in one transaction."""
    updated_field_record_delta: dict[str, Any] = {
        "unchanged_fields": set(),
        "created_fields": set(),
        "updated_fields": set(),
        "deleted_fields": set(),
        "fields_to_delete": [],
        "fields_to_upsert": [],
        "removed_field_record_ids": [],
    }
    updated_field_record_entries_for_vector: list[dict[str, Any]] = []

    scope = current_write.get()
    store = _facade_attr("get_memory_store")()
    affected_ids = deleted_id_set | {
        entry["id"] for entry in (normalized_appended_entry, normalized_updated_entry) if entry
    }
    transaction = scope.coordinator.transaction(scope, affected_ids) if scope else store.transaction()
    with transaction as connection:
        if deleted_id_set:
            _facade_attr("delete_store_entries_by_ids")(list(deleted_id_set), connection=connection)
            _facade_attr("delete_field_records_by_source_ids")(list(deleted_id_set), connection=connection)
        if normalized_appended_entry is not None:
            _facade_attr("upsert_store_entries")([normalized_appended_entry], connection=connection)
        if normalized_updated_entry is not None:
            _facade_attr("upsert_store_entries")([normalized_updated_entry], connection=connection)

        refreshed_field_entries: list[dict[str, Any]] = []
        if normalized_appended_entry is not None and not is_field_record_entry(normalized_appended_entry):
            refreshed_field_entries.extend(
                build_field_record_entries(
                    normalized_appended_entry,
                    dialogue_tokenizer=dialogue_tokenizer,
                    model_path=resolved_model_path,
                )
            )
        if (
            normalized_updated_entry is not None
            and normalized_previous_entry is not None
            and not is_field_record_entry(normalized_updated_entry)
        ):
            updated_field_record_delta = plan_field_record_delta(
                previous_entry=normalized_previous_entry,
                updated_entry=normalized_updated_entry,
                touched_field_names=normalized_updated_field_names,
            )
            updated_source_memory_id = str(normalized_updated_entry.get("id") or "").strip()
            if updated_field_record_delta["fields_to_delete"]:
                _facade_attr("delete_field_records_by_source_and_fields")(
                    updated_source_memory_id,
                    updated_field_record_delta["fields_to_delete"],
                    connection=connection,
                )
            for field_name in updated_field_record_delta["fields_to_upsert"]:
                saved_field_entry = save_fieldRecord(
                    normalized_updated_entry,
                    field_name,
                    connection=connection,
                )
                if saved_field_entry is not None:
                    updated_field_record_entries_for_vector.append(saved_field_entry)
            if CONVERSATION_DIALOGUE_FIELD_NAME in normalized_updated_field_names:
                removed_dialogue_ids = _facade_attr("fetch_field_record_ids_by_source_and_fields")(
                    updated_source_memory_id,
                    {CONVERSATION_DIALOGUE_FIELD_NAME},
                    connection=connection,
                )
                _facade_attr("delete_field_records_by_source_and_fields")(
                    updated_source_memory_id,
                    {CONVERSATION_DIALOGUE_FIELD_NAME},
                    connection=connection,
                )
                rebuilt_dialogue_entries = build_chat_dialogue_field_record_entries(
                    normalized_updated_entry,
                    dialogue_tokenizer,
                    resolved_model_path,
                )
                if rebuilt_dialogue_entries:
                    _facade_attr("upsert_store_entries")(rebuilt_dialogue_entries, connection=connection)
                    updated_field_record_entries_for_vector.extend(rebuilt_dialogue_entries)
                updated_field_record_delta["removed_field_record_ids"].extend(removed_dialogue_ids)
        elif normalized_updated_entry is not None and not is_field_record_entry(normalized_updated_entry):
            if normalized_updated_source_ids:
                _facade_attr("delete_field_records_by_source_ids")(
                    list(normalized_updated_source_ids),
                    connection=connection,
                )
            refreshed_field_entries.extend(
                build_field_record_entries(
                    normalized_updated_entry,
                    dialogue_tokenizer=dialogue_tokenizer,
                    model_path=resolved_model_path,
                )
            )
            updated_field_record_entries_for_vector = list(refreshed_field_entries)
        if refreshed_field_entries:
            _facade_attr("upsert_store_entries")(refreshed_field_entries, connection=connection)

    return updated_field_record_delta, updated_field_record_entries_for_vector


def _launch_fallback_rebuild(
    resolved_model_path: str,
    target_entry_count: int,
    reason: str,
    missing_entry_count: int = 0,
) -> tuple[dict[str, int], dict[str, Any]]:
    notice = _facade_attr("launch_background_full_rebuild")(
        resolved_model_path,
        target_entry_count,
        reason,
        missing_entry_count=missing_entry_count,
    )
    return load_current_index_stats(), notice


def _try_incremental_append_vectors(
    *,
    current_entry_ids: list[str],
    cached_embeddings: np.ndarray,
    cached_row_ids: list[str],
    embedder: Any | None,
    resolved_model_path: str,
    fingerprint: str,
) -> tuple[dict[str, int], dict[str, Any] | None]:
    cached_vector_by_id = {row_id: cached_embeddings[i] for i, row_id in enumerate(cached_row_ids)}
    new_entry_ids = [eid for eid in current_entry_ids if eid and eid not in cached_vector_by_id]
    new_entry_id_set = set(new_entry_ids)

    safe = (
        bool(new_entry_ids)
        and len(cached_row_ids) + len(new_entry_ids) == len(current_entry_ids)
        and all(eid and (eid in cached_vector_by_id or eid in new_entry_id_set) for eid in current_entry_ids)
    )
    if not safe:
        return _launch_fallback_rebuild(
            resolved_model_path,
            len(current_entry_ids),
            "missing_ids",
            missing_entry_count=len(new_entry_ids),
        )

    resolved_embedder = embedder or _facade_attr("get_embedder")(
        resolved_model_path,
        _facade_attr("resolve_embed_device")(),
    )
    new_entries = _facade_attr("fetch_store_entries_by_ids")(new_entry_ids)
    new_entry_payloads = build_indexable_entry_payloads(new_entries)
    if len(new_entry_payloads) != len(new_entry_ids):
        return _launch_fallback_rebuild(
            resolved_model_path,
            len(current_entry_ids),
            "payload_invalid",
            missing_entry_count=len(new_entry_ids),
        )

    new_embeddings = _facade_attr("encode_texts")(
        [retrieval_text for _, _, retrieval_text in new_entry_payloads],
        resolved_embedder,
    )
    for index, (entry_id, _, _) in enumerate(new_entry_payloads):
        cached_vector_by_id[entry_id] = new_embeddings[index]
    rebuilt_embeddings = np.vstack([cached_vector_by_id[eid] for eid in current_entry_ids]).astype("float32")
    stats = rebuild_index_from_embeddings(
        current_entry_ids, rebuilt_embeddings, resolved_model_path, fingerprint
    )
    return stats, None


def _try_incremental_delete_vectors(
    *,
    current_entry_ids: list[str],
    deleted_id_set: set[str],
    cached_embeddings: np.ndarray,
    cached_row_ids: list[str],
    resolved_model_path: str,
    fingerprint: str,
) -> tuple[dict[str, int], dict[str, Any] | None]:
    cached_vector_by_id = {row_id: cached_embeddings[i] for i, row_id in enumerate(cached_row_ids)}
    for deleted_id in deleted_id_set:
        cached_vector_by_id.pop(deleted_id, None)
    if all(eid and eid in cached_vector_by_id for eid in current_entry_ids):
        rebuilt_embeddings = np.vstack([cached_vector_by_id[eid] for eid in current_entry_ids]).astype(
            "float32"
        )
        stats = rebuild_index_from_embeddings(
            current_entry_ids,
            rebuilt_embeddings,
            resolved_model_path,
            fingerprint,
        )
        return stats, None
    return _launch_fallback_rebuild(resolved_model_path, len(current_entry_ids), "missing_ids")


def _try_incremental_update_vectors(
    *,
    current_entry_ids: list[str],
    current_entry_id_set: set[str],
    cached_embeddings: np.ndarray,
    cached_row_ids: list[str],
    normalized_previous_entry: dict[str, Any] | None,
    normalized_updated_entry: dict[str, Any],
    updated_field_record_delta: dict[str, Any],
    updated_field_record_entries_for_vector: list[dict[str, Any]],
    embedder: Any | None,
    resolved_model_path: str,
    fingerprint: str,
) -> tuple[dict[str, int], dict[str, Any] | None]:
    cached_vector_by_id = {row_id: cached_embeddings[i] for i, row_id in enumerate(cached_row_ids)}
    removed_ids = [
        str(record_id or "").strip()
        for record_id in updated_field_record_delta["removed_field_record_ids"]
        if str(record_id or "").strip()
    ]
    main_text_changed = normalized_previous_entry is None or build_retrieval_text(
        normalized_previous_entry
    ) != build_retrieval_text(normalized_updated_entry)
    reencoded_entries = list(updated_field_record_entries_for_vector)
    if main_text_changed:
        reencoded_entries.insert(0, normalized_updated_entry)
    reencoded_payloads = build_indexable_entry_payloads(reencoded_entries)
    reencoded_id_set = {entry_id for entry_id, _, _ in reencoded_payloads}

    for removed_id in removed_ids:
        cached_vector_by_id.pop(removed_id, None)

    missing_payloads, missing_ids = collect_missing_indexable_payloads(
        current_entry_ids,
        cached_vector_by_id,
        reencoded_id_set,
    )
    if len(missing_payloads) == len(missing_ids):
        reencoded_payloads.extend(missing_payloads)
        reencoded_id_set.update(entry_id for entry_id, _, _ in missing_payloads)

    stale_cached_ids = [eid for eid in cached_vector_by_id if eid not in current_entry_id_set]
    if stale_cached_ids:
        return _launch_fallback_rebuild(
            resolved_model_path,
            len(current_entry_ids),
            "missing_ids",
            missing_entry_count=len(stale_cached_ids),
        )

    all_covered = all(
        eid and (eid in cached_vector_by_id or eid in reencoded_id_set) for eid in current_entry_ids
    )
    if not all_covered:
        return _launch_fallback_rebuild(
            resolved_model_path,
            len(current_entry_ids),
            "payload_invalid" if missing_ids else "missing_ids",
            missing_entry_count=len(missing_ids),
        )

    if reencoded_payloads:
        resolved_embedder = embedder or _facade_attr("get_embedder")(
            resolved_model_path,
            _facade_attr("resolve_embed_device")(),
        )
        updated_embeddings = _facade_attr("encode_texts")(
            [retrieval_text for _, _, retrieval_text in reencoded_payloads],
            resolved_embedder,
        )
        for index, (entry_id, _, _) in enumerate(reencoded_payloads):
            cached_vector_by_id[entry_id] = updated_embeddings[index]
    rebuilt_embeddings = np.vstack([cached_vector_by_id[eid] for eid in current_entry_ids]).astype("float32")
    stats = rebuild_index_from_embeddings(
        current_entry_ids, rebuilt_embeddings, resolved_model_path, fingerprint
    )
    return stats, None


def update_store_and_rebuild(
    embedder: Any | None = None,
    model_path: str | None = None,
    appended_entry: dict[str, Any] | None = None,
    previous_entry: dict[str, Any] | None = None,
    updated_entry: dict[str, Any] | None = None,
    deleted_ids: list[str] | None = None,
    updated_source_ids: set[str] | None = None,
    updated_field_names: set[str] | list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Commit a database write/update/delete, refresh timeline Markdown, and update vector files."""
    _facade_attr("ensure_sqlite_store_ready")()
    resolved_model_path = model_path or _facade_attr("resolve_embed_model_path")()
    normalized_appended_entry = normalize_store_entry(appended_entry) if appended_entry is not None else None
    normalized_previous_entry = previous_entry if previous_entry is not None else None
    normalized_updated_entry = normalize_store_entry(updated_entry) if updated_entry is not None else None
    deleted_id_set = {str(rid or "").strip() for rid in deleted_ids or [] if str(rid or "").strip()}
    normalized_updated_source_ids = {
        str(sid or "").strip() for sid in set(updated_source_ids or set()) if str(sid or "").strip()
    }
    normalized_updated_field_names = {
        str(fn or "").strip() for fn in set(updated_field_names or set()) if str(fn or "").strip()
    }

    needs_dialogue_tokenizer = any(
        entry is not None
        and str(entry.get("memory_kind") or "").strip() == "conversation"
        and isinstance(entry.get("raw_dialogue"), dict)
        for entry in (normalized_appended_entry, normalized_updated_entry)
    )
    dialogue_tokenizer = getattr(embedder, "tokenizer", None) if embedder is not None else None
    if needs_dialogue_tokenizer and dialogue_tokenizer is None:
        dialogue_tokenizer = _facade_attr("get_embedding_tokenizer")(resolved_model_path)

    delta, vector_field_entries = _apply_store_mutations(
        resolved_model_path=resolved_model_path,
        dialogue_tokenizer=dialogue_tokenizer,
        normalized_appended_entry=normalized_appended_entry,
        normalized_previous_entry=normalized_previous_entry,
        normalized_updated_entry=normalized_updated_entry,
        deleted_id_set=deleted_id_set,
        normalized_updated_source_ids=normalized_updated_source_ids,
        normalized_updated_field_names=normalized_updated_field_names,
    )

    current_entry_ids = _facade_attr("fetch_ordered_store_entry_ids")()
    current_entry_id_set = set(current_entry_ids)
    public_timeline_entries = _facade_attr("fetch_public_timeline_summary_entries")(limit=3)
    timeline_markdown = build_timeline_markdown_from_batches(
        _facade_attr("iter_public_entries_for_timeline")()
    )
    _facade_attr("write_text_atomic")(_facade_attr("TIMELINE_PATH"), timeline_markdown)
    fingerprint = _facade_attr("build_embedding_model_fingerprint")(resolved_model_path)

    scope = current_write.get()
    background_rebuild_notice: dict[str, Any] | None = None
    if not current_entry_ids:
        rebuild_stats = rebuild_index_from_embeddings(
            [],
            np.empty((0, 0), dtype="float32"),
            resolved_model_path,
            fingerprint,
        )
        if scope is None:
            write_rebuild_state(
                build_rebuild_state_snapshot(
                    state="idle",
                    finished_at=_now_iso(),
                    target_entry_count=0,
                    worker_pid=os.getpid(),
                )
            )
    else:
        cached_state, cache_rejection_reason = load_reusable_embedding_cache_with_reason(fingerprint)
        if normalized_appended_entry is not None and not deleted_id_set and cached_state is not None:
            cached_embeddings, cached_row_ids = cached_state
            rebuild_stats, background_rebuild_notice = _try_incremental_append_vectors(
                current_entry_ids=current_entry_ids,
                cached_embeddings=cached_embeddings,
                cached_row_ids=cached_row_ids,
                embedder=embedder,
                resolved_model_path=resolved_model_path,
                fingerprint=fingerprint,
            )
        elif deleted_id_set and cached_state is not None:
            cached_embeddings, cached_row_ids = cached_state
            rebuild_stats, background_rebuild_notice = _try_incremental_delete_vectors(
                current_entry_ids=current_entry_ids,
                deleted_id_set=deleted_id_set,
                cached_embeddings=cached_embeddings,
                cached_row_ids=cached_row_ids,
                resolved_model_path=resolved_model_path,
                fingerprint=fingerprint,
            )
        elif normalized_updated_entry is not None and cached_state is not None:
            cached_embeddings, cached_row_ids = cached_state
            rebuild_stats, background_rebuild_notice = _try_incremental_update_vectors(
                current_entry_ids=current_entry_ids,
                current_entry_id_set=current_entry_id_set,
                cached_embeddings=cached_embeddings,
                cached_row_ids=cached_row_ids,
                normalized_previous_entry=normalized_previous_entry,
                normalized_updated_entry=normalized_updated_entry,
                updated_field_record_delta=delta,
                updated_field_record_entries_for_vector=vector_field_entries,
                embedder=embedder,
                resolved_model_path=resolved_model_path,
                fingerprint=fingerprint,
            )
        else:
            rebuild_stats, background_rebuild_notice = _launch_fallback_rebuild(
                resolved_model_path,
                len(current_entry_ids),
                cache_rejection_reason or "missing_ids",
            )

        if background_rebuild_notice is None and scope is None:
            write_rebuild_state(
                build_rebuild_state_snapshot(
                    state="idle",
                    finished_at=_now_iso(),
                    target_entry_count=len(current_entry_ids),
                    worker_pid=os.getpid(),
                )
            )

    if scope and scope.record is not None and background_rebuild_notice is None:
        scope.coordinator.finish(scope.record)
    timeline_summary = [f"{entry['updated_at']} | {entry['title']}" for entry in public_timeline_entries]
    resolved_return_entries: list[dict[str, Any]] = []
    if normalized_appended_entry is not None or normalized_updated_entry is not None:
        return_ids = [
            str(entry.get("id") or "").strip()
            for entry in (normalized_appended_entry, normalized_updated_entry)
            if entry is not None and str(entry.get("id") or "").strip()
        ]
        if return_ids:
            resolved_return_entries = _facade_attr("fetch_store_entries_by_ids")(return_ids)

    result: dict[str, Any] = {
        "resolved_entries": resolved_return_entries,
        "total_entries": _facade_attr("count_public_store_entries")(),
        "timeline_summary": timeline_summary,
        "index_stats": rebuild_stats,
    }
    if background_rebuild_notice is not None:
        result.update(background_rebuild_notice)
    return result
