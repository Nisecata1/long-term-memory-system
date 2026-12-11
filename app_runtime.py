"""Local application lifecycle, independent of MCP and business rules."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

ROOT = Path(__file__).resolve().parent


def config_path(value: str | Path | None = None) -> Path:
    """Resolve the active configuration file path from argument, env var, or default."""
    return Path(value or os.environ.get("MEMORY_RAG_CONFIG") or ROOT / "config/settings.yaml").resolve()


def load_config(value: str | Path | None = None) -> dict[str, Any]:
    """Load the YAML configuration file along with its resolved path and SHA-256 fingerprint."""
    path = config_path(value)
    raw = path.read_bytes()
    data: dict[str, Any] = yaml.safe_load(raw)
    data["_path"] = str(path)
    data["_fingerprint"] = hashlib.sha256(raw).hexdigest()
    return data


def resolve(value: str | Path) -> Path:
    """Expand environment/user markers and resolve relative paths against the repo root."""
    p = Path(os.path.expandvars(str(value))).expanduser()
    return (ROOT / p).resolve() if not p.is_absolute() else p.resolve()


@contextmanager
def file_lock(path: str | Path, timeout: float = 180) -> Iterator[None]:
    """Acquire an OS-level advisory file lock with bounded polling timeout."""
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as f:
        if f.tell() == 0:
            f.write(b"0")
            f.flush()
        deadline = time.monotonic() + timeout
        while True:
            try:
                f.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl as _fcntl

                    posix_fcntl: Any = _fcntl
                    posix_fcntl.flock(f.fileno(), posix_fcntl.LOCK_EX | posix_fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"Startup lock timed out: {lock_path}") from exc
                time.sleep(0.1)
        try:
            yield
        finally:
            f.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl as _fcntl

                posix_fcntl_unlock: Any = _fcntl
                posix_fcntl_unlock.flock(f.fileno(), posix_fcntl_unlock.LOCK_UN)


def ensure_mongodb(config: dict[str, Any]) -> None:
    """Ensure the configured local or remote MongoDB replica set is reachable."""
    storage = config.get("storage", {})
    if storage.get("backend", "sqlite") != "mongodb":
        return
    from app_security import auth_enabled

    if auth_enabled(config):
        from mongo_runtime import ensure_authenticated_mongodb

        ensure_authenticated_mongodb(config)
        return
    from pymongo import MongoClient

    mongo = storage["mongodb"]
    runtime = mongo.get("local", {})
    uri = mongo["uri"]
    if not runtime.get("auto_start", True):
        client: MongoClient[Any]
        with MongoClient(uri, serverSelectionTimeoutMS=10000) as client:
            client.admin.command("ping")
        return
    host = urlsplit(uri).hostname
    port = urlsplit(uri).port or 27017
    if host not in {"127.0.0.1", "localhost"}:
        raise ValueError(
            "Local auto-start requires a local MongoDB URI; disable it for an existing remote service."
        )
    db_path = resolve(runtime["db_path"])
    db_path.mkdir(parents=True, exist_ok=True)
    log_path = resolve(runtime.get("log_path", str(db_path.parent / "mongod.log")))
    log_path.parent.mkdir(parents=True, exist_ok=True)
    direct = f"mongodb://127.0.0.1:{port}/?directConnection=true"
    replica = runtime.get("replica_set", "memory-rag-local")
    c: MongoClient[Any]
    with (
        file_lock(db_path.parent / ".mongod-start.lock"),
        MongoClient(direct, serverSelectionTimeoutMS=1200) as c,
    ):
        try:
            c.admin.command("ping")
            running = True
        except Exception:
            running = False
        if running:
            options = c.admin.command("getCmdLineOpts")["parsed"]
            actual = resolve(options.get("storage", {}).get("dbPath", ""))
            if actual != db_path:
                raise RuntimeError(f"MongoDB port {port} belongs to a different data directory: {actual}")
        else:
            executable = runtime.get("executable") or shutil.which("mongod")
            if not executable or not Path(executable).is_file():
                raise FileNotFoundError(
                    "Set storage.mongodb.local.executable to the installed mongod program."
                )
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            subprocess.Popen(
                [
                    str(executable),
                    "--bind_ip",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--dbpath",
                    str(db_path),
                    "--replSet",
                    replica,
                    "--logpath",
                    str(log_path),
                    "--logappend",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
                close_fds=True,
            )
            deadline = time.monotonic() + 45
            while True:
                try:
                    c.admin.command("ping")
                    break
                except Exception as exc:
                    if time.monotonic() > deadline:
                        raise RuntimeError(f"MongoDB did not start; inspect {log_path}") from exc
                    time.sleep(0.2)
        hello = c.admin.command("hello")
        if not hello.get("setName"):
            c.admin.command(
                "replSetInitiate", {"_id": replica, "members": [{"_id": 0, "host": f"127.0.0.1:{port}"}]}
            )
        elif hello["setName"] != replica:
            raise RuntimeError("MongoDB replica-set configuration does not match this application.")
        deadline = time.monotonic() + 45
        while not c.admin.command("hello").get("isWritablePrimary"):
            if time.monotonic() > deadline:
                raise TimeoutError("MongoDB primary election timed out")
            time.sleep(0.2)


def endpoint(config: dict[str, Any]) -> str:
    """Return the local HTTP base URL for the configured application."""
    app = config.get("application", {})
    host = app.get("host", "127.0.0.1")
    if host in {"0.0.0.0", "::"}:
        host = "127.0.0.1"
    return f"http://{host}:{int(app.get('port', 18761))}"


def instance_id(config: dict[str, Any]) -> str:
    """Compute a deterministic hash identifying this configuration file location."""
    return hashlib.sha256(os.path.normcase(str(config_path(config["_path"]))).encode()).hexdigest()


def address_record(config: dict[str, Any]) -> Path:
    """Return the path to the sidecar file recording the active listen host/port."""
    path = Path(config["_path"])
    return path.with_name(path.name + ".listen.json")


def status(config: dict[str, Any]) -> dict[str, Any] | None:
    """Probe the running backend health endpoint, or return None if stopped."""
    addresses = [endpoint(config)]
    if config.get("_path") and address_record(config).is_file():
        try:
            active = json.loads(address_record(config).read_bytes())
            if active["host"] in {"127.0.0.1", "localhost"} and 1 <= active["port"] <= 65535:
                addresses.insert(0, endpoint({"application": active}))
        except (KeyError, ValueError, TypeError, OSError):
            pass
    for address in dict.fromkeys(addresses):
        try:
            with urllib.request.urlopen(address + "/health", timeout=1) as response:
                health: dict[str, Any] = json.load(response)
            if address != endpoint(config) and health.get("config_instance") != instance_id(config):
                continue
            return {**health, "active_endpoint": address}
        except (OSError, ValueError):
            continue
    return None


def application_is_starting(runtime: str | Path) -> bool:
    """Return True if another launcher process holds the startup lock."""
    try:
        with file_lock(Path(runtime) / ".application-running.lock", timeout=0.05):
            return False
    except TimeoutError:
        return True


def ensure_no_maintenance(runtime: str | Path) -> None:
    """Abort if an interrupted maintenance operation marker exists in ``runtime``."""
    marker = Path(runtime) / ".maintenance.json"
    if marker.exists():
        info = json.loads(marker.read_text(encoding="utf8"))
        raise RuntimeError(
            "Memory application maintenance is in progress. Resume record: "
            + str(info.get("resume_file", marker))
        )


class DataDirectoryOwner:
    """Hold the same data-directory lease across requests and hand it off after a verified switch."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.lease: AbstractContextManager[None] | None = file_lock(
            root / ".memory-rag-owner.lock", timeout=1
        )
        self.unavailable: str | None = None

    def __enter__(self) -> DataDirectoryOwner:
        assert self.lease is not None
        try:
            self.lease.__enter__()
        except TimeoutError:
            raise  # A different live application owns these files.
        except OSError as exc:
            self.lease = None
            self.unavailable = str(exc)
        return self

    def __exit__(self, *exc: Any) -> bool | None:
        if self.lease is not None:
            return self.lease.__exit__(*exc)
        return None

    @contextmanager
    def switch(self, target: Path) -> Iterator[None]:
        """Acquire ownership of ``target`` directory before releasing the previous lease."""
        if self.root == target and self.lease is not None:
            yield
            return
        lease = file_lock(target / ".memory-rag-owner.lock", timeout=1)
        lease.__enter__()
        try:
            yield
        except BaseException:
            lease.__exit__(*sys.exc_info())
            raise
        else:
            if self.lease is not None:
                self.lease.__exit__(None, None, None)
            self.root, self.lease = target, lease
            self.unavailable = None


def spawn_independent(config: dict[str, Any], runtime: str | Path) -> None:
    """The short-lived launcher breaks MCP clients' recursive process-tree cleanup."""
    env = {**os.environ, "MEMORY_RAG_CONFIG": config["_path"], "PYTHONIOENCODING": "utf-8"}
    visible = config.get("application", {}).get("visible_console", True) and os.name == "nt"
    local_python = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python = os.environ.get("MEMORY_BACKEND_PYTHON") or (
        str(local_python) if local_python.exists() else sys.executable
    )
    if visible:
        shell = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
        command = [
            shell,
            "-NoProfile",
            "-File",
            str(ROOT / "run.ps1"),
            "start",
            "-Config",
            config["_path"],
            "-Python",
            python,
        ]
    else:
        command = [python, "-u", str(ROOT / "application.py"), "start", "--config", config["_path"]]
    if os.name == "nt":
        from windows_launch import spawn_from_desktop

        if not visible:
            command += ["--log-file", str(Path(runtime) / "application.log")]
        pid = spawn_from_desktop(command, ROOT, visible)
    else:
        with (Path(runtime) / "application.log").open("ab") as log:
            child = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                env=env,
                cwd=ROOT,
                close_fds=True,
                start_new_session=True,
            )
            pid = child.pid
    (Path(runtime) / "application-process.json").write_text(
        json.dumps({"pid": pid, "config_fingerprint": config["_fingerprint"]}), encoding="utf8"
    )


def ensure_application(value: str | Path | None = None) -> str:
    """Start the backend if not already running and return its active base endpoint URL."""
    config = load_config(value)
    app = config.get("application", {})
    runtime = resolve(app.get("runtime_dir", str(Path(config["_path"]).parent.parent / "runtime")))
    runtime.mkdir(parents=True, exist_ok=True)
    ensure_no_maintenance(runtime)
    with file_lock(runtime / ".application-start.lock"):
        current = status(config)
        if current:
            if current.get("config_fingerprint") != config["_fingerprint"]:
                raise RuntimeError(
                    "The application port is using another configuration; stop it or choose a different port."
                )
            return str(current.get("active_endpoint", endpoint(config)))
        already_starting = application_is_starting(runtime)
        if not already_starting:
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            launch = subprocess.run(
                [sys.executable, str(ROOT / "app_runtime.py"), "--spawn", config["_path"], str(runtime)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                creationflags=flags,
                timeout=40,
            )
            if launch.returncode:
                raise RuntimeError(
                    "Application launcher failed: " + launch.stderr.decode("utf8", errors="replace")
                )
        started = time.monotonic()
        deadline = started + float(app.get("startup_timeout_seconds", 180))
        while time.monotonic() < deadline:
            current = status(config)
            if current:
                if current.get("config_fingerprint") != config["_fingerprint"]:
                    raise RuntimeError("Application startup identity mismatch")
                return str(current.get("active_endpoint", endpoint(config)))
            if time.monotonic() - started > 5 and not application_is_starting(runtime):
                raise RuntimeError(
                    f"Memory application stopped during startup. Inspect {runtime / 'application.log'}"
                )
            time.sleep(0.25)
        raise TimeoutError(f"Memory application startup timed out. Inspect {runtime / 'application.log'}")


if __name__ == "__main__" and len(sys.argv) == 4 and sys.argv[1] == "--spawn":
    spawn_independent(load_config(sys.argv[2]), sys.argv[3])
