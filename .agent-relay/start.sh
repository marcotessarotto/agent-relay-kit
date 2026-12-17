#!/usr/bin/env bash
set -euo pipefail

usage() { printf 'Usage: %s {start|status|attach|stop}\n' "${0##*/}"; }
if [[ $# != 1 ]]; then
    usage >&2
    exit 2
fi
case $1 in
    --help|-h) usage; exit 0 ;;
    start|status|attach|stop) ;;
    *) usage >&2; exit 2 ;;
esac
relay_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
source "$relay_dir/lib.sh"
command -v tmux >/dev/null || relay_fail 'Install tmux or start the CLIs manually.'
session="relay-$(printf '%s' "$relay_repo" | git hash-object --stdin)"
target="=$session"
stop_prompt='Prepare to stop. Finish or hand off active work and reviews, announce it to other agents, and publish your recovery checkpoint. Stop your watch loop and tell me when I can close this session.'

has_session() { tmux has-session -t "$target" 2>/dev/null; }

case $1 in
    start)
        if has_session; then
            relay_fail 'A Relay session already exists for this repository. Use status or attach.'
        fi
        for tool in git gh tmux jq redis-cli python3; do
            command -v "$tool" >/dev/null || relay_fail "Missing prerequisite: $tool"
        done
        redis_help=$(redis-cli --help)
        [[ "$redis_help" == *--json* ]] || relay_fail 'redis-cli must support --json (Redis 7 or newer).'
        claude_dir=${RELAY_CLAUDE_CHECKOUT:?'Set RELAY_CLAUDE_CHECKOUT.'}
        codex_dir=${RELAY_CODEX_CHECKOUT:?'Set RELAY_CODEX_CHECKOUT.'}
        gemini_dir=${RELAY_GEMINI_CHECKOUT:?'Set RELAY_GEMINI_CHECKOUT.'}
        claude_dir=$(cd -- "$claude_dir" && pwd -P)
        codex_dir=$(cd -- "$codex_dir" && pwd -P)
        gemini_dir=$(cd -- "$gemini_dir" && pwd -P)
        [[ "$claude_dir" != "$codex_dir" && "$claude_dir" != "$gemini_dir" && "$codex_dir" != "$gemini_dir" ]] || relay_fail 'Use separate checkouts.'
        for checkout in "$claude_dir" "$codex_dir" "$gemini_dir"; do
            [[ -f "$checkout/.agent-relay/PROTOCOL.md" ]] ||
                relay_fail "Install or sync the overlay in $checkout."
            checkout_repo=$(relay_repository "$checkout" || true)
            if [[ -n "$checkout_repo" && "${checkout_repo,,}" != "$relay_repo" ]]; then
                relay_fail "Checkout $checkout belongs to a different GitHub repository."
            fi
        done

        claude=$(type -P "${RELAY_CLAUDE_LAUNCHER:-claude}") || relay_fail 'Claude launcher not found.'
        codex=$(type -P "${RELAY_CODEX_LAUNCHER:-codex}") || relay_fail 'Codex launcher not found.'
        gemini=$(type -P "${RELAY_GEMINI_LAUNCHER:-gemini}") || relay_fail 'Gemini launcher not found.'
        claude=$(realpath -s -- "$claude")
        codex=$(realpath -s -- "$codex")
        gemini=$(realpath -s -- "$gemini")
        read -r -a claude_args <<< "${RELAY_CLAUDE_ARGS:-}"
        codex_default_args='resume --last --sandbox danger-full-access --ask-for-approval never'
        read -r -a codex_args <<< "${RELAY_CODEX_ARGS-$codex_default_args}"
        read -r -a gemini_args <<< "${RELAY_GEMINI_ARGS:-}"
        gemini_prompt_flag=${RELAY_GEMINI_PROMPT_FLAG--i}
        settings=(-e "PATH=$PATH" -e "RELAY_REPO=$relay_repo" -e "RELAY_BASE=$relay_base"
            -e "RELAY_COORD_BRANCH=$relay_coord" -e "RELAY_REDIS_DB=$relay_db"
            -e "RELAY_ARCHIVE_SECONDS=${RELAY_ARCHIVE_SECONDS:-1800}")

        if command -v redis-cli >/dev/null && [[ $(relay_redis PING 2>/dev/null) == PONG ]]; then
            count=$(relay_redis --raw EXISTS "$relay_prefix:presence:claude-1" "$relay_prefix:presence:codex-1" "$relay_prefix:presence:gemini-1")
            [[ "$count" == 0 ]] || relay_fail 'An agent may already be active for this repository.'
        else
            printf '%s\n' 'Redis presence is unavailable. Check that no ID is running elsewhere.' >&2
        fi

        tmux new-session -d -s "$session" -n claude -c "$claude_dir" "${settings[@]}" -e AGENT_ID=claude-1 \
            "$claude" "${claude_args[@]}" "$(<"$relay_dir/prompts/claude.txt")"
        if ! tmux new-window -d -t "$target:" -n codex -c "$codex_dir" "${settings[@]}" -e AGENT_ID=codex-1 \
            "$codex" "${codex_args[@]}" "$(<"$relay_dir/prompts/codex.txt")"; then
            relay_fail 'Could not open the Codex window. Inspect the remaining session with attach.'
        fi
        if ! tmux new-window -d -t "$target:" -n gemini -c "$gemini_dir" "${settings[@]}" -e AGENT_ID=gemini-1 \
            "$gemini" "${gemini_args[@]}" ${gemini_prompt_flag:+"$gemini_prompt_flag"} "$(<"$relay_dir/prompts/gemini.txt")"; then
            relay_fail 'Could not open the Gemini window. Inspect the remaining session with attach.'
        fi
        printf 'Started Agent Relay for %s. Use %s attach to connect.\n' "$relay_repo" "${0##*/}"
        ;;
    status)
        if has_session; then
            tmux list-panes -s -t "$target" -F '#{window_name} #{pane_id} #{pane_current_command} dead=#{pane_dead}'
        else
            printf 'No Agent Relay session for %s.\n' "$relay_repo"
        fi
        ;;
    attach)
        if [[ -n ${TMUX:-} ]]; then
            exec tmux switch-client -t "$target"
        fi
        exec tmux attach-session -t "$target"
        ;;
    stop)
        if ! has_session; then
            printf 'No Agent Relay session for %s.\n' "$relay_repo"
            exit 0
        fi
        failed=0
        for window in claude codex gemini; do
            if ! pane=$(tmux display-message -p -t "$target:=$window" '#{pane_id} #{pane_dead}' 2>/dev/null); then
                continue
            fi
            read -r pane_id dead <<< "$pane"
            [[ "$dead" == 0 ]] || continue
            if tmux send-keys -t "$pane_id" -l "$stop_prompt" && tmux send-keys -t "$pane_id" Enter; then
                printf 'Entered the shutdown request in %s.\n' "$window"
            else
                printf 'Could not enter the shutdown request in %s.\n' "$window" >&2
                failed=1
            fi
        done
        printf 'Attach to verify that each agent has completed its handoff before closing its CLI.\n'
        exit "$failed"
        ;;
esac
