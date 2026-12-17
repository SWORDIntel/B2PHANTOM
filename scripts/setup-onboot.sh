#!/usr/bin/env bash
# setup-onboot.sh - install the existing one-time user postboot job.
# Runs without a desktop; with lingering it starts on a headless boot.
# Successful completion removes the job. Failures retain it for inspection.
#
# Usage:
#   scripts/setup-onboot.sh            enable for the next user-manager start
#   scripts/setup-onboot.sh --linger   also start the user manager at boot
#   scripts/setup-onboot.sh --remove   remove the job
set -euo pipefail

# shellcheck source=./common.sh
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

UNIT="idrac7-postboot.service"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT_FILE="$UNIT_DIR/$UNIT"
POSTBOOT="$SCRIPTS_DIR/postboot-check.sh"

WANT_LINGER=0
WANT_REMOVE=0
while [[ $# -gt 0 ]]; do
	case "$1" in
		--linger) WANT_LINGER=1 ;;
		--remove) WANT_REMOVE=1 ;;
		*) die "unknown argument: $1" ;;
	esac
	shift
done

[[ "$(id -u)" -ne 0 ]] || die "run setup-onboot.sh as the user who will own the job, without sudo"
systemctl --user show-environment >/dev/null 2>&1 \
	|| die "systemd --user is unavailable; run this in the intended user's login session"

if [[ "$WANT_REMOVE" -eq 1 ]]; then
	systemctl --user disable "$UNIT" >/dev/null 2>&1 || true
	rm -f -- "$UNIT_FILE"
	systemctl --user daemon-reload
	ok "removed $UNIT_FILE"
	exit 0
fi

load_config
[[ -x "$POSTBOOT" ]] || die "missing $POSTBOOT"
[[ -f "$SCRIPTS_DIR/import-license.py" ]] || die "missing import-license.py"
[[ -f "$LICENSE_XML" ]] || die "missing license: $LICENSE_XML"
umask 077
prepare_state_dir "$LOG_DIR" || die "cannot prepare user postboot logs"
PROBE="$(mktemp "$LOG_DIR/.postboot-write-test-XXXXXX")" \
	|| die "cannot write user postboot logs; choose a writable LOG_DIR"
rm -f -- "$PROBE"
mkdir -p -- "$UNIT_DIR"
[[ ! -L "$UNIT_FILE" ]] || die "unit path must not be a symlink: $UNIT_FILE"

# A quoted systemd argument must also escape specifiers and dollar expansion.
systemd_arg() {
	local value="$1"
	[[ "$value" != *$'\n'* && "$value" != *$'\r'* ]] || die "unit paths must not contain line breaks"
	value=${value//\\/\\\\}
	value=${value//\"/\\\"}
	value=${value//%/%%}
	value=${value//\$/\$\$}
	printf '"%s"' "$value"
}

POSTBOOT_ARG="$(systemd_arg "$POSTBOOT")"
CONFIG_ARG="$(systemd_arg "IDRAC7_CONF=$IDRAC7_CONF")"
cat >"$UNIT_FILE" <<EOF
[Unit]
Description=iDRAC7 license postboot import (one-shot)

[Service]
Type=oneshot
ExecStart=/usr/bin/env $CONFIG_ARG $POSTBOOT_ARG --as-service
# The script bounds retries; request time also contributes to elapsed time.
TimeoutStartSec=infinity
TimeoutStopSec=30

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable "$UNIT" >/dev/null 2>&1 \
	|| die "failed to enable $UNIT"

if [[ "$WANT_LINGER" -eq 1 ]]; then
	command -v loginctl >/dev/null 2>&1 || die "loginctl missing; user job is enabled but lingering is not"
	loginctl enable-linger "$(id -un)" \
		|| die "could not enable lingering; user job is enabled but will require login"
	ok "user lingering enabled (the user manager can start at boot)"
else
	warn "without lingering, the job starts when your user manager starts at login"
fi

ok "installed and enabled: $UNIT_FILE"
info "starts after the next user-manager start; initial delay is ${POSTBOOT_DELAY}s"
info "runs headless and logs to $LOG_DIR; no terminal emulator is required"
info "only a successful import disables/removes the job; failures keep diagnostics"
info "remove early with: $0 --remove"
