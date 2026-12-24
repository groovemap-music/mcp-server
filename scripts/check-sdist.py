"""Build the sdist into a temporary directory and fail if it holds anything outside the allow list."""

from __future__ import annotations

import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path


ALLOWED_FILES = {"PKG-INFO", "pyproject.toml", "README.md", "LICENSE", "CHANGELOG.md", ".gitignore"}
ALLOWED_DIRS = {"mcp_server"}
FORBIDDEN = re.compile(
    r"(^|/)(\.beads|\.bh|\.claude|\.100x|\.git|\.venv|\.build|\.pytest_cache|\.mypy_cache|\.ruff_cache|__pycache__|worktrees?|dist|\.env[^/]*)(/|$)"
)


def violations(members: list[str]) -> list[str]:
    """Return the member names (leading ``<name>-<version>/`` stripped) that are not allowed."""
    bad = []
    for name in members:
        parts = Path(name).parts
        rel = "/".join(parts[1:])
        if not rel:
            continue
        if FORBIDDEN.search(rel) or not (rel in ALLOWED_FILES or parts[1] in ALLOWED_DIRS):
            bad.append(rel)
    return bad


def main() -> int:
    with tempfile.TemporaryDirectory() as out:
        subprocess.run(["uv", "build", "--sdist", "--out-dir", out], check=True, capture_output=True)  # noqa: S603, S607 -- fixed argv, uv from PATH
        (archive,) = Path(out).glob("*.tar.gz")
        with tarfile.open(archive) as tar:
            members = tar.getnames()
    bad = violations(members)
    for rel in bad:
        print(f"ERROR sdist member outside the allow list: {rel}", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
