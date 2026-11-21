"""Version-specific initialization for the BGE-M3 / MongoDB project worker."""
from __future__ import annotations
from pathlib import Path
import json

from benchlib.contracts import normalize_records
from benchlib.worker_client import JsonlWorkerClient


class MongoRetriever(JsonlWorkerClient):
    def __init__(self, records, *, project_dir: Path, runtime_dir: Path,
                 window_radius: int = 10, message_top_k: int = 3, reuse_run=None) -> None:
        project_dir = Path(project_dir).resolve()
        if reuse_run:
            baseline=Path(reuse_run).resolve()
            allowed=Path(__file__).resolve().parents[2]/'runs'
            if not baseline.is_relative_to(allowed):
                raise ValueError('Vector reuse must refer to an isolated benchmark run')
            manifest=json.loads((baseline/'run_manifest.json').read_text(encoding='utf8'))
            if manifest.get('status')!='completed' or not manifest.get('source_unchanged_during_run') or not manifest.get('benchmark_unchanged_during_run'):
                raise ValueError('Vector reuse requires a completed run with unchanged source files')
        super().__init__(
            worker_path=Path(__file__).with_name("worker.py"),
            runtime_dir=runtime_dir,
            protected_data=Path(__file__).resolve().parents[4] / "long-term-memory-system-data",
            init_payload={
                "project_dir": str(project_dir), "records": normalize_records(records),
                "window_radius": int(window_radius), "message_top_k": int(message_top_k),
                "reuse_vectors_from":str(Path(reuse_run).resolve()/"runtime"/Path(runtime_dir).name) if reuse_run else None,
            },
        )


def create_retriever(records, *, project_dir, runtime_dir, window_radius, message_top_k, options):
    if set(options)-{"reuse_run"}:
        raise ValueError("Unknown MongoDB adapter options")
    return MongoRetriever(records, project_dir=project_dir, runtime_dir=runtime_dir,
                            window_radius=window_radius, message_top_k=message_top_k, reuse_run=options.get("reuse_run"))
