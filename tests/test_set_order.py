"""The search types render in one fixed order, whatever the process's hash seed.

The valid types were once a set, so `search(types="artist,genre")` answered `Valid: release, label,
master, artist` and `search(types="")` sent `types=release%2Clabel%2Cmaster%2Cartist`, in an order that
changed between processes. Each case runs in a fresh interpreter with a different `PYTHONHASHSEED`.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest


_SCRIPT = """
import asyncio, json
import httpx
from mcp import Client
from mcp_server.catalog_api import AppContext
from mcp_server.registration import GrooveMapServer, register_tools

seen = []

def handler(request):
    seen.append(str(request.url.params["types"]))
    return httpx.Response(200, json={"results": []})

async def main():
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(_server):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            yield AppContext(client=http, base_url="http://catalog-api", app_token=None)

    server = GrooveMapServer("order", lifespan=lifespan)
    register_tools(server)
    async with Client(server) as client:
        refused = await client.call_tool("search", {"query": "x", "types": "artist,genre"})
        await client.call_tool("search", {"query": "x", "types": ""})
    print(json.dumps({"refused": json.loads(refused.content[0].text)["error"], "sent": seen}))

asyncio.run(main())
"""

_EXPECTED = (
    '{"refused": "Invalid types: has unknown type(s) genre; each comma-separated entry must be one of '
    'artist, label, master, release (any case)", "sent": ["artist,label,master,release"]}'
)


@pytest.mark.parametrize("seed", ["0", "1", "2", "12345"])
def test_search_types_render_in_the_same_order_under_any_hash_seed(seed: str) -> None:
    env = {**os.environ, "PYTHONHASHSEED": seed}
    done = subprocess.run([sys.executable, "-c", _SCRIPT], env=env, capture_output=True, text=True, check=False, timeout=60)  # noqa: S603

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().splitlines()[-1] == _EXPECTED
