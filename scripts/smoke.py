"""Prove the link from an MCP client to a Catalog API: `initialize`, then `get_graph_stats`.

Launches `groovemap-mcp` over stdio the way a client does, against `API_BASE_URL` (default
`http://localhost:8004`), prints one line, and exits 0 on PASS or 1 on FAIL. Run it with
`just smoke`.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import Client, StdioServerParameters, stdio_client
from mcp.types import TextContent


DEFAULT_API_BASE_URL = "http://localhost:8004"
SERVER_CODE = "from mcp_server.server import main; main()"


async def smoke(api_base_url: str) -> str:
    """Return the success line, or raise `RuntimeError` saying which step failed and why."""
    environment = {**os.environ, "API_BASE_URL": api_base_url, "OTEL_SDK_DISABLED": os.environ.get("OTEL_SDK_DISABLED", "true")}
    parameters = StdioServerParameters(command=sys.executable, args=["-c", SERVER_CODE], env=environment)
    with Path(os.devnull).open("w", encoding="utf-8") as errlog:
        async with Client(stdio_client(parameters, errlog=errlog)) as client:
            result = await client.call_tool("get_graph_stats", {})
    text = "".join(block.text for block in result.content if isinstance(block, TextContent))
    if result.is_error:
        raise RuntimeError(f"get_graph_stats failed: {text}")
    try:
        stats = json.loads(text)
    except ValueError as error:
        raise RuntimeError(f"get_graph_stats returned something that is not JSON: {text[:200]}") from error
    return f"get_graph_stats answered with {len(stats)} fields"


def main() -> int:
    api_base_url = os.environ.get("API_BASE_URL", DEFAULT_API_BASE_URL)
    try:
        detail = asyncio.run(smoke(api_base_url))
    except Exception as error:
        print(f"FAIL: {error} (API_BASE_URL={api_base_url.split('@')[-1]}). Start a Catalog API; see the README, 'Get a Catalog API'.")
        return 1
    print(f"PASS: initialize and {detail} (API_BASE_URL={api_base_url.split('@')[-1]})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
