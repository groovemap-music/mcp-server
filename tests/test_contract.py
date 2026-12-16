"""Compatibility checks for the promoted Catalog API contract and MCP surface."""

import asyncio
import hashlib
import importlib.util
import json
import sys
from dataclasses import fields
from pathlib import Path
from types import ModuleType  # noqa: TC003 -- a runtime annotation in a module without postponed evaluation
from typing import Any, ClassVar

from mcp_server.server import AppContext, mcp


ROOT = Path(__file__).resolve().parents[1]
CONTRACT_ROOT = ROOT / "contracts/catalog-api/mcp-server/v1"


def test_history_rehearsal_enforces_exclusive_private_archive_paths() -> None:
    rehearsal = (ROOT / "scripts" / "rehearse-history-sanitization.sh").read_text()
    gate = (ROOT / "docs" / "history-rewrite-gate.md").read_text()
    archive_commit = "daf82a149aaa382b3cebbd4b43d3c82e53d4128e"

    assert "PLANNING_ARCHIVE_COMMIT:-" + archive_commit in rehearsal
    assert "--path docs/superpowers/" in rehearsal
    assert "--path docs/specs/" in rehearsal
    assert "docs/superpowers/" in gate
    assert "docs/specs/" in gate


def test_promoted_contract_has_verified_provenance() -> None:
    contract_path = CONTRACT_ROOT / "routes.json"
    contract = json.loads(contract_path.read_text())
    source = json.loads((CONTRACT_ROOT / "source.json").read_text())

    assert source["version"] == contract["version"] == 1
    assert len(source["producer_commit"]) == 40
    assert hashlib.sha256(contract_path.read_bytes()).hexdigest() == source["contract_sha256"]


def test_contract_checker_reads_the_adapter_owners() -> None:
    checker = (ROOT / "scripts/check-contracts.py").read_text()

    assert '"mcp_server/catalog_api.py"' in checker
    assert '"mcp_server/tool_routing.py"' in checker
    assert '"mcp_server/server.py"' not in checker


def test_public_mcp_tool_surface_is_stable() -> None:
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

    tools = asyncio.run(mcp.list_tools())

    assert {tool.name for tool in tools} == expected
    assert all("ctx" not in tool.input_schema.get("properties", {}) for tool in tools)


def test_lifespan_context_carries_only_an_environment_sourced_delegated_token() -> None:
    """The adapter's one credential is an optional app token, and only startup can set it."""
    assert [field.name for field in fields(AppContext)] == ["client", "base_url", "app_token"]

    lifespan = (ROOT / "mcp_server/server.py").read_text(encoding="utf-8")
    assert 'getenv("GROOVEMAP_CATALOG_APP_TOKEN")' in lifespan

    # No tool may accept, name, or otherwise source the token: the routing layer reads it
    # from the lifespan state that `app_lifespan` populated, and from nowhere else.
    routing = (ROOT / "mcp_server/tool_routing.py").read_text(encoding="utf-8")
    assert "GROOVEMAP_CATALOG_APP_TOKEN" not in routing
    assert "getenv" not in routing
    assert "app_token" not in routing

    tools = asyncio.run(mcp.list_tools())
    assert all("app_token" not in tool.input_schema.get("properties", {}) for tool in tools)


def test_documented_launch_paths_use_the_project_environment() -> None:
    """Setup must be followed by an executable uv-managed entry point."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    configuration = (ROOT / "docs/configuration.md").read_text(encoding="utf-8")

    assert "API_BASE_URL=http://localhost:8004 uv run groovemap-mcp" in readme
    assert "API_BASE_URL=http://localhost:8004 uv run groovemap-mcp" in configuration

    client_config = json.loads(readme.split("```json\n", 1)[1].split("\n```", 1)[0])
    server_config = client_config["mcpServers"]["groovemap"]
    assert server_config["command"] == "uv"
    assert server_config["args"] == ["--project", "/absolute/path/to/mcp-server", "run", "groovemap-mcp"]


def test_documented_catalog_boundary_matches_promoted_contract() -> None:
    """Both documents state the same boundary: public routes, three delegated, none erasing."""
    architecture = " ".join((ROOT / "docs/architecture.md").read_text(encoding="utf-8").split())
    security = " ".join((ROOT / "docs/security.md").read_text(encoding="utf-8").split())

    boundary = (
        "The catalog routes are public, no-token Catalog API routes; the three delegated "
        "tools carry a scoped app token supplied by configuration; erasure and export are "
        "never exposed as tools."
    )
    assert boundary in architecture
    assert boundary in security


def _contract_checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_contracts", ROOT / "scripts/check-contracts.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve the module's annotations through sys.modules
    spec.loader.exec_module(module)
    return module


class TestContractChecker:
    """`just contract-check` holds every route, method and query name the adapter sends to the contract."""

    checker: ClassVar[ModuleType] = _contract_checker()
    operations: ClassVar[dict[str, Any]] = json.loads((CONTRACT_ROOT / "routes.json").read_text())["operations"]
    sources: ClassVar[dict[str, str]] = {path.relative_to(ROOT).as_posix(): path.read_text() for path in checker.ADAPTER_SOURCES}

    def errors(self, sources: dict[str, str] | None = None, awaiting: dict[str, frozenset[str]] | None = None) -> list[str]:
        return self.checker.contract_errors(
            self.operations, sources or self.sources, self.checker.AWAITING_PRODUCER if awaiting is None else awaiting
        )

    def edited(self, old: str, new: str) -> dict[str, str]:
        routing = "mcp_server/tool_routing.py"
        assert old in self.sources[routing]
        return {**self.sources, routing: self.sources[routing].replace(old, new, 1)}

    def test_the_adapter_passes_and_the_promoted_file_is_the_producers(self) -> None:
        assert self.errors() == []
        assert self.checker.main() == 0

    def test_every_query_name_sent_is_found(self) -> None:
        sent = {
            request.path: request.query
            for source in self.sources.items()
            for request in self.checker.adapter_requests(source[1], source[0])
            if request.method == "GET"
        }
        assert sent["/api/search"] == {"q", "types", "media", "country", "limit"}
        assert sent["/api/path"] == {"from_name", "from_type", "to_name", "to_type", "max_depth"}
        assert sent["/api/node/value"] == {"type"}

    def test_a_renamed_query_parameter_fails(self) -> None:
        """Before the check read query names, renaming `q` passed `just contract-check`."""
        errors = self.errors(self.edited('"q": query,', '"query": query,'))

        assert any(error.endswith("search sends query parameter(s) the contract does not declare: query") for error in errors)
        assert "AWAITING_PRODUCER['search'] lists q, which the adapter no longer sends; remove it" in errors

    def test_a_new_query_parameter_fails(self) -> None:
        errors = self.errors(self.edited('{"type": "artist"}', '{"type": "artist", "expand": "all"}'))

        assert any(error.endswith("node sends query parameter(s) the contract does not declare: expand") for error in errors)

    def test_a_name_the_contract_now_declares_must_leave_the_waiting_list(self) -> None:
        awaiting = {**self.checker.AWAITING_PRODUCER, "search": self.checker.AWAITING_PRODUCER["search"] | {"country"}}

        assert self.errors(awaiting=awaiting) == ["AWAITING_PRODUCER['search'] lists country, which the contract now declares; remove it"]

    def test_the_wrong_method_fails(self) -> None:
        errors = self.errors(self.edited('api_get(app_context(ctx), "/api/genre-tree")', 'api_post(app_context(ctx), "/api/genre-tree")'))

        assert any(error.endswith("POST /api/genre-tree but genre_tree is promoted as GET") for error in errors)

    def test_query_names_the_source_does_not_spell_out_fail(self) -> None:
        errors = self.errors(self.edited('"/api/trends", {"name": name, "type": entity_type_lower}', '"/api/trends", dict(name=name)'))

        assert any(error.endswith("cannot read the query names sent to /api/trends; build them as a dict literal") for error in errors)

    def test_an_uncontracted_route_fails(self) -> None:
        errors = self.errors(self.edited('"/api/graph/stats"', '"/api/graph/everything"'))

        assert "uncontracted Catalog API route: /api/graph/everything" in errors

    def test_a_path_parameter_promised_as_path_matches_a_slash(self) -> None:
        assert self.checker.route_pattern("/api/node/{node_id:path}").fullmatch("/api/node/Funk / Soul")
        assert not self.checker.route_pattern("/api/node/{node_id}").fullmatch("/api/node/Funk / Soul")
