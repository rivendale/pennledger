#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
HOST="${PENNLEDGER_HOST:-127.0.0.1}"
PORT="${PENNLEDGER_PORT:-8770}"
echo "Starting PennLedger (loopback-only) at http://${HOST}:${PORT}"
echo "Data directory: ${PENNLEDGER_DATA_DIR:-$HOME/pennledger-data}"
if [ -x "$ROOT/.venv/bin/python" ]; then
  exec "$ROOT/.venv/bin/python" -m pennledger.cli serve --host "$HOST" --port "$PORT"
fi
exec python3 -m pennledger.cli serve --host "$HOST" --port "$PORT"
