"""Native check-only bridge regressions; no SDK, directories or generated code."""
import dataclasses
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

OUT = Path(__file__).resolve().parent
ROOT = Path(__file__).resolve().parents[2]
HELPER = Path(os.environ.get('H0_MCP_COMPILER_HELPER', str(ROOT/'mcp-compiler.py')))
spec = importlib.util.spec_from_file_location('h0_mcp_compiler', HELPER)
bridge = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = bridge
spec.loader.exec_module(bridge)


class CompilerBridge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ.get('H0_TEST_TOOLCHAIN_ROOT', str(ROOT))).resolve(strict=True)
        filename = 'h0-windows-x64.exe' if os.name == 'nt' else 'h0-linux-x64'
        cls.seed = Path(os.environ.get('H0_TEST_NATIVE_SEED', str(cls.root/'bootstrap/seed'/filename)))
        cls.checker = bridge.NativeChecker(cls.seed, cls.root)

    def test_native_valid_all_targets(self):
        for target in ('windows','linux','rv64'):
            with self.subTest(target=target):
                result = self.checker.check('0 .42\n',target)
                self.assertTrue(result.valid)
                self.assertTrue(result.check_only)
                self.assertEqual((result.target,result.native_exit,result.diagnostic),(target,0,''))
                self.assertEqual(result.compiler_sha256,self.checker.compiler_sha256)

    def test_syntax_diagnostic(self):
        result = self.checker.check('0 ???\n')
        self.assertFalse(result.valid)
        self.assertEqual(result.native_exit,2)
        self.assertIn('E102',result.diagnostic)

    def test_unknown_label(self):
        result = self.checker.check('0 :missing\n')
        self.assertFalse(result.valid)
        self.assertIn('E103',result.diagnostic)

    def test_standard_import_from_configured_directory(self):
        self.assertTrue(self.checker.check('>+5\n0 .42\n').valid)

    def test_unicode_comment(self):
        self.assertTrue(self.checker.check('0 .42 # 한글 검사\n').valid)

    def test_empty_source_is_rejected_by_native_frontend(self):
        self.assertFalse(self.checker.check('').valid)

    def test_input_limits_before_native_launch(self):
        for source in [' '*(bridge.MAX_SOURCE_BYTES+1),'한'*22000,'\ud800',None,False]:
            with self.subTest(source_type=type(source).__name__):
                with patch.object(bridge.subprocess,'run') as launch:
                    with self.assertRaises(ValueError):
                        self.checker.check(source)
                    launch.assert_not_called()

    def test_invalid_targets(self):
        for target in ('','macos',{},False):
            with self.subTest(target=repr(target)):
                with self.assertRaises(ValueError):
                    self.checker.check('0 .42\n',target)

    def test_configured_hash(self):
        bridge.NativeChecker(self.seed,self.root,self.checker.compiler_sha256.upper())
        for value in ('0'*64,'not-a-hash'):
            with self.assertRaises(ValueError):
                bridge.NativeChecker(self.seed,self.root,value)

    def test_invalid_timeout(self):
        for value in (0,-1,61,float('nan')):
            with self.assertRaises(ValueError):
                bridge.NativeChecker(self.seed,self.root,timeout_seconds=value)

    def test_timeout_is_operation_error_and_recovery(self):
        with patch.object(bridge.subprocess,'run',side_effect=subprocess.TimeoutExpired('native',10)):
            with self.assertRaises(bridge.NativeCheckError):
                self.checker.check('0 .42\n')
        self.assertTrue(self.checker.check('0 .42\n').valid)

    def test_unexpected_exit_and_noncheck_output(self):
        for code,output in [(99,b''),(0,b'not the check protocol')]:
            with patch.object(bridge.subprocess,'run',return_value=subprocess.CompletedProcess([],code,output,b'')):
                with self.assertRaises(bridge.NativeCheckError):
                    self.checker.check('0 .42\n')

    def test_rejection_requires_diagnostic(self):
        for output in (b'',b' \n\t'):
            with patch.object(bridge.subprocess,'run',return_value=subprocess.CompletedProcess([],2,output,b'')):
                with self.assertRaises(bridge.NativeCheckError):
                    self.checker.check('0 .42\n')
        self.assertIn('E102',self.checker.check('0 ???\n').diagnostic)

    def test_changed_compiler_rejected_before_launch(self):
        with patch.object(bridge.Path,'read_bytes',return_value=b'changed'),patch.object(bridge.subprocess,'run') as launch:
            with self.assertRaises(bridge.NativeCheckError):
                self.checker.check('0 .42\n')
            launch.assert_not_called()

    def test_report_contract(self):
        value = dataclasses.asdict(self.checker.check('0 .42\n'))
        self.assertEqual(set(value),{'valid','target','native_exit','diagnostic','compiler_sha256','check_only'})


if __name__ == '__main__':
    unittest.main(verbosity=2)
