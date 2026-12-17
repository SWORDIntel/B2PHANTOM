"""Offline trust, XML and exit-contract checks; no device or child process runs."""
import base64
import builtins
import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wsman = load_module("idrac_wsman_test", "idrac7-wsman.py")
wrapper = load_module("import_wrapper_test", "import-license.py")
PIN = "sha256//" + base64.b64encode(b"A" * 32).decode()
NS = wsman.LICENSE_NS
LICENSE = f'<d:LicenseClass xmlns:d="{NS}"><d:ServiceTag>A1B2C3D</d:ServiceTag></d:LicenseClass>'
SCP = b'<SystemConfiguration ServiceTag="A1B2C3D"><Component FQDD="BIOS.Setup.1-1"><Attribute Name="Example">Enabled</Attribute></Component></SystemConfiguration>'
CIM = b'<CIM CIMVERSION="2.0" DTDVERSION="2.0"><DECLARATION><DECLGROUP><VALUE.OBJECT><INSTANCE CLASSNAME="DCIM_Example"><PROPERTY NAME="Example" TYPE="string"><VALUE>Enabled</VALUE></PROPERTY></INSTANCE></VALUE.OBJECT></DECLGROUP></DECLARATION></CIM>'
QUEUED = '<r><ReturnValue>4096</ReturnValue><Job><Selector Name="InstanceID">JID_EXAMPLE</Selector></Job></r>'


def arguments(**changes):
    values = {
        "host": "bmc.example", "user": "operator", "password": "unused-test-value",
        "pinned_pubkey": None, "pin_cert": None, "pin_file": None, "trust_cert": False,
        "cacert": None, "insecure": False, "tag": None, "license": None,
        "share_type": "nfs", "share_ip": "192.0.2.10", "share_path": "/srv/export",
        "file_name": "example.xml", "verify_path": None, "verify_grace": 0,
        "no_wait": False, "wait": 5, "wait_interval": 1, "entitlement_id": None,
        "out": None, "job": None,
    }
    values.update(changes)
    return SimpleNamespace(**values)


class OfflineChecks(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.dict(os.environ, {}, clear=True))
        for entry in ("subprocess.run", "subprocess.call", "subprocess.Popen",
                      "socket.create_connection", "socket.socket.connect"):
            self.stack.enter_context(mock.patch(entry, side_effect=AssertionError(
                "unexpected process/network operation: " + entry)))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.temp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        wsman.TLS_ARGS = []

    def write(self, name, data):
        path = self.temp / name
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        return str(path)

    def assert_usage(self, argv):
        with self.assertRaises(SystemExit) as result:
            wsman.main(argv)
        self.assertEqual(result.exception.code, 4)

    def test_secure_default_and_configured_ca_control(self):
        wsman.configure_tls(arguments())
        self.assertEqual(wsman.TLS_ARGS, [])
        ca = self.write("ca.pem", "test CA fixture")
        with mock.patch.dict(os.environ, {"IDRAC_TLS_CACERT": ca, "IDRAC_TLS_INSECURE": "no"}):
            self.assertEqual(wrapper.tls_args(["--host", "bmc.example"]), [])
            wsman.configure_tls(arguments())
        self.assertEqual(wsman.TLS_ARGS, ["--cacert", ca])

    def test_wrapper_missing_pin_keeps_verification(self):
        with mock.patch.object(wrapper, "PIN_DIR", str(self.temp)):
            self.assertEqual(wrapper.tls_args(["--host=bmc.example"]), [])

    def test_wrapper_convention_pin_and_explicit_policy_precedence(self):
        pin = self.write("bmc.example.pin", PIN)
        with mock.patch.object(wrapper, "PIN_DIR", str(self.temp)):
            self.assertEqual(wrapper.tls_args(["--host", "bmc.example"]), ["--pin-file", pin])
            for flag in ("--cacert=chosen.pem", "--pin-file=chosen.pin", "--pinned-pubkey=" + PIN,
                         "--pin-cert=chosen.pem", "--trust-cert", "--insecure"):
                with self.subTest(flag=flag):
                    self.assertEqual(wrapper.tls_args(["--host", "bmc.example", flag]), [])
            for key, value in (("IDRAC_TLS_PIN", PIN), ("IDRAC_TLS_CACERT", "ca.pem"),
                               ("IDRAC_TLS_INSECURE", "yes"), ("IDRAC_TLS_INSECURE", " yes ")):
                with self.subTest(key=key), mock.patch.dict(os.environ, {key: value}):
                    self.assertEqual(wrapper.tls_args(["--host", "bmc.example"]), [])

    def test_wrapper_last_host_matches_argparse_and_rejects_path_lookup(self):
        pin = self.write("second.example.pin", PIN)
        with mock.patch.object(wrapper, "PIN_DIR", str(self.temp)):
            self.assertEqual(wrapper.tls_args(["--host=first.example", "--host", "second.example"]),
                             ["--pin-file", pin])
            self.assertEqual(wrapper.tls_args(["--host", "folder/example"]), [])

    def test_literal_explicit_file_and_environment_file_pins(self):
        path = self.write("public.pin", "# public fixture\n" + PIN + "\n")
        for options in (arguments(pinned_pubkey=PIN), arguments(pinned_pubkey=PIN[8:]),
                        arguments(pin_file=path)):
            wsman.configure_tls(options)
            self.assertEqual(wsman.TLS_ARGS, ["--pinnedpubkey", PIN, "-k"])
        for value in (PIN, path, "public.pin"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"IDRAC_TLS_PIN": value}), \
                    mock.patch.object(wsman, "PROJECT_ROOT", str(self.temp)):
                wsman.configure_tls(arguments())
                self.assertEqual(wsman.TLS_ARGS, ["--pinnedpubkey", PIN, "-k"])

    def test_pin_plus_ca_and_explicit_insecure_still_enforce_pin(self):
        ca = self.write("ca.pem", "test CA fixture")
        wsman.configure_tls(arguments(pinned_pubkey=PIN, cacert=ca))
        self.assertEqual(wsman.TLS_ARGS, ["--cacert", ca, "--pinnedpubkey", PIN])
        wsman.configure_tls(arguments(pinned_pubkey=PIN, insecure=True))
        self.assertEqual(wsman.TLS_ARGS, ["-k", "--pinnedpubkey", PIN])

    def test_invalid_or_missing_pin_configuration_fails_closed(self):
        bad = self.write("bad.pin", "sha256//not-a-digest")
        for path in (bad, str(self.temp / "missing.pin")):
            with self.subTest(path=path), mock.patch.dict(os.environ, {"IDRAC_TLS_PIN": path}):
                with self.assertRaises(SystemExit) as result:
                    wsman.configure_tls(arguments())
                self.assertEqual(result.exception.code, 4)
                self.assertEqual(wsman.TLS_ARGS, [])

    def test_service_tag_prefix_default_namespace_and_utf16(self):
        default = f'<LicenseClass xmlns="{NS}"><ServiceTag>A1B2C3D</ServiceTag></LicenseClass>'
        for document in (LICENSE, default, ('<?xml version="1.0" encoding="UTF-16"?>' + default).encode("utf-16")):
            self.assertEqual(wsman.license_tag(document), "A1B2C3D")

    def test_missing_ambiguous_or_wrong_namespace_tag_is_invalid(self):
        fixtures = (f'<LicenseClass xmlns="{NS}"/>',
                    LICENSE.replace('</d:LicenseClass>', '<d:ServiceTag>A1B2C3D</d:ServiceTag></d:LicenseClass>'),
                    '<LicenseClass><ServiceTag>A1B2C3D</ServiceTag></LicenseClass>',
                    LICENSE.replace('A1B2C3D', ''), LICENSE[:-5])
        for document in fixtures:
            with self.subTest(document=document), \
                    self.assertRaises((ValueError, ET.ParseError)):
                wsman.license_tag(document)

    def test_check_preserves_expected_tag_and_reports_mismatch(self):
        path = self.write("license.xml", LICENSE)
        options = arguments(license=path, tag="A1B2C3D")
        with mock.patch.object(wsman, "redfish_sku", return_value="ZZZZZZZ"):
            self.assertEqual(wsman.cmd_check(options), 2)
        self.assertEqual(options.tag, "A1B2C3D")
        with mock.patch.object(wsman, "redfish_sku", return_value="A1B2C3D"):
            self.assertEqual(wsman.cmd_check(options), 0)
        with mock.patch.object(wsman, "redfish_sku", side_effect=AssertionError("must fail before peer access")):
            self.assertEqual(wsman.cmd_check(arguments(license=path, tag="ZZZZZZZ")), 4)

    def test_invalid_license_fails_before_password_or_transport(self):
        path = self.write("invalid.xml", f'<LicenseClass xmlns="{NS}"/>')
        with mock.patch.object(wsman, "resolve_password", side_effect=AssertionError("unexpected credentials")):
            self.assertEqual(wsman.main(["check", "--host=bmc.example", "--user=operator", "--license", path]), 4)

    def test_generated_xml_preserves_ordinary_special_characters(self):
        options = arguments(share_path="/srv/A&B", file_name='example & notes.xml')
        with mock.patch.object(wsman, "curl", return_value="<r><ReturnValue>0</ReturnValue></r>") as transport:
            wsman.wsman_invoke(options.host, options.user, options.password, "DCIM_LCService",
                               "ExportSystemConfiguration", wsman._lcc_share_args(options))
        root = ET.fromstring(transport.call_args.kwargs["data"])
        self.assertEqual(wsman.field(root, "ShareName"), options.share_path)
        self.assertEqual(wsman.field(root, "FileName"), options.file_name)
        body = ET.Element("request")
        ET.SubElement(body, "EntitlementID").text = 'Example & "Example"'
        root = ET.fromstring(wsman.envelope("bmc.example", "action", "resource",
                                          {"InstanceID": "ordinary & value"}, body))
        self.assertEqual(wsman.field(root, "Selector"), "ordinary & value")
        self.assertEqual(wsman.field(root, "EntitlementID"), 'Example & "Example"')

    def test_soap_prefix_and_attributes_do_not_shadow_business_message(self):
        xml = f'<env:Envelope xmlns:env="{wsman.SOAP_NS}" xmlns:a="{wsman.WSA_NS}"><env:Header><a:MessageID>header-id</a:MessageID></env:Header><env:Body id="result"><r><ReturnValue>0</ReturnValue><MessageID>LIC018</MessageID><Message>already &amp; present</Message></r></env:Body></env:Envelope>'
        self.assertEqual(wsman.parse_output(xml), (0, "already & present", "LIC018"))
        self.assertEqual(wsman.parse_job(QUEUED), (wsman.JOB_RES, "JID_EXAMPLE"))

    def test_simple_dtd_is_rejected_in_utf8_and_utf16(self):
        document = '<!DOCTYPE SystemConfiguration><SystemConfiguration/>'
        for raw in (document.encode(), document.encode("utf-16")):
            with self.assertRaises(ValueError):
                wsman.parse_xml(raw)

    def test_complete_scp_and_factory_cim_export_controls(self):
        for root, raw in (("SystemConfiguration", SCP), ("CIM", CIM)):
            path = self.write(root + ".xml", raw)
            rc, detail = wsman.verify_export([path], {path: None}, grace=0, expected_root=root)
            self.assertEqual(rc, 0, detail)

    def test_export_rejects_fifo_and_symlink_before_reading(self):
        fifo = self.temp / "export.fifo"
        os.mkfifo(fifo)
        link = self.temp / "export-link.xml"
        link.symlink_to(fifo)
        real_open, real_os_open = builtins.open, os.open
        descriptors = []

        def checked_open(path, mode, **kwargs):
            # A removed opener must fail the regression rather than hang it.
            self.assertIsNotNone(kwargs.get("opener"))
            return real_open(path, mode, **kwargs)

        def tracked_open(path, flags):
            self.assertTrue(flags & os.O_NONBLOCK)
            fd = real_os_open(path, flags)
            descriptors.append(fd)
            return fd

        for path in (str(fifo), str(link)):
            with self.subTest(path=path), \
                    mock.patch.object(builtins, "open", side_effect=checked_open), \
                    mock.patch.object(os, "open", side_effect=tracked_open), \
                    mock.patch.object(wsman, "parse_xml", side_effect=AssertionError("special file must not be read")):
                rc, detail = wsman.verify_export([path], {path: None}, grace=0)
            self.assertEqual(rc, 3)
            self.assertIn("not a regular file", detail)
            with self.assertRaises(OSError):
                os.fstat(descriptors[-1])
        self.assertEqual(len(descriptors), 2)

    def test_export_closes_descriptor_on_stat_or_xml_error(self):
        path = self.write("export.xml", SCP)
        real_os_open = os.open
        descriptors = []

        def tracked_open(name, flags):
            fd = real_os_open(name, flags)
            descriptors.append(fd)
            return fd

        for operation, error in (("stat", OSError("test stat failure")),
                                 ("xml", ET.ParseError("test XML failure"))):
            target, method = (os, "fstat") if operation == "stat" else (wsman, "parse_xml")
            with self.subTest(operation=operation), \
                    mock.patch.object(os, "open", side_effect=tracked_open), \
                    mock.patch.object(target, method, side_effect=error):
                self.assertEqual(wsman.verify_export([path], {path: None}, grace=0)[0], 3)
            with self.assertRaises(OSError):
                os.fstat(descriptors[-1])
        self.assertEqual(len(descriptors), 2)

    def test_truncated_unrelated_empty_and_stale_exports_fail(self):
        for raw in (b'<incomplete>' + b' ' * 600, b'<html><body>Example</body></html>',
                    b'<SystemConfiguration/>', CIM):
            path = self.write("export.xml", raw)
            self.assertEqual(wsman.verify_export([path], {path: None}, grace=0)[0], 3)
        path = self.write("export.xml", SCP)
        self.assertEqual(wsman.verify_export([path], wsman.stat_sig([path]), grace=0)[0], 3)

    def test_export_mapping_must_be_explicit_and_no_wait_is_unverified(self):
        options = arguments(share_path=str(self.temp), no_wait=True)
        self.assertEqual(wsman.export_candidates(options), [])
        options.verify_path = str(self.temp / "mapped.xml")
        self.assertEqual(wsman.export_candidates(options), [options.verify_path])
        with mock.patch.object(wsman, "wsman_invoke", return_value=QUEUED):
            self.assertEqual(wsman.run_export(options, "ExportSystemConfiguration", "DCIM_LCService"), 2)

    def test_factory_export_uses_cim_verifier_after_completed_job(self):
        options = arguments(verify_path=str(self.temp / "factory.xml"))
        def queued(*args, **kwargs):
            Path(options.verify_path).write_bytes(CIM)
            return QUEUED
        with mock.patch.object(wsman, "wsman_invoke", side_effect=queued), \
                mock.patch.object(wsman, "wait_job", return_value=(0, {})):
            self.assertEqual(wsman.cmd_export_factory(options), 0)

    def test_cli_requires_command_parameters_before_credentials(self):
        for command in ("import", "export-license", "job-status", "export-config", "export-factory"):
            with self.subTest(command=command), \
                    mock.patch.object(wsman, "resolve_password", side_effect=AssertionError("unexpected credentials")):
                self.assert_usage([command, "--host=bmc.example", "--user=operator"])
        self.assert_usage(["check", "--user=operator"])
        self.assert_usage(["check", "--host=bmc.example", "--user=operator", "--wait-interval=0"])
        self.assert_usage(["check", "--host=bmc.example", "--user=operator", "--wait=-1"])
        self.assert_usage(["check", "--host=bmc.example", "--user=operator", "--verify-grace=-1"])

    def test_local_and_protocol_failures_have_documented_statuses(self):
        argv = ["check", "--host=bmc.example", "--user=operator"]
        with mock.patch.dict(os.environ, {"IDRAC_PASS": "unused-test-value"}):
            for error, expected in ((FileNotFoundError("missing executable"), 4),
                                    (wsman.ProtocolError("bad response"), 3),
                                    (wsman.CurlError(60, "certificate mismatch"), 3),
                                    (wsman.CurlError(83, "issuer check failed"), 3),
                                    (wsman.CurlError(77, "unreadable CA file"), 4),
                                    (wsman.CurlError(28, "timeout"), 2),
                                    (wsman.CurlError(22, "HTTP 401", 401), 3),
                                    (wsman.CurlError(22, "HTTP 503", 503), 2)):
                with self.subTest(error=str(error)), mock.patch.object(wsman, "cmd_check", side_effect=error):
                    self.assertEqual(wsman.main(argv), expected)

    def test_export_license_rejects_invalid_data_before_writing(self):
        options = arguments(entitlement_id="example", out=str(self.temp / "license-out.xml"))
        for encoded in ("not base64", base64.b64encode(b"<unrelated/>").decode()):
            reply = f"<r><ReturnValue>0</ReturnValue><LicenseFile>{encoded}</LicenseFile></r>"
            with self.subTest(encoded=encoded), mock.patch.object(wsman, "wsman_invoke", return_value=reply), \
                    self.assertRaises(wsman.ProtocolError):
                wsman.cmd_export_license(options)
            self.assertFalse(Path(options.out).exists())
        encoded = base64.b64encode(LICENSE.encode()).decode()
        reply = f'<r xmlns:x="urn:example"><ReturnValue>0</ReturnValue><x:LicenseFile>{encoded}</x:LicenseFile></r>'
        with mock.patch.object(wsman, "wsman_invoke", return_value=reply):
            self.assertEqual(wsman.cmd_export_license(options), 0)
        self.assertEqual(Path(options.out).read_bytes(), LICENSE.encode())

    def test_host_forms_preserve_supported_endpoints(self):
        for host in ("bmc.example", "192.0.2.1", "bmc.example:8443", "[2001:db8::1]:8443"):
            self.assertEqual(wsman.normalize_host(host), host)
        self.assertEqual(wsman.normalize_host("2001:db8::1"), "[2001:db8::1]")
        for host in ("https://bmc.example", "bmc.example/path", "operator@bmc.example",
                     "bmc.example:70000", "-bmc.example"):
            with self.assertRaises(ValueError):
                wsman.normalize_host(host)

    def test_polling_timeout_and_sleep_are_bounded_by_remaining_budget(self):
        state = {"status": "Running", "percent": "0", "message": "", "message_id": ""}
        with mock.patch.object(wsman.time, "monotonic", side_effect=[0, 0, 1, 2]), \
                mock.patch.object(wsman.time, "sleep") as sleep, \
                mock.patch.object(wsman, "job_state", return_value=state) as query:
            self.assertEqual(wsman.wait_job("bmc.example", "operator", "unused", (wsman.JOB_RES, "JID_EXAMPLE"), 2, 10)[0], 2)
        self.assertEqual(query.call_args.kwargs["timeout"], 2)
        sleep.assert_called_once_with(1)
        with mock.patch.object(wsman, "job_state", side_effect=AssertionError("zero budget must not poll")):
            self.assertEqual(wsman.wait_job("bmc.example", "operator", "unused", (wsman.JOB_RES, "JID_EXAMPLE"), 0)[0], 2)

    def test_curl_http_status_and_password_stdin_without_running_process(self):
        result = SimpleNamespace(returncode=0, stdout='{"SKU":"A1B2C3D"}\n200', stderr="")
        with mock.patch.object(subprocess, "run", return_value=result) as runner:
            self.assertEqual(wsman.curl("bmc.example", "operator", "test-secret", "https://bmc.example/redfish", timeout=2), '{"SKU":"A1B2C3D"}')
        self.assertNotIn("test-secret", " ".join(runner.call_args.args[0]))
        self.assertIn("test-secret", runner.call_args.kwargs["input"])
        self.assertEqual(runner.call_args.kwargs["timeout"], 7)
        result.stdout = "unauthorised\n401"
        with mock.patch.object(subprocess, "run", return_value=result), \
                self.assertRaises(wsman.CurlError) as error:
            wsman.curl("bmc.example", "operator", "test-secret", "https://bmc.example/redfish")
        self.assertEqual(error.exception.http_status, 401)


if __name__ == "__main__":
    unittest.main()
