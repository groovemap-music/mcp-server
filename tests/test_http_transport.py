"""Streamable HTTP bind settings, bearer token, health route, and a real listener reached from outside.

The image runs `groovemap-mcp --transport streamable-http`. Before these settings existed the
adapter passed the SDK no bind options at all, so the listener sat on 127.0.0.1:8000 inside
the container, a published port could not reach it, a reverse proxy's Host was refused, and
nothing answered a health probe. Once it can be reached from other machines it must not hand
the tools to anyone who connects, so a non-loopback bind requires a bearer token.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from structlog.testing import capture_logs

import mcp_server.transport as transport
from mcp_server.transport import (
    LOOPBACK_HOSTS,
    LOOPBACK_ORIGINS,
    BearerTokenMiddleware,
    HttpSettings,
    HttpSettingsError,
    build_http_app,
    health,
    http_settings_from_env,
    is_loopback,
    run_transport,
)


if TYPE_CHECKING:
    from starlette.types import Receive, Scope, Send


ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "scripts" / "probe-http-transport.py"
TOKEN = "test-bearer-token-6f1c2a"  # a test value, never a deployment credential
ANY_INTERFACE = "0.0.0.0"  # noqa: S104 -- the container bind under test


@pytest.fixture(autouse=True)
def _no_http_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("MCP_HOST", "MCP_PORT", "MCP_ALLOWED_HOSTS", "MCP_ALLOWED_ORIGINS", "MCP_HTTP_TOKEN", "MCP_HTTP_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)


class TestHttpSettingsFromEnv:
    def test_defaults_keep_the_local_loopback_listener_without_a_token(self) -> None:
        assert http_settings_from_env({}) == HttpSettings(host="127.0.0.1", port=8000, allowed_hosts=(), allowed_origins=(), token=None)

    def test_reads_host_port_lists_and_token(self) -> None:
        settings = http_settings_from_env(
            {
                "MCP_HOST": ANY_INTERFACE,
                "MCP_PORT": "9100",
                "MCP_ALLOWED_HOSTS": " mcp.example.com , mcp.example.com:443,, ",
                "MCP_ALLOWED_ORIGINS": "https://assistant.example.com",
                "MCP_HTTP_TOKEN": f" {TOKEN} ",
            }
        )

        assert settings == HttpSettings(
            host=ANY_INTERFACE,
            port=9100,
            allowed_hosts=("mcp.example.com", "mcp.example.com:443"),
            allowed_origins=("https://assistant.example.com",),
            token=TOKEN,
        )

    def test_blank_values_fall_back_to_defaults(self) -> None:
        blank = {"MCP_HOST": " ", "MCP_PORT": "", "MCP_ALLOWED_HOSTS": "", "MCP_HTTP_TOKEN": "  ", "MCP_HTTP_TOKEN_FILE": ""}
        assert http_settings_from_env(blank) == HttpSettings()

    @pytest.mark.parametrize("raw", ["0", "65536", "http", "-1", "80.5"])
    def test_refuses_a_port_that_cannot_be_bound(self, raw: str) -> None:
        with pytest.raises(HttpSettingsError, match="MCP_PORT"):
            http_settings_from_env({"MCP_PORT": raw})


class TestBearerTokenSettings:
    @pytest.mark.parametrize("host", [ANY_INTERFACE, "::", "192.168.1.20", "mcp-server"])
    def test_non_loopback_bind_without_a_token_refuses_to_start(self, host: str) -> None:
        with pytest.raises(HttpSettingsError, match="MCP_HTTP_TOKEN or MCP_HTTP_TOKEN_FILE must supply a bearer token"):
            http_settings_from_env({"MCP_HOST": host})

    def test_non_loopback_bind_with_a_token_starts(self) -> None:
        assert http_settings_from_env({"MCP_HOST": ANY_INTERFACE, "MCP_HTTP_TOKEN": TOKEN}).token == TOKEN

    @pytest.mark.parametrize("host", ["127.0.0.1", "127.8.9.10", "::1", "[::1]", "localhost", "LOCALHOST"])
    def test_loopback_bind_without_a_token_keeps_todays_behaviour(self, host: str) -> None:
        assert http_settings_from_env({"MCP_HOST": host}).token is None

    def test_token_file_wins_and_is_stripped(self, tmp_path: Path) -> None:
        secret = tmp_path / "token"
        secret.write_text(f"{TOKEN}\n", encoding="utf-8")

        settings = http_settings_from_env({"MCP_HTTP_TOKEN_FILE": str(secret), "MCP_HTTP_TOKEN": "from-the-environment"})

        assert settings.token == TOKEN

    def test_unreadable_token_file_is_refused_naming_only_its_path(self, tmp_path: Path) -> None:
        missing = tmp_path / "absent"
        with pytest.raises(HttpSettingsError, match="cannot read MCP_HTTP_TOKEN_FILE") as caught:
            http_settings_from_env({"MCP_HTTP_TOKEN_FILE": str(missing)})
        assert str(missing) in str(caught.value)

    def test_empty_token_file_is_refused_even_on_loopback(self, tmp_path: Path) -> None:
        secret = tmp_path / "token"
        secret.write_text(" \n", encoding="utf-8")

        with pytest.raises(HttpSettingsError, match="is empty"):
            http_settings_from_env({"MCP_HTTP_TOKEN_FILE": str(secret)})

    def test_token_never_appears_in_the_settings_repr(self) -> None:
        assert TOKEN not in repr(HttpSettings(token=TOKEN))

    @pytest.mark.parametrize(
        ("host", "expected"),
        [("127.0.0.1", True), ("::1", True), ("localhost", True), (ANY_INTERFACE, False), ("::", False), ("10.0.0.5", False), ("mcp", False)],
    )
    def test_is_loopback(self, host: str, expected: bool) -> None:
        assert is_loopback(host) is expected


class TestTransportSecurity:
    def test_protection_stays_on_for_a_non_loopback_bind(self) -> None:
        security = HttpSettings(host=ANY_INTERFACE).transport_security()

        assert security.enable_dns_rebinding_protection is True
        assert security.allowed_hosts == list(LOOPBACK_HOSTS)
        assert security.allowed_origins == list(LOOPBACK_ORIGINS)

    def test_configured_names_are_added_to_loopback(self) -> None:
        security = HttpSettings(allowed_hosts=("mcp.example.com",), allowed_origins=("https://a.example",)).transport_security()

        assert security.allowed_hosts == [*LOOPBACK_HOSTS, "mcp.example.com"]
        assert security.allowed_origins == [*LOOPBACK_ORIGINS, "https://a.example"]


async def _inner_app(scope: Scope, receive: Receive, send: Send) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": b"inner"})


async def _call(method: str, path: str, headers: dict[str, str] | None = None) -> httpx.Response:
    app = BearerTokenMiddleware(_inner_app, TOKEN)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000") as client:
        return await client.request(method, path, headers=headers or {})


class TestBearerTokenMiddleware:
    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"Authorization": "Bearer wrong-token"},
            {"Authorization": f"Bearer {TOKEN}x"},
            {"Authorization": f"Basic {TOKEN}"},
            {"Authorization": TOKEN},
            {"Authorization": "Bearer "},
        ],
    )
    def test_requests_without_the_token_get_401(self, headers: dict[str, str]) -> None:
        response = asyncio.run(_call("POST", "/mcp", headers))

        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
        assert response.json() == {"error": "unauthorized"}
        assert TOKEN not in response.text

    @pytest.mark.parametrize("scheme", ["Bearer", "bearer", "BEARER"])
    def test_the_token_is_let_through(self, scheme: str) -> None:
        response = asyncio.run(_call("POST", "/mcp", {"Authorization": f"{scheme} {TOKEN}"}))

        assert (response.status_code, response.text) == (200, "inner")

    def test_get_health_needs_no_token(self) -> None:
        assert asyncio.run(_call("GET", "/health")).status_code == 200

    @pytest.mark.parametrize(("method", "path"), [("POST", "/health"), ("HEAD", "/health"), ("GET", "/health/x"), ("GET", "/"), ("GET", "/mcp")])
    def test_everything_else_needs_the_token(self, method: str, path: str) -> None:
        assert asyncio.run(_call(method, path)).status_code == 401

    def test_comparison_is_constant_time(self, monkeypatch: pytest.MonkeyPatch) -> None:
        compared: list[tuple[bytes, bytes]] = []
        real = transport.hmac.compare_digest

        def spy(left: bytes, right: bytes) -> bool:
            compared.append((left, right))
            return real(left, right)

        monkeypatch.setattr(transport.hmac, "compare_digest", spy)

        asyncio.run(_call("POST", "/mcp", {"Authorization": "Bearer guess"}))

        assert compared == [(b"guess", TOKEN.encode())]

    def test_lifespan_passes_through(self) -> None:
        inner = MagicMock()

        async def record(scope: Scope, receive: Receive, send: Send) -> None:
            inner(scope["type"])

        asyncio.run(BearerTokenMiddleware(record, TOKEN)({"type": "lifespan"}, MagicMock(), MagicMock()))

        inner.assert_called_once_with("lifespan")


class TestBuildHttpApp:
    def test_token_wraps_the_sdk_app(self) -> None:
        server = MagicMock()

        app = build_http_app(server, HttpSettings(host=ANY_INTERFACE, token=TOKEN))

        assert isinstance(app, BearerTokenMiddleware)
        assert app.app is server.streamable_http_app.return_value
        server.streamable_http_app.assert_called_once_with(
            host=ANY_INTERFACE, transport_security=HttpSettings(host=ANY_INTERFACE).transport_security()
        )

    def test_no_token_serves_the_sdk_app_unwrapped(self) -> None:
        server = MagicMock()

        assert build_http_app(server, HttpSettings()) is server.streamable_http_app.return_value


class TestRunTransport:
    def test_streamable_http_serves_the_settings_under_uvicorn(self) -> None:
        server = MagicMock()
        server.settings.log_level = "INFO"
        settings = HttpSettings(host=ANY_INTERFACE, port=9100, allowed_hosts=("mcp.example.com",), token=TOKEN)

        with (
            patch.object(transport.uvicorn, "Config") as config,
            patch.object(transport.uvicorn, "Server") as uvicorn_server,
            patch.object(transport.anyio, "run") as anyio_run,
            capture_logs() as logs,
        ):
            run_transport(server, "streamable-http", settings)

        (app,), kwargs = config.call_args
        assert isinstance(app, BearerTokenMiddleware)
        assert kwargs == {"host": ANY_INTERFACE, "port": 9100, "log_level": "info", "log_config": None}
        anyio_run.assert_called_once_with(uvicorn_server.return_value.serve)
        server.run.assert_not_called()
        assert logs[-1]["bearer_token_required"] is True
        assert TOKEN not in repr(logs)

    def test_stdio_takes_no_bind_settings(self) -> None:
        server = MagicMock()

        run_transport(server, "stdio", HttpSettings(port=9100))

        server.run.assert_called_once_with(transport="stdio")


class TestMain:
    def test_main_reads_the_http_settings_from_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import mcp_server.server as server

        monkeypatch.setenv("MCP_HOST", ANY_INTERFACE)
        monkeypatch.setenv("MCP_PORT", "9100")
        monkeypatch.setenv("MCP_ALLOWED_HOSTS", "mcp.example.com")
        monkeypatch.setenv("MCP_HTTP_TOKEN", TOKEN)

        with patch.object(server, "run_transport") as run, patch("sys.argv", ["groovemap-mcp", "--transport", "streamable-http"]):
            server.main()

        settings = run.call_args.args[2]
        assert (settings.host, settings.port, settings.allowed_hosts, settings.token) == (ANY_INTERFACE, 9100, ("mcp.example.com",), TOKEN)

    @pytest.mark.parametrize(
        ("variables", "message"),
        [
            ({"MCP_PORT": "eighty"}, "MCP_PORT must be a TCP port"),
            ({"MCP_HOST": ANY_INTERFACE}, "must supply a bearer token; refusing to start"),
        ],
    )
    def test_main_refuses_bad_settings_before_starting_anything(
        self, monkeypatch: pytest.MonkeyPatch, variables: dict[str, str], message: str
    ) -> None:
        import mcp_server.server as server

        for name, value in variables.items():
            monkeypatch.setenv(name, value)
        setup = MagicMock()
        monkeypatch.setattr(server, "setup_telemetry", setup)

        with (
            patch.object(server, "run_transport") as run,
            patch("sys.argv", ["groovemap-mcp", "--transport", "streamable-http"]),
            pytest.raises(SystemExit, match=message),
        ):
            server.main()

        setup.assert_not_called()
        run.assert_not_called()

    def test_stdio_ignores_the_http_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from mcp_server.server import main

        monkeypatch.setenv("MCP_PORT", "eighty")
        monkeypatch.setenv("MCP_HOST", ANY_INTERFACE)

        with patch("mcp_server.server.mcp") as mock_mcp, patch("sys.argv", ["groovemap-mcp"]):
            main()

        mock_mcp.run.assert_called_once_with(transport="stdio")


class TestHealthRoute:
    def test_health_reports_the_adapter(self) -> None:
        response = asyncio.run(health(MagicMock()))

        assert response.status_code == 200
        assert json.loads(bytes(response.body)) == {"status": "healthy", "service": "mcp-server"}

    def test_health_is_registered_on_the_server(self) -> None:
        from mcp_server.server import mcp

        assert "/health" in [route.path for route in mcp._custom_starlette_routes]


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _cli_environment(**settings: str) -> dict[str, str]:
    inherited = {name: value for name, value in os.environ.items() if not name.startswith(("OTEL_", "MCP_", "GROOVEMAP_"))}
    # API_BASE_URL is never contacted: initialize and /health do not reach the Catalog API.
    return {**inherited, "OTEL_SDK_DISABLED": "true", "API_BASE_URL": "http://127.0.0.1:9", **settings}


CLI = [sys.executable, "-c", "from mcp_server.server import main; main()", "--transport", "streamable-http"]


@pytest.mark.parametrize("token_source", ["none", "file"])
def test_cli_listener_answers_on_the_configured_port(tmp_path: Path, token_source: str) -> None:
    """Run the real CLI, then reach it exactly as `scripts/check-image.sh` reaches the image.

    On the old adapter `MCP_PORT` was ignored, so nothing listened on this port, there was no
    `/health`, a proxy Host was refused with 421, and no request ever needed a token.
    """
    port = _free_port()
    settings = {"MCP_HOST": "127.0.0.1", "MCP_PORT": str(port), "MCP_ALLOWED_HOSTS": "mcp.example.com"}
    probe_environment = _cli_environment()
    if token_source == "file":
        secret = tmp_path / "token"
        secret.write_text(f"{TOKEN}\n", encoding="utf-8")
        settings["MCP_HTTP_TOKEN_FILE"] = str(secret)
        probe_environment["MCP_HTTP_TOKEN"] = TOKEN
    server = subprocess.Popen(  # noqa: S603 -- this interpreter, fixed arguments
        CLI, cwd=ROOT, env=_cli_environment(**settings), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True
    )
    try:
        probe = subprocess.run(  # noqa: S603 -- this interpreter, fixed arguments
            [
                sys.executable,
                "-I",
                "-B",
                str(PROBE),
                f"http://127.0.0.1:{port}",
                "--wait",
                "30",
                "--allowed-host",
                "mcp.example.com",
                "--refused-host",
                "attacker.example",
            ],
            env=probe_environment,
            capture_output=True,
            text=True,
            timeout=50,
            check=False,
        )
    finally:
        server.terminate()
        try:
            _, server_log = server.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
            _, server_log = server.communicate()

    assert probe.returncode == 0, f"{probe.stderr}\n--- server log ---\n{server_log[-4000:]}"
    expected = "bearer token required" if token_source == "file" else "no bearer token configured"
    assert probe.stdout.startswith("OK ")
    assert expected in probe.stdout
    assert TOKEN not in server_log
    assert TOKEN not in probe.stdout + probe.stderr


def test_cli_refuses_a_non_loopback_bind_without_a_token() -> None:
    """On the old adapter this started serving every tool, unauthenticated, to the network."""
    run: Any
    try:
        run = subprocess.run(  # noqa: S603 -- this interpreter, fixed arguments
            CLI,
            cwd=ROOT,
            env=_cli_environment(MCP_HOST=ANY_INTERFACE, MCP_PORT=str(_free_port())),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("groovemap-mcp kept serving a non-loopback bind with no bearer token")

    assert run.returncode != 0
    assert "MCP_HTTP_TOKEN or MCP_HTTP_TOKEN_FILE must supply a bearer token; refusing to start" in run.stderr
