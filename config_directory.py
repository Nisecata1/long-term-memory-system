"""Prepare and verify a set of local index files for the current MongoDB database."""

import json
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, NoReturn

from app_runtime import file_lock
from config_settings import ARTIFACTS, ConfigError
from write_ahead_log import WriteAheadLog, durable_replace, file_hash


def conflict(message: str, field: str = "paths.data_dir") -> NoReturn:
    """Raise a 409 DIRECTORY_CONFLICT ConfigError."""
    raise ConfigError(409, "DIRECTORY_CONFLICT", message, field)


def rebase_paths(
    document: dict[str, Any],
    changes: dict[str, Any],
    resolve: Callable[[str], Path],
    source: Path,
) -> dict[str, str]:
    """Derive updated artifact and WAL paths when moving ``paths.data_dir``."""
    if "paths.data_dir" not in changes:
        return {}
    target = resolve(changes["paths.data_dir"])
    if target == source:
        return {}
    derived = {}
    dependents = {"paths": (*ARTIFACTS.values(), "wal_dir"), "storage": ("sqlite_path",)}
    for group, leaves in dependents.items():
        for leaf in leaves:
            key = f"{group}.{leaf}"
            value = document.get(group, {}).get(leaf)
            if value and key not in changes:
                current = resolve(value)
                if current.is_relative_to(source):
                    derived[key] = str(target / current.relative_to(source))
    return derived


def _install(source: Path, target: Path, digest: str | None, previous_digest: str | None) -> None:
    """Publish across volumes. Replace only a file we previously verified at this location."""
    if previous_digest is not None and file_hash(target) != previous_digest:
        conflict(f"扫描后目标已改变：{target}")
    if digest is None:
        target.unlink()
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".config-", delete=False) as stream:
        temp = Path(stream.name)
    try:
        shutil.copyfile(source, temp)
        with temp.open("r+b") as stream:
            os.fsync(stream.fileno())
        if file_hash(temp) != digest:
            conflict(f"复制期间文件发生变化：{source}")
        if previous_digest is not None:
            if file_hash(target) != previous_digest:
                conflict(f"复制期间目标已改变：{target}")
            durable_replace(temp, target)
        elif os.name == "nt":
            os.rename(temp, target)  # Windows rename never replaces an existing destination.
        else:
            os.link(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def commit_checkpoint(coordinator: Any, handoff: dict[str, Any]) -> None:
    """Idempotent after YAML publication, including after an ambiguous MongoDB reply."""
    ident = coordinator.state.find_one({"_id": "wal_identity"}) or {}
    if ident.get("uuid") != handoff["database_id"]:
        conflict("目标数据库身份已经变化。")
    old = handoff["old_hashes"]
    new = handoff["new_hashes"]
    match = {
        "_id": "index_integrity",
        "revision": handoff["revision"],
        "status": "ready",
        "last_operation_id": handoff["last_operation_id"],
    }
    result = coordinator.state.update_one({**match, "files_sha256": old}, {"$set": {"files_sha256": new}})
    if not result.matched_count and not coordinator.state.find_one({**match, "files_sha256": new}):
        conflict("数据库在切换期间已改变，请核实数据版本。")


@contextmanager
def directory_change(
    utils: Any,
    coordinator: Any,
    normalized: dict[str, Any],
    move: bool,
    protected_paths: set[Path],
    progress: Callable[..., None],
    previous: dict[str, Any] | None = None,
    history: dict[str, Any] | None = None,
) -> Iterator[tuple[dict[str, Any], dict[str, Path], WriteAheadLog]]:
    if coordinator is None:
        raise ConfigError(
            422, "UNSUPPORTED_STORAGE", "在线切换数据目录需要使用当前 MongoDB 存储。", "paths.data_dir"
        )
    root = normalized["data_dir"]
    source_root = utils.DATA_DIR
    paths = {name: normalized[leaf] for name, leaf in ARTIFACTS.items()}
    if len(set(paths.values())) != len(paths):
        conflict("时间线、向量、索引和映射需要分别使用不同文件。")
    old_paths = coordinator.paths
    if (
        move
        and root != source_root
        and (root.is_relative_to(source_root) or source_root.is_relative_to(root))
    ):
        conflict("搬运时新旧目录不能互相包含。")
    wal = WriteAheadLog(normalized["wal_dir"])
    reserved = {
        root,
        root / ".memory-rag-write.lock",
        root / ".memory-rag-owner.lock",
        root / "rebuild_state.json",
        *protected_paths,
    }
    if any(p in reserved or p.is_relative_to(wal.directory) for p in paths.values()):
        conflict("数据文件路径与配置、运行状态或恢复日志冲突。")
    db_path = normalized["mongodb"].get("local", {}).get("db_path")
    if db_path:
        database_dir = utils.resolve_configured_path(db_path)
        if root.is_relative_to(database_dir) or any(p.is_relative_to(database_dir) for p in paths.values()):
            conflict("搜索文件与 MongoDB 自身的数据目录需要分开。")
    if root == wal.directory or root in protected_paths:
        conflict("数据目录与受保护文件或写入日志使用了相同位置。")
    if any(p in old_paths.values() and p != old_paths[name] for name, p in paths.items()):
        conflict("一个目标文件正在被其他类型的数据使用。")
    worker = getattr(utils, "_BACKGROUND_REBUILD_THREAD", None)
    if coordinator.recovering or (worker and worker.is_alive()):
        conflict("后端正在完成已有写入或重建，请稍后重试。")
    # A missing drive raises here; mkdir must never turn a non-directory into an empty collection.
    root.mkdir(parents=True, exist_ok=True)
    locks = {root / ".memory-rag-write.lock"}
    if source_root.is_dir():
        locks.add(utils.WRITE_LOCK_PATH)
    with ExitStack() as stack:
        for lock in sorted(locks):
            stack.enter_context(file_lock(lock, timeout=1))
        for location in {coordinator.wal.directory, wal.directory}:
            if location.exists() and (
                not location.is_dir() or any(p.suffix == ".json" for p in location.iterdir())
            ):
                conflict(f"写入日志尚未处理或目录不可读：{location}", "paths.wal_dir")
        state = coordinator._checkpoint()
        if state.get("status") != "ready" or state.get("revision") != coordinator._revision_doc()["value"]:
            conflict("数据库仍有未完成的写入，请等恢复完成。")
        old_hashes = state["files_sha256"]
        identity = coordinator.state.find_one({"_id": "wal_identity"}) or {}
        if not identity.get("uuid") or set(old_hashes) != set(paths):
            conflict("数据库缺少已验证的索引记录。")
        rebuild_file = root / "rebuild_state.json"
        reset_rebuild = False
        if root != source_root and rebuild_file.exists():
            try:
                candidate_state = json.loads(rebuild_file.read_bytes())
                if (
                    not isinstance(candidate_state, dict)
                    or not {"state", "worker_pid", "finished_at"} <= candidate_state.keys()
                ):
                    raise ValueError
                if candidate_state["state"] == "running" and utils.is_process_alive(
                    int(candidate_state["worker_pid"])
                ):
                    conflict("新目录正在被重建任务使用。")
                reset_rebuild = candidate_state["state"] != "idle"
            except (TypeError, ValueError) as exc:
                raise ConfigError(
                    409, "DIRECTORY_CONFLICT", "目标含有无法识别的 rebuild_state.json。", "paths.data_dir"
                ) from exc
        expected = old_hashes
        if (
            previous
            and previous["database_id"] == identity["uuid"]
            and previous["revision"] == state["revision"]
            and previous["old_hashes"] == old_hashes
        ):
            expected = previous["new_hashes"]
        progress("scan")
        found = {name: file_hash(path) for name, path in paths.items()}
        known = (history or {}).get(identity["uuid"], {})
        stale = set()
        for name, digest in found.items():
            if digest is not None and digest not in (old_hashes[name], expected[name]):
                if not move and digest == known.get(str(paths[name])):
                    stale.add(name)
                    continue
                conflict(f"目标已有与当前数据库不匹配的文件：{paths[name]}", "paths." + ARTIFACTS[name])
        missing = stale | {
            name for name, digest in found.items() if digest is None and old_hashes[name] is not None
        }
        staged = {}
        if missing and move:
            progress("copy")
            for name in missing:
                if file_hash(old_paths[name]) != old_hashes[name]:
                    conflict(f"原文件缺失或内容与数据库不符：{old_paths[name]}")
                staged[name] = old_paths[name]
        elif missing:
            progress("rebuild")
            folder = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=".config-index-", dir=root)))
            if "timeline.md" in missing:
                staged["timeline.md"] = folder / "timeline.md"
                utils.write_text_atomic(
                    staged["timeline.md"],
                    utils.build_timeline_markdown_from_batches(utils.iter_public_entries_for_timeline()),
                )
            if missing - {"timeline.md"}:
                vectors = {name: folder / name for name in paths if name != "timeline.md"}
                if any(old_hashes[name] is not None for name in vectors):
                    utils.rebuild_committed_index(output_paths=vectors)
                for name, path in vectors.items():
                    if name in missing:
                        staged[name] = path
                    elif file_hash(path) != found[name]:
                        conflict("新生成的向量与目标现有的部分索引不配套，请选择空目录或完整索引。")
        selected = {**paths, **staged}
        hashes = {name: file_hash(path) for name, path in selected.items()}
        if any((hashes[name] is None) != (old_hashes[name] is None) for name in paths):
            conflict("目标索引文件不完整。")
        coordinator._validate_layout(paths=selected)
        handoff = {
            "database_id": identity["uuid"],
            "revision": state["revision"],
            "last_operation_id": state.get("last_operation_id"),
            "old_hashes": old_hashes,
            "new_hashes": hashes,
        }
        progress("publish", handoff=handoff)
        for name, path in staged.items():
            _install(path, paths[name], hashes[name], found[name])
        if {k: file_hash(p) for k, p in paths.items()} != hashes:
            conflict("目标文件在扫描后发生了变化。")
        if reset_rebuild:
            utils.write_json_atomic(
                rebuild_file, utils.build_rebuild_state_snapshot(state="idle", finished_at=utils.now_iso())
            )
        # Caller publishes the YAML, checkpoint and in-memory paths under these same locks.
        yield handoff, paths, wal
