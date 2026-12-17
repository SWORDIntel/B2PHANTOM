# WSMAN, or: talking to a BMC that only read half the manual

The tested iDRAC7 fw 2.65 systems expose the relevant license methods through
WSMAN, with no equivalent Redfish license endpoint observed. The reported
SSH failures also occurred after an Enterprise license import; they are not
evidence that the license tier determines SSH availability. That is the
context in which `idrac7-wsman.py` was developed.

Every method signature here was found by sending a plausible request and
reading the iDRAC's own complaint (`Missing required parameter X`) until it
stopped complaining. Those observations describe the tested firmware; they
are not a guarantee that other firmware versions accept the same inputs.

## The commands

| Command | What it does |
| --- | --- |
| `check` | reads Redfish `SKU`; with `--license` requires one valid tag binding, and exits `2` while the device tag disagrees |
| `import` | `DCIM_LicenseManagementService.ImportLicense`, base64, `ImportOptions=1`; `LIC900` = done, `LIC008` = tag not latched yet |
| `export-license` | writes the installed licence back out by `--entitlement-id` — proof the import actually stuck |
| `export-config` | LCC `ExportSystemConfiguration` to an NFS/CIFS share |
| `export-factory` | LCC `ExportFactoryConfiguration`; the file name must be **bare** (no extension), CIM format |
| `job-status` | reads one `DCIM_LifeCycleJob` by `--job JID_…` |

NFS is `--share-type nfs` (the default); CIFS is `--share-type cifs`. Both
take `--share-ip`, `--share-path` (the export path exactly, no trailing
slash), and `--file-name` (a bare filename with no path separators or `.`/`..`).
An export can only return verified success when `--verify-path` explicitly
names the local exported file on the actual mapping of that remote share,
including its filename. `--wait` defaults to `900` seconds, `--wait-interval`
to `10` seconds, and `--verify-grace` to `30` seconds. `--host` accepts a
hostname or IPv4/IPv6 address with optional port and rejects whitespace,
control characters, `/\?#@`, and leading-dash hostnames. `--tag` must be 1–7
ASCII alphanumeric characters and `--job` must match `JID_...`.

## TLS: the certificate from 2011

The factory certificate recorded on the test system was:

- self-signed,
- expired (valid 2011-06-07 → 2021-06-04),
- **RSA-1024**, which OpenSSL 3 refuses outright.

That certificate fails normal verification on the tested OpenSSL 3 setup;
adding it as a CA does not repair its weak key or validity period. This is
not a claim about every controller's current certificate. Disabling
verification (`curl -sk`) would send BMC credentials to an unauthenticated
peer. The client instead defaults to certificate verification, or accepts an
explicitly configured public-key pin.

curl enforces `--pinnedpubkey` even when chain verification is disabled.
With a pin alone, that key becomes the trust anchor. With a pin and
`--cacert`, both checks remain enabled. `--trust-cert` adopts the peer's key,
saves it when `--pin-file` is present, and immediately runs the authenticated
command. There is no review pause after printing the fingerprint. Establish
identity before invoking that option; use `--pin-cert` for a certificate
already obtained and checked independently. A mismatch later requires
investigation before replacement.

```bash
# adopt/use a key only after independently establishing the peer's identity
scripts/idrac7-wsman.py check --host 169.254.0.1 --user root \
    --trust-cert --pin-file config/idrac7.pin

# every later run
scripts/idrac7-wsman.py check --host 169.254.0.1 --user root \
    --pin-file config/idrac7.pin
```

| Flag | What it trusts |
| --- | --- |
| *(nothing)* | the system CA store; the recorded weak, expired certificate fails |
| `--pinned-pubkey sha256//…` | exactly that key |
| `--pin-cert cert.pem` | the key in a certificate you already hold |
| `--pin-file FILE` | the key recorded in FILE (written by `--trust-cert`) |
| `--cacert ca.pem` | a real chain — needs a valid cert installed in the BMC |
| `--insecure` | nothing; it says so on stderr, in words |

The shell side follows the same policy through `idrac_curl()` and
`idrac_pin()` in `scripts/common.sh`, driven by `IDRAC_TLS_PIN` (a
`sha256//…` literal or a regular readable file holding one pin line),
`IDRAC_TLS_CACERT` (a regular readable file), and `IDRAC_TLS_INSECURE`. The
Python client also resolves a pin file supplied through `IDRAC_TLS_PIN`; it
does not pass its pathname to curl as if it were a hash. Malformed trust
material, certificate verification errors (`rc=60`, `rc=83`) and pin
mismatches (`rc=90`) stop the affected check as non-retryable failures (`3` in
Python, `check_fail` in `healthcheck.sh`). Configuration/file errors return `4`.

The compatibility `import-license.py` wrapper preserves explicit CLI and
environment trust settings. When none selects a trust policy, it can use an
existing `config/pins/<host>.pin`. If that file is absent, normal certificate
verification remains enabled. No missing-file path adds `--insecure`.

Pins are per-device. A pin captured from one BMC will — correctly — refuse a
different one with `rc=90`:

```
curl: (90) SSL: public key does not match pinned public key
```

That is the feature working. Two BMCs on one LAN are two pins.

## Credentials: keep them out of `ps`

`--password` still works and prints a warning: process arguments can be
visible to other local users, subject to the host's process-access policy.
The other input paths are:

| Source | Use |
| --- | --- |
| `--password-file FILE` | first line is the password; warns if group/other readable |
| `IDRAC_PASS` | environment, for scripts and the postboot unit |
| terminal prompt | `getpass`, when neither is given and stdin is a TTY |

The secret reaches curl as a config file on **stdin** (`-K -`), never as an
argument:

```python
curl -sS --proto '=https' -K - …   # "user = \"root:calvin\"" on stdin
```

The earlier hardware investigation reported ten
`/proc/<curl-pid>/cmdline` samples during an export with zero password hits.
The current offline tests inspect the constructed arguments and stdin
without opening a connection. `--proto =https` limits the transfer protocol
to HTTPS.

License parsing uses the Dell licensing namespace rather than a literal
`lns` prefix. A missing, ambiguous or invalid ServiceTag binding is a usage
error; it cannot erase an explicit `--tag` constraint. XML request values
are serialized with escaping, and the XML parser rejects DTD declarations.

## Exports are asynchronous, and `4096` is not a receipt

`ReturnValue=4096` means *the iDRAC queued a job*. It does not mean a file
exists. The LC returns a job endpoint reference:

```xml
<n1:Job><wsa:EndpointReference>
  <wsman:ResourceURI>http://schemas.dell.com/wbem/wscim/1/cim-schema/2/DCIM_LifeCycleJob</wsman:ResourceURI>
  <wsman:SelectorSet>
    <wsman:Selector Name="InstanceID">JID_951006733750</wsman:Selector>
    <wsman:Selector Name="__cimnamespace">root/dcim</wsman:Selector>
  </wsman:SelectorSet>
</wsa:EndpointReference></n1:Job>
```

Poll it with a plain WS-Transfer `Get` on that URI and selector — no
enumeration session, no `Pull`, no context to expire:

```
JID_951008542095: Running 0% - Exporting Server Configuration Profile.
JID_951008542095: Failed 100% - Unable to copy the Server Configuration Profile to the network share.
```

Terminal states: `Completed` is success; `Failed`, `Completed with Errors`,
`Rejected`, `Cancelled`, `Killed` are not. Anything else keeps polling.

Then the local file check: the export commands snapshot the explicitly
mapped candidate paths before submitting the job and require a new or
changed file afterwards. They parse the complete XML and check the expected
configuration form: a `SystemConfiguration` profile for an SCP export, or
the expected `CIM` structure for a factory export. A truncated document or
an arbitrary XML root is not accepted as a backup.

The local file is supplied with `--verify-path`; `--share-path` alone is
not evidence that a same-named local directory is the remote share. These
checks establish job completion and basic artifact integrity. They do not
validate the full vendor schema, authenticate the exported device identity,
or demonstrate that the document can be restored.

| Exit | Meaning |
| --- | --- |
| `0` | export job completed and the explicitly mapped file passed the freshness, XML and structure checks |
| `2` | unverified queue-only result, still running, not inspectable from here, or tag not latched |
| `3` | operation failed, including an unusable export artifact |
| `4` | usage / configuration error |

`--no-wait` queues the export, prints `export NOT verified`, and returns `2`.
Scripts that previously treated its exit `0` as a completed backup must
handle this change. CLI usage errors return `4`, including a missing license
argument where required.

`job-status --job JID_…` reads any job later, including ones queued by
something else:

```bash
scripts/idrac7-wsman.py job-status --host 169.254.0.1 --user root \
    --job JID_941383795641 --pin-file config/idrac7.pin
```

## Earlier replay observations

The original investigation reported an Express controller awaiting POST
([context](troubleshooting.md#sys045-the-export-that-wasnt)) and a client run
against a mock endpoint replaying XML captured from fw 2.65. The recorded
output predates the stricter export verification added by the audit fixes:

```
ExportSystemConfiguration: ReturnValue=4096 []
job JID_MOCK01 queued - waiting up to 60s
  JID_MOCK01: Running 40% - Exporting Server Configuration Profile.
  JID_MOCK01: Completed 100% - Job completed successfully.
verified          : /tmp/mockshare/mock.xml (722 bytes, …)     exit=0
```

The original report also records missing-file (`3`) and inaccessible-share
(`2`) replay branches, plus live `rc=60`, `rc=90` and `SYS045` observations.
Those earlier runs were not repeated during the audit fixes.

## Current offline regression tests

Run `python3 -m unittest discover -s tests -v` and
`ruff check scripts/*.py tests/*.py` from the repository root.
The client tests use synthetic XML and blocked or substituted transport
entry points to check trust-policy precedence, pin-file handling, exact
license bindings, XML serialization, export structure, hostname validation,
and CLI status codes. They do not authenticate to a BMC or establish firmware
compatibility. See [the remediation record](audit-remediation-2026-12-16.md)
for the executed checks and remaining prerequisites.

## Method notes, for the next person

- `DCIM_LifeCycleJob` (capital C) is the URI the iDRAC hands back; plain
  `DCIM_LifecycleJob` is what a hand-written Get accepts. Both work; the
  code uses whichever it was given.
- The lifecycle log is `DCIM_LCLogEntry` (1024 entries, `RecordID`, no
  `Created` field on this firmware — it is `CreationTimeStamp`, offset
  `-360`). `DCIM_LifecycleLog` does not exist here; the fault is
  `Class not found`, which is the iDRAC's way of saying "nice guess".
- `DCIM_LCService.GetRemoteServicesAPIStatus` → `LC061 … is ready` before
  submitting work. Cheap, and it rules out "the LC was busy".
- Attribute writes take `Target`, not `FQDD`, and the canonical name is the
  instance ID form (`iDRAC.Embedded.1#NTPConfigGroup.1#NTP1`). The
  enumeration's `AttributeName` is a display key and will be rejected.
