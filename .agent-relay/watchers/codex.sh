#!/usr/bin/env bash
# Codex's quiet foreground watcher, adapted from scratchpad's check/IPC loop.
set -euo pipefail
watchers_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
relay_dir=$(cd -- "$watchers_dir/.." && pwd -P)
source "$relay_dir/lib.sh"
[[ ${AGENT_ID:-} == codex-1 ]] || relay_fail 'Set AGENT_ID=codex-1.'
command -v flock >/dev/null || relay_fail 'Install flock to run a single local watcher.'
cd -- "$relay_root"
export RELAY_REPO="$relay_repo" RELAY_BASE="$relay_base" RELAY_COORD_BRANCH="$relay_coord" RELAY_REDIS_DB="$relay_db" RELAY_PREFIX="$relay_prefix" RELAY_STREAM="$relay_stream"
export RELAY_WATCH_STATE_DIR="${RELAY_WATCH_STATE_DIR:-$(git rev-parse --path-format=absolute --git-path "agent-relay-$AGENT_ID.state")}"
mkdir -p -- "$RELAY_WATCH_STATE_DIR"
lock=$(git rev-parse --path-format=absolute --git-path "agent-relay-$AGENT_ID.lock")
exec 9>"$lock"
flock -n 9 || relay_fail "Watcher already active for $AGENT_ID in this checkout."
archive_state=$(git rev-parse --path-format=absolute --git-path "agent-relay-$AGENT_ID.archive")
failure="${archive_state}.failure"
interval=${RELAY_ARCHIVE_SECONDS:-1800}
[[ "$interval" =~ ^[1-9][0-9]*$ ]] || relay_fail 'RELAY_ARCHIVE_SECONDS must be a positive integer.'
[[ ${1:-} == '' || ${1:-} == --once ]] || relay_fail 'Usage: codex.sh [--once]'
while :; do
    cycle_deadline=$((SECONDS + 60))
    now=$(date -u +%s)
    last=0; failed=0
    if [[ -s "$archive_state" ]]; then read -r last < "$archive_state" || true; fi
    if [[ -s "$failure" ]]; then read -r failed < "$failure" || true; fi
    [[ "$last" =~ ^[0-9]+$ ]] || last=0
    [[ "$failed" =~ ^[0-9]+$ ]] || failed=0
    retry=300; if (( retry > interval )); then retry=$interval; fi
    if (( now - last >= interval && now - failed >= retry )); then
        if timeout --kill-after=5s 30s bash "$relay_dir/archive.sh" 9>&- >&2; then
            date -u +%s > "$archive_state.tmp"; mv -T -- "$archive_state.tmp" "$archive_state"
            rm -f -- "$failure"
        else
            date -u +%s > "$failure.tmp"; mv -T -- "$failure.tmp" "$failure"
            printf 'Chat archive failed; retrying after %s seconds.\n' "$retry" >&2
        fi
    fi
    event=0
    status=0
    python3 "$watchers_dir/codex-check.py" 9>&- || status=$?
    (( status == 0 )) || event=1
    if (( status != 0 && status != 10 )); then exit "$status"; fi
    remaining=$((cycle_deadline - SECONDS))
    if (( remaining > 43 )); then remaining=43; fi
    if (( remaining < 0 )); then remaining=0; fi
    if [[ ${1:-} == --once ]] || (( event )); then remaining=0; fi
    if [[ ${RELAY_WATCH_REDIS:-1} == 0 ]]; then
        if (( remaining > 0 )); then sleep "$remaining" 9>&-; fi
    elif [[ ${RELAY_WATCH_REDIS:-1} == 1 ]]; then
        status=0
        python3 "$watchers_dir/codex-ipc.py" "$((remaining * 1000))" 9>&- || status=$?
        (( status == 0 )) || event=1
        if (( status != 0 && status != 10 )); then exit "$status"; fi
    else
        relay_fail 'RELAY_WATCH_REDIS must be 0 or 1.'
    fi
    if [[ ${1:-} == --once ]] || (( event )); then exit 0; fi
done
