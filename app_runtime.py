"""Local application lifecycle, independent of MCP and business rules."""
from __future__ import annotations
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import urllib.request
from urllib.parse import urlsplit
import yaml

ROOT = Path(__file__).resolve().parent


def config_path(value=None):
    return Path(value or os.environ.get("MEMORY_RAG_CONFIG") or ROOT / "config/settings.yaml").resolve()


def load_config(value=None):
    path = config_path(value)
    raw = path.read_bytes()
    data = yaml.safe_load(raw)
    data["_path"] = str(path)
    data["_fingerprint"] = hashlib.sha256(raw).hexdigest()
    return data


def resolve(value):
    p = Path(os.path.expandvars(str(value))).expanduser()
    return (ROOT / p).resolve() if not p.is_absolute() else p.resolve()


@contextmanager
def file_lock(path, timeout=180):
    path=Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as f:
        if f.tell()==0: f.write(b"0"); f.flush()
        deadline=time.monotonic()+timeout
        while True:
            try:
                f.seek(0)
                if os.name=="nt":
                    import msvcrt
                    msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic()>deadline: raise TimeoutError(f"Startup lock timed out: {path}")
                time.sleep(.1)
        try: yield
        finally:
            f.seek(0)
            if os.name=="nt":
                import msvcrt
                msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)
            else:
                import fcntl
                fcntl.flock(f.fileno(),fcntl.LOCK_UN)


def ensure_mongodb(config):
    storage=config.get("storage",{})
    if storage.get("backend","sqlite")!="mongodb": return
    from app_security import auth_enabled
    if auth_enabled(config):
        from mongo_runtime import ensure_authenticated_mongodb
        return ensure_authenticated_mongodb(config)
    from pymongo import MongoClient
    mongo=storage["mongodb"]; runtime=mongo.get("local",{})
    uri=mongo["uri"]
    if not runtime.get("auto_start",True):
        with MongoClient(uri,serverSelectionTimeoutMS=10000) as c: c.admin.command("ping")
        return
    host=urlsplit(uri).hostname; port=urlsplit(uri).port or 27017
    if host not in {"127.0.0.1","localhost"}:
        raise ValueError("Local auto-start requires a local MongoDB URI; disable it for an existing remote service.")
    db_path=resolve(runtime["db_path"]); db_path.mkdir(parents=True,exist_ok=True)
    log_path=resolve(runtime.get("log_path",str(db_path.parent/'mongod.log')))
    log_path.parent.mkdir(parents=True,exist_ok=True)
    direct=f"mongodb://127.0.0.1:{port}/?directConnection=true"
    replica=runtime.get("replica_set","memory-rag-local")
    with file_lock(db_path.parent/".mongod-start.lock"):
        with MongoClient(direct,serverSelectionTimeoutMS=1200) as c:
            try:
                c.admin.command("ping"); running=True
            except Exception: running=False
            if running:
                options=c.admin.command("getCmdLineOpts")["parsed"]
                actual=resolve(options.get("storage",{}).get("dbPath",""))
                if actual!=db_path:
                    raise RuntimeError(f"MongoDB port {port} belongs to a different data directory: {actual}")
            else:
                executable=runtime.get("executable") or shutil.which("mongod")
                if not executable or not Path(executable).is_file():
                    raise FileNotFoundError("Set storage.mongodb.local.executable to the installed mongod program.")
                flags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0
                subprocess.Popen([str(executable),"--bind_ip","127.0.0.1","--port",str(port),
                    "--dbpath",str(db_path),"--replSet",replica,"--logpath",str(log_path),"--logappend"],
                    stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                    creationflags=flags,close_fds=True)
                deadline=time.monotonic()+45
                while True:
                    try: c.admin.command("ping"); break
                    except Exception:
                        if time.monotonic()>deadline: raise RuntimeError(f"MongoDB did not start; inspect {log_path}")
                        time.sleep(.2)
            hello=c.admin.command("hello")
            if not hello.get("setName"):
                c.admin.command("replSetInitiate",{"_id":replica,"members":[{"_id":0,"host":f"127.0.0.1:{port}"}]})
            elif hello["setName"]!=replica:
                raise RuntimeError("MongoDB replica-set configuration does not match this application.")
            deadline=time.monotonic()+45
            while not c.admin.command("hello").get("isWritablePrimary"):
                if time.monotonic()>deadline: raise TimeoutError("MongoDB primary election timed out")
                time.sleep(.2)


def endpoint(config):
    app=config.get("application",{})
    host=app.get("host","127.0.0.1")
    if host in {"0.0.0.0", "::"}:
        host = "127.0.0.1"
    return f"http://{host}:{int(app.get('port',18761))}"


def instance_id(config):
    return hashlib.sha256(os.path.normcase(str(config_path(config["_path"]))).encode()).hexdigest()


def address_record(config):
    path = Path(config["_path"])
    return path.with_name(path.name + ".listen.json")


def status(config):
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
            with urllib.request.urlopen(address+"/health",timeout=1) as response:
                health = json.load(response)
            if address != endpoint(config) and health.get("config_instance") != instance_id(config):
                continue
            return {**health, "active_endpoint": address}
        except (OSError, ValueError):
            continue
    return None


def application_is_starting(runtime):
    try:
        with file_lock(Path(runtime)/'.application-running.lock',timeout=.05):return False
    except TimeoutError:return True


def ensure_no_maintenance(runtime):
    marker=Path(runtime)/'.maintenance.json'
    if marker.exists():
        info=json.loads(marker.read_text(encoding='utf8'))
        raise RuntimeError('Memory application maintenance is in progress. Resume record: '+str(info.get('resume_file',marker)))


class DataDirectoryOwner:
    """Hold the same data-directory lease across requests and hand it off after a verified switch."""
    def __init__(self, root):
        self.root = root
        self.lease = file_lock(root / ".memory-rag-owner.lock", timeout=1)
        self.unavailable = None

    def __enter__(self):
        try:
            self.lease.__enter__()
        except TimeoutError:
            raise  # A different live application owns these files.
        except OSError as exc:
            self.lease = None
            self.unavailable = str(exc)
        return self

    def __exit__(self, *exc):
        if self.lease:
            return self.lease.__exit__(*exc)

    @contextmanager
    def switch(self, target):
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
            if self.lease:
                self.lease.__exit__(None, None, None)
            self.root, self.lease = target, lease
            self.unavailable = None


def spawn_independent(config, runtime):
    """The short-lived launcher breaks MCP clients' recursive process-tree cleanup."""
    env={**os.environ,"MEMORY_RAG_CONFIG":config['_path'],"PYTHONIOENCODING":"utf-8"}
    visible=config.get('application',{}).get('visible_console',True) and os.name=='nt'
    local_python = ROOT / '.venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    python = os.environ.get('MEMORY_BACKEND_PYTHON') or (str(local_python) if local_python.exists() else sys.executable)
    if visible:
        shell=shutil.which('pwsh') or shutil.which('powershell')
        command=[shell,'-NoProfile','-File',str(ROOT/'run.ps1'),'start','-Config',config['_path'],'-Python',python]
    else:
        command=[python,'-u',str(ROOT/'application.py'),'start','--config',config['_path']]
    if os.name == 'nt':
        from windows_launch import spawn_from_desktop
        if not visible:
            command += ['--log-file', str(Path(runtime) / 'application.log')]
        pid = spawn_from_desktop(command, ROOT, visible)
    else:
        with (Path(runtime) / 'application.log').open('ab') as log:
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                     env=env, cwd=ROOT, close_fds=True, start_new_session=True)
            pid = child.pid
    (Path(runtime) / 'application-process.json').write_text(
        json.dumps({'pid': pid, 'config_fingerprint': config['_fingerprint']}), encoding='utf8')



def ensure_application(value=None):
    config=load_config(value); app=config.get("application",{})
    runtime=resolve(app.get("runtime_dir",str(Path(config["_path"]).parent.parent/'runtime')))
    runtime.mkdir(parents=True,exist_ok=True)
    ensure_no_maintenance(runtime)
    with file_lock(runtime/".application-start.lock"):
        current=status(config)
        if current:
            if current.get("config_fingerprint")!=config["_fingerprint"]:
                raise RuntimeError("The application port is using another configuration; stop it or choose a different port.")
            return current.get("active_endpoint", endpoint(config))
        already_starting=application_is_starting(runtime)
        if not already_starting:
            flags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0
            launch=subprocess.run([sys.executable,str(ROOT/'app_runtime.py'),'--spawn',config['_path'],str(runtime)],
                stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=flags,timeout=40)
            if launch.returncode:
                raise RuntimeError('Application launcher failed: '+launch.stderr.decode('utf8',errors='replace'))
        started=time.monotonic()
        deadline=started+float(app.get("startup_timeout_seconds",180))
        while time.monotonic()<deadline:
            current=status(config)
            if current:
                if current.get("config_fingerprint")!=config["_fingerprint"]: raise RuntimeError("Application startup identity mismatch")
                return current.get("active_endpoint", endpoint(config))
            if time.monotonic()-started>5 and not application_is_starting(runtime):
                raise RuntimeError(f"Memory application stopped during startup. Inspect {runtime/'application.log'}")
            time.sleep(.25)
        raise TimeoutError(f"Memory application startup timed out. Inspect {runtime/'application.log'}")


if __name__=='__main__' and len(sys.argv)==4 and sys.argv[1]=='--spawn':
    spawn_independent(load_config(sys.argv[2]),sys.argv[3])
