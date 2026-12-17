#!/usr/bin/env bash
# common.sh - shared helpers for the IDRAC7 unlock scripts.
#
# Sourced, never executed. Provides: paths, config loading, logging,
# privilege checks, and small probes used by both healthcheck and unlock.
set -euo pipefail

SCRIPTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$SCRIPTS_DIR")"

: "${IDRAC7_CONF:=$ROOT_DIR/config/idrac7.conf}"
TAGTOOL="$ROOT_DIR/svctag"
LIBSMBIOS_SO="$ROOT_DIR/vendor/usr/lib64/libsmbios_c.so.2"

# ---------------------------------------------------------------- logging --
if [[ -t 1 ]]; then
	C_RED=$'\033[1;31m'; C_GRN=$'\033[1;32m'; C_YEL=$'\033[1;33m'
	C_BLU=$'\033[1;34m'; C_OFF=$'\033[0m'
else
	C_RED=''; C_GRN=''; C_YEL=''; C_BLU=''; C_OFF=''
fi

info() { printf '%s[info ]%s %s\n'  "$C_BLU" "$C_OFF" "$*"; }
ok()   { printf '%s[ ok  ]%s %s\n'  "$C_GRN" "$C_OFF" "$*"; }
warn() { printf '%s[warn ]%s %s\n'  "$C_YEL" "$C_OFF" "$*" >&2; }
fail() { printf '%s[fail ]%s %s\n'  "$C_RED" "$C_OFF" "$*" >&2; }
die()  { fail "$*"; exit 1; }
step() { printf '\n%s== %s%s\n' "$C_BLU" "$*" "$C_OFF"; }

# ---------------------------------------------------------------- results --
CHECKS_RUN=0
CHECKS_FAILED=0
FAILED_NAMES=()

# check_pass NAME DETAIL
check_pass() {
	CHECKS_RUN=$((CHECKS_RUN + 1))
	printf '  %s[PASS]%s %-26s %s\n' "$C_GRN" "$C_OFF" "$1" "${2:-}"
}

# check_fail NAME DETAIL  (records, does not exit)
check_fail() {
	CHECKS_RUN=$((CHECKS_RUN + 1))
	CHECKS_FAILED=$((CHECKS_FAILED + 1))
	FAILED_NAMES+=("$1")
	printf '  %s[FAIL]%s %-26s %s\n' "$C_RED" "$C_OFF" "$1" "${2:-}"
}

# check_warn NAME DETAIL  (advisory, does not affect exit status)
check_warn() {
	CHECKS_RUN=$((CHECKS_RUN + 1))
	printf '  %s[WARN]%s %-26s %s\n' "$C_YEL" "$C_OFF" "$1" "${2:-}"
}

# --------------------------------------------------------------- config ----
# shellcheck disable=SC1090,SC2120
load_config() {
	local f="${1:-$IDRAC7_CONF}"
	if [[ ! -f "$f" ]]; then
		die "config not found: $f
       copy a starting point with:
         cp config/idrac7.conf.example config/idrac7.conf
         chmod 600 config/idrac7.conf"
	fi

	# Preserve the exact config when invoked later from a service or via sudo.
	local conf_dir
	conf_dir="$(cd -- "$(dirname -- "$f")" && pwd)" || die "cannot resolve config directory"
	IDRAC7_CONF="$conf_dir/$(basename -- "$f")"
	f="$IDRAC7_CONF"

	# Defaults first so the config can override selectively. These globals are
	# consumed by the scripts that source this file, not here.
	# shellcheck disable=SC2034
	LICENSE_XML="licenses/License.xml"
	NEW_SERVICE_TAG=""
	# shellcheck disable=SC2034
	IDRAC_HOST="169.254.0.1"
	IDRAC_USER="root"
	IDRAC_PASS=""
	IDRAC_TLS_CACERT=""
	IDRAC_TLS_PIN=""
	IDRAC_TLS_INSECURE="no"
	IPMITOOL=""
	IPMI_EXTRA_ARGS=""
	# shellcheck disable=SC2034
	IDRAC_RESET="cold"
	# shellcheck disable=SC2034
	IDRAC_RESET_WAIT="240"
	BACKUP_DIR="backups"
	LOG_DIR="logs"
	# shellcheck disable=SC2034
	STRICT_TAG_MATCH="yes"
	# Env-overridable: an exported value wins over the default, and the
	# config file (sourced below) can still override both.
	: "${POSTBOOT_DELAY:=60}"
	: "${POSTBOOT_RETRIES:=20}"
	: "${POSTBOOT_RETRY_SLEEP:=30}"

	# shellcheck source=/dev/null
	. "$f"

	# Resolve relative paths against the project root, not the caller's cwd.
	[[ "$LICENSE_XML"  = /* ]] || LICENSE_XML="$ROOT_DIR/$LICENSE_XML"
	[[ "$BACKUP_DIR"   = /* ]] || BACKUP_DIR="$ROOT_DIR/$BACKUP_DIR"
	[[ "$LOG_DIR"      = /* ]] || LOG_DIR="$ROOT_DIR/$LOG_DIR"
	# TLS material: a literal sha256//... pin is kept as-is, paths resolve.
	if [[ -n "$IDRAC_TLS_PIN" && "$IDRAC_TLS_PIN" != sha256//* && "$IDRAC_TLS_PIN" != /* ]]; then
		IDRAC_TLS_PIN="$ROOT_DIR/$IDRAC_TLS_PIN"
	fi
	if [[ -n "$IDRAC_TLS_CACERT" && "$IDRAC_TLS_CACERT" != /* ]]; then
		IDRAC_TLS_CACERT="$ROOT_DIR/$IDRAC_TLS_CACERT"
	fi

	# Loading configuration is read-only. Each writer prepares only its own state.
	return 0
}

# Auto-detect ipmitool unless pinned in config.
resolve_ipmitool() {
	if [[ -n "${IPMITOOL:-}" ]]; then
		[[ -x "$IPMITOOL" ]] || die "IPMITOOL=$IPMITOOL is not executable"
		return
	fi
	if IPMITOOL="$(command -v ipmitool 2>/dev/null)"; then
		return
	fi
	IPMITOOL=""
}

# Run ipmitool with the configured transport.
ipmi() {
	[[ -n "${IPMITOOL:-}" ]] || return 127
	local -a extra=()
	# Preserve the documented whitespace-separated syntax without pathname
	# expansion or eval. Arguments containing spaces belong in dedicated options.
	read -r -a extra <<<"${IPMI_EXTRA_ARGS:-}"
	"$IPMITOOL" "${extra[@]}" "$@"
}

# ------------------------------------------------------------- iDRAC net ----
# Credentials go to curl as a config on stdin (-K -), never in argv, and TLS
# verification follows IDRAC_TLS_CACERT / IDRAC_TLS_PIN / IDRAC_TLS_INSECURE.
IDRAC_PIN_VALUE=""

_curl_esc() {
	local s=$1
	s=${s//\\/\\\\}
	s=${s//\"/\\\"}
	s=${s//$'\n'/\\n}
	s=${s//$'\r'/\\r}
	printf '%s' "$s"
}

# Resolve IDRAC_TLS_PIN (a literal sha256//... or a file holding one) into
# IDRAC_PIN_VALUE. Sets a global rather than printing, so die() still exits
# the script instead of a command-substitution subshell.
idrac_pin() {
	IDRAC_PIN_VALUE="${IDRAC_TLS_PIN:-}"
	[[ -z "$IDRAC_PIN_VALUE" ]] && return 0
	if [[ "$IDRAC_PIN_VALUE" != sha256//* ]]; then
		[[ -f "$IDRAC_PIN_VALUE" && -r "$IDRAC_PIN_VALUE" ]] \
			|| die "IDRAC_TLS_PIN=$IDRAC_PIN_VALUE is not a pin and not a readable file"
		local line trimmed pin_file="$IDRAC_PIN_VALUE"
		local -a pins=()
		while IFS= read -r line || [[ -n "$line" ]]; do
			line="${line%$'\r'}"
			trimmed="${line#"${line%%[![:space:]]*}"}"
			trimmed="${trimmed%"${trimmed##*[![:space:]]}"}"
			[[ -z "$trimmed" || "$trimmed" == \#* ]] && continue
			pins+=("$trimmed")
		done < "$pin_file"
		[[ "${#pins[@]}" -eq 1 ]] \
			|| die "$pin_file must contain exactly one sha256// pin line"
		[[ "${pins[0]}" == sha256//* && "${pins[0]}" != *[[:space:]]* ]] \
			|| die "invalid sha256// pin in $pin_file (capture one with: idrac7-wsman.py check --trust-cert --pin-file FILE)"
		IDRAC_PIN_VALUE="${pins[0]}"
	fi
}

# idrac_curl CURLARGS... URL - authenticated HTTPS to the iDRAC.
idrac_curl() {
	local -a tls=()
	idrac_pin
	if [[ "${IDRAC_TLS_INSECURE:-}" == yes ]]; then
		warn "TLS verification disabled (IDRAC_TLS_INSECURE=yes)"
		tls+=(-k)
		[[ -n "$IDRAC_PIN_VALUE" ]] && tls+=(--pinnedpubkey "$IDRAC_PIN_VALUE")
	else
		if [[ -n "${IDRAC_TLS_CACERT:-}" ]]; then
			[[ -f "$IDRAC_TLS_CACERT" && -r "$IDRAC_TLS_CACERT" ]] \
				|| die "IDRAC_TLS_CACERT=$IDRAC_TLS_CACERT is not readable"
			tls+=(--cacert "$IDRAC_TLS_CACERT")
		fi
		if [[ -n "$IDRAC_PIN_VALUE" ]]; then
			tls+=(--pinnedpubkey "$IDRAC_PIN_VALUE")
			# The pin replaces chain validation for expired factory certs.
			[[ -n "${IDRAC_TLS_CACERT:-}" ]] || tls+=(-k)
		fi
	fi
	printf 'user = "%s"\n' "$(_curl_esc "$IDRAC_USER:$IDRAC_PASS")" \
		| curl -sS --proto '=https' -K - "${tls[@]}" "$@"
}

# ------------------------------------------------------------- firmware ----
# Read the tag through the vendored libsmbios (the same code path as the
# write, so what it reports is what the setter will act on).
tagtool_get() {
	[[ -x "$TAGTOOL" ]] || die "svctag binary missing - run ./scripts/build.sh"
	LIBSMBIOS_C_SO="$LIBSMBIOS_SO" "$TAGTOOL" get
}

# DMI view of the tag: cached at boot, so it lags a fresh NVRAM write.
dmi_tag() {
	command -v dmidecode >/dev/null 2>&1 || return 1
	dmidecode -s system-serial-number 2>/dev/null
}

# Parse trusted license structure with the same local boundary as the Python
# client. Reject DTDs before expansion; namespace prefixes are immaterial.
_license_field() {
	[[ -f "$LICENSE_XML" ]] || return 1
	python3 - "$LICENSE_XML" "$1" <<'PYXML'
import re
import sys
import xml.etree.ElementTree as ET


class NoDTDTreeBuilder(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("DTD declarations are not supported")


try:
    with open(sys.argv[1], "rb") as source:
        data = source.read(64 * 1024 * 1024 + 1)
    if len(data) > 64 * 1024 * 1024:
        raise ValueError("license exceeds the 64 MiB limit")
    root = ET.fromstring(data, parser=ET.XMLParser(target=NoDTDTreeBuilder()))
    ns = "{http://www.dell.com/2011/12G/licensing}"
    if root.tag != ns + "LicenseClass":
        raise ValueError("expected a Dell LicenseClass root element")
    tags = root.findall(".//" + ns + "ServiceTag")
    values = [(node.text or "").strip() for node in tags]
    if len(tags) != 1 or len(tags[0]) or not re.fullmatch(r"[A-Za-z0-9]{1,7}", values[0]):
        raise ValueError("expected exactly one 1-7 character alphanumeric ServiceTag")
except (OSError, ET.ParseError, ValueError) as exc:
    print(f"invalid license XML: {exc}", file=sys.stderr)
    sys.exit(1)
if sys.argv[2] == "signature":
    sys.exit(0 if root.find(".//{http://www.w3.org/2000/09/xmldsig#}Signature") is not None else 1)
print(values[0])
PYXML
}

license_tag() { _license_field tag; }
# Structural presence only; this is not cryptographic signature verification.
license_signature_present() { _license_field signature; }

# What the target tag should be: explicit config value, else from the XML.
desired_tag() {
	if [[ -n "${NEW_SERVICE_TAG:-}" ]]; then
		printf '%s\n' "$NEW_SERVICE_TAG"
	else
		license_tag
	fi
}

require_root() {
	[[ "$(id -u)" -eq 0 ]] || die "must run as root - prefix the command with sudo"
}

# Create a state directory without changing an existing directory's ownership
# or permissions. Callers run this in the account that will own the state.
prepare_state_dir() {
	local dir="$1"
	if ! (umask 077; mkdir -p -- "$dir"); then
		fail "cannot create state directory: $dir"
		return 1
	fi
	if [[ ! -d "$dir" || ! -w "$dir" || ! -x "$dir" ]]; then
		fail "state directory is not writable by $(id -un): $dir; choose a writable path in config"
		return 1
	fi
}

# Preserve the original tag before any write. Every failure is checked even
# when the function is used in an if/OR-list (where Bash suppresses errexit).
# Prints ONLY the completed backup path on stdout.
backup_tag() {
	local tag f captured host dmi
	if ! tag="$(tagtool_get)" || [[ -z "$tag" ]]; then
		warn "could not read tag for backup"
		return 1
	fi
	prepare_state_dir "$BACKUP_DIR" || return 1
	captured="$(date -Is)" || return 1
	host="$(hostname)" || return 1
	dmi="$(dmi_tag)" || dmi=unknown
	f="$(umask 077; mktemp "$BACKUP_DIR/original-tag-$(date +%Y%m%d-%H%M%S)-XXXXXX.txt")" || {
		fail "cannot create original-tag backup in $BACKUP_DIR"
		return 1
	}
	if ! printf 'original_service_tag=%s\ncaptured=%s\nhostname=%s\ndmi_tag=%s\n' \
		"$tag" "$captured" "$host" "$dmi" >"$f" || ! chmod 600 -- "$f"; then
		rm -f -- "$f"
		fail "could not finish original-tag backup"
		return 1
	fi
	ok "original tag ($tag) backed up: $f" >&2
	printf '%s\n' "$f"
}

# Confirm this is a Dell 12G box with an iDRAC reachable by IPMI.
probe_platform() {
	local vendor product
	if command -v dmidecode >/dev/null 2>&1; then
		vendor="$(dmidecode -s system-manufacturer 2>/dev/null || true)"
		product="$(dmidecode -s system-product-name 2>/dev/null || true)"
	else
		# Fall back to the DMI type 1 sysfs view.
		vendor="$(cat /sys/class/dmi/id/sys_vendor 2>/dev/null || true)"
		product="$(cat /sys/class/dmi/id/product_name 2>/dev/null || true)"
	fi
	printf '%s|%s\n' "$vendor" "$product"
}

# iDRAC firmware version + generation, via IPMI device info.
idrac_info() {
	ipmi mc info 2>/dev/null
}
