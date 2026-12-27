"""Optional stdio MCP bridge to an existing host-native H0 seed's check modes.

Requires Python 3.11+. By default the server uses MCP Python SDK 2.3.0.
Project --no-sdk and --jsonl use only the standard library. The adapter
does not build or run submitted programs, create directories, write source
files, or download a compiler. Configure the trusted host seed and an
existing toolchain directory explicitly.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
from typing import Annotated, Literal

Target = Literal['windows', 'linux', 'rv64']
MODES = {'windows': '5', 'linux': '6', 'rv64': '7'}
MAX_SOURCE_BYTES = 65536
# Keep space in a 512 KiB native frame for the body, selector and header.
MAX_DOCUMENT_BYTES = 432 * 1024
MAX_FRAME_BYTES = 512 * 1024
MAX_DIAGNOSTIC_CHARS = 8192
ADAPTER_VERSION = '0.3.0'
DOCUMENT_VERSION = '0.4.0'
BATCH_VERSION = '0.5.0'
PROJECT_VERSION = '0.8.0'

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


def source_bytes(source, limit=MAX_SOURCE_BYTES):
    if not isinstance(source, str):
        raise ValueError('source must be a UTF-8 string')
    try:
        tape = source.encode('utf-8')
    except UnicodeEncodeError as error:
        raise ValueError('source must contain valid UTF-8 scalar values') from error
    if len(tape) > limit:
        raise ValueError(f'source exceeds the {limit}-byte UTF-8 limit')
    return tape


class NativeCheckError(RuntimeError):
    """Tool operation failed; distinct from a native source rejection."""


class CheckPipe:
    """One compiler child, one outstanding text-only request, no automatic replays."""

    def __init__(self):
        self.child = None
        self.io = ThreadPoolExecutor(max_workers=1)

    @staticmethod
    def exchange(child, mode, payload):
        child.stdin.write(bytes([int(mode)]) + len(payload).to_bytes(4, 'little') + payload)
        child.stdin.flush()
        result = bytearray()
        while len(result) <= 4 * 1024 * 1024:
            chunk = child.stdout.read1(65536)
            if not chunk:
                break
            result.extend(chunk)
            # FF is not part of any UTF-8 source or text diagnostic.
            if len(result) >= 3 and result[-3] == 255:
                if result[-2] not in (0, 2) or result[-1] != 10 or 255 in result[:-3]:
                    break
                return subprocess.CompletedProcess(child.args, result[-2], bytes(result[:-3]), b'')
        raise NativeCheckError('Invalid native pipe response. Use a rebuilt compiler supporting mode 63.')

    def invoke(self, checker, mode, payload):
        if len(payload) > MAX_FRAME_BYTES or b'\xff' in payload:
            raise ValueError('Invalid text frame for native pipe')
        if self.child is None:
            self.child = subprocess.Popen([str(checker.compiler), '63'], cwd=checker.toolchain_root,
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.STDOUT)
        child = self.child
        response = self.io.submit(self.exchange, child, mode, payload)
        try:
            return response.result(timeout=checker.timeout_seconds)
        except TimeoutError as error:
            self.discard()
            raise subprocess.TimeoutExpired(child.args, checker.timeout_seconds) from error
        except (NativeCheckError, OSError):
            self.discard()
            raise

    def discard(self):
        # A broken frame cannot be reused. Only the child owned by this
        # adapter can be discarded, just as with subprocess.run(timeout=...).
        child, self.child = self.child, None
        if child is not None:
            with child:
                if child.poll() is None:
                    child.kill()

    def close(self):
        try:
            if self.child is not None:
                self.child.stdin.close()
                self.child.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            self.discard()
            self.io.shutdown()


class NativeChecker:
    def __init__(self, compiler, toolchain_root, expected_sha256=None, timeout_seconds=10, *, worker=False):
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
        self.pipe = CheckPipe() if worker else None

    def close(self):
        with self.lock:
            if self.pipe is not None:
                self.pipe.close()

    def _invoke(self, mode, tape):
        # No client-supplied modes, paths, project lists or build modes.
        if mode not in (*MODES.values(), '23', '24', '49', '62', '64', '65', '66', '67',
                        '68', '69', '70'):
            raise NativeCheckError('Unsupported check operation')
        with self.lock:
            try:
                if hashlib.sha256(self.compiler.read_bytes()).hexdigest() != self.compiler_sha256:
                    raise NativeCheckError('Compiler file changed after server configuration')
                if self.pipe is not None:
                    return self.pipe.invoke(self, mode, tape)
                run = subprocess.run([str(self.compiler), mode], input=tape,
                                     cwd=self.toolchain_root, capture_output=True,
                                     timeout=self.timeout_seconds)
            except subprocess.TimeoutExpired as error:
                raise NativeCheckError('Native source check exceeded its configured timeout') from error
            except OSError as error:
                raise NativeCheckError('Could not read or launch the configured native compiler') from error
        if run.returncode not in (0, 2):
            raise NativeCheckError('Native checker ended outside its documented exit protocol')
        return run

    def check(self, source, target=None) -> CheckResult:
        return self._check_bytes(source_bytes(source), target)

    def _check_bytes(self, tape, target=None) -> CheckResult:
        target = self.host_target if target is None else target
        if not isinstance(target, str) or target not in MODES:
            raise ValueError('target must be windows, linux or rv64')
        run = self._invoke(MODES[target], tape)
        diagnostic = (run.stdout + run.stderr).decode('utf-8', errors='replace')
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


@dataclass(frozen=True)
class ByteEdit:
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class DocumentSnapshot:
    base_source_sha256: str
    source_sha256: str
    check: CheckResult
    source: str | None
    edits: list[ByteEdit] | None


@dataclass(frozen=True)
class SectionIndex:
    source_sha256: str
    count: int
    sections: list[str]


@dataclass(frozen=True)
class Focus:
    source_sha256: str
    target: Target
    ref: str
    section: str
    neighbors: list[str]
    omitted_neighbors: int
    glyphs: str
    diagnostic: str
    diagnostic_truncated: bool


@dataclass(frozen=True)
class GroupFocus:
    source_sha256: str
    target: Target
    ref: str
    sections: dict[str, str]


@dataclass(frozen=True)
class SectionSpan:
    ordinal: int
    start: int
    end: int
    name: str


@dataclass(frozen=True)
class SectionTable:
    rows: list[str]
    spans: list[SectionSpan]
    lookup: dict[str, SectionSpan | None]


@dataclass(frozen=True)
class Proposal:
    accepted: bool
    base_source_sha256: str
    source_sha256: str
    target: Target
    diagnostic: str
    diagnostic_truncated: bool
    diagnostic_info: NativeDiagnostic | None
    compiler_sha256: str
    source: str | None
    edits: list[ByteEdit] | None
    check_only: Literal[True] = True


class NativeDocument:
    """Single-client, in-memory draft. The only path is supplied at startup."""

    def __init__(self, checker, path, target=None):
        self.checker = checker
        self.target = target or checker.host_target
        self.prefix = f'{int(MODES[self.target]) - 5}\n'.encode('ascii')
        with path.open('rb') as file:
            source = file.read(MAX_DOCUMENT_BYTES + 1)
        if len(source) > MAX_DOCUMENT_BYTES:
            raise ValueError(f'document exceeds the {MAX_DOCUMENT_BYTES}-byte UTF-8 limit')
        source.decode('utf-8')
        self.original = source
        self.tape = source
        self.origin = self.digest = hashlib.sha256(source).hexdigest()
        self.lock = threading.Lock()
        self.refs = {}
        self._table = None

    def _remember(self, selection):
        ref = secrets.token_hex(8)
        if len(self.refs) >= 32:
            self.refs.pop(next(iter(self.refs)))
        self.refs[ref] = (self.digest, selection)
        return ref

    def _selection(self, ref, kind, tool):
        record = self.refs.get(ref)
        if not record or record[0] != self.digest or not isinstance(record[1], kind):
            raise ValueError(f'Stale or unknown ref. Call {tool} on the current draft.')
        return record[1]

    def _read(self, mode, frame):
        run = self.checker._invoke(mode, frame)
        if run.stderr or not run.stdout:
            raise NativeCheckError('Unexpected document response. Use a rebuilt H0 compiler with mode 62.')
        reply = run.stdout.decode('utf-8')
        if run.returncode == 2:
            return '', reply[:MAX_DIAGNOSTIC_CHARS], len(reply) > MAX_DIAGNOSTIC_CHARS
        return reply, '', False

    def index(self, offset):
        with self.lock:
            rows = self._current_table().rows
            return SectionIndex(self.digest, len(rows), rows[offset:offset + 32])

    def focus(self, selector):
        if not selector or len(selector) > 8191 or not selector.isascii() or not (selector.isidentifier() or selector.isdecimal()):
            raise ValueError('Use an ASCII name or decimal ordinal from h0_index')
        with self.lock:
            query = selector.encode('ascii') + b'\n' + self.tape
            packet, error, truncated = self._read('49', self.prefix + query)
            neighbors = []
            glyphs = ''
            if error:
                # Invalid code can still have a structurally identifiable section.
                section, failure, _ = self._read('24', query)
                if failure:
                    raise NativeCheckError(failure)
            else:
                while packet and not packet.startswith('\n'):
                    row, _, packet = packet.partition('\n')
                    if row[0] not in '<>=':
                        raise NativeCheckError('Unexpected native neighbor record')
                    neighbors.append(row)
                fields = packet.split('\n', 4)
                if len(fields) != 5 or fields[0] or not fields[3].isdecimal():
                    raise NativeCheckError('Unexpected native focus packet')
                glyphs = '\n'.join(fields[1:3]).strip('\n')
                section = fields[4]
            if not section.endswith('\n') or len(section) < 2:
                raise NativeCheckError('Expected one native section')
            ref = self._remember(selector)
            return Focus(self.digest, self.target, ref, section[:-1], neighbors[:24],
                         max(0, len(neighbors) - 24), glyphs, error, truncated)

    def propose(self, ref, body, reply='receipt'):
        with self.lock:
            if reply not in ('receipt', 'source', 'patch'):
                raise ValueError('Use receipt, source or patch')
            selector = self._selection(ref, str, 'h0_focus')
            replacement = source_bytes(body)
            if not replacement or b'\r' in replacement or b'\n' in replacement:
                raise ValueError('Use one nonempty body line')
            frame = self.prefix + f'{selector}\n{len(self.tape)}\n'.encode('ascii')
            source, error, truncated = self._read('62', frame + self.tape + b'\n' + replacement)
            if error:
                return self._rejected(error, truncated)
            return self._accept(source_bytes(source, MAX_DOCUMENT_BYTES), reply)

    def _rejected(self, error, truncated):
        return Proposal(False, self.digest, self.digest, self.target, error, truncated,
                        None if truncated else parse_diagnostic(error.partition('\n')[0]),
                        self.checker.compiler_sha256, None, None)

    def _accept(self, candidate, reply, table=None):
        if candidate == self.tape:
            raise NativeCheckError('Expected a changed document')
        edits = None
        if reply == 'patch':
            from h0_patch import ranges
            edits = [ByteEdit(**entry) for entry in ranges(self.tape, candidate)]
        digest = hashlib.sha256(candidate).hexdigest()
        result = Proposal(True, self.digest, digest, self.target, '', False, None,
                          self.checker.compiler_sha256, candidate.decode('utf-8') if reply == 'source' else None, edits)
        self.tape, self.digest, self._table = candidate, digest, table
        self.refs.clear()
        return result

    def _current_table(self):
        # Under the document lock, only _accept can change the source or its index.
        if self._table is None:
            self._table = self._read_table(self.tape)
        return self._table

    def _read_table(self, tape):
        """Use the native index even for sections separated by ;; or containing quoted spaces."""
        text, error, _ = self._read('23', tape)
        if error:
            raise NativeCheckError(error)
        rows = text.rstrip('\n').split('\n')
        spans, lookup = [], {}
        cursor = 0
        for row in rows:
            ordinal, start, end, name = row.split(' ')
            span = SectionSpan(int(ordinal), int(start), int(end), name)
            if span.ordinal != len(spans) or not cursor <= span.start < span.end <= len(tape):
                raise NativeCheckError('Unexpected native section bounds')
            spans.append(span)
            lookup[ordinal] = span
            if name != '-':
                lookup[name] = None if name in lookup else span
            cursor = span.end
        return SectionTable(rows, spans, lookup)

    def focus_many(self, selectors):
        with self.lock:
            if not 1 <= len(selectors) <= 32 or len(set(selectors)) != len(selectors):
                raise ValueError('Select 1 to 32 distinct names or ordinals')
            lookup = self._current_table().lookup
            selection, sections = {}, {}
            size = 0
            for key in selectors:
                span = lookup.get(key)
                if not span or span in selection.values():
                    raise ValueError('Select each section once by unambiguous name or canonical ordinal')
                section = self.tape[span.start:span.end]
                size += len(section)
                if size > MAX_SOURCE_BYTES or b'\n' in section or b'\r' in section:
                    raise ValueError('Select single-line sections totaling at most 64 KiB')
                selection[key] = span
                sections[key] = section.decode('utf-8')
            return GroupFocus(self.digest, self.target, self._remember(selection), sections)

    def propose_many(self, ref, sections, reply='receipt'):
        """One native target check on the final draft. No intermediate state is visible."""
        with self.lock:
            selection = self._selection(ref, dict, 'h0_focus_many')
            if reply not in ('receipt', 'source', 'patch') or sections.keys() != selection.keys():
                raise ValueError('Supply all focused sections and use receipt, source or patch')
            replacements = {}
            size = 0
            for key, span in selection.items():
                value = source_bytes(sections[key])
                size += len(value)
                if not value or b'\n' in value or b'\r' in value or size > MAX_SOURCE_BYTES:
                    raise ValueError('Use nonempty single-line sections totaling at most 64 KiB')
                replacements[span.ordinal] = value

            # Offsets in a group always refer to the same original bytes.
            parts, expected = [], []
            cursor = shift = 0
            for span in self._current_table().spans:
                start = span.start + shift
                if span.ordinal in replacements:
                    value = replacements[span.ordinal]
                    parts.extend((self.tape[cursor:span.start], value))
                    cursor = span.end
                    shift += len(value) - (span.end - span.start)
                expected.append(SectionSpan(span.ordinal, start, span.end + shift, span.name))
            parts.append(self.tape[cursor:])
            candidate = b''.join(parts)
            if len(candidate) > MAX_DOCUMENT_BYTES:
                raise ValueError('Draft exceeds the document limit')
            check = self.checker._check_bytes(candidate, self.target)
            if not check.valid:
                return self._rejected(check.diagnostic, check.diagnostic_truncated)
            # A valid program may still have inserted, swallowed or renamed sections.
            table = self._read_table(candidate)
            if table.spans != expected:
                raise ValueError('Keep every section name, ordinal and boundary intact')
            return self._accept(candidate, reply, table)

    def snapshot(self, patch_only=False):
        with self.lock:
            check = self.checker._check_bytes(self.tape, self.target)
            source = None if patch_only else self.tape.decode('utf-8')
            edits = None
            if patch_only and check.valid:
                from h0_patch import ranges
                edits = [ByteEdit(**entry) for entry in ranges(self.original, self.tape)]
            return DocumentSnapshot(self.origin, self.digest, check, source, edits)


def make_document_server(document, *, batch_edits=False):
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations
    from pydantic import Field

    server = MCPServer('h0-document', version=BATCH_VERSION if batch_edits else DOCUMENT_VERSION, log_level='WARNING',
                       instructions='One startup document. Focus a section, propose its body, then snapshot. '
                                    'Checks do not prove behavior. No disk writes or program execution.')
    read = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)

    def call(method, *args):
        try:
            return method(*args)
        except (NativeCheckError, ValueError) as error:
            raise ToolError(str(error)) from error

    @server.tool(annotations=read, structured_output=True)
    def h0_index(offset: Annotated[int, Field(ge=0, le=8192)] = 0) -> SectionIndex:
        """List 32 sections from offset. Rows give ordinal, UTF-8 byte start/end, name or -."""
        return call(document.index, offset)

    @server.tool(annotations=read, structured_output=True)
    def h0_focus(selector: Annotated[str, Field(min_length=1, max_length=8191)]) -> Focus:
        """Get one name or ordinal, its ref, glyphs and direct edges (> callee, < caller, = both)."""
        return call(document.focus, selector)

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                            idempotent_hint=False, open_world_hint=False),
                 structured_output=True)
    def h0_propose(ref: Annotated[str, Field(min_length=16, max_length=16)],
                   body: Annotated[str, Field(min_length=1, max_length=MAX_SOURCE_BYTES)],
                   reply: Literal['receipt', 'source', 'patch'] = 'receipt') -> Proposal:
        """Submit just the new body for a focused single-line function, e.g. {b ? a/b : 0}.
        A successful native check updates the draft and invalidates refs. Retry a rejection with the same ref.
        Use reply=patch for checked UTF-8 byte edits against the preceding draft, or source for the entire draft."""
        return call(document.propose, ref, body, reply)

    @server.tool(annotations=read, structured_output=True)
    def h0_snapshot(patch_only: bool = False) -> DocumentSnapshot:
        """Recheck the draft. Use patch_only=true for UTF-8 [start,end) edits against the original, or get full source."""
        return call(document.snapshot, patch_only)

    if batch_edits:
        @server.tool(annotations=read, structured_output=True)
        def h0_focus_many(selectors: Annotated[list[str], Field(min_length=1, max_length=32)]) -> GroupFocus:
            """Read complete sections by distinct name or ordinal. Returns one ref for the group. Limit 64 KiB."""
            return call(document.focus_many, selectors)

        @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                                idempotent_hint=False, open_world_hint=False),
                     structured_output=True)
        def h0_propose_many(ref: Annotated[str, Field(min_length=16, max_length=16)],
                            sections: Annotated[dict[str, str], Field(min_length=1, max_length=32)],
                            reply: Literal['receipt', 'source', 'patch'] = 'receipt') -> Proposal:
            """Replace all h0_focus_many keys with complete one-line sections including headers, up to 64 KiB.
            Keep names and ordinals. One target check accepts all or none. Retry a rejection with the same ref."""
            return call(document.propose_many, ref, sections, reply)

    return server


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


PROJECT_INSTRUCTIONS = ('One manifest in memory. Use h0_find or h0_open, then h0_impact and h0_edit. '
                        'Pass the latest ref. Ordinals are zero-based strings. No writes or execution.')
PROJECT_WRITES = frozenset(('h0_edit', 'h0_undo'))


def project_handlers(project, bounds, failure):
    # Keep one set of signatures, defaults, docs and call targets for both
    # transports. Neither exposes arbitrary method names or compiler modes.
    from h0_project import Edit, FindField, ImpactField, OpenField

    Selection = Annotated[list[str], bounds(min_length=1, max_length=128)]
    Ref = Annotated[str, bounds(min_length=16, max_length=16)]

    def call(method, *args):
        try:
            with project.lock:
                return method(*args)
        except (NativeCheckError, ValueError) as error:
            raise failure(str(error)) from error

    def h0_status() -> dict[str, object]:
        """Show draft ref, checked targets, initial diagnostics, changed files and append destination."""
        return call(project.status)

    def h0_find(literal: str = '', name_prefix: str = '', path: str = '', offset: int = 0,
                limit: int = 32, ref: Ref | None = None, fields: list[FindField] | None = None) -> dict[str, object]:
        """Find indexed sections by exact substring, name prefix and/or manifest path. Empty lists all.
        Use ref with next as offset. Optional fields returns ordered arrays. Limit 128, or 8192 for numeric fields."""
        return call(project.find, literal, name_prefix, path, offset, limit, ref, fields)

    def h0_open(sections: Selection, ref: Ref | None = None,
                fields: list[OpenField] | None = None) -> dict[str, object]:
        """Read sections by name or ordinal, up to 64 KiB. Optional fields returns ordered arrays."""
        return call(project.open, sections, ref, fields)

    def h0_impact(sections: Selection, direction: Literal['callers', 'callees', 'both'] = 'callers',
                  depth: int = 1, target: Target | None = None, offset: int = 0,
                  limit: int = 32, ref: Ref | None = None,
                  fields: list[ImpactField] | None = None) -> dict[str, object]:
        """Find direct or transitive neighbors. hops is shortest distance, via is predecessor.
        Depth 1..8192. Use ref on later pages. Optional fields returns ordered arrays.
        Limit 128, or 8192 for numeric and boolean fields."""
        return call(project.impact, sections, direction, depth, target, offset, limit, ref, fields)

    def h0_edit(ref: Ref, edits: Annotated[list[Edit], bounds(max_length=128)],
                append: Annotated[list[str], bounds(max_length=128)] | None = None, export: bool = False) -> dict[str, object]:
        """Atomically replace complete sections or unique old fragments and optionally append named functions.
        Use edits=[] to append only. Check all configured targets. export returns the cumulative packet."""
        return call(project.edit, ref, edits, append or (), export)

    def h0_undo(ref: Ref) -> dict[str, object]:
        """Restore the previous in-memory draft with a new ref. Keeps eight undo steps."""
        return call(project.undo, ref)

    def h0_snapshot(ref: Ref) -> dict[str, object]:
        """Recheck all targets and export one cumulative project packet against the original manifest."""
        return call(project.snapshot, ref)

    return h0_status, h0_find, h0_open, h0_impact, h0_edit, h0_undo, h0_snapshot


def make_project_server(project):
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations
    from pydantic import Field

    server = MCPServer('h0-project', version=PROJECT_VERSION, log_level='WARNING', instructions=PROJECT_INSTRUCTIONS)
    read = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
    modify = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
    for handler in project_handlers(project, Field, ToolError):
        hints = modify if handler.__name__ in PROJECT_WRITES else read
        server.tool(annotations=hints, structured_output=True)(handler)
    return server


def project_lines(project):
    """Optional stdlib transport for local clients that already know the project tool names."""
    import json
    from h0_project import Edit

    methods = dict(h0_find=project.find, h0_open=project.open, h0_status=project.status,
                   h0_impact=project.impact, h0_edit=project.edit, h0_undo=project.undo,
                   h0_snapshot=project.snapshot)
    while line := sys.stdin.buffer.readline(1024 * 1024 + 1):
        if len(line) > 1024 * 1024:
            raise ValueError('Project request exceeds 1 MiB')
        try:
            request = json.loads(line.decode())
            if not isinstance(request, dict) or request.get('name') not in methods:
                raise ValueError('Expected a project tool name')
            name = request['name']
            args = request.get('arguments', {})
            if not isinstance(args, dict):
                raise ValueError('Expected an arguments object')
            if name in ('h0_impact', 'h0_open'):
                keys = args.get('sections')
                if not isinstance(keys, list) or not 1 <= len(keys) <= 128:
                    raise ValueError('Select 1 to 128 sections')
            if name == 'h0_edit':
                if not isinstance(args.get('edits'), list) or not isinstance(args.get('append', []), list):
                    raise ValueError('Expected arrays of edits and optional additions')
                args['edits'] = [Edit(**item) for item in args['edits']]
            response = dict(result=methods[name](**args))
        except (AttributeError, TypeError, UnicodeError, json.JSONDecodeError, RecursionError):
            response = dict(error='Invalid project request')
        except (NativeCheckError, ValueError) as error:
            response = dict(error=str(error))
        sys.stdout.buffer.write(json.dumps(response, ensure_ascii=False, separators=(',', ':')).encode() + b'\n')
        sys.stdout.buffer.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compiler', required=True, type=Path, help='Host-native seed executable, not the CLI wrapper')
    parser.add_argument('--toolchain-root', required=True, type=Path, help='Existing H0 root containing std/')
    parser.add_argument('--compiler-sha256', help='Optional expected seed checksum; archive checksums differ')
    parser.add_argument('--timeout-seconds', type=float, default=10)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument('--document', type=Path, help='Serve one local UTF-8 document in memory (requires rebuilt H0)')
    scope.add_argument('--project', type=Path, help='Serve a host-supplied manifest of local H0 files in memory')
    parser.add_argument('--project-root', type=Path, help='Base for manifest paths (default current directory)')
    parser.add_argument('--project-target', choices=MODES, action='append', help='Repeat for multiple targets')
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument('--jsonl', action='store_true', help='Use newline JSON for a project without the MCP SDK')
    transport.add_argument('--no-sdk', action='store_true',
                           help='Serve project tools over synchronous MCP stdio using only the standard library')
    parser.add_argument('--document-target', choices=MODES, help='Check draft proposals for this target')
    parser.add_argument('--batch-edits', action='store_true',
                        help='Allow checked replacement of groups of complete document sections, including headers')
    parser.add_argument('--worker', action='store_true',
                        help='Reuse one native check process per server (requires rebuilt H0)')
    args = parser.parse_args()
    if args.document_target and not args.document:
        parser.error('--document-target requires --document')
    if args.batch_edits and not args.document:
        parser.error('--batch-edits requires --document')
    if args.no_sdk and not args.project:
        parser.error('--no-sdk requires --project')
    if (args.project_root or args.project_target or args.jsonl) and not args.project:
        parser.error('--project-root, --project-target and --jsonl require --project')
    try:
        checker = NativeChecker(args.compiler, args.toolchain_root, args.compiler_sha256, args.timeout_seconds,
                                worker=args.worker)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    try:
        if args.project:
            from h0_project import Project, load_files
            files = load_files(args.project_root or Path.cwd(), args.project)
            project = Project(checker._invoke, files, checker.compiler_sha256,
                              args.project_target or [checker.host_target], parse=parse_diagnostic)
            if args.jsonl:
                return project_lines(project)
            if args.no_sdk:
                from h0_project_stdio import Bounds, serve
                return serve(project_handlers(project, Bounds, ValueError), PROJECT_WRITES,
                             PROJECT_VERSION, PROJECT_INSTRUCTIONS)
            server = make_project_server(project)
        elif args.document:
            document = NativeDocument(checker, args.document, args.document_target)
            server = make_document_server(document, batch_edits=args.batch_edits)
        else:
            server = make_server(checker)
        server.run(transport='stdio')
    except (ValueError, OSError, NativeCheckError) as error:
        parser.error(str(error))
    finally:
        checker.close()


if __name__ == '__main__':
    main()
