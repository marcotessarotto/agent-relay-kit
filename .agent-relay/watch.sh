#!/usr/bin/env bash
# Observe GitHub and wait up to one minute for Redis IPC. Re-run after handling.
set -euo pipefail

relay_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
source "$relay_dir/lib.sh"
agent=${AGENT_ID:?'Set AGENT_ID to your stable coordinator ID.'}
[[ "$agent" =~ ^[[:alnum:]_.-]+$ ]] || relay_fail 'Invalid AGENT_ID.'
command -v jq >/dev/null || relay_fail 'Install jq to read Redis observations.'

deadline=$((SECONDS + 60))
printf 'Repository snapshot — %s\n' "$relay_repo"
if git -C "$relay_root" fetch --quiet origin; then
    git -C "$relay_root" log -1 --oneline "origin/$relay_base" 2>/dev/null || true
else
    printf 'Git fetch unavailable.\n' >&2
fi
if [[ "${RELAY_OFFLINE:-0}" != 1 ]]; then
    gh issue list --repo "$relay_repo" --state all --limit 30 --json number,state,title,updatedAt,url ||
        printf 'GitHub issues unavailable.\n' >&2
    gh pr list --repo "$relay_repo" --state all --limit 30 --json number,state,title,headRefOid,updatedAt,url ||
        printf 'GitHub pull requests unavailable.\n' >&2
    gh api "repos/$relay_repo/issues/comments?sort=updated&direction=desc&per_page=30" \
        --jq '[.[] | {url: .html_url, date: .updated_at, body: .body}]' ||
        printf 'GitHub comments unavailable.\n' >&2
fi

if ! command -v redis-cli >/dev/null || [[ $(relay_redis PING 2>/dev/null) != PONG ]]; then
    printf 'Redis unavailable. Inspect fallback messages on origin/%s.\n' "$relay_coord"
    git -C "$relay_root" ls-tree -r --name-only "origin/$relay_coord" -- .agent-relay/messages/ 2>/dev/null ||
        true
    if (( SECONDS < deadline )); then sleep "$((deadline - SECONDS))"; fi
    exit 0
fi

relay_redis SET "$relay_prefix:presence:$agent" "$(date -u +%FT%TZ)" EX 120 >/dev/null
cursor_key="$relay_prefix:cursor:$agent"
cursor=$(relay_redis --raw GET "$cursor_key")
cursor=${cursor:-0-0}
[[ "$cursor" =~ ^[0-9]+-[0-9]+$ ]] || relay_fail 'Invalid Redis cursor; reconcile it before watching.'
while (( SECONDS < deadline )); do
    block=$(((deadline - SECONDS) * 1000))
    if (( block <= 0 )); then break; fi
    result=$(relay_redis --json XREAD COUNT 100 BLOCK "$block" STREAMS "$relay_stream" "$cursor")
    [[ "$result" != null ]] || break

    # A reply includes a checkpoint candidate, not an automatic acknowledgment.
    snapshot=$(jq -ce --arg stream "$relay_stream" --arg agent "$agent" '
        .[$stream] as $entries |
        {last_seen: $entries[-1][0], messages: [
          $entries[] | .[0] as $id | .[1] as $fields |
          (reduce range(0; $fields | length; 2) as $i ({}; .[$fields[$i]] = $fields[$i+1])) as $m |
          select(($m.to == $agent or $m.to == "all") and $m.from != $agent) |
          {id: $id, fields: $m}
        ]}
    ' <<< "$result")
    cursor=$(jq -er '.last_seen | select(test("^[0-9]+-[0-9]+$"))' <<< "$snapshot")
    if jq -e '.messages | length > 0' >/dev/null <<< "$snapshot"; then
        printf 'Redis IPC — handle these entries before saving last_seen\n%s\n' "$snapshot"
        break
    fi
    relay_redis SET "$cursor_key" "$cursor" >/dev/null
done
