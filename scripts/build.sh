#!/usr/bin/env bash
# build.sh - install build deps if needed, fetch Dell libsmbios, compile svctag.
#
# Nothing is installed system-wide except the build dependencies themselves
# (gcc, cpio, ...). The libsmbios RPMs are extracted into vendor/, never
# installed: no legacy CentOS userland is introduced, and the Dell library
# never lands in /usr/lib.
#
# Usage:
#   ./scripts/build.sh --checksum-file FILE  # approved SHA-256 manifest
#   ./scripts/build.sh --no-deps              # never touch the package manager
#   ./scripts/build.sh --check-deps           # tools only; change nothing
#
# Normal builds require independently authenticated RPM digests. The default
# manifest is config/vendor-sha256.txt (or $B2PHANTOM_VENDOR_SHA256).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$HERE")"
VENDOR="$ROOT/vendor"
CACHE="$VENDOR/.rpm-cache"
SRC="$ROOT/src"
BIN="$ROOT/svctag"
CHECKSUM_FILE="${B2PHANTOM_VENDOR_SHA256:-$ROOT/config/vendor-sha256.txt}"

REPO_BASE="https://linux.dell.com/repo/hardware/Linux_Repository_14.04.00/platform_independent/rh60_64/firmware-tools"
VER="2.2.27-4.12.1.el6"

PKGS=(
	"libsmbios-${VER}.x86_64.rpm"
	"smbios-utils-bin-${VER}.x86_64.rpm"
)

NO_DEPS=0
CHECK_DEPS=0
declare -A RPM_SHA256=()
B2P_PART=""
B2P_STAGE=""

log()  { printf '\033[1;34m[build]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[warn ]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[error]\033[0m %s\n' "$*" >&2; exit 1; }

usage() {
	printf '%s\n' \
		'Usage: scripts/build.sh [--no-deps] [--checksum-file FILE]' \
		'       scripts/build.sh --check-deps' \
		'' \
		'Normal builds require a SHA-256 manifest obtained from an independently' \
		'trusted source. Default: config/vendor-sha256.txt, overridden by' \
		'B2PHANTOM_VENDOR_SHA256 or --checksum-file FILE.' \
		'--no-deps     Never install missing build tools.' \
		'--check-deps  Check required/optional tools only; no installation or download.'
}

parse_args() {
	local checksum_option_seen=0
	while [[ "$#" -gt 0 ]]; do
		case "$1" in
			--no-deps) NO_DEPS=1; shift ;;
			--check-deps) CHECK_DEPS=1; shift ;;
			--checksum-file|--checksum-file=*)
				[[ "$checksum_option_seen" -eq 0 ]] || die "--checksum-file specified more than once"
				checksum_option_seen=1
				if [[ "$1" == --checksum-file=* ]]; then
					CHECKSUM_FILE="${1#*=}"
					shift
				else
					[[ "$#" -ge 2 && -n "$2" && "$2" != -* ]] || die "--checksum-file needs a path"
					CHECKSUM_FILE="$2"
					shift 2
				fi
				[[ -n "$CHECKSUM_FILE" ]] || die "--checksum-file needs a nonempty path"
				;;
			-h|--help) usage; exit 0 ;;
			*) die "unknown argument: $1" ;;
		esac
	done
}

# Only explicit, complete expected digests are accepted. Computing hashes of
# newly fetched files is not a substitute for obtaining trusted values.
load_checksums() {
	[[ -f "$CHECKSUM_FILE" && -r "$CHECKSUM_FILE" ]] \
		|| die "missing or unreadable checksum manifest: $CHECKSUM_FILE; obtain independently authenticated RPM digests first"
	local line digest pkg required known line_no=0
	RPM_SHA256=()
	while IFS= read -r line || [[ -n "$line" ]]; do
		line_no=$((line_no + 1))
		line="${line%$'\r'}"
		[[ "$line" =~ ^[[:space:]]*(#.*)?$ ]] && continue
		if [[ ! "$line" =~ ^([[:xdigit:]]{64})[[:blank:]]+\*?([^[:space:]/]+)$ ]]; then
			die "invalid SHA-256 manifest entry at $CHECKSUM_FILE:$line_no"
		fi
		digest="${BASH_REMATCH[1],,}"
		pkg="${BASH_REMATCH[2]}"
		known=0
		for required in "${PKGS[@]}"; do
			[[ "$pkg" != "$required" ]] || known=1
		done
		[[ "$known" -eq 1 ]] || die "unexpected package in checksum manifest: $pkg"
		[[ ! ${RPM_SHA256[$pkg]+present} ]] || die "duplicate checksum manifest entry: $pkg"
		RPM_SHA256[$pkg]="$digest"
	done < "$CHECKSUM_FILE"
	for pkg in "${PKGS[@]}"; do
		[[ ${RPM_SHA256[$pkg]+present} ]] || die "checksum manifest is incomplete; missing: $pkg"
	done
}

verify_rpm() {
	local path="$1" pkg="$2" actual
	[[ -f "$path" && ! -L "$path" && -s "$path" ]] \
		|| die "RPM must be a nonempty regular file, not a symlink: $path"
	[[ ${RPM_SHA256[$pkg]+present} ]] || die "no expected SHA-256 for $pkg"
	actual="$(sha256sum < "$path")" || die "could not hash RPM: $path"
	actual="${actual%% *}"
	[[ "$actual" == "${RPM_SHA256[$pkg]}" ]] \
		|| die "SHA-256 mismatch for $pkg; refusing to use $path"
	log "SHA-256 matches manifest: $pkg ($actual)"
}

cleanup_build() {
	[[ -z "$B2P_PART" ]] || rm -f -- "$B2P_PART"
	[[ -z "$B2P_STAGE" ]] || rm -rf -- "$B2P_STAGE"
	return 0
}

# --------------------------------------------------------------- deps ------
# command name -> Debian package that provides it
DEP_PKGS=(
	"gcc:gcc"
	"curl:curl"
	"cpio:cpio"
	"rpm2cpio:rpm2cpio"
	"nm:binutils"
	"sha256sum:coreutils"
)
# Optional: needed by healthcheck/unlock, not by the build itself
OPT_PKGS=(
	"ipmitool:ipmitool"
	"dmidecode:dmidecode"
	"sudo:sudo"
)

missing_cmds() {
	local pair cmd
	for pair in "$@"; do
		cmd="${pair%%:*}"
		command -v "$cmd" >/dev/null 2>&1 || printf '%s\n' "$cmd"
	done
}

install_deps() {
	local -a cmds pkgs
	mapfile -t cmds < <(missing_cmds "${DEP_PKGS[@]}")
	if [[ "${#cmds[@]}" -eq 0 ]]; then
		return 0
	fi

	local pair cmd m
	pkgs=()
	for pair in "${DEP_PKGS[@]}"; do
		cmd="${pair%%:*}"
		for m in "${cmds[@]}"; do
			[[ "$m" == "$cmd" ]] && pkgs+=("${pair##*:}")
		done
	done

	warn "missing build deps: ${cmds[*]}"
	warn "packages needed   : ${pkgs[*]}"

	if [[ "$CHECK_DEPS" -eq 1 ]]; then
		return 1
	fi
	if [[ "$NO_DEPS" -eq 1 ]]; then
		die "deps missing and --no-deps was given; install: ${pkgs[*]}"
	fi

	command -v apt-get >/dev/null 2>&1 \
		|| die "not a Debian-family system; install manually: ${pkgs[*]}"

	local -a SUDO=()
	[[ "$(id -u)" -eq 0 ]] || SUDO=(sudo)

	log "installing: ${pkgs[*]}"
	"${SUDO[@]}" apt-get update -qq
	DEBIAN_FRONTEND=noninteractive "${SUDO[@]}" apt-get install -y -qq "${pkgs[@]}" \
		|| die "package install failed"

	mapfile -t cmds < <(missing_cmds "${DEP_PKGS[@]}")
	[[ "${#cmds[@]}" -eq 0 ]] || die "still missing after install: ${cmds[*]}"
	log "build deps satisfied"
}

report_optional_deps() {
	local -a opt_missing
	mapfile -t opt_missing < <(missing_cmds "${OPT_PKGS[@]}")
	if [[ "${#opt_missing[@]}" -gt 0 ]]; then
		warn "optional tools missing: ${opt_missing[*]}"
	else
		log "optional tools present"
	fi
}

smoke_test() {
	local out
	log "firmware read check (separate from build success)"
	if out="$("$BIN" get --lib "$LIB" 2>&1)"; then
		log "firmware read verified; current service tag: $out"
	else
		warn "build succeeded, but firmware read was not verified: $out"
	fi
}

main() {
	parse_args "$@"
	if [[ "$CHECK_DEPS" -eq 1 ]]; then
		local deps_status=0
		install_deps || deps_status=$?
		report_optional_deps
		[[ "$deps_status" -ne 0 ]] || log "required build tools present"
		return "$deps_status"
	fi

	# Validate all expected identities before installing tools or downloading.
	load_checksums
	install_deps
	report_optional_deps

	local pkg syms staged_lib
	trap cleanup_build EXIT
	mkdir -p "$VENDOR" "$CACHE"
	for pkg in "${PKGS[@]}"; do
		if [[ -e "$CACHE/$pkg" || -L "$CACHE/$pkg" ]]; then
			verify_rpm "$CACHE/$pkg" "$pkg"
			continue
		fi
		log "fetching $pkg"
		B2P_PART="$(mktemp "$CACHE/.${pkg}.part.XXXXXX")"
		curl --proto '=https' --proto-redir '=https' -fsSL \
			--retry 3 --retry-delay 2 --max-time 180 \
			-o "$B2P_PART" "$REPO_BASE/$pkg" \
			|| die "download failed: $REPO_BASE/$pkg"
		verify_rpm "$B2P_PART" "$pkg"
		mv -- "$B2P_PART" "$CACHE/$pkg"
		B2P_PART=""
	done

	# Snapshot and recheck the exact bytes consumed by the extractors in a
	# private staging directory. Verification/extraction/compile failures leave
	# existing output intact; publishing the checked files happens afterwards.
	B2P_STAGE="$(mktemp -d "$ROOT/.vendor-build.XXXXXX")"
	mkdir "$B2P_STAGE/rpms" "$B2P_STAGE/root"
	for pkg in "${PKGS[@]}"; do
		cp -- "$CACHE/$pkg" "$B2P_STAGE/rpms/$pkg"
		verify_rpm "$B2P_STAGE/rpms/$pkg" "$pkg"
	done
	log "extracting package bytes matched against the manifest into staging"
	for pkg in "${PKGS[@]}"; do
		rpm2cpio "$B2P_STAGE/rpms/$pkg" \
			| ( cd "$B2P_STAGE/root" && cpio -idm --quiet --no-absolute-filenames )
	done

	staged_lib="$B2P_STAGE/root/usr/lib64/libsmbios_c.so.2"
	[[ -e "$staged_lib" ]] || die "extraction did not produce libsmbios_c.so.2"

# ----------------------------------------------------------- symbol check --
# The whole point of this project: newer libsmbios builds ship without the
# setter, and a library that only reads tags cannot unlock anything.
	syms="$(nm -D --defined-only "$staged_lib" 2>/dev/null || true)"
	if [[ "$syms" == *sysinfo_set_service_tag* && "$syms" == *sysinfo_get_service_tag* ]]; then
		log "symbol check: get + set service tag present"
	else
		die "libsmbios_c.so.2 lacks the setter - wrong build, refusing to continue"
	fi

# ------------------------------------------------------------- compile -----
	log "compiling svctag"
	gcc -std=c11 -O2 -Wall -Wextra -o "$B2P_STAGE/svctag" "$SRC/svctag.c" -ldl \
		|| die "compilation failed"
	chmod 0755 "$B2P_STAGE/svctag"
	# Merge only package outputs; preserve unrelated local vendor content.
	# Publication is not atomic: a copy failure must be repaired before use.
	cp -a "$B2P_STAGE/root/." "$VENDOR/"
	mv -- "$B2P_STAGE/svctag" "$BIN"
	LIB="$VENDOR/usr/lib64/libsmbios_c.so.2"
	log "build complete"
	log "  binary : $BIN"
	log "  library: $LIB"

# -------------------------------------------------------------- smoke ------
	smoke_test
	log "next     : sudo ./scripts/healthcheck.sh"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
	main "$@"
fi
