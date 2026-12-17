"""Offline shell regressions. Hardware, curl and service commands use inert stubs."""
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NS = "http://www.dell.com/2011/12G/licensing"


class ShellTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="b2phantom-shell-")
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name) / "project with spaces"
        (self.work / "scripts").mkdir(parents=True)
        (self.work / "config").mkdir()
        (self.work / "bin").mkdir()
        (self.work / "home").mkdir()
        self.env = os.environ.copy()
        for key in list(self.env):
            if key.startswith(("IDRAC_", "POSTBOOT_")) or key in {"IDRAC7_CONF", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "BASH_ENV"}:
                self.env.pop(key, None)
        self.env.update(
            HOME=str(self.work / "home"),
            IDRAC7_CONF=str(self.work / "config/idrac7.conf"),
            PATH=str(self.work / "bin") + ":/usr/bin:/bin",
            CALLS=str(self.work / "calls.jsonl"),
        )
        self.copy("scripts/common.sh")
        self.config()
        self.stub("id", 'case "$1" in -u) echo 1000;; -un) echo audituser;; *) exit 1;; esac')
        # Every possible external operation in copied entrypoints is inert.
        for name in ("curl", "ipmitool", "systemctl", "loginctl", "sudo", "sleep"):
            self.stub(name, "exit 99")

    def copy(self, relative):
        target = self.work / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, target)
        return target

    def stub(self, name, body, directory=None):
        path = (directory or self.work / "bin") / name
        path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body + "\n")
        path.chmod(0o755)
        return path

    def recorder(self, name, rc=0, directory=None, output=""):
        body = "#!/usr/bin/python3\nimport json, os, sys\n"
        body += "with open(os.environ['CALLS'], 'a') as f:\n    f.write(json.dumps(sys.argv) + '\\n')\n"
        body += f"print({output!r})\nsys.exit({rc})\n"
        path = (directory or self.work / "bin") / name
        path.write_text(body)
        path.chmod(0o755)
        return path

    def config(self, extra=""):
        text = 'LICENSE_XML="license.xml"\nNEW_SERVICE_TAG="AUDIT00"\n'
        text += 'IDRAC_PASS=""\nBACKUP_DIR="backups"\nLOG_DIR="logs"\n'
        text += 'POSTBOOT_DELAY=0\nPOSTBOOT_RETRIES=3\nPOSTBOOT_RETRY_SLEEP=0\n' + extra
        (self.work / "config/idrac7.conf").write_text(text)
        (self.work / "license.xml").write_text(
            f'<LicenseClass xmlns="{NS}"><ServiceTag>AUDIT00</ServiceTag></LicenseClass>'
        )

    def run_bash(self, code, *, input=None, env=None):
        return subprocess.run(
            ["bash", "-c", code], cwd=self.work, env=env or self.env,
            input=input, capture_output=True, text=True, timeout=15,
            check=False,
        )

    def source(self, code):
        return self.run_bash('. ./scripts/common.sh\n' + code)

    def calls(self):
        p = Path(self.env["CALLS"])
        return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []

    @staticmethod
    def function(relative, name):
        text = (ROOT / relative).read_text()
        return re.search(rf"(?ms)^{name}\(\).*?^}}", text).group(0)

    def test_load_config_has_no_state_side_effects(self):
        self.config('IDRAC_TLS_PIN="config/pin"\nIDRAC_TLS_CACERT="config/ca.pem"\n')
        result = self.source('load_config\nprintf "%s\\n" "$IDRAC_TLS_PIN" "$IDRAC_TLS_CACERT"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.work / "logs").exists())
        self.assertFalse((self.work / "backups").exists())
        self.assertEqual(result.stdout.splitlines(), [str(self.work / "config/pin"), str(self.work / "config/ca.pem")])

    def test_backup_success_is_private_and_unique(self):
        result = self.source('''load_config
tagtool_get() { echo AUDIT00; }
dmi_tag() { echo AUDIT00; }
a="$(backup_tag)" || exit 9
b="$(backup_tag)" || exit 9
printf '%s\\n' "$a" "$b"
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        paths = [Path(line) for line in result.stdout.splitlines()]
        self.assertEqual(len(set(paths)), 2)
        for path in paths:
            self.assertIn("original_service_tag=AUDIT00", path.read_text())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_backup_failures_propagate_inside_or_list(self):
        failures = {
            "read": "tagtool_get() { return 1; }",
            "create": "mktemp() { return 1; }",
            "write": "printf() { if [[ $1 == original_service_tag* ]]; then return 1; else builtin printf \"$@\"; fi; }",
            "chmod": "chmod() { return 1; }",
        }
        for name, failure in failures.items():
            with self.subTest(name=name):
                result = self.source('''load_config
tagtool_get() { echo AUDIT00; }
dmi_tag() { echo AUDIT00; }
''' + failure + '''
rc=0
out="$(backup_tag)" || rc=$?
[[ "$rc" -ne 0 && -z "$out" ]]
''')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("backed up:", result.stderr)
                self.assertEqual(list((self.work / "backups").glob("*.txt")), [])

    def test_missing_config_is_visible_and_root_setup_creates_no_state(self):
        self.copy("setup.sh")
        (self.work / "config/idrac7.conf").unlink()
        result = self.run_bash("./setup.sh", input="7\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("config not found:", result.stderr)
        self.assertFalse((self.work / "logs").exists())
        self.config()
        self.stub("id", "echo 0")
        result = self.run_bash("./setup.sh", input="7\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("normal user", result.stderr)
        self.assertFalse((self.work / "logs").exists())

    def test_menu_failure_is_reported_and_menu_continues(self):
        self.copy("setup.sh")
        self.stub("build.sh", 'echo build-diagnostic >&2\nexit 7', self.work / "scripts")
        result = self.run_bash("./setup.sh", input="1\n7\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("build-diagnostic", result.stdout)
        self.assertIn("[build] exit=7", result.stdout)
        self.assertGreaterEqual(result.stdout.count("[7]"), 2)
        self.assertNotIn("build=done", (self.work / "logs/setup-state").read_text())

    def test_status_binds_absolute_library_path(self):
        self.copy("setup.sh")
        self.recorder("sudo", output="AUDIT00")
        self.recorder("systemctl", output="disabled")
        self.stub("import-license.py", "echo 'iDRAC service tag : AUDIT00'", self.work / "scripts")
        result = self.run_bash("./setup.sh", input="5\n7\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        args = self.calls()[0]
        self.assertIn("--lib", args)
        self.assertEqual(args[args.index("--lib") + 1], str(self.work / "vendor/usr/lib64/libsmbios_c.so.2"))

    def test_whiptail_receives_supported_scrollable_message_box(self):
        self.recorder("whiptail")
        helper = self.function("setup.sh", "show_output")
        result = self.run_bash('set -euo pipefail\nTUI=1\n' + helper + '\nshow_output test "diagnostic text"')
        self.assertEqual(result.returncode, 0, result.stderr)
        args = self.calls()[0][1:]
        self.assertIn("--scrolltext", args)
        self.assertIn("--msgbox", args)
        self.assertNotIn("--scrollbox", args)
        self.assertIn("diagnostic text", args)

    def test_tls_gate_rejects_pin_and_ca_errors(self):
        text = (ROOT / "scripts/healthcheck.sh").read_text()
        block = text[text.index('if command -v curl'):text.index('step_q "5. License"')]
        for rc in (0, 90, 60, 77, 83, 35):
            with self.subTest(rc=rc):
                self.config('IDRAC_PASS="test-only"\nIDRAC_TLS_PIN="sha256//test-only"\n')
                code = f'''load_config
idrac_curl() {{ printf 200; return {rc}; }}
''' + block + '\nprintf "failures=%s\\n" "$CHECKS_FAILED"\n'
                result = self.source(code)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("failures=" + ("0" if rc == 0 else "1"), result.stdout)

    def test_license_tag_is_namespace_aware_and_unambiguous(self):
        for xml, valid in (
            (f'<x:LicenseClass xmlns:x="{NS}"><x:ServiceTag>AUDIT00</x:ServiceTag></x:LicenseClass>', True),
            (f'<LicenseClass xmlns="{NS}"><ServiceTag>AUDIT00</ServiceTag></LicenseClass>', True),
            ('<L><ServiceTag>AUDIT00</ServiceTag></L>', False),
            (f'<LicenseClass xmlns="{NS}"><ServiceTag>AUDIT00</ServiceTag><ServiceTag>AUDIT01</ServiceTag></LicenseClass>', False),
            ('<L>', False),
        ):
            with self.subTest(xml=xml):
                (self.work / "license.xml").write_text(xml)
                result = self.source("load_config\nlicense_tag")
                self.assertEqual(result.returncode == 0, valid, result.stderr)
                if valid:
                    self.assertEqual(result.stdout.strip(), "AUDIT00")

    def test_license_xml_boundary_rejects_dtd_and_nested_tag_content(self):
        for encoding in ("utf-8", "utf-16"):
            xml = f'<?xml version="1.0" encoding="{encoding}"?><!DOCTYPE LicenseClass><LicenseClass xmlns="{NS}"><ServiceTag>AUDIT00</ServiceTag></LicenseClass>'
            (self.work / "license.xml").write_bytes(xml.encode(encoding))
            result = self.source("load_config\nlicense_tag")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("DTD", result.stderr)
        xml = f'<LicenseClass xmlns="{NS}"><ServiceTag>AUDIT00<x/></ServiceTag></LicenseClass>'
        (self.work / "license.xml").write_text(xml)
        self.assertNotEqual(self.source("load_config\nlicense_tag").returncode, 0)

    def test_signature_presence_uses_namespace_not_prefix(self):
        xml = f'<LicenseClass xmlns="{NS}" xmlns:other="http://www.w3.org/2000/09/xmldsig#"><ServiceTag>AUDIT00</ServiceTag><other:Signature/></LicenseClass>'
        (self.work / "license.xml").write_text(xml)
        self.assertEqual(self.source("load_config\nlicense_signature_present").returncode, 0)

    def prepare_unlock(self):
        self.copy("scripts/unlock.sh")
        self.stub("id", "echo 0")
        self.stub("healthcheck.sh", "exit 0", self.work / "scripts")
        self.recorder("svctag", directory=self.work, output="OLD0000")
        self.recorder("ipmitool")

    def test_dry_run_has_no_backup_write_or_reset(self):
        self.prepare_unlock()
        result = self.run_bash("scripts/unlock.sh --dry-run --yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("dry run complete", result.stdout)
        self.assertFalse((self.work / "backups").exists())
        self.assertFalse((self.work / "logs").exists())
        self.assertTrue(all(args[1:] == ["get"] for args in self.calls()))

    def test_unlock_stops_on_backup_failure(self):
        self.prepare_unlock()
        (self.work / "backups").write_text("not a directory")
        result = self.run_bash("scripts/unlock.sh --yes --skip-idrac-reset")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing to change firmware", result.stderr)
        self.assertTrue(all(args[1:] == ["get"] for args in self.calls()))

    def test_recovery_uses_configured_binary_and_local_transport(self):
        self.stub("id", "echo 0")
        ipmi = self.recorder("configured-ipmitool", output="Firmware Revision : test")
        self.config("IPMITOOL=" + shlex.quote(str(ipmi)) + "\n")
        helper = self.function("scripts/reset-playbook.sh", "need_ipmitool")
        result = self.source(helper + "\nneed_ipmitool\nipmi mc info")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls()), 2)
        self.assertTrue(all(args[0] == str(ipmi) and args[1:3] == ["-I", "open"] for args in self.calls()))
        self.config('IPMI_EXTRA_ARGS="-I lanplus -H remote.invalid"\n')
        result = self.source(helper + "\nneed_ipmitool")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires local KCS", result.stderr)
        self.assertEqual(len(self.calls()), 2)

    def test_restore_requires_terminal_before_mutations(self):
        self.copy("scripts/reset-playbook.sh")
        self.stub("id", "echo 0")
        ipmi = self.recorder("configured-ipmitool")
        self.config("IPMITOOL=" + shlex.quote(str(ipmi)) + "\nIDRAC_PASS='test-secret'\n")
        result = self.run_bash("scripts/reset-playbook.sh restore")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("interactive controlling terminal", result.stderr)
        self.assertEqual([args[1:] for args in self.calls()], [["-I", "open", "mc", "info"]])
        self.assertNotIn("test-secret", result.stdout + result.stderr)

    def test_restore_password_prompt_omits_secret_argument(self):
        self.stub("id", "echo 0")
        self.stub("sleep", "exit 0")
        ipmi = self.recorder("configured-ipmitool", output="Firmware Revision : test")
        self.config("IPMITOOL=" + shlex.quote(str(ipmi)) + "\nIDRAC_PASS='test-secret'\n")
        code = self.function("scripts/reset-playbook.sh", "need_ipmitool") + "\n"
        code += self.function("scripts/reset-playbook.sh", "restore") + "\n"
        # Only the terminal precondition is replaced: this test never opens a BMC.
        code += "require_password_terminal() { :; }\nrestore"
        result = self.source(code)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertIn(["-I", "open", "user", "set", "password", "2"], [args[1:] for args in calls])
        self.assertTrue(all("test-secret" not in arg for args in calls for arg in args))

    def prepare_postboot(self, importer_rc):
        self.copy("scripts/postboot-check.sh")
        self.recorder("import-license.py", rc=importer_rc, directory=self.work / "scripts")
        self.recorder("systemctl")
        self.stub("sleep", "exit 0")
        unit = self.work / "home/.config/systemd/user/idrac7-postboot.service"
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text("test unit")
        return unit

    def test_postboot_permanent_failure_is_not_retried_or_uninstalled(self):
        unit = self.prepare_postboot(4)
        result = self.run_bash("scripts/postboot-check.sh --as-service")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertTrue(unit.exists())
        self.assertEqual(len(self.calls()), 1)
        logs = list((self.work / "logs").glob("postboot-*.log"))
        self.assertIn("non-retryable", logs[0].read_text())
        self.assertEqual(logs[0].stat().st_mode & 0o777, 0o600)

    def test_postboot_transient_retry_is_bounded(self):
        unit = self.prepare_postboot(2)
        result = self.run_bash("scripts/postboot-check.sh --as-service")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertTrue(unit.exists())
        self.assertEqual(len(self.calls()), 3)

    def test_postboot_success_removes_unit_and_interactive_output_is_visible(self):
        unit = self.prepare_postboot(0)
        result = self.run_bash("scripts/postboot-check.sh --as-service --interactive")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("LICENSE IMPORT COMPLETE", result.stdout)
        self.assertFalse(unit.exists())
        self.assertEqual(len(self.calls()), 3)  # import, disable, reload

    def test_headless_user_service_needs_no_terminal(self):
        self.copy("scripts/setup-onboot.sh")
        self.stub("postboot-check.sh", "exit 0", self.work / "scripts")
        self.stub("import-license.py", "exit 0", self.work / "scripts")
        self.recorder("systemctl")
        self.recorder("loginctl")
        result = self.run_bash("scripts/setup-onboot.sh --linger")
        self.assertEqual(result.returncode, 0, result.stderr)
        unit = self.work / "home/.config/systemd/user/idrac7-postboot.service"
        text = unit.read_text()
        self.assertIn("WantedBy=default.target", text)
        self.assertIn('postboot-check.sh" --as-service', text)
        self.assertNotIn("graphical-session.target", text)
        self.assertNotIn("postboot-terminal", text)
        self.assertIn('"IDRAC7_CONF=', text)
        self.assertTrue(any(args[1:] == ["enable-linger", "audituser"] for args in self.calls()))
        if shutil.which("systemd-analyze"):
            checked = subprocess.run(
                ["systemd-analyze", "verify", str(unit)],
                capture_output=True, text=True, timeout=15, check=False,
            )
            self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_terminal_wrapper_preserves_display_and_selects_installed_terminal(self):
        self.copy("scripts/postboot-terminal.sh")
        self.recorder("postboot-check.sh", directory=self.work / "scripts")
        isolated_bin = self.work / "isolated-bin"
        isolated_bin.mkdir()
        for tool in ("bash", "dirname", "env"):
            tool_path = shutil.which(tool)
            if tool_path:
                (isolated_bin / tool).symlink_to(tool_path)
        for name in ("konsole", "xterm"):
            path = self.recorder(name, directory=isolated_bin)
            path.write_text(path.read_text().replace(
                "print('')",
                "print(json.dumps([os.environ.get('DISPLAY'), os.environ.get('WAYLAND_DISPLAY')]))",
            ))
        base_env = self.env | {"PATH": str(isolated_bin)}
        env = base_env | {"DISPLAY": ":9.0", "WAYLAND_DISPLAY": "wayland-5"}
        result = self.run_bash("scripts/postboot-terminal.sh", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(self.calls()[0][0]).name, "konsole")
        self.assertEqual(json.loads(result.stdout), [":9.0", "wayland-5"])
        (isolated_bin / "konsole").unlink()
        result = self.run_bash("scripts/postboot-terminal.sh", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(self.calls()[1][0]).name, "xterm")
        self.assertEqual(json.loads(result.stdout), [":9.0", "wayland-5"])
        result = self.run_bash("scripts/postboot-terminal.sh", env=base_env | {"WAYLAND_DISPLAY": "wayland-5"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(self.calls()[2][0]).name, "postboot-check.sh")
        result = self.run_bash("scripts/postboot-terminal.sh", env=base_env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(self.calls()[3][0]).name, "postboot-check.sh")

    def test_idrac_pin_rejects_multiline_empty_invalid_and_directory_pin_files(self):
        pin_dir = self.work / "pin-dir"
        pin_dir.mkdir()
        multi = self.work / "multi.pin"
        multi.write_text("# comment\nsha256//aaaa\nsha256//bbbb\n")
        empty = self.work / "empty.pin"
        empty.write_text("# only comments\n\n")
        invalid = self.work / "invalid.pin"
        invalid.write_text("sha256//aaaa trailing\n")
        for path in (pin_dir, multi, empty, invalid):
            with self.subTest(path=path):
                self.config(f'IDRAC_TLS_PIN="{path}"\n')
                result = self.source("load_config\nidrac_pin")
                self.assertNotEqual(result.returncode, 0)
        valid = self.work / "valid.pin"
        valid.write_text("# comment\r\n  sha256//validpin123  \r\n")
        self.config(f'IDRAC_TLS_PIN="{valid}"\n')
        result = self.source('load_config\nidrac_pin\nprintf "%s\\n" "$IDRAC_PIN_VALUE"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "sha256//validpin123")

    def test_reset_playbook_preflight_tolerates_empty_lan_print_output(self):
        self.copy("scripts/reset-playbook.sh")
        self.stub("id", "echo 0")
        ipmi = self.work / "bin/configured-ipmitool"
        ipmi.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "if [[ \"$*\" == *\"mc info\"* ]]; then echo 'Firmware Revision : 2.65'; exit 0; fi\n"
            "if [[ \"$*\" == *\"lan set 1\"* ]]; then echo 'usage: lan set <channel> <ipsrc>'; exit 1; fi\n"
            "if [[ \"$*\" == *\"delloem lan get\"* ]]; then echo 'dedicated'; exit 0; fi\n"
            "exit 0\n"
        )
        ipmi.chmod(0o755)
        self.config("IPMITOOL=" + shlex.quote(str(ipmi)) + "\n")
        result = self.run_bash("scripts/reset-playbook.sh preflight")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Preflight passed", result.stdout)

    def test_postboot_daemon_reload_failure_after_disable_still_succeeds(self):
        unit = self.prepare_postboot(0)
        self.stub(
            "systemctl",
            'if [[ "$*" == *"daemon-reload"* ]]; then exit 1; fi\nexit 0\n',
        )
        result = self.run_bash("scripts/postboot-check.sh --as-service")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(unit.exists())
        logs = list((self.work / "logs").glob("postboot-*.log"))
        self.assertIn("daemon-reload failed", logs[0].read_text())

    def test_setup_onboot_refuses_symlink_unit_file(self):
        self.copy("scripts/setup-onboot.sh")
        self.stub("postboot-check.sh", "exit 0", self.work / "scripts")
        self.stub("import-license.py", "exit 0", self.work / "scripts")
        self.recorder("systemctl")
        unit_dir = self.work / "home/.config/systemd/user"
        unit_dir.mkdir(parents=True)
        target = self.work / "outside-unit"
        target.write_text("keep")
        (unit_dir / "idrac7-postboot.service").symlink_to(target)
        result = self.run_bash("scripts/setup-onboot.sh")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must not be a symlink", result.stderr)
        self.assertEqual(target.read_text(), "keep")


if __name__ == "__main__":
    unittest.main()
