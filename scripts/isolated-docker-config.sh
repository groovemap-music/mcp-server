#!/usr/bin/env bash
# Write a credential-free Docker client config into the directory given as $1.
#
# build-image.sh points `docker --config` at this directory so the operator's
# credential helper and registry auths never reach the build. Docker finds CLI
# plugins (buildx, compose) only in <config>/cli-plugins and system directories,
# so an isolated config also hides plugins the operator keeps in their own
# Docker config directory (on a Homebrew Mac, buildx is linked there). Point
# cliPluginsExtraDirs at that directory. When it does not exist (Linux CI, where
# plugins live in system directories) the config stays empty, as before.
set -euo pipefail

config_dir="${1:?usage: isolated-docker-config.sh <config-dir>}"
operator_config="${DOCKER_CONFIG:-${HOME}/.docker}"
operator_plugins="${operator_config}/cli-plugins"

mkdir -p "${config_dir}"
if [[ -d "${operator_plugins}" ]]; then
  python3 - "${config_dir}/config.json" "${operator_plugins}" <<'PY'
import json
import sys

config_path, plugins_dir = sys.argv[1], sys.argv[2]
with open(config_path, "w", encoding="utf-8") as handle:
    json.dump({"cliPluginsExtraDirs": [plugins_dir]}, handle)
    handle.write("\n")
PY
else
  printf '{}\n' >"${config_dir}/config.json"
fi
