"""Start an authenticated application-owned local replica set."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from app_security import (
    _path,
    mongo_client_options,
    prepare_credentials,
    provision_accounts,
    require_managed_runtime,
)


def ensure_authenticated_mongodb(config: dict[str, Any]) -> None:
    """Start (if local) and provision the authenticated MongoDB single-node replica set."""
    from pymongo import MongoClient

    from app_runtime import file_lock, resolve

    require_managed_runtime(config)
    mongo = config["storage"]["mongodb"]
    local = mongo.get("local", {})
    prepare_credentials(config)
    if not local.get("auto_start", True):
        with MongoClient(mongo["uri"], **mongo_client_options(config, "writer")) as client:
            client.admin.command("ping")
        return
    parts = urlsplit(mongo["uri"])
    port = parts.port or 27017
    if parts.hostname not in {"127.0.0.1", "localhost"}:
        raise ValueError("Automatic MongoDB startup is local only")
    direct = f"mongodb://127.0.0.1:{port}/?directConnection=true"
    db_path = resolve(local["db_path"])
    db_path.mkdir(parents=True, exist_ok=True)
    log = resolve(local.get("log_path", str(db_path.parent / "mongod.log")))
    log.parent.mkdir(parents=True, exist_ok=True)
    replica = local.get("replica_set", "memory-rag-main")
    with file_lock(db_path.parent / ".mongod-start.lock"):
        anonymous: MongoClient[Any]
        with MongoClient(direct, serverSelectionTimeoutMS=1200) as anonymous:
            try:
                anonymous.admin.command("ping")
                running = True
            except Exception:
                running = False
            if not running:
                executable = local.get("executable") or shutil.which("mongod")
                if not executable or not Path(executable).is_file():
                    raise FileNotFoundError("Configure the installed mongod executable")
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
                        "--keyFile",
                        str(_path(config).parent / "replica.key"),
                        "--auth",
                        "--logpath",
                        str(log),
                        "--logappend",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                deadline = time.monotonic() + 45
                while True:
                    try:
                        anonymous.admin.command("ping")
                        break
                    except Exception as exc:
                        if time.monotonic() > deadline:
                            raise RuntimeError(f"MongoDB did not start; inspect {log}") from exc
                        time.sleep(0.2)
            else:
                # Never add accounts or reconfigure an unrelated service on this port.
                with MongoClient(direct, **mongo_client_options(config, "admin")) as admin:
                    options = admin.admin.command("getCmdLineOpts")["parsed"]
                    if resolve(options.get("storage", {}).get("dbPath", "")) != db_path:
                        raise RuntimeError("MongoDB port belongs to another data directory")
                    if not options.get("security", {}).get("keyFile"):
                        raise RuntimeError("This MongoDB service is not enforcing configured authentication")
            hello = anonymous.admin.command("hello")
            if not hello.get("setName"):
                anonymous.admin.command(
                    "replSetInitiate", {"_id": replica, "members": [{"_id": 0, "host": f"127.0.0.1:{port}"}]}
                )
            elif hello["setName"] != replica:
                raise RuntimeError("Unexpected MongoDB replica set on configured port")
            deadline = time.monotonic() + 45
            while not anonymous.admin.command("hello").get("isWritablePrimary"):
                if time.monotonic() > deadline:
                    raise TimeoutError("MongoDB primary election timed out")
                time.sleep(0.2)
        provision_accounts(config, direct)
