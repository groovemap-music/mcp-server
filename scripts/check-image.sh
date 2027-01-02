#!/usr/bin/env bash
set -euo pipefail

# A bounded wait needs GNU timeout. A stock Mac has none (Homebrew coreutils installs it as
# gtimeout); say so instead of reading a missing tool as the image refusing to start.
if command -v timeout >/dev/null 2>&1; then
  bounded=(timeout 60)
elif command -v gtimeout >/dev/null 2>&1; then
  bounded=(gtimeout 60)
else
  echo "This check needs timeout or gtimeout on PATH; neither was found. On macOS: brew install coreutils." >&2
  exit 2
fi

repo_root="$(git rev-parse --show-toplevel)"
image=mcp-server:local
docker run --rm --entrypoint /app/.venv/bin/python "${image}" \
  -c 'from mcp_server.server import mcp; assert mcp.name == "GrooveMap"'
test "$(docker run --rm --entrypoint /usr/bin/id "${image}" -u):$(docker run --rm --entrypoint /usr/bin/id "${image}" -g)" = "1000:1000"
test "$(docker image inspect "${image}" --format '{{ index .Config.Labels "org.opencontainers.image.title" }}')" = "mcp-server"

# The image binds every interface, so without a bearer token it must refuse to start.
refusal="$("${bounded[@]}" docker run --rm --env OTEL_SDK_DISABLED=true "${image}" 2>&1)" && {
  echo "The image started on a non-loopback bind with no MCP_HTTP_TOKEN." >&2
  exit 1
}
if [[ "${refusal}" != *"must supply a bearer token; refusing to start"* ]]; then
  echo "The image failed without a token, but not with the bearer-token refusal:" >&2
  echo "${refusal}" >&2
  exit 1
fi

# Run the image as published, with its default command and a token mounted the way a
# deployment supplies secrets, and reach it only through a published port: /health must
# answer, requests without the token must get 401, an MCP initialize with it must complete,
# a configured proxy Host must be accepted and a foreign Host refused. The Catalog API is
# never contacted.
container=""
secrets_dir="$(mktemp -d)"
cleanup() {
  if [[ -n "${container}" ]]; then
    docker rm --force "${container}" >/dev/null 2>&1 || true
  fi
  rm -rf "${secrets_dir}"
}
trap cleanup EXIT

MCP_HTTP_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export MCP_HTTP_TOKEN
printf '%s\n' "${MCP_HTTP_TOKEN}" > "${secrets_dir}/mcp_http_token"
# The container runs as uid 1000, which need not own this throwaway check-only token.
chmod 0755 "${secrets_dir}"
chmod 0644 "${secrets_dir}/mcp_http_token"

container="$(docker run --detach \
  --publish 127.0.0.1::8000 \
  --mount "type=bind,source=${secrets_dir}/mcp_http_token,target=/run/secrets/mcp_http_token,readonly" \
  --env MCP_HTTP_TOKEN_FILE=/run/secrets/mcp_http_token \
  --env MCP_ALLOWED_HOSTS=mcp.example.com \
  --env API_BASE_URL=http://127.0.0.1:9 \
  --env OTEL_SDK_DISABLED=true \
  --health-interval 1s --health-start-period 0s \
  "${image}")"
published="$(docker port "${container}" 8000/tcp | sed -n '1p')"
if [[ -z "${published}" ]]; then
  echo "The image's port 8000 was not published." >&2
  exit 1
fi

# The probe reads MCP_HTTP_TOKEN from its environment, so the token stays off the command line.
if ! python3 -I -B "${repo_root}/scripts/probe-http-transport.py" "http://${published}" \
  --wait 60 --allowed-host mcp.example.com --refused-host attacker.example; then
  docker logs "${container}" >&2 || true
  exit 1
fi
container_log="$(docker logs "${container}" 2>&1)"
if [[ "${container_log}" == *"${MCP_HTTP_TOKEN}"* ]]; then
  echo "The container logged its bearer token." >&2
  exit 1
fi

# The image's own HEALTHCHECK must turn the container healthy, not only the probe above.
health=""
for _ in $(seq 1 30); do
  health="$(docker inspect "${container}" --format '{{ .State.Health.Status }}')"
  [[ "${health}" == healthy ]] && break
  sleep 1
done
if [[ "${health}" != healthy ]]; then
  echo "The image's HEALTHCHECK left the container ${health}." >&2
  docker logs "${container}" >&2 || true
  exit 1
fi
echo "Image refuses to start without a token, and with one serves /health and an authenticated MCP initialize through its published port."
