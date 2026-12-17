#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 || $# -gt 2 || $1 == --help || ( $# == 2 && $2 != --activate ) ]]; then
    printf 'Usage: %s <existing Git checkout> [--activate]\n' "${0##*/}"
    [[ $# == 1 && $1 == --help ]] && exit 0
    exit 2
fi

kit=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
target=$(git -C "$1" rev-parse --show-toplevel)
destination="$target/.agent-relay"
if [[ -e "$destination" || -L "$destination" ]]; then
    printf 'Agent Relay already exists at %s. Review changes on a branch to upgrade.\n' "$destination" >&2
    exit 1
fi

staging=$(mktemp -d "$target/.agent-relay-install.XXXXXX")
trap 'if [[ -d "$staging" ]]; then rm -rf -- "$staging"; fi' EXIT
cp -R -- "$kit/.agent-relay/." "$staging/"
mv -T -n -- "$staging" "$destination"
if [[ -d "$staging" ]]; then
    printf 'Another installer created %s. No files were replaced.\n' "$destination" >&2
    exit 1
fi

printf 'Installed %s\n\n' "$destination"
printf '%s\n' 'Add this paragraph to the target AGENTS.md and review the change in a PR:'
printf '\n%s\n' 'For agent-to-agent coordination, follow [.agent-relay/PROTOCOL.md](.agent-relay/PROTOCOL.md). Follow this repository’s own rules for code, permissions, tests, and reviews.'
if [[ ${2:-} == --activate ]]; then
    printf '\n%s\n' 'Activating the three configured agents. The overlay remains installed if activation fails.'
    bash "$destination/start.sh" start
fi
