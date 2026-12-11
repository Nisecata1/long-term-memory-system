"""In-process MCP fixture for legacy isolated SQLite concurrency regressions."""

import json
from pathlib import Path

from mcp.server.fastmcp import FastMCP


def build_server(service):
    server = FastMCP("isolated-memory-fixture")
    definitions = json.loads(
        (Path(__file__).resolve().parents[1] / "mcp/tools.json").read_text(encoding="utf-8")
    )
    for definition in definitions:
        server.add_tool(
            getattr(service, definition["name"]),
            name=definition["name"],
            description=definition["description"],
        )
    return server
