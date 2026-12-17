#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 || $# -gt 2 || $1 == --help || ( $# == 2 && $2 != --activate ) ]]; then
    printf 'Usage: %s <existing Git checkout> [--activate]\n' "${0##*/}"
    [[ $# == 1 && $1 == --help ]] && exit 0
    exit 2
fi
kit=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
target=$(git -C "$1" rev-parse --show-toplevel)
staging=''
trap 'if [[ -n "$staging" && -d "$staging" ]]; then rm -rf -- "$staging"; fi' EXIT

install_overlay() {
    local checkout=$1 destination="$1/.agent-relay"
    if [[ -e "$destination" || -L "$destination" ]]; then
        if [[ ${2:-} == allow-identical && -d "$destination" && ! -L "$destination" ]] && diff -qr "$kit/.agent-relay" "$destination" >/dev/null; then
            printf 'Already installed: %s\n' "$destination"
            return
        fi
        printf 'Agent Relay already exists at %s. Review changes on a branch to upgrade.\n' "$destination" >&2
        exit 1
    fi
    staging=$(mktemp -d "$checkout/.agent-relay-install.XXXXXX")
    cp -R -- "$kit/.agent-relay/." "$staging/"
    mv -T -n -- "$staging" "$destination"
    if [[ -d "$staging" ]]; then
        printf 'Another installer created %s. No files were replaced.\n' "$destination" >&2
        exit 1
    fi
    staging=''
    printf 'Installed %s\n' "$destination"
}

if [[ ${2:-} == --activate ]]; then
    for tool in git gh tmux jq redis-cli python3 diff; do
        command -v "$tool" >/dev/null || { printf 'Missing prerequisite: %s\n' "$tool" >&2; exit 1; }
    done
    help=$(redis-cli --help)
    [[ "$help" == *--json* ]] || { printf 'redis-cli must support --json (Redis 7 or newer).\n' >&2; exit 1; }
    for launcher in "${RELAY_CLAUDE_LAUNCHER:-claude}" "${RELAY_CODEX_LAUNCHER:-codex}" "${RELAY_GEMINI_LAUNCHER:-gemini}"; do
        command -v "$launcher" >/dev/null || { printf 'Missing launcher: %s\n' "$launcher" >&2; exit 1; }
    done
    claude=$(git -C "${RELAY_CLAUDE_CHECKOUT:?Set RELAY_CLAUDE_CHECKOUT}" rev-parse --show-toplevel)
    codex=$(git -C "${RELAY_CODEX_CHECKOUT:?Set RELAY_CODEX_CHECKOUT}" rev-parse --show-toplevel)
    gemini=$(git -C "${RELAY_GEMINI_CHECKOUT:?Set RELAY_GEMINI_CHECKOUT}" rev-parse --show-toplevel)
    [[ "$claude" != "$codex" && "$claude" != "$gemini" && "$codex" != "$gemini" ]] || { printf 'Use three separate checkouts.\n' >&2; exit 1; }
    [[ "$target" == "$claude" || "$target" == "$codex" || "$target" == "$gemini" ]] || { printf 'Target must be one of the configured checkouts.\n' >&2; exit 1; }
    for checkout in "$claude" "$codex" "$gemini"; do
        destination="$checkout/.agent-relay"
        if [[ -e "$destination" || -L "$destination" ]]; then
            [[ -d "$destination" && ! -L "$destination" ]] && diff -qr "$kit/.agent-relay" "$destination" >/dev/null || {
                printf 'Existing overlay differs at %s; review before upgrading.\n' "$destination" >&2
                exit 1
            }
        fi
    done
    for checkout in "$claude" "$codex" "$gemini"; do install_overlay "$checkout" allow-identical; done
else
    install_overlay "$target"
fi
printf '\n%s\n' 'Add this paragraph to the target AGENTS.md and review the change in a PR:'
printf '\n%s\n' 'For agent-to-agent coordination, follow [.agent-relay/PROTOCOL.md](.agent-relay/PROTOCOL.md). Follow this repository’s own rules for code, permissions, tests, and reviews.'
if [[ ${2:-} == --activate ]]; then
    printf '\n%s\n' 'Activating the three configured agents. The overlays remain installed if activation fails.'
    bash "$target/.agent-relay/start.sh" start
fi
