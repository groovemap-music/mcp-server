import importlib.util
from pathlib import Path


_spec = importlib.util.spec_from_file_location("check_sdist", Path(__file__).parent.parent / "scripts" / "check-sdist.py")
check_sdist = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_sdist)


def test_allows_the_package_and_metadata():
    members = ["x-1", "x-1/PKG-INFO", "x-1/LICENSE", "x-1/mcp_server/server.py", "x-1/pyproject.toml"]
    assert check_sdist.violations(members) == []


def test_rejects_private_and_stray_paths():
    members = [
        "x-1/.beads/issues.jsonl",
        "x-1/.bh/state",
        "x-1/.env.local",
        "x-1/.claude/settings.json",
        "x-1/.100x/run",
        "x-1/mcp_server/__pycache__/a.pyc",
        "x-1/notes.txt",
    ]
    assert check_sdist.violations(members) == [m.split("/", 1)[1] for m in members]
