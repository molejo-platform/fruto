#!/bin/sh
set -eu

case "${MOLEJO_CONSOLE_API_MODE:-kubernetes}" in
    kubernetes)
        configuration=/etc/nginx/molejo/kubernetes.conf
        ;;
    local-http)
        configuration=/etc/nginx/molejo/local-http.conf
        ;;
    *)
        echo "unsupported MOLEJO_CONSOLE_API_MODE" >&2
        exit 1
        ;;
esac

mkdir -p /dev/shm/conf.d
cp "$configuration" /dev/shm/conf.d/default.conf
exec nginx -g 'daemon off;'
