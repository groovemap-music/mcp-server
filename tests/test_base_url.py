"""`API_BASE_URL` is read once: the address is cleaned, or refused by name, and userinfo is masked."""

from __future__ import annotations

import json
import logging

import httpx
import pytest
from structlog.testing import capture_logs

from mcp_server.catalog_api import MAX_REASON_CHARS, AppContext, BaseUrlError, _producer_reason, normalize_base_url, probe_catalog_api
from mcp_server.log_format import quiet_http_client_logs


@pytest.mark.parametrize(
    ("raw", "base"),
    [
        ("http://host:8004", "http://host:8004"),
        ("http://host:8004/", "http://host:8004"),
        ("  http://host:8004//  ", "http://host:8004"),
        ("https://gw.example/catalog/", "https://gw.example/catalog"),
        ("http://u:p@host/", "http://u:p@host"),
    ],
)
def test_the_base_is_joined_to_a_route_with_one_slash(raw: str, base: str) -> None:
    assert normalize_base_url(raw) == base


@pytest.mark.parametrize(
    "raw", ["host:8004", "localhost", "ftp://host", "http://", "http://host#f", "http://host:abc", "http://host/?api_key=SECRETVALUE"]
)
def test_a_value_that_cannot_be_an_address_is_refused_by_name_and_never_echoed(raw: str) -> None:
    with pytest.raises(BaseUrlError, match="API_BASE_URL") as refused:
        normalize_base_url(raw)

    assert "SECRETVALUE" not in str(refused.value)


def test_userinfo_is_refused_only_when_an_app_token_is_configured() -> None:
    assert normalize_base_url("http://u:p@host", delegated=False) == "http://u:p@host"
    with pytest.raises(BaseUrlError, match="GROOVEMAP_CATALOG_APP_TOKEN") as refused:
        normalize_base_url("http://u:hunter2@host", delegated=True)

    assert "hunter2" not in str(refused.value)
    assert normalize_base_url("http://host", delegated=True) == "http://host"


def test_the_http_client_request_log_is_turned_down() -> None:
    logging.getLogger("httpx").setLevel(logging.INFO)

    quiet_http_client_logs()

    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
    assert not logging.getLogger("httpcore").isEnabledFor(logging.INFO)


async def _probe(status: int) -> list[dict]:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(status, json={"detail": "x"}))) as client:
        with capture_logs() as logs:
            assert await probe_catalog_api(AppContext(client=client, base_url="http://host/api")) is False
    return logs


@pytest.mark.asyncio
async def test_a_probe_answered_with_404_has_its_own_event_that_names_the_path() -> None:
    (warning,) = [entry for entry in await _probe(404) if entry["log_level"] == "warning"]

    assert "answered 404" in warning["event"]
    assert "API_BASE_URL" in warning["event"]
    assert "did not answer" not in warning["event"]


@pytest.mark.asyncio
async def test_a_probe_answered_with_another_error_still_says_it_did_not_answer() -> None:
    (warning,) = [entry for entry in await _probe(503) if entry["log_level"] == "warning"]

    assert "did not answer" in warning["event"]


def test_userinfo_straddling_the_reason_limit_is_masked_before_the_cut() -> None:
    base = "http://svc:s3cr3t-pw@host"
    app = AppContext(client=None, base_url=base)  # type: ignore[arg-type]
    body = json.dumps({"error": "x" * (MAX_REASON_CHARS - 10) + base + " tail"}).encode()

    reason = _producer_reason(body, app)

    assert reason is not None
    assert "s3cr3t" not in reason


def test_a_traceback_in_either_log_path_carries_no_local_values(capsys: pytest.CaptureFixture[str]) -> None:
    import structlog

    from mcp_server.log_format import configure_logging

    configure_logging()
    secret = "tok-local-secret-value"

    def fail(app_token: str) -> None:
        raise RuntimeError("boom")

    for emit in (logging.getLogger("lib").exception, structlog.get_logger("mcp_server.server").exception):
        try:
            fail(secret)
        except RuntimeError:
            emit("unexpected failure")

    err = capsys.readouterr().err
    assert "unexpected failure" in err
    assert secret not in err
    assert secret not in repr(AppContext(client=None, base_url=secret, app_token=secret))  # type: ignore[arg-type]
