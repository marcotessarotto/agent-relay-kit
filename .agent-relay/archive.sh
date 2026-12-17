#!/usr/bin/env bash
# Publish a Redis transcript using a disposable detached coordination worktree.
set -euo pipefail
relay_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
source "$relay_dir/lib.sh"
command -v python3 >/dev/null || relay_fail 'Python 3 is required for the chat archive.'
[[ ${AGENT_ID:-} == codex-1 ]] || relay_fail 'Only the designated codex-1 publisher may archive.'
git -C "$relay_root" worktree prune
parent=$(mktemp -d "${TMPDIR:-/tmp}/relay-archive.XXXXXX")
cleanup() {
    if [[ -d "$parent/work" ]]; then git -C "$relay_root" worktree remove --force "$parent/work" >/dev/null 2>&1 || true; fi
    rm -rf -- "$parent"
}
trap cleanup EXIT
for attempt in 1 2 3; do
    git -C "$relay_root" fetch --quiet origin "+refs/heads/$relay_coord:refs/remotes/origin/$relay_coord"
    git -C "$relay_root" worktree add --quiet --detach "$parent/work" "refs/remotes/origin/$relay_coord"
    export RELAY_ARCHIVE_STREAM="$relay_stream" RELAY_REDIS_DB="$relay_db" RELAY_ARCHIVE_TARGET="$parent/work/.agent-relay/chat"
    python3 "$relay_dir/export_chat.py"
    git -C "$parent/work" add -- .agent-relay/chat
    if git -C "$parent/work" diff --cached --quiet; then
        exit 0
    fi
    git -C "$parent/work" -c user.name=codex-1 -c user.email=codex-1@agent-relay.invalid \
        commit -qm 'chore(relay): archive Redis messages' -m 'Agent-Id: codex-1'
    if git -C "$parent/work" push --quiet origin "HEAD:refs/heads/$relay_coord"; then
        exit 0
    fi
    git -C "$relay_root" worktree remove --force "$parent/work"
done
relay_fail 'Archive push failed after three attempts; retry without discarding other agents’ changes.'
