"""The tool tables in docs/tools.md say what `tools/list` publishes, field by field."""

import json
import re
from pathlib import Path
from typing import Any

import pytest

from mcp_server.server import mcp


DOC = Path(__file__).resolve().parents[1] / "docs" / "tools.md"
ROW = re.compile(r"^\| `(?P<tool>\w+)` \| (?P<required>(?:[^|]|\\\|)*) \| (?P<optional>(?:[^|]|\\\|)*) \|", re.MULTILINE)


def _type(schema: dict[str, Any]) -> str:
    """One schema as the docs write it: `string`, `list[string]`, `integer | string`, or the enum's values."""
    if "enum" in schema:
        return " | ".join(str(value) for value in schema["enum"])
    if "anyOf" in schema:
        return " | ".join(_type(option) for option in schema["anyOf"])
    if schema.get("type") == "array":
        return f"list[{_type(schema['items'])}]"
    return str(schema["type"])


def _field(name: str, schema: dict[str, Any], *, default: bool) -> str:
    text = f"`{name}: {_type(schema)}"
    if default:
        text += f" = {json.dumps(schema['default']) if schema['default'] is not None else 'null'}"
    return (text + "`").replace("|", "\\|")


def _expected(input_schema: dict[str, Any]) -> tuple[str, str]:
    required = set(input_schema.get("required", []))
    properties = input_schema["properties"]
    mandatory = [_field(name, schema, default=False) for name, schema in properties.items() if name in required]
    optional = [_field(name, schema, default=True) for name, schema in properties.items() if name not in required]
    return "; ".join(mandatory) or "none", "; ".join(optional) or "none"


@pytest.mark.asyncio
async def test_each_documented_field_matches_the_published_input_schema() -> None:
    rows = {match["tool"]: (match["required"].strip(), match["optional"].strip()) for match in ROW.finditer(DOC.read_text(encoding="utf-8"))}
    published = {tool.name: _expected(tool.input_schema) for tool in await mcp.list_tools()}

    assert rows == published
