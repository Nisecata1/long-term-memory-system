from __future__ import annotations

import json
import math
from typing import Annotated, Any, Literal

import faiss
from pydantic import BaseModel, ConfigDict, Field

from memory_access import read_details, read_search_records
from server_utils import (
    FIELD_RECORD_DERIVATION_SIGNATURE,
    INDEX_PATH,
    MATCHED_FIELDS_LIMIT,
    MAX_LINKED_FACTS,
    MAX_TOP_K,
    META_PATH,
    PUBLIC_MEMORY_KIND_VALUES,
    RETRIEVAL_FIELD_SIGNATURE,
    RETURN_MESSAGE_NUM,
    SEARCH_MIN_SIMILARITY,
    SEARCH_RESULT_FIELDS,
    STORAGE_BACKEND,
    LinkListInput,
    SourcePathListInput,
    TagListInput,
    build_dialogue_context,
    build_embedding_model_fingerprint,
    build_payload,
    build_update_candidate_record,
    encode_texts,
    ensure_sqlite_store_ready,
    ensure_write_operations_allowed,
    fetch_detail_records_by_ids,
    fetch_public_memory_entries_by_ids,
    fetch_search_entries_by_ids,
    fetch_search_parents_by_ids,
    fetch_store_entries_by_ids,
    fetch_store_entry_by_id,
    generate_memory_id,
    get_embedder,
    get_memory_store,
    is_field_record_entry,
    load_rebuild_state,
    normalize_record_ids,
    now_iso,
    resolve_embed_device,
    resolve_embed_model_path,
    resolve_field_record_value,
    resolve_message_top_k,
    select_matched_messages,
    serialized_write,
    update_store_and_rebuild,
    validate_update_changes,
    validate_update_changes_for_entry,
)


def get_detail_records_by_ids(
    record_ids: list[str],
    matched_message_ids: dict[str, list[str]] | None = None,
    full_dialogue: bool = False,
) -> dict[str, Any]:
    return read_details(
        record_ids,
        matched_message_ids=matched_message_ids,
        full_dialogue=full_dialogue,
        read_records=fetch_detail_records_by_ids,
        normalize_ids=normalize_record_ids,
        build_context=build_dialogue_context,
        read_views=(
            lambda ids, anchors, full: get_memory_store().fetch_detail_views(
                ids, anchors, full, RETURN_MESSAGE_NUM
            )
        )
        if STORAGE_BACKEND == "mongodb"
        else None,
    )


@serialized_write
def delete_records_by_ids(
    record_ids: list[str],
    embedder: Any | None = None,
    model_path: str | None = None,
) -> dict[str, Any]:
    ensure_write_operations_allowed()
    normalized_ids = normalize_record_ids(record_ids)
    fetched_entries = fetch_store_entries_by_ids(normalized_ids)
    store_entry_map = {str(entry.get("id") or "").strip(): entry for entry in fetched_entries}
    deleted_ids: list[str] = []
    missing_ids: list[str] = []

    for normalized_record_id in normalized_ids:
        source_entry = store_entry_map.get(normalized_record_id)
        if source_entry is None:
            missing_ids.append(normalized_record_id)
            continue
        if is_field_record_entry(source_entry):
            raise ValueError(
                f"field_record is an internal index asset and cannot be deleted directly: {normalized_record_id}"
            )
        deleted_ids.append(normalized_record_id)

    if not deleted_ids:
        return {
            "ids": normalized_ids,
            "deleted_ids": [],
            "missing_ids": missing_ids,
            "deleted_count": 0,
        }
    rebuild_result = update_store_and_rebuild(
        embedder=embedder,
        model_path=model_path,
        deleted_ids=deleted_ids,
    )
    result = {
        "ids": normalized_ids,
        "deleted_ids": deleted_ids,
        "missing_ids": missing_ids,
        "deleted_count": len(deleted_ids),
    }
    if "index_refresh_state" in rebuild_result:
        result["index_refresh_state"] = rebuild_result["index_refresh_state"]
        result["index_refresh_mode"] = rebuild_result["index_refresh_mode"]
        result["index_refresh_reason"] = rebuild_result["index_refresh_reason"]
        result["search_available"] = rebuild_result["search_available"]
        result["message"] = rebuild_result["message"]
        if "missing_entry_count" in rebuild_result:
            result["missing_entry_count"] = rebuild_result["missing_entry_count"]
    return result


def _resolve_search_kind(kind: str | None) -> Literal["conversation", "fact"] | None:
    if kind is None:
        return None
    if not isinstance(kind, str) or kind not in PUBLIC_MEMORY_KIND_VALUES:
        raise ValueError("kind must be 'conversation' or 'fact'")
    return kind  # type: ignore[return-value]


def _collect_linked_facts(
    results: list[dict[str, Any]],
    max_linked_facts: int = MAX_LINKED_FACTS,
) -> list[dict[str, Any]]:
    direct_ids = {str(item.get("id") or "").strip() for item in results}
    linked_from_map: dict[str, list[str]] = {}
    best_score_map: dict[str, float] = {}
    for item in results:
        if item.get("memory_kind") != "fact":
            continue
        source_id = str(item.get("id") or "").strip()
        source_score = float(item.get("score") or 0.0)
        for raw_link in item.get("links") or []:
            linked_id = str(raw_link or "").strip()
            if not linked_id or linked_id in direct_ids or linked_id.startswith("fmem-"):
                continue
            sources = linked_from_map.setdefault(linked_id, [])
            if source_id and source_id not in sources:
                sources.append(source_id)
            best_score_map[linked_id] = max(source_score, best_score_map.get(linked_id, float("-inf")))
    if not linked_from_map or max_linked_facts <= 0:
        return []
    parents = fetch_search_parents_by_ids(sorted(linked_from_map.keys()))
    candidates: list[dict[str, Any]] = []
    for entry in parents:
        if entry.get("memory_kind") != "fact":
            continue
        entry_id = str(entry.get("id") or "").strip()
        if entry_id not in linked_from_map:
            continue
        candidates.append(
            {
                "id": entry_id,
                "memory_kind": "fact",
                "created_at": entry.get("created_at"),
                "updated_at": entry.get("updated_at"),
                "title": entry.get("title"),
                "short_summary": entry.get("short_summary"),
                "tags": list(entry.get("tags") or []),
                "links": list(entry.get("links") or []),
                "linked_from": linked_from_map[entry_id],
            }
        )
    candidates.sort(
        key=lambda item: (
            len(item["linked_from"]),
            best_score_map.get(item["id"], float("-inf")),
            str(item.get("updated_at") or ""),
            str(item["id"]),
        ),
        reverse=True,
    )
    return candidates[:max_linked_facts]


def search_records(
    query: str,
    top_k: int | None = None,
    embedder: Any | None = None,
    model_path: str | None = None,
    message_top_k: int | None = None,
    kind: Literal["conversation", "fact"] | None = None,
) -> list[dict[str, Any]]:
    resolved_message_top_k = resolve_message_top_k(message_top_k)
    resolved_kind = _resolve_search_kind(kind)
    normalized_query = str(query or "").strip()
    if not normalized_query:
        raise ValueError("query is required")

    ensure_sqlite_store_ready()
    if not META_PATH.exists():
        raise RuntimeError("Vector meta file does not exist yet. Save at least one record first.")
    with META_PATH.open("r", encoding="utf-8") as handle:
        meta = json.load(handle)
    if not isinstance(meta, dict):
        raise RuntimeError(f"{META_PATH.name} must contain an object")
    row_to_id = meta.get("row_to_id")
    if not isinstance(row_to_id, list):
        raise RuntimeError(f"{META_PATH.name} must contain row_to_id as a string list")
    if not all(isinstance(row_item, str) and str(row_item or "").strip() for row_item in row_to_id):
        raise RuntimeError(f"{META_PATH.name} row_to_id must contain only non-empty strings")
    row_ids = [str(row_item or "").strip() for row_item in row_to_id]
    if not row_ids:
        return []

    if not INDEX_PATH.exists():
        raise RuntimeError("Vector index file does not exist yet. Save at least one record first.")
    index = faiss.read_index(str(INDEX_PATH))
    resolved_model_path = model_path or resolve_embed_model_path()
    current_embedding_model_fingerprint = build_embedding_model_fingerprint(resolved_model_path)
    if str(meta.get("embedding_model_fingerprint") or "").strip() != current_embedding_model_fingerprint:
        raise RuntimeError(
            "Vector index was built with a different embedding model. Rebuild the index before searching."
        )
    if str(meta.get("retrieval_field_signature") or "") != RETRIEVAL_FIELD_SIGNATURE:
        raise RuntimeError(
            "Vector index retrieval field signature does not match current code. Rebuild the index before searching."
        )
    if str(meta.get("field_record_derivation_signature") or "") != FIELD_RECORD_DERIVATION_SIGNATURE:
        raise RuntimeError(
            "Vector index field-record derivation signature does not match current code. Rebuild the index before searching."
        )
    resolved_embedder = embedder or get_embedder(resolved_model_path, resolve_embed_device())
    query_vector = encode_texts([normalized_query], resolved_embedder)

    dim = int(meta.get("dim") or 0)
    if not dim:
        raise RuntimeError("Vector meta dim is missing or invalid.")
    if int(query_vector.shape[1]) != dim:
        raise RuntimeError(f"Query embedding dim {query_vector.shape[1]} does not match index dim {dim}.")

    resolved_top_k = max(1, min(5 if top_k is None else int(top_k), MAX_TOP_K))
    search_count = len(row_ids)
    scores, indices = index.search(query_vector, search_count)

    direct_entry_ids: set[str] = set()
    for row_index in indices[0].tolist():
        if row_index < 0 or row_index >= len(row_ids):
            continue
        entry_id = str(row_ids[row_index] or "").strip()
        if not entry_id:
            continue
        direct_entry_ids.add(entry_id)
    include_dialogue = "raw_dialogue" in SEARCH_RESULT_FIELDS
    search_records_view = read_search_records(
        list(direct_entry_ids),
        read_entries=fetch_store_entries_by_ids if include_dialogue else fetch_search_entries_by_ids,
        read_parents=fetch_public_memory_entries_by_ids if include_dialogue else fetch_search_parents_by_ids,
    )
    direct_entry_map = search_records_view.direct_by_id
    public_entry_map = search_records_view.public_by_id

    aggregated_results: dict[str, dict[str, Any]] = {}
    matched_field_scores: dict[str, dict[str, float]] = {}
    matched_message_scores: dict[str, dict[str, tuple[float, int]]] = {}
    for row_index, score in zip(indices[0].tolist(), scores[0].tolist(), strict=True):
        if row_index < 0 or row_index >= len(row_ids):
            continue
        entry_id = str(row_ids[row_index] or "").strip()
        if not entry_id:
            continue
        matched_entry = direct_entry_map.get(entry_id)
        if matched_entry is None:
            continue
        if is_field_record_entry(matched_entry):
            source_memory_id = str(matched_entry.get("source_memory_id") or "").strip()
            source_entry = public_entry_map.get(source_memory_id)
            if source_entry is None:
                continue
            result_id = source_memory_id
            matched_field_name = str(matched_entry.get("source_field_name") or "").strip()
        else:
            source_entry = matched_entry
            result_id = entry_id
            matched_field_name = ""
        if resolved_kind is not None and source_entry.get("memory_kind") != resolved_kind:
            continue
        result = aggregated_results.get(result_id)
        if result is None:
            result = {field_name: source_entry.get(field_name) for field_name in SEARCH_RESULT_FIELDS}
            result["score"] = float(score)
            aggregated_results[result_id] = result
        elif float(score) > float(result["score"]):
            result["score"] = float(score)
        if matched_field_name:
            matched_field_scores.setdefault(result_id, {})
            matched_field_scores[result_id][matched_field_name] = max(
                float(score),
                matched_field_scores[result_id].get(matched_field_name, float("-inf")),
            )
        if matched_field_name == "raw_dialogue" and source_entry.get("memory_kind") == "conversation":
            segment = resolve_field_record_value(matched_entry, "raw_dialogue")
            if isinstance(segment, dict):
                message_id = segment.get("message_id")
                message_index = segment.get("message_index")
                if (
                    isinstance(message_id, str)
                    and message_id
                    and type(message_index) is int
                    and message_index >= 0
                    and math.isfinite(float(score))
                ):
                    message_scores = matched_message_scores.setdefault(result_id, {})
                    previous = message_scores.get(message_id)
                    if previous is None or float(score) > previous[0]:
                        message_scores[message_id] = (float(score), message_index)

    eligible_results = [
        result
        for result in aggregated_results.values()
        if SEARCH_MIN_SIMILARITY is None or float(result.get("score") or 0.0) >= SEARCH_MIN_SIMILARITY
    ]
    sorted_results = sorted(
        eligible_results,
        key=lambda item: float(item.get("score") or 0.0),
        reverse=True,
    )
    final_results: list[dict[str, Any]] = []
    for result in sorted_results[:resolved_top_k]:
        result_id = str(result.get("id") or "").strip()
        if public_entry_map[result_id].get("memory_kind") == "conversation":
            result["matched_messages"] = select_matched_messages(
                matched_message_scores.get(result_id, {}), resolved_message_top_k
            )
            result["matched_message_ids"] = [message["message_id"] for message in result["matched_messages"]]
        elif public_entry_map[result_id].get("memory_kind") == "fact":
            result["links"] = list(public_entry_map[result_id].get("links") or [])
        field_score_map = matched_field_scores.get(result_id) or {}
        if field_score_map:
            result["matched_fields"] = [
                field_name
                for field_name, _ in sorted(
                    field_score_map.items(),
                    key=lambda item: item[1],
                    reverse=True,
                )[:MATCHED_FIELDS_LIMIT]
            ]
        final_results.append(result)

    return final_results


@serialized_write
def save_record(
    memory_kind: str,
    title: str,
    short_summary: str,
    raw_dialogue: Any = None,
    tags: list[str] | str | None = None,
    links: list[str] | str | None = None,
    source_paths: list[str] | str | None = None,
    reference_doc_path: str | None = None,
    record_id_override: str | None = None,
    embedder: Any | None = None,
    model_path: str | None = None,
    content: str | None = None,
) -> dict[str, Any]:
    ensure_write_operations_allowed()
    entry_id = str(record_id_override or "").strip() or generate_memory_id(memory_kind)
    payload = build_payload(
        memory_kind=memory_kind,
        title=title,
        short_summary=short_summary,
        content=content,
        raw_dialogue=raw_dialogue,
        tags=tags,
        links=links,
        exclude_link_id=entry_id,
        source_paths=source_paths,
        reference_doc_path=reference_doc_path,
    )

    resolved_model_path = model_path or resolve_embed_model_path()

    created_now = now_iso()
    saved_entry = {
        "id": entry_id,
        "created_at": created_now,
        "updated_at": created_now,
        **payload,
    }

    rebuild_result = update_store_and_rebuild(
        embedder=embedder,
        model_path=resolved_model_path,
        appended_entry=saved_entry,
    )
    resolved_entries = rebuild_result["resolved_entries"]

    normalized_saved_entry = next(
        (item for item in resolved_entries if item.get("id") == saved_entry["id"]),
        saved_entry,
    )
    result = {
        "id": normalized_saved_entry["id"],
        "updated_at": normalized_saved_entry["updated_at"],
        "created_at": normalized_saved_entry["created_at"],
        "tags": normalized_saved_entry["tags"],
        "total_entries": rebuild_result["total_entries"],
        "timeline_summary": rebuild_result["timeline_summary"],
        "index_stats": rebuild_result["index_stats"],
    }
    if "index_refresh_state" in rebuild_result:
        result["index_refresh_state"] = rebuild_result["index_refresh_state"]
        result["index_refresh_mode"] = rebuild_result["index_refresh_mode"]
        result["index_refresh_reason"] = rebuild_result["index_refresh_reason"]
        result["search_available"] = rebuild_result["search_available"]
        result["message"] = rebuild_result["message"]
        if "missing_entry_count" in rebuild_result:
            result["missing_entry_count"] = rebuild_result["missing_entry_count"]
    return result


@serialized_write
def update_record(
    record_id: str,
    changes: dict[str, Any],
    embedder: Any | None = None,
    model_path: str | None = None,
) -> dict[str, Any]:
    ensure_write_operations_allowed()
    normalized_record_id = str(record_id or "").strip()
    if not normalized_record_id:
        raise ValueError("id is required")

    normalized_changes = validate_update_changes(changes)
    source_entry = fetch_store_entry_by_id(normalized_record_id)
    if source_entry is None:
        raise ValueError(f"record not found: {normalized_record_id}")
    if is_field_record_entry(source_entry):
        raise ValueError(
            f"field_record is an internal index asset and cannot be updated directly: {normalized_record_id}"
        )
    normalized_changes = validate_update_changes_for_entry(source_entry, normalized_changes)

    candidate_entry = build_update_candidate_record(source_entry, normalized_changes)

    updated_at = now_iso()
    updated_entry = {
        **candidate_entry,
        "updated_at": updated_at,
    }

    rebuild_result = update_store_and_rebuild(
        embedder=embedder,
        model_path=model_path,
        previous_entry=source_entry,
        updated_entry=updated_entry,
        updated_source_ids={normalized_record_id},
        updated_field_names=set(normalized_changes.keys()),
    )

    resolved_entries = rebuild_result["resolved_entries"]
    normalized_updated_entry = next(
        (item for item in resolved_entries if item.get("id") == updated_entry["id"]),
        updated_entry,
    )
    result = {
        "id": normalized_updated_entry["id"],
        "updated_at": normalized_updated_entry["updated_at"],
        "created_at": normalized_updated_entry["created_at"],
        "tags": normalized_updated_entry["tags"],
        "updated": True,
        "total_entries": rebuild_result["total_entries"],
        "timeline_summary": rebuild_result["timeline_summary"],
        "index_stats": rebuild_result["index_stats"],
    }
    if "index_refresh_state" in rebuild_result:
        result["index_refresh_state"] = rebuild_result["index_refresh_state"]
        result["index_refresh_mode"] = rebuild_result["index_refresh_mode"]
        result["index_refresh_reason"] = rebuild_result["index_refresh_reason"]
        result["search_available"] = rebuild_result["search_available"]
        result["message"] = rebuild_result["message"]
        if "missing_entry_count" in rebuild_result:
            result["missing_entry_count"] = rebuild_result["missing_entry_count"]
    return result


class ChatDialogueMessageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: str | None = Field(default=None, description="可选。消息稳定标识；缺失时由服务端生成。")
    role: Literal["user", "assistant"] = Field(description="必填。消息角色，只允许 user 或 assistant。")
    content: str = Field(min_length=1, description="必填。该轮用户问题或 AI 回答的原始正文。")
    timestamp: str | None = Field(default=None, description="可选。消息时间字符串。")
    metadata: dict[str, Any] | None = Field(
        default=None, description="可选。只保存、不参与向量化的消息元信息。"
    )


class ChatRawDialogueInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = Field(default=1, description="结构化对话协议版本，当前固定为 1。")
    messages: list[ChatDialogueMessageInput] = Field(
        min_length=1, description="按原始顺序排列的 user/assistant 消息。"
    )
    metadata: dict[str, Any] | None = Field(
        default=None, description="可选。只保存、不参与向量化的会话级元信息。"
    )


def save_conversation(
    title: Annotated[
        str,
        Field(
            description="必填。会话标题，用一句话概括这次会话主题。只写已验证事实、用户明确实践过的操作，或有直接证据支撑的结论；不要补写未经验证的推测、归因或建议。"
        ),
    ],
    short_summary: Annotated[
        str,
        Field(
            description=(
                "必填。用于嵌入检索的简短摘要，建议控制在一两句话内。"
                "这个字段需要 AI 主动总结，会生成独立的语义检索切片参与向量检索。"
                "内容只应来自已验证事实、用户明确实践过的操作，或有直接证据支撑的结论；如果与已有已验证内容相似，优先融合整理，不要重复新编近似说法。"
            ),
        ),
    ],
    raw_dialogue: Annotated[
        ChatRawDialogueInput,
        Field(
            description=(
                "必填。结构为 {schema_version: 1, messages: [...], metadata?: {...}}。"
                "messages 每项必须包含 role（仅 user 或 assistant）和非空 content；"
                "message_id 可省略并由服务端稳定生成，timestamp、metadata 可选。"
                "每条消息会按模型 token 上限切片并派生内部 field_record 检索切片。"
            ),
            json_schema_extra={
                "examples": [
                    {
                        "schema_version": 1,
                        "messages": [
                            {"message_id": "msg-001", "role": "user", "content": "用户原始问题"},
                            {"message_id": "msg-002", "role": "assistant", "content": "AI 原始回答"},
                        ],
                    }
                ]
            },
        ),
    ],
    tags: Annotated[
        TagListInput,
        Field(
            default=None,
            description=("最终存储必有。推荐由 AI 传入标签数组；如果缺失，服务端会做基础兜底补全。"),
            json_schema_extra={"examples": [["conversation", "long-term-memory-system", "会话记录"]]},
        ),
    ] = None,
    source_paths: Annotated[
        SourcePathListInput,
        Field(
            default=None,
            description="可选。普通来源材料路径或链接列表，例如日志、网页、截图来源。",
            json_schema_extra={"examples": [["C:\\Users\\ndir\\notes\\chat-log.md"]]},
        ),
    ] = None,
    reference_doc_path: Annotated[
        str | None,
        Field(
            default=None,
            description=(
                "可选。参考文档路径。仅当用户指定了现成文档让 AI 归档时填写，不与 source_paths 混用。"
            ),
        ),
    ] = None,
) -> dict[str, Any]:
    return save_record(
        memory_kind="conversation",
        title=title,
        short_summary=short_summary,
        raw_dialogue=raw_dialogue.model_dump(exclude_none=True),
        tags=tags,
        source_paths=source_paths,
        reference_doc_path=reference_doc_path,
    )


def save_fact(
    title: Annotated[
        str,
        Field(
            description="必填。事实标题，用一句话概括这条长期事实。只写已验证事实、用户明确确认的信息，或有直接证据支撑的结论；不要补写未经验证的推测、归因或建议。"
        ),
    ],
    short_summary: Annotated[
        str,
        Field(
            description=(
                "必填。用于嵌入检索的简短摘要，建议控制在一两句话内。"
                "这个字段需要 AI 主动总结，会生成独立的语义检索切片参与向量检索。"
                "内容只应来自已验证事实、用户明确确认的信息，或有直接证据支撑的结论；如果与已有已验证内容相似，优先更新合并。"
            ),
        ),
    ],
    content: Annotated[
        str,
        Field(
            description=(
                "必填。长期事实的完整正文内容，支持动态高频更新。"
                "如果用户指定了参考文档，这里的信息不能比参考文档更少。"
                "只允许写入已验证事实、用户明确确认的信息，或能被文件、截图、日志、命令输出直接证明的结论。"
            )
        ),
    ],
    tags: Annotated[
        TagListInput,
        Field(
            default=None,
            description="最终存储必有。推荐由 AI 传入标签数组；如果缺失，服务端会做基础兜底补全。",
            json_schema_extra={"examples": [["fact", "个人信息", "长期事实"]]},
        ),
    ] = None,
    links: Annotated[
        LinkListInput,
        Field(
            default=None,
            description="可选。关联的长期记忆 ID 列表（参考 A-Mem 语义链接机制，推荐指向相关 factMemId-*），用于检索阶段的一跳关联召回与事实网络维护。",
            json_schema_extra={"examples": [["factMemId-123456789abc"]]},
        ),
    ] = None,
    source_paths: Annotated[
        SourcePathListInput,
        Field(
            default=None,
            description="可选。普通来源材料路径或链接列表，例如日志、网页、截图来源。",
            json_schema_extra={"examples": [["C:\\Users\\ndir\\notes\\fact-source.md"]]},
        ),
    ] = None,
    reference_doc_path: Annotated[
        str | None,
        Field(
            default=None,
            description=(
                "可选。参考文档路径。仅当用户指定了现成文档让 AI 归档时填写，不与 source_paths 混用。"
            ),
        ),
    ] = None,
) -> dict[str, Any]:
    return save_record(
        memory_kind="fact",
        title=title,
        short_summary=short_summary,
        content=content,
        tags=tags,
        links=links,
        source_paths=source_paths,
        reference_doc_path=reference_doc_path,
    )


def update(
    id: Annotated[
        str,
        Field(
            description="必填。要更新的目标记录 id，例如 convMemId-xxxx 或 factMemId-xxxx。"
        ),
    ],
    changes: Annotated[
        dict[str, Any],
        Field(
            description=(
                "必填。要修改的字段键值对对象，只传要改的业务字段。"
                "conversation 允许字段包括 title、short_summary、raw_dialogue、tags、source_paths、reference_doc_path；"
                "fact 允许字段包括 title、short_summary、content、tags、links、source_paths、reference_doc_path。"
                "修改 raw_dialogue 时必须传完整结构化对象，不能传字符串、null 或空对象。"
                "应先通过 get_details_by_ids(full_dialogue=true) 读取全文；带 context 的只读上下文视图会被拒绝。"
                "服务端会整体替换并重建受影响的检索切片。"
                "传入的业务字段值只应包含已验证事实、用户明确实践过的操作，或能被文件、截图、日志、命令输出直接证明的结论；"
                "不要把未验证的推测、归因或建议写成更新内容。"
                "如果与原记录或其他已有记录中的已验证内容相似，优先融合整理，不要重复补一条近似说法。"
            ),
            json_schema_extra={"examples": [{"title": "更新后的标题", "short_summary": "更新后的摘要"}]},
        ),
    ],
) -> dict[str, Any]:
    return update_record(record_id=id, changes=changes)


def search(
    query: Annotated[
        str,
        Field(
            description="必填。用于向量检索的查询文本，优先使用保留关键实体、关系和时间条件的简洁问题；也支持关键词、故障现象或主题。"
        ),
    ],
    top_k: Annotated[
        int,
        Field(
            default=5,
            description="可选。期望返回的主记忆条数，不是消息数量；不传默认 5，超过系统上限会自动截断。",
        ),
    ] = 5,
    message_top_k: Annotated[
        int | None,
        Field(
            default=None,
            strict=True,
            gt=0,
            description="可选。每条聊天记忆最多返回的代表消息数，必须为正整数；省略或 null 使用 search.message_top_k 配置，配置缺失默认3。先按记录内分差筛选，再排除距离已选消息不超过 results.returnMessageNum 的候选，不足时不凑数。",
        ),
    ] = None,
    kind: Annotated[
        Literal["conversation", "fact"] | None,
        Field(
            default=None,
            description="可选。限定检索的记忆类型（'conversation' 或 'fact'）；省略或 null 默认全库混合搜索。",
        ),
    ] = None,
) -> dict[str, Any]:
    resolved_message_top_k = resolve_message_top_k(message_top_k)
    resolved_kind = _resolve_search_kind(kind)
    rebuild_state = load_rebuild_state()
    resolved_top_k = max(1, min(5 if top_k is None else int(top_k), MAX_TOP_K))
    rebuild_state_name = str(rebuild_state.get("state") or "").strip()
    if rebuild_state_name == "running":
        response = {
            "query": query,
            "top_k": resolved_top_k,
            "message_top_k": resolved_message_top_k,
            "kind": resolved_kind,
            "results": [],
            "linked_facts": [],
            "search_available": False,
            "rebuild_state": "running",
            "index_refresh_reason": str(rebuild_state.get("index_refresh_reason") or ""),
            "message": "索引正在后台重建，请稍后重试 search。",
        }
        if int(rebuild_state.get("missing_entry_count") or 0):
            response["missing_entry_count"] = int(rebuild_state["missing_entry_count"])
        return response
    if rebuild_state_name == "failed":
        return {
            "query": query,
            "top_k": resolved_top_k,
            "message_top_k": resolved_message_top_k,
            "kind": resolved_kind,
            "results": [],
            "linked_facts": [],
            "search_available": False,
            "rebuild_state": "failed",
            "index_refresh_reason": str(rebuild_state.get("index_refresh_reason") or ""),
            "message": "索引重建上一次失败了；先触发一次新的写入，让系统重新重建索引，再继续 search。",
            "last_error": str(rebuild_state.get("last_error") or ""),
        }
    results = search_records(
        query=query,
        top_k=top_k,
        message_top_k=resolved_message_top_k,
        kind=resolved_kind,
    )
    return {
        "query": query,
        "top_k": resolved_top_k,
        "message_top_k": resolved_message_top_k,
        "kind": resolved_kind,
        "results": results,
        "linked_facts": _collect_linked_facts(results),
    }


def get_details_by_ids(
    ids: Annotated[
        list[str],
        Field(
            description='必填。要读取的主记忆 id 数组，不接受消息 msg-* 或内部 fmem-* 作为详情定位。即使只查一条也传 ids=["convMemId-xxxx"] 或 ids=["factMemId-xxxx"]；conversation 只传 ids 默认读取聊天末尾预览。',
            json_schema_extra={"examples": [["convMemId-123456789abc", "factMemId-abcdef123456"]]},
        ),
    ],
    matched_message_ids: Annotated[
        dict[str, list[str]] | None,
        Field(
            description='可选。按主记忆 id 分组的消息 ID，键必须属于 ids；可根据 search 的评分选取部分消息，例如 {"convMemId-xxx": ["msg-1", "msg-2"]}。消息 ID 不保证全库唯一；省略或空列表返回末尾预览，不自动沿用上次 search。'
        ),
    ] = None,
    full_dialogue: Annotated[
        bool,
        Field(
            description="默认 false。true 返回完整原始对话，忽略消息锚点和返回条数限制；合并写入前必须使用。"
        ),
    ] = False,
) -> dict[str, Any]:
    return get_detail_records_by_ids(
        record_ids=ids, matched_message_ids=matched_message_ids, full_dialogue=full_dialogue
    )


def delete_by_ids(
    ids: Annotated[
        list[str],
        Field(
            description='必填。要删除的记录 id 数组。即使只删一条，也需要传 ids=["convMemId-xxxx"] 或 ids=["factMemId-xxxx"]。',
            json_schema_extra={"examples": [["convMemId-123456789abc", "factMemId-abcdef123456"]]},
        ),
    ],
) -> dict[str, Any]:
    return delete_records_by_ids(record_ids=ids)
