# Audit remediation — 16 December 2026

This change set follows the source audit of
`38d11012ef418e93aedb48f0eead3c5131c9ee19`. It tightens host safety, trust
policy, input parsing and failure reporting. Validation uses offline
fixtures and inert substitutes for network, firmware and service actions.
It does not establish hardware or firmware compatibility.

## Finding dispositions

The IDs below refer to the 16 December audit. “Implemented” means the source
change is present and has been reviewed and checked within the offline
scope described below; it is not a claim of a successful live BMC operation.

| Finding | Disposition | Change or remaining action |
| --- | --- | --- |
| B2P-01: historical credential | Operational action remains | The example configuration now has an empty password. A historical exposed credential still requires rotation and a reuse review. Existing Git history was not rewritten; no credential value is reproduced here. |
| B2P-02: implicit insecure wrapper | Implemented | The importer retains explicit CLI/environment TLS policy. A missing conventional pin file leaves certificate verification enabled. |
| B2P-03: TLS mismatch only warned | Implemented | Pin mismatches and certificate/CA validation errors fail the healthcheck gate. |
| B2P-04: environment pin path | Implemented | Python resolves `IDRAC_TLS_PIN` file content and project-relative paths consistently with the shell. |
| B2P-05: recovery binary reset | Implemented | Recovery loads configuration before resolving the selected executable; preflight and restore both require the local KCS transport. |
| B2P-06: backup failure ignored | Implemented | Read, create, write and permission failures propagate explicitly; the wrapper refuses the write without a completed backup. |
| B2P-07: wrong user/state ownership | Implemented | Setup and service installation run as the intended user. Configuration loading creates no directories; privileged steps are elevated individually. Existing directory ownership is not silently changed. |
| B2P-08: headless job not activated | Implemented | The user unit targets `default.target` and runs the headless checker directly. `--linger` permits the user manager to start at boot. |
| B2P-09: terminal/display selection | Implemented | The optional terminal wrapper uses the caller's session display and available emulator, with direct execution as fallback. The installed service needs no terminal. |
| B2P-10: hidden missing config | Implemented | Missing configuration is reported with setup instructions; its error is not discarded. |
| B2P-11: failure output lost | Implemented | Menu commands run as argument arrays inside an explicit status capture. Failure output is displayed and failed steps remain pending. |
| B2P-12: unsupported whiptail option | Implemented | Output uses the supported scrollable message-box options. |
| B2P-13: incomplete XML accepted | Implemented | Exports require an explicit local file mapping, freshness, complete XML parsing and the expected SCP/CIM structure. Full schema validation and restorability remain outside these checks. |
| B2P-14: license tag parse fail-open | Implemented | The Dell LicenseClass namespace and exactly one valid ServiceTag are required. An invalid license cannot erase an explicit expected-tag constraint. |
| B2P-15: unreadable write result | Implemented; static branch validation | Native code reports exit `4` when the setter succeeds but readback is unavailable. This branch was reviewed and compiled; no hardware write or vendor-call simulation was executed. |
| B2P-16: ignored CLI input | Implemented | The entire native command is validated before loading a library. Unknown options, excess operands and invalid tags are rejected. |
| B2P-17: unauthenticated RPM identity | Gate implemented; trusted inputs required | Normal builds require a complete independently authenticated SHA-256 manifest before dependency installation or downloads. Cache and download bytes are verified before extraction, including the private staged copies. Real vendor digests still need provisioning. |
| B2P-18: new password in argv | Implemented | Restore requires a controlling terminal before mutation and invokes ipmitool's native new-password prompt without a password argument. The entered password must be kept consistent with private configuration. |
| B2P-19: restart described as factory reset | Corrected | README and recovery guidance distinguish the i-button restart, power drain and factory-default reset. |
| B2P-20: unescaped XML values | Implemented | Request elements are constructed through ElementTree serialization, including ordinary special characters. |
| B2P-21: inconsistent misuse/errors | Implemented | Missing command parameters and configuration errors return `4`; transport/protocol failures have explicit status handling. |
| B2P-22: dependency check false success | Implemented | `--check-deps` returns nonzero when required tools are missing and performs no installation/download. |
| B2P-23: smoke test library selection | Implemented | The smoke check passes the resolved absolute vendor library path. A build result is reported separately from firmware-read verification. |

## Behavior changes to account for

Run `./setup.sh` and `./scripts/setup-onboot.sh` as the user who should own
the postboot job. Setup requests `sudo` for the privileged steps. If an older
root invocation left an unwritable log directory, select a user-writable
`LOG_DIR` or deliberately repair that directory outside this workflow.

The installed service is headless. Without lingering, it starts when the
user manager starts at login; with `--linger`, that can happen at boot. Only
successful completion removes the unit. Configuration, authentication and
other permanent errors stop the run; retryable results use the configured
attempt limit. Logs remain available for diagnosis. Use
`setup-onboot.sh --remove` to disarm a retained unit. The former
`REBOOT_AFTER` configuration entry was unused and has been removed from the
template; host reboot remains an explicit operator action.

The configuration template contains no default password. Set the current
credential in the private configuration, keep mode `0600`, and establish
the controller's TLS identity. Normal certificate verification is the
default. A pin does not become trustworthy merely because it was captured
from the network; first-contact and replacement pins require an independent
identity check. `--trust-cert` adopts and uses the peer's key immediately;
it does not wait for fingerprint approval before the authenticated request.
Use `--pin-cert` for a certificate already obtained and checked independently.
An explicit insecure option remains visible as an opt-out.

Export verification requires `--verify-path` with the exact local filename
on the actual remote-share mapping. A queued export using `--no-wait`
returns `2`, not `0`. A completed job whose output is inaccessible or whose
mapping was not supplied is also unverified. Full XML parsing and basic
profile structure checks do not prove that a backup is suitable for a
particular machine or can be restored.

Recovery restore is interactive. It checks for a controlling terminal
before changing settings, then lets ipmitool prompt for the new password.
It does not automatically copy `IDRAC_PASS` into that prompt, and it does not
prove a subsequent remote login works. Preflight and restore use the same
configured ipmitool binary and the local KCS interface.

Native argument validation happens before any vendor library is loaded.
Scripts that relied on ignored arguments now fail. `unlock.sh --dry-run`
finishes before a backup, write, reset or post-write assertion. The raw
native binary does not create a backup; only the wrapper enforces that
prerequisite.

## Vendor dependency prerequisite

Use `config/vendor-sha256.txt.example` to prepare a private manifest from
independently authenticated digest information. Supply it at
`config/vendor-sha256.txt`, through `B2PHANTOM_VENDOR_SHA256`, or with
`scripts/build.sh --checksum-file FILE`. The template intentionally has no
placeholder digest that could be mistaken for an authenticated value.

A hash computed from the same untrusted download only records those bytes;
it does not authenticate the package. This change does not assert that the
old RPMs have been compromised, or that they have now been independently
validated. If suitable identity evidence is unavailable, the normal build
remains blocked. The check-only tools mode does not need this manifest.

Verified packages are extracted and compiled in private staging. Publication
copies generated package output into `vendor/` while preserving unrelated
content; the final copy is not an atomic directory transaction. No real
vendor package was downloaded, extracted or loaded during this change set.

## Validation

Executed on Python 3.13.5, GCC 16.1.0, Clang 19.1.7, ShellCheck 0.10.0,
Ruff, and systemd 257 (Debian GNU/Linux 13):

| Check | Result |
| --- | --- |
| Combined offline regression suite | 67 tests passed: 26 Python, 25 shell and 16 native/build |
| Bash syntax | All 9 Bash files passed individual checks |
| ShellCheck (`shellcheck -x -P scripts`) | Passed with zero warnings across `setup.sh` and `scripts/*.sh` |
| Native compilation and GCC analyzer | Passed with C11, strict warnings, `-Werror` and `-fanalyzer`; no diagnostics |
| Clang static analyzer and sanitizers | Passed `--analyze` and `-fsanitize=address,undefined` with no diagnostics; GCC ASan/UBSan runtime test passed |
| Python linting (`ruff check`) | Passed across `scripts/*.py` and `tests/*.py` |
| Generated user unit | Passed `systemd-analyze verify` using an inert fixture |
| Whitespace/error check | `git diff --check` passed |

The following checks are local and do not install a service or connect to a
BMC:

```bash
python3 -m unittest discover -s tests -v
for b2p_script in setup.sh scripts/*.sh; do bash -n "$b2p_script" || exit; done
shellcheck -x -P scripts setup.sh scripts/*.sh
gcc -std=c11 -O2 -Wall -Wextra -Wpedantic -Wstrict-aliasing=2 -Werror -fanalyzer -c src/svctag.c -o /dev/null
clang -std=c11 -O2 -Wall -Wextra -Wpedantic -Werror --analyze src/svctag.c -o /dev/null
ruff check scripts/*.py tests/*.py
git diff --check
```

An independent qualification review also checked all changed files and
resolved additional defects before merge:

- Isolated `PATH` in `test_terminal_wrapper_preserves_display_and_selects_installed_terminal`
  so host-installed `konsole` does not shadow stubs, and added coverage for
  Wayland-only headless fallback.
- Added null function-pointer guards, `argc`/`argv[0]` validation, `valid_tag`
  null guard, and `S_ISREG` regular-file verification for `--lib` in
  `src/svctag.c`, resolving Clang Static Analyzer diagnostics and rejecting
  directories or FIFOs before `dlopen`.
- Aligned `scripts/common.sh:idrac_pin` and `IDRAC_TLS_CACERT` checks with
  `scripts/idrac7-wsman.py` to require regular readable files and exactly one
  valid `sha256//` pin line without trailing tokens.
- Fixed `scripts/reset-playbook.sh preflight` so empty `ipmi lan print 1`
  matches do not abort under `pipefail`, and resolved ShellCheck diagnostics
  across `setup.sh` and `scripts/*.sh`.
- Guarded `scripts/postboot-check.sh` against post-disable `daemon-reload`
  errors turning a completed import into a failure exit, blocked symlink unit
  targets in `scripts/setup-onboot.sh`, and redirected `setup.sh` status probe
  stdin from `/dev/null`.
- Rejected leading-dash hostnames in `scripts/idrac7-wsman.py:normalize_host`,
  classified curl `rc=83` (SSL issuer check failed) as non-retryable exit `3`,
  and stripped whitespace on `IDRAC_TLS_INSECURE` in `scripts/import-license.py`.

The shell syntax loop checks every script individually. The unittest suite
uses standard-library Python,
temporary directories and inert command substitutes. Native CLI tests run
only inputs that terminate before library loading, or use an absent/non-regular
library path as a control, plus an ASan/UBSan-instrumented native binary
test. The build smoke test uses an inert argument recorder. No test calls an
actual vendor setter.

The shell tests cover successful and failed backup creation, propagation
inside Bash conditionals, TLS gate failures, strict pin-file parsing, visible
setup errors, local recovery selection and preflight tolerance,
password-argument exclusion, headless unit generation, symlink unit refusal,
terminal fallback, retry limits and success/failure cleanup. The Python tests
cover secure defaults and configured trust, pin-file handling,
namespace-aware license input, bounded XML parsing, request serialization,
export rejection/acceptance, hostname validation and predictable statuses.
The native/build tests cover strict input rejection, non-regular `--lib`
rejection, ASan/UBSan offline execution, compiler diagnostics, manifest
validation, integrity checks before extraction and correct tool-check
status.

Hardware writes and readback, a real controller reset, the interactive
password exchange with the installed ipmitool, boot/login activation,
real RPM compatibility and firmware responses remain untested in this
environment. Publisher provenance for the vendor RPMs could not be established:
`https://linux.dell.com/repo/...` timed out on HTTPS probes, and cached 2013
RPM `V3 DSA/SHA1` signatures lack a trusted key (`NOKEY`) and are rejected
by Debian 13 crypto policy; the fail-closed SHA-256 manifest gate remains
enforced. Historical hardware observations remain identified as earlier
reports in the documentation.

## Operational follow-up

1. Rotate the credential identified in the original audit and review where
   it was reused. Removing a line from the current branch does not remove
   historical exposure. History cleanup is a separate coordinated action
   and cannot invalidate copies that others already hold.
2. Provision independently authenticated vendor digests before attempting
   a normal build.
3. Qualify the changed behavior on an appropriate maintenance system before
   relying on recovery or unattended postboot operation.

The restart distinction follows [Dell's reset documentation](https://www.dell.com/support/kbdoc/en-us/000126703/how-to-reset-the-internal-dell-remote-access-controller-idrac-on-a-poweredge-server).
The password-prompt behavior was checked against
[ipmitool 1.8.19 source](https://github.com/ipmitool/ipmitool/blob/IPMITOOL_1_8_19/lib/ipmi_user.c).
The output-widget change follows the
[Debian whiptail option definitions](https://sources.debian.org/src/newt/0.52.25-2/whiptail.c/).
