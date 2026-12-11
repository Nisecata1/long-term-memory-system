"""Versioned HTTP interface for the independently running memory application."""

import hashlib
import inspect
import json
import logging
import os
from ipaddress import ip_address
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, create_model
from starlette.exceptions import HTTPException

from app_runtime import instance_id
from config_service import ConfigEditor
from config_settings import ConfigError

log = logging.getLogger(__name__)


class ApiProblem(Exception):
    """Structured HTTP API exception serialized as an error envelope."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: Any = None,
    ) -> None:
        self.status = status
        self.code = code
        self.message = message
        self.details = details


class LocalIdentity(BaseModel):
    subject: str = "local"


def current_identity() -> LocalIdentity:
    """Authentication dependency for the current local personal application."""
    return LocalIdentity()


class PatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    changes: dict[str, Any]
    expected_record_hash: str | None = None


class ConfigPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: str = Field(min_length=1)
    changes: dict[str, Any]
    move_existing_data: StrictBool = False


def local_config_access(request: Request) -> None:
    # Browsers supply Origin; checking Host also protects a loopback listener from DNS rebinding.
    hosts = {"localhost", "127.0.0.1", "::1"}
    origin = request.headers.get("origin")
    peer = request.client.host if request.client else ""
    try:
        remote_peer = not ip_address(peer).is_loopback
    except ValueError:
        # In-process ASGI transports have a symbolic peer, not a network socket.
        remote_peer = False
    try:
        local_origin = not origin or (
            urlsplit(origin).scheme in {"http", "https"} and urlsplit(origin).hostname in hosts
        )
    except ValueError:
        local_origin = False
    if remote_peer or request.url.hostname not in hosts or not local_origin:
        raise ApiProblem(403, "CONFIG_FORBIDDEN", "请从本机访问配置接口。")


def request_model(function: Any, exclude: tuple[str, ...] = ()) -> type[BaseModel]:
    """Use the business function's existing validation and field descriptions."""
    # Python 3.10 get_type_hints adds an outer Optional for None defaults and
    # moves Annotated field metadata inside that union. Preserve the declaration.
    hints = inspect.get_annotations(function, eval_str=True)
    fields: dict[str, Any] = {}
    for name, parameter in inspect.signature(function).parameters.items():
        if name in exclude:
            continue
        default = ... if parameter.default is inspect.Parameter.empty else parameter.default
        fields[name] = (hints[name], default)
    model_factory: Any = create_model
    model_cls: type[BaseModel] = model_factory(
        function.__name__ + "Request",
        __config__=ConfigDict(extra="forbid"),
        **fields,
    )
    return model_cls


def arguments(model: BaseModel) -> dict[str, Any]:
    """Extract declared Pydantic model fields while preserving nested typed inputs."""
    return {name: getattr(model, name) for name in type(model).model_fields}


def record_hash(record: dict[str, Any]) -> str:
    """Compute canonical SHA-256 content digest for optimistic concurrency checks."""
    encoded = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def create_app(
    service: Any,
    utils: Any,
    config: dict[str, Any],
    operation_lock: Any,
    coordinator: Any = None,
    shutdown: Any = None,
    directory_owner: Any = None,
) -> FastAPI:
    """Create and configure the versioned FastAPI HTTP backend."""
    app = FastAPI(title="长期记忆 HTTP API", version="1.0.0")
    app.state.service = service
    app.state.operation_lock = operation_lock
    app.state.coordinator = coordinator
    app.state.shutdown = shutdown
    editor = ConfigEditor(service, utils, config, operation_lock, coordinator, directory_owner)
    app.state.config_editor = editor

    @app.exception_handler(ConfigError)
    async def config_error_handler(request: Request, error: ConfigError) -> JSONResponse:
        return await problem_handler(
            request,
            ApiProblem(error.status, error.code, str(error), {"field": error.field} if error.field else None),
        )

    @app.exception_handler(ApiProblem)
    async def problem_handler(request: Request, error: ApiProblem) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=error.status,
            content={
                "error": {
                    "code": error.code,
                    "message": error.message,
                    "details": error.details,
                }
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, error: RequestValidationError) -> JSONResponse:
        del request
        details = [{"field": list(item["loc"]), "message": item["msg"]} for item in error.errors()]
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "请检查请求字段。",
                    "details": details,
                }
            },
        )

    @app.exception_handler(Exception)
    async def unavailable_handler(request: Request, error: Exception) -> JSONResponse:
        del request
        log.error("HTTP request failed", exc_info=(type(error), error, error.__traceback__))
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "code": "SERVICE_UNAVAILABLE",
                    "message": "后端暂时无法完成操作，请保留草稿并核实实际结果。",
                    "details": None,
                }
            },
        )

    @app.exception_handler(HTTPException)
    async def http_error_handler(request: Request, error: HTTPException) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=error.status_code,
            headers=error.headers,
            content={
                "error": {
                    "code": "HTTP_" + str(error.status_code),
                    "message": str(error.detail),
                    "details": None,
                }
            },
        )

    def invoke(name: str, **values: Any) -> Any:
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
            raise ApiProblem(
                503, "STORAGE_UNAVAILABLE", "操作未完成，请核实记录状态后再决定是否重试。"
            ) from error

    def health_payload() -> dict[str, Any]:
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
            "application": "memory-rag",
            "status": availability.get(integrity, "ready"),
            "api_version": "1",
            "pid": os.getpid(),
            "config_fingerprint": config.get("_fingerprint"),
            "config_instance": instance_id(config) if config.get("_path") else None,
            "server_name": config.get("server", {}).get("name", "long-term-memory-system"),
            "backend": utils.STORAGE_BACKEND,
            "database": config.get("storage", {}).get("mongodb", {}).get("database"),
            "managed_writes_only": config.get("security", {}).get("managed_writes_only", bool(coordinator)),
            "database_auth": bool(config.get("security", {}).get("mongodb_auth", False)),
            "index_integrity": integrity,
            "record_count": utils.count_public_store_entries(),
        }

    @app.get("/health", include_in_schema=False)
    def health() -> dict[str, Any]:
        return health_payload()

    @app.post("/shutdown", include_in_schema=False)
    def stop() -> dict[str, bool]:
        if app.state.shutdown is None:
            raise ApiProblem(503, "SHUTDOWN_UNAVAILABLE", "当前应用未配置停止入口。")
        app.state.shutdown()
        return {"stopping": True}

    # Every business route resolves its caller through this common dependency.
    router = APIRouter(prefix="/api/v1", dependencies=[Depends(current_identity)])

    @router.get("/config", operation_id="get_config", dependencies=[Depends(local_config_access)])
    def get_config() -> dict[str, Any]:
        return editor.read()

    @router.patch(
        "/config",
        operation_id="update_config",
        dependencies=[Depends(local_config_access)],
        responses={202: {"description": "目录切换已开始，可用 GET /api/v1/config 查看进度"}},
    )
    def update_config(
        body: ConfigPatchRequest,
        response: Response,
        idempotency_key: Annotated[str | None, Header(max_length=128)] = None,
    ) -> dict[str, Any]:
        move = body.move_existing_data if "move_existing_data" in body.model_fields_set else None
        try:
            result, response.status_code = editor.update(
                body.changes, body.expected_revision, move, idempotency_key
            )
            return result
        except TimeoutError as exc:
            raise ApiProblem(409, "CONFIG_BUSY", "配置正在由其他操作修改，请稍后重试。") from exc

    @router.get("/status", operation_id="application_status")
    def status() -> dict[str, Any]:
        integrity_error: str | None = None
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
            search_available=not integrity_error
            and integrity in ("ready", "unchecked")
            and rebuild.get("state") not in ("running", "failed"),
            waiting_for_index=pending_worker
            or integrity == "recovering"
            or rebuild.get("state") == "running",
        )
        if integrity_error:
            payload["message"] = integrity_error
        return payload

    @router.get("/memories", operation_id="list_memories")
    def list_memories(
        kind: Literal["conversation"] | None = None,
        keyword: str = "",
        page: Annotated[int, Query(ge=1)] = 1,
        page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    ) -> dict[str, Any]:
        try:
            with operation_lock:
                listed: dict[str, Any] = utils.get_memory_store().list_public_entries(
                    kind=kind,
                    keyword=keyword,
                    page=page,
                    page_size=page_size,
                )
                return listed
        except Exception as error:
            log.exception("Memory listing failed")
            raise ApiProblem(503, "STORAGE_UNAVAILABLE", "暂时无法读取记忆列表。") from error

    def get_record(
        record_id: str,
        full_dialogue: bool = False,
        message_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        values: dict[str, Any] = {
            "ids": [record_id],
            "full_dialogue": full_dialogue,
            "matched_message_ids": {record_id: message_ids} if message_ids else None,
        }
        try:
            result = invoke("get_details_by_ids", **values)
        except ApiProblem as error:
            if error.status != 400 or "raw_dialogue is not structured" not in error.message:
                raise
            result = invoke("get_details_by_ids", ids=[record_id], full_dialogue=True)
        if not result["records"]:
            raise ApiProblem(404, "RECORD_NOT_FOUND", "记忆不存在或已被删除。")
        record: dict[str, Any] = result["records"][0]
        return record

    @router.get("/memories/{record_id}", operation_id="get_memory")
    def get_memory(
        record_id: str,
        full_dialogue: bool = False,
        message_ids: Annotated[list[str] | None, Query()] = None,
    ) -> dict[str, Any]:
        with operation_lock:
            record = get_record(record_id, full_dialogue, message_ids)
            complete = (
                full_dialogue
                or record["memory_kind"] != "conversation"
                or isinstance(record.get("raw_dialogue"), str)
            )
            return {"record": record, "record_hash": record_hash(record) if complete else None}

    @router.patch("/memories/{record_id}", operation_id="update")
    def update_memory(record_id: str, body: PatchRequest) -> Any:
        with operation_lock:
            current = get_record(record_id, True)
            if body.expected_record_hash is not None and record_hash(current) != body.expected_record_hash:
                raise ApiProblem(409, "RECORD_CHANGED", "记录已被其他操作更新，请保留草稿并重新读取后合并。")
            return invoke("update", id=record_id, changes=body.changes)

    @router.delete("/memories/{record_id}", operation_id="delete_memory")
    def delete_memory(record_id: str) -> Any:
        return invoke("delete_by_ids", ids=[record_id])

    # Request models and their JSON schemas come from the existing operation signatures.
    SearchRequest = request_model(service.search)
    DetailsRequest = request_model(service.get_details_by_ids)
    ConversationRequest = request_model(service.save_conversation)
    DeleteRequest = request_model(service.delete_by_ids)

    @router.post("/search", operation_id="search")
    def search(body: SearchRequest) -> Any:  # type: ignore[valid-type]
        return invoke("search", **arguments(body))

    @router.post("/memories/details", operation_id="get_details_by_ids")
    def details(body: DetailsRequest) -> Any:  # type: ignore[valid-type]
        return invoke("get_details_by_ids", **arguments(body))

    @router.post("/conversations", operation_id="save_conversation")
    def save_conversation(body: ConversationRequest) -> Any:  # type: ignore[valid-type]
        return invoke("save_conversation", **arguments(body))

    @router.post("/memories/batch-delete", operation_id="delete_by_ids")
    def batch_delete(body: DeleteRequest) -> Any:  # type: ignore[valid-type]
        return invoke("delete_by_ids", **arguments(body))

    app.include_router(router)
    return app
