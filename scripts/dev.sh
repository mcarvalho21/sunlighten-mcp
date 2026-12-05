#!/usr/bin/env bash
# Local dev: MOCK Sunlighten on :9900 + the connector on :8080. Never touches the real Sunlighten.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -d .venv ] || { python3 -m venv .venv && .venv/bin/pip install -q -e '.[test]'; }
mkdir -p data && chmod 700 data
if [ ! -f data/dev.env ]; then
  ( umask 077; .venv/bin/sunlighten-admin gen-master-key --kid dev1 2>/dev/null > data/dev.env )
fi
set -a; . data/dev.env; set +a
export SH_BASE_URL="${SH_BASE_URL:-http://localhost:8080}" SH_DATA_DIR=./data PORT="${PORT:-8080}"
export SUNLIGHTEN_AUTH_URL=http://127.0.0.1:9900/auth SUNLIGHTEN_API_URL=http://127.0.0.1:9900/api
export SUNLIGHTEN_GQL_URL=http://127.0.0.1:9900/gql/v1/graphql SUNLIGHTEN_MQTT_URL=ws://127.0.0.1:9900/mqtt
.venv/bin/sunlighten-admin invite add alice@example.com --note "mock user (Google)"
.venv/bin/sunlighten-admin invite add bob@example.com --note "mock user (password: bob-dev-password)"
.venv/bin/python -m sunlighten_hosted.devmock --port 9900 & MOCK=$!
trap 'kill $MOCK 2>/dev/null || true' EXIT
echo "Connector: $SH_BASE_URL/mcp   (add it to an MCP client; sign in on the consent page)"
echo "Mock Google sign-in link for alice: http://127.0.0.1:9900/auth/google?email=alice@example.com"
exec .venv/bin/python -m sunlighten_hosted
