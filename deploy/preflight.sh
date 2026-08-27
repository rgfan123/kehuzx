#!/bin/sh
set -eu

required_values="
KEHUZX_POSTGRES_PASSWORD
KEHUZX_RUNTIME_DB_PASSWORD
KEHUZX_SECRET_KEY
KEHUZX_MCP_READ_TOKEN
KEHUZX_MCP_FOLLOWUP_READ_TOKEN
KEHUZX_MCP_WRITE_TOKEN
KEHUZX_MCP_APPROVAL_SIGNING_KEY
"

for name in $required_values; do
  eval "value=\${$name:-}"
  case "$value" in
    ""|replace_*) echo "$name is not safely configured" >&2; exit 1 ;;
  esac
  if [ "${#value}" -lt 32 ]; then
    echo "$name must contain at least 32 characters" >&2
    exit 1
  fi
done

for name in KEHUZX_POSTGRES_USER KEHUZX_RUNTIME_DB_USER; do
  eval "value=\${$name:-}"
  case "$value" in
    ""|replace_*|*[!A-Za-z0-9_]*) echo "$name is invalid" >&2; exit 1 ;;
  esac
done

if [ "$KEHUZX_POSTGRES_USER" = "$KEHUZX_RUNTIME_DB_USER" ]; then
  echo "database owner and runtime users must be distinct" >&2
  exit 1
fi

seen="|"
for name in $required_values; do
  eval "value=\${$name}"
  case "$seen" in
    *"|$value|"*) echo "deployment secrets must be distinct" >&2; exit 1 ;;
  esac
  seen="$seen$value|"
done

case "$KEHUZX_RELEASE_SHA" in
  ""|*[!0-9a-f]*) echo "KEHUZX_RELEASE_SHA must be a lowercase git commit" >&2; exit 1 ;;
esac
if [ "${#KEHUZX_RELEASE_SHA}" -lt 7 ] || [ "${#KEHUZX_RELEASE_SHA}" -gt 40 ]; then
  echo "KEHUZX_RELEASE_SHA must be 7 to 40 hexadecimal characters" >&2
  exit 1
fi

echo "Kehuzx deployment preflight passed"
