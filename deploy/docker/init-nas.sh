#!/usr/bin/env sh
set -eu

DATA_DIR="${POLARIS_DATA_PATH:-.polaris-data}"
WORKSPACE_DIR="${POLARIS_WORKSPACE_PATH:-workspace}"
EXPORT_DIR="${POLARIS_EXPORT_PATH:-exports}"
SECRETS_FILE="${POLARIS_SECRETS_PATH:-runtime-secrets.env}"
CONFIG_EXAMPLE="deploy/docker/config.example.json"
CONFIG_FILE="${DATA_DIR}/config.json"
TOKEN_FILE="${DATA_DIR}/api-token"

generate_token() {
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
  elif command -v openssl >/dev/null 2>&1; then
    openssl rand -base64 36 | tr '+/' '-_' | tr -d '=\r\n'
    printf '\n'
  else
    printf 'Error: python3 or openssl is required to generate %s\n' "$TOKEN_FILE" >&2
    exit 1
  fi
}

mkdir -p "$DATA_DIR" "$WORKSPACE_DIR" "$EXPORT_DIR" "$(dirname "$SECRETS_FILE")"

if [ ! -f "$CONFIG_FILE" ]; then
  if [ ! -f "$CONFIG_EXAMPLE" ]; then
    printf 'Error: %s not found. Run this script from the repository root.\n' "$CONFIG_EXAMPLE" >&2
    exit 1
  fi
  cp "$CONFIG_EXAMPLE" "$CONFIG_FILE"
  printf 'Created %s from %s\n' "$CONFIG_FILE" "$CONFIG_EXAMPLE"
else
  printf 'Kept existing %s\n' "$CONFIG_FILE"
fi

if [ -L "$TOKEN_FILE" ] || [ -L "$SECRETS_FILE" ]; then
  printf 'Error: refusing to write through a symlink for secret files.\n' >&2
  exit 1
fi

umask 077

if [ ! -e "$TOKEN_FILE" ]; then
  TOKEN_VALUE="$(generate_token)"
  printf '%s\n' "$TOKEN_VALUE" > "$TOKEN_FILE"
  unset TOKEN_VALUE
  chmod 600 "$TOKEN_FILE"
  printf 'Created private bearer token file at %s (mode 0600)\n' "$TOKEN_FILE"
else
  chmod 600 "$TOKEN_FILE"
  printf 'Kept existing bearer token file at %s\n' "$TOKEN_FILE"
fi

if [ ! -e "$SECRETS_FILE" ]; then
  : > "$SECRETS_FILE"
  chmod 600 "$SECRETS_FILE"
  printf 'Created empty runtime secrets file at %s (mode 0600)\n' "$SECRETS_FILE"
else
  chmod 600 "$SECRETS_FILE"
  printf 'Kept existing runtime secrets file at %s\n' "$SECRETS_FILE"
fi

cat <<'EOF'

Polaris NAS/Docker state initialized.
Keep .polaris-data (especially journal.sqlite3) on a local filesystem, not SMB/NFS.

Next steps:
  docker compose -f compose.yaml -f deploy/docker/compose.secrets.yaml up -d
  curl -fsS http://127.0.0.1:8765/health
EOF
