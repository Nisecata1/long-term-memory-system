"""Snapshot, migrate and verify the current SQLite library without rewriting vectors.

Private snapshots/checkpoints are under this version's ignored runs/YYYY-MM-DD/.
Resume always uses its frozen source snapshot, including after a change of date.
"""
from __future__ import annotations
import argparse
from datetime import datetime, timezone, timedelta
import hashlib
import json
import os
from pathlib import Path
from contextlib import nullcontext
import shutil
import sqlite3
import sys

IMPLEMENTATION=Path(__file__).resolve().parent
VERSION=IMPLEMENTATION.parent if IMPLEMENTATION.name=='implementation' else IMPLEMENTATION/'benchmark/versions/mongodb_messages_v1'
sys.path.insert(0,str(IMPLEMENTATION))
from app_runtime import file_lock, load_config, ensure_mongodb, resolve

TABLES=['memory_registry','project_records','project_registry','chat_events','facts','field_records']
VECTOR_FILES=['memory_embeddings.npy','memory.faiss','meta_NpyRow-to-id.json']


def write_json(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_suffix('.tmp');temp.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n',encoding='utf8');temp.replace(path)


def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
    return h.hexdigest()


def logical(entry):
    result=dict(entry)
    if 'source_field_value_json' in result:
        result['source_field_value_json']=json.loads(result['source_field_value_json'])
    return result


def digest(entry):
    return hashlib.sha256(json.dumps(logical(entry),ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def snapshot(source,folder,*,already_locked=False):
    source=Path(source).resolve();folder=Path(folder);folder.mkdir(parents=True,exist_ok=True)
    target=folder/'memory.db'
    with nullcontext() if already_locked else file_lock(source.parent/'.memory-rag-write.lock'):
        with sqlite3.connect(source.as_uri()+'?mode=ro',uri=True) as db:
            with sqlite3.connect(target) as dest:db.backup(dest)
        files={}
        for name in VECTOR_FILES:
            path=source.parent/name
            if path.exists():
                shutil.copy2(path,folder/name);files[name]=sha(folder/name)
        files['memory.db']=sha(target)
    write_json(folder/'snapshot.json',{'source':str(source),'files_sha256':files})
    return target


def source_entries(connection,codec,after=''):
    connection.row_factory=sqlite3.Row
    cursor=connection.execute('SELECT * FROM all_memory_view WHERE id > ? ORDER BY id',(after,))
    for row in cursor:yield codec.build_entry_from_sqlite_row(row)


def migrate(source,config_path,run_dir=None,resume=None,*,source_locked=False):
    config=load_config(config_path)
    if config['storage']['backend']!='mongodb':raise ValueError('Migration config must select MongoDB')
    ensure_mongodb(config)
    os.environ['MEMORY_RAG_CONFIG']=config['_path']
    import server_utils as utils
    from mongo_store import MongoMemoryStore
    policy=utils.get_memory_store().policy
    from app_security import mongo_client_options
    store=MongoMemoryStore(config['storage']['mongodb']['uri'],config['storage']['mongodb']['database'],policy,allow_incomplete_migration=True,client_options=mongo_client_options(config))
    store.ensure_store_ready()
    if resume:
        run_dir=Path(resume).resolve();state=json.loads((run_dir/'state.json').read_text(encoding='utf8'))
        if state['database']!=store.db.name:raise ValueError('Resume database differs from saved migration')
        if state.get('target_uri_sha256') != hashlib.sha256(config['storage']['mongodb']['uri'].encode()).hexdigest():
            raise ValueError('Resume connection differs from saved migration')
        owner=store.db['_schema'].find_one({'_id':'migration'})
        if owner and Path(owner['run_dir']).resolve()!=run_dir:
            raise ValueError('Another migration owns this target database')
        saved=json.loads((run_dir/'source/snapshot.json').read_text(encoding='utf8'))
        for name,expected in saved['files_sha256'].items():
            if sha(run_dir/'source'/name)!=expected:raise RuntimeError('Migration source snapshot has changed')
    else:
        stamp=datetime.now(timezone(timedelta(hours=8)));run_dir=Path(run_dir) if run_dir else resolve(config.get('migration',{}).get('artifacts_dir',VERSION/'runs'))/stamp.strftime('%Y-%m-%d')/stamp.strftime('%H%M%S-%f')
        run_dir=run_dir.resolve()
        run_dir.mkdir(parents=True,exist_ok=False)
        if any(store.db[name].count_documents({}) for name in TABLES+['chat_messages']):
            raise ValueError('A new migration requires an empty target database; use --resume for an interrupted run')
        snapshot(source,run_dir/'source',already_locked=source_locked)
        state={'status':'running','database':store.db.name,'target_uri_sha256':hashlib.sha256(config['storage']['mongodb']['uri'].encode()).hexdigest(),
               'last_id':'','migrated_records':0,'run_dir':str(run_dir.resolve())}
        write_json(run_dir/'state.json',state)
    source_db=run_dir/'source/memory.db'
    store.db['_schema'].replace_one({'_id':'migration'},{'_id':'migration','status':'running','run_dir':str(run_dir)},upsert=True)
    try:
        with sqlite3.connect(source_db.as_uri()+'?mode=ro',uri=True) as db:
            if db.execute('PRAGMA user_version').fetchone()[0]!=4:raise ValueError('Source SQLite schema must be v4')
            batch=[]
            def flush():
                if not batch:return
                store.upsert_store_entries(batch)
                state.update(last_id=batch[-1]['id'],migrated_records=state['migrated_records']+len(batch))
                write_json(run_dir/'state.json',state)
                print(f"Migrated {state['migrated_records']} logical entries",flush=True)
                batch.clear()
            for entry in source_entries(db,store,state['last_id']):
                batch.append(entry)
                if len(batch)>=100:flush()
            flush()
            counts={table:db.execute('SELECT count(*) FROM '+table).fetchone()[0] for table in TABLES}
            target_counts={table:store.db[table].count_documents({}) for table in TABLES}
            if counts!=target_counts:raise RuntimeError(f'Table count mismatch: {counts} != {target_counts}')
            state['status']='verifying';write_json(run_dir/'state.json',state)
            batch=[];verified=0;retrieval_hash=hashlib.sha256()
            def verify_batch():
                nonlocal verified
                if not batch:return
                targets={e['id']:e for e in store.fetch_store_entries_by_ids([e['id'] for e in batch])}
                for entry in batch:
                    actual=targets.get(entry['id'])
                    if actual is None or digest(entry)!=digest(actual):raise RuntimeError(f"Content mismatch: {entry['id']}")
                    if utils.build_retrieval_text(entry)!=utils.build_retrieval_text(actual):raise RuntimeError(f"Retrieval text mismatch: {entry['id']}")
                    retrieval_hash.update(json.dumps([entry['id'],utils.build_retrieval_text(entry)],ensure_ascii=False).encode())
                    verified+=1
                batch.clear()
            for entry in source_entries(db,store):
                batch.append(entry)
                if len(batch)>=200:verify_batch()
            verify_batch()
            message_count=0
            for raw, in db.execute('SELECT raw_dialogue FROM chat_events'):
                parsed=json.loads(raw)
                if isinstance(parsed,dict):message_count+=len(parsed.get('messages',[]))
            if store.db.chat_messages.count_documents({})!=message_count:raise RuntimeError('Message count mismatch')
            orphan_messages=list(store.db.chat_messages.aggregate([{'$lookup':{'from':'chat_events','localField':'chat_event_id','foreignField':'_id','as':'parent'}},{'$match':{'parent':{'$size':0}}},{'$limit':1}]))
            if orphan_messages:raise RuntimeError('Orphan chat message detected')
            source_index_ids=[e['id'] for e in sorted(source_entries(db,store),key=lambda e:(e['updated_at'],e['created_at'],e['id']),reverse=True) if utils.build_retrieval_text(e)]
            if source_index_ids!=store.fetch_ordered_store_entry_ids():raise RuntimeError('Indexable ID order mismatch')
            meta_path=run_dir/'source/meta_NpyRow-to-id.json'
            vector_status='no_existing_vectors'
            if meta_path.exists():
                meta=json.loads(meta_path.read_text(encoding='utf8'))
                if meta['row_to_id']!=source_index_ids:raise RuntimeError('Existing FAISS mapping does not match the source data; migration cannot silently reuse it')
                if meta['embedding_model_fingerprint']!=utils.build_embedding_model_fingerprint(utils.resolve_embed_model_path()):raise RuntimeError('Embedding model fingerprint mismatch')
                if meta['retrieval_field_signature']!=utils.RETRIEVAL_FIELD_SIGNATURE or meta['field_record_derivation_signature']!=utils.FIELD_RECORD_DERIVATION_SIGNATURE:raise RuntimeError('Vector derivation signature mismatch')
                vector_status='verified_unchanged'
        converted=run_dir/'converted';converted.mkdir(exist_ok=True)
        for collection in TABLES+['chat_messages']:
            with (converted/(collection+'.jsonl')).open('w',encoding='utf8') as out:
                for document in store.db[collection].find({}).sort('_id',1):out.write(json.dumps(document,ensure_ascii=False)+'\n')
        report={'status':'complete','database':store.db.name,'counts':counts,'message_count':message_count,
            'verified_logical_entries':verified,'retrieval_text_sha256':retrieval_hash.hexdigest(),
            'vectors':vector_status,'vector_computations':0,'source_snapshot':json.loads((run_dir/'source/snapshot.json').read_text(encoding='utf8')),
            'note':'Historical records sharing a source session remain distinct; no automatic merge.'}
        write_json(run_dir/'verification.json',report)
        store.db['_schema'].update_one({'_id':'migration'},{'$set':{'status':'complete','verified_entries':verified}})
        state['status']='complete';state.pop('error',None);write_json(run_dir/'state.json',state)
        print(json.dumps({'run_dir':str(run_dir),'report':report},ensure_ascii=False),flush=True)
        return run_dir
    except BaseException as exc:
        state['status']='failed';state['error']=f'{type(exc).__name__}: {exc}';write_json(run_dir/'state.json',state)
        raise


def export_sqlite(config_path,destination):
    config=load_config(config_path);os.environ['MEMORY_RAG_CONFIG']=config['_path'];ensure_mongodb(config)
    import server_utils as utils
    from memory_store import SQLiteMemoryStore
    source=utils.get_memory_store();destination=Path(destination).resolve()
    if destination.exists():raise FileExistsError('Rollback export must create a fresh SQLite file')
    with utils.cross_process_write_lock(timeout_seconds=180):
        from write_ahead_log import WriteAheadLog
        checkpoint = source.db['_schema'].find_one({'_id': 'index_integrity'})
        if WriteAheadLog(utils.WAL_DIR).pending() or (checkpoint and checkpoint.get('status') != 'ready'):
            raise RuntimeError('Finish WAL recovery or repair the index before exporting its files')
        if checkpoint and checkpoint.get('wal_format') == 1:
            import threading
            from index_integrity import IndexCoordinator
            IndexCoordinator(utils, threading.RLock()).check(force=True)
        target=SQLiteMemoryStore(destination,source.policy)
        exported={}
        for batch in source.iter_store_entries_in_batches():
            target.upsert_store_entries(batch)
            exported.update((entry['id'],digest(entry)) for entry in batch)
        with sqlite3.connect(destination) as db:
            restored={entry['id']:digest(entry) for entry in source_entries(db,target)}
        if restored!=exported:raise RuntimeError('Rollback export verification failed')
        files={'memory.db':sha(destination)}
        for name,path in zip(VECTOR_FILES,[utils.EMBEDDINGS_PATH,utils.INDEX_PATH,utils.META_PATH]):
            if path.exists():
                output=destination.parent/name
                if output.resolve()==path.resolve():raise ValueError('Export into a separate rollback directory')
                shutil.copy2(path,output);files[name]=sha(output)
        write_json(destination.parent/'sqlite_export.json',{'status':'complete','database':source.db.name,
                   'verified_entries':len(exported),'files_sha256':files,'vector_computations':0})
    print('Verified MongoDB -> SQLite export:',destination)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--config',required=True);parser.add_argument('--source');parser.add_argument('--run-dir');parser.add_argument('--resume');parser.add_argument('--export-sqlite')
    parser.add_argument('--list-pending',action='store_true');parser.add_argument('--resume-pending',action='store_true')
    args=parser.parse_args()
    if args.list_pending or args.resume_pending:
        database=load_config(args.config)['storage']['mongodb']['database']
        pending=[]
        for path in sorted(resolve(load_config(args.config).get('migration',{}).get('artifacts_dir',VERSION/'runs')).glob('*/*/state.json')):
            item=json.loads(path.read_text(encoding='utf8'))
            if item.get('status')!='complete' and item.get('database')==database:
                pending.append((path.parent,item))
        if args.list_pending:
            print(json.dumps([{'run_dir':str(p),'state':s} for p,s in pending],ensure_ascii=False,indent=2));return
        if not pending:print('No unfinished migration for this configured database.');return
        # One target database has one migration lineage; an ambiguous manual history is not guessed.
        if len(pending)>1:raise ValueError('Multiple unfinished migration histories target this database; choose --resume with the explicit run directory')
        return migrate(None,args.config,resume=pending[0][0])
    if args.export_sqlite:return export_sqlite(args.config,args.export_sqlite)
    if not args.source and not args.resume:parser.error('--source or --resume is required')
    migrate(args.source,args.config,args.run_dir,args.resume)


if __name__=='__main__':main()
