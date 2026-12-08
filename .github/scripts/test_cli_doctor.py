"""Exercise real native compilation and failure reporting; create files, not directories."""
import json
import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
WINDOWS = os.name == "nt"
WRAPPER = ROOT / ("bootstrap/h0-cli.ps1" if WINDOWS else "h0")
CHECKS = ["compiler_present", "temporary_files", "native_check", "native_build", "native_run"]


def invoke(args, wrapper=WRAPPER, env=None):
    command = (["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(wrapper)]
               if WINDOWS else ["sh", str(wrapper)])
    return subprocess.run(command + ["doctor"] + args, cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=30)


class DoctorTests(unittest.TestCase):
    def report(self, result, code):
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["platform"], "windows-x64" if WINDOWS else "linux-x64")
        self.assertEqual(list(report["checks"]), CHECKS)
        self.assertEqual(report["ready"], code == 0)
        return report["checks"]

    def test_real_native_build_and_run(self):
        self.assertEqual(set(self.report(invoke(["--json"]), 0).values()), {"pass"})

    def test_text_report(self):
        result = invoke([])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("native_run: pass", result.stdout)

    def test_usage_errors(self):
        for args in [["--unknown"], ["--JSON"], ["--json", "--json"]]:
            with self.subTest(args=args):
                result = invoke(args)
                self.assertEqual(result.returncode, 2)
                self.assertIn("usage:", result.stderr)

    def test_missing_compiler_is_json_failure(self):
        # Relocate only the wrapper file so its compiler search root is .github.
        folder = ROOT / (".github/scripts" if WINDOWS else ".github")
        with tempfile.NamedTemporaryFile(dir=folder, suffix=WRAPPER.suffix, delete=False) as f:
            path = Path(f.name)
            f.write(WRAPPER.read_bytes())
        try:
            checks = self.report(invoke(["--json"], wrapper=path), 1)
            self.assertEqual(checks["compiler_present"], "fail")
            self.assertEqual(set(list(checks.values())[1:]), {"skipped"})
        finally:
            path.unlink()

    def test_file_cannot_be_used_as_temporary_directory(self):
        with tempfile.NamedTemporaryFile(delete=False) as f:
            invalid = Path(f.name)
        env = dict(os.environ)
        for name in (["TEMP", "TMP"] if WINDOWS else ["TMPDIR"]):
            env[name] = str(invalid)
        try:
            checks = self.report(invoke(["--json"], env=env), 1)
            self.assertEqual(checks["compiler_present"], "pass")
            self.assertEqual(checks["temporary_files"], "fail")
            self.assertTrue(invalid.is_file())
        finally:
            invalid.unlink()

    def test_zero_exit_program_is_not_a_successful_smoke_run(self):
        # Fault injection: compilation succeeds, but a wrong native result must fail.
        text = WRAPPER.read_text(encoding="utf-8")
        self.assertEqual(text.count("0 .42"), 1)
        with tempfile.NamedTemporaryFile(dir=WRAPPER.parent, suffix=WRAPPER.suffix, delete=False) as f:
            path = Path(f.name)
            f.write(text.replace("0 .42", "0 .0").encode("utf-8"))
        try:
            checks = self.report(invoke(["--json"], wrapper=path), 1)
            self.assertEqual([checks[k] for k in CHECKS[:-1]], ["pass"] * 4)
            self.assertEqual(checks["native_run"], "fail")
        finally:
            path.unlink()

    @unittest.skipIf(WINDOWS, "Linux temporary-file permissions")
    def test_artifacts_are_individually_reserved_and_cleaned(self):
        # Observe allocation permissions and cleanup without changing file contents.
        probe = '''
mktemp() {
    allocated=$(command mktemp "$@") || return $?
    stat -c '%a %F' "$allocated" >> "$H0_DOCTOR_ALLOCATION_LOG"
    printf '%s\\n' "$allocated" >> "$H0_DOCTOR_PATH_LOG"
    printf '%s\\n' "$allocated"
}
'''
        text = WRAPPER.read_text(encoding="utf-8")
        self.assertEqual(text.count("cmd=${1:-help}"), 1)
        paths = []
        try:
            for folder in [WRAPPER.parent, Path(tempfile.gettempdir()), Path(tempfile.gettempdir())]:
                with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
                    paths.append(Path(f.name))
            wrapper, log, path_log = paths
            wrapper.write_text(text.replace("cmd=${1:-help}", probe + "\ncmd=${1:-help}"), encoding="utf-8")
            env = dict(os.environ, LC_ALL="C", H0_DOCTOR_ALLOCATION_LOG=str(log), H0_DOCTOR_PATH_LOG=str(path_log))
            self.report(invoke(["--json"], wrapper=wrapper, env=env), 0)
            permissions = log.read_text().splitlines()
            allocated = path_log.read_text().splitlines()
            self.assertEqual(len(allocated), 5)
            self.assertEqual(len(set(allocated)), 5)
            self.assertEqual(permissions, ["600 regular empty file"] * 5)
            self.assertTrue(all(not Path(p).exists() for p in allocated))
        finally:
            for path in paths:
                path.unlink(missing_ok=True)

    @unittest.skipIf(WINDOWS, "Linux allocation fault injection")
    def test_partial_allocation_failure_cleans_created_files(self):
        probe = '''
mktemp() {
    if [ "$(wc -l < "$H0_DOCTOR_PATH_LOG")" -eq 2 ]; then return 1; fi
    allocated=$(command mktemp "$@") || return $?
    printf '%s\\n' "$allocated" >> "$H0_DOCTOR_PATH_LOG"
    printf '%s\\n' "$allocated"
}
'''
        paths = []
        try:
            for folder in [WRAPPER.parent, Path(tempfile.gettempdir())]:
                with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
                    paths.append(Path(f.name))
            wrapper, log = paths
            text = WRAPPER.read_text(encoding="utf-8")
            wrapper.write_text(text.replace("cmd=${1:-help}", probe + "\ncmd=${1:-help}"), encoding="utf-8")
            checks = self.report(invoke(["--json"], wrapper=wrapper,
                                        env=dict(os.environ, H0_DOCTOR_PATH_LOG=str(log))), 1)
            self.assertEqual(checks["temporary_files"], "fail")
            self.assertEqual(checks["native_check"], "skipped")
            allocated = log.read_text().splitlines()
            self.assertEqual(len(allocated), 2)
            self.assertTrue(all(not Path(p).exists() for p in allocated))
        finally:
            for path in paths:
                path.unlink(missing_ok=True)

    @unittest.skipIf(WINDOWS, "Linux ELF launcher")
    def test_strict_launcher_rebuilds_from_source(self):
        if not shutil.which("as") or not shutil.which("objcopy"):
            self.skipTest("GNU binutils are only needed for source rebuild validation")
        paths = []
        try:
            for _ in range(2):
                with tempfile.NamedTemporaryFile(delete=False) as f:
                    paths.append(Path(f.name))
            obj, binary = paths
            subprocess.run(["as", "--64", "-o", str(obj), str(ROOT / "bootstrap/strict-exec-linux-x64.S")], check=True)
            subprocess.run(["objcopy", "-O", "binary", "-j", ".text", str(obj), str(binary)], check=True)
            self.assertEqual(binary.read_bytes(), (ROOT / "bootstrap/seed/h0-exec-linux-x64").read_bytes())
        finally:
            for path in paths:
                path.unlink(missing_ok=True)

    @unittest.skipIf(WINDOWS, "Linux ELF launcher")
    def test_strict_launcher_rejects_non_elf(self):
        helper = ROOT / "bootstrap/seed/h0-exec-linux-x64"
        for contents in [b"not an executable image\n", b"#!/bin/false\n", b"\x7fELF\x02\x01\x01\0" + bytes(56)]:
            with self.subTest(contents=contents):
                with tempfile.NamedTemporaryFile(delete=False) as f:
                    path = Path(f.name)
                    f.write(contents)
                try:
                    path.chmod(0o700)
                    result = subprocess.run([str(helper), str(path)], capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 126)
                finally:
                    path.unlink()

    @unittest.skipIf(WINDOWS, "Linux temporary-location validation")
    def test_unsafe_directory_metadata_is_rejected(self):
        probe = '''
stat() {
    if [ "$2" = '%a %u' ]; then printf '777 %s\\n' "$(id -u)"; else command stat "$@"; fi
}
'''
        with tempfile.NamedTemporaryFile(dir=WRAPPER.parent, delete=False) as f:
            path = Path(f.name)
        try:
            text = WRAPPER.read_text(encoding="utf-8")
            path.write_text(text.replace("cmd=${1:-help}", probe + "\ncmd=${1:-help}"), encoding="utf-8")
            checks = self.report(invoke(["--json"], wrapper=path), 1)
            self.assertEqual(checks["temporary_files"], "fail")
            self.assertEqual(checks["native_check"], "skipped")
        finally:
            path.unlink()

    @unittest.skipIf(WINDOWS, "Linux launcher integrity validation")
    def test_launcher_digest_mismatch_is_rejected(self):
        text = WRAPPER.read_text(encoding="utf-8")
        digest = "5845f45d8d98a13d072cc3d0409c2a6e9970c923ba18a0374e3677c9404477cb"
        self.assertEqual(text.count(digest), 1)
        with tempfile.NamedTemporaryFile(dir=WRAPPER.parent, delete=False) as f:
            path = Path(f.name)
            f.write(text.replace(digest, "0" * 64).encode("utf-8"))
        try:
            checks = self.report(invoke(["--json"], wrapper=path), 1)
            self.assertEqual(checks["native_build"], "pass")
            self.assertEqual(checks["native_run"], "fail")
        finally:
            path.unlink()


if __name__ == "__main__":
    unittest.main()
