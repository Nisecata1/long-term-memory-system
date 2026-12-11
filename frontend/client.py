"""HTTP-only client shared by the webpage and the MCP adapter."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

DEFAULT_API_URL = "http://127.0.0.1:18761"


class ApiError(Exception):
    """Typed HTTP or transport failure raised by :class:`MemoryClient`."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "CONNECTION_ERROR",
        status: int | None = None,
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.details = details


def api_url(value: str | None = None) -> str:
    """Validate and normalize the backend HTTP base URL."""
    value = (value or os.environ.get("MEMORY_API_URL") or DEFAULT_API_URL).strip().rstrip("/")
    parsed = urlsplit(value)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("后端地址应为 HTTP 或 HTTPS 地址，可包含部署路径前缀。")
    return value + "/"


class MemoryClient:
    """Async HTTP client wrapping all backend REST and RPC endpoints."""

    def __init__(self, url: str | None = None) -> None:
        self.url = api_url(url)
        self.http = httpx.AsyncClient(
            base_url=self.url, trust_env=False, follow_redirects=False, timeout=httpx.Timeout(1800, connect=3)
        )

    async def __aenter__(self) -> MemoryClient:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    async def close(self) -> None:
        """Close the underlying asynchronous HTTP transport."""
        await self.http.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: Any = None,
    ) -> dict[str, Any]:
        """Issue an HTTP JSON request and map protocol errors into :class:`ApiError`."""
        try:
            response = await self.http.request(method, path.lstrip("/"), json=body, params=params)
        except httpx.HTTPError as error:
            raise ApiError("无法取得后端响应。写入操作请先核实记录，保留草稿后再重试。") from error
        try:
            value = response.json()
        except ValueError as error:
            raise ApiError(
                "后端返回了无法识别的响应，请检查地址和程序版本。", status=response.status_code
            ) from error
        if not isinstance(value, dict):
            raise ApiError("后端响应格式不匹配，请检查服务地址和接口版本。", status=response.status_code)
        if response.is_error:
            failure = value.get("error", {})
            raise ApiError(
                failure.get("message", "后端操作失败。"),
                status=response.status_code,
                code=failure.get("code", "HTTP_ERROR"),
                details=failure.get("details"),
            )
        if response.is_redirect:
            raise ApiError("后端地址发生重定向，请使用最终服务地址。", status=response.status_code)
        return value

    async def status(self) -> dict[str, Any]:
        """Fetch service health, active counts, and index rebuild state."""
        return await self.request("GET", "api/v1/status")

    async def listing(self, **filters: Any) -> dict[str, Any]:
        """List stored memory summaries using backend pagination and filters."""
        return await self.request(
            "GET", "api/v1/memories", params={k: v for k, v in filters.items() if v is not None}
        )

    async def detail(
        self,
        record_id: str,
        *,
        full: bool = False,
        message_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Retrieve a single memory record with optional contextual dialogue windows."""
        params: list[tuple[str, str]] = [("full_dialogue", str(full).lower())]
        params.extend(("message_ids", message_id) for message_id in message_ids or [])
        return await self.request("GET", "api/v1/memories/" + quote(record_id, safe=""), params=params)

    async def call(self, name: str, values: Mapping[str, Any]) -> dict[str, Any]:
        """Execute a named logical memory operation against the backend REST API."""
        payload = dict(values)
        routes = {
            "search": "search",
            "get_details_by_ids": "memories/details",
            "save_conversation": "conversations",
            "delete_by_ids": "memories/batch-delete",
        }
        if name == "update":
            record_id = str(payload.pop("id"))
            return await self.request("PATCH", "api/v1/memories/" + quote(record_id, safe=""), body=payload)
        if name not in routes:
            raise ApiError("未知的业务操作。", code="UNKNOWN_OPERATION")
        return await self.request("POST", "api/v1/" + routes[name], body=payload)
