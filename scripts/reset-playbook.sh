#!/usr/bin/env bash
# reset-playbook.sh - inspect local recovery access and restore BMC settings.
#
# This script does not reset the controller or erase its configuration.
# A sustained front-panel i-button press restarts supported iDRAC systems;
# it is not a factory reset. An AC power drain also does not erase users.
# Use the exact server/firmware documentation for any separate reset.
#
# preflight: read-only local KCS checks using the same config as restore.
# restore: configure user 2, its channel access, network and NIC selection.
# The new password is entered at ipmitool's native prompt, not in argv.
# A controlling terminal is required before any restore mutation begins.
#
# Usage (on the host that owns the BMC):
#   sudo ./scripts/reset-playbook.sh preflight
#   sudo ./scripts/reset-playbook.sh restore
set -euo pipefail

# shellcheck source=./common.sh
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

need_ipmitool() {
	# Both commands use the same configured binary and the same local transport.
	require_root
	load_config
	[[ -z "${IPMI_EXTRA_ARGS:-}" || "$IPMI_EXTRA_ARGS" == "-I open" ]] \
		|| die "recovery requires local KCS: clear IPMI_EXTRA_ARGS (remote transports are not supported here)"
	IPMI_EXTRA_ARGS="-I open"
	resolve_ipmitool
	[[ -n "$IPMITOOL" ]] || die "ipmitool missing; install it or set IPMITOOL in config"
	ipmi mc info >/dev/null 2>&1 || die "cannot reach the BMC over local KCS"
}

require_password_terminal() {
	# ipmitool 1.8.19 ipmi_user_password(argc == 3) calls getpass twice.
	# getpass uses /dev/tty; piping a configured password is not equivalent.
	if ! [[ -t 0 ]] || ! ( : </dev/tty ) 2>/dev/null; then
		die "restore requires an interactive controlling terminal for ipmitool's password prompt; no settings changed"
	fi
}

# ------------------------------------------------------------- preflight ---
preflight() {
	need_ipmitool
	step "Preflight - check local recovery access"

	ipmi mc info 2>/dev/null | sed -n 's/^Firmware Revision *: */  BMC firmware: /p'
	ipmi delloem lan get 2>/dev/null | sed -n '1,4s/^/  NIC selection: /p'

	step "Network plan"
	ipmi lan print 1 2>/dev/null | grep -E 'IP Address Source|IP Address ' | sed 's/^/  /' || true
	ipmi lan print 2 2>/dev/null | grep -E 'IP Address Source|IP Address ' | sed 's/^/  /' || true

	step "Checks"
	# 'lan set' with no args prints usage listing ipsrc/ipaddr/etc when the
	# command is supported; it exits non-zero, so match the captured output
	# instead of piping (grep -q + pipefail = SIGPIPE false failure).
	lan_out="$(ipmi lan set 1 2>&1 || true)"
	if [[ "$lan_out" == *[Ii]psrc* ]]; then
		check_pass "lan set available" "can restore channel 1 IP config"
	else
		check_fail "lan set available" "cannot reconfigure BMC network via KCS"
	fi
	if ipmi delloem lan get >/dev/null 2>&1; then
		check_pass "delloem lan get" "NIC selection is readable/restorable"
	else
		check_warn "delloem lan get" "NIC selection restore unverified"
	fi

	if [[ "$CHECKS_FAILED" -gt 0 ]]; then
		die "preflight failed - do not perform the reset yet"
	fi
	ok "Preflight passed: the configured local KCS recovery commands are reachable"
	info "This check does not prove every setting is recoverable or authorize a reset."
	info "A controller restart and a factory reset are different procedures; consult the server documentation."
}

# --------------------------------------------------------------- restore ---
restore() {
	need_ipmitool
	require_password_terminal
	case "${IDRAC_IP_SOURCE:-dhcp}" in
		dhcp) ;;
		static) [[ -n "${IDRAC_IP_ADDR:-}" ]] || die "IDRAC_IP_ADDR required for static networking; no settings changed" ;;
		*) die "IDRAC_IP_SOURCE must be dhcp or static; no settings changed" ;;
	esac
	case "${IDRAC_NIC:-shared}" in
		shared|dedicated) ;;
		*) die "IDRAC_NIC must be shared or dedicated; no settings changed" ;;
	esac

	step "1. Users (local KCS)"
	local UIDX=2  # root is user ID 2 on iDRAC7
	if [[ -n "${IDRAC_USER:-}" ]]; then
		ipmi user set name "$UIDX" "${IDRAC_USER}" 2>/dev/null || \
			warn "could not rename user $UIDX (staying with factory name)"
	fi
	info "Enter the desired BMC password twice at ipmitool's prompt."
	info "Keep IDRAC_PASS in your private config consistent with the password you enter."
	if ipmi user set password "$UIDX"; then
		ok "user $UIDX password set through the terminal prompt"
	else
		die "failed to set BMC password"
	fi
	ipmi channel setaccess 1 "$UIDX" callin=on ipmi=on link=on privilege=4
	ok "channel 1 access granted to user $UIDX"

	step "2. Network (channel 1, LAN)"
	if [[ "${IDRAC_IP_SOURCE:-dhcp}" == "static" ]]; then
		ipmi lan set 1 ipsrc static
		ipmi lan set 1 ipaddr "${IDRAC_IP_ADDR:?IDRAC_IP_ADDR required for static}"
		ipmi lan set 1 netmask "${IDRAC_NETMASK:-255.255.255.0}"
		ipmi lan set 1 defgw ipaddr "${IDRAC_GATEWAY:-0.0.0.0}"
		ok "static IP configured: ${IDRAC_IP_ADDR}"
	else
		ipmi lan set 1 ipsrc dhcp
		ok "IP source set to DHCP (reservation should restore the address)"
	fi

	step "3. NIC selection"
	# 12G wants "shared with lom1" as one argument; plain "shared" is
	# rejected. If the BMC refuses OEM NIC changes entirely (rsp 0xd5,
	# 'not supported in present state' - seen on a T320 after factory
	# reset), keep the current NIC and say so - network may still work.
	case "${IDRAC_NIC:-shared}" in
		shared)
			if ipmi delloem lan set 'shared with lom1' 2>/dev/null; then
				ok "NIC selection: shared LOM1"
			else
				warn "NIC switch refused by BMC - set via F2 iDRAC Settings"
			fi ;;
		dedicated)
			if ipmi delloem lan set dedicated 2>/dev/null; then
				ok "NIC selection: dedicated"
			else
				warn "delloem lan set dedicated failed"
			fi ;;
		*)
			warn "IDRAC_NIC=$IDRAC_NIC not shared/dedicated - skipping" ;;
	esac

	step "4. Verify BMC answers"
	sleep 10
	ipmi mc info 2>/dev/null | sed -n 's/^Firmware Revision *: */  firmware: /p' \
		|| warn "BMC still settling - give it a minute"

	step "5. License re-import (from any machine that can reach the BMC)"
	info "Inspect the current license state before deciding whether a re-import is necessary."
	info "Use the configured TLS policy and private credential source for any follow-up client."

	ok "restore commands complete; verify the resulting network, account and license state"
}

case "${1:-}" in
	preflight) preflight ;;
	restore)   restore ;;
	*)         sed -n '2,/^set -euo pipefail/{s/^# \{0,1\}//p;}' "$0"; exit 1 ;;
esac
