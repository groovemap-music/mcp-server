#!/usr/bin/env bash
set -euo pipefail
bash scripts/prepare-library-wheels.sh
install_tmp="$(mktemp -d)"
trap 'rm -rf "${install_tmp}"' EXIT
uv venv "${install_tmp}/venv"
uv pip install --no-config --python "${install_tmp}/venv/bin/python" --require-hashes --requirements .build/requirements.txt
uv pip install --no-config --python "${install_tmp}/venv/bin/python" --no-deps .build/libraries/*.whl dist/*.whl
uv pip check --python "${install_tmp}/venv/bin/python"
"${install_tmp}/venv/bin/python" -c 'from mcp_server.server import mcp; assert mcp.name == "GrooveMap"'
"${install_tmp}/venv/bin/python" - <<'PY'
import asyncio

from mcp_server.server import mcp


expected = {
    "find_path",
    "get_artist_details",
    "get_collaborators",
    "get_consent",
    "get_genre_details",
    "get_genre_tree",
    "get_graph_stats",
    "get_label_details",
    "get_release_details",
    "get_style_details",
    "get_trends",
    "lookup_release",
    "nlq_query",
    "record_recommendation_outcome",
    "search",
    "set_consent",
}
actual = {tool.name for tool in asyncio.run(mcp.list_tools())}
assert actual == expected, (actual, expected)
PY
