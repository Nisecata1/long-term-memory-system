from __future__ import annotations

import ctypes
import json
import os
import re
import secrets
import subprocess
from ctypes import wintypes
from pathlib import Path
from typing import Any

_WRITER_PID: int | None = None


def activate_managed_runtime(config: dict[str, Any]) -> None:
    del config
    global _WRITER_PID
    _WRITER_PID = os.getpid()


def require_managed_runtime(config: dict[str, Any]) -> None:
    if config.get("security", {}).get("managed_writes_only", False) and os.getpid() != _WRITER_PID:
        raise PermissionError(
            "Use the memory application MCP or its maintenance commands; direct core-store/vector writes are disabled."
        )


def auth_enabled(config: dict[str, Any]) -> bool:
    return bool(config.get("security", {}).get("mongodb_auth", False))


def _path(config: dict[str, Any]) -> Path:
    from app_runtime import resolve

    return Path(resolve(config["security"]["credentials_file"]))


def _crypt(data: bytes, decrypt: bool = False) -> bytes:
    if os.name != "nt":
        raise RuntimeError("The protected credential store currently requires Windows DPAPI.")

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    if decrypt:
        function = crypt.CryptUnprotectData
        function.argtypes = [
            ctypes.POINTER(Blob),
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(Blob),
        ]
        ok = function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output))
    else:
        function = crypt.CryptProtectData
        function.argtypes = [
            ctypes.POINTER(Blob),
            wintypes.LPCWSTR,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(Blob),
        ]
        ok = function(
            ctypes.byref(source),
            "long-term-memory-system MongoDB credentials",
            None,
            None,
            None,
            1,
            ctypes.byref(output),
        )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        kernel.LocalFree(ctypes.cast(output.pbData, ctypes.c_void_p))


def _restrict_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        result = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=True,
        )
        sid_match = re.search(r"S-1-[0-9-]+", result.stdout.decode(errors="replace"))
        if sid_match is None:
            raise RuntimeError("Failed to determine current Windows user SID.")
        sid = sid_match.group(0)
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F", "*S-1-5-18:(OI)(CI)F"],
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=True,
        )
    else:
        path.chmod(0o700)


def prepare_credentials(config: dict[str, Any]) -> None:
    if not auth_enabled(config):
        return
    require_managed_runtime(config)
    path = _path(config)
    if path.exists():
        _credentials(config)
        return
    _restrict_directory(path.parent)
    payload = {
        "target": {
            "uri": config["storage"]["mongodb"]["uri"],
            "database": config["storage"]["mongodb"]["database"],
        },
        "accounts": {
            role: {"username": "memory_" + role, "password": secrets.token_urlsafe(48)}
            for role in ["admin", "writer", "reader"]
        },
    }
    temp = path.with_suffix(".tmp")
    temp.write_bytes(b"DPAPI1" + _crypt(json.dumps(payload).encode()))
    temp.replace(path)
    key = path.parent / "replica.key"
    if not key.exists():
        import base64

        key.write_text(base64.b64encode(secrets.token_bytes(756)).decode(), encoding="ascii")


def _credentials(config: dict[str, Any]) -> dict[str, dict[str, str]]:
    raw = _path(config).read_bytes()
    if not raw.startswith(b"DPAPI1"):
        raise RuntimeError("Unrecognized protected credential file")
    value: dict[str, Any] = json.loads(_crypt(raw[6:], decrypt=True))
    expected = {
        "uri": config["storage"]["mongodb"]["uri"],
        "database": config["storage"]["mongodb"]["database"],
    }
    if value["target"] != expected:
        raise RuntimeError("Credential file belongs to a different MongoDB target")
    accounts: dict[str, dict[str, str]] = value["accounts"]
    return accounts


def mongo_client_options(config: dict[str, Any], role: str = "writer") -> dict[str, Any]:
    if not auth_enabled(config):
        return {}
    if role not in {"admin", "writer", "reader"}:
        raise ValueError("Unknown MongoDB account role")
    if role != "reader":
        require_managed_runtime(config)
    account = _credentials(config)[role]
    return {**account, "authSource": "admin" if role == "admin" else config["storage"]["mongodb"]["database"]}


def provision_accounts(config: dict[str, Any], direct_uri: str) -> None:
    from pymongo import MongoClient
    from pymongo.errors import OperationFailure

    accounts = _credentials(config)
    admin_options = mongo_client_options(config, "admin")
    with MongoClient(direct_uri, **admin_options) as admin:
        try:
            admin.admin.command("ping")
        except OperationFailure as exc:
            if exc.code != 18:
                raise
            bootstrap: MongoClient[Any]
            with MongoClient(direct_uri) as bootstrap:
                bootstrap.admin.command(
                    "createUser",
                    accounts["admin"]["username"],
                    pwd=accounts["admin"]["password"],
                    roles=[{"role": "root", "db": "admin"}],
                )
        database = admin[config["storage"]["mongodb"]["database"]]
        for role, grant in [("writer", "readWrite"), ("reader", "read")]:
            existing = database.command("usersInfo", accounts[role]["username"])["users"]
            if not existing:
                database.command(
                    "createUser",
                    accounts[role]["username"],
                    pwd=accounts[role]["password"],
                    roles=[{"role": grant, "db": database.name}],
                )
