"""Durable file publication and checksummed application write-ahead records."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from index_integrity import IndexCoordinator


def _sync_directory(directory: Path) -> None:
    if os.name != "nt":
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def ensure_directory(directory: Path) -> None:
    if not directory.is_dir():
        if directory == directory.parent:
            raise FileNotFoundError(directory)
        ensure_directory(directory.parent)
        directory.mkdir(exist_ok=True)
        _sync_directory(directory.parent)


def durable_replace(source: Path, target: Path) -> None:
    """Both names must be in the same directory. Never truncate the target on failure."""
    if source.parent != target.parent:
        raise ValueError("Durable replacement requires files in the same directory")
    for attempt in range(5):
        try:
            if os.name == "nt":
                import ctypes
                from ctypes import wintypes

                move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
                move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
                move.restype = wintypes.BOOL
                if not move(str(source), str(target), 0x1 | 0x8):  # REPLACE_EXISTING | WRITE_THROUGH
                    raise ctypes.WinError(ctypes.get_last_error())
            else:
                os.replace(source, target)
                _sync_directory(target.parent)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.2)


def durable_remove(path: Path) -> None:
    # Persist the disappearance of the live name even if cleanup is interrupted.
    removed = path.with_name(path.name + ".removed")
    if path.exists():
        durable_replace(path, removed)
    removed.unlink(missing_ok=True)
    if path.parent.is_dir():
        _sync_directory(path.parent)


def file_hash(path: Path) -> str | None:
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return None
    with stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        return digest.hexdigest()


def stage_path(path: Path, operation_id: str) -> Path:
    return path.with_name(f".{path.name}.{operation_id}.stage")


@dataclass
class WriteScope:
    coordinator: IndexCoordinator
    name: str
    record: dict | None = None


current_write: ContextVar[WriteScope | None] = ContextVar("memory_write", default=None)


@contextmanager
def writing(coordinator: Any, name: str, record: dict[str, Any] | None = None) -> Iterator[WriteScope]:
    scope = WriteScope(coordinator, name, record)
    token = current_write.set(scope)
    try:
        yield scope
    finally:
        current_write.reset(token)


def artifact_path(path: Path) -> Path:
    scope = current_write.get()
    if scope and scope.record and path in scope.coordinator.paths.values():
        return stage_path(path, scope.record["operation_id"])
    return path


def write_file(path: Path, writer: Callable[[Path], object], *, temporary: Path | None = None) -> None:
    ensure_directory(path.parent)
    staged = artifact_path(path)
    # A staged file is private to one operation. The manifest is written after fsync.
    temp = staged if staged != path else temporary or path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        writer(temp)
        with temp.open("r+b") as stream:
            os.fsync(stream.fileno())
        if staged == path:
            durable_replace(temp, path)
        else:
            _sync_directory(temp.parent)
    finally:
        if staged == path:
            temp.unlink(missing_ok=True)


def _digest(record: dict) -> str:
    data = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


class WriteAheadLog:
    """Durable on-disk WAL journal manager for pending database/index operations."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def path(self, record: dict[str, Any]) -> Path:
        return self.directory / (record["operation_id"] + ".json")

    def pending(self) -> bool:
        return any(self.directory.glob("*.json"))

    def clean_temporary_files(self) -> None:
        # Called with the writer lock after all authoritative records have been resolved.
        if self.directory.is_dir():
            for path in self.directory.iterdir():
                if re.fullmatch(r"[0-9a-f]{32}\.json\.(tmp|removed)", path.name):
                    path.unlink(missing_ok=True)

    def save(self, record: dict[str, Any]) -> None:
        path = self.path(record)
        envelope = {"record": record, "sha256": _digest(record)}
        data = json.dumps(envelope, ensure_ascii=False, indent=2).encode("utf-8")
        write_file(path, lambda dest: dest.write_bytes(data), temporary=path.with_suffix(".json.tmp"))

    def load(self) -> dict[str, Any] | None:
        paths = list(self.directory.glob("*.json"))
        if not paths:
            return None
        if len(paths) != 1:
            raise RuntimeError("Multiple unfinished WAL records require inspection")
        path = paths[0]
        try:
            envelope = json.loads(path.read_bytes())
            record: dict[str, Any] = envelope["record"]
            if (
                record["format_version"] != 1
                or not re.fullmatch("[0-9a-f]{32}", path.stem)
                or record["operation_id"] != path.stem
                or envelope["sha256"] != _digest(record)
            ):
                raise ValueError("Invalid WAL checksum, version or operation ID")
        except (KeyError, TypeError, ValueError) as error:
            raise RuntimeError(f"Invalid WAL record: {path.name}. {error}") from error
        return record

    def discard(self, record: dict[str, Any], paths: Iterable[Path]) -> None:
        token = record["operation_id"]
        for path in paths:
            stage_path(path, token).unlink(missing_ok=True)
            path.with_name(path.name + ".removed").unlink(missing_ok=True)
        journal = self.path(record)
        journal.with_suffix(".json.tmp").unlink(missing_ok=True)
        durable_remove(journal)
