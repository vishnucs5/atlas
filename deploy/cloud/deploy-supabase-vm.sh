#!/usr/bin/env bash
# Deploy ATLAS with Supabase PostgreSQL from a checked-out repository on a Linux VM.
set -Eeuo pipefail

fail() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

for command in docker curl stat awk; do
  command -v "$command" >/dev/null 2>&1 || fail "Required command is missing: $command"
done

docker compose version >/dev/null 2>&1 || fail "Docker Compose plugin is required."

script_dir="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
repo_root="$(CDPATH= cd -- "$script_dir/../.." && pwd)"
env_file="${ATLAS_ENV_FILE:-$script_dir/.env.supabase}"
compose_file="$script_dir/docker-compose.supabase.yml"

[[ -f "$env_file" ]] || fail "Create $env_file from .env.supabase.example first."
[[ -f "$compose_file" ]] || fail "Deployment manifest is missing: $compose_file"

# Validate host resources, secret-file permissions, and required configuration
# before starting any containers.
ATLAS_ENV_FILE="$env_file" bash "$script_dir/preflight-vm.sh"

read_env_value() {
  local name="$1"
  local value
  value="$(awk -F= -v key="$name" '$1 == key { sub(/^[^=]*=/, ""); sub(/\r$/, ""); print; exit }' "$env_file")"
  if [[ "$value" == \"*\" && ${#value} -ge 2 ]]; then
    value="${value:1:${#value}-2}"
  elif [[ "$value" == \'*\' && ${#value} -ge 2 ]]; then
    value="${value:1:${#value}-2}"
  fi
  printf '%s' "$value"
}

atlas_domain="$(read_env_value ATLAS_DOMAIN)"
[[ -n "$atlas_domain" ]] || fail "ATLAS_DOMAIN is required in $env_file"

compose=(docker compose --env-file "$env_file" -f "$compose_file")

# Validates every required variable without echoing its value.
"${compose[@]}" config --quiet
"${compose[@]}" up -d --build --remove-orphans

ready_url="https://${atlas_domain}/readyz"
# Allow up to ~180s+ for initial ACME certificate issuance, migrations, and API healthcheck.
for attempt in $(seq 1 90); do
  if curl --fail --silent --show-error --max-time 10 "$ready_url" >/dev/null; then
    printf 'ATLAS is ready at %s\n' "$ready_url"
    exit 0
  fi
  sleep 2
done

printf 'ATLAS did not become ready at %s. Recent API and proxy logs follow.\n' "$ready_url" >&2
"${compose[@]}" logs --tail=200 api caddy >&2
exit 1
