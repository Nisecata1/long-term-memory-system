"""Snapshot, migrate and verify the current SQLite library without rewriting vectors.

Private snapshots/checkpoints are under this version's ignored runs/YYYY-MM-DD/.
Resume always uses its frozen source snapshot, including after a change of date.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app_runtime import ensure_mongodb, file_lock, load_config, resolve

IMPLEMENTATION = Path(__file__).resolve().parent
VERSION = (
    IMPLEMENTATION.parent
    if IMPLEMENTATION.name == "implementation"
    else IMPLEMENTATION / "benchmark/versions/mongodb_messages_v1"
)
if str(IMPLEMENTATION) not in sys.path:
    sys.path.insert(0, str(IMPLEMENTATION))

TABLES = ["memory_registry", "conversations", "field_records"]
VECTOR_FILES = ["memory_embeddings.npy", "memory.faiss", "meta_NpyRow-to-id.json"]


def write_json(path: str | Path, value: Any) -> None:
    """Atomically write pretty-printed JSON to ``path``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    temp.replace(target)


def sha(path: str | Path) -> str:
    """Compute SHA-256 hex digest of a file using 1 MiB streaming chunks."""
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def logical(entry: dict[str, Any]) -> dict[str, Any]:
    """Convert raw stored entry to its canonical logical form for migration parity checks."""
    result = dict(entry)
    if "source_field_value_json" in result:
        result["source_field_value_json"] = json.loads(result["source_field_value_json"])
    return result


def digest(entry: dict[str, Any]) -> str:
    """Compute canonical content digest of a logical record."""
    return hashlib.sha256(
        json.dumps(logical(entry), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def snapshot(source: str | Path, folder: str | Path, *, already_locked: bool = False) -> Path:
    """Copy the SQLite database and existing vector artifacts into ``folder`` cleanly."""
    source_path = Path(source).resolve()
    folder_path = Path(folder)
    folder_path.mkdir(parents=True, exist_ok=True)
    target = folder_path / "memory.db"
    with nullcontext() if already_locked else file_lock(source_path.parent / ".memory-rag-write.lock"):
        with (
            sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True) as db,
            sqlite3.connect(target) as dest,
        ):
            db.backup(dest)
        files: dict[str, str] = {}
        for name in VECTOR_FILES:
            path = source_path.parent / name
            if path.exists():
                shutil.copy2(path, folder_path / name)
                files[name] = sha(folder_path / name)
        files["memory.db"] = sha(target)
    write_json(folder_path / "snapshot.json", {"source": str(source_path), "files_sha256": files})
    return target


def source_entries(
    connection: sqlite3.Connection,
    codec: Any,
    after: str = "",
) -> Iterator[dict[str, Any]]:
    """Yield decoded logical entries sequentially from SQLite ``all_memory_view``."""
    connection.row_factory = sqlite3.Row
    cursor = connection.execute("SELECT * FROM all_memory_view WHERE id > ? ORDER BY id", (after,))
    for row in cursor:
        yield codec.build_entry_from_sqlite_row(row)


def migrate(
    source: str | Path | None,
    config_path: str | Path,
    run_dir: str | Path | None = None,
    resume: str | Path | None = None,
    *,
    source_locked: bool = False,
) -> Path:
    config = load_config(config_path)
    if config["storage"]["backend"] != "mongodb":
        raise ValueError("Migration config must select MongoDB")
    ensure_mongodb(config)
    os.environ["MEMORY_RAG_CONFIG"] = config["_path"]
    import server_utils as utils
    from mongo_store import MongoMemoryStore

    policy = utils.get_memory_store().policy
    from app_security import mongo_client_options

    store = MongoMemoryStore(
        config["storage"]["mongodb"]["uri"],
        config["storage"]["mongodb"]["database"],
        policy,
        allow_incomplete_migration=True,
        client_options=mongo_client_options(config),
    )
    store.ensure_store_ready()
    if resume:
        run_dir = Path(resume).resolve()
        state = json.loads((run_dir / "state.json").read_text(encoding="utf8"))
        if state["database"] != store.db.name:
            raise ValueError("Resume database differs from saved migration")
        if (
            state.get("target_uri_sha256")
            != hashlib.sha256(config["storage"]["mongodb"]["uri"].encode()).hexdigest()
        ):
            raise ValueError("Resume connection differs from saved migration")
        owner = store.db["_schema"].find_one({"_id": "migration"})
        if owner and Path(owner["run_dir"]).resolve() != run_dir:
            raise ValueError("Another migration owns this target database")
        saved = json.loads((run_dir / "source/snapshot.json").read_text(encoding="utf8"))
        for name, expected in saved["files_sha256"].items():
            if sha(run_dir / "source" / name) != expected:
                raise RuntimeError("Migration source snapshot has changed")
    else:
        assert source is not None
        stamp = datetime.now(timezone(timedelta(hours=8)))
        run_dir = (
            Path(run_dir)
            if run_dir
            else resolve(config.get("migration", {}).get("artifacts_dir", VERSION / "runs"))
            / stamp.strftime("%Y-%m-%d")
            / stamp.strftime("%H%M%S-%f")
        )
        run_dir = run_dir.resolve()
        run_dir.mkdir(parents=True, exist_ok=False)
        if any(store.db[name].count_documents({}) for name in TABLES + ["chat_messages"]):
            raise ValueError(
                "A new migration requires an empty target database; use --resume for an interrupted run"
            )
        snapshot(source, run_dir / "source", already_locked=source_locked)
        state = {
            "status": "running",
            "database": store.db.name,
            "target_uri_sha256": hashlib.sha256(config["storage"]["mongodb"]["uri"].encode()).hexdigest(),
            "last_id": "",
            "migrated_records": 0,
            "run_dir": str(run_dir.resolve()),
        }
        write_json(run_dir / "state.json", state)
    source_db = run_dir / "source/memory.db"
    store.db["_schema"].replace_one(
        {"_id": "migration"}, {"_id": "migration", "status": "running", "run_dir": str(run_dir)}, upsert=True
    )
    try:
        with sqlite3.connect(source_db.as_uri() + "?mode=ro", uri=True) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] != 4:
                raise ValueError("Source SQLite schema must be v4")
            batch: list[dict[str, Any]] = []

            def flush() -> None:
                if not batch:
                    return
                store.upsert_store_entries(batch)
                state.update(last_id=batch[-1]["id"], migrated_records=state["migrated_records"] + len(batch))
                write_json(run_dir / "state.json", state)
                print(f"Migrated {state['migrated_records']} logical entries", flush=True)
                batch.clear()

            for entry in source_entries(db, store, state["last_id"]):
                batch.append(entry)
                if len(batch) >= 100:
                    flush()
            flush()
            counts = {table: db.execute("SELECT count(*) FROM " + table).fetchone()[0] for table in TABLES}
            target_counts = {table: store.db[table].count_documents({}) for table in TABLES}
            if counts != target_counts:
                raise RuntimeError(f"Table count mismatch: {counts} != {target_counts}")
            state["status"] = "verifying"
            write_json(run_dir / "state.json", state)
            batch = []
            verified = 0
            retrieval_hash = hashlib.sha256()

            def verify_batch() -> None:
                nonlocal verified
                if not batch:
                    return
                targets = {e["id"]: e for e in store.fetch_store_entries_by_ids([e["id"] for e in batch])}
                for entry in batch:
                    actual = targets.get(entry["id"])
                    if actual is None or digest(entry) != digest(actual):
                        raise RuntimeError(f"Content mismatch: {entry['id']}")
                    if utils.build_retrieval_text(entry) != utils.build_retrieval_text(actual):
                        raise RuntimeError(f"Retrieval text mismatch: {entry['id']}")
                    retrieval_hash.update(
                        json.dumps(
                            [entry["id"], utils.build_retrieval_text(entry)], ensure_ascii=False
                        ).encode()
                    )
                    verified += 1
                batch.clear()

            for entry in source_entries(db, store):
                batch.append(entry)
                if len(batch) >= 200:
                    verify_batch()
            verify_batch()
            message_count = 0
            for (raw,) in db.execute("SELECT raw_dialogue FROM conversations"):
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    message_count += len(parsed.get("messages", []))
            if store.db.chat_messages.count_documents({}) != message_count:
                raise RuntimeError("Message count mismatch")
            orphan_messages = list(
                store.db.chat_messages.aggregate(
                    [
                        {
                            "$lookup": {
                                "from": "conversations",
                                "localField": "conversation_id",
                                "foreignField": "_id",
                                "as": "parent",
                            }
                        },
                        {"$match": {"parent": {"$size": 0}}},
                        {"$limit": 1},
                    ]
                )
            )
            if orphan_messages:
                raise RuntimeError("Orphan chat message detected")
            source_index_ids = [
                e["id"]
                for e in sorted(
                    source_entries(db, store),
                    key=lambda e: (e["updated_at"], e["created_at"], e["id"]),
                    reverse=True,
                )
                if utils.build_retrieval_text(e)
            ]
            if source_index_ids != store.fetch_ordered_store_entry_ids():
                raise RuntimeError("Indexable ID order mismatch")
            meta_path = run_dir / "source/meta_NpyRow-to-id.json"
            vector_status = "no_existing_vectors"
            if meta_path.exists():
                meta = json.loads(meta_path.read_text(encoding="utf8"))
                if meta["row_to_id"] != source_index_ids:
                    raise RuntimeError(
                        "Existing FAISS mapping does not match the source data; migration cannot silently reuse it"
                    )
                if meta["embedding_model_fingerprint"] != utils.build_embedding_model_fingerprint(
                    utils.resolve_embed_model_path()
                ):
                    raise RuntimeError("Embedding model fingerprint mismatch")
                if (
                    meta["retrieval_field_signature"] != utils.RETRIEVAL_FIELD_SIGNATURE
                    or meta["field_record_derivation_signature"] != utils.FIELD_RECORD_DERIVATION_SIGNATURE
                ):
                    raise RuntimeError("Vector derivation signature mismatch")
                vector_status = "verified_unchanged"
        converted = run_dir / "converted"
        converted.mkdir(exist_ok=True)
        for collection in TABLES + ["chat_messages"]:
            with (converted / (collection + ".jsonl")).open("w", encoding="utf8") as out:
                for document in store.db[collection].find({}).sort("_id", 1):
                    out.write(json.dumps(document, ensure_ascii=False) + "\n")
        report = {
            "status": "complete",
            "database": store.db.name,
            "counts": counts,
            "message_count": message_count,
            "verified_logical_entries": verified,
            "retrieval_text_sha256": retrieval_hash.hexdigest(),
            "vectors": vector_status,
            "vector_computations": 0,
            "source_snapshot": json.loads((run_dir / "source/snapshot.json").read_text(encoding="utf8")),
            "note": "Historical records sharing a source session remain distinct; no automatic merge.",
        }
        write_json(run_dir / "verification.json", report)
        store.db["_schema"].update_one(
            {"_id": "migration"}, {"$set": {"status": "complete", "verified_entries": verified}}
        )
        state["status"] = "complete"
        state.pop("error", None)
        write_json(run_dir / "state.json", state)
        print(json.dumps({"run_dir": str(run_dir), "report": report}, ensure_ascii=False), flush=True)
        return run_dir
    except BaseException as exc:
        state["status"] = "failed"
        state["error"] = f"{type(exc).__name__}: {exc}"
        write_json(run_dir / "state.json", state)
        raise


def export_sqlite(config_path: str | Path, destination: str | Path) -> None:
    """Export an authenticated, WAL-clean MongoDB database back into a standalone SQLite archive."""
    config = load_config(config_path)
    os.environ["MEMORY_RAG_CONFIG"] = config["_path"]
    ensure_mongodb(config)
    import server_utils as utils
    from memory_store import SQLiteMemoryStore

    utils.configure_runtime(config["_path"])
    source = utils.get_memory_store()
    target_path = Path(destination).resolve()
    if target_path.exists():
        raise FileExistsError("Rollback export must create a fresh SQLite file")
    with utils.cross_process_write_lock(timeout_seconds=180):
        from write_ahead_log import WriteAheadLog

        checkpoint = source.db["_schema"].find_one({"_id": "index_integrity"})
        if WriteAheadLog(utils.WAL_DIR).pending() or (checkpoint and checkpoint.get("status") != "ready"):
            raise RuntimeError("Finish WAL recovery or repair the index before exporting its files")
        if checkpoint and checkpoint.get("wal_format") == 1:
            import threading

            from index_integrity import IndexCoordinator

            IndexCoordinator(utils, threading.RLock()).check(force=True)
        target = SQLiteMemoryStore(target_path, source.policy)
        exported: dict[str, str] = {}
        for batch in source.iter_store_entries_in_batches():
            target.upsert_store_entries(batch)
            exported.update((entry["id"], digest(entry)) for entry in batch)
        with sqlite3.connect(target_path) as db:
            restored = {entry["id"]: digest(entry) for entry in source_entries(db, target)}
        if restored != exported:
            raise RuntimeError("Rollback export verification failed")
        files = {"memory.db": sha(target_path)}
        for name, path in zip(
            VECTOR_FILES,
            [utils.EMBEDDINGS_PATH, utils.INDEX_PATH, utils.META_PATH],
            strict=True,
        ):
            if path.exists():
                output = target_path.parent / name
                if output.resolve() == path.resolve():
                    raise ValueError("Export into a separate rollback directory")
                shutil.copy2(path, output)
                files[name] = sha(output)
        write_json(
            target_path.parent / "sqlite_export.json",
            {
                "status": "complete",
                "database": source.db.name,
                "verified_entries": len(exported),
                "files_sha256": files,
                "vector_computations": 0,
            },
        )
    print("Verified MongoDB -> SQLite export:", target_path)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--source")
    parser.add_argument("--run-dir")
    parser.add_argument("--resume")
    parser.add_argument("--export-sqlite")
    parser.add_argument("--list-pending", action="store_true")
    parser.add_argument("--resume-pending", action="store_true")
    args = parser.parse_args()
    if args.list_pending or args.resume_pending:
        database = load_config(args.config)["storage"]["mongodb"]["database"]
        pending = []
        for path in sorted(
            resolve(
                load_config(args.config).get("migration", {}).get("artifacts_dir", VERSION / "runs")
            ).glob("*/*/state.json")
        ):
            item = json.loads(path.read_text(encoding="utf8"))
            if item.get("status") != "complete" and item.get("database") == database:
                pending.append((path.parent, item))
        if args.list_pending:
            print(
                json.dumps(
                    [{"run_dir": str(p), "state": s} for p, s in pending], ensure_ascii=False, indent=2
                )
            )
            return
        if not pending:
            print("No unfinished migration for this configured database.")
            return
        # One target database has one migration lineage; an ambiguous manual history is not guessed.
        if len(pending) > 1:
            raise ValueError(
                "Multiple unfinished migration histories target this database; choose --resume with the explicit run directory"
            )
        migrate(None, args.config, resume=pending[0][0])
        return
    if args.export_sqlite:
        export_sqlite(args.config, args.export_sqlite)
        return
    if not args.source and not args.resume:
        parser.error("--source or --resume is required")
    migrate(args.source, args.config, args.run_dir, args.resume)


if __name__ == "__main__":
    main()
