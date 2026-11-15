"""Record encoding shared by storage adapters; performs no database IO."""
from __future__ import annotations
import json
from typing import Any
CHAT_EVENT_DIALOGUE_FIELD_NAME = "raw_dialogue"

class RecordCodec:
    def resolve_field_record_value(self, entry: dict[str, Any], source_field_name: str) -> Any:
        return self.load_field_record_value_json(
            source_field_name, entry.get("source_field_value_json"), entry.get("source_field_value_text")
        )


    def dump_json_string_list(self, values: list[str] | None) -> str:
        return json.dumps(self.policy.normalize_list(values), ensure_ascii=False)


    def load_json_string_list(self, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, list):
            return self.policy.normalize_list([str(item or "").strip() for item in value])
        raw_text = str(value or "").strip()
        if not raw_text:
            return []
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            return []
        if not isinstance(parsed, list):
            return []
        return self.policy.normalize_list([str(item or "").strip() for item in parsed])


    def dump_raw_dialogue(self, value: str | dict[str, Any] | None) -> str:
        if isinstance(value, dict):
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return str(value or "")


    def load_raw_dialogue(self, value: Any) -> str | dict[str, Any]:
        raw_text = str(value or "")
        if not raw_text.strip():
            return ""
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            return raw_text
        if not isinstance(parsed, dict):
            return raw_text
        try:
            normalized = self.policy.normalize_raw_dialogue(parsed, allow_legacy=False)
        except ValueError:
            return raw_text
        return normalized if isinstance(normalized, dict) else raw_text


    def dump_field_record_value_json(self, field_value: str | list[str] | dict[str, Any]) -> str:
        if isinstance(field_value, dict):
            return json.dumps(field_value, ensure_ascii=False, separators=(",", ":"))
        if isinstance(field_value, list):
            return json.dumps(self.policy.normalize_list(field_value), ensure_ascii=False)
        return json.dumps(str(field_value or ""), ensure_ascii=False)


    def render_field_record_value_text(self, field_value: str | list[str] | dict[str, Any]) -> str:
        if isinstance(field_value, dict):
            role = str(field_value.get("role") or "").strip()
            content = str(field_value.get("content") or "")
            return f"{role}: {content}" if role else content
        if isinstance(field_value, list):
            return "，".join(self.policy.normalize_list(field_value))
        return str(field_value or "")


    def load_field_record_value_json(
        self, source_field_name: str, json_text: Any, fallback_text: Any
    ) -> str | list[str] | dict[str, Any]:
        raw_json_text = str(json_text or "").strip()
        if raw_json_text:
            try:
                parsed = json.loads(raw_json_text)
            except json.JSONDecodeError:
                parsed = None
            if source_field_name == CHAT_EVENT_DIALOGUE_FIELD_NAME:
                if isinstance(parsed, dict):
                    return parsed
            elif source_field_name == "tags":
                if isinstance(parsed, list):
                    return self.policy.normalize_list([str(item or "").strip() for item in parsed])
            elif isinstance(parsed, str):
                return str(parsed or "")
        if source_field_name == CHAT_EVENT_DIALOGUE_FIELD_NAME:
            return {"role": "", "content": str(fallback_text or "")}
        if source_field_name == "tags":
            return self.policy.normalize_list(str(fallback_text or "").split("，"))
        return str(fallback_text or "")


    def build_sqlite_entry_row(self, entry: dict[str, Any]) -> dict[str, Any]:
        normalized_memory_kind = str(entry.get("memory_kind") or "").strip()
        base_row = {
            "id": str(entry.get("id") or "").strip(),
            "memory_kind": normalized_memory_kind,
            "created_at": str(entry.get("created_at") or "").strip(),
            "updated_at": str(entry.get("updated_at") or "").strip(),
        }
        if normalized_memory_kind == "project_record":
            return {
                **base_row,
                "title": str(entry.get("title") or ""),
                "short_summary": str(entry.get("short_summary") or ""),
                "detailed_summary": str(entry.get("detailed_summary") or ""),
                "problem_background": str(entry.get("problem_background") or ""),
                "analysis": str(entry.get("analysis") or ""),
                "action_steps": str(entry.get("action_steps") or ""),
                "validation_result": str(entry.get("validation_result") or ""),
                "reference_doc_path": str(entry.get("reference_doc_path") or ""),
                "project_id": str(entry.get("project_id") or "").strip() or None,
                "tags_json": self.dump_json_string_list(entry.get("tags")),
                "source_paths_json": self.dump_json_string_list(entry.get("source_paths")),
                "retrieval_fields_json": self.dump_json_string_list(entry.get("retrieval_fields")),
            }
        if normalized_memory_kind == "project_registry":
            return {
                **base_row,
                "title": str(entry.get("title") or ""),
                "overview_summary": str(entry.get("overview_summary") or ""),
                "reference_doc_path": str(entry.get("reference_doc_path") or ""),
                "tags_json": self.dump_json_string_list(entry.get("tags")),
                "source_paths_json": self.dump_json_string_list(entry.get("source_paths")),
                "retrieval_fields_json": self.dump_json_string_list(entry.get("retrieval_fields")),
            }
        if normalized_memory_kind == "chat_event":
            return {
                **base_row,
                "title": str(entry.get("title") or ""),
                "short_summary": str(entry.get("short_summary") or ""),
                "detailed_summary": "",
                "raw_dialogue": self.dump_raw_dialogue(entry.get("raw_dialogue")),
                "reference_doc_path": str(entry.get("reference_doc_path") or ""),
                "tags_json": self.dump_json_string_list(entry.get("tags")),
                "source_paths_json": self.dump_json_string_list(entry.get("source_paths")),
                "retrieval_fields_json": self.dump_json_string_list(entry.get("retrieval_fields")),
            }
        if normalized_memory_kind == "fact":
            return {
                **base_row,
                "title": str(entry.get("title") or ""),
                "short_summary": str(entry.get("short_summary") or ""),
                "detailed_summary": str(entry.get("detailed_summary") or ""),
                "reference_doc_path": str(entry.get("reference_doc_path") or ""),
                "tags_json": self.dump_json_string_list(entry.get("tags")),
                "source_paths_json": self.dump_json_string_list(entry.get("source_paths")),
                "retrieval_fields_json": self.dump_json_string_list(entry.get("retrieval_fields")),
            }
        if normalized_memory_kind == "field_record":
            normalized_source_field_name = str(entry.get("source_field_name") or "").strip()
            field_value = self.resolve_field_record_value(entry, normalized_source_field_name)
            if normalized_source_field_name == CHAT_EVENT_DIALOGUE_FIELD_NAME:
                source_field_value_text = str(entry.get("source_field_value_text") or "").strip()
            else:
                source_field_value_text = self.render_field_record_value_text(field_value)
            return {
                **base_row,
                "source_memory_id": str(entry.get("source_memory_id") or "").strip(),
                "source_field_name": normalized_source_field_name,
                "source_field_value_text": source_field_value_text,
                "source_field_value_json": self.dump_field_record_value_json(field_value),
            }
        raise RuntimeError(f"Unsupported memory_kind for SQLite row conversion: {normalized_memory_kind}")


    def build_entry_from_sqlite_row(
        self, row: dict[str, Any], *, include_dialogue: bool = True
    ) -> dict[str, Any]:
        row_data = dict(row)
        normalized_memory_kind = str(row_data.get("memory_kind") or "").strip()
        normalized_title = str(row_data.get("title") or "")
        normalized_overview_summary = str(row_data.get("overview_summary") or "")
        normalized_short_summary = str(row_data.get("short_summary") or "")
        normalized_project_id = str(row_data.get("project_id") or "").strip()
        common_entry = {
            "id": str(row_data.get("id") or "").strip(),
            "memory_kind": normalized_memory_kind,
            "created_at": str(row_data.get("created_at") or "").strip(),
            "updated_at": str(row_data.get("updated_at") or "").strip(),
        }
        if normalized_memory_kind == "field_record":
            source_field_name = str(row_data.get("source_field_name") or "").strip()
            field_value = self.resolve_field_record_value(row_data, source_field_name)
            field_entry = {
                **common_entry,
                "title": "",
                "short_summary": "",
                "overview_summary": "",
                "detailed_summary": "",
                "raw_dialogue": "",
                "problem_background": "",
                "analysis": "",
                "action_steps": "",
                "validation_result": "",
                "reference_doc_path": field_value if source_field_name == "reference_doc_path" else "",
                "project_id": "",
                "source_memory_id": str(row_data.get("source_memory_id") or "").strip(),
                "source_field_name": source_field_name,
                "tags": (
                    list(field_value) if source_field_name == "tags" and isinstance(field_value, list) else []
                ),
                "source_paths": [],
                "retrieval_fields": [source_field_name] if source_field_name else [],
                "source_field_value_text": str(row_data.get("source_field_value_text") or ""),
                "source_field_value_json": str(row_data.get("source_field_value_json") or ""),
            }
            if source_field_name != CHAT_EVENT_DIALOGUE_FIELD_NAME:
                field_entry[source_field_name] = field_value
            return field_entry
        if normalized_memory_kind == "project_registry" and (not normalized_short_summary):
            normalized_short_summary = self.policy.build_short_summary(
                title=normalized_title, detailed_summary=normalized_overview_summary
            )
        normalized_detailed_summary = str(row_data.get("detailed_summary") or "")
        if normalized_memory_kind == "project_registry" and (not normalized_detailed_summary):
            normalized_detailed_summary = normalized_overview_summary
        if normalized_memory_kind == "chat_event":
            normalized_detailed_summary = ""
        return {
            **common_entry,
            "title": normalized_title,
            "short_summary": normalized_short_summary,
            "overview_summary": normalized_overview_summary,
            "detailed_summary": normalized_detailed_summary,
            "raw_dialogue": (
                self.load_raw_dialogue(row_data.get("raw_dialogue"))
                if normalized_memory_kind == "chat_event" and include_dialogue
                else ""
            ),
            "problem_background": str(row_data.get("problem_background") or ""),
            "analysis": str(row_data.get("analysis") or ""),
            "action_steps": str(row_data.get("action_steps") or ""),
            "validation_result": str(row_data.get("validation_result") or ""),
            "reference_doc_path": str(row_data.get("reference_doc_path") or ""),
            "project_id": normalized_project_id
            or (common_entry["id"] if normalized_memory_kind == "project_registry" else ""),
            "source_memory_id": "",
            "source_field_name": "",
            "tags": self.load_json_string_list(row_data.get("tags_json")),
            "source_paths": self.load_json_string_list(row_data.get("source_paths_json")),
            "retrieval_fields": self.load_json_string_list(row_data.get("retrieval_fields_json")),
        }


    def build_detail_record_from_sqlite_row(self, row: dict[str, Any]) -> dict[str, Any]:
        row_data = dict(row)
        record = {
            "id": str(row_data.pop("id", "") or "").strip(),
            "memory_kind": str(row_data.pop("memory_kind", "") or "").strip(),
            "created_at": str(row_data.pop("created_at", "") or "").strip(),
            "updated_at": str(row_data.pop("updated_at", "") or "").strip(),
        }
        for field_name, value in row_data.items():
            if field_name == "tags_json":
                record["tags"] = self.load_json_string_list(value)
            elif field_name == "source_paths_json":
                record["source_paths"] = self.load_json_string_list(value)
            elif field_name == "raw_dialogue" and record["memory_kind"] == "chat_event":
                record["raw_dialogue"] = self.load_raw_dialogue(value)
            else:
                record[field_name] = str(value or "")
        if record["memory_kind"] == "project_registry":
            record["project_id"] = record["id"]
        return record


