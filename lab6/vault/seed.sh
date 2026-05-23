#!/bin/sh
set -eu

read_value() {
  value_name="$1"
  file_name="${value_name}_FILE"

  eval "value=\${$value_name:-}"
  if [ -n "$value" ]; then
    printf '%s' "$value"
    return 0
  fi

  eval "file_path=\${$file_name:-}"
  if [ -n "$file_path" ]; then
    tr -d '\r\n' < "$file_path"
    return 0
  fi

  return 1
}

: "${VAULT_ADDR:?VAULT_ADDR is required}"
: "${DB_USER:?DB_USER is required}"

VAULT_TOKEN="$(read_value VAULT_TOKEN)" || {
  echo "VAULT_TOKEN or VAULT_TOKEN_FILE is required" >&2
  exit 1
}
export VAULT_TOKEN

DB_PASSWORD="$(read_value DB_PASSWORD)" || {
  echo "DB_PASSWORD or DB_PASSWORD_FILE is required" >&2
  exit 1
}

VAULT_KV_MOUNT="${VAULT_KV_MOUNT:-secret}"
VAULT_SECRET_NAME="${VAULT_SECRET_NAME:-postgres-pinger}"
VAULT_SECRET_PATH="${VAULT_KV_MOUNT%/}/${VAULT_SECRET_NAME#/}"
VAULT_POLICY_NAME="${VAULT_POLICY_NAME:-postgres-pinger-read}"
VAULT_ROLE_NAME="${VAULT_ROLE_NAME:-postgres-pinger}"
APPROLE_OUTPUT_DIR="${APPROLE_OUTPUT_DIR:-/approle}"

until vault status >/dev/null 2>&1; do
  sleep 1
done

vault kv put "$VAULT_SECRET_PATH" username="$DB_USER" password="$DB_PASSWORD"

vault auth enable approle >/dev/null 2>&1 || true

vault policy write "$VAULT_POLICY_NAME" - <<EOF
path "${VAULT_KV_MOUNT%/}/data/${VAULT_SECRET_NAME#/}" {
  capabilities = ["read"]
}
EOF

vault write "auth/approle/role/$VAULT_ROLE_NAME" \
  token_policies="$VAULT_POLICY_NAME" \
  token_ttl=10m \
  token_max_ttl=30m \
  secret_id_ttl=0 \
  secret_id_num_uses=0

role_id="$(vault read -field=role_id "auth/approle/role/$VAULT_ROLE_NAME/role-id")"
secret_id="$(vault write -f -field=secret_id "auth/approle/role/$VAULT_ROLE_NAME/secret-id")"

mkdir -p "$APPROLE_OUTPUT_DIR"
umask 077
printf '%s' "$role_id" > "$APPROLE_OUTPUT_DIR/role_id"
printf '%s' "$secret_id" > "$APPROLE_OUTPUT_DIR/secret_id"
