"""Stdio MCP adapter. Application operations are ordinary HTTP JSON requests."""

import asyncio
import json
import os
from pathlib import Path
import sys

# Hosts may launch this file from any working directory. Only the shared
# lifecycle helper is imported from the application, never its business code.
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool
from frontend.client import ApiError, MemoryClient


async def backend_url():
    configured = os.environ.get("MEMORY_API_URL")
    if configured:
        return configured
    from app_runtime import ensure_application
    return await asyncio.to_thread(ensure_application)

async def run():
    url = await backend_url()
    definitions = json.loads(Path(__file__).with_name("tools.json").read_text(encoding="utf-8"))
    tools = [Tool(**definition) for definition in definitions]
    server = Server("long-term-memory-system")
    async with MemoryClient(url) as client:
        @server.list_tools()
        async def list_tools():
            return tools

        @server.call_tool(validate_input=False)
        async def call_tool(name, arguments):
            try:
                value = await client.call(name, arguments)
                return CallToolResult(content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))],
                                      structuredContent=value, isError=False)
            except ApiError as error:
                value = {"error": {"code": error.code, "message": str(error), "details": error.details}}
                return CallToolResult(content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))],
                                      structuredContent=value, isError=True)

        async with stdio_server() as (read, write):
            await server.run(read, write,server.create_initialization_options())

def main(): asyncio.run(run())
if __name__=="__main__": main()
