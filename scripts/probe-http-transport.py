"""Probe a running Streamable HTTP listener the way a deployment reaches it.

Standard library only, so it runs from the host against a container's published port as
easily as against a local process. Checks, in order:

1. ``GET /health`` answers 200 with ``status: healthy``, with no credential.
2. When ``MCP_HTTP_TOKEN`` is set in the probe's environment, an ``initialize`` with no
   ``Authorization`` header and one with a wrong bearer token are both refused with 401.
3. An MCP ``initialize`` through ``/mcp`` completes and names the ``GrooveMap`` server, sending
   ``Authorization: Bearer $MCP_HTTP_TOKEN`` when that is set.
4. Each ``--allowed-host`` value, sent as the ``Host`` header, completes ``initialize`` too.
5. Each ``--refused-host`` value is refused with 421, so DNS rebinding protection is still on.

The token is read from the environment, never from the command line, so it stays out of the
process list, and no message this script prints contains it.

``--wait`` retries the health check until the listener is up or the time runs out. Exits 0
when every check passes and 1 with the first failure otherwise.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit


PROTOCOL_VERSION = "2025-11-25"
SERVER_NAME = "GrooveMap"


class ProbeError(Exception):
    """A check did not get the answer a working deployment gives."""


def _request(url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None, timeout: float) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, data=data, headers=headers or {}, method="POST" if data is not None else "GET")  # noqa: S310 -- the operator's own listener
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 -- the operator's own listener
            return response.status, {key.lower(): value for key, value in response.headers.items()}, response.read()
    except urllib.error.HTTPError as error:
        return error.code, {key.lower(): value for key, value in error.headers.items()}, error.read()


def _json_rpc_messages(content_type: str, body: bytes) -> list[dict[str, Any]]:
    text = body.decode("utf-8", errors="replace")
    if content_type.startswith("text/event-stream"):
        payloads = [line[len("data:") :].strip() for line in text.splitlines() if line.startswith("data:")]
    else:
        payloads = [text]
    messages = []
    for payload in payloads:
        if payload:
            messages.append(json.loads(payload))
    return messages


def check_health(base_url: str, *, timeout: float) -> None:
    status, _, body = _request(f"{base_url}/health", timeout=timeout)
    if status != 200:
        raise ProbeError(f"GET /health answered {status}, expected 200")
    if json.loads(body).get("status") != "healthy":
        raise ProbeError(f"GET /health answered {body!r}, expected status 'healthy'")


def wait_for_health(base_url: str, *, wait: float, timeout: float) -> None:
    deadline = time.monotonic() + wait
    while True:
        try:
            check_health(base_url, timeout=timeout)
        except (OSError, ProbeError, ValueError) as error:
            if time.monotonic() >= deadline:
                raise ProbeError(f"{base_url}/health never became healthy: {error}") from error
            time.sleep(0.25)
        else:
            return


def initialize(base_url: str, *, host: str | None, token: str | None, timeout: float) -> tuple[int, dict[str, Any] | None]:
    """Send one MCP ``initialize``; return the status and the JSON-RPC response, if any."""
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "groovemap-http-probe", "version": "1"},
        },
    }
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if host is not None:
        headers["Host"] = host
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    status, response_headers, body = _request(f"{base_url}/mcp", data=json.dumps(message).encode(), headers=headers, timeout=timeout)
    if status != 200:
        return status, None
    for reply in _json_rpc_messages(response_headers.get("content-type", ""), body):
        if reply.get("id") == 1:
            return status, reply
    return status, None


def check_initialize(base_url: str, *, host: str | None, token: str | None, timeout: float) -> None:
    label = f"Host {host}" if host is not None else f"Host {urlsplit(base_url).netloc}"
    status, reply = initialize(base_url, host=host, token=token, timeout=timeout)
    if status != 200:
        raise ProbeError(f"initialize with {label} answered {status}, expected 200")
    if reply is None or "result" not in reply:
        raise ProbeError(f"initialize with {label} returned no result: {reply!r}")
    name = reply["result"].get("serverInfo", {}).get("name")
    if name != SERVER_NAME:
        raise ProbeError(f"initialize with {label} named server {name!r}, expected {SERVER_NAME!r}")


def check_unauthorized(base_url: str, *, token: str, timeout: float) -> None:
    for label, presented in (("no bearer token", None), ("a wrong bearer token", f"{token}-wrong")):
        status, _ = initialize(base_url, host=None, token=presented, timeout=timeout)
        if status != 401:
            raise ProbeError(f"initialize with {label} answered {status}, expected 401")


def check_refused(base_url: str, *, host: str, token: str | None, timeout: float) -> None:
    status, _ = initialize(base_url, host=host, token=token, timeout=timeout)
    if status != 421:
        raise ProbeError(f"initialize with foreign Host {host} answered {status}, expected 421")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("base_url", help="listener base URL, for example http://127.0.0.1:8000")
    parser.add_argument("--allowed-host", action="append", default=[], help="Host header that must be accepted")
    parser.add_argument("--refused-host", action="append", default=[], help="Host header that must be refused")
    parser.add_argument("--wait", type=float, default=0.0, help="seconds to wait for /health")
    parser.add_argument("--timeout", type=float, default=10.0, help="seconds per request")
    args = parser.parse_args(argv)
    base_url = args.base_url.rstrip("/")
    token = os.environ.get("MCP_HTTP_TOKEN", "").strip() or None

    try:
        wait_for_health(base_url, wait=args.wait, timeout=args.timeout)
        if token is not None:
            check_unauthorized(base_url, token=token, timeout=args.timeout)
        check_initialize(base_url, host=None, token=token, timeout=args.timeout)
        for host in args.allowed_host:
            check_initialize(base_url, host=host, token=token, timeout=args.timeout)
        for host in args.refused_host:
            check_refused(base_url, host=host, token=token, timeout=args.timeout)
    except (OSError, ProbeError, ValueError) as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1
    auth = "bearer token required" if token is not None else "no bearer token configured"
    print(f"OK {base_url}: /health healthy, MCP initialize completed, {auth}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
