#!/usr/bin/env bash
# Observe new repository activity and wait for addressed Redis messages.
set -euo pipefail

relay_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
source "$relay_dir/lib.sh"
agent=${AGENT_ID:?'Set AGENT_ID to your stable coordinator ID.'}
[[ "$agent" =~ ^[[:alnum:]_.-]+$ ]] || relay_fail 'Invalid AGENT_ID.'
command -v jq >/dev/null || relay_fail 'Install jq to read observations.'
command -v flock >/dev/null || relay_fail 'Install flock to run a single local watcher.'
watch_lock=$(git -C "$relay_root" rev-parse --path-format=absolute --git-path "agent-relay-$agent.lock")
exec 9>"$watch_lock"
flock -n 9 || relay_fail "Watcher already active for $agent in this checkout."

state=$(git -C "$relay_root" rev-parse --path-format=absolute --git-path "agent-relay-$agent.watch")
redis_outage="${state}.redis-unavailable"
archive_state=$(git -C "$relay_root" rev-parse --path-format=absolute --git-path "agent-relay-$agent.archive")
archive_failure="${archive_state}.failure"
archive_interval=${RELAY_ARCHIVE_SECONDS:-1800}
[[ "$archive_interval" =~ ^[1-9][0-9]*$ ]] || relay_fail 'RELAY_ARCHIVE_SECONDS must be a positive integer.'
cursor_key="$relay_prefix:cursor:$agent"
limit=${RELAY_WATCH_CYCLES:-10}
check_interval=${RELAY_WATCH_INTERVAL:-60}
# RELAY_WATCH_REDIS=0: don't read the Redis stream or write the cursor (use it
# when the MCP server is this agent's reader); git and GitHub checks still run.
watch_redis=${RELAY_WATCH_REDIS:-1}
[[ "$watch_redis" == 0 || "$watch_redis" == 1 ]] || relay_fail 'RELAY_WATCH_REDIS must be 0 or 1.'
[[ "$limit" =~ ^[1-9][0-9]*$ ]] && (( limit <= 240 )) || relay_fail 'RELAY_WATCH_CYCLES must be 1–240.'
[[ "$check_interval" =~ ^[1-9][0-9]*$ ]] && (( check_interval <= 60 )) || relay_fail 'RELAY_WATCH_INTERVAL must be 1–60 seconds.'

github_updates() {
    local since=$1 pulls
    timeout 10s gh api --paginate --slurp \
        "repos/$relay_repo/issues?state=all&since=$since&per_page=100" |
        jq -c '.[][] | select(.pull_request == null) | {kind: "issue", number, title, state, url: .html_url}' ||
        return 1
    timeout 10s gh api --paginate --slurp \
        "repos/$relay_repo/issues/comments?since=$since&per_page=100" |
        jq -c --arg agent "$agent" '.[][] | select((.body // "") as $body | ["[" + $agent + "]", "[Review by " + $agent + "]", "[CLAIMED by " + $agent + "]"] | any(. as $tag | $body | startswith($tag)) | not) | {kind: "comment", url: .html_url, date: .updated_at}' ||
        return 1
    timeout 10s gh api --paginate --slurp \
        "repos/$relay_repo/pulls/comments?since=$since&per_page=100" |
        jq -c --arg agent "$agent" '.[][] | select((.body // "") as $body | ["[" + $agent + "]", "[Review by " + $agent + "]", "[CLAIMED by " + $agent + "]"] | any(. as $tag | $body | startswith($tag)) | not) | {kind: "inline review comment", url: .html_url, date: .updated_at}' ||
        return 1
    pulls=$(timeout 10s gh api graphql -f owner="${relay_repo%/*}" -f name="${relay_repo#*/}" -f query='
      query($owner: String!, $name: String!) {
        repository(owner: $owner, name: $name) {
          pullRequests(first: 30, orderBy: {field: UPDATED_AT, direction: DESC}) {
            nodes {
              number title state url updatedAt headRefOid
              reviews(last: 10) { nodes { submittedAt state url body } }
            }
          }
        }
      }') || return 1
    jq -ce --arg since "$since" --arg agent "$agent" '
      .data.repository.pullRequests.nodes
      | [
          (.[] | select(.updatedAt > $since) |
            {kind: "pull request", number, title, state, url, head: .headRefOid}),
          (.[] | .number as $pr | .reviews.nodes[] |
            select(.submittedAt != null and .submittedAt > $since) |
            select((.body // "") as $body | ["[" + $agent + "]", "[Review by " + $agent + "]", "[CLAIMED by " + $agent + "]"] | any(. as $tag | $body | startswith($tag)) | not) |
            {kind: "review", number: $pr, state, url, date: .submittedAt})
        ]
    ' <<< "$pulls" | jq -c '.[]'
}

repository_updates() {
    local since previous_base='' previous_coord='' cutoff base coord notes='' temporary paths path significant
    since=$(date -u -d '1 minute ago' +%FT%TZ)
    if [[ -s "$state" ]]; then
        read -r since previous_base previous_coord < "$state"
    fi
    # Leave a one-second overlap for events that share the observation timestamp.
    cutoff=$(date -u -d '1 second ago' +%FT%TZ)
    timeout 10s git -C "$relay_root" fetch --quiet origin || return 1
    base=$(git -C "$relay_root" rev-parse --verify "origin/$relay_base" 2>/dev/null || printf '%s' '-')
    coord=$(git -C "$relay_root" rev-parse --verify "origin/$relay_coord" 2>/dev/null || printf '%s' '-')
    if [[ "${RELAY_OFFLINE:-0}" != 1 ]]; then
        notes=$(github_updates "$since") || return 1
    else
        cutoff=$since
    fi
    if [[ -n "$previous_base" && "$base" != "$previous_base" ]]; then
        printf 'Base branch changed: %s %s\n' "$relay_base" "$base"
    fi
    if [[ -n "$previous_coord" && "$coord" != "$previous_coord" ]]; then
        significant=0
        if [[ "$previous_coord" == '-' || "$coord" == '-' ]] ||
            ! paths=$(timeout 10s git -C "$relay_root" diff --name-only "$previous_coord" "$coord"); then
            significant=1
        else
            while IFS= read -r path; do
                [[ -z "$path" || "$path" == .agent-relay/chat/* || "$path" == .agent-relay/agents/* ]] || significant=1
            done <<< "$paths"
        fi
        if (( significant )); then printf 'Coordination branch changed: %s %s\n' "$relay_coord" "$coord"; fi
    fi
    if [[ -n "$notes" ]]; then printf '%s\n' "$notes"; fi
    temporary=$(mktemp "$state.XXXXXX") || return 1
    printf '%s %s %s\n' "$cutoff" "$base" "$coord" > "$temporary" || return 1
    mv -T -- "$temporary" "$state"
}

wait_for_redis() {
    local cursor block result snapshot nonblocking=${1:-0} batches=0
    local -a read_options
    cursor=$(relay_redis -e --raw GET "$cursor_key") || return 1
    cursor=${cursor:-0-0}
    [[ "$cursor" =~ ^[0-9]+-[0-9]+$ ]] || relay_fail 'Invalid Redis cursor; reconcile it before watching.'
    while (( SECONDS < deadline )) || [[ "$nonblocking" == 1 ]]; do
        block=$(((deadline - SECONDS) * 1000))
        if [[ "$nonblocking" == 0 ]] && (( block <= 0 )); then break; fi
        read_options=()
        if [[ "$nonblocking" == 0 ]]; then read_options=(BLOCK "$block"); fi
        result=$(relay_redis -e --json XREAD COUNT 100 "${read_options[@]}" STREAMS "$relay_stream" "$cursor") ||
            return 1
        [[ "$result" != null ]] || break

        snapshot=$(jq -ce --arg stream "$relay_stream" --arg agent "$agent" '
            .[$stream] as $entries |
            {last_seen: $entries[-1][0], messages: [
              $entries[] | .[0] as $id | .[1] as $fields |
              (reduce range(0; $fields | length; 2) as $i ({}; .[$fields[$i]] = $fields[$i+1])) as $m |
              select(($m.to == $agent or $m.to == "all") and $m.from != $agent) |
              {id: $id, fields: $m}
            ]}
        ' <<< "$result") || return 1
        cursor=$(jq -er '.last_seen | select(test("^[0-9]+-[0-9]+$"))' <<< "$snapshot") || return 1
        if jq -e '.messages | length > 0' >/dev/null <<< "$snapshot"; then
            printf '%s\n' "$snapshot"
            break
        fi
        relay_redis -e SET "$cursor_key" "$cursor" >/dev/null || return 1
        if [[ "$nonblocking" == 1 ]]; then
            batches=$((batches + 1))
            if (( batches >= 10 )); then
                jq -cn --arg id "$cursor" '{last_seen: $id, messages: [], more: true}'
                break
            fi
        fi
    done
}

coord_warned=0
for ((cycle = 0; cycle < limit; cycle++)); do
    deadline=$((SECONDS + check_interval))
    if [[ "$agent" == codex-1 ]]; then
        last_archive=0
        if [[ -s "$archive_state" ]]; then read -r last_archive < "$archive_state" || true; fi
        [[ "$last_archive" =~ ^[0-9]+$ ]] || last_archive=0
        now=$(date -u +%s)
        last_failure=0
        if [[ -s "$archive_failure" ]]; then read -r last_failure < "$archive_failure" || true; fi
        [[ "$last_failure" =~ ^[0-9]+$ ]] || last_failure=0
        retry_delay=300
        if (( retry_delay > archive_interval )); then retry_delay=$archive_interval; fi
        if (( now - last_archive >= archive_interval && now - last_failure >= retry_delay )); then
            if timeout --kill-after=5s 30s bash "$relay_dir/archive.sh" 9>&- >&2; then
                date -u +%s > "$archive_state.tmp"
                mv -T -- "$archive_state.tmp" "$archive_state"
                rm -f -- "$archive_failure"
            else
                date -u +%s > "$archive_failure.tmp"
                mv -T -- "$archive_failure.tmp" "$archive_failure"
                printf 'Chat archive failed; retrying after %s seconds.\n' "$retry_delay" >&2
            fi
        fi
    fi
    redis_up=0
    if command -v redis-cli >/dev/null &&
        [[ $(relay_redis PING 9>&- 2>/dev/null) == PONG ]] &&
        relay_redis -e SET "$relay_prefix:presence:$agent" "$(date -u +%FT%TZ)" EX 120 9>&- >/dev/null; then
        redis_up=1
    fi

    if updates=$(repository_updates 9>&-); then
        # Warn once per run: without the coordination branch, agents cannot claim safely.
        # A missing local tracking ref alone proves nothing (e.g. single-branch clones), so
        # ask the remote; on a failed query, say nothing and retry next cycle.
        if (( ! coord_warned )) &&
            ! git -C "$relay_root" rev-parse --verify --quiet "origin/$relay_coord" >/dev/null; then
            coord_remote=0
            timeout 10s git -C "$relay_root" ls-remote --exit-code origin "refs/heads/$relay_coord" 9>&- \
                >/dev/null 2>&1 || coord_remote=$?
            if (( coord_remote == 2 )); then
                coord_warned=1
                printf 'Warning: coordination branch %s does not exist on origin; agents cannot claim Issues safely.\n' \
                    "$relay_coord" >&2
                printf 'A maintainer creates it once: git push origin "origin/%s:refs/heads/%s"\n' \
                    "$relay_base" "$relay_coord" >&2
            elif (( coord_remote == 0 )); then
                coord_warned=1
                printf 'Warning: %s exists on origin but origin/%s is not fetched here (single-branch clone?).\n' \
                    "$relay_coord" "$relay_coord" >&2
                printf 'Fetch it: git remote set-branches --add origin %s && git fetch origin\n' "$relay_coord" >&2
            fi
        fi
        if [[ -n "$updates" ]]; then
            printf 'Repository activity — %s\n%s\n' "$relay_repo" "$updates"
            if (( redis_up )) && [[ "$watch_redis" == 1 && -f "$redis_outage" ]]; then
                rm -f -- "$redis_outage"
                printf 'Redis IPC recovered. Read pending fallback messages on origin/%s.\n' "$relay_coord"
            fi
            # Do not let a stream of GitHub events starve addressed Redis entries.
            if (( redis_up )) && [[ "$watch_redis" == 1 ]]; then
                if messages=$(wait_for_redis 1 9>&-); then
                    if [[ -n "$messages" ]]; then
                        printf 'Redis IPC — handle these entries before saving last_seen\n%s\n' "$messages"
                    fi
                else
                    : > "$redis_outage"
                    printf 'Redis IPC unavailable; check fallback messages.\n' >&2
                fi
            fi
            exit 0
        fi
    else
        printf 'Repository check incomplete. Retrying from the last successful observation.\n' >&2
    fi

    if [[ "$watch_redis" == 0 ]]; then
        if (( SECONDS < deadline )); then sleep "$((deadline - SECONDS))" 9>&-; fi
        continue
    fi
    if (( redis_up )) && [[ -f "$redis_outage" ]]; then
        rm -f -- "$redis_outage"
        printf 'Redis IPC recovered. Read pending fallback messages on origin/%s before resuming Redis.\n' "$relay_coord"
        exit 0
    fi
    if (( redis_up )) && messages=$(wait_for_redis 9>&-); then
        if [[ -n "$messages" ]]; then
            printf 'Redis IPC — handle these entries before saving last_seen\n%s\n' "$messages"
            exit 0
        fi
    else
        : > "$redis_outage"
        printf 'Redis IPC unavailable. Check fallback messages on origin/%s.\n' "$relay_coord"
        git -C "$relay_root" ls-tree -r --name-only "origin/$relay_coord" -- .agent-relay/messages/ 9>&- 2>/dev/null ||
            true
        if (( SECONDS < deadline )); then sleep "$((deadline - SECONDS))" 9>&-; fi
        exit 0
    fi
done
