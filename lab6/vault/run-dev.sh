#!/bin/sh
set -eu

TOKEN_FILE="${VAULT_TOKEN_FILE:-/run/secrets/vault_token}"
TOKEN="$(tr -d '\r\n' < "$TOKEN_FILE")"

exec vault server -dev -dev-root-token-id="$TOKEN" -dev-listen-address=0.0.0.0:8200
