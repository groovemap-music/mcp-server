"""Build the sdist and wheel into a temporary directory; fail on stray sdist members or a typing claim the archives don't back."""

from __future__ import annotations

import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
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


TYPED_CLASSIFIER = "Typing :: Typed"
MARKER = "mcp_server/py.typed"


def typing_violations(classifiers: list[str], sdist_members: list[str], wheel_members: list[str]) -> list[str]:
    """Return problems where the ``Typing :: Typed`` classifier and the shipped ``py.typed`` marker disagree (PEP 561)."""
    claimed = TYPED_CLASSIFIER in classifiers
    in_sdist = any("/".join(Path(n).parts[1:]) == MARKER for n in sdist_members)
    in_wheel = MARKER in wheel_members
    problems = []
    if claimed and not in_sdist:
        problems.append(f"classifier {TYPED_CLASSIFIER!r} is set but the sdist has no {MARKER}")
    if claimed and not in_wheel:
        problems.append(f"classifier {TYPED_CLASSIFIER!r} is set but the wheel has no {MARKER}")
    if not claimed and (in_sdist or in_wheel):
        problems.append(f"{MARKER} is shipped but the classifier {TYPED_CLASSIFIER!r} is not set")
    return problems


def main() -> int:
    classifiers = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"].get("classifiers", [])
    with tempfile.TemporaryDirectory() as out:
        subprocess.run(["uv", "build", "--sdist", "--wheel", "--out-dir", out], check=True, capture_output=True)  # noqa: S603, S607 -- fixed argv, uv from PATH
        (archive,) = Path(out).glob("*.tar.gz")
        with tarfile.open(archive) as tar:
            members = tar.getnames()
        (wheel,) = Path(out).glob("*.whl")
        with zipfile.ZipFile(wheel) as zf:
            wheel_members = zf.namelist()
    bad = violations(members)
    for problem in typing_violations(classifiers, members, wheel_members):
        print(f"ERROR {problem}", file=sys.stderr)
        bad.append(problem)
    for rel in bad:
        print(f"ERROR sdist member outside the allow list: {rel}", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
