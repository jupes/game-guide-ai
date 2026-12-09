#!/usr/bin/env bash
# Build + start the full stack, then print a clickable link once it's healthy.
set -euo pipefail
cd "$(dirname "$0")/.."

# Compose interpolates variables but cannot run Git. Check for a local .git
# directory or worktree file so an archive never inherits a parent repo's SHA.
if [[ -z "${SERVICE_VERSION:-}" && -e .git ]]; then
  SERVICE_VERSION="$(git rev-parse --short HEAD 2>/dev/null || printf unknown)"
  export SERVICE_VERSION
fi

docker compose up --build -d --wait

ui_port="$(docker compose port ui 80 2>/dev/null | cut -d: -f2)"
ui_port="${ui_port:-5173}"

echo ""
echo "Aetheril is up:"
echo "  UI:      http://localhost:${ui_port}"
echo "  Service: http://localhost:8000/healthz (API docs at /docs only with RAG_API_DOCS_ENABLED=1)"
