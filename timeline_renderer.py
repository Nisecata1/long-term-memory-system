"""Human-readable timeline Markdown sorting and rendering."""

from __future__ import annotations

import sys
from collections.abc import Iterable
from typing import Any

from dialogue_records import collapse_text, list_public_entries, preview_text
from process_locking import now_iso


def _facade_attr(name: str) -> Any:
    facade = sys.modules.get("server_utils")
    if facade is not None and hasattr(facade, name):
        return getattr(facade, name)
    raise RuntimeError(f"Runtime attribute '{name}' is unavailable; call configure_runtime() first.")


def sort_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort memory records deterministically by ``updated_at``, ``created_at``, ``id``."""
    return sorted(
        entries,
        key=lambda item: (
            item.get("updated_at", ""),
            item.get("created_at", ""),
            item.get("id", ""),
        ),
        reverse=True,
    )


def store_location_label() -> str:
    """Return a concise description of the active primary database location."""
    if _facade_attr("STORAGE_BACKEND") == "mongodb":
        database = _facade_attr("PROJECT_CONFIG")["mongodb"]["database"]
        return f"MongoDB / {database}"
    return str(_facade_attr("SQLITE_PATH"))


def _timeline_header_lines(current_time: str) -> list[str]:
    return [
        "# RAG 记忆库时间线",
        "",
        "> 该文件由 MCP 的 save 接口自动生成和更新，请不要把它当作手工维护文档。",
        "> 这是 RAG 记忆库的按最近更新时间整理的时间线视图，用于人类回顾，不是主数据源。",
        f"> 主数据源：{store_location_label()}",
        "",
        f"> 自动生成时间：{current_time}",
        "",
    ]


def _render_entry_lines(entry: dict[str, Any]) -> list[str]:
    summary_value = entry.get("short_summary") or ""
    lines = [
        f"### {entry['title']}",
        f"- ID（id）：{entry['id']}",
        f"- 类型（memory_kind）：{entry['memory_kind']}",
        f"- 更新时间（updated_at）：{entry['updated_at']}",
        f"- 创建时间（created_at）：{entry['created_at']}",
        f"- 摘要（short_summary）：{preview_text(summary_value)}",
    ]
    if entry.get("tags"):
        lines.append(f"- 标签（tags）：{'，'.join(entry['tags'])}")
    if entry.get("reference_doc_path"):
        lines.append(f"- 参考文档（reference_doc_path）：{entry['reference_doc_path']}")
    if entry.get("source_paths"):
        lines.append(f"- 来源（source_paths）：{'；'.join(entry['source_paths'])}")
    lines.append("")
    return lines


def _extract_date_key(entry: dict[str, Any]) -> str:
    updated_at = collapse_text(str(entry.get("updated_at") or ""))
    return updated_at.split("T", 1)[0] if updated_at else "未知日期"


def build_timeline_markdown(entries: list[dict[str, Any]]) -> str:
    """Render the full timeline Markdown document from an in-memory entry list."""
    current_time = _facade_attr("now_iso")() if sys.modules.get("server_utils") else now_iso()
    lines = _timeline_header_lines(current_time)

    ordered_entries = sort_entries(list_public_entries(entries))
    if not ordered_entries:
        lines.extend(["暂无记忆记录。", ""])
        return "\n".join(lines)

    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in ordered_entries:
        grouped.setdefault(_extract_date_key(entry), []).append(entry)

    for date_key in sorted(grouped.keys(), reverse=True):
        lines.extend([f"## {date_key}", ""])
        for entry in grouped[date_key]:
            lines.extend(_render_entry_lines(entry))

    return "\n".join(lines)


def build_timeline_markdown_from_batches(entry_batches: Iterable[list[dict[str, Any]]]) -> str:
    """Render timeline Markdown by streaming pre-sorted public record batches."""
    current_time = _facade_attr("now_iso")() if sys.modules.get("server_utils") else now_iso()
    lines = _timeline_header_lines(current_time)
    current_date_key = ""
    has_entries = False

    for entry_batch in entry_batches:
        for entry in entry_batch:
            has_entries = True
            date_key = _extract_date_key(entry)
            if date_key != current_date_key:
                current_date_key = date_key
                lines.extend([f"## {date_key}", ""])
            lines.extend(_render_entry_lines(entry))

    if not has_entries:
        lines.extend(["暂无记忆记录。", ""])
    return "\n".join(lines)
