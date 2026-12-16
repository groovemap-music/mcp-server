set shell := ["bash", "-euo", "pipefail", "-c"]

default:
    @just --list

setup:
    just hygiene --fetch
    uv sync --dev --frozen

source-check: format-check lint docs-check contract-check

format-check:
    uv run ruff format --check .

lint:
    uv run ruff check .

docs-check:
    uv run python scripts/check-docs.py

contract-check:
    uv run python scripts/check-contracts.py

secret-scan:
    gitleaks git --redact --no-banner
    gitleaks dir . --redact --no-banner

automation-check:
    actionlint .github/workflows/*.yml
    uv run python scripts/check-automation.py

# CI's required publication-hygiene step, at the revision this repository pins reusable-ci.yml to.
hygiene *args:
    #!/usr/bin/env bash
    set -euo pipefail
    set -- {{args}}
    pin="$(cat .github/workflows/*.yml | sed -nE 's#^[[:space:]]*(-[[:space:]]+)?uses:[[:space:]]*groovemap-music/automation/\.github/workflows/reusable-ci\.yml@([^[:space:]]+).*#\2#p' | sort -u)"
    if [[ ! "$pin" =~ ^[0-9a-f]{40}$ ]]; then
      echo "ERROR .github/workflows/*.yml must pin reusable-ci.yml to exactly one full commit SHA" >&2
      exit 2
    fi
    cache="$(git rev-parse --git-common-dir)/publication-hygiene"
    script="$cache/$pin.py"
    if [[ "${1:-}" == --fetch ]]; then
      if [[ ! -s "$script" ]]; then
        mkdir -p "$cache"
        work="$(mktemp -d "$cache/fetch.XXXXXX")"
        trap 'rm -rf "$work"' EXIT
        git init --quiet --bare "$work/source"
        git --git-dir="$work/source" fetch --quiet --depth=1 --no-tags https://github.com/groovemap-music/automation.git "$pin"
        git --git-dir="$work/source" show "$pin:scripts/publication-hygiene.py" > "$work/script.py"
        mv "$work/script.py" "$script"
      fi
      exit 0
    fi
    if [[ ! -s "$script" ]]; then
      echo "ERROR publication hygiene for $pin is not fetched; run: just hygiene --fetch" >&2
      exit 2
    fi
    exec python3 -I -B "$script" "$@"

ci-check: source-check typecheck protocol-check automation-check bump-preview

check: ci-check secret-scan coverage build install-check license-check (hygiene "--base" "origin/main")

format:
    uv run ruff format .
    uv run ruff check --fix .

typecheck:
    uv run mypy

test:
    uv run pytest --cov=mcp_server --cov-report=term-missing --cov-report=xml

coverage: test

# First-answer smoke test: initialize, then get_graph_stats, against API_BASE_URL.
smoke:
    uv run python scripts/smoke.py

protocol-check:
    uv run pytest tests/test_mcp_tools_regression.py tests/test_contract.py tests/test_tool_safety.py

build:
    uv build --out-dir dist --clear

prepare-library-wheels:
    bash scripts/prepare-library-wheels.sh

prepare-image: build prepare-library-wheels

image: prepare-image
    bash scripts/build-image.sh
    bash scripts/check-image.sh

install-check: build
    bash scripts/install-check.sh

license-check:
    uv run python scripts/check-license.py
    uv run pip-licenses --fail-on "GPL-2.0-only;GPL-3.0-only;AGPL-3.0-only"

# Audit the exact locked set (every group) that CI installs and the image ships, not whatever an older
# local .venv still holds. The git-sourced first-party libraries are not on PyPI, so they have no advisories to read.
audit:
    mkdir -p .build
    uv export --frozen --all-groups --no-emit-project --no-emit-package groovemap-runtime --no-emit-package groovemap-agent-tools --output-file .build/audit-requirements.txt >/dev/null
    uv run pip-audit --strict --disable-pip --require-hashes --requirement .build/audit-requirements.txt

bump-preview:
    uv run python scripts/check_bump_preview.py

# Update local version metadata and changelog only; do not commit, tag, push, or publish.
# The wrapper keeps a hand-written `## Unreleased` section as `### Release notes` under the new version.
bump:
    uv run python scripts/bump_keeping_release_notes.py
    uv lock

release-dry-run: check prepare-image
    bash scripts/release-dry-run.sh

history-rehearsal source-repository output-directory:
    PLANNING_ARCHIVE_REPO="${PLANNING_ARCHIVE_REPO}" bash scripts/rehearse-history-sanitization.sh "{{source-repository}}" "{{output-directory}}"
