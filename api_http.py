"""Versioned HTTP interface for the independently running memory application."""

import hashlib
import inspect
import json
import logging
import os
from typing import Any, Literal

from fastapi import Depends, FastAPI, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, create_model
from starlette.exceptions import HTTPException

log = logging.getLogger(__name__)


class ApiProblem(Exception):
    def __init__(self, status, code, message, details=None):
        self.status = status
        self.code = code
        self.message = message
        self.details = details


class LocalIdentity(BaseModel):
    subject: str = "local"


def current_identity():
    """Authentication dependency for the current local personal application."""
    return LocalIdentity()


class PatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    changes: dict[str, Any]
    expected_record_hash: str | None = None


def request_model(function, exclude=()):
    """Use the business function's existing validation and field descriptions."""
    # Python 3.10 get_type_hints adds an outer Optional for None defaults and
    # moves Annotated field metadata inside that union. Preserve the declaration.
    hints = inspect.get_annotations(function, eval_str=True)
    fields = {}
    for name, parameter in inspect.signature(function).parameters.items():
        if name in exclude:
            continue
        default = ... if parameter.default is inspect.Parameter.empty else parameter.default
        fields[name] = (hints[name], default)
    return create_model(function.__name__ + "Request", __config__=ConfigDict(extra="forbid"), **fields)


def arguments(model):
    # Nested business input models (notably ChatRawDialogueInput) stay typed.
    return {name: getattr(model, name) for name in type(model).model_fields}


def record_hash(record):
    encoded = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def create_app(service, utils, config, operation_lock, coordinator=None, shutdown=None):
    app = FastAPI(title="长期记忆 HTTP API", version="1.0.0")
    app.state.service = service
    app.state.operation_lock = operation_lock
    app.state.coordinator = coordinator
    app.state.shutdown = shutdown

    @app.exception_handler(ApiProblem)
    async def problem_handler(request, error):
        return JSONResponse(status_code=error.status, content={"error": {
            "code": error.code, "message": error.message, "details": error.details,
        }})

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request, error):
        details = [{"field": list(item["loc"]), "message": item["msg"]} for item in error.errors()]
        return JSONResponse(status_code=422, content={"error": {
            "code": "VALIDATION_ERROR", "message": "请检查请求字段。", "details": details,
        }})

    @app.exception_handler(Exception)
    async def unavailable_handler(request, error):
        log.error("HTTP request failed", exc_info=(type(error), error, error.__traceback__))
        return JSONResponse(status_code=503, content={"error": {
            "code": "SERVICE_UNAVAILABLE", "message": "后端暂时无法完成操作，请保留草稿并核实实际结果。", "details": None,
        }})

    @app.exception_handler(HTTPException)
    async def http_error_handler(request, error):
        return JSONResponse(status_code=error.status_code, headers=error.headers, content={"error": {
            "code": "HTTP_" + str(error.status_code), "message": str(error.detail), "details": None,
        }})

    def invoke(name, **values):
        function = getattr(service, name)
        try:
            with operation_lock:
                if coordinator:
                    return coordinator.execute(name, function, **values)
                return function(**values)
        except ApiProblem:
            raise
        except (ValueError, TypeError) as error:
            raise ApiProblem(400, "INVALID_OPERATION", str(error)) from error
        except PermissionError as error:
            raise ApiProblem(403, "OPERATION_FORBIDDEN", str(error)) from error
        except RuntimeError as error:
            raise ApiProblem(503, "SERVICE_NOT_READY", str(error)) from error
        except Exception as error:
            log.exception("Memory operation failed: %s", name)
            raise ApiProblem(503, "STORAGE_UNAVAILABLE", "操作未完成，请核实记录状态后再决定是否重试。") from error

    def health_payload():
        integrity = "unchecked"
        if coordinator:
            state = coordinator.state.find_one({"_id": "index_integrity"}) or {}
            integrity = state.get("status", "unverified")
            if coordinator.recovering:
                integrity = "recovering"
            elif coordinator.recovery_error:
                integrity = "failed"
            elif integrity == "ready" and coordinator.wal.pending():
                integrity = "pending"
        availability = {"recovering": "recovering", "failed": "degraded", "unverified": "degraded"}
        return {
            "application": "memory-rag", "status": availability.get(integrity, "ready"), "api_version": "1",
            "pid": os.getpid(), "config_fingerprint": config.get("_fingerprint"),
            "backend": utils.STORAGE_BACKEND,
            "database": config.get("storage", {}).get("mongodb", {}).get("database"),
            "managed_writes_only": config.get("security", {}).get("managed_writes_only", bool(coordinator)),
            "database_auth": bool(config.get("security", {}).get("mongodb_auth", False)),
            "index_integrity": integrity,
            "record_count": utils.count_public_store_entries(),
        }

    @app.get("/health", include_in_schema=False)
    def health():
        return health_payload()

    @app.post("/shutdown", include_in_schema=False)
    def stop():
        if app.state.shutdown is None:
            raise ApiProblem(503, "SHUTDOWN_UNAVAILABLE", "当前应用未配置停止入口。")
        app.state.shutdown()
        return {"stopping": True}

    # Every business route resolves its caller through this common dependency.
    from fastapi import APIRouter
    router = APIRouter(prefix="/api/v1", dependencies=[Depends(current_identity)])

    @router.get("/status", operation_id="application_status")
    def status():
        integrity_error = None
        if coordinator:
            with operation_lock:
                try:
                    coordinator.check()
                except RuntimeError as error:
                    integrity_error = str(error)
        payload = health_payload()
        rebuild = utils.load_rebuild_state()
        integrity = payload["index_integrity"]
        worker = utils._BACKGROUND_REBUILD_THREAD
        pending_worker = worker is not None and worker.is_alive()
        payload.update(
            rebuild_state=rebuild.get("state", "idle"),
            search_available=not integrity_error and integrity in ("ready", "unchecked") and rebuild.get("state") not in ("running", "failed"),
            waiting_for_index=pending_worker or integrity == "recovering" or rebuild.get("state") == "running",
        )
        if integrity_error:
            payload["message"] = integrity_error
        return payload

    @router.get("/memories", operation_id="list_memories")
    def list_memories(
        kind: Literal["fact", "chat_event", "project_registry", "project_record"] | None = None,
        project_id: str | None = None, keyword: str = "",
        page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
    ):
        try:
            with operation_lock:
                return utils.get_memory_store().list_public_entries(
                    kind=kind, project_id=project_id, keyword=keyword, page=page, page_size=page_size,
                )
        except Exception as error:
            log.exception("Memory listing failed")
            raise ApiProblem(503, "STORAGE_UNAVAILABLE", "暂时无法读取记忆列表。") from error

    def get_record(record_id, full_dialogue=False, message_ids=None):
        values = dict(ids=[record_id], full_dialogue=full_dialogue,
                      matched_message_ids={record_id: message_ids} if message_ids else None)
        try:
            result = invoke("get_details_by_ids", **values)
        except ApiProblem as error:
            if error.status != 400 or "raw_dialogue is not structured" not in error.message:
                raise
            result = invoke("get_details_by_ids", ids=[record_id], full_dialogue=True)
        if not result["records"]:
            raise ApiProblem(404, "RECORD_NOT_FOUND", "记忆不存在或已被删除。")
        return result["records"][0]

    @router.get("/memories/{record_id}", operation_id="get_memory")
    def get_memory(record_id: str, full_dialogue: bool = False, message_ids: list[str] | None = Query(None)):
        with operation_lock:
            record = get_record(record_id, full_dialogue, message_ids)
            complete = full_dialogue or record["memory_kind"] != "chat_event" or isinstance(record.get("raw_dialogue"), str)
            return {"record": record, "record_hash": record_hash(record) if complete else None}

    @router.patch("/memories/{record_id}", operation_id="update")
    def update_memory(record_id: str, body: PatchRequest):
        with operation_lock:
            current = get_record(record_id, True)
            if body.expected_record_hash is not None and record_hash(current) != body.expected_record_hash:
                raise ApiProblem(409, "RECORD_CHANGED", "记录已被其他操作更新，请保留草稿并重新读取后合并。")
            return invoke("update", id=record_id, changes=body.changes)

    @router.delete("/memories/{record_id}", operation_id="delete_memory")
    def delete_memory(record_id: str):
        return invoke("delete_by_ids", ids=[record_id])

    # Request models and their JSON schemas come from the existing operation signatures.
    SearchRequest = request_model(service.search)
    DetailsRequest = request_model(service.get_details_by_ids)
    FactRequest = request_model(service.save_fact)
    ChatRequest = request_model(service.save_chatEvent)
    ProjectRequest = request_model(service.create_project)
    ProjectRecordRequest = request_model(service.save_project, exclude=("project_id",))
    DeleteRequest = request_model(service.delete_by_ids)

    @router.post("/search", operation_id="search")
    def search(body: SearchRequest):
        return invoke("search", **arguments(body))

    @router.post("/memories/details", operation_id="get_details_by_ids")
    def details(body: DetailsRequest):
        return invoke("get_details_by_ids", **arguments(body))

    @router.post("/facts", operation_id="save_fact")
    def save_fact(body: FactRequest):
        return invoke("save_fact", **arguments(body))

    @router.post("/chat-events", operation_id="save_chatEvent")
    def save_chat(body: ChatRequest):
        return invoke("save_chatEvent", **arguments(body))

    @router.post("/projects", operation_id="create_project")
    def create_project(body: ProjectRequest):
        return invoke("create_project", **arguments(body))

    @router.post("/projects/{project_id}/records", operation_id="save_project")
    def save_project(project_id: str, body: ProjectRecordRequest):
        return invoke("save_project", project_id=project_id, **arguments(body))

    @router.post("/memories/batch-delete", operation_id="delete_by_ids")
    def batch_delete(body: DeleteRequest):
        return invoke("delete_by_ids", **arguments(body))

    app.include_router(router)
    return app
