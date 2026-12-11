"""Coordinate the MongoDB commit and publication of one verified set of derived files."""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
from pathlib import Path
import threading
import uuid

from pymongo import ReturnDocument
from pymongo.errors import ConnectionFailure, WTimeoutError
from pymongo.read_concern import ReadConcern
from pymongo.read_preferences import ReadPreference
from pymongo.write_concern import WriteConcern

from write_ahead_log import (
    WriteAheadLog, current_write, durable_remove, durable_replace, file_hash, stage_path, writing,
)

WRITE_TOOLS = {'save_conversation', 'update', 'delete_by_ids'}
FILE_OPERATIONS = {'repair-index', 'refresh-timeline'}
CHECKPOINT = {'_id': 'index_integrity'}
TIMELINE = 'timeline.md'
log = logging.getLogger(__name__)


class IndexCoordinator:
    def __init__(self, utils, operation_lock):
        self.utils = utils
        self.lock = operation_lock
        self.store = utils.get_memory_store()
        self.state = self.store.db['_schema'].with_options(
            read_concern=ReadConcern('majority'), read_preference=ReadPreference.PRIMARY,
            write_concern=WriteConcern('majority', j=True))
        self.paths = {'memory_embeddings.npy': utils.EMBEDDINGS_PATH, 'memory.faiss': utils.INDEX_PATH,
                      'meta_NpyRow-to-id.json': utils.META_PATH, TIMELINE: utils.TIMELINE_PATH}
        self.wal = WriteAheadLog(utils.WAL_DIR)
        self.database_id = None
        self._stat = None
        self.recovering = False
        self.recovery_error = None
        self.recovery_thread = None
        self._stopping = threading.Event()

    def _identify(self):
        identity = self.state.find_one_and_update(
            {'_id': 'wal_identity'}, {'$setOnInsert': {'uuid': uuid.uuid4().hex}},
            upsert=True, return_document=ReturnDocument.AFTER)
        self.database_id = identity['uuid']

    def _checkpoint(self):
        return self.state.find_one(CHECKPOINT) or {}

    def _revision_doc(self):
        return self.state.find_one({'_id': 'store_revision'}) or {'value': 0}

    def _signature(self):
        result = []
        for path in self.paths.values():
            try:
                stat = path.stat()
            except FileNotFoundError:
                result.append(None)
            else:
                result.append((stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
        return tuple(result)

    def _hashes(self):
        return {name: file_hash(path) for name, path in self.paths.items()}

    def _validate_layout(self, ids=None, *, paths=None):
        import faiss
        import numpy as np

        paths = self.paths if paths is None else paths
        if ids is None:
            ids = self.store.fetch_ordered_store_entry_ids()
        if not ids:
            if any(path.exists() for name, path in paths.items() if name != TIMELINE):
                raise RuntimeError('An empty index must have no vector files')
            return
        meta = json.loads(paths['meta_NpyRow-to-id.json'].read_bytes())
        if meta.get('row_to_id') != ids:
            raise RuntimeError('Database and vector row mapping differ')
        matrix = np.load(paths['memory_embeddings.npy'], mmap_mode='r', allow_pickle=False)
        index = faiss.read_index(str(paths['memory.faiss']))
        if (matrix.ndim != 2 or matrix.shape != (len(ids), index.d)
                or index.ntotal != len(ids) or meta.get('dim') != index.d):
            raise RuntimeError('Vector matrix, FAISS and record counts do not agree')

    def _timeline(self):
        self.utils.write_text_atomic(self.utils.TIMELINE_PATH, self.utils.build_timeline_markdown_from_batches(
            self.utils.iter_public_entries_for_timeline()))

    def _verify_existing_vectors(self, state):
        if state and (state.get('status') != 'ready' or state.get('revision') != self._revision_doc()['value']):
            raise RuntimeError('Incomplete database checkpoint without a matching WAL. Use application.py repair-index')
        expected = state.get('files_sha256')
        if state and (not isinstance(expected, dict) or not (self.paths.keys() - {TIMELINE}) <= expected.keys()):
            raise RuntimeError('Existing checkpoint lacks the verified vector hashes. Use application.py repair-index')
        if not state and self.store.count_public_store_entries():
            migration = self.state.find_one({'_id': 'migration'}) or {}
            if migration.get('status') != 'complete':
                raise RuntimeError('Existing data needs a verified migration or application repair')
            report = json.loads((Path(migration['run_dir']) / 'verification.json').read_bytes())
            expected = report['source_snapshot']['files_sha256']
        if expected is not None and any(file_hash(path) != expected.get(name)
                                        for name, path in self.paths.items() if name != TIMELINE):
            raise RuntimeError('Vector files were modified outside the application. Use application.py repair-index')
        self._validate_layout()

    def verify(self):
        with self.utils.cross_process_write_lock(timeout_seconds=180):
            if self.wal.pending():
                raise RuntimeError('A WAL operation is incomplete. Start the application to recover it')
            state = self._checkpoint()
            if state.get('wal_format') == 1:
                self._verify_ready(force=True)
                self._validate_layout()
            else:
                self._verify_existing_vectors(state)

    def initialize(self):
        with self.utils.cross_process_write_lock(timeout_seconds=180):
            self._identify()
            record = self.wal.load()
            if record is not None:
                self._recover(record)
            self.wal.clean_temporary_files()
            state = self._checkpoint()
            if state.get('wal_format') == 1:
                self._verify_ready(force=True)
                return
            # Upgrade an existing verified three-file checkpoint without re-encoding embeddings.
            self._verify_existing_vectors(state)
            self._timeline()
            meta = json.loads(self.utils.META_PATH.read_bytes()) if self.utils.META_PATH.exists() else {}
            self.state.replace_one(CHECKPOINT, {**CHECKPOINT, 'status': 'ready', 'wal_format': 1,
                                   'field_policy': meta.get('field_record_derivation_signature', self.utils.FIELD_RECORD_DERIVATION_SIGNATURE),
                                   'revision': self._revision_doc()['value'], 'files_sha256': self._hashes()}, upsert=True)
            self._stat = self._signature()

    def start(self):
        # A large recovery can take longer than the HTTP bootstrap timeout. Details stay readable.
        if not self.wal.pending():
            try:
                self.initialize()
                return
            except (ConnectionFailure, WTimeoutError):
                pass
            except Exception as error:
                self.recovery_error = str(error)
                log.exception('Index initialization requires attention')
                return
        self.recovering = True

        def recover():
            try:
                while not self._stopping.is_set():
                    try:
                        self.initialize()
                        self.recovery_error = None
                        return
                    except (ConnectionFailure, WTimeoutError) as error:
                        self.recovery_error = str(error)
                        self._stopping.wait(2)
            except Exception as error:
                self.recovery_error = str(error)
                log.exception('Index recovery requires attention')
            finally:
                self.recovering = False

        self.recovery_thread = threading.Thread(target=recover, name='wal-recovery')
        self.recovery_thread.start()

    def close(self):
        self._stopping.set()
        if self.recovery_thread:
            self.recovery_thread.join()

    def _verify_ready(self, force=False, *, check_policy=True):
        state = self._checkpoint()
        if state.get('status') != 'ready' or state.get('revision') != self._revision_doc()['value']:
            raise RuntimeError('Database/index update is incomplete; search and further writes are unavailable')
        if check_policy and state.get('field_policy', self.utils.FIELD_RECORD_DERIVATION_SIGNATURE) != self.utils.FIELD_RECORD_DERIVATION_SIGNATURE:
            raise RuntimeError('The field derivation policy has changed. Use application.py rebuild-fields')
        signature = self._signature()
        if force or signature != self._stat:
            if self._hashes() != state.get('files_sha256'):
                raise RuntimeError('Derived files were modified outside the application. Use application.py repair-index')
            self._stat = signature
        return state

    def check(self, force=False):
        if self.recovering:
            raise RuntimeError(self.recovery_error or 'The application is recovering an interrupted write')
        if self.recovery_error:
            raise RuntimeError(self.recovery_error)
        if self.wal.pending():
            raise RuntimeError('A WAL operation is incomplete; search and further writes are unavailable')
        state = self._verify_ready(force)
        return state['revision'], state.get('last_operation_id')

    def execute(self, name, function, *args, **kwargs):
        with self.lock:
            if name in WRITE_TOOLS:
                self.check()
                with writing(self, name) as scope:
                    try:
                        return function(*args, **kwargs)
                    except OSError as error:
                        if scope.record is None or not self.wal.pending():
                            raise
                        raise RuntimeError(f"操作 {scope.record['operation_id']} 的文件写入未完成。"
                                           f"请核实数据库记录并重启后端以继续恢复。{error}") from error
            if name == 'search':
                generation = self.check()
                result = function(*args, **kwargs)
                if self.check() != generation:
                    raise RuntimeError('The index changed during the search. Retry the query')
                return result
            return function(*args, **kwargs)

    def _begin(self, scope, record_ids):
        if self.database_id is None:
            self._identify()
        if self.wal.load() is not None:
            raise RuntimeError('An earlier WAL operation still requires recovery')
        name = scope.name
        if name not in FILE_OPERATIONS:
            state = self._verify_ready(check_policy=name != 'rebuild-fields')
        else:
            state = self._checkpoint()
        base = self._revision_doc()['value']
        before = self._hashes() if name in FILE_OPERATIONS else state['files_sha256']
        if name == 'refresh-timeline':
            if (state.get('status') != 'ready' or state.get('revision') != base or
                    any(before[key] != state['files_sha256'].get(key) for key in self.paths if key != TIMELINE)):
                raise RuntimeError('Verify or repair the vector index before refreshing the timeline')
        record = {'format_version': 1, 'operation_id': uuid.uuid4().hex, 'operation': name,
                  'database_id': self.database_id, 'database_name': self.store.db.name, 'record_ids': sorted(record_ids),
                  'base_revision': base, 'target_revision': base if name in FILE_OPERATIONS else base + 1,
                  'field_policy': (self.utils.FIELD_RECORD_DERIVATION_SIGNATURE if name == 'rebuild-fields' else
                                   state.get('field_policy', self.utils.FIELD_RECORD_DERIVATION_SIGNATURE)),
                  'prior_state': {key: state.get(key) for key in
                                  ('status', 'revision', 'token', 'last_operation_id', 'last_aborted_operation_id')},
                  'base_hashes': before, 'files_sha256': None}
        self.wal.save(record)
        scope.record = record
        self._mark_pending(record)
        return record

    def _mark_pending(self, record):
        fields = {'status': 'pending', 'revision': record['base_revision'], 'token': record['operation_id'],
                  'operation': record['operation']}
        change = {'$set': fields}
        if record['operation'] in FILE_OPERATIONS:
            fields['committed_revision'] = record['target_revision']
        else:
            change['$unset'] = {'committed_revision': ''}
        result = self.state.update_one({**CHECKPOINT, **record['prior_state']}, change)
        if result.matched_count != 1:
            raise RuntimeError('Database checkpoint changed before the WAL could claim it')

    @contextmanager
    def transaction(self, scope, record_ids):
        record = self._begin(scope, record_ids)
        try:
            with self.store.transaction(operation_id=record['operation_id'], base_revision=record['base_revision']) as tx:
                yield tx
        except Exception:
            # CAS on the same document as the MongoDB transaction fences a late commit.
            # If MongoDB cannot confirm the outcome, leave all recovery evidence intact.
            self._abort_if_uncommitted(record)
            raise

    def _abort_if_uncommitted(self, record):
        base = record['base_revision']
        state = self._checkpoint()
        if state.get('committed_revision') is not None or self._revision_doc()['value'] != base:
            return False
        if self._hashes() != record['base_hashes']:
            raise RuntimeError('Files differ from the pre-transaction checkpoint; WAL retained')
        result = self.state.update_one(
            {**CHECKPOINT, 'status': 'pending', 'token': record['operation_id'], 'revision': base,
             'committed_revision': {'$exists': False}},
            {'$set': {'status': 'ready', 'last_aborted_operation_id': record['operation_id']},
             '$unset': {'token': '', 'operation': ''}})
        if result.matched_count:
            self.wal.discard(record, self.paths.values())
            return True
        return False

    def assert_committed(self, record):
        revision = self._revision_doc()
        state = self._checkpoint()
        if (state.get('status') != 'pending' or state.get('token') != record['operation_id']
                or state.get('committed_revision') != record['target_revision']
                or revision['value'] != record['target_revision']
                or (record['operation'] not in FILE_OPERATIONS and
                    revision.get('last_operation_id') != record['operation_id'])):
            raise RuntimeError('MongoDB cannot confirm the WAL operation and revision; WAL retained')

    def finish(self, record, rebuild_state=None):
        self.assert_committed(record)
        hashes = {name: file_hash(stage_path(path, record['operation_id'])) for name, path in self.paths.items()}
        if record['operation'] == 'refresh-timeline':
            hashes.update({key: value for key, value in record['base_hashes'].items() if key != TIMELINE})
        if hashes[TIMELINE] is None:
            raise RuntimeError('The staged timeline is missing')
        record['files_sha256'] = hashes
        self.wal.save(record)
        if not self._publish(record, rebuild_state):
            raise RuntimeError('Staged files differ from the WAL manifest')

    def _publish(self, record, rebuild_state=None):
        self.assert_committed(record)
        expected = record['files_sha256']
        if not expected or set(expected) != set(self.paths) or not expected[TIMELINE]:
            return False
        ids = self.store.fetch_ordered_store_entry_ids()
        if any((expected[name] is not None) != bool(ids) for name in self.paths if name != TIMELINE):
            return False
        changes = []
        for name, path in self.paths.items():
            wanted = expected[name]
            if file_hash(path) == wanted:
                continue
            staged = stage_path(path, record['operation_id'])
            if wanted is not None and file_hash(staged) != wanted:
                return False
            changes.append((staged if wanted is not None else None, path))
        for staged, path in changes:
            if staged is None:
                durable_remove(path)
            else:
                durable_replace(staged, path)
        self._validate_layout(ids)
        if self._hashes() != expected:
            raise RuntimeError('Published files differ from the WAL manifest')
        self.utils.write_rebuild_state(rebuild_state or self.utils.build_rebuild_state_snapshot(
            state='idle', finished_at=self.utils.now_iso(), target_entry_count=len(ids)))
        self.assert_committed(record)
        new_state = {**CHECKPOINT, 'status': 'ready', 'wal_format': 1, 'revision': record['target_revision'],
                     'field_policy': record['field_policy'],
                     'last_operation_id': record['operation_id'], 'files_sha256': expected}
        result = self.state.replace_one({**CHECKPOINT, 'status': 'pending', 'token': record['operation_id'],
                                         'committed_revision': record['target_revision']}, new_state)
        if result.matched_count != 1:
            raise RuntimeError('The checkpoint changed during publication; WAL retained')
        self._stat = self._signature()
        self.wal.discard(record, self.paths.values())
        return True

    def _build_files(self, record):
        self._timeline()
        if record['operation'] != 'refresh-timeline':
            self.utils.rebuild_committed_index()
        self.finish(record)

    def _recover(self, record):
        if record['database_id'] != self.database_id or record['database_name'] != self.store.db.name:
            raise RuntimeError('The WAL belongs to a different database; WAL retained')
        state = self._checkpoint()
        revision = self._revision_doc()['value']
        if state.get('status') == 'ready' and state.get('last_operation_id') == record['operation_id']:
            if (revision != record['target_revision'] or state['revision'] != revision
                    or state['files_sha256'] != record['files_sha256'] or self._hashes() != state['files_sha256']):
                raise RuntimeError('Completed WAL and checkpoint disagree; WAL retained')
            self.wal.discard(record, self.paths.values())
            return
        prior = record['prior_state']
        if state.get('status') == 'ready' and state.get('last_aborted_operation_id') == record['operation_id']:
            if revision != record['base_revision'] or self._hashes() != record['base_hashes']:
                raise RuntimeError('The aborted WAL disagrees with the original checkpoint')
            self.wal.discard(record, self.paths.values())
            return
        if revision == record['base_revision'] and all(state.get(key) == value for key, value in prior.items()):
            if record['operation'] in FILE_OPERATIONS:
                self._mark_pending(record)
            else:
                if self._hashes() != record['base_hashes'] or state.get('status') != 'ready':
                    raise RuntimeError('Original checkpoint differs from the WAL; WAL retained')
                fenced = self.state.update_one({**CHECKPOINT, **prior},
                                               {'$set': {'last_aborted_operation_id': record['operation_id']}})
                if fenced.matched_count:
                    self.wal.discard(record, self.paths.values())
                    return
                if self._abort_if_uncommitted(record):
                    return
        elif record['operation'] not in FILE_OPERATIONS and self._abort_if_uncommitted(record):
            return
        self.assert_committed(record)
        with writing(self, record['operation'], record):
            if not self._publish(record):
                self._build_files(record)

    def maintain(self, name):
        with self.utils.cross_process_write_lock(timeout_seconds=180):
            self._identify()
            record = self.wal.load()
            if record is not None:
                self._recover(record)
            self.state.update_one(CHECKPOINT, {'$setOnInsert': {'status': 'unverified'}}, upsert=True)
            with writing(self, name) as scope:
                if name == 'rebuild-fields':
                    self.utils.regenerate_all_field_records_for_current_policy(self.utils.resolve_embed_model_path())
                else:
                    self._begin(scope, [])
                self._build_files(scope.record)
