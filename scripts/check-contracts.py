"""Verify the promoted Catalog API contract covers every route, method and query name the MCP adapter uses.

The contract is the producer's file, byte for byte (its hash and producer commit are in
`source.json`), so this script only reads it. For each request the adapter makes it checks:

- the path matches a promoted route (`{name}` matches one segment, `{name:path}` any);
- the helper's verb (`api_get`, `api_post`, `api_put`) is the method that route is promoted with;
- every query parameter name it sends is one the route declares in `parameters`, or one listed
  in `AWAITING_PRODUCER` below.

`AWAITING_PRODUCER` holds the names the adapter sends that the producer's contract does not
declare yet. Each is served by the producer at the promoted commit, but nothing on the producer
side promises to keep it, so a rename there would only show up on the wire. The table is kept
exact: an entry the contract already declares, or the adapter no longer sends, is an error, so
it empties as the producer declares the names and a promotion lands. A name in neither place (a
new parameter, or a renamed `q`) fails outright.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONTRACT_ROOT = ROOT / "contracts/catalog-api/mcp-server/v1"
ADAPTER_SOURCES = (ROOT / "mcp_server/catalog_api.py", ROOT / "mcp_server/tool_routing.py")

# Query names the adapter sends that the promoted contract does not declare yet, per operation.
# Emptied by gm-catalog-api-66o8: catalog-api declares these names in its mcp-server routes.json,
# and promoting that file here removes each entry (this script fails until it is removed).
AWAITING_PRODUCER: dict[str, frozenset[str]] = {
    "collaborators": frozenset({"limit"}),
    "node": frozenset({"type"}),
    "path": frozenset({"from_name", "from_type", "to_name", "to_type", "max_depth"}),
    "search": frozenset({"q", "types", "media", "limit"}),
    "trends": frozenset({"name", "type"}),
}

# The adapter's request helpers and the HTTP method each one sends.
HELPER_METHODS = {"api_get": "GET", "api_post": "POST", "api_put": "PUT"}


@dataclass(frozen=True)
class Request:
    """One request the adapter source makes: where it is, its method, path and query names."""

    where: str
    method: str
    path: str
    query: frozenset[str] | None  # None when the names cannot be read from the source


def route_pattern(path: str) -> re.Pattern[str]:
    """Match a concrete request path against a promoted path template."""
    pieces = re.split(r"(\{[^}]+\})", path)
    return re.compile(
        "^" + "".join(("(.+)" if piece.endswith(":path}") else "[^/]+") if piece.startswith("{") else re.escape(piece) for piece in pieces) + "$"
    )


def _literal_path(node: ast.expr) -> str | None:
    """Return a request path written as a string or f-string, with each formatted part as `value`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(part.value if isinstance(part, ast.Constant) and isinstance(part.value, str) else "value" for part in node.values)
    return None


def _dict_keys(node: ast.Dict) -> set[str] | None:
    keys: set[str] = set()
    for key in node.keys:
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            return None
        keys.add(key.value)
    return keys


def _names_bound_to(function: ast.AST, name: str) -> set[str] | None:
    """Collect the keys a function puts into the dict named `name`: its literal and `name["key"] = ...`."""
    keys: set[str] = set()
    found = False
    for node in ast.walk(function):
        targets: list[ast.expr] = []
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        for target in targets:
            if isinstance(target, ast.Name) and target.id == name:
                if not isinstance(value, ast.Dict) or (literal := _dict_keys(value)) is None:
                    return None
                keys |= literal
                found = True
            elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name) and target.value.id == name:
                if not (isinstance(target.slice, ast.Constant) and isinstance(target.slice.value, str)):
                    return None
                keys.add(target.slice.value)
    return keys if found else None


def _query_names(call: ast.Call, function: ast.AST | None) -> frozenset[str] | None:
    """Return the query names an `api_get` call sends, or None when the source does not say."""
    argument = call.args[2] if len(call.args) > 2 else next((keyword.value for keyword in call.keywords if keyword.arg == "params"), None)
    if argument is None or (isinstance(argument, ast.Constant) and argument.value is None):
        return frozenset()
    if isinstance(argument, ast.Dict):
        keys = _dict_keys(argument)
    elif isinstance(argument, ast.Name) and function is not None:
        keys = _names_bound_to(function, argument.id)
    else:
        keys = None
    return frozenset(keys) if keys is not None else None


def adapter_requests(source: str, filename: str) -> list[Request]:
    """List every request the adapter source sends through one of its request helpers."""
    tree = ast.parse(source)
    requests = []
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in HELPER_METHODS and len(node.args) >= 2):
            continue
        path = _literal_path(node.args[1])
        if path is None:
            continue
        # The innermost function holding the call is where its params dict is built.
        enclosing = [function for function in functions if function.lineno <= node.lineno <= (function.end_lineno or function.lineno)]
        function = max(enclosing, key=lambda function: function.lineno, default=None)
        method = HELPER_METHODS[node.func.id]
        query = _query_names(node, function) if method == "GET" else frozenset()
        requests.append(Request(where=f"{filename}:{node.lineno}", method=method, path=path, query=query))
    return requests


def literal_paths(source: str) -> set[str]:
    """Every `/api/` path written in the source, whether or not it reaches a request helper."""
    tree = ast.parse(source)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    used: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(parents.get(node), ast.JoinedStr):
            continue
        path = _literal_path(node) if isinstance(node, ast.expr) else None
        if path is not None and path.startswith("/api/"):
            used.add(path)
    return used


def contract_errors(operations: dict[str, dict[str, object]], sources: dict[str, str], awaiting: dict[str, frozenset[str]]) -> list[str]:
    """Return every way the adapter sources step outside the promoted operations."""
    patterns = {name: route_pattern(str(operation["path"])) for name, operation in operations.items()}
    errors: list[str] = []

    def operation_for(path: str) -> str | None:
        return next((name for name, pattern in patterns.items() if pattern.fullmatch(path)), None)

    paths = set().union(*(literal_paths(source) for source in sources.values()))
    if not paths:
        errors.append("no /api/ route found in the adapter sources")
    errors.extend(f"uncontracted Catalog API route: {path}" for path in sorted(paths) if operation_for(path) is None)

    sent: dict[str, set[str]] = {}
    for filename, source in sources.items():
        for request in adapter_requests(source, filename):
            name = operation_for(request.path)
            if name is None:
                continue  # already reported as an uncontracted route
            promised_method = operations[name]["method"]
            if request.method != promised_method:
                errors.append(f"{request.where}: {request.method} {request.path} but {name} is promoted as {promised_method}")
            if request.query is None:
                errors.append(f"{request.where}: cannot read the query names sent to {request.path}; build them as a dict literal")
                continue
            sent.setdefault(name, set()).update(request.query)
            declared = set(operations[name].get("parameters") or ())  # type: ignore[call-overload]
            undeclared = sorted(request.query - declared - awaiting.get(name, frozenset()))
            if undeclared:
                errors.append(f"{request.where}: {name} sends query parameter(s) the contract does not declare: {', '.join(undeclared)}")

    for name, names in sorted(awaiting.items()):
        if name not in operations:
            errors.append(f"AWAITING_PRODUCER names {name}, which is not a promoted operation")
            continue
        declared = set(operations[name].get("parameters") or ())  # type: ignore[call-overload]
        if already := sorted(names & declared):
            errors.append(f"AWAITING_PRODUCER[{name!r}] lists {', '.join(already)}, which the contract now declares; remove it")
        if unsent := sorted(names - sent.get(name, set())):
            errors.append(f"AWAITING_PRODUCER[{name!r}] lists {', '.join(unsent)}, which the adapter no longer sends; remove it")
    return errors


def main() -> int:
    source = json.loads((CONTRACT_ROOT / "source.json").read_text())
    contract_path = CONTRACT_ROOT / "routes.json"
    contract = json.loads(contract_path.read_text())
    errors = []
    if sha256(contract_path.read_bytes()).hexdigest() != source["contract_sha256"]:
        errors.append("routes.json does not match contract_sha256 in source.json; promote the producer's file unchanged")
    if not source["version"] == contract["version"] == 1:
        errors.append("source.json and routes.json disagree on the contract version")
    if len(source["producer_commit"]) != 40:
        errors.append("source.json producer_commit is not a full commit SHA")
    sources = {path.relative_to(ROOT).as_posix(): path.read_text() for path in ADAPTER_SOURCES}
    errors.extend(contract_errors(contract["operations"], sources, AWAITING_PRODUCER))
    for error in errors:
        print(f"ERROR {error}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
