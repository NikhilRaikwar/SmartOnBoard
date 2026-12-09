#!/bin/sh
set -eu
mkdir -p /app/.smartonboard_cache
chown -R appuser:appuser /app/.smartonboard_cache 2>/dev/null || true
if [ "$(id -u)" = "0" ]; then
  exec runuser -u appuser -- "$@"
fi
exec "$@"
