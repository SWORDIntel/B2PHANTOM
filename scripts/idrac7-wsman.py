#!/usr/bin/env python3
"""idrac7-wsman.py - remote iDRAC7 operations over WSMAN.

The project's tested iDRAC7 firmware 2.65 system answered these WSMAN
operations while on Express. That system exposed no Redfish license
endpoint and refused SSH/racadm in the tested configuration.

Commands:
  check           read the iDRAC's service tag (Redfish SKU), compare to --tag
  import          import a license XML (base64, ImportOptions=1)
  export-license  export the installed license by EntitlementID
  export-config   LCC ExportSystemConfiguration to an NFS/CIFS share
  export-factory  LCC ExportFactoryConfiguration to an NFS/CIFS share
  job-status      read one lifecycle job (JID_...)

TLS: certificate verification is on by default. The certificate observed
on the project's tested system was self-signed and expired (2011-2021).
A verified public-key pin can be used for that configuration. curl's
--pinnedpubkey is enforced independently of -k, so in pin-only mode the
pin becomes the trust anchor:

  # establish peer identity independently first: this adopts and uses the key immediately
  idrac7-wsman.py check --host H --user root --trust-cert --pin-file idrac7.pin
  # every later run
  idrac7-wsman.py check --host H --user root --pin-file idrac7.pin

`--pin-cert FILE` derives the pin from a certificate you already hold,
`--cacert` does full chain verification (needs a valid cert in the iDRAC),
and `--insecure` switches verification off and says so on stderr.

Credentials: --password still works but is visible in `ps`; prefer
--password-file, IDRAC_PASS in the environment, or the interactive prompt.
The secret is handed to curl as a config file on stdin (-K -), never on argv.

Jobs: LCC exports are asynchronous - ReturnValue=4096 means the iDRAC queued
the job, not that a file reached the share. The export commands therefore
track the DCIM_LifecycleJob instance to a terminal state and then validate
the fresh XML file at the explicitly supplied local --verify-path.

Exit codes: 0 ok, 2 retryable (tag not latched / job still running /
unverified), 3 failed, 4 usage or configuration error.
"""
import argparse
import base64
import binascii
import getpass
import hashlib
import ipaddress
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

WSMAN = "/wsman"
CIM = "http://schemas.dmtf.org/wbem/wscim/1/cim-schema/2/root/dcim"
LIC_SVC = f"{CIM}/DCIM_LicenseManagementService"
LC_SVC = f"{CIM}/DCIM_LCService"
JOB_RES = f"{CIM}/DCIM_LifecycleJob"      # the URI a plain Get accepts
ACT_GET = "http://schemas.xmlsoap.org/ws/2004/09/transfer/Get"
SOAP_NS = "http://www.w3.org/2003/05/soap-envelope"
WSA_NS = "http://schemas.xmlsoap.org/ws/2004/08/addressing"
WSMAN_NS = "http://schemas.dmtf.org/wbem/wsman/1/wsman.xsd"
LICENSE_NS = "http://www.dell.com/2011/12G/licensing"
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAX_XML_BYTES = 64 * 1024 * 1024

for _prefix, _namespace in (("s", SOAP_NS), ("wsa", WSA_NS), ("wsman", WSMAN_NS)):
    ET.register_namespace(_prefix, _namespace)

# Filled once by configure_tls(): curl flags that carry policy.
TLS_ARGS = []

JOB_OK = {"Completed"}
JOB_BAD = {"Failed", "Completed with Errors", "Rejected", "Cancelled", "Killed"}

CURL_HINTS = {
    6: "DNS resolution failed for the iDRAC host",
    7: "connection refused - is the iDRAC answering on 443?",
    28: "timed out",
    35: "TLS handshake failed",
    60: "TLS certificate verification failed. Use a valid certificate and "
        "trusted CA, or an independently verified public-key pin. "
        "--trust-cert explicitly adopts the peer's current certificate; "
        "--insecure disables certificate verification.",
    90: "pinned public key mismatch - the iDRAC presented a different key "
        "than the one pinned (certificate replaced, or the wrong host)",
}


class CurlError(RuntimeError):
    def __init__(self, rc, msg, http_status=None):
        self.rc = rc
        self.http_status = http_status
        super().__init__(msg)


class ProtocolError(RuntimeError):
    """The peer returned data that cannot confirm the requested operation."""


class UsageParser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(4, f"error: {message}\n")


class NoDTDTreeBuilder(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("DTD declarations are not supported")


def parse_xml(data):
    """Parse a complete, bounded document without DTD/entity declarations."""
    if len(data) > MAX_XML_BYTES:
        raise ValueError(f"XML exceeds {MAX_XML_BYTES} bytes")
    return ET.fromstring(data, parser=ET.XMLParser(target=NoDTDTreeBuilder()))


def read_xml(path):
    with open(path, "rb") as fh:
        data = fh.read(MAX_XML_BYTES + 1)
    if len(data) > MAX_XML_BYTES:
        raise ValueError(f"{path} exceeds {MAX_XML_BYTES} bytes")
    return data


def local_name(tag):
    return tag.rsplit("}", 1)[-1]


def response_body(value):
    try:
        root = value if isinstance(value, ET.Element) else parse_xml(value)
    except (ET.ParseError, ValueError) as e:
        raise ProtocolError(f"invalid XML response: {e}") from e
    if root.tag in (f"{{{SOAP_NS}}}Envelope",
                    "{http://schemas.xmlsoap.org/soap/envelope/}Envelope"):
        ns = root.tag.rsplit("}", 1)[0] + "}"
        bodies = root.findall(ns + "Body")
        if len(bodies) != 1:
            raise ProtocolError("SOAP response must contain exactly one Body")
        return bodies[0]
    return root


def field(root, name):
    for element in root.iter():
        if local_name(element.tag) == name:
            return (element.text or "").strip()
    return ""


def die(msg, code=4):
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(code)


# ------------------------------------------------------------------- tls ----
def _openssl(args, data):
    try:
        r = subprocess.run(["openssl", *args], input=data, capture_output=True,
                           timeout=30, check=False)
    except subprocess.TimeoutExpired:
        die("openssl certificate processing timed out")
    if r.returncode != 0:
        die(f"openssl {' '.join(args)} failed: "
            f"{r.stderr.decode(errors='replace').strip()}")
    return r.stdout


def cert_identity(pem):
    """(sha256 fingerprint, base64 SPKI) for a PEM certificate."""
    der = _openssl(["x509", "-pubkey", "-noout"], pem)
    der = _openssl(["pkey", "-pubin", "-outform", "der"], der)
    spki = base64.b64encode(hashlib.sha256(der).digest()).decode()
    fp = _openssl(["x509", "-noout", "-fingerprint", "-sha256"], pem)
    return fp.decode().strip().split("=", 1)[-1], spki


def read_cert(path):
    try:
        data = read_xml(path)
    except OSError as e:
        die(f"cannot read {path}: {e}")
    if b"BEGIN CERTIFICATE" in data:
        return data
    return _openssl(["x509", "-inform", "der", "-outform", "pem"], data)


def fetch_peer_cert(host, port=443):
    endpoint = urlsplit("https://" + host)
    name = endpoint.hostname
    port = endpoint.port or port
    address = f"[{name}]" if ":" in name else name
    cmd = ["openssl", "s_client", "-connect", f"{address}:{port}"]
    try:
        ipaddress.ip_address(name)
    except ValueError:
        cmd += ["-servername", name]
    try:
        r = subprocess.run(cmd, input=b"", capture_output=True, timeout=60,
                           check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        die(f"could not run openssl s_client against {host}:{port}: {e}")
    m = re.search(rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
                  r.stdout, re.DOTALL)
    if not m:
        die(f"could not read the iDRAC certificate from {host}:{port}\n"
            f"{r.stderr.decode(errors='replace').strip()}")
    return m.group(0) + b"\n"


def normalize_pin(pin, allow_bare=False):
    pin = pin.strip()
    if allow_bare and not pin.startswith("sha256//"):
        pin = "sha256//" + pin
    for part in pin.split(";"):
        if not part.startswith("sha256//"):
            die("public-key pins must use sha256// followed by a base64 SHA-256 digest")
        try:
            raw = base64.b64decode(part[8:], validate=True)
        except (binascii.Error, ValueError):
            die("invalid base64 in public-key pin")
        if len(raw) != 32 or base64.b64encode(raw).decode() != part[8:]:
            die("public-key pin must contain a SHA-256 digest (32 bytes)")
    return pin


def read_pin_file(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = fh.read(16385)
    except (OSError, UnicodeError) as e:
        die(f"cannot read --pin-file {path}: {e}")
    if len(data) > 16384:
        die(f"pin file {path} is too large")
    pins = [ln.strip() for ln in data.splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]
    if len(pins) != 1:
        die(f"{path} must contain exactly one sha256// pin line")
    return normalize_pin(pins[0])


def write_pin_file(path, host, fingerprint, spki):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False,
                                         dir=os.path.dirname(os.path.abspath(path)),
                                         prefix=".idrac-pin-") as fh:
            tmp = fh.name
            fh.write(f"# {host} {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
            fh.write(f"# sha256 {fingerprint}\n")
            fh.write(f"sha256//{spki}\n")
            os.fchmod(fh.fileno(), 0o644)
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp is not None:
            os.unlink(tmp)


def environment_path(value):
    return value if os.path.isabs(value) else os.path.join(PROJECT_ROOT, value)


def configure_tls(a):
    global TLS_ARGS
    TLS_ARGS = []
    pin = (a.pinned_pubkey or "").strip()
    if pin:
        pin = normalize_pin(pin, allow_bare=True)
    if not pin and a.pin_cert:
        fp, spki = cert_identity(read_cert(a.pin_cert))
        print(f"pin from {a.pin_cert}: sha256 {fp}")
        pin = f"sha256//{spki}"
    if not pin and a.pin_file and not a.trust_cert:
        pin = read_pin_file(a.pin_file)
    if a.trust_cert:
        fp, spki = cert_identity(fetch_peer_cert(a.host))
        pin = f"sha256//{spki}"
        print(f"iDRAC certificate  : sha256 {fp}")
        print(f"pinned public key  : {pin}")
        if a.pin_file:
            write_pin_file(a.pin_file, a.host, fp, spki)
            print(f"pin stored in      : {a.pin_file}")
    if not pin:
        env_pin = os.environ.get("IDRAC_TLS_PIN", "").strip()
        if env_pin:
            pin = (normalize_pin(env_pin) if env_pin.startswith("sha256//")
                   else read_pin_file(environment_path(env_pin)))
    cacert = a.cacert or ""
    if not cacert and os.environ.get("IDRAC_TLS_CACERT", "").strip():
        cacert = environment_path(os.environ["IDRAC_TLS_CACERT"].strip())
    env_insecure = os.environ.get("IDRAC_TLS_INSECURE", "").strip().lower()
    if env_insecure not in ("", "0", "no", "false", "off", "1", "yes", "true", "on"):
        die("IDRAC_TLS_INSECURE must be yes/no, true/false, on/off or 1/0")
    insecure = a.insecure or env_insecure in ("1", "yes", "true", "on")

    if cacert and (not os.path.isfile(cacert) or not os.access(cacert, os.R_OK)):
        die(f"--cacert {cacert} is not readable")

    if insecure:
        if not pin:
            print("warning: TLS verification disabled (--insecure)", file=sys.stderr)
        TLS_ARGS = ["-k"] + (["--pinnedpubkey", pin] if pin else [])
        return

    args = []
    if cacert:
        args += ["--cacert", cacert]
    if pin:
        args += ["--pinnedpubkey", pin]
        if not cacert:
            # The pin replaces chain validation for expired factory certs.
            args.append("-k")
    TLS_ARGS = args


# --------------------------------------------------------------- transport --
def cfg_escape(s):
    return (s.replace("\\", "\\\\").replace('"', '\\"')
             .replace("\n", "\\n").replace("\r", "\\r"))


def curl(host, user, password, url, data=None, headers=None, timeout=120):
    """POST/GET through curl with the secret passed on stdin, not argv."""
    if timeout <= 0:
        raise ValueError("request timeout must be positive")
    cmd = ["curl", "-sS", "--max-time", str(timeout), "--proto", "=https",
           "--write-out", "\n%{http_code}", "-K", "-", *TLS_ARGS]
    if data is not None:
        cmd += ["-X", "POST", "-H",
                "Content-Type: application/soap+xml;charset=UTF-8", "-d", data]
    for h in headers or []:
        cmd += ["-H", h]
    cmd.append(url)
    conf = f'user = "{cfg_escape(user + ":" + password)}"\n'
    try:
        r = subprocess.run(cmd, input=conf, capture_output=True, text=True,
                           timeout=timeout + 5, check=False)
    except subprocess.TimeoutExpired as e:
        raise CurlError(28, f"{url}: curl process timed out") from e
    if r.returncode != 0:
        # curl's first line carries the reason; the rest is boilerplate.
        detail = [l for l in r.stderr.strip().splitlines() if l.strip()]
        raise CurlError(r.returncode,
                        f"{url}: {detail[0] if detail else 'curl failed'}")
    out, separator, status = r.stdout.rpartition("\n")
    if not separator or not re.fullmatch(r"[0-9]{3}", status):
        raise ProtocolError("curl did not return an HTTP status")
    if not 200 <= int(status) < 300:
        raise CurlError(22, f"{url}: HTTP {status}", http_status=int(status))
    return out


def envelope(host, action, res, selectors=None, body=None, op_timeout=None):
    root = ET.Element(f"{{{SOAP_NS}}}Envelope")
    header = ET.SubElement(root, f"{{{SOAP_NS}}}Header")
    ET.SubElement(header, f"{{{WSA_NS}}}To").text = f"https://{host}{WSMAN}"
    reply = ET.SubElement(header, f"{{{WSA_NS}}}ReplyTo")
    ET.SubElement(reply, f"{{{WSA_NS}}}Address").text = f"{WSA_NS}/role/anonymous"
    ET.SubElement(header, f"{{{WSA_NS}}}MessageID").text = f"uuid:{uuid.uuid4()}"
    ET.SubElement(header, f"{{{WSA_NS}}}Action").text = action
    ET.SubElement(header, f"{{{WSMAN_NS}}}ResourceURI").text = res
    if selectors:
        selection = ET.SubElement(header, f"{{{WSMAN_NS}}}SelectorSet")
        for name, value in selectors.items():
            ET.SubElement(selection, f"{{{WSMAN_NS}}}Selector", Name=name).text = value
    if op_timeout:
        ET.SubElement(header, f"{{{WSMAN_NS}}}OperationTimeout").text = f"PT{op_timeout}S"
    payload = ET.SubElement(root, f"{{{SOAP_NS}}}Body")
    if body is not None:
        payload.append(body)
    return ET.tostring(root, encoding="unicode")


def wsman_post(host, user, password, action, res, selectors=None, body=None,
               timeout=120):
    out = curl(host, user, password, f"https://{host}{WSMAN}",
               data=envelope(host, action, res, selectors, body, op_timeout=timeout),
               timeout=timeout)
    return response_body(out)


def wsman_invoke(host, user, password, cls, method, body_extra=None, timeout=120):
    """Invoke a WSMAN method with Dell's standard singleton selector set."""
    res = f"{CIM}/{cls}"
    name = cls.replace("DCIM_", "")
    sel = {"SystemCreationClassName": "DCIM_ComputerSystem",
           "SystemName": "DCIM:ComputerSystem", "CreationClassName": cls,
           "Name": f"DCIM:{name}"}
    ET.register_namespace("p", res)
    body = ET.Element(f"{{{res}}}{method}_INPUT")
    for key, value in (body_extra or {}).items():
        ET.SubElement(body, f"{{{res}}}{key}").text = value
    return wsman_post(host, user, password, f"{res}/{method}", res, sel, body,
                      timeout=timeout)


def parse_output(txt):
    root = response_body(txt)
    values = [element for element in root.iter()
              if local_name(element.tag) == "ReturnValue"]
    if len(values) > 1:
        raise ProtocolError("ambiguous ReturnValue in response")
    rv = (values[0].text or "").strip() if values else ""
    if values and not re.fullmatch(r"[0-9]+", rv):
        raise ProtocolError("invalid ReturnValue in response")
    return (int(rv) if rv else None, field(root, "Message"), field(root, "MessageID"))


def redfish_get(host, user, password, path, timeout=20):
    out = curl(host, user, password, f"https://{host}{path}", timeout=timeout)
    try:
        return json.loads(out)
    except json.JSONDecodeError as e:
        raise ProtocolError("invalid JSON response from Redfish") from e


def redfish_sku(host, user, password):
    d = redfish_get(host, user, password, "/redfish/v1/Systems/System.Embedded.1")
    sku = d.get("SKU") if isinstance(d, dict) else None
    return sku if isinstance(sku, str) and sku.strip() else None


def license_tag(xml_text):
    root = parse_xml(xml_text)
    if root.tag != f"{{{LICENSE_NS}}}LicenseClass":
        raise ValueError("license XML must have a Dell LicenseClass root")
    tags = list(root.iter(f"{{{LICENSE_NS}}}ServiceTag"))
    if len(tags) != 1 or len(tags[0]):
        raise ValueError("license XML must contain exactly one ServiceTag value")
    tag = (tags[0].text or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9]{1,7}", tag):
        raise ValueError("license ServiceTag must contain 1-7 ASCII letters or digits")
    return tag


def load_license(a):
    cached = getattr(a, "_license_data", None)
    if cached is not None:
        return cached
    if not a.license:
        die("--license required for import")
    raw = read_xml(a.license)
    return raw, license_tag(raw)


# ------------------------------------------------------------------- jobs --
def parse_job(txt):
    """(resource URI, instance ID) of the job an LCC method queued."""
    root = response_body(txt)
    block = next((e for e in root.iter() if local_name(e.tag) == "Job"), root)
    ids = [(e.text or "").strip() for e in block.iter()
           if local_name(e.tag) == "Selector" and e.get("Name") == "InstanceID"]
    if not ids:
        ids = [(e.text or "").strip() for e in block.iter()
               if re.fullmatch(r"JID_[A-Za-z0-9_]+", (e.text or "").strip())]
    if not ids:
        return None
    if len(set(ids)) != 1 or not re.fullmatch(r"JID_[A-Za-z0-9_]+", ids[0]):
        raise ProtocolError("invalid or ambiguous job InstanceID in response")
    return (field(block, "ResourceURI") or JOB_RES, ids[0])


def job_state(host, user, password, res_uri, jid, timeout=60):
    """Read one lifecycle job instance (WS-Transfer Get by InstanceID)."""
    sel = {"InstanceID": jid, "__cimnamespace": "root/dcim"}
    txt = wsman_post(host, user, password, ACT_GET, res_uri, sel, timeout=timeout)
    root = response_body(txt)
    return {"instance_id": jid, "status": field(root, "JobStatus"),
            "percent": field(root, "PercentComplete"), "name": field(root, "Name"),
            "message": field(root, "Message"), "message_id": field(root, "MessageID")}


def wait_job(host, user, password, job, timeout, interval=10):
    """Poll to a terminal state. 0 done, 3 failed, 2 still running."""
    uri, jid = job
    deadline = time.monotonic() + timeout
    last = None
    st = {"instance_id": jid, "status": "", "percent": "", "name": "",
          "message": "", "message_id": ""}
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 2, st
        st = job_state(host, user, password, uri, jid, timeout=min(60, remaining))
        line = (f"{jid}: {st['status'] or '?'} {st['percent'] or '0'}%"
                f"{' - ' + st['message'] if st['message'] and st['message'] != 'NA' else ''}")
        if line != last:
            print(f"  {line}")
            last = line
        if st["status"] in JOB_OK:
            return 0, st
        if st["status"] in JOB_BAD:
            return 3, st
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 2, st
        time.sleep(min(interval, remaining))


def stat_sig(paths):
    sig = {}
    for p in paths:
        try:
            st = os.stat(p)
            sig[p] = (st.st_size, st.st_mtime_ns)
        except OSError:
            sig[p] = None
    return sig


def verify_export(paths, before, grace=30, expected_root="SystemConfiguration"):
    """Check freshness, a complete XML document and basic profile structure.

    This is not vendor schema validation or proof that a backup can be restored.
    """
    if not paths:
        return 2, "no explicit local --verify-path was supplied"

    def nonblocking_open(path, flags):
        return os.open(path, flags | os.O_NONBLOCK)

    deadline = time.monotonic() + grace
    detail = ""
    while True:
        for p in paths:
            try:
                with open(p, "rb", opener=nonblocking_open) as fh:
                    st = os.fstat(fh.fileno())
                    if not stat.S_ISREG(st.st_mode):
                        detail = f"{p} is not a regular file"
                        continue
                    signature = (st.st_size, st.st_mtime_ns)
                    if before.get(p) == signature:
                        detail = f"{p} was not rewritten by this export"
                        continue
                    root = parse_xml(fh.read(MAX_XML_BYTES + 1))
                    after = os.fstat(fh.fileno())
                if signature != (after.st_size, after.st_mtime_ns):
                    detail = f"{p} changed while it was being read"
                    continue
            except (OSError, ET.ParseError, ValueError) as e:
                detail = f"{p} is not a readable, complete XML document: {e}"
                continue
            if local_name(root.tag) != expected_root:
                detail = f"{p} has root {local_name(root.tag)!r}, expected {expected_root}"
                continue
            required = {"Component"} if expected_root == "SystemConfiguration" else {"INSTANCE", "CLASS"}
            if not any(local_name(e.tag) in required and len(e) for e in root.iter()):
                detail = f"{p} contains no {expected_root} configuration data"
                continue
            return 0, (f"{p} ({st.st_size} bytes, {time.ctime(st.st_mtime)}; "
                       f"complete {expected_root} XML)")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 3, detail
        time.sleep(min(3, remaining))


# ---------------------------------------------------------------- commands --
def cmd_check(a):
    expected = a.tag
    if a.license:
        _, ltag = load_license(a)
        print(f"license binds to  : {ltag}")
        if expected and expected != ltag:
            print(f"license tag '{ltag}' != expected '{expected}'", file=sys.stderr)
            return 4
        expected = expected or ltag
    sku = redfish_sku(a.host, a.user, a.password)
    if sku is None:
        print("iDRAC not answering on Redfish", file=sys.stderr)
        return 2
    print(f"iDRAC service tag : {sku}")
    if expected:
        print(f"expected tag      : {expected}")
        return 0 if sku == expected else 2
    return 0


def cmd_import(a):
    xml_text, ltag = load_license(a)
    target = a.tag or ltag
    if ltag != target:
        print(f"license tag '{ltag}' != expected '{target}'", file=sys.stderr)
        return 4
    sku = redfish_sku(a.host, a.user, a.password)
    if sku is None:
        print("iDRAC not answering on Redfish", file=sys.stderr)
        return 2
    print(f"iDRAC service tag : {sku}")
    if sku != target:
        print(f"tag not latched yet ({sku}) - host has not POSTed with {target}",
              file=sys.stderr)
        return 2
    b64 = base64.b64encode(xml_text).decode()
    txt = wsman_invoke(a.host, a.user, a.password, "DCIM_LicenseManagementService",
                       "ImportLicense",
                       {"LicenseFile": b64, "FQDD": "iDRAC.Embedded.1", "ImportOptions": "1"})
    rv, msg, mid = parse_output(txt)
    print(f"ImportLicense     : ReturnValue={rv} [{mid}] {msg}")
    if rv == 0 or mid in ("LIC900", "LIC018"):  # LIC018 = already imported
        return 0
    if mid == "LIC008" or "binding ID" in msg:
        return 2
    return 3


def cmd_export_license(a):
    if not a.entitlement_id:
        print("--entitlement-id required (from <lns:EntitlementID> in the XML)",
              file=sys.stderr)
        return 4
    txt = wsman_invoke(a.host, a.user, a.password, "DCIM_LicenseManagementService",
                       "ExportLicense",
                       {"EntitlementID": a.entitlement_id, "FQDD": "iDRAC.Embedded.1"})
    encoded = field(response_body(txt), "LicenseFile")
    rv, msg, mid = parse_output(txt)
    if rv != 0 or not encoded:
        print(f"ExportLicense: ReturnValue={rv} [{mid}] {msg}", file=sys.stderr)
        return 3
    try:
        raw = base64.b64decode("".join(encoded.split()), validate=True)
        license_tag(raw)
    except (binascii.Error, ValueError, ET.ParseError) as e:
        raise ProtocolError(f"invalid exported license: {e}") from e
    out = a.out or f"license-{a.host}.xml"
    with open(out, "wb") as fh:
        fh.write(raw)
    print(f"ExportLicense     : {len(raw)} bytes -> {out}")
    return 0


def _lcc_share_args(a):
    """Share parameters accepted by both LCC export methods."""
    st = {"nfs": "0", "cifs": "2"}.get(a.share_type, a.share_type)
    return {"ShareType": st, "IPAddress": a.share_ip,
            "ShareName": a.share_path, "FileName": a.file_name}


def export_candidates(a):
    """The operator's explicit mapping from remote share to a local file."""
    return [a.verify_path] if a.verify_path else []


def run_export(a, method, cls):
    """Queue an LCC export, follow its job, then confirm the file landed."""
    paths = export_candidates(a)
    before = stat_sig(paths)

    txt = wsman_invoke(a.host, a.user, a.password, cls, method,
                       _lcc_share_args(a), timeout=300)
    rv, msg, mid = parse_output(txt)
    print(f"{method}: ReturnValue={rv} [{mid}] {msg}".rstrip())
    job = parse_job(txt)
    if rv not in (0, 4096):
        return 3
    if not job:
        print("no job id in the response - cannot confirm the export",
              file=sys.stderr)
        return 2
    if a.no_wait:
        print(f"job {job[1]} queued (--no-wait): export NOT verified")
        return 2
    print(f"job {job[1]} queued - waiting up to {a.wait}s")

    rc, st = wait_job(a.host, a.user, a.password, job, a.wait, a.wait_interval)
    if rc == 3:
        print(f"job failed: {st['message'] or st['status']} [{st['message_id']}]",
              file=sys.stderr)
        return 3
    if rc == 2:
        print(f"job still {st['status'] or 'running'} after {a.wait}s - "
              f"check it with: job-status --job {job[1]}", file=sys.stderr)
        return 2

    if not paths:
        print("job completed, but no local --verify-path was supplied: "
              "cannot verify the file", file=sys.stderr)
        return 2
    expected_root = "CIM" if method == "ExportFactoryConfiguration" else "SystemConfiguration"
    rc, detail = verify_export(paths, before, a.verify_grace, expected_root)
    if rc == 0:
        print(f"verified          : {detail}")
        return 0
    print(f"job completed but no usable export: {detail}", file=sys.stderr)
    return 3


def cmd_export_config(a):
    return run_export(a, "ExportSystemConfiguration", "DCIM_LCService")


def cmd_export_factory(a):
    # FileName must be a bare name (no extension) for the factory export.
    return run_export(a, "ExportFactoryConfiguration", "DCIM_LCService")


def cmd_job_status(a):
    if not a.job:
        print("--job JID_... required for job-status", file=sys.stderr)
        return 4
    st = job_state(a.host, a.user, a.password, JOB_RES, a.job)
    if not st["status"]:
        print(f"{a.job}: no such job (the iDRAC returned no instance)",
              file=sys.stderr)
        return 2
    print(f"{st['instance_id']}: {st['status']} {st['percent'] or '0'}%"
          f" - {st['name'] or '?'}")
    if st["message"] and st["message"] != "NA":
        print(f"  {st['message']} [{st['message_id']}]")
    if st["status"] in JOB_OK:
        return 0
    return 3 if st["status"] in JOB_BAD else 2


# ---------------------------------------------------------------- password --
def resolve_password(a):
    if a.password_file:
        try:
            with open(a.password_file, encoding="utf-8") as fh:
                pw = fh.readline().rstrip("\r\n")
        except OSError as e:
            die(f"cannot read --password-file: {e}")
        if os.stat(a.password_file).st_mode & 0o077:
            print(f"warning: {a.password_file} is readable by group/other - "
                  f"chmod 600 it", file=sys.stderr)
        return pw
    if a.password:
        print("warning: --password is visible in the process list - prefer "
              "--password-file or IDRAC_PASS", file=sys.stderr)
        return a.password
    if os.environ.get("IDRAC_PASS"):
        return os.environ["IDRAC_PASS"]
    if sys.stdin.isatty():
        return getpass.getpass(f"iDRAC password for {a.user}@{a.host}: ")
    die("no password: use --password-file, IDRAC_PASS, or run on a terminal")


# ------------------------------------------------------------------- main --
def normalize_host(host):
    if not host or any(c.isspace() or ord(c) < 32 for c in host) or any(c in host for c in "/\\?#@"):
        raise ValueError("--host must be a hostname or IP address, optionally with a port")
    try:
        if ipaddress.ip_address(host).version == 6:
            return f"[{host}]"
    except ValueError:
        pass
    endpoint = urlsplit("https://" + host)
    if not endpoint.hostname or endpoint.hostname.startswith("-") or endpoint.port == 0:
        raise ValueError("--host must have a valid hostname/IP address and port")
    return host


def main(argv=None):
    ap = UsageParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    ap.add_argument("cmd", choices=["check", "import", "export-license",
                                    "export-config", "export-factory",
                                    "job-status"])
    ap.add_argument("--host", required=True)
    ap.add_argument("--user", required=True)
    ap.add_argument("--password", help="visible in ps - prefer --password-file")
    ap.add_argument("--password-file", help="file whose first line is the password")
    ap.add_argument("--tag", help="expected service tag")
    ap.add_argument("--license", help="path to the license XML")
    ap.add_argument("--entitlement-id", help="<lns:EntitlementID> for export-license")
    ap.add_argument("--out", help="output file for export-license")
    ap.add_argument("--job", help="JID_... for job-status")
    ap.add_argument("--share-ip", help="NFS/CIFS server IP for config exports")
    ap.add_argument("--share-path", help="export path on the share, e.g. /srv/idrac-export")
    ap.add_argument("--share-type", choices=["nfs", "cifs"], default="nfs")
    ap.add_argument("--file-name", help="file name on the share (bare name for factory)")
    ap.add_argument("--cacert", help="CA/self-signed cert for full verification")
    ap.add_argument("--pinned-pubkey", help="curl sha256//... public key pin")
    ap.add_argument("--pin-cert", help="derive the pin from this certificate")
    ap.add_argument("--pin-file", help="read (or with --trust-cert, store) the pin")
    ap.add_argument("--trust-cert", action="store_true",
                    help="immediately adopt/use the peer certificate; establish identity beforehand")
    ap.add_argument("--insecure", action="store_true",
                    help="disable TLS verification (loudly)")
    ap.add_argument("--wait", type=int, default=900,
                    help="seconds to follow an export job (default 900)")
    ap.add_argument("--no-wait", action="store_true",
                    help="return as soon as the job is queued (unverified)")
    ap.add_argument("--wait-interval", type=int, default=10)
    ap.add_argument("--verify-path", help="explicit local path of the exported FILE; required for verification")
    ap.add_argument("--verify-grace", type=int, default=30,
                    help="seconds to wait for the file to appear (default 30)")
    a = ap.parse_args(argv)

    required = {"import": ("license",), "export-license": ("entitlement_id",),
                "job-status": ("job",),
                "export-config": ("share_ip", "share_path", "file_name"),
                "export-factory": ("share_ip", "share_path", "file_name")}
    for key in required.get(a.cmd, ()):
        if not getattr(a, key):
            ap.error(f"--{key.replace('_', '-')} required for {a.cmd}")
    if a.wait < 0 or a.wait_interval <= 0 or a.verify_grace < 0:
        ap.error("--wait and --verify-grace must be nonnegative; --wait-interval must be positive")
    if a.tag and not re.fullmatch(r"[A-Za-z0-9]{1,7}", a.tag):
        ap.error("--tag must contain 1-7 ASCII letters or digits")
    if a.job and not re.fullmatch(r"JID_[A-Za-z0-9_]+", a.job):
        ap.error("--job must be a JID_... identifier")
    if a.file_name and (a.file_name in (".", "..") or any(c in a.file_name for c in "/\\\x00")):
        ap.error("--file-name must be a file name, not a path")
    try:
        a.host = normalize_host(a.host)
        if a.license and a.cmd in ("check", "import"):
            a._license_data = load_license(a)
            if a.tag and a._license_data[1] != a.tag:
                raise ValueError(f"license tag '{a._license_data[1]}' != expected '{a.tag}'")
        a.password = resolve_password(a)
        configure_tls(a)
        return {
            "check": cmd_check, "import": cmd_import,
            "export-license": cmd_export_license,
            "export-config": cmd_export_config,
            "export-factory": cmd_export_factory,
            "job-status": cmd_job_status,
        }[a.cmd](a)
    except CurlError as e:
        print(f"error: {e}", file=sys.stderr)
        if e.rc in CURL_HINTS:
            print(f"hint: {CURL_HINTS[e.rc]}", file=sys.stderr)
        if e.http_status is not None:
            return 2 if e.http_status in (408, 429) or e.http_status >= 500 else 3
        if e.rc in (2, 3, 4, 48, 58, 59, 77):
            return 4
        return 3 if e.rc in (60, 83, 90) else 2
    except ProtocolError as e:
        print(f"error: {e}", file=sys.stderr)
        return 3
    except (OSError, ValueError, UnicodeError, ET.ParseError, EOFError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())
