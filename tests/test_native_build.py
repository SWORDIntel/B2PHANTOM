"""Offline native/build safety regressions; no vendor code or hardware calls.

The native executable runs only with an empty working directory and a library
path that does not exist. Build fixtures are inert text bytes, and external
build/network/package-manager commands are replaced by fail-closed stubs.
"""

import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
GCC = shutil.which("gcc")
SHA256SUM = shutil.which("sha256sum")
PKGS = (
    "libsmbios-2.2.27-4.12.1.el6.x86_64.rpm",
    "smbios-utils-bin-2.2.27-4.12.1.el6.x86_64.rpm",
)
FIXTURES = (b"inert first package fixture\n", b"inert second package fixture\n")
DIGESTS = tuple(hashlib.sha256(data).hexdigest() for data in FIXTURES)


@unittest.skipUnless(GCC, "gcc is required for native argument-validation tests")
class NativeArgumentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="b2p-native-test-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.work = Path(cls.temp.name)
        cls.binary = cls.work / "svctag"
        cls.runtime = cls.work / "empty-runtime"
        cls.runtime.mkdir()
        cls.absent_library = cls.runtime / "never-created.so"
        result = subprocess.run(
            [GCC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Wpedantic",
             "-Wstrict-aliasing=2", "-Werror", "-o", str(cls.binary),
             str(ROOT / "src/svctag.c"), "-ldl"],
            capture_output=True, text=True, timeout=30, check=False,
        )
        if result.returncode:
            raise AssertionError(f"native compilation failed:\n{result.stderr}")

    def run_native(self, *args):
        self.assertFalse(self.absent_library.exists())
        self.assertFalse((self.runtime / "vendor").exists())
        env = os.environ.copy()
        for name in ("LD_PRELOAD", "LD_AUDIT", "LD_LIBRARY_PATH"):
            env.pop(name, None)
        env["LIBSMBIOS_C_SO"] = str(self.absent_library)
        return subprocess.run(
            [str(self.binary), *args], cwd=self.runtime, env=env,
            capture_output=True, text=True, timeout=5, check=False,
        )

    def test_help_is_available_without_loading_a_library(self):
        for option in ("--help", "-h"):
            with self.subTest(option=option):
                result = self.run_native(option)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("usage:", result.stdout)
                self.assertIn("1-7 alnum chars", result.stdout)
                self.assertEqual(result.stderr, "")

    def test_invalid_commands_options_and_operands_fail_before_library_lookup(self):
        cases = (
            (), ("unknown",), ("get", "--unrecognized"), ("check", "-x"),
            ("get", "extra"), ("check", "extra"), ("set",),
            ("set", "ABC1234", "extra"), ("set", ""),
            ("set", "TOOLONG8"), ("set", "BAD!TAG"),
            ("set", "ABC1234", "--unrecognized"),
            ("get", "--lib"), ("get", "--lib="), ("get", "--lib", ""),
            ("get", "--lib", "--help"),
            ("get", "--lib", str(self.absent_library), "--lib=/absent.so"),
            ("get", "--help"), ("--help", "--unrecognized"),
        )
        for args in cases:
            with self.subTest(args=args):
                result = self.run_native(*args)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("error:", result.stderr)
                self.assertNotIn("cannot stat", result.stderr)
                self.assertNotIn("dlopen", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_valid_read_command_reaches_only_the_missing_library_guard(self):
        # A legitimate parser control, stopped by stat before any dlopen.
        cases = (
            ("get", "--lib", str(self.absent_library)),
            ("--lib=" + str(self.absent_library), "get"),
        )
        for args in cases:
            with self.subTest(args=args):
                result = self.run_native(*args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("cannot stat", result.stderr)
                self.assertNotIn("dlopen", result.stderr)

    def test_non_regular_library_path_is_rejected_before_dlopen(self):
        lib_dir = self.work / "dir.so"
        lib_dir.mkdir(exist_ok=True)
        fifo = self.work / "fifo.so"
        if not fifo.exists():
            os.mkfifo(fifo)
        for path in (lib_dir, fifo):
            with self.subTest(path=path):
                result = self.run_native("get", "--lib", str(path))
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("not a regular file", result.stderr)
                self.assertNotIn("dlopen", result.stderr)

    def test_sanitized_native_binary_handles_offline_paths(self):
        san_bin = self.work / "svctag-san"
        build = subprocess.run(
            [GCC, "-std=c11", "-O1", "-g", "-Wall", "-Wextra", "-Wpedantic",
             "-Werror", "-fsanitize=address,undefined", "-o", str(san_bin),
             str(ROOT / "src/svctag.c"), "-ldl"],
            capture_output=True, text=True, timeout=30, check=False,
        )
        if build.returncode != 0:
            self.skipTest(f"ASan/UBSan runtime not available: {build.stderr}")
        env = os.environ.copy()
        for name in ("LD_PRELOAD", "LD_AUDIT", "LD_LIBRARY_PATH"):
            env.pop(name, None)
        env["LIBSMBIOS_C_SO"] = str(self.absent_library)
        for args, expected_rc in ((("--help",), 0), (("set", "BAD!TAG"), 1),
                                  (("get", "--lib", str(self.absent_library)), 2)):
            with self.subTest(args=args):
                res = subprocess.run(
                    [str(san_bin), *args], cwd=self.runtime, env=env,
                    capture_output=True, text=True, timeout=10, check=False,
                )
                self.assertEqual(res.returncode, expected_rc, res.stderr)


@unittest.skipUnless(BASH and SHA256SUM, "bash and sha256sum are required")
class BuildIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="b2p-build-test-")
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.repo = self.work / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        self.script = self.repo / "scripts/build.sh"
        shutil.copyfile(ROOT / "scripts/build.sh", self.script)
        self.tools = self.work / "tools"
        self.tools.mkdir()
        self.calls = self.work / "tool-calls"
        self.manifest = self.work / "approved-fixture-digests.txt"
        self.write_manifest()
        self.env = os.environ.copy()
        self.env.update(PATH=str(self.tools), B2P_TEST_CALLS=str(self.calls))
        self.env.pop("B2PHANTOM_VENDOR_SHA256", None)
        self.env.pop("BASH_ENV", None)
        self.env.pop("ENV", None)
        # Only harmless filesystem/hash commands can run for real, against
        # this temporary repository. Operational commands always fail closed.
        for command in ("dirname", "sha256sum", "mkdir", "mktemp", "mv", "rm", "cp"):
            target = shutil.which(command)
            if not target:
                self.skipTest(f"required fixture tool unavailable: {command}")
            (self.tools / command).symlink_to(target)
        for command in ("gcc", "curl", "cpio", "rpm2cpio", "nm", "apt-get", "sudo"):
            self.stub(command)

    def stub(self, command, body=None):
        path = self.tools / command
        path.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"${0##*/}\" >> \"$B2P_TEST_CALLS\"\n"
            + (body or "exit 97\n"), encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    def write_manifest(self, text=None):
        if text is None:
            text = "".join(f"{digest}  {pkg}\n" for digest, pkg in zip(DIGESTS, PKGS))
        self.manifest.write_text(text, encoding="ascii")

    def run_build(self, *args, env=None):
        return subprocess.run(
            [BASH, str(self.script), *map(str, args)], cwd=self.work,
            env=env or self.env, capture_output=True, text=True,
            timeout=5, check=False,
        )

    def run_functions(self, body, *args, env=None):
        return subprocess.run(
            [BASH, "-c", 'source "$1"; shift; ' + body,
             "build-test", str(self.script), *map(str, args)],
            cwd=self.work, env=env or self.env, capture_output=True,
            text=True, timeout=5, check=False,
        )

    def assert_no_operational_commands(self):
        self.assertFalse(self.calls.exists(), self.calls.read_text() if self.calls.exists() else "")

    def test_check_deps_reports_missing_required_tools_without_side_effects(self):
        (self.tools / "rpm2cpio").unlink()
        result = self.run_build("--check-deps")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("missing build deps: rpm2cpio", result.stderr)
        self.assertNotIn("required build tools present", result.stdout)
        self.assert_no_operational_commands()
        self.assertFalse((self.repo / "vendor").exists())

    def test_check_deps_succeeds_when_required_tools_are_present(self):
        result = self.run_build("--check-deps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("required build tools present", result.stdout)
        self.assertIn("optional tools missing:", result.stderr)
        self.assert_no_operational_commands()

    def test_missing_manifest_stops_before_dependency_installation_or_download(self):
        (self.tools / "gcc").unlink()
        result = self.run_build("--checksum-file", self.work / "absent-manifest")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("checksum manifest", result.stderr)
        self.assertNotIn("missing build deps", result.stderr)
        self.assert_no_operational_commands()
        self.assertFalse((self.repo / "vendor").exists())

    def test_malformed_incomplete_duplicate_or_unexpected_manifest_stops_early(self):
        good_first = f"{DIGESTS[0]}  {PKGS[0]}\n"
        cases = (
            "# no approved values\n", good_first,
            good_first + good_first,
            f"{'g' * 64}  {PKGS[0]}\n",
            f"{DIGESTS[0]}  ../{PKGS[0]}\n",
            f"{DIGESTS[0]}  other-package.rpm\n",
        )
        (self.tools / "gcc").unlink()
        for content in cases:
            with self.subTest(content=content):
                self.write_manifest(content)
                result = self.run_build("--checksum-file=" + str(self.manifest))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("manifest", result.stderr)
                self.assertNotIn("missing build deps", result.stderr)
                self.assert_no_operational_commands()
                self.assertFalse((self.repo / "vendor").exists())

    def test_manifest_option_requires_a_single_nonempty_value(self):
        cases = (
            ("--checksum-file",), ("--checksum-file=",),
            ("--checksum-file", ""), ("--checksum-file", "--no-deps"),
            ("--checksum-file", str(self.manifest), "--checksum-file", str(self.manifest)),
        )
        for args in cases:
            with self.subTest(args=args):
                result = self.run_build(*args)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("--checksum-file", result.stderr)
                self.assert_no_operational_commands()

    def test_valid_manifest_accepts_standard_sha256_formats_and_explicit_override(self):
        self.write_manifest(
            "# locally defined inert fixtures, not vendor checksums\r\n"
            f"{DIGESTS[0].upper()} *{PKGS[0]}\r\n"
            f"{DIGESTS[1]}  {PKGS[1]}"
        )
        env = self.env | {"B2PHANTOM_VENDOR_SHA256": str(self.work / "absent")}
        result = self.run_functions(
            'parse_args "$@"; load_checksums; printf "%s\\n" "${RPM_SHA256[@]}"',
            "--checksum-file", self.manifest, env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(result.stdout.splitlines()), set(DIGESTS))
        env["B2PHANTOM_VENDOR_SHA256"] = str(self.manifest)
        result = self.run_functions("load_checksums", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_no_operational_commands()

    def test_inert_bytes_are_accepted_only_when_matching_the_expected_digest(self):
        data = self.work / "inert-data"
        data.write_bytes(FIXTURES[0])
        body = 'CHECKSUM_FILE="$1"; load_checksums; verify_rpm "$2" "${PKGS[0]}"'
        result = self.run_functions(body, self.manifest, data)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(DIGESTS[0], result.stdout)
        data.write_bytes(FIXTURES[0] + b"changed")
        result = self.run_functions(body, self.manifest, data)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("SHA-256 mismatch", result.stderr)
        self.assert_no_operational_commands()

    def test_empty_or_symlink_cache_entries_are_rejected(self):
        empty = self.work / "empty"
        empty.touch()
        target = self.work / "inert-data"
        target.write_bytes(FIXTURES[0])
        link = self.work / "symlink"
        link.symlink_to(target)
        body = 'CHECKSUM_FILE="$1"; load_checksums; verify_rpm "$2" "${PKGS[0]}"'
        for path in (empty, link):
            with self.subTest(path=path):
                result = self.run_functions(body, self.manifest, path)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("nonempty regular file", result.stderr)
        self.assert_no_operational_commands()

    def test_changed_cached_bytes_stop_before_any_extraction(self):
        cache = self.repo / "vendor/.rpm-cache"
        cache.mkdir(parents=True)
        (cache / PKGS[0]).write_bytes(FIXTURES[0])
        (cache / PKGS[1]).write_bytes(FIXTURES[1] + b"changed")
        previous = self.repo / "vendor/previous-output"
        previous.write_text("preserve", encoding="ascii")
        result = self.run_build("--no-deps", "--checksum-file", self.manifest)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("SHA-256 mismatch", result.stderr)
        self.assertEqual(previous.read_text(), "preserve")
        self.assert_no_operational_commands()

    def test_changed_download_fixture_is_not_cached_or_extracted(self):
        download = self.work / "inert-download"
        download.write_bytes(b"wrong inert bytes\n")
        env = self.env | {"B2P_TEST_DOWNLOAD": str(download)}
        self.stub(
            "curl",
            "out=''\n"
            "while [ \"$#\" -gt 0 ]; do\n"
            "  case \"$1\" in -o) out=\"$2\"; shift 2;; *) shift;; esac\n"
            "done\n"
            "[ -n \"$out\" ] || exit 98\n"
            "cp \"$B2P_TEST_DOWNLOAD\" \"$out\"\n",
        )
        result = self.run_build("--no-deps", "--checksum-file", self.manifest, env=env)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("SHA-256 mismatch", result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ["curl"])
        self.assertEqual(list((self.repo / "vendor/.rpm-cache").iterdir()), [])

    def test_smoke_invocation_binds_resolved_library_and_separates_failure(self):
        # This executable records arguments only. It is not svctag or a DLL.
        recorder = self.work / "argument-recorder"
        recorder.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$@" > "$B2P_TEST_CALLS"\nexit 1\n',
            encoding="ascii",
        )
        recorder.chmod(0o755)
        library = self.repo / "vendor/usr/lib64/never-created.so"
        env = self.env | {"LIBSMBIOS_C_SO": str(self.work / "unrelated-never-created.so")}
        result = self.run_functions('BIN="$1"; LIB="$2"; smoke_test', recorder, library, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ["get", "--lib", str(library)])
        self.assertIn("build succeeded, but firmware read was not verified", result.stderr)
        self.assertNotIn("firmware read verified;", result.stdout)


if __name__ == "__main__":
    unittest.main()
