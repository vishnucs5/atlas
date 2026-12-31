#!/usr/bin/env bash
# Validate a Linux VM before deploying the ATLAS Supabase cloud stack.
set -Eeuo pipefail

fail() {
  printf 'PREFLIGHT FAILED: %s\n' "$*" >&2
  exit 1
}

warn() {
  printf 'PREFLIGHT WARNING: %s\n' "$*" >&2
}

for command in awk df docker stat uname; do
  command -v "$command" >/dev/null 2>&1 || fail "Required command is missing: $command"
done

docker compose version >/dev/null 2>&1 || fail "Docker Compose plugin is required."

script_dir="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
env_file="${ATLAS_ENV_FILE:-$script_dir/.env.supabase}"
compose_file="$script_dir/docker-compose.supabase.yml"

[[ -f "$env_file" ]] || fail "Create $env_file from .env.supabase.example first."
[[ -f "$compose_file" ]] || fail "Deployment manifest is missing: $compose_file"

permissions="$(stat -c '%a' "$env_file")"
[[ "$permissions" == "600" ]] || fail "Set owner-only permissions first: chmod 600 $env_file"

memory_kib="$(awk '/MemTotal:/ { print $2 }' /proc/meminfo)"
minimum_memory_kib=$((4 * 1024 * 1024))
(( memory_kib >= minimum_memory_kib )) || fail "At least 4 GiB RAM is required; found $((memory_kib / 1024 / 1024)) GiB."

disk_path="$script_dir"
docker_root="$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || true)"
docker_root="${docker_root%$'\r'}"
if [[ -n "$docker_root" && -d "$docker_root" ]]; then
  disk_path="$docker_root"
fi
available_kib="$(df -Pk "$disk_path" | awk 'NR == 2 { print $4 }')"
minimum_disk_kib=$((20 * 1024 * 1024))
(( available_kib >= minimum_disk_kib )) || fail "At least 20 GiB free disk is required at $disk_path; found $((available_kib / 1024 / 1024)) GiB."

architecture="$(uname -m)"
if [[ "$architecture" != "aarch64" && "$architecture" != "arm64" ]]; then
  warn "Architecture is $architecture; Oracle Always Free Ampere A1 uses arm64."
fi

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

for required in ATLAS_DATABASE_URL REDIS_PASSWORD ATLAS_VAULT_ENCRYPTION_KEY \
  ATLAS_API_KEY_ADMIN ATLAS_API_KEY_OPERATOR ATLAS_API_KEY_WORKER \
  ATLAS_API_KEY_VIEWER ATLAS_CORS_ORIGINS ATLAS_DOMAIN OPENROUTER_API_KEY; do
  [[ -n "$(read_env_value "$required")" ]] || fail "$required must be set in $env_file"
done

database_url="$(read_env_value ATLAS_DATABASE_URL)"
if [[ "$database_url" != postgres://* && "$database_url" != postgresql://* ]]; then
  fail "ATLAS_DATABASE_URL must start with postgres:// or postgresql:// in $env_file"
fi

ATLAS_ENV_FILE="$env_file" docker compose --env-file "$env_file" -f "$compose_file" config --quiet

printf 'PREFLIGHT PASSED: %s, %s GiB RAM, %s GiB free disk at %s.\n' \
  "$architecture" "$((memory_kib / 1024 / 1024))" "$((available_kib / 1024 / 1024))" "$disk_path"
printf 'Before deployment, confirm the cloud firewall permits inbound TCP 80 and 443.\n'
