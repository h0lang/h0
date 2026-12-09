"""Real native CLI argument regressions; use files in an existing directory."""
import os
from pathlib import Path
import secrets
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]


class CheckArguments(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = Path(os.environ.get('H0_TEST_OUTPUT_DIR', str(ROOT))).resolve(strict=True)
        if not cls.out.is_dir():
            raise ValueError('H0_TEST_OUTPUT_DIR must already be a directory')
        cls.valid = cls.out / ('h0-check-args-' + secrets.token_hex(8) + '.h0')
        cls.invalid = cls.out / ('h0-check-args-' + secrets.token_hex(8) + '.h0')
        cls.with_source = cls.out / ('h0-check-args-' + secrets.token_hex(8) + '.h0')
        cls.module = ROOT / ('h0-check-args-' + secrets.token_hex(8) + '.h0')
        cls.dash_module = ROOT / ('--h0-check-args-' + secrets.token_hex(8) + '.h0')
        cls.uppercase_module = ROOT / '--SANDBOX'
        cls.ignorable_module = ROOT / '--sand\u00adbox'
        with cls.valid.open('xb') as handle:
            handle.write(b'0 .42\n')
        with cls.invalid.open('xb') as handle:
            handle.write(b'0 ???\n')
        with cls.with_source.open('xb') as handle:
            handle.write(b'0 :keep\t42\n')
        with cls.module.open('xb') as handle:
            handle.write(b'1keep a\n')
        with cls.dash_module.open('xb') as handle:
            handle.write(b'1keep a\n')
        # Retain this exact-name fixture across reruns without overwriting data.
        if cls.uppercase_module.exists():
            if cls.uppercase_module.read_bytes() != b'1keep a\n':
                raise ValueError('Existing --SANDBOX file differs from the test fixture')
        else:
            with cls.uppercase_module.open('xb') as handle:
                handle.write(b'1keep a\n')
        if cls.ignorable_module.exists():
            if cls.ignorable_module.read_bytes() != b'1keep a\n':
                raise ValueError('Existing Unicode module file differs from the test fixture')
        else:
            with cls.ignorable_module.open('xb') as handle:
                handle.write(b'1keep a\n')
        cls.env = os.environ.copy()
        cls.env.update(TEMP=str(cls.out), TMP=str(cls.out), TMPDIR=str(cls.out), PYTHONDONTWRITEBYTECODE='1')
        if os.name == 'nt':
            script = os.environ.get('H0_TEST_POWERSHELL_CLI', str(ROOT / 'bootstrap/h0-cli.ps1'))
            cls.cli = ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', script]
        else:
            cls.cli = ['sh', os.environ.get('H0_TEST_SHELL_CLI', str(ROOT / 'h0'))]

    def invoke(self, *args):
        return subprocess.run(self.cli + ['check'] + list(args), cwd=ROOT, env=self.env,
                              capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30)

    def rejected(self, arguments, message):
        result = self.invoke(str(self.valid), *arguments)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stdout, '')
        self.assertIn(message, result.stderr)

    def test_valid_default_target(self):
        result = self.invoke(str(self.valid))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'ok')

    def test_compiler_diagnostic_preserved(self):
        result = self.invoke(str(self.invalid))
        self.assertEqual(result.returncode, 2)
        self.assertIn('error E102', result.stdout)

    def test_unsupported_json_rejected(self):
        self.rejected(['--json'], 'unknown option: --json')

    def test_unknown_option_rejected(self):
        self.rejected(['--unrecognized'], 'unknown option: --unrecognized')

    def test_uppercase_option_rejected(self):
        self.rejected(['--SANDBOX'], 'unknown option: --SANDBOX')

    def test_uppercase_target_rejected(self):
        self.rejected(['--target', 'WIN'], 'unknown target: WIN')

    def test_culture_ignorable_option_character_rejected(self):
        self.rejected(['--sand\u00adbox'], 'unknown option:')

    def test_culture_ignorable_target_character_rejected(self):
        self.rejected(['--target', 'wi\u00adn'], 'unknown target:')

    def test_missing_target_value(self):
        self.rejected(['--target'], 'missing value for --target')

    def test_missing_module_value(self):
        self.rejected(['--with'], 'missing value for --with')

    def test_option_cannot_be_target_value(self):
        self.rejected(['--target', '--sandbox'], 'missing value for --target')

    def test_option_cannot_be_module_value(self):
        self.rejected(['--with', '--sandbox'], 'missing value for --with')

    def test_unknown_target_rejected(self):
        self.rejected(['--target', 'not-a-target'], 'unknown target: not-a-target')

    def test_bad_target_not_hidden_by_later_target(self):
        self.rejected(['--target', 'bogus', '--target', 'win'], 'unknown target: bogus')

    def test_valid_repeated_targets_preserved(self):
        result = self.invoke(str(self.valid), '--target', 'linux', '--target', 'win')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), 'ok')

    def test_explicit_target(self):
        result = self.invoke(str(self.valid), '--target', 'win')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'ok')

    def test_sandbox_option_preserved(self):
        result = self.invoke(str(self.valid), '--sandbox')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), 'ok')

    def test_explicit_module_preserved(self):
        result = self.invoke(str(self.with_source), '--with', self.module.name)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), 'ok')

    def test_dash_prefixed_module_path_preserved(self):
        result = self.invoke(str(self.with_source), '--with', self.dash_module.name)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), 'ok')

    def test_uppercase_option_spelling_is_valid_module_operand(self):
        result = self.invoke(str(self.with_source), '--with', self.uppercase_module.name)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), 'ok')

    def test_unicode_option_lookalike_is_valid_module_operand(self):
        result = self.invoke(str(self.with_source), '--with', self.ignorable_module.name)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), 'ok')

    def test_missing_source(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, '')
        self.assertIn('usage: h0 check', result.stderr)

    def test_extra_argument_rejected(self):
        self.rejected(['extra.h0'], 'unknown option: extra.h0')


if __name__ == '__main__':
    unittest.main()
