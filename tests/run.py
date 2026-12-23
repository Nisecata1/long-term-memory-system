import contextlib
import ctypes
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main():
    from pymongo import MongoClient
    from pymongo.errors import AutoReconnect, ServerSelectionTimeoutError

    with tempfile.TemporaryDirectory(prefix="memory-rag-tests-") as temporary:
        folder = Path(temporary).resolve()
        assert folder.parent == Path(tempfile.gettempdir()).resolve() and folder.name.startswith(
            "memory-rag-tests-"
        )
        config = yaml.safe_load((ROOT / "config/settings.yaml").read_text(encoding="utf8"))
        model = Path(config["embedding"]["model_path"])
        config["embedding"]["model_path"] = str(
            (ROOT / model).resolve() if not model.is_absolute() else model.resolve()
        )
        config["security"] = {"managed_writes_only": False, "mongodb_auth": False}
        data = folder / "data"
        config["paths"] = {key: str(data / Path(value).name) for key, value in config["paths"].items()}
        config["paths"].update(ai_memory_dir=str(folder), data_dir=str(data))
        config["storage"]["backend"] = "mongodb"
        config["storage"]["sqlite_path"] = str(data / "memory.db")
        uri = f"mongodb://127.0.0.1:{free_port()}/?replicaSet=memory-rag-tests&directConnection=true"
        config["storage"]["mongodb"].update(uri=uri, database="memory_rag_tests")
        config["storage"]["mongodb"]["local"].update(
            auto_start=True,
            db_path=str(folder / "mongo/db"),
            log_path=str(folder / "mongo/mongod.log"),
            replica_set="memory-rag-tests",
        )
        config["application"].update(
            port=free_port(), runtime_dir=str(folder / "app"), visible_console=False, preload_model=False
        )
        config["migration"] = {"artifacts_dir": str(folder / "migrations")}
        path = folder / "settings.yaml"
        path.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf8")
        pythonpath = os.pathsep.join(
            item for item in (str(SRC), str(ROOT), os.environ.get("PYTHONPATH", "")) if item
        )
        environment = {
            **os.environ,
            "MEMORY_RAG_CONFIG": str(path),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONPATH": pythonpath,
        }
        try:
            ready = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "src/application.py"),
                    "migrate",
                    "--config",
                    str(path),
                    "--list-pending",
                ],
                cwd=ROOT,
                env=environment,
                capture_output=True,
                text=True,
            )
            if ready.returncode:
                print(ready.stdout + ready.stderr, file=sys.stderr)
                return ready.returncode
            if len(sys.argv) > 1 and sys.argv[1] == "--serve-web-fixture":
                command = [sys.executable, str(ROOT / "tests/browser_fixture.py"), *sys.argv[2:]]
            else:
                command = [
                    sys.executable,
                    "-m",
                    "unittest",
                    "discover",
                    "-s",
                    str(ROOT / "tests"),
                    "-v",
                    *sys.argv[1:],
                ]
            return subprocess.run(command, cwd=ROOT, env=environment).returncode
        finally:
            pid = None
            try:
                with MongoClient(uri, serverSelectionTimeoutMS=1200) as client:
                    actual = Path(
                        client.admin.command("getCmdLineOpts")["parsed"]["storage"]["dbPath"]
                    ).resolve()
                    if actual != folder / "mongo/db":
                        raise RuntimeError("Refusing to stop a MongoDB not owned by this test run")
                    pid = client.admin.command("serverStatus")["pid"]
                    with contextlib.suppress(AutoReconnect):
                        client.admin.command("shutdown", force=True)
            except ServerSelectionTimeoutError:
                pass
            if pid and os.name == "nt":
                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
                kernel.OpenProcess.restype = ctypes.c_void_p
                kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
                kernel.CloseHandle.argtypes = [ctypes.c_void_p]
                handle = kernel.OpenProcess(0x00100000, False, pid)
                if handle:
                    try:
                        kernel.WaitForSingleObject(handle, 15000)
                    finally:
                        kernel.CloseHandle(handle)


if __name__ == "__main__":
    raise SystemExit(main())
