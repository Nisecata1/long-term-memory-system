"""Memory application operations shared by HTTP clients and maintenance."""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Annotated, Any, Literal

import faiss
from pydantic import BaseModel, ConfigDict, Field

CURRENT_DIR = Path(__file__).resolve().parent
if str(CURRENT_DIR) not in sys.path:
    sys.path.insert(0, str(CURRENT_DIR))

from memory_access import read_details, read_search_records

# 导入 server_utils 中的底层函数
from server_utils import (
    INDEX_PATH,
    FIELD_RECORD_DERIVATION_SIGNATURE,
    MATCHED_FIELDS_LIMIT,
    MAX_TOP_K,
    META_PATH,
    SEARCH_RESULT_FIELDS,
    SERVER_NAME,
    MemoryKind,
    SourcePathListInput,
    TagListInput,
    build_embedding_model_fingerprint,
    build_dialogue_context,
    build_payload,
    build_update_candidate_record,
    count_public_store_entries,
    encode_texts,
    ensure_sqlite_store_ready,
    ensure_write_operations_allowed,
    fetch_detail_records_by_ids,
    get_memory_store,
    RETURN_MESSAGE_NUM,
    STORAGE_BACKEND,
    fetch_public_memory_entries_by_ids,
    fetch_public_timeline_summary_entries,
    fetch_search_entries_by_ids,
    fetch_search_parents_by_ids,
    fetch_store_entries_by_ids,
    fetch_store_entry_by_id,
    get_embedder,
    is_field_record_entry,
    load_rebuild_state,
    normalize_record_ids,
    now_iso,
    generate_memory_id,
    resolve_embed_device,
    resolve_embed_model_path,
    resolve_field_record_value,
    resolve_message_top_k,
    select_matched_messages,
    RETRIEVAL_FIELD_SIGNATURE,
    SEARCH_MIN_SIMILARITY,
    serialized_write,
    update_store_and_rebuild,
    validate_update_changes,
    validate_update_changes_for_entry,
)




# 业务读取入口；数据库字段与完整/局部对话的装配由读取服务负责。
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
        read_views=(lambda ids,anchors,full: get_memory_store().fetch_detail_views(ids,anchors,full,RETURN_MESSAGE_NUM)) if STORAGE_BACKEND=="mongodb" else None,
    )


# 按多条记录 id 从主数据中硬删除条目，并在成功删除后更新主数据与向量库；保留在本文件是为了让“接口 -> 主数据变更 -> 触发重建”的链路可见。
@serialized_write
def delete_records_by_ids(
    record_ids: list[str],
    embedder: Any | None = None,
    model_path: str | None = None,
) -> dict[str, Any]:
    ensure_write_operations_allowed()
    normalized_ids = normalize_record_ids(record_ids)
    fetched_entries = fetch_store_entries_by_ids(normalized_ids)
    store_entry_map = {
        str(entry.get("id") or "").strip(): entry
        for entry in fetched_entries
    }
    deleted_ids: list[str] = []
    missing_ids: list[str] = []

    for normalized_record_id in normalized_ids:
        source_entry = store_entry_map.get(normalized_record_id)
        if source_entry is None:
            missing_ids.append(normalized_record_id)
            continue
        if is_field_record_entry(source_entry):
            raise ValueError(f"field_record is an internal index asset and cannot be deleted directly: {normalized_record_id}")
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


# 查询向量索引，并回源主 SQLite 返回轻量候选结果；保留在本文件是为了让“查询输入 -> 向量检索 -> 主数据回源”的主流程保持可读。
def search_records(
    query: str,
    top_k: int | None = None,
    embedder: Any | None = None,
    model_path: str | None = None,
    message_top_k: int | None = None,
) -> list[dict[str, Any]]:
    resolved_message_top_k = resolve_message_top_k(message_top_k)
    normalized_query = str(query or "").strip()
    if not normalized_query:
        raise ValueError("query is required")

    ensure_sqlite_store_ready()
    # 搜索链路直接在这里读取和校验 meta，避免再绕一层只被本函数使用的包装函数。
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
        raise RuntimeError(
            f"Query embedding dim {query_vector.shape[1]} does not match index dim {dim}."
        )

    resolved_top_k = max(1, min(5 if top_k is None else int(top_k), MAX_TOP_K))
    search_count = len(row_ids)
    # indices 是 FAISS 返回的 [[row_index_0, row_index_1, ...]] 形状的数组
    # 每个值就是向量在索引中的行号（位置编号）。
    scores, indices = index.search(query_vector, search_count)

    direct_entry_ids: set[str] = set()
    for row_index in indices[0].tolist():
        if row_index < 0 or row_index >= len(row_ids):
            continue
        entry_id = str(row_ids[row_index] or "").strip()
        if not entry_id:
            continue
        direct_entry_ids.add(entry_id)
    # Preserve explicit legacy configurations that ask search to return full chats.
    # The default lightweight fields never load or decode the full dialogue.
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
    for row_index, score in zip(indices[0].tolist(), scores[0].tolist()):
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
        # 轻量候选结果在搜索链路内部直接裁剪字段，避免再跳转到只服务本函数的包装层。
        result = aggregated_results.get(result_id)
        if result is None:
            result = {
                field_name: source_entry.get(field_name)
                for field_name in SEARCH_RESULT_FIELDS
            }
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
                    isinstance(message_id, str) and message_id
                    and type(message_index) is int and message_index >= 0
                    and math.isfinite(float(score))
                ):
                    message_scores = matched_message_scores.setdefault(result_id, {})
                    previous = message_scores.get(message_id)
                    if previous is None or float(score) > previous[0]:
                        message_scores[message_id] = (float(score), message_index)

    eligible_results = [
        result
        for result in aggregated_results.values()
        if SEARCH_MIN_SIMILARITY is None
        or float(result.get("score") or 0.0) >= SEARCH_MIN_SIMILARITY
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


# 保存一条结构化记忆；
# 新增时增量编码新记录，并同步更新时间线与向量索引。
@serialized_write
def save_record(
    memory_kind: str,
    title: str,
    short_summary: str,
    raw_dialogue: Any = None,
    tags: list[str] | str | None = None,
    source_paths: list[str] | str | None = None,
    reference_doc_path: str | None = None,
    record_id_override: str | None = None,
    embedder: Any | None = None,
    model_path: str | None = None,
) -> dict[str, Any]:
    ensure_write_operations_allowed()
    payload = build_payload(
        memory_kind=memory_kind,
        title=title,
        short_summary=short_summary,
        raw_dialogue=raw_dialogue,
        tags=tags,
        source_paths=source_paths,
        reference_doc_path=reference_doc_path,
    )
    entry_id = str(record_id_override or "").strip() or generate_memory_id(memory_kind)

    resolved_model_path = model_path or resolve_embed_model_path()

    created_now = now_iso()
    # 先在内存里组装“准备入库的新记录”
    saved_entry = {  # 这是一条新记录的完整主数据对象
        "id": entry_id,
        "created_at": created_now,
        "updated_at": created_now,
        **payload,
    }

    rebuild_result = update_store_and_rebuild(
        embedder=embedder,
        model_path=resolved_model_path,
        appended_entry=saved_entry,  # 这个就是这次新加的这条记忆。作用就是告诉重建函数这是走新增路径，可以复用旧缓存
    )
    resolved_entries = rebuild_result["resolved_entries"]

    # 把字段拿出来并 return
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


# 按 id 对一条已有记忆做补丁式更新；
# 在主程序业务模块集中保留“接口输入 -> 主数据补丁 -> 重建触发”的流程。
@serialized_write
def update_record(
    record_id: str,
    changes: dict[str, Any],
    embedder: Any | None = None,
    model_path: str | None = None,
) -> dict[str, Any]:
    ensure_write_operations_allowed()
    # 第一块：先规范化目标 id，尽早挡住空 id，避免后面把“没传主键”和“记录不存在”混成一类错误。
    normalized_record_id = str(record_id or "").strip()
    if not normalized_record_id:
        raise ValueError("id is required")

    # 第二块：校验补丁对象，并从主数据里定位这次要更新的源主记忆。
    # 这里仍然只允许更新公共主记忆；field_record 是内部索引资产，不能被外部直接当业务对象修改。
    normalized_changes = validate_update_changes(changes)
    source_entry = fetch_store_entry_by_id(normalized_record_id)
    if source_entry is None:
        raise ValueError(f"record not found: {normalized_record_id}")
    if is_field_record_entry(source_entry):
        raise ValueError(f"field_record is an internal index asset and cannot be updated directly: {normalized_record_id}")
    normalized_changes = validate_update_changes_for_entry(source_entry, normalized_changes)

    # 第三块：基于“旧记录 + 补丁”合成候选新记录。
    # 这里会重新走底层 payload 规范化，保证 update 和 save 共用同一套字段收口规则。
    candidate_entry = build_update_candidate_record(source_entry, normalized_changes)

    # 第六块：在内存里构造更新后的最终记录，并把旧主数据列表中的这一条替换掉。
    # 这里保留原 id 和 created_at，只刷新 updated_at；语义仍然是“更新旧记录”，不是“删掉再新建一条”。
    updated_at = now_iso()
    updated_entry = {
        **candidate_entry,
        "updated_at": updated_at,
    }

    # 第七块：把替换后的完整主数据交给底层统一写回，并显式告诉底层“这次更新了哪个主记忆家族”。
    # 底层会据此只重算该主记忆本体及其 field_record 家族的向量，其余旧向量继续复用。
    rebuild_result = update_store_and_rebuild(
        embedder=embedder,
        model_path=model_path,
        previous_entry=source_entry,
        updated_entry=updated_entry,
        updated_source_ids={normalized_record_id},
        updated_field_names=set(normalized_changes.keys()),
    )

    # 第八块：从重建后的整库结果里回捞这条最新记录，再组装成 update 接口的最终返回摘要。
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
    metadata: dict[str, Any] | None = Field(default=None, description="可选。只保存、不参与向量化的消息元信息。")


class ChatRawDialogueInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = Field(default=1, description="结构化对话协议版本，当前固定为 1。")
    messages: list[ChatDialogueMessageInput] = Field(min_length=1, description="按原始顺序排列的 user/assistant 消息。")
    metadata: dict[str, Any] | None = Field(default=None, description="可选。只保存、不参与向量化的会话级元信息。")


# 对外暴露 save_conversation 工具，固定把当前写入保存成新的 conversation 会话记忆。
def save_conversation(
    title: Annotated[
        str,
        Field(description="必填。会话标题，用一句话概括这次会话主题。只写已验证事实、用户明确实践过的操作，或有直接证据支撑的结论；不要补写未经验证的推测、归因或建议。"),
    ],
    short_summary: Annotated[
        str,
        Field(
            description=(
                "必填。用于嵌入检索的简短摘要，建议控制在一两句话内。"
                "这个字段需要 AI 主动总结，会放在 retrieval_fields 的第二位。"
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
                "主 raw_dialogue 不进入主记忆 retrieval_fields，但每条消息会按模型 token 上限切片并派生内部 field_record。"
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
            description=(
                "最终存储必有。推荐由 AI 传入标签数组；如果缺失，服务端会做基础兜底补全。"
            ),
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
                "可选。参考文档路径。仅当用户指定了现成文档让 AI 归档时填写，"
                "不与 source_paths 混用。"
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


# 对外暴露 update 工具，用于按 id 更新一条已有记忆并重建索引。
def update(
    id: Annotated[
        str,
        Field(description="必填。要更新的目标记录 id，例如 convMemId-xxxx 或 eventMemId-xxxx。"),
    ],
    changes: Annotated[
        dict[str, Any],
        Field(
            description=(
                "必填。要修改的字段键值对对象，只传要改的业务字段。"
                "允许字段包括 title、short_summary、raw_dialogue、tags、source_paths、reference_doc_path。"
                "修改 raw_dialogue 时必须传完整结构化对象，不能传字符串、null 或空对象。"
                "应先通过 get_details_by_ids(full_dialogue=true) 读取全文；带 context 的只读上下文视图会被拒绝。"
                "服务端会整体替换并重建这条会话的消息级 field_record。"
                "传入的业务字段值只应包含已验证事实、用户明确实践过的操作，或能被文件、截图、日志、命令输出直接证明的结论；"
                "不要把未验证的推测、归因或建议写成更新内容。"
                "如果与原记录或其他已有记录中的已验证内容相似，优先融合整理，不要重复补一条近似说法。"
            ),
            json_schema_extra={"examples": [{"title": "更新后的标题", "short_summary": "更新后的摘要"}]},
        ),
    ],
) -> dict[str, Any]:
    return update_record(record_id=id, changes=changes)


# 对外暴露 search 工具，用于返回最相似的轻量候选结果。
def search(
    query: Annotated[
        str,
        Field(description="必填。用于向量检索的查询文本，优先使用保留关键实体、关系和时间条件的简洁问题；也支持关键词、故障现象或主题。"),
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
            default=None, strict=True, gt=0,
            description="可选。每条聊天记忆最多返回的代表消息数，必须为正整数；省略或 null 使用 search.message_top_k 配置，配置缺失默认3。先按记录内分差筛选，再排除距离已选消息不超过 results.returnMessageNum 的候选，不足时不凑数。",
        ),
    ] = None,
) -> dict[str, Any]:
    resolved_message_top_k = resolve_message_top_k(message_top_k)
    rebuild_state = load_rebuild_state()
    resolved_top_k = max(1, min(5 if top_k is None else int(top_k), MAX_TOP_K))
    rebuild_state_name = str(rebuild_state.get("state") or "").strip()
    if rebuild_state_name == "running":
        response = {
            "query": query,
            "top_k": resolved_top_k,
            "message_top_k": resolved_message_top_k,
            "results": [],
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
            "results": [],
            "search_available": False,
            "rebuild_state": "failed",
            "index_refresh_reason": str(rebuild_state.get("index_refresh_reason") or ""),
            "message": "索引重建上一次失败了；先触发一次新的写入，让系统重新重建索引，再继续 search。",
            "last_error": str(rebuild_state.get("last_error") or ""),
        }
    results = search_records(query=query, top_k=top_k, message_top_k=resolved_message_top_k)
    return {
        "query": query,
        "top_k": resolved_top_k,
        "message_top_k": resolved_message_top_k,
        "results": results,
    }


# 对外暴露详情读取工具；conversation 默认返回只读上下文视图，显式请求才返回全文。
def get_details_by_ids(
    ids: Annotated[
        list[str],
        Field(
            description="必填。要读取的主记忆 id 数组，不接受消息 msg-* 或内部 fmem-* 作为详情定位。即使只查一条也传 ids=[\"convMemId-xxxx\"]；只传 ids 默认读取聊天末尾预览。",
            json_schema_extra={"examples": [["convMemId-123456789abc", "eventMemId-abcdef123456"]]},
        ),
    ],
    matched_message_ids: Annotated[
        dict[str, list[str]] | None,
        Field(description="可选。按主记忆 id 分组的消息 ID，键必须属于 ids；可根据 search 的评分选取部分消息，例如 {\"convMemId-xxx\": [\"msg-1\", \"msg-2\"]}。消息 ID 不保证全库唯一；省略或空列表返回末尾预览，不自动沿用上次 search。"),
    ] = None,
    full_dialogue: Annotated[
        bool,
        Field(description="默认 false。true 返回完整原始对话，忽略消息锚点和返回条数限制；合并写入前必须使用。"),
    ] = False,
) -> dict[str, Any]:
    return get_detail_records_by_ids(
        record_ids=ids, matched_message_ids=matched_message_ids, full_dialogue=full_dialogue
    )


# 对外暴露 delete_by_ids 工具，用于从主数据中硬删除多条记录并重建库。
def delete_by_ids(
    ids: Annotated[
        list[str],
        Field(
            description="必填。要删除的记录 id 数组。即使只删一条，也需要传 ids=[\"convMemId-xxxx\"]。",
            json_schema_extra={"examples": [["convMemId-123456789abc", "eventMemId-abcdef123456"]]},
        ),
    ],
) -> dict[str, Any]:
    return delete_records_by_ids(record_ids=ids)
