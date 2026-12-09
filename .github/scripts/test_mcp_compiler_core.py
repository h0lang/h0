"""Native check-only bridge regressions; no SDK, directories or generated code."""
import dataclasses
import importlib.util
import hashlib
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
                self.assertIsNone(result.diagnostic_info)
                self.assertFalse(result.diagnostic_truncated)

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
        self.assertEqual(set(value),{'valid','target','native_exit','diagnostic','compiler_sha256','check_only','source_sha256',
                                     'diagnostic_info','diagnostic_truncated'})

    def test_native_structured_locations_all_targets(self):
        cases = [('not a header\n','E101',None,1,1),
                 ('0 ???\n','E102',1,1,3),
                 ('0 :missing\n','E103',1,1,3),
                 ('# 한글 comment\n\n0 :missing\n','E103',1,3,3),
                 ('0 a\\b"😀" :missing\n','E103',1,1,10),
                 ('0 .42\n1bad ???\n','E102',2,2,6),
                 ('','E101',None,None,None)]
        for source,code,section,line,column in cases:
            for target in ('windows','linux','rv64'):
                with self.subTest(source=source,target=target):
                    result = self.checker.check(source,target)
                    info = result.diagnostic_info
                    self.assertFalse(result.valid)
                    self.assertFalse(result.diagnostic_truncated)
                    self.assertEqual((info.code,info.section,info.line,info.column),
                                     (code,section,line,column))
                    self.assertIn(info.message,result.diagnostic)
                    self.assertIn('[hint: '+info.hint+']',result.diagnostic)

    def test_unrecognized_rejection_text_is_preserved(self):
        for text in ['future native diagnostic\n',
                     'error E103: unknown call label. Line 0, column 3. [hint: x]\n',
                     'error E103: unknown call label. Line 1, column 3. [hint: x]\nextra line\n',
                     'error E103: unknown call label. Line '+('9'*100)+', column 3. [hint: x]\n']:
            with self.subTest(text=text):
                with patch.object(bridge.subprocess,'run',return_value=subprocess.CompletedProcess([],2,text.encode(),b'')):
                    result = self.checker.check('0 :missing\n')
                self.assertFalse(result.valid)
                self.assertEqual(result.diagnostic,text)
                self.assertIsNone(result.diagnostic_info)
                self.assertFalse(result.diagnostic_truncated)

    def test_truncated_diagnostics_have_no_partial_metadata(self):
        text = 'error E103: unknown call label. Section 1. Line 1, column 3. [hint: '+('한'*8300)+']\n'
        with patch.object(bridge.subprocess,'run',return_value=subprocess.CompletedProcess([],2,text.encode(),b'')):
            result = self.checker.check('0 :missing\n')
        self.assertTrue(result.diagnostic_truncated)
        self.assertEqual(result.diagnostic,text[:8192])
        self.assertIsNone(result.diagnostic_info)

    def test_exact_diagnostic_limit_is_not_truncated(self):
        prefix = 'error E103: unknown call label. Line 1, column 3. [hint: '
        text = prefix + ('x'*(8192-len(prefix)-2)) + ']\n'
        self.assertEqual(len(text),8192)
        with patch.object(bridge.subprocess,'run',return_value=subprocess.CompletedProcess([],2,text.encode(),b'')):
            result = self.checker.check('0 :missing\n')
        self.assertFalse(result.diagnostic_truncated)
        self.assertEqual(result.diagnostic,text)
        self.assertEqual(result.diagnostic_info.code,'E103')

    def test_unsupported_message_punctuation_is_raw_fallback(self):
        text = 'error E103: first sentence. second sentence. Line 1, column 3. [hint: x]\n'
        self.assertIsNone(bridge.parse_diagnostic(text))

    def test_crlf_diagnostic_and_nested_hint_brackets(self):
        text = 'error E101: invalid header. Line 2, column 1. [hint: use [shared] and "mutable"]\r\n'
        info = bridge.parse_diagnostic(text)
        self.assertEqual((info.code,info.section,info.line,info.column),('E101',None,2,1))
        self.assertEqual(info.hint,'use [shared] and "mutable"')


    def test_check_returns_exact_utf8_source_hash(self):
        for source in ['0 .42\n', '# 한글 😀\r\n0 .42\r\n', '0 ???\n']:
            self.assertEqual(self.checker.check(source).source_sha256,
                             hashlib.sha256(source.encode('utf-8')).hexdigest())

    def edit(self, source, old, new, **kw):
        return self.checker.replace_and_check(source, hashlib.sha256(source.encode('utf-8')).hexdigest(), old, new, **kw)

    def test_three_native_repairs(self):
        cases = [('0 .0\n2sat_pair c:bounded_ad\tab c\n2bounded_add c+ab ?<ca.18446744073709551615 c\n', ':bounded_ad\t', ':bounded_add\t'),
                 ('0 .0\n2max_pair ?<ab.b c\n', '?<ab.b c', '?<ab.b a'),
                 ('0entry .0\n2min_pair ?<ab.a b\n', '0entry', '0')]
        for source,old,new in cases:
            self.assertFalse(self.checker.check(source).valid)
            for target in ('windows','linux','rv64'):
                result=self.edit(source,old,new,target=target)
                self.assertTrue(result.check.valid)
                self.assertEqual(result.source,source.replace(old,new,1))
                self.assertEqual(result.check.target,target)
                self.assertEqual(result.source_sha256,result.check.source_sha256)
                self.assertEqual(result.base_source_sha256,hashlib.sha256(source.encode()).hexdigest())

    def test_preserves_tabs_crlf_and_unicode_outside_edit(self):
        source='# 한글 😀\r\n0 .0\r\n2max_pair ?<ab.b c\r\n'
        result=self.edit(source,'?<ab.b c','?<ab.b a')
        self.assertEqual(result.source.encode(),source.replace(' c\r\n',' a\r\n').encode())
        self.assertTrue(result.check.valid)
        tab='0 .0\n2f c:g\tab c\n2g +ab\n'
        self.assertEqual(self.edit(tab,':g\t',':g ').source,tab.replace(':g\t',':g '))
        self.assertFalse(self.edit(tab,':g\t',':g ').check.valid)

    def test_rejected_candidate_retained_with_negative_check(self):
        result=self.edit('0 .42\n','.42','???')
        self.assertEqual(result.source,'0 ???\n')
        self.assertFalse(result.check.valid)
        self.assertEqual(result.check.native_exit,2)
        self.assertEqual(result.source_sha256,hashlib.sha256(result.source.encode()).hexdigest())

    def test_stale_or_malformed_hash_prevents_launch(self):
        for digest in ['0'*64,'bad',None,False]:
            with patch.object(bridge.subprocess,'run') as launch:
                with self.assertRaises(ValueError):
                    self.checker.replace_and_check('0 .42\n',digest,'.42','.0')
                launch.assert_not_called()

    def test_uppercase_expected_hash(self):
        source='0 .42\n'
        result=self.checker.replace_and_check(source,hashlib.sha256(source.encode()).hexdigest().upper(),'.42','.0')
        self.assertTrue(result.check.valid)

    def test_missing_ambiguous_overlap_empty_and_noop_prevent_launch(self):
        for source,old,new in [('0 .42\n','missing','x'),('0 .0\n','0','1'),
                               ('aaaa','aaa','x'),('0 .42\n','','x'),('0 .42\n','.42','.42')]:
            with patch.object(bridge.subprocess,'run') as launch:
                with self.assertRaises(ValueError):self.edit(source,old,new)
                launch.assert_not_called()

    def test_edit_inputs_and_result_utf8_limits_before_launch(self):
        for old,new in [(False,'x'),('.42',None),('\ud800','x'),('.42','\ud800'),
                        ('.42','한'*22000),('x'*65537,'x')]:
            with patch.object(bridge.subprocess,'run') as launch:
                with self.assertRaises(ValueError):self.edit('0 .42\n',old,new)
                launch.assert_not_called()
        source='0 .42 #'+('x'*(65536-len('0 .42 #')))
        with patch.object(bridge.subprocess,'run') as launch:
            with self.assertRaises(ValueError):self.edit(source,'.42','.420')
            launch.assert_not_called()
        result=self.edit(source,'.42','.43')
        self.assertEqual(len(result.source.encode()),65536)
        self.assertTrue(result.check.valid)

    def test_empty_replacement_and_whole_source_replacement(self):
        self.assertFalse(self.edit('0 .0\n','0 .0\n','').check.valid)
        self.assertTrue(self.edit('bad','bad','0 .0\n').check.valid)

    def test_edit_native_timeout_propagates_and_recovers(self):
        with patch.object(bridge.subprocess,'run',side_effect=subprocess.TimeoutExpired('native',10)):
            with self.assertRaises(bridge.NativeCheckError):self.edit('0 .42\n','.42','.0')
        self.assertTrue(self.edit('0 .42\n','.42','.0').check.valid)

    def test_edit_invalid_target_prevents_launch(self):
        with patch.object(bridge.subprocess,'run') as launch:
            with self.assertRaises(ValueError):self.edit('0 .42\n','.42','.0',target='macos')
            launch.assert_not_called()

    def test_same_input_repeat_is_stateless(self):
        first=self.edit('0 .42\n','.42','.0')
        self.assertEqual(first,self.edit('0 .42\n','.42','.0'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
