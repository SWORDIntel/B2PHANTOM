#!/usr/bin/env python3
"""Thin compatibility wrapper: postboot-check.sh calls this with import flags.

Real logic lives in idrac7-wsman.py (same package).

TLS: the caller's explicit CLI or environment policy is preserved. With no
policy selected, an existing config/pins/<host>.pin is used; otherwise the
client keeps its default certificate verification.
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PIN_DIR = os.path.join(HERE, "..", "config", "pins")


def host_arg(argv):
    host = None
    for i, a in enumerate(argv):
        if a == "--host" and i + 1 < len(argv):
            host = argv[i + 1]
        if a.startswith("--host="):
            host = a.split("=", 1)[1]
    return host


def tls_args(argv):
    policy_flags = {"--cacert", "--pinned-pubkey", "--pin-cert", "--pin-file",
                    "--trust-cert", "--insecure"}
    if any(arg.split("=", 1)[0] in policy_flags for arg in argv):
        return []
    if any(os.environ.get(key, "").strip()
           for key in ("IDRAC_TLS_PIN", "IDRAC_TLS_CACERT")):
        return []
    if os.environ.get("IDRAC_TLS_INSECURE", "").strip().lower() in ("1", "yes", "true", "on"):
        return []
    host = host_arg(argv)
    # Only a host name can select the conventional file, never a path.
    if host and not any(c in host for c in ("/", "\\", "\x00")):
        pin = os.path.normpath(os.path.join(PIN_DIR, f"{host}.pin"))
        if os.path.lexists(pin):
            return ["--pin-file", pin]
    return []


def main():
    args = [sys.executable, os.path.join(HERE, "idrac7-wsman.py")]
    if "--check-only" in sys.argv:
        args.append("check")
    else:
        args.append("import")
    args += [a for a in sys.argv[1:] if a != "--check-only"]
    args += tls_args(sys.argv[1:])
    return subprocess.call(args)


if __name__ == "__main__":
    sys.exit(main())
