"""Detect interrupted coordinated writes and out-of-band vector changes.

Database transactions cannot atomically commit external FAISS files. A durable
pending marker blocks search after an interrupted update until application repair.
This detects file changes; OS account isolation is required to deny arbitrary file IO.
"""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import threading
import uuid

WRITE_TOOLS = {'save_fact', 'save_chatEvent', 'create_project', 'save_project', 'update', 'delete_by_ids'}


class IndexCoordinator:
    def __init__(self, utils, operation_lock):
        self.utils = utils
        self.lock = operation_lock
        self.store = utils.get_memory_store()
        self.state = self.store.db['_schema']
        self.paths = {'memory_embeddings.npy': utils.EMBEDDINGS_PATH, 'memory.faiss': utils.INDEX_PATH, 'meta_NpyRow-to-id.json': utils.META_PATH}
        self._stat = None
        self._pending_worker_token = None

    def _revision(self):
        return (self.state.find_one({'_id': 'store_revision'}) or {}).get('value', 0)

    def _signature(self):
        result = []
        for path in self.paths.values():
            value = path.stat() if path.exists() else None
            result.append((value.st_size, value.st_mtime_ns, value.st_ctime_ns) if value else None)
        return tuple(result)

    def _hashes(self):
        result = {}
        for name, path in self.paths.items():
            if not path.exists():
                result[name] = None
                continue
            digest = hashlib.sha256()
            with path.open('rb') as stream:
                for data in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(data)
            result[name] = digest.hexdigest()
        return result

    def initialize(self):
        state = self.state.find_one({'_id': 'index_integrity'})
        if state:
            return self.check(force=True)
        if self.store.count_public_store_entries():
            migration = self.state.find_one({'_id': 'migration'}) or {}
            if migration.get('status') != 'complete':
                raise RuntimeError('Existing data needs a verified migration or application repair before index initialization')
            report = json.loads((Path(migration['run_dir']) / 'verification.json').read_text(encoding='utf8'))
            expected = report['source_snapshot']['files_sha256']
            if self._hashes() != {name: expected.get(name) for name in self.paths}:
                raise RuntimeError('Vector files differ from the verified migration snapshot')
        self.seal()

    def check(self, force=False):
        state = self.state.find_one({'_id': 'index_integrity'}) or {}
        worker=self.utils._BACKGROUND_REBUILD_THREAD
        if (state.get('status')=='pending' and state.get('token')==self._pending_worker_token
                and self._pending_worker_token and worker is not None and not worker.is_alive()
                and self.utils.load_rebuild_state().get('state')=='idle'):
            self.seal()
            state=self.state.find_one({'_id':'index_integrity'})
        if state.get('status') != 'ready' or state.get('revision') != self._revision():
            raise RuntimeError('Database/index update is incomplete; use application.py repair-index before search or further writes')
        signature = self._signature()
        if force or signature != self._stat:
            if self._hashes() != state.get('files_sha256'):
                raise RuntimeError('Vector files were modified outside the application; search and writes are blocked until application repair')
            self._stat = signature

    def seal(self):
        ids = self.store.fetch_ordered_store_entry_ids()
        meta = json.loads(self.utils.META_PATH.read_text(encoding='utf8')) if self.utils.META_PATH.exists() else {'row_to_id': []}
        if meta.get('row_to_id') != ids:
            raise RuntimeError('Database and vector row mapping differ; application repair is required')
        if ids:
            import numpy as np
            import faiss
            matrix = np.load(self.utils.EMBEDDINGS_PATH, mmap_mode='r')
            index = faiss.read_index(str(self.utils.INDEX_PATH))
            if matrix.ndim != 2 or matrix.shape[0] != len(ids) or index.ntotal != len(ids) or matrix.shape[1] != index.d:
                raise RuntimeError('Vector matrix, FAISS and record counts do not agree')
            del matrix, index
        self.state.replace_one({'_id': 'index_integrity'}, {'_id': 'index_integrity', 'status': 'ready',
                               'revision': self._revision(), 'files_sha256': self._hashes()}, upsert=True)
        self._stat = self._signature()
        self._pending_worker_token = None

    def execute(self, name, function, *args, **kwargs):
        if name not in WRITE_TOOLS:
            if name == 'search':
                self.check()
            return function(*args, **kwargs)
        self.check()
        before_revision = self._revision()
        before_hashes = self.state.find_one({'_id':'index_integrity'})['files_sha256']
        token=uuid.uuid4().hex
        self.state.update_one({'_id': 'index_integrity'}, {'$set': {'status': 'pending', 'operation': name,'token':token}})
        try:
            result = function(*args, **kwargs)
        except BaseException:
            # Input validation/rolled-back transactions can safely leave the old generation.
            if self._revision() == before_revision and self._hashes() == before_hashes:
                self.state.update_one({'_id': 'index_integrity'}, {'$set': {'status': 'ready'}, '$unset': {'operation': ''}})
            raise
        worker = self.utils._BACKGROUND_REBUILD_THREAD
        if worker is not None and worker.is_alive():
            self._pending_worker_token = token
            def finish():
                worker.join()
                with self.lock:
                    current=self.state.find_one({'_id':'index_integrity'}) or {}
                    if current.get('token')==token and self.utils.load_rebuild_state().get('state') == 'idle':
                        self.seal()
            threading.Thread(target=finish, name='index-integrity-finalize', daemon=True).start()
        else:
            self.seal()
        return result
