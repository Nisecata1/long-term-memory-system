"""Independent memory application; PowerShell and MCP share its lifecycle."""
from __future__ import annotations
import argparse
import json
import os
import sys
import urllib.request
from app_runtime import config_path, load_config, ensure_mongodb, endpoint, status, resolve, file_lock, ensure_no_maintenance


def serve(path):
    os.environ["MEMORY_RAG_CONFIG"]=str(path)
    config=load_config(path); options=config.get("application",{})
    from app_security import activate_managed_runtime
    activate_managed_runtime(config)
    runtime=resolve(options.get("runtime_dir",str(path.parent.parent/'runtime')))
    runtime.mkdir(parents=True,exist_ok=True)
    ensure_no_maintenance(runtime)
    existing=status(config)
    if existing:
        if existing.get('config_fingerprint')!=config['_fingerprint']:
            raise RuntimeError('This port is already serving a different memory application configuration')
        print(f"Memory application is already running (PID {existing['pid']})");return
    # Held for the lifetime of the process, including cold initialization.
    with file_lock(runtime/'.application-running.lock',timeout=1):
        print("长期记忆系统启动中 / Starting memory application",flush=True)
        ensure_mongodb(config)
        import memory_service
        import server_utils as utils
        utils.ensure_store_ready()
        if options.get("preload_model",True):
            utils.get_embedder(utils.resolve_embed_model_path(),utils.resolve_embed_device())
        import threading
        import uvicorn
        from api_http import create_app

        operation_lock = threading.RLock()
        coordinator = None
        if config.get('security', {}).get('managed_writes_only', False):
            from index_integrity import IndexCoordinator
            coordinator = IndexCoordinator(utils, operation_lock)
            coordinator.initialize()

        server_instance = None

        def shutdown():
            server_instance.should_exit = True

        app = create_app(memory_service, utils, config, operation_lock, coordinator, shutdown)
        print(f"记忆系统就绪: {endpoint(config)} | backend={utils.STORAGE_BACKEND}", flush=True)
        print("保持此 PowerShell 窗口运行。Ctrl+C 停止主程序。", flush=True)
        server_instance = uvicorn.Server(uvicorn.Config(
            app, host=options.get('host', '127.0.0.1'), port=int(options.get('port', 18761)),
            log_level='info', timeout_graceful_shutdown=180,
        ))
        try:
            server_instance.run()
        finally:
            worker=utils._BACKGROUND_REBUILD_THREAD
            if worker is not None and worker.is_alive():
                print('Waiting for the index update to finish before stopping.',flush=True)
                worker.join()


def main():
    parser=argparse.ArgumentParser(description='Independent local memory application')
    parser.add_argument('command',choices=['start','status','stop','migrate','repair-index','verify','refresh-timeline'])
    parser.add_argument('--config');parser.add_argument('--log-file')
    args,remaining=parser.parse_known_args(); path=config_path(args.config)
    if args.log_file:
        sys.stdout=sys.stderr=open(args.log_file,'a',encoding='utf8',buffering=1)
    if args.command=='start': return serve(path)
    config=load_config(path)
    if args.command in {'migrate','repair-index','verify','refresh-timeline'}:
        if status(config):raise RuntimeError('Stop the memory application before maintenance')
        from app_security import activate_managed_runtime
        activate_managed_runtime(config)
        os.environ['MEMORY_RAG_CONFIG']=str(path)
        runtime=resolve(config.get('application',{}).get('runtime_dir',str(path.parent.parent/'runtime')))
        with file_lock(runtime/'.application-running.lock',timeout=1):
            ensure_mongodb(config)
            if args.command=='migrate':
                import migration
                sys.argv=[str(path),'--config',str(path),*remaining]
                return migration.main()
            import server_utils as utils
            if args.command=='refresh-timeline':
                with utils.cross_process_write_lock(timeout_seconds=180):
                    utils.write_text_atomic(utils.TIMELINE_PATH,utils.build_timeline_markdown_from_batches(utils.iter_public_entries_for_timeline()))
                print(json.dumps({'status':'updated','timeline':str(utils.TIMELINE_PATH)},ensure_ascii=False))
                return
            from index_integrity import IndexCoordinator
            import threading
            coordinator=IndexCoordinator(utils,threading.RLock())
            if args.command=='repair-index':
                with utils.cross_process_write_lock(timeout_seconds=180):
                    utils.rebuild_vector_index(model_path=utils.resolve_embed_model_path())
                    coordinator.seal()
            else:coordinator.initialize()
            print(json.dumps({'status':'verified','records':utils.count_public_store_entries(),'index_integrity':'ready'}))
            return
    if remaining:parser.error('Unrecognized arguments: '+' '.join(remaining))
    if args.command=='status': print(json.dumps(status(config) or {"status":"stopped"},ensure_ascii=False)); return
    if not status(config): print('Already stopped'); return
    request=urllib.request.Request(endpoint(config)+'/shutdown',data=b'{}',method='POST',headers={'Content-Type':'application/json'})
    with urllib.request.urlopen(request,timeout=5) as r: print(r.read().decode())


if __name__=='__main__': main()
