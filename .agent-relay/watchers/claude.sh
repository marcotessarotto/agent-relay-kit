#!/usr/bin/env bash
# Claude's background-and-restart watcher; shared checks preserve one cursor.
set -euo pipefail
relay_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
[[ ${AGENT_ID:-} == claude-1 ]] || { printf 'Set AGENT_ID=claude-1.\n' >&2; exit 1; }
export RELAY_WATCH_CYCLES=${RELAY_WATCH_CYCLES:-240}
exec bash "$relay_dir/watch.sh"
