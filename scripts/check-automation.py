"""Validate the repository-owned CI, release, and container contracts."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CI_AUTOMATION_REVISION = "233a6a1d2c29f8c8fe6a7c36b19dc385936a044c"
RELEASE_AUTOMATION_REVISION = "233a6a1d2c29f8c8fe6a7c36b19dc385936a044c"
PYTHON_LIBRARIES_REVISION = "a81314453ac6d72870d415567d0fac330e5a9278"


def require(text: str, *fragments: str) -> None:
    for fragment in fragments:
        assert fragment in text, f"required automation contract fragment is absent: {fragment}"


workflow_directory = ROOT / ".github" / "workflows"
workflow_files = sorted(path.name for path in workflow_directory.iterdir() if path.suffix in {".yml", ".yaml"})
assert workflow_files == ["ci.yml", "release.yml"], workflow_files

ci = (workflow_directory / "ci.yml").read_text(encoding="utf-8")
release = (workflow_directory / "release.yml").read_text(encoding="utf-8")
dependabot = (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
justfile = (ROOT / "Justfile").read_text(encoding="utf-8")

require(
    ci,
    "  pull_request:\n",
    "  push:\n    branches: [main]\n",
    "  schedule:\n",
    "  workflow_dispatch:\n",
    f"uses: groovemap-music/automation/.github/workflows/reusable-ci.yml@{CI_AUTOMATION_REVISION}",
    "language: python",
    "check-command: just ci-check",
    "coverage-command: just coverage",
    "audit-command: just audit",
    "license-command: just license-check",
    "secret-scan-command: just secret-scan",
    "package-command: just build",
    "install-command: just install-check",
    "image-command: just image",
    "upload-codecov: true",
    "CODECOV_TOKEN: ${{ secrets.CODECOV_TOKEN }}",
)

require(
    justfile,
    "source-check: format-check lint docs-check contract-check",
    "uv run ruff format --check .",
    "uv run ruff check .",
    "uv run python scripts/check-docs.py",
    "uv run python scripts/check-contracts.py",
    "uv run python scripts/check-automation.py",
    "secret-scan:\n",
    "coverage: test",
    "setup:\n    just hygiene --fetch\n    uv sync --dev --frozen\n",
    'check: ci-check secret-scan coverage build install-check license-check (hygiene "--base" "origin/main")\n',
    # The recipe is automation's documented "Run publication hygiene locally" recipe, copied unchanged.
    "hygiene *args:\n    #!/usr/bin/env bash\n    set -euo pipefail\n    set -- {{args}}\n",
    'pin="$(cat .github/workflows/*.yml | sed -nE ',
    'exec python3 -I -B "$script" "$@"\n',
    "audit:\n",
    # Audit the hashed lock export, so a stale local .venv can neither hide nor invent findings.
    "uv export --frozen --all-groups --no-emit-project ",
    "uv run pip-audit --strict --disable-pip --require-hashes --requirement .build/audit-requirements.txt\n",
    "image: prepare-image",
    "install-check: build",
    "license-check:\n",
    "release-dry-run: check prepare-image",
)
assert "uvx --from ruff" not in justfile
assert "\nsecurity:\n" not in justfile

require(
    release,
    '  push:\n    tags: ["v*"]\n',
    "  attestations: write",
    "  id-token: write",
    "  packages: write",
    f"uses: groovemap-music/automation/.github/workflows/reusable-release.yml@{RELEASE_AUTOMATION_REVISION}",
    "repository-name: mcp-server",
    "release-command: just release-dry-run",
    "publish-image: true",
    "prepare-image-command: just prepare-image",
)
# Every image-publishing job releases one index for both native platforms.
assert release.count("      platforms: linux/amd64,linux/arm64\n") == release.count("      publish-image: true\n"), (
    "every image-publishing release job must set platforms: linux/amd64,linux/arm64"
)

for workflow in (ci, release):
    folded = workflow.casefold()
    for forbidden in (
        "@main",
        "github.actor",
        "dependabot[bot]",
        "renovate",
        "claude",
        "requires-private-library",
        "private-library-client-id",
        "private-library-revision",
        "private_library_private_key",
        "groovemap_ci_app_client_id",
        "groovemap_ci_app_private_key",
    ):
        assert forbidden not in folded, f"forbidden workflow exception or mutable reference: {forbidden}"

pyproject = (ROOT / "pyproject.toml").read_text()
assert "https://github.com/groovemap-music/python-libraries.git" in pyproject
assert PYTHON_LIBRARIES_REVISION in pyproject

require(
    dependabot,
    "package-ecosystem: github-actions",
    "package-ecosystem: uv",
    "package-ecosystem: docker",
    "labels: [dependencies, github-actions]",
    "labels: [dependencies, docker]",
)
assert "renovate" not in dependabot.casefold()

require(
    dockerfile,
    'org.opencontainers.image.title="mcp-server"',
    'org.opencontainers.image.source="https://github.com/groovemap-music/mcp-server"',
    'org.opencontainers.image.licenses="MIT"',
    "USER 1000:1000",
    'ENTRYPOINT ["/app/.venv/bin/groovemap-mcp"]',
    'CMD ["--transport", "streamable-http"]',
    "MCP_HOST=0.0.0.0",
    "HEALTHCHECK ",
    "/health",
)

print("CI, release, Dependabot, and mcp-server image contracts are valid.")
