#!/bin/sh
set -eu

: "${PGDATA:=/var/lib/postgresql/data/pgdata}"
: "${POSTGRES_TLS_CERT:?POSTGRES_TLS_CERT is required}"
: "${POSTGRES_TLS_KEY:?POSTGRES_TLS_KEY is required}"

mkdir -p "$PGDATA"
printf '%s\n' "$POSTGRES_TLS_CERT" >"$PGDATA/server.crt"
printf '%s\n' "$POSTGRES_TLS_KEY" >"$PGDATA/server.key"
chmod 600 "$PGDATA/server.key"
unset POSTGRES_TLS_CERT POSTGRES_TLS_KEY

exec docker-entrypoint.sh "$@" \
  -c ssl=on \
  -c "ssl_cert_file=$PGDATA/server.crt" \
  -c "ssl_key_file=$PGDATA/server.key" \
  -c password_encryption=scram-sha-256 \
  -c "unix_socket_directories=$PGDATA"
