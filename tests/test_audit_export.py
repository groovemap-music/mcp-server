"""Offline guard: `just audit` exports every third-party pin, and only this repo's own packages are left out.

`pip-audit --require-hashes` refuses the unhashed `-e ./tools/commitizen-rule` line that `uv export`
writes for a local path package, so the audit recipe excludes each local package by name. The
python-libraries packages are git sources with no PyPI advisories, so they are excluded too. Anything
else left out would silently stop being audited. This test derives the expected exclusions from
`[tool.uv.sources]`, so a new local or git source fails `just check` until the recipe names it.
"""

import re
import tomllib
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]


def audit_recipe(justfile: str) -> str:
    """Return the body of the ``audit`` recipe, without its header line."""
    lines = justfile.splitlines()
    start = lines.index("audit:")
    body = []
    for line in lines[start + 1 :]:
        if line and not line.startswith((" ", "\t")):
            break
        body.append(line)
    return "\n".join(body)


def audit_problems(pyproject: dict[str, Any], justfile: str) -> list[str]:
    """Return every reason the audit recipe would not audit exactly the third-party pins."""
    sources = pyproject.get("tool", {}).get("uv", {}).get("sources", {})
    local = {name for name, source in sources.items() if "path" in source}
    git = {name for name, source in sources.items() if "git" in source}
    recipe = audit_recipe(justfile)
    excluded = set(re.findall(r"--no-emit-package\s+(\S+)", recipe))

    # Git sources are excluded because they are not on PyPI and uv exports them without hashes.
    problems = []
    for name in sorted(local - excluded):
        problems.append(f"local package {name} is exported unhashed and not excluded from the audit")
    for name in sorted(git - excluded):
        problems.append(f"git source {name} is not excluded, so its unhashed export breaks the audit")
    for name in sorted(excluded - local - git):
        problems.append(f"{name} is excluded from the audit but is not a local or git source")
    if "--strict" not in recipe or "--require-hashes" not in recipe:
        problems.append("pip-audit must keep --strict and --require-hashes")
    return problems


def test_audit_excludes_exactly_this_repos_local_and_git_packages() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    justfile = (ROOT / "Justfile").read_text(encoding="utf-8")

    assert audit_problems(pyproject, justfile) == []


def test_guard_rejects_a_new_local_package_the_recipe_does_not_exclude() -> None:
    pyproject = {
        "tool": {
            "uv": {
                "sources": {
                    "groovemap-commitizen-rule": {"path": "tools/commitizen-rule", "editable": True},
                    "groovemap-new-tool": {"path": "tools/new-tool", "editable": True},
                    "groovemap-runtime": {"git": "https://example.invalid/r.git", "rev": "abc"},
                    "groovemap-agent-tools": {"git": "https://example.invalid/r.git", "rev": "abc"},
                }
            }
        }
    }
    justfile = (
        "audit:\n"
        "    uv export --frozen --no-emit-package groovemap-runtime --no-emit-package groovemap-agent-tools"
        " --no-emit-package groovemap-commitizen-rule --output-file .build/a.txt >/dev/null\n"
        "    uv run pip-audit --strict --disable-pip --require-hashes --requirement .build/a.txt\n"
        "\n"
        "bump-preview:\n"
        "    uv run python scripts/check_bump_preview.py\n"
    )

    assert audit_problems(pyproject, justfile) == ["local package groovemap-new-tool is exported unhashed and not excluded from the audit"]


def test_guard_rejects_a_recipe_that_drops_the_hash_or_strict_flags() -> None:
    pyproject = {"tool": {"uv": {"sources": {"groovemap-commitizen-rule": {"path": "tools/commitizen-rule"}}}}}
    justfile = (
        "audit:\n"
        "    uv export --frozen --no-emit-package groovemap-commitizen-rule --output-file .build/a.txt\n"
        "    uv run pip-audit --disable-pip --requirement .build/a.txt\n"
    )

    assert audit_problems(pyproject, justfile) == ["pip-audit must keep --strict and --require-hashes"]


def test_guard_rejects_a_recipe_that_does_not_exclude_the_local_package() -> None:
    pyproject = {"tool": {"uv": {"sources": {"groovemap-commitizen-rule": {"path": "tools/commitizen-rule"}}}}}
    justfile = (
        "audit:\n"
        "    uv export --frozen --output-file .build/a.txt\n"
        "    uv run pip-audit --strict --disable-pip --require-hashes --requirement .build/a.txt\n"
    )

    assert audit_problems(pyproject, justfile) == ["local package groovemap-commitizen-rule is exported unhashed and not excluded from the audit"]
