#!/usr/bin/env bash
# postboot-check.sh - bounded postboot runner, usable with no desktop.
# Retry only the importer's transient exit status; preserve permanent errors.
# A successful --as-service run removes its user unit. Failure leaves it enabled.
#
# Usage:
#   scripts/postboot-check.sh [--interactive] [--as-service] [--no-uninstall]
set -euo pipefail

# shellcheck source=./common.sh
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

INTERACTIVE=0
AS_SERVICE=0
NO_UNINSTALL=0
while [[ $# -gt 0 ]]; do
	case "$1" in
		--interactive)  INTERACTIVE=1 ;;
		--as-service)   AS_SERVICE=1 ;;
		--no-uninstall) NO_UNINSTALL=1 ;;
		*) die "unknown argument: $1" ;;
	esac
	shift
done

load_config
for setting in POSTBOOT_DELAY POSTBOOT_RETRIES POSTBOOT_RETRY_SLEEP; do
	value="${!setting}"
	[[ "$value" =~ ^[0-9]+$ && ${#value} -le 6 ]] \
		|| die "$setting must be a nonnegative integer of at most six digits"
done
POSTBOOT_DELAY=$((10#$POSTBOOT_DELAY))
POSTBOOT_RETRIES=$((10#$POSTBOOT_RETRIES))
POSTBOOT_RETRY_SLEEP=$((10#$POSTBOOT_RETRY_SLEEP))
[[ "$POSTBOOT_RETRIES" -gt 0 ]] || die "POSTBOOT_RETRIES must be at least 1"

IMPORTER="$SCRIPTS_DIR/import-license.py"
UNIT="idrac7-postboot.service"
UNIT_FILE="$HOME/.config/systemd/user/$UNIT"

umask 077
prepare_state_dir "$LOG_DIR" || die "cannot prepare postboot log directory"
LOG="$(mktemp "$LOG_DIR/postboot-$(date +%Y%m%d-%H%M%S)-XXXXXX.log")" \
	|| die "cannot create postboot log; choose a writable LOG_DIR"
printf 'Postboot log: %s\n' "$LOG"
if [[ "$INTERACTIVE" -eq 1 ]]; then
	exec > >(tee -a -- "$LOG") 2>&1
else
	exec >>"$LOG" 2>&1
fi

log() { printf '[postboot %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
result() { printf '\n>>> %s\n' "$*"; }

TAG="$(desired_tag)" || die "cannot determine target tag from config/license"
[[ -n "$TAG" ]] || die "no target tag configured"
log "starting (delay ${POSTBOOT_DELAY}s; at most $POSTBOOT_RETRIES attempts, ${POSTBOOT_RETRY_SLEEP}s between retries)"
sleep "$POSTBOOT_DELAY"
log "target tag: $TAG"

RC=2
ATTEMPT=0
while [[ "$ATTEMPT" -lt "$POSTBOOT_RETRIES" ]]; do
	ATTEMPT=$((ATTEMPT + 1))
	log "attempt $ATTEMPT/$POSTBOOT_RETRIES"
	# Credentials and TLS policy travel in the environment, not argv.
	if IDRAC_PASS="$IDRAC_PASS" \
		IDRAC_TLS_PIN="${IDRAC_TLS_PIN:-}" \
		IDRAC_TLS_CACERT="${IDRAC_TLS_CACERT:-}" \
		IDRAC_TLS_INSECURE="${IDRAC_TLS_INSECURE:-}" \
		"$IMPORTER" --host "$IDRAC_HOST" --user "$IDRAC_USER" \
		--license "$LICENSE_XML" --tag "$TAG"; then
		RC=0
	else
		RC=$?
	fi
	case "$RC" in
		0) result "LICENSE IMPORT COMPLETE - review the returned license state"; break ;;
		2) if [[ "$ATTEMPT" -lt "$POSTBOOT_RETRIES" ]]; then
			log "transient result (rc=2); retrying in ${POSTBOOT_RETRY_SLEEP}s"
			sleep "$POSTBOOT_RETRY_SLEEP"
		   fi ;;
		*) log "non-retryable result (rc=$RC); stopping"; break ;;
	esac
done

if [[ "$RC" -ne 0 ]]; then
	result "IMPORT NOT COMPLETE (rc=$RC) - inspect the error above before retrying."
	result "Check configured credentials, TLS trust and license input as indicated by the error."
	result "The user job remains enabled; remove it with scripts/setup-onboot.sh --remove if needed."
fi

if [[ "$RC" -eq 0 && "$AS_SERVICE" -eq 1 && "$NO_UNINSTALL" -eq 0 ]]; then
	if systemctl --user disable "$UNIT" >/dev/null 2>&1; then
		log "disabled $UNIT (completed successfully)"
		rm -f -- "$UNIT_FILE"
		systemctl --user daemon-reload || warn "import completed and $UNIT disabled, but daemon-reload failed"
	else
		warn "import completed but could not disable $UNIT; remove it with setup-onboot.sh --remove"
	fi
fi

log "full log: $LOG"
if [[ "$INTERACTIVE" -eq 1 && -t 0 ]]; then
	printf '\nThis window closes in 30s or on Enter.\n'
	read -r -t 30 _ || true
fi
exit "$RC"
