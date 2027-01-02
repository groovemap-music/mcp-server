#!/usr/bin/env bash
set -euo pipefail
expected="a81314453ac6d72870d415567d0fac330e5a9278"
library_repo="${GROOVEMAP_LIBRARIES_REPO:-../python-libraries}"
library_checkout=

library_is_valid() {
  [[ "$(git -C "${library_repo}" rev-parse --is-inside-work-tree 2>/dev/null)" = "true" ]] &&
    [[ "$(git -C "${library_repo}" rev-parse HEAD)" = "${expected}" ]] &&
    [[ -z "$(git -C "${library_repo}" status --short)" ]]
}

if ! library_is_valid; then
  if [[ -n "${GROOVEMAP_LIBRARIES_REPO:-}" ]]; then
    echo "GROOVEMAP_LIBRARIES_REPO must be a clean checkout at ${expected}." >&2
    exit 2
  fi
  # The checkout is deleted on exit, so make it a directory this script just created and named,
  # wherever TMPDIR points, and delete only a directory with that name.
  library_checkout="$(mktemp -d "${TMPDIR:-/tmp}/groovemap-libraries.XXXXXX")"
  case "${library_checkout##*/}" in
  groovemap-libraries.??????) ;;
  *)
    echo "Unexpected temporary checkout path: ${library_checkout}" >&2
    exit 2
    ;;
  esac
  trap 'rm -rf -- "${library_checkout}"' EXIT
  library_repo="${library_checkout}/python-libraries"
  git clone --quiet --filter=blob:none --no-checkout \
    https://github.com/groovemap-music/python-libraries.git "${library_repo}"
  git -C "${library_repo}" checkout --quiet "${expected}"
fi

mkdir -p .build/libraries
find .build/libraries -type f -name '*.whl' -delete
uv build --wheel --out-dir .build/libraries "${library_repo}"
uv build --wheel --out-dir .build/libraries "${library_repo}/agent-tools"
uv export \
  --frozen \
  --no-dev \
  --no-emit-project \
  --no-emit-package groovemap-runtime \
  --no-emit-package groovemap-agent-tools \
  --output-file .build/requirements.txt \
  >/dev/null
