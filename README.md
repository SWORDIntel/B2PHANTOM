![B2PHANTOM](assets/b2phantom-logo.png)

*Ring −2 doesn't need CentOS 6.*

Upgrade an iDRAC7 **Express** box to **Enterprise** from the running OS —
one ~17 KB binary, one `dlopen`, zero LiveDVDs, zero chroots, zero Python 2.

---

## why this exists

Every guide online: download a 1.3 GB CentOS 6 LiveDVD from 2013, boot it,
fight GNOME 2, chroot into a dead userland, run a Python 2.6 script, hope.

The actual operation is one Dell SMI call, sitting in `libsmbios_c.so.2`
the whole time. It was just locked behind 2013. `svctag` calls it directly:

```
svctag (built here) → vendor/libsmbios_c.so.2 → /sys/devices/platform/dcdbas
                        (el6 RPM, extracted,       (Dell's in-kernel driver
                         never installed)            fires the 0xB2 SMI)
```

The SMI write is strace-proven: a 52-byte command buffer — `SMI1` + `BSI1` +
port `0xB2` + the new tag — written to `dcdbas/smi_data`, length to
`dcdbas/smi_data_buf_size`, trigger via `dcdbas/smi_request`. `/dev/mem` is
only *read* (low-memory probe). The firmware trusts a magic string, not a
signature: the SMI is unsigned. The license, by contrast, is RSA-signed —
that asymmetry is the entire trick. You can't forge the license, so you
make the box claim the identity a real signed license already covers.

**The cost, stated plainly:** you set a duplicate service tag. Warranty,
support, and Dell's "downloads for my tag" will resolve to someone else's
server. Never do this to a box under contract.

## quick start

Create a private configuration from `config/idrac7.conf.example` and set
the credentials and TLS trust for your own controller. The build also
requires independently authenticated SHA-256 values for its vendor RPMs:
copy `config/vendor-sha256.txt.example` to `config/vendor-sha256.txt` and
populate it before building. The example deliberately contains no invented
digests; a missing or incomplete manifest stops the build before package
installation or downloads. Both local files are gitignored.

```bash
./setup.sh              # run as the normal user; hardware steps use sudo

# manual path:
./scripts/build.sh --check-deps    # inspect required/optional tools without changes
./scripts/build.sh                 # trusted manifest + deps + verified RPMs + compile
sudo ./scripts/healthcheck.sh      # read-only prerequisite checks
sudo ./scripts/unlock.sh           # backup tag -> write -> verify
./scripts/setup-onboot.sh          # arm one-shot postboot job (--linger for boot start, --remove to disarm)
sudo systemctl reboot              # iDRAC re-latches the tag at POST
```

The postboot job runs in the installing user's systemd manager and writes a
private log without requiring a desktop or terminal emulator. It starts on
the next user-manager start, normally at login; `setup-onboot.sh --linger`
also enables that manager at boot. After the configured delay it checks the
iDRAC and imports the license over WSMAN. Only a successful import disables
and removes the job. A failure retains the unit and diagnostics.
`postboot-terminal.sh` remains an optional way to display a manual run.

## how the parts fit

| Part | Job |
| --- | --- |
| `setup.sh` | interactive whiptail/text guide gating build -> healthcheck -> unlock -> postboot job |
| `svctag` | read/write/check the service tag via `dlopen`'d libsmbios (exits `4` if readback is unavailable after write) |
| `build.sh` | validates a trusted checksum manifest, verifies cached/downloaded RPMs, checks the required symbol, compiles; `--check-deps` / `--no-deps` / `--checksum-file` |
| `healthcheck.sh` | root, platform, `dcdbas`, `/dev/mem`, TLS and tag checks; checks for a signature marker, not cryptographic validity |
| `unlock.sh` | fails closed on healthcheck; backs up tag to `backups/`, writes, resets iDRAC, verifies |
| `setup-onboot.sh` | installs user service on `default.target` (with `--linger` / `--remove`); refuses symlinked unit targets |
| `postboot-check.sh` | headless bounded retry runner with private logs; removes the user unit only after import succeeds |
| `postboot-terminal.sh` | optional display-session terminal wrapper around `postboot-check.sh` with headless fallback |
| `idrac7-wsman.py` | remote WSMAN client: check / import / export-license / export-config / export-factory / job-status |
| `import-license.py` | thin compatibility wrapper for `idrac7-wsman.py` used by `postboot-check.sh` |
| `reset-playbook.sh` | preflight + post-wipe restore over the host's local KCS interface (`-I open`) |

### Remote control (WSMAN) — no console, no chroot

The tested iDRAC7 fw 2.65 systems expose the relevant license methods through
WSMAN. The observed SSH failures occurred with both license tiers and are
not a reliable way to identify which tier is installed.

Credentials stay out of `argv` (`ps` shows it): the client takes
`--password-file`, `IDRAC_PASS`, or a prompt, and hands the secret to curl on
stdin. Certificate verification is enabled by default. The test systems'
self-signed, expired RSA-1024 certificates require a verified public-key pin
or a replacement certificate acceptable to the configured CA policy.
`--trust-cert` adopts the peer's key and immediately runs the authenticated
request, also saving it when `--pin-file` is supplied. Establish the device
identity before invoking it; there is no confirmation pause after the
fingerprint is printed. `--pin-cert` accepts a certificate already obtained
and checked independently.

```bash
export IDRAC_PASS=...

# adopt/use the key only after independently establishing the BMC's identity
scripts/idrac7-wsman.py check --host 169.254.0.1 --user root \
    --trust-cert --pin-file config/idrac7.pin

# does the BMC see the tag the license binds to? (exit 2 = not yet)
scripts/idrac7-wsman.py check --host 169.254.0.1 --user root \
    --license licenses/License.xml --pin-file config/idrac7.pin

# import the license (LIC900 once the tag has latched)
scripts/idrac7-wsman.py import --host 169.254.0.1 --user root \
    --license licenses/License.xml --pin-file config/idrac7.pin

# full LCC config export to NFS — the pre-reset backup
scripts/idrac7-wsman.py export-config --host 169.254.0.1 --user root \
    --share-ip 192.168.1.91 --share-path /srv/idrac-export \
    --file-name t320-idrac-config.xml --pin-file config/idrac7.pin \
    --verify-path /srv/idrac-export/t320-idrac-config.xml
```

`ReturnValue=4096` is a promise to do something, not a receipt. The export
commands follow the `DCIM_LifeCycleJob` instance to a terminal state and then
check the explicitly mapped local file for freshness, complete XML and the
expected configuration structure. A failed job exits `3`, for example:

```
ExportSystemConfiguration: ReturnValue=4096 []
job JID_951008542095 queued - waiting up to 90s
  JID_951008542095: Failed 100% - Unable to copy the Server Configuration
  Profile to the network share.
job failed: ... [SYS045]
```

Exit codes: `0` verified, `2` still running / cannot inspect the share,
`3` failed, `4` misuse. `job-status --job JID_…` reads any job later, and
`--no-wait` queues without verification and returns `2`. Export exit `0`
establishes the file checks above; it does not prove full schema compliance,
device identity or restorability. `--verify-path` must point to the actual
local exported file; a similarly named local folder is not
assumed to be that share.

→ **[WSMAN in depth](docs/wsman.md)** — TLS pinning, credential handling,
the job state machine, and how the happy path was proven without a
cooperating BMC.
→ **[SYS045, the export that wasn't](docs/troubleshooting.md#sys045-the-export-that-wasnt)** —
four kinds of evidence and one licence gate.

### Restart, factory reset and recovery

A sustained front-panel **i-button** press restarts the iDRAC and preserves
its saved settings. A host power drain also does not establish that users or
configuration have been erased. These are different operations from a
factory-default reset; see [Dell's reset documentation](https://www.dell.com/support/kbdoc/en-us/000126703/how-to-reset-the-internal-dell-remote-access-controller-idrac-on-a-poweredge-server).

On the tested T320, importing the LCC factory CIM queued a job but left a
probe setting unchanged. No working factory-reset operation was established
through the WSMAN/Redfish paths tried on that system. This observation does
not establish that all firmware interfaces lack a factory-reset method.

`reset-playbook.sh` provides **preflight and recovery**, not the reset itself.
Run preflight on the managed host before maintenance that depends on its
local KCS recovery interface. Keep its output, the original configuration and
a verified export. Run restore only when you intend to replace the account
and network settings with the configured recovery values. A normal iDRAC
restart does not require that restoration. Restore requires a controlling
terminal before any settings are changed and uses ipmitool's interactive
new-password prompt. Enter the password intended for the configured BMC
account and keep `IDRAC_PASS` in sync; the script does not put the new password
in process arguments or verify the later remote login.

Tag visibility after a write:

| Observer | Updates |
| --- | --- |
| `svctag get` | instantly |
| `dmidecode` / DMI | next boot (BIOS populates SMBIOS at POST) |
| iDRAC Redfish `SKU` | next POST; BMC cold reset usually does **not** refresh it |

If a warm reboot doesn't latch it: power off, pull both power cords ~30 s
(drop the standby rail), power back on.

## configuration

Copy `config/idrac7.conf.example` → `config/idrac7.conf`, `chmod 600`.
The template leaves the password empty; keys: `LICENSE_XML`, `NEW_SERVICE_TAG`,
`IDRAC_HOST`, `IDRAC_USER`, `IDRAC_PASS`, `IDRAC_TLS_PIN`, `IDRAC_TLS_CACERT`,
`IDRAC_TLS_INSECURE`, `IDRAC_IP_SOURCE`, `IDRAC_IP_ADDR`, `IDRAC_NETMASK`,
`IDRAC_GATEWAY`, `IDRAC_NIC`, `IPMITOOL`, `IPMI_EXTRA_ARGS`,
`POSTBOOT_DELAY`, `POSTBOOT_RETRIES`, `POSTBOOT_RETRY_SLEEP`, `IDRAC_RESET`,
`IDRAC_RESET_WAIT`, `BACKUP_DIR`, `LOG_DIR`, and `STRICT_TAG_MATCH`.
`IDRAC_TLS_PIN` takes either a `sha256//...` value or a regular readable file
containing exactly one `sha256//...` pin line. `IDRAC_TLS_CACERT` must be a
regular readable file. Without a pin or custom CA, clients use normal
certificate verification. Certificate validation errors and pin mismatches fail
the healthcheck gate. `IDRAC_TLS_INSECURE=yes` is an explicit opt-out; it
emits a warning (a supplied pin still applies). The compatibility importer
preserves the caller's TLS policy and only uses `config/pins/<host>.pin` as a
fallback when no trust option was selected.

## restoring

`unlock.sh` requires a readable current tag and a successfully written,
private backup in `BACKUP_DIR` before invoking a write. `--dry-run` ends
before creating a backup or changing hardware. The raw `svctag` binary has
no backup facility: retain the recorded original value before using it
directly. `--lib` (or `LIBSMBIOS_C_SO`, defaulting to
`vendor/usr/lib64/libsmbios_c.so.2`) must contain a path separator and point
to a regular file; non-regular targets (directories, FIFOs) are rejected
before `dlopen`. A failed or unreadable post-write verification is reported
as a failure (exit `3` on mismatch/rejection, exit `4` when readback is
unavailable), even when the vendor setter itself reported success.

## files

```
B2PHANTOM/
├── assets/b2phantom-logo.png        README header banner
├── setup.sh                         TUI/text guide
├── svctag                           compiled binary (gitignored)
├── src/svctag.c                     dlopen + get/set/check, ~390 lines
├── scripts/
│   ├── build.sh                     manifest + RPM SHA-256 + compile
│   ├── common.sh                    config, TLS, backup, XML helpers
│   ├── healthcheck.sh               read-only prerequisite gate
│   ├── unlock.sh                    backup -> NVRAM tag write -> verify
│   ├── setup-onboot.sh              systemd --user unit installer
│   ├── postboot-check.sh            headless bounded retry runner
│   ├── postboot-terminal.sh         optional display terminal wrapper
│   ├── reset-playbook.sh            local KCS preflight + restore
│   ├── idrac7-wsman.py              remote WSMAN client (docs/wsman.md)
│   └── import-license.py            thin wrapper kept for postboot-check.sh
├── docs/{wsman,troubleshooting,firmware}.md
├── docs/audit-remediation-2026-12-16.md
├── config/idrac7.conf.example
├── config/vendor-sha256.txt.example
├── licenses/License.xml
├── tests/test_{wsman,shell,native_build}.py
└── vendor/ backups/ logs/ exports/ recovery/ config/{idrac7.conf,vendor-sha256.txt,*.pin,pins/}  all gitignored
```

## troubleshooting

| Symptom | Fix |
| --- | --- |
| `lacks sysinfo_set_service_tag` | wrong libsmbios — build.sh refuses; it needs Dell's el6 2.2.27 |
| write rc=0, tag unchanged | VM / WSL / kernel lockdown — must be bare metal |
| iDRAC still shows old tag | no POST since the write; reboot, then pull power cords |
| import says `LIC008` | binding mismatch — tag not latched yet; the postboot job retries ~10 min |
| no postboot popup | the installed service is headless; inspect the user journal and private postboot log |
| build reports missing/invalid checksum manifest | provision independently authenticated RPM digests; see `config/vendor-sha256.txt.example` |
| setup reports an unwritable log directory | use a directory owned by the installing user; configuration reads do not repair old directory ownership |

### The POST warning after a tag change (normal, no bypass button)

On the first boot after the tag write, the 12G Lifecycle Controller may
stop POST with a plain message like *"this license doesn't support
motherboard swap"* and no visible way past it. The system has not broken:
the LCC is reacting to the changed service tag as if the motherboard were
swapped, and without an LCC entitlement it just complains. Power through it
(a keystroke or timeout clears it; if truly stuck, power off/on once) and
continue booting. The warning stops once the iDRAC re-latches the new tag
and the license imports.

### Observed GUI/SSH failures on two systems (2.65.65.65)

On both fleet boxes the web GUI (`/start.html` 404) and SSH password logins
fail for *every* account with or without the Enterprise license, before and
after a same-version reflash. Redfish/WSMAN/IPMI remained the usable paths on
those systems. The observed SSH failure is not evidence that Express always
disables SSH, and an i-button restart is not a factory-default reset.

| Additional symptom | Check |
| --- | --- |
| curl rc=60 / rc=83 / `key too weak` | factory RSA-1024 cert or unverified issuer — pin it (`--trust-cert --pin-file`) or supply `--cacert` |
| curl rc=90 | key mismatch: establish why the identity changed before explicitly replacing the pin |
| export `SYS045` | the LC never reached the network; check `DCIM_License` — network-share SCP export wants Enterprise |
| export `4096` then silence | `4096` is *queued*; `job-status --job JID_…` |

→ **[the long version](docs/troubleshooting.md)** — every symptom with its
diagnosis, how each conclusion was established, and the one-line commands
that produce the evidence.

## validation

The audit fixes and qualification pass have an offline regression suite
(67 tests: 26 Python, 25 shell, 16 native/build) and static/lint checks:

```bash
python3 -m unittest discover -s tests -v
for f in setup.sh scripts/*.sh; do bash -n "$f" || exit 1; done
shellcheck -x -P scripts setup.sh scripts/*.sh
gcc -std=c11 -O2 -Wall -Wextra -Wpedantic -Wstrict-aliasing=2 -Werror -fanalyzer -c src/svctag.c -o /dev/null
clang -std=c11 -O2 -Wall -Wextra -Wpedantic -Werror --analyze src/svctag.c -o /dev/null
ruff check scripts/*.py tests/*.py
git diff --check
```

It covers parsing, trust policy, failure propagation, ASan/UBSan offline
native checks, `systemd-analyze verify` on generated inert units, and mocked
shell integration. It does not qualify hardware writes, real vendor
libraries, reboots, controller restoration or firmware compatibility. Publisher
provenance for the historical Dell RPMs also remains unestablished (repo HTTPS
probes timed out; cached 2013 `V3 DSA/SHA1` signatures lack a trusted key and
are rejected by Debian 13 crypto policy), so the fail-closed SHA-256 manifest
gate remains enforced. The audit finding dispositions and remaining
prerequisites are recorded in
[the remediation record](docs/audit-remediation-2026-12-16.md).

### Earlier reported hardware observations

Dell PowerEdge T420, BIOS 2.9.0, Debian 13, gcc 16 — iDRAC7 Express fw
2.65. Tag `3M9M002 → 9QYZF42`, `rc=0`, read-back confirmed; WSMAN import
call validated live (returns `LIC008` until POST); export jobs followed
live to `SYS045`; the verified-success path exercised end to end against a
replay of the captured fw 2.65 XML (the hardware is still on Express,
awaiting its POST). Naming credit for B2PHANTOM goes to a model with taste
in firmware puns; the license approach and XML come from
[tnweaver/Dell-iDRAC-7-Enterprise-Steps](https://github.com/tnweaver/Dell-iDRAC-7-Enterprise-Steps).
