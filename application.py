"""Independent memory application; PowerShell and MCP share its lifecycle."""
from __future__ import annotations
import argparse
import json
import os
import sys
import urllib.request
from app_runtime import (DataDirectoryOwner, config_path, load_config, ensure_mongodb, endpoint,
                         status, resolve, file_lock, ensure_no_maintenance, instance_id)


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
    with file_lock(runtime/'.application-running.lock',timeout=1), DataDirectoryOwner(
            resolve(config["paths"]["data_dir"])) as directory_owner:
        print("长期记忆系统启动中 / Starting memory application",flush=True)
        ensure_mongodb(config)
        import memory_service
        import server_utils as utils
        utils.ensure_store_ready()
        import threading
        import uvicorn
        from api_http import create_app

        operation_lock = threading.RLock()
        coordinator = None
        if utils.STORAGE_BACKEND == 'mongodb':
            from index_integrity import IndexCoordinator
            from config_service import complete_startup_change
            coordinator = IndexCoordinator(utils, operation_lock)
            if directory_owner.unavailable:
                coordinator.recovery_error = directory_owner.unavailable
            else:
                complete_startup_change(config, coordinator)
                coordinator.start()
        if options.get("preload_model",True) and not (coordinator and (coordinator.recovering or coordinator.recovery_error)):
            utils.get_embedder(utils.resolve_embed_model_path(),utils.resolve_embed_device())

        server_instance = None

        def shutdown():
            server_instance.should_exit = True

        app = create_app(memory_service, utils, config, operation_lock, coordinator, shutdown, directory_owner)
        message = "记忆系统就绪"
        if coordinator and coordinator.recovering:
            message = "后端正在恢复派生文件，可查询记录详情和恢复状态"
        elif coordinator and coordinator.recovery_error:
            message = f"后端以只读方式启动。{coordinator.recovery_error}"
        print(f"{message} | {endpoint(config)} | backend={utils.STORAGE_BACKEND}", flush=True)
        print("保持此 PowerShell 窗口运行。Ctrl+C 停止主程序。", flush=True)
        server_instance = uvicorn.Server(uvicorn.Config(
            app, host=options.get('host', '127.0.0.1'), port=int(options.get('port', 18761)),
            log_level='info', timeout_graceful_shutdown=180,
        ))
        try:
            server_instance.run()
        finally:
            change_worker = app.state.config_editor.worker
            if change_worker:
                change_worker.join()
            if coordinator:
                coordinator.close()
            worker=utils._BACKGROUND_REBUILD_THREAD
            if worker is not None and worker.is_alive():
                print('Waiting for the index update to finish before stopping.',flush=True)
                worker.join()


def main():
    parser=argparse.ArgumentParser(description='Independent local memory application')
    parser.add_argument('command',choices=['start','status','stop','migrate','repair-index','rebuild-fields','verify','refresh-timeline'])
    parser.add_argument('--config');parser.add_argument('--log-file')
    args,remaining=parser.parse_known_args(); path=config_path(args.config)
    if args.log_file:
        sys.stdout=sys.stderr=open(args.log_file,'a',encoding='utf8',buffering=1)
    if args.command=='start': return serve(path)
    config=load_config(path)
    if args.command in {'migrate','repair-index','rebuild-fields','verify','refresh-timeline'}:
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
            if args.command=='refresh-timeline' and utils.STORAGE_BACKEND != 'mongodb':
                with utils.cross_process_write_lock(timeout_seconds=180):
                    utils.write_text_atomic(utils.TIMELINE_PATH,utils.build_timeline_markdown_from_batches(utils.iter_public_entries_for_timeline()))
                print(json.dumps({'status':'updated','timeline':str(utils.TIMELINE_PATH)},ensure_ascii=False))
                return
            from index_integrity import IndexCoordinator
            import threading
            coordinator=IndexCoordinator(utils,threading.RLock())
            if args.command == 'verify':
                coordinator.verify()
            else:
                coordinator.maintain(args.command)
            if args.command == 'refresh-timeline':
                print(json.dumps({'status':'updated','timeline':str(utils.TIMELINE_PATH)},ensure_ascii=False))
                return
            print(json.dumps({'status':'verified','records':utils.count_public_store_entries(),'index_integrity':'ready'}))
            return
    if remaining:parser.error('Unrecognized arguments: '+' '.join(remaining))
    if args.command=='status': print(json.dumps(status(config) or {"status":"stopped"},ensure_ascii=False)); return
    active=status(config)
    if not active: print('Already stopped'); return
    if active.get('config_instance') and active['config_instance'] != instance_id(config):
        raise RuntimeError('Another application owns the configured port')
    request=urllib.request.Request(active.get('active_endpoint',endpoint(config))+'/shutdown',data=b'{}',method='POST',headers={'Content-Type':'application/json'})
    with urllib.request.urlopen(request,timeout=5) as r: print(r.read().decode())


if __name__=='__main__': main()
