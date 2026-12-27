"""Validate the repository-owned CI, release, and container contracts."""

import importlib.util
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("verify_automation_pin", ROOT / "scripts" / "verify-automation-pin.py")
assert _spec is not None and _spec.loader is not None
pin_verifier = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pin_verifier)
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

# Pins are checked by shape only, so a Dependabot bump to the next release needs no edit here.
# Tag-to-commit verification needs the network and runs in the "Automation pin" job and `just hygiene --fetch`.
ci_pins = pin_verifier.parse_workflow("ci.yml", ci)
release_pins = pin_verifier.parse_workflow("release.yml", release)
assert [p[1] for p in ci_pins] == ["reusable-ci.yml"], ci_pins
assert [p[1] for p in release_pins] == ["reusable-release.yml"], release_pins

require(
    ci,
    "  pull_request:\n",
    "  push:\n    branches: [main]\n",
    "  schedule:\n",
    "  workflow_dispatch:\n",
    "uses: groovemap-music/automation/.github/workflows/reusable-ci.yml@",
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

# The caller-owned "Automation pin" job: a plain runner job beside the reusable one, never routed through it.
require(
    ci,
    "\n  automation-pin:\n    name: Automation pin\n    runs-on: ubuntu-24.04\n    permissions:\n      contents: read\n    steps:\n",
    "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n        with:\n          persist-credentials: false\n",
    "        run: python3 -I -B scripts/verify-automation-pin.py\n",
)
pin_job = ci[ci.index("\n  automation-pin:\n") :]
assert "secrets" not in pin_job and "setup-" not in pin_job, "the Automation pin job takes no secrets and no setup actions"
assert pin_job.count("uses:") == 1, "the Automation pin job's only action is actions/checkout"
assert "automation-pin" not in ci[: ci.index("\n  automation-pin:\n")].split("\njobs:\n")[1], "Automation pin is its own job"

require(
    justfile,
    "source-check: format-check lint docs-check public-docs-check contract-check",
    "uv run ruff format --check .",
    "uv run ruff check .",
    "uv run python scripts/check-docs.py",
    "uv run python scripts/check-contracts.py",
    "uv run python scripts/check-automation.py",
    "secret-scan:\n    gitleaks git --redact --no-banner --log-opts='--full-history --all --diff-merges=separate'\n    gitleaks dir . --redact --no-banner\n",
    "coverage: test",
    "setup:\n    just hygiene --fetch\n    uv sync --dev --frozen\n",
    'check: ci-check secret-scan coverage build install-check license-check (hygiene "--base" "origin/main")\n',
    "hygiene *args:\n    #!/usr/bin/env bash\n    set -euo pipefail\n    set -- {{args}}\n",
    'pin="$(python3 -I -B scripts/verify-automation-pin.py --print-pin reusable-ci.yml)"\n',
    "python3 -I -B scripts/verify-automation-pin.py\n        mkdir -p",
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
    "\npermissions:\n  contents: read\n\njobs:\n  release:\n",
    "  release:\n    permissions:\n      attestations: write\n      contents: write\n      id-token: write\n      packages: write\n    uses: groovemap-music/automation/.github/workflows/reusable-release.yml@",
    "repository-name: mcp-server",
    "release-command: just release-dry-run",
    "publish-image: true",
    "prepare-image-command: just prepare-image",
)
# contents: write is granted to the release calling job only, and the GitHub Release stays off.
assert release.count("contents: write") == 1, "only the release calling job grants contents: write"
assert "publish-github-release" not in release, "publish-github-release stays off"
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
