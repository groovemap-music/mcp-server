"""GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS: off unless chosen, refused when it cannot work."""

import pytest

from mcp_server.catalog_api import SettingError, delegated_tools_choice


@pytest.mark.parametrize("raw", [None, "", "off", "false", "0", "no", " OFF "])
@pytest.mark.parametrize("token", [True, False])
def test_unset_or_off_never_offers_the_delegated_tools(raw: str | None, token: bool) -> None:
    assert delegated_tools_choice(raw, token_configured=token) is False


@pytest.mark.parametrize("raw", ["on", "true", "1", "yes", "ON"])
def test_on_with_a_token_offers_them(raw: str) -> None:
    assert delegated_tools_choice(raw, token_configured=True) is True


def test_on_without_a_token_is_refused_by_name() -> None:
    with pytest.raises(SettingError, match="GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS"):
        delegated_tools_choice("on", token_configured=False)


def test_an_unknown_value_is_refused_without_echoing_it() -> None:
    with pytest.raises(SettingError) as refused:
        delegated_tools_choice("SECRETISH", token_configured=True)

    assert "SECRETISH" not in str(refused.value)
