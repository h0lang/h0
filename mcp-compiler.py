"""Optional stdio MCP bridge to an existing host-native H0 seed's check modes.

Requires Python 3.11+ and MCP Python SDK 2.3.0 to serve. The checker core uses
only the standard library. It does not build or run submitted programs, create
directories, write source files, or download a compiler. Configure the trusted
host seed and an existing toolchain directory explicitly.
"""
import argparse
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import subprocess
import sys
import threading
from typing import Annotated, Literal

Target = Literal['windows', 'linux', 'rv64']
MODES = {'windows': '5', 'linux': '6', 'rv64': '7'}
MAX_SOURCE_BYTES = 65536
MAX_DIAGNOSTIC_CHARS = 8192
ADAPTER_VERSION = '0.3.0'

# Recognize only the native single-sentence diagnostic format. Unsupported
# formats remain available as raw text. Positions are copied, never rebased.
DIAGNOSTIC_PATTERN = re.compile(
    r'error (?P<code>E[0-9]{3}): (?P<message>[^.\r\n]+)\.'
    r'(?: (?:Section (?P<section>[1-9][0-9]{0,19})\. )?'
    r'Line (?P<line>[1-9][0-9]{0,19}), column (?P<column>[1-9][0-9]{0,19})\.)?'
    r' \[hint: (?P<hint>[^\r\n]*)\]\r?\n?')


@dataclass(frozen=True)
class NativeDiagnostic:
    """Fields copied from native text; no editor-offset conversion or repair."""
    code: str
    message: str
    section: int | None
    line: int | None
    column: int | None
    hint: str


def parse_diagnostic(text) -> NativeDiagnostic | None:
    match = DIAGNOSTIC_PATTERN.fullmatch(text)
    if match is None:
        return None
    fields = match.groupdict()
    return NativeDiagnostic(
        code=fields['code'], message=fields['message'],
        section=int(fields['section']) if fields['section'] else None,
        line=int(fields['line']) if fields['line'] else None,
        column=int(fields['column']) if fields['column'] else None,
        hint=fields['hint'])


@dataclass(frozen=True)
class CheckResult:
    valid: bool
    target: Target
    native_exit: int
    diagnostic: str
    compiler_sha256: str
    check_only: Literal[True]
    source_sha256: str
    diagnostic_info: NativeDiagnostic | None = None
    diagnostic_truncated: bool = False


@dataclass(frozen=True)
class SourceEditResult:
    """An in-memory candidate and its check; no filesystem edit or success claim."""
    source: str
    base_source_sha256: str
    source_sha256: str
    check: CheckResult


def source_bytes(source):
    if not isinstance(source, str):
        raise ValueError('source must be a UTF-8 string')
    try:
        tape = source.encode('utf-8')
    except UnicodeEncodeError as error:
        raise ValueError('source must contain valid UTF-8 scalar values') from error
    if len(tape) > MAX_SOURCE_BYTES:
        raise ValueError('source exceeds the 65536-byte UTF-8 limit')
    return tape


class NativeCheckError(RuntimeError):
    """Tool operation failed; distinct from a native source rejection."""


class NativeChecker:
    def __init__(self, compiler, toolchain_root, expected_sha256=None, timeout_seconds=10):
        self.compiler = Path(compiler).resolve(strict=True)
        self.toolchain_root = Path(toolchain_root).resolve(strict=True)
        if not self.compiler.is_file() or not self.toolchain_root.is_dir():
            raise ValueError('Supply a native compiler file and an existing toolchain directory')
        if not 0 < timeout_seconds <= 60:
            raise ValueError('timeout-seconds must be greater than zero and at most 60')
        self.timeout_seconds = timeout_seconds
        self.compiler_sha256 = hashlib.sha256(self.compiler.read_bytes()).hexdigest()
        if expected_sha256 is not None:
            if not re.fullmatch(r'[0-9a-fA-F]{64}', expected_sha256):
                raise ValueError('compiler-sha256 must contain 64 hexadecimal characters')
            if self.compiler_sha256 != expected_sha256.lower():
                raise ValueError('Compiler SHA-256 does not match the configured checksum')
        if sys.platform not in ('win32', 'linux'):
            raise ValueError('This bridge requires a Windows or Linux host and its matching native seed')
        self.host_target = 'windows' if sys.platform == 'win32' else 'linux'
        self.lock = threading.Lock()

    def check(self, source, target=None) -> CheckResult:
        target = self.host_target if target is None else target
        if not isinstance(target, str) or target not in MODES:
            raise ValueError('target must be windows, linux or rv64')
        tape = source_bytes(source)
        with self.lock:
            try:
                if hashlib.sha256(self.compiler.read_bytes()).hexdigest() != self.compiler_sha256:
                    raise NativeCheckError('Compiler file changed after server configuration')
                run = subprocess.run([str(self.compiler), MODES[target]], input=tape,
                                     cwd=self.toolchain_root, capture_output=True,
                                     timeout=self.timeout_seconds)
            except subprocess.TimeoutExpired as error:
                raise NativeCheckError('Native source check exceeded its configured timeout') from error
            except OSError as error:
                raise NativeCheckError('Could not read or launch the configured native compiler') from error
        diagnostic = (run.stdout + run.stderr).decode('utf-8', errors='replace')
        if run.returncode not in (0, 2):
            raise NativeCheckError('Native checker ended outside its documented exit protocol')
        if run.returncode == 0 and (run.stdout.strip() != b'ok' or run.stderr):
            raise NativeCheckError('Native checker did not return its documented success response')
        if run.returncode == 2 and not diagnostic.strip():
            raise NativeCheckError('Native checker rejected source without a diagnostic')
        rejected = run.returncode == 2
        truncated = rejected and len(diagnostic) > MAX_DIAGNOSTIC_CHARS
        return CheckResult(valid=not rejected, target=target, native_exit=run.returncode,
                           diagnostic=diagnostic[:MAX_DIAGNOSTIC_CHARS] if rejected else '',
                           compiler_sha256=self.compiler_sha256, check_only=True,
                           source_sha256=hashlib.sha256(tape).hexdigest(),
                           diagnostic_info=parse_diagnostic(diagnostic) if rejected and not truncated else None,
                           diagnostic_truncated=truncated)


    def replace_and_check(self, source, expected_source_sha256, old, new, target=None) -> SourceEditResult:
        tape = source_bytes(source)
        if not isinstance(expected_source_sha256, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', expected_source_sha256):
            raise ValueError('expected_source_sha256 must contain 64 hexadecimal characters')
        digest = hashlib.sha256(tape).hexdigest()
        if expected_source_sha256.lower() != digest:
            raise ValueError('Source SHA-256 does not match expected_source_sha256')
        source_bytes(old)
        source_bytes(new)
        if not old:
            raise ValueError('old must be nonempty')
        if old == new:
            raise ValueError('Replacement must change the source')
        start = source.find(old)
        if start < 0 or source.find(old, start + 1) >= 0:
            raise ValueError('old must match exactly once, including overlapping matches')
        candidate = source[:start] + new + source[start + len(old):]
        candidate_bytes = source_bytes(candidate)
        check = self.check(candidate, target)
        return SourceEditResult(source=candidate, base_source_sha256=digest,
                                source_sha256=hashlib.sha256(candidate_bytes).hexdigest(), check=check)


def make_server(checker):
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations
    from pydantic import Field

    server = MCPServer(
        'h0-compiler-check', version=ADAPTER_VERSION, log_level='WARNING',
        instructions='Check H0 source with the configured native seed. Valid syntax is not a behavior proof. '
                     'Use the native seed subset and run independent behavior fixtures separately.')

    @server.tool(
        name='h0_check_source',
        description='Check a complete H0 Tape source string with the actual native seed frontend. '
                    'Returns valid=false with native diagnostic text and recognized code/location/hint metadata. '
                    'Missing positions remain null; columns are native-reported, not editor offsets. Does not build or run '
                    'the submitted program. Native seed subset, not the full Python compiler grammar. '
                    'Source is limited to 65536 UTF-8 bytes; standard imports use the configured toolchain directory.',
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False,
                                    idempotent_hint=True, open_world_hint=False),
        structured_output=True)
    def h0_check_source(source: Annotated[str, Field(max_length=MAX_SOURCE_BYTES)],
                        target: Target = checker.host_target) -> CheckResult:
        try:
            return checker.check(source, target)
        except (NativeCheckError, ValueError) as error:
            raise ToolError(str(error)) from error

    @server.tool(
        name='h0_replace_and_check',
        description='Replace one exact unique substring in a complete source string, bound to its '
                    'expected SHA-256, then check the candidate with the native frontend. Use the '
                    'source_sha256 returned by h0_check_source. TAB, CRLF and Unicode outside the '
                    'replacement stay exact. No fuzzy matches, inferred fixes, files or execution. '
                    'Returns candidate source and nested check; check.valid=false means rejection, '
                    'not a successful repair. Stale hashes, missing/ambiguous matches and no-ops are tool errors.',
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False,
                                    idempotent_hint=True, open_world_hint=False),
        structured_output=True)
    def h0_replace_and_check(source: Annotated[str, Field(max_length=MAX_SOURCE_BYTES)],
                             expected_source_sha256: Annotated[str, Field(min_length=64, max_length=64)],
                             old: Annotated[str, Field(min_length=1, max_length=MAX_SOURCE_BYTES)],
                             new: Annotated[str, Field(max_length=MAX_SOURCE_BYTES)],
                             target: Target = checker.host_target) -> SourceEditResult:
        try:
            return checker.replace_and_check(source, expected_source_sha256, old, new, target)
        except (NativeCheckError, ValueError) as error:
            raise ToolError(str(error)) from error

    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compiler', required=True, type=Path, help='Host-native seed executable, not the CLI wrapper')
    parser.add_argument('--toolchain-root', required=True, type=Path, help='Existing H0 root containing std/')
    parser.add_argument('--compiler-sha256', help='Optional expected seed checksum; archive checksums differ')
    parser.add_argument('--timeout-seconds', type=float, default=10)
    args = parser.parse_args()
    try:
        checker = NativeChecker(args.compiler, args.toolchain_root, args.compiler_sha256, args.timeout_seconds)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    make_server(checker).run(transport='stdio')


if __name__ == '__main__':
    main()
