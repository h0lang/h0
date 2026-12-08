"""Exercise real native compilation and failure reporting; create files, not directories."""
import json
import os
from pathlib import Path
import subprocess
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


if __name__ == "__main__":
    unittest.main()
