#!/usr/bin/env bash
# Optional manual presentation of postboot-check.sh. The installed service
# runs the check directly, so terminal/display availability cannot block it.
# Use only the caller's display session; never guess another user's X socket.
set -euo pipefail

POSTBOOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/postboot-check.sh"

if [[ -n "${DISPLAY:-}" || -n "${WAYLAND_DISPLAY:-}" ]]; then
	if command -v konsole >/dev/null 2>&1; then
		exec konsole --separate -e "$POSTBOOT" --interactive "$@"
	elif [[ -n "${DISPLAY:-}" ]] && command -v xterm >/dev/null 2>&1; then
		exec xterm -T "B2PHANTOM Postboot" -e "$POSTBOOT" --interactive "$@"
	fi
fi

echo "postboot-terminal: no terminal for this display; running headless" >&2
exec "$POSTBOOT" "$@"
