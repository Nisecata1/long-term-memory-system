"""Configuration access for one running memory application and its selected YAML file."""

from __future__ import annotations

import json
import logging
import socket
import threading
import uuid
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from app_runtime import address_record, file_lock
from config_directory import commit_checkpoint, directory_change, rebase_paths
from config_settings import (
    DIRECTORY_FIELDS,
    FIELD_TYPES,
    HOT,
    ConfigError,
    encode_updates,
    get_field,
    persist,
    read_document,
    revision,
    set_fields,
    validate_updates,
    visible_value,
)

log = logging.getLogger(__name__)
INDEX_SETTINGS = (
    "embedding.model_path",
    "retrieval.conversation_chunk_max_tokens",
    "retrieval.conversation_chunk_overlap_tokens",
    "retrieval.field_candidates",
    "retrieval.field_labels",
)
RESEGMENT = set(INDEX_SETTINGS[:3])
NEXT_USE = {"server.name": "next_connection", "migration.artifacts_dir": "next_migration"}


def sidecar(path: Path, suffix: str) -> Path:
    """Return the companion state file path next to ``path``."""
    return path.with_name(path.name + "." + suffix)


def write_json(path: Path, obj: Any) -> None:
    """Atomically write strict JSON to ``path``."""
    persist(path, json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8"))


def read_json(path: Path) -> Any:
    """Read parsed JSON from ``path``, or return None if missing."""
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return None


def complete_startup_change(config: dict[str, Any], coordinator: Any) -> None:
    """Finish a committed path switch before starting normal WAL recovery and serving writes."""
    path = Path(config["_path"])
    entry = sidecar(path, "change.json")
    job = read_json(entry) or {}
    if (
        job.get("state") in {"running", "needs_recovery"}
        and job.get("handoff")
        and job.get("new_revision") == config["_fingerprint"]
    ):
        with coordinator.utils.cross_process_write_lock():
            if coordinator._hashes() != job["handoff"]["new_hashes"]:
                raise RuntimeError("新目录文件与配置切换记录不符，已保留恢复记录。")
            commit_checkpoint(coordinator, job["handoff"])
            write_json(entry, {**job, "state": "succeeded", "phase": "complete"})
    marker = sidecar(path, "reindex.json")
    pending = read_json(marker)
    if pending:
        changed = {k for k, previous in pending["source"].items() if get_field(config, k) != previous}
        if changed:
            coordinator.maintain("rebuild-fields" if changed & RESEGMENT else "repair-index")
        marker.unlink(missing_ok=True)


class ConfigEditor:
    """Manages validated reads, hot updates, and online directory switches for YAML config."""

    def __init__(
        self,
        service: Any,
        utils: Any,
        config: dict[str, Any],
        operation_lock: Any,
        coordinator: Any,
        owner: Any = None,
    ) -> None:
        self.service = service
        self.utils = utils
        self.config = config
        self.effective = deepcopy({k: v for k, v in config.items() if not k.startswith("_")})
        self.operation_lock = operation_lock
        self.coordinator = coordinator
        self.owner = owner
        self.path: Path | None = Path(config["_path"]) if config.get("_path") else None
        self.lock = threading.RLock()
        self.worker: threading.Thread | None = None
        if self.path is not None:
            self.journal = sidecar(self.path, "change.json")
            job = read_json(self.journal)
            if job and job["state"] in {"queued", "running"}:
                self._start_worker(job)

    def _paths(self) -> Path:
        if self.path is None:
            raise ConfigError(503, "CONFIG_UNAVAILABLE", "当前应用未指定可编辑的配置文件。")
        return self.path

    def read(self) -> dict[str, Any]:
        path = self._paths()
        raw, disk = read_document(path)
        job = read_json(self.journal) or {}
        fields = {}
        active = self.effective
        for key in FIELD_TYPES:
            value = get_field(disk, key)
            current = get_field(active, key)
            mode = NEXT_USE.get(key, "next_start")
            if key in HOT:
                mode = "next_request"
            elif key in DIRECTORY_FIELDS:
                mode = "directory"
            requested = (
                job.get("changes", {}) if job.get("state") in {"queued", "running", "needs_recovery"} else {}
            )
            fields[key] = {
                "value": visible_value(key, value),
                "effective_value": visible_value(key, current),
                "type": FIELD_TYPES[key].__name__,
                "apply_mode": mode,
                "state": "processing"
                if key in requested
                else "active"
                if value == current
                else "pending_restart",
            }
            if value is not None and visible_value(key, value) is None:
                fields[key]["redacted"] = True
            if key in requested:
                fields[key]["requested_value"] = visible_value(key, requested[key])
        change = {
            k: job[k]
            for k in (
                "id",
                "state",
                "phase",
                "message",
                "error_code",
                "move_existing_data",
                "derived_changes",
            )
            if k in job
        }
        return {"revision": revision(raw), "fields": fields, "change": change or None}

    def _candidate(
        self,
        document: dict[str, Any],
        changes: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        validate_updates(changes)
        candidate = set_fields(document, changes)
        try:
            normalized = self.utils.validate_project_config(candidate)
        except (ValueError, OSError, RuntimeError, TypeError) as exc:
            raise ConfigError(422, "INVALID_CONFIG", str(exc)) from exc
        if "memory.kind_values" in changes and self.coordinator:
            missing = self.coordinator.store.existing_memory_kinds() - set(changes["memory.kind_values"])
            if missing:
                raise ConfigError(
                    422,
                    "TYPE_IN_USE",
                    "已有记忆正在使用：" + ", ".join(sorted(missing)),
                    "memory.kind_values",
                )
        if "embedding.model_path" in changes and not normalized["embed_model_path"].is_dir():
            raise ConfigError(422, "INVALID_CONFIG", "模型目录不存在。", "embedding.model_path")
        if "embedding.device" in changes:
            import torch

            try:
                device = torch.device(changes["embedding.device"])
                torch.empty(1, device=device)
            except (ValueError, RuntimeError, AssertionError, NotImplementedError) as exc:
                raise ConfigError(
                    422, "INVALID_CONFIG", "所选设备无法加载张量。", "embedding.device"
                ) from exc
        if (
            {"storage.mongodb.uri", "storage.mongodb.local.auto_start"}.intersection(changes)
            and get_field(candidate, "storage.mongodb.local.auto_start")
            and urlsplit(get_field(candidate, "storage.mongodb.uri")).hostname
            not in {"127.0.0.1", "localhost"}
        ):
            raise ConfigError(
                422,
                "INVALID_CONFIG",
                "连接外部数据库时请关闭本机自动启动。",
                "storage.mongodb.local.auto_start",
            )
        if (
            "storage.mongodb.local.executable" in changes
            and get_field(candidate, "storage.mongodb.local.auto_start")
            and not self.utils.resolve_configured_path(changes["storage.mongodb.local.executable"]).is_file()
        ):
            raise ConfigError(
                422, "INVALID_CONFIG", "找不到指定的 mongod 程序。", "storage.mongodb.local.executable"
            )
        if (
            "security.credentials_file" in changes
            and get_field(self.effective, "security.mongodb_auth")
            and get_field(candidate, "security.mongodb_auth")
        ):
            from app_security import mongo_client_options

            try:
                mongo_client_options(candidate, role="reader")
            except (OSError, RuntimeError, ValueError, KeyError) as exc:
                raise ConfigError(
                    422,
                    "INVALID_CREDENTIALS",
                    "该账号文件无法解密或与目标库不匹配。",
                    "security.credentials_file",
                ) from exc
        if "application.port" in changes and changes["application.port"] != get_field(
            self.effective, "application.port"
        ):
            try:
                with socket.socket() as probe:
                    probe.bind(
                        (get_field(candidate, "application.host") or "127.0.0.1", changes["application.port"])
                    )
            except OSError as exc:
                raise ConfigError(
                    409, "PORT_UNAVAILABLE", "本机端口已占用或无法监听。", "application.port"
                ) from exc
        return candidate, normalized

    def _prepare_save(self, changes: dict[str, Any]) -> None:
        config_file = self._paths()
        if {"application.host", "application.port"}.intersection(changes):
            # The launcher must still find the existing process until the next start.
            app = self.effective.get("application", {})
            write_json(
                address_record(self.config),
                {"host": app.get("host", "127.0.0.1"), "port": app.get("port", 18761)},
            )
        if set(INDEX_SETTINGS).intersection(changes):
            # Save the running baseline; a failed YAML replacement cannot erase a previous pending rebuild.
            marker = {"source": {k: get_field(self.effective, k) for k in INDEX_SETTINGS}}
            write_json(sidecar(config_file, "reindex.json"), marker)

    def _activate(
        self,
        changes: dict[str, Any],
        normalized: dict[str, Any],
        digest: str,
        directories: bool = False,
    ) -> None:
        applied = {k: changes[k] for k in NEXT_USE.keys() & changes.keys()}
        if "server.name" in applied:
            self.config.setdefault("server", {})["name"] = applied["server.name"]
        for key, attr in HOT.items():
            if key not in changes:
                continue
            value = tuple(changes[key]) if key == "results.search_fields" else changes[key]
            setattr(self.utils, attr, value)
            if hasattr(self.service, attr):
                setattr(self.service, attr, value)
            self.utils.PROJECT_CONFIG[
                {
                    "results.returnMessageNum": "return_message_num",
                    "results.search_fields": "search_result_fields",
                }.get(key, key.split(".")[-1])
            ] = value
            applied[key] = changes[key]
        if directories:
            for key in DIRECTORY_FIELDS:
                leaf = key.split(".")[1]
                value = normalized[leaf]
                attr = leaf.upper()
                self.utils.PROJECT_CONFIG[leaf] = value
                setattr(self.utils, attr, value)
                if hasattr(self.service, attr):
                    setattr(self.service, attr, value)
                if key in changes:
                    applied[key] = changes[key]
            self.utils.REBUILD_STATE_PATH = self.utils.DATA_DIR / "rebuild_state.json"
            self.utils.WRITE_LOCK_PATH = self.utils.DATA_DIR / ".memory-rag-write.lock"
            if "storage.sqlite_path" in changes and self.utils.STORAGE_BACKEND == "mongodb":
                self.utils.SQLITE_PATH = self.utils.PROJECT_CONFIG["sqlite_path"] = normalized["sqlite_path"]
                applied["storage.sqlite_path"] = changes["storage.sqlite_path"]
        self.effective = set_fields(self.effective, applied)
        self.config["_fingerprint"] = digest

    def update(
        self,
        changes: dict[str, Any],
        expected: str,
        move: bool | None,
        key: str | None = None,
    ) -> tuple[dict[str, Any], int]:
        path = self._paths()
        if not changes or (move is not None and "paths.data_dir" not in changes):
            raise ConfigError(422, "INVALID_CONFIG", "请提交配置项，搬运选项只用于更换数据目录。")
        validate_updates(changes)
        request_hash = revision(
            json.dumps([expected, changes, bool(move)], sort_keys=True, allow_nan=False).encode()
        )
        with self.lock, file_lock(sidecar(path, "edit.lock"), timeout=0.2):
            job = read_json(self.journal) or {}
            if key and job.get("key") == key:
                if request_hash != job.get("request_hash"):
                    raise ConfigError(409, "KEY_CONFLICT", "同一个请求标识已用于不同的修改。")
                return self.read(), 202 if job["state"] in {"queued", "running"} else 200
            if job.get("state") in {"queued", "running", "needs_recovery"}:
                raise ConfigError(409, "CONFIG_BUSY", "上一次目录切换仍在处理。")
            raw, disk = read_document(path)
            if revision(raw) != expected:
                raise ConfigError(409, "CONFIG_CHANGED", "配置已被修改，请重新读取后保存。")
            derived = rebase_paths(disk, changes, self.utils.resolve_configured_path, self.utils.DATA_DIR)
            immediate = HOT.keys() | DIRECTORY_FIELDS
            updates = {
                k: v
                for k, v in {**derived, **changes}.items()
                if get_field(disk, k) != v or (k in immediate and get_field(self.effective, k) != v)
            }
            if not updates:
                return self.read(), 200
            candidate, normalized = self._candidate(disk, updates)
            previous_job = job
            job = {
                "id": uuid.uuid4().hex,
                "base_revision": expected,
                "key": key,
                "request_hash": request_hash,
                "derived_changes": derived,
            }
            if updates.keys() & DIRECTORY_FIELDS:
                if self.coordinator is None or any(
                    get_field(candidate, k) != get_field(self.effective, k)
                    for k in (
                        "storage.backend",
                        "storage.mongodb.uri",
                        "storage.mongodb.database",
                        "storage.mongodb.local.db_path",
                    )
                ):
                    raise ConfigError(
                        422, "CONFIG_COMBINATION", "请在同一活动 MongoDB 数据库上切换索引目录。"
                    )
                job.update(state="queued", phase="scan", changes=updates, move_existing_data=bool(move))
                if (
                    previous_job.get("base_revision") == expected
                    and previous_job.get("changes") == updates
                    and previous_job.get("move_existing_data") == bool(move)
                    and previous_job.get("handoff")
                ):
                    job["handoff"] = previous_job["handoff"]
                write_json(self.journal, job)
                self._start_worker(job)
                return self.read(), 202
            with self.operation_lock:
                encoded = encode_updates(raw, updates, candidate)
                if path.read_bytes() != raw:
                    raise ConfigError(409, "CONFIG_CHANGED", "保存前配置已被修改。")
                self._prepare_save(updates)
                persist(path, encoded)
                self._activate(updates, normalized, revision(encoded))
                write_json(self.journal, {**job, "state": "succeeded", "phase": "complete"})
            return self.read(), 200

    def _start_worker(self, job: dict[str, Any]) -> None:
        self.worker = threading.Thread(
            target=self._run_change, args=(dict(job),), name="memory-config-change"
        )
        self.worker.start()

    def _run_change(self, job: dict[str, Any]) -> None:
        config_file = self._paths()

        def progress(phase: str, **info: Any) -> None:
            job.update(state="running", phase=phase, **info)
            write_json(self.journal, job)

        committed = False
        try:
            with self.operation_lock, file_lock(sidecar(config_file, "edit.lock"), timeout=5):
                raw, disk = read_document(config_file)
                if revision(raw) != job["base_revision"]:
                    raise ConfigError(409, "CONFIG_CHANGED", "配置文件已经被其他操作修改。")
                updates = job["changes"]
                candidate, normalized = self._candidate(disk, updates)
                encoded = encode_updates(raw, updates, candidate)
                protected = {
                    config_file,
                    self.journal,
                    sidecar(config_file, "edit.lock"),
                    address_record(self.config),
                }
                history_path = sidecar(config_file, "directories.json")
                protected.update((history_path, sidecar(config_file, "reindex.json")))
                history = read_json(history_path) or {}
                credential = get_field(candidate, "security.credentials_file")
                if credential:
                    protected.add(self.utils.resolve_configured_path(credential))
                owner = self.owner.switch(normalized["data_dir"]) if self.owner is not None else nullcontext()
                with (
                    owner,
                    directory_change(
                        self.utils,
                        self.coordinator,
                        normalized,
                        job["move_existing_data"],
                        protected,
                        progress,
                        job.get("handoff"),
                        history,
                    ) as (handoff, paths, wal),
                ):
                    if config_file.read_bytes() != raw:
                        raise ConfigError(409, "CONFIG_CHANGED", "配置文件在扫描期间发生了变化。")
                    target_revision = revision(encoded)
                    locations = history.setdefault(handoff["database_id"], {})
                    locations.update(
                        {str(p): handoff["old_hashes"][k] for k, p in self.coordinator.paths.items()}
                    )
                    write_json(history_path, history)
                    progress("commit", new_revision=target_revision)
                    self._prepare_save(updates)
                    persist(config_file, encoded)
                    committed = True
                    commit_checkpoint(self.coordinator, handoff)
                    self.coordinator.paths = paths
                    self.coordinator.wal = wal
                    self.coordinator._stat = None
                    self.coordinator.recovery_error = None
                    self._activate(updates, normalized, target_revision, directories=True)
                job.update(state="succeeded", phase="complete")
        except Exception as exc:
            if committed:
                self.coordinator.recovery_error = "配置切换需要恢复，请重新启动后端。"
            job.update(
                state="needs_recovery" if committed else "failed",
                error_code=exc.code if isinstance(exc, ConfigError) else "DIRECTORY_UNAVAILABLE",
                message=str(exc),
            )
            log.warning(
                "Configuration directory switch %s stopped during %s: %s", job["id"], job["phase"], exc
            )
        finally:
            write_json(self.journal, job)
