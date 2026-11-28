#!/usr/bin/env bash
set -euo pipefail

if [ "${1:-}" = "mcp" ]; then
    exec /usr/local/bin/fieldcraft-mcp-proxy /opt/fieldcraft/usr/bin/fieldcraft-cli "$@"
fi

exec /opt/fieldcraft/usr/bin/fieldcraft-cli "$@"
