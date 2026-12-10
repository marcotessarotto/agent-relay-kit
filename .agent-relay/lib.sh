#!/usr/bin/env bash
# Common repository and Redis settings. Caller sets relay_dir before sourcing.

relay_fail() {
    printf 'Agent Relay: %s\n' "$*" >&2
    exit 1
}

relay_repository() {
    local remote
    remote=$(git -C "$1" remote get-url origin 2>/dev/null) || return 1
    case "$remote" in
        https://github.com/*) remote=${remote#https://github.com/} ;;
        ssh://git@github.com/*) remote=${remote#ssh://git@github.com/} ;;
        git@github.com:*) remote=${remote#git@github.com:} ;;
        *) return 1 ;;
    esac
    remote=${remote%/}
    printf '%s\n' "${remote%.git}"
}

relay_root=$(git -C "$relay_dir" rev-parse --show-toplevel) ||
    relay_fail 'The overlay must be inside a Git checkout.'
relay_repo=${RELAY_REPO:-$(relay_repository "$relay_root" || true)}
[[ "$relay_repo" =~ ^[[:alnum:]-]+/[[:alnum:]_.-]+$ ]] ||
    relay_fail 'Set RELAY_REPO to the GitHub owner/repository slug.'
relay_repo=${relay_repo,,}
relay_base=${RELAY_BASE:-$(git -C "$relay_root" symbolic-ref --quiet --short refs/remotes/origin/HEAD || true)}
relay_base=${relay_base#origin/}
relay_base=${relay_base:-main}
relay_coord=${RELAY_COORD_BRANCH:-agent-relay-state}
relay_db=${RELAY_REDIS_DB:-5}
[[ "$relay_db" =~ ^[0-9]+$ ]] || relay_fail 'RELAY_REDIS_DB must be numeric.'
git check-ref-format "refs/heads/$relay_base" >/dev/null || relay_fail 'Invalid base branch.'
git check-ref-format "refs/heads/$relay_coord" >/dev/null || relay_fail 'Invalid coordination branch.'
[[ "$relay_base" != "$relay_coord" ]] || relay_fail 'Use a separate coordination branch.'
relay_prefix="agent-relay:v1:$relay_repo"
relay_stream="$relay_prefix:messages"

relay_redis() {
    redis-cli -n "$relay_db" "$@"
}
