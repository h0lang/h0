"""Native scalar fixture regressions, retaining flat artifacts in an existing directory."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]


class ScalarFixtures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.output = Path(os.environ.get('H0_TEST_OUTPUT_DIR', str(ROOT))).resolve(strict=True)
        if not cls.output.is_dir():
            raise ValueError('H0_TEST_OUTPUT_DIR must already exist')
        cls.checker = Path(os.environ.get('H0_TEST_SCALAR_CHECKER', str(ROOT / 'check-scalar.py'))).resolve(strict=True)
        seed = 'h0-windows-x64.exe' if os.name == 'nt' else 'h0-linux-x64'
        cls.compiler = Path(os.environ.get('H0_TEST_NATIVE_SEED', str(ROOT / 'bootstrap/seed' / seed))).resolve(strict=True)
        cls.env = os.environ.copy()
        cls.env.update(TEMP=str(cls.output), TMP=str(cls.output), TMPDIR=str(cls.output), PYTHONDONTWRITEBYTECODE='1')

    def invoke(self, source, fixtures):
        prefix = self.output / ('scalar-regression-' + secrets.token_hex(8))
        src, cases = Path(str(prefix) + '.h0'), Path(str(prefix) + '.json')
        with src.open('xb') as handle:
            handle.write(source.encode('utf-8'))
        with cases.open('x', encoding='utf-8') as handle:
            json.dump(fixtures, handle)
        result = subprocess.run([sys.executable, '-B', str(self.checker), '--compiler', str(self.compiler),
                                 '--source', str(src), '--fixtures', str(cases), '--output', str(self.output)],
                                cwd=ROOT, env=self.env, capture_output=True, text=True, encoding='utf-8', timeout=120)
        self.assertEqual(result.stderr, '')
        report = json.loads(result.stdout)
        self.assertFalse(report['new_directories_created'])
        return result.returncode, report

    def fixtures(self, cases, name='wrap_sub', arity=2):
        return {'export': name, 'arity': arity, 'cases': cases}

    def case(self, args, expected):
        return {'arguments': args, 'expected': expected}

    def test_pass_with_wrapping_u64(self):
        code, report = self.invoke('2wrap_sub -ab\n', self.fixtures([
            self.case(['5', '3'], '2'), self.case(['0', '1'], '18446744073709551615')]))
        self.assertEqual((code, report['status'], report['cases_passed']), (0, 'pass', 2))

    def test_full_u64_readback(self):
        code, report = self.invoke('2wrap_sub -ab\n', self.fixtures([self.case(['0', '1'], '0')]))
        self.assertEqual((code, report['status']), (1, 'mismatch'))
        self.assertEqual(report['first_mismatch'], {'index_zero_based': 0, 'arguments': ['0', '1'],
                                                  'expected': '0', 'actual': '18446744073709551615'})

    def test_unordered_clamp_counterexample(self):
        code, report = self.invoke('3clamp_unordered ?<ab.b ?>ac.c a\n',
                                  self.fixtures([self.case(['5', '10', '0'], '5')], 'clamp_unordered', 3))
        self.assertEqual((code, report['status']), (1, 'mismatch'))
        self.assertEqual(report['first_mismatch']['actual'], '10')

    def test_second_batch_preserves_global_index(self):
        cases = [self.case(['5', '3'], '2') for _ in range(128)] + [self.case(['0', '1'], '0')]
        code, report = self.invoke('2wrap_sub -ab\n', self.fixtures(cases))
        self.assertEqual((code, report['status']), (1, 'mismatch'))
        self.assertEqual(report['first_mismatch']['index_zero_based'], 128)
        self.assertEqual(report['first_mismatch']['actual'], '18446744073709551615')

    def test_source_error(self):
        code, report = self.invoke('2wrap_sub :missing\t ab\n', self.fixtures([self.case(['1', '0'], '1')]))
        self.assertEqual((code, report['status']), (2, 'source_error'))
        self.assertIn('E103', report['diagnostic'])

    def test_out_of_range_fixture(self):
        code, report = self.invoke('2wrap_sub -ab\n', self.fixtures([self.case(['18446744073709551616', '0'], '0')]))
        self.assertEqual((code, report['status']), (2, 'input_or_execution_error'))
        self.assertNotIn('artifacts', report)

    def test_wrong_arity_fixture(self):
        code, report = self.invoke('2wrap_sub -ab\n', self.fixtures([self.case(['1'], '1')]))
        self.assertEqual((code, report['status']), (2, 'input_or_execution_error'))
        self.assertNotIn('artifacts', report)


if __name__ == '__main__':
    unittest.main(verbosity=2)
