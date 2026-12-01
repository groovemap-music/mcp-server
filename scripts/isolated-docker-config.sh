#!/usr/bin/env bash
# Write a credential-free Docker client config into the directory given as $1.
#
# build-image.sh points `docker --config` at this directory so the operator's
# credential helper and registry auths never reach the build. Docker finds CLI
# plugins (buildx, compose) only in <config>/cli-plugins and system directories,
# so an isolated config would also hide plugins the operator keeps in their own
# Docker config directory (on a Homebrew Mac, buildx is linked there). The config
# therefore carries exactly one key, cliPluginsExtraDirs, pointing at that
# directory. Docker ignores an extra directory that does not exist, so Linux CI
# (plugins in system directories) is unaffected.
set -euo pipefail

config_dir="${1:?usage: isolated-docker-config.sh <config-dir>}"
operator_config="${DOCKER_CONFIG:-${HOME}/.docker}"
operator_plugins="${operator_config}/cli-plugins"

mkdir -p "${config_dir}"
python3 - "${config_dir}/config.json" "${operator_plugins}" <<'PY'
import json
import sys

config_path, plugins_dir = sys.argv[1], sys.argv[2]
with open(config_path, "w", encoding="utf-8") as handle:
    json.dump({"cliPluginsExtraDirs": [plugins_dir]}, handle)
    handle.write("\n")
PY
