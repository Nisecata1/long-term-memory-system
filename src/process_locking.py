from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

import numpy as np

from write_ahead_log import write_file

P = ParamSpec("P")
R = TypeVar("R")


def _facade_attr(name: str) -> Any:
    facade = sys.modules.get("server_utils")
    if facade is not None and hasattr(facade, name):
        return getattr(facade, name)
    raise RuntimeError(f"Runtime attribute '{name}' is unavailable; call configure_runtime() first.")


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def ensure_memory_dir(
    *,
    ai_memory_dir: Path | None = None,
    data_dir: Path | None = None,
    sqlite_path: Path | None = None,
) -> None:
    resolved_ai_dir = ai_memory_dir or _facade_attr("AI_MEMORY_DIR")
    resolved_data_dir = data_dir or _facade_attr("DATA_DIR")
    resolved_sqlite_path = sqlite_path or _facade_attr("SQLITE_PATH")
    resolved_ai_dir.mkdir(parents=True, exist_ok=True)
    resolved_data_dir.mkdir(parents=True, exist_ok=True)
    resolved_sqlite_path.parent.mkdir(parents=True, exist_ok=True)


@contextmanager
def cross_process_write_lock(timeout_seconds: float = 30.0) -> Iterator[None]:
    from app_security import require_managed_runtime

    require_managed_runtime(_facade_attr("PROJECT_CONFIG"))
    ensure_memory_dir()
    write_lock_path: Path = _facade_attr("WRITE_LOCK_PATH")
    write_lock_path.parent.mkdir(parents=True, exist_ok=True)
    with write_lock_path.open("a+b") as lock_handle:
        lock_handle.seek(0)
        if write_lock_path.stat().st_size == 0:
            lock_handle.write(b"0")
            lock_handle.flush()
        deadline = time.monotonic() + max(float(timeout_seconds), 0.0)
        acquired = False
        while not acquired:
            try:
                lock_handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(lock_handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl as _fcntl

                    posix_fcntl: Any = _fcntl
                    posix_fcntl.flock(lock_handle.fileno(), posix_fcntl.LOCK_EX | posix_fcntl.LOCK_NB)
                acquired = True
            except (BlockingIOError, OSError) as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        "Timed out waiting for another long-term-memory-system write operation."
                    ) from exc
                time.sleep(0.05)
        try:
            yield
        finally:
            lock_handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock_handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl as _fcntl

                posix_fcntl_unlock: Any = _fcntl
                posix_fcntl_unlock.flock(lock_handle.fileno(), posix_fcntl_unlock.LOCK_UN)


def is_write_lock_held() -> bool:
    ensure_memory_dir()
    write_lock_path: Path = _facade_attr("WRITE_LOCK_PATH")
    write_lock_path.parent.mkdir(parents=True, exist_ok=True)
    with write_lock_path.open("a+b") as lock_handle:
        lock_handle.seek(0)
        if write_lock_path.stat().st_size == 0:
            lock_handle.write(b"0")
            lock_handle.flush()
        try:
            lock_handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock_handle.fileno(), msvcrt.LK_NBLCK, 1)
                msvcrt.locking(lock_handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl as _fcntl

                posix_fcntl: Any = _fcntl
                posix_fcntl.flock(lock_handle.fileno(), posix_fcntl.LOCK_EX | posix_fcntl.LOCK_NB)
                posix_fcntl.flock(lock_handle.fileno(), posix_fcntl.LOCK_UN)
            return False
        except (BlockingIOError, OSError):
            return True


def serialized_write(function: Callable[P, R]) -> Callable[P, R]:

    @wraps(function)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        with cross_process_write_lock():
            return function(*args, **kwargs)

    return wrapped


def write_text_atomic(path: Path, text: str) -> None:
    from app_security import require_managed_runtime

    require_managed_runtime(_facade_attr("PROJECT_CONFIG"))
    write_file(path, lambda destination: destination.write_text(text, encoding="utf-8"))


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2)
    write_text_atomic(path, text + "\n")


def write_embeddings_atomic(path: Path, embeddings: np.ndarray) -> None:
    from app_security import require_managed_runtime

    require_managed_runtime(_facade_attr("PROJECT_CONFIG"))

    def save(destination: Path) -> None:
        with destination.open("wb") as stream:
            np.save(stream, np.asarray(embeddings, dtype="float32"), allow_pickle=False)

    write_file(path, save)


def is_process_alive(process_id: int) -> bool:
    normalized_process_id = int(process_id or 0)
    if normalized_process_id <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x00100000, False, normalized_process_id)
        if not handle:
            return ctypes.get_last_error() != 87
        try:
            return bool(kernel32.WaitForSingleObject(handle, 0) != 0)
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(normalized_process_id, 0)
    except PermissionError:
        return True
    except (OSError, ProcessLookupError):
        return False
    return True
