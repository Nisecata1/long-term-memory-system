import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
for path in (SRC, ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from frontend.client import ApiError, MemoryClient  # noqa: E402


async def backend_url() -> str:
    configured = os.environ.get("MEMORY_API_URL")
    if configured:
        return configured
    from app_runtime import ensure_application

    return await asyncio.to_thread(ensure_application)


async def run() -> None:
    url = await backend_url()
    definitions = json.loads(Path(__file__).with_name("tools.json").read_text(encoding="utf-8"))
    tools = [Tool(**definition) for definition in definitions]
    async with MemoryClient(url) as client:
        if os.environ.get("MEMORY_API_URL"):
            try:
                info = await asyncio.wait_for(client.status(), timeout=2)
            except (ApiError, asyncio.TimeoutError):
                info = {}
            name = str(info.get("server_name") or "long-term-memory-system")
        else:
            from app_runtime import load_config

            name = str(load_config().get("server", {}).get("name", "long-term-memory-system"))
        server = Server(name)

        @server.list_tools()
        async def list_tools() -> list[Tool]:
            return tools

        @server.call_tool(validate_input=False)
        async def call_tool(name: str, arguments: dict[str, Any]) -> CallToolResult:
            try:
                value = await client.call(name, arguments)
                return CallToolResult(
                    content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))],
                    structuredContent=value,
                    isError=False,
                )
            except ApiError as error:
                value = {"error": {"code": error.code, "message": str(error), "details": error.details}}
                return CallToolResult(
                    content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))],
                    structuredContent=value,
                    isError=True,
                )

        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
