"""Check, edit, build and replay a manifest-scoped H0 project using the Python standard library."""
import argparse
from bisect import bisect_right
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
from threading import RLock
from typing import Literal, get_args

FRAME = 512 * 1024
MAX_EDIT = 64 * 1024
MAX_FILES = 8192
GRAPH = {'windows': '64', 'linux': '65', 'rv64': '66'}
RESOLVE = {'windows': '68', 'linux': '69', 'rv64': '70'}
BUILD = {'windows': '0', 'linux': '1', 'rv64': '2'}
REPLAY = {'windows': '71', 'linux': '72', 'rv64': '73'}
PROGRAM = {'windows': 'program.exe', 'linux': 'program', 'rv64': 'program.rv64'}
FORMAT = 'h0-project/2'
LEGACY = 'h0-project/1'
RECEIPT = 'h0-build/1'
MAX_RESOLVED = 1024 * 1024
MAX_BINARY = 4 * 1024 * 1024


def digest(data):
    return sha256(data).hexdigest()


def fingerprint(files):
    """Include names, order, all contents, line endings and even untouched files."""
    record = sha256(b'h0-project/1\0')
    for path, data in files:
        for part in (path.encode(), data):
            record.update(len(part).to_bytes(8, 'little'))
            record.update(part)
    return record.hexdigest()


def read_stream(source, limit):
    if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
        raise ValueError('Expected a regular file')
    data = source.read(limit + 1)
    if not data or len(data) > limit or b'\0' in data:
        raise ValueError('Expected nonempty UTF-8 within the project byte limit')
    data.decode()
    return data


def components(name):
    """Accept only portable relative manifest paths, never a client-selected path."""
    parts = name.split('/')
    if (not name.endswith('.h0') or len(name.encode()) > 4095 or
            any(not part or part.startswith(' ') or part.endswith(('.', ' ')) or
                any(ord(c) < 32 or c in '<>:"\\|?*' for c in part) for part in parts)):
        raise ValueError('Expected a relative .h0 path with forward slashes')
    return parts


def source_path(root, name, *, create=False):
    parts = components(name)
    path = root
    for n, part in enumerate(parts):
        path /= part
        if os.name == 'nt' and (os.path.isreserved(part) if hasattr(os.path, 'isreserved') else path.is_reserved()):
            raise ValueError('Reserved file name')
        if create:
            if n == len(parts) - 1:
                break
            path.mkdir(exist_ok=True)
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('Linked project paths are not supported')
    if not path.resolve().is_relative_to(root):
        raise ValueError('Project path outside configured root')
    return path


def open_sources(root, stack, cache_limit=64):
    """Pin directory handles on Linux. Reuse common parents without following links."""
    if os.name == 'nt':
        return lambda name: source_path(root, name).open('rb')
    flags = os.O_RDONLY | os.O_NOFOLLOW
    root_fd = os.open(root, flags | os.O_DIRECTORY)
    stack.callback(os.close, root_fd)
    parents = {}

    def source(name):
        parts = components(name)
        current = root_fd
        with ExitStack() as local:
            for i, part in enumerate(parts[:-1]):
                key = tuple(parts[:i + 1])
                if key in parents:
                    current = parents[key]
                    continue
                current = os.open(part, flags | os.O_DIRECTORY, dir_fd=current)
                if len(parents) < cache_limit:
                    parents[key] = current
                    stack.callback(os.close, current)
                else:
                    local.callback(os.close, current)
            return os.fdopen(os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=current), 'rb')

    return source


def read_group(root, names, cache_limit):
    """Give each reader its own handles and cap even rejected groups at one frame."""
    files = []
    remaining = FRAME
    with ExitStack() as stack:
        open_source = open_sources(root, stack, cache_limit)
        for name in names:
            with open_source(name) as source:
                data = read_stream(source, remaining)
            remaining -= len(data) + len(str(len(data))) + 1
            if remaining < 0:
                raise ValueError('Project frame exceeds 512 KiB')
            files.append((name, data))
    return files, FRAME - remaining


def load_files(root, manifest):
    root = root.resolve(strict=True)
    with manifest.open('rb') as source:
        lines = read_stream(source, FRAME).decode().removesuffix('\n').split('\n')
    if not 1 <= len(lines) <= MAX_FILES:
        raise ValueError('Expected 1 to 8192 manifest entries')
    names = [line.removesuffix('\r') for line in lines]
    if len(set(map(str.casefold, names))) != len(names):
        raise ValueError('Repeated project path')
    if len(names) < 64:
        return tuple(read_group(root, names, 64)[0])

    # Bound both the number of outstanding reads and the temporary storage.
    # Joining contiguous groups in manifest order keeps section ordinals,
    # error order and the input fingerprint independent of completion time.
    from concurrent.futures import ThreadPoolExecutor

    stride = (len(names) + 3) // 4
    files, total = [], 0
    with ThreadPoolExecutor(max_workers=4) as readers:
        groups = [readers.submit(read_group, root, names[i:i + stride], 16)
                  for i in range(0, len(names), stride)]
        for group in groups:
            rows, size = group.result()
            total += size
            if total > FRAME:
                raise ValueError('Project frame exceeds 512 KiB')
            files.extend(rows)
    return tuple(files)


class Rejected(ValueError):
    def __init__(self, operation, text):
        super().__init__(text)
        self.operation = operation
        self.text = text
        self.location = None


def read_native(invoke, mode, payload, operation):
    if len(payload) > FRAME:
        raise ValueError('Project frame exceeds 512 KiB')
    proc = invoke(mode, payload)
    if proc.returncode == 2 and (proc.stdout or proc.stderr):
        raise Rejected(operation, (proc.stdout + proc.stderr).decode(errors='replace')[:8192])
    if proc.returncode or proc.stderr or not proc.stdout:
        raise ValueError('Invalid native project response')
    return proc.stdout


@dataclass(frozen=True, slots=True)
class Span:
    ordinal: int
    name: str
    file: int
    line: int
    start: int
    end: int


def bundle(invoke, files):
    """Map the native bundle back to physical UTF-8 offsets without parsing Tape."""
    frame = b''.join(str(len(data)).encode() + b'\n' + data for _, data in files)
    reply = read_native(invoke, '67', frame, 'bundle')
    header, sep, tape = reply.partition(b'\n\n')
    rows = header.split(b'\n')
    if not sep or len(rows) != len(files) or not all(row.isdigit() for row in rows):
        raise ValueError('Invalid mode 67 bundle metadata')
    prefixes = [int(v) for v in rows]
    segments = []
    for (_, data), skip in zip(files, prefixes, strict=True):
        if skip > len(data):
            raise ValueError('Invalid native import prefix length')
        segments.append(data[skip:] + (b'' if data.endswith(b'\n') else b'\n'))
    body = b''.join(segments)
    cursor = len(tape) - len(body)
    if not tape.endswith(body) or (cursor and not (tape.startswith(b'>+') and tape[cursor - 1] == 10)):
        raise ValueError('Unexpected source transformation in bundle')
    starts = []
    for segment in segments:
        starts.append(cursor)
        cursor += len(segment)
    return tape, starts, prefixes


def section_table(invoke, files, tape, starts, prefixes):
    rows = read_native(invoke, '23', tape, 'index').decode().split('\n')
    spans, names = [], {}
    previous = 0
    last_file, last_line, last_start = -1, 1, 0
    for record in rows:
        if not record:
            continue
        ordinal, left, right, name = record.split(' ')
        start, end = int(left), int(right)
        i = bisect_right(starts, start) - 1
        if int(ordinal) != len(spans) or i < 0 or not previous <= start < end <= len(tape):
            raise ValueError('Invalid section index')
        offset = prefixes[i] - starts[i]
        a, b = start + offset, end + offset
        data = files[i][1]
        if b > len(data) or data[a:b] != tape[start:end]:
            raise ValueError('A section crosses a file boundary')
        if last_file != i:
            last_file, last_line, last_start = i, 1, 0
        last_line += data.count(b'\n', last_start, a)
        last_start = a
        span = Span(len(spans), name, i, last_line, a, b)
        spans.append(span)
        if name != '-':
            names[name] = span.ordinal if name not in names else None
        previous = end
    if not spans:
        raise ValueError('No indexed H0 sections')
    return tuple(spans), names


@dataclass(frozen=True, slots=True)
class Graph:
    callers: tuple
    callees: tuple
    calls: int

    @classmethod
    def read(cls, data):
        count, *pairs = data.splitlines()
        n = int(count)
        if not 1 <= n <= 8192:
            raise ValueError('Invalid native graph section count')
        incoming = [set() for _ in range(n)]
        outgoing = [set() for _ in range(n)]
        for edge in pairs:
            src, dst = map(int, edge.split(b' '))
            if not (0 <= src < n and 0 <= dst < n):
                raise ValueError('Invalid native graph edge')
            incoming[dst].add(src)
            outgoing[src].add(dst)
        return cls(tuple(map(sorted, incoming)), tuple(map(sorted, outgoing)), len(pairs))

    def walk(self, seeds, direction, depth):
        if direction not in ('callers', 'callees', 'both') or not 1 <= depth <= 8192:
            raise ValueError('Expected callers, callees or both and a positive depth up to 8192')
        seen = set(seeds)
        queue = deque((node, 0) for node in seeds)
        while queue:
            here, hops = queue.popleft()
            if hops == depth:
                continue
            if direction == 'both':
                neighbors = sorted(set(self.callers[here]).union(self.callees[here]))
            else:
                neighbors = self.callers[here] if direction == 'callers' else self.callees[here]
            for other in neighbors:
                if other not in seen:
                    seen.add(other)
                    queue.append((other, hops + 1))
                    yield other, hops + 1, here


def resolve(invoke, target, tape):
    """Use the compiler's own complete, target-specific import closure."""
    data = read_native(invoke, RESOLVE[target], tape, 'resolve ' + target)
    if len(data) > MAX_RESOLVED or b'\0' in data:
        raise ValueError('Invalid resolved source')
    data.decode()
    return data


def validate_targets(targets):
    if not targets or any(t not in GRAPH for t in targets) or len(set(targets)) != len(targets):
        raise ValueError('Select distinct native project targets')


class Revision:
    def __init__(self, invoke, files, targets, *, initial=False, parse=None, pin=True):
        validate_targets(targets)
        self.files = files
        self.sha = fingerprint(files)
        self.tape, starts, prefixes = bundle(invoke, files)
        self.spans, self.names = section_table(invoke, files, self.tape, starts, prefixes)
        self.graphs, self.errors, self.locations = {}, {}, {}
        self.resolved = {} if pin else None
        self.imported = set()
        for target in targets:
            try:
                data = read_native(invoke, GRAPH[target], self.tape, target)
                graph = Graph.read(data)
                if pin:
                    source = resolve(invoke, target, self.tape)
                    self.resolved[target] = digest(source)
                    if source != self.tape:
                        self.imported.add(target)
                self.graphs[target] = graph
            except Rejected as exc:
                diagnostic = parse(exc.text) if parse else None
                if diagnostic and diagnostic.section and 0 < diagnostic.section <= len(self.spans):
                    exc.location = self.location(diagnostic.section - 1)
                    self.locations[target] = exc.location
                if not initial:
                    raise
                self.errors[target] = exc.text
        if any(len(g.callers) < len(self.spans) for g in self.graphs.values()):
            raise ValueError('Native graph omits indexed sections')

    def check_inputs(self, invoke):
        for target in sorted(self.imported):
            if digest(resolve(invoke, target, self.tape)) != self.resolved[target]:
                raise ValueError('Resolved inputs changed. Reopen the project.')

    def resolve(self, selector, total=None):
        if not isinstance(selector, str):
            raise ValueError('Use a name or decimal ordinal string')
        if selector.isascii() and selector.isdecimal():
            ordinal = int(selector)
        else:
            ordinal = self.names.get(selector)
        if ordinal is None or not 0 <= ordinal < (len(self.spans) if total is None else total):
            raise ValueError('Unknown or ambiguous section. Select its ordinal.')
        return ordinal

    def text(self, span):
        return self.files[span.file][1][span.start:span.end]

    def location(self, ordinal):
        if ordinal >= len(self.spans):
            return dict(id=ordinal, imported=True)
        item = self.spans[ordinal]
        return dict(id=ordinal, name=item.name, path=self.files[item.file][0], line=item.line)


@dataclass(frozen=True)
class Edit:
    section: str
    text: str
    old: str | None = None


def single(text):
    if not isinstance(text, str) or any(c in text for c in '\0\r\n'):
        raise ValueError('Expected one line of UTF-8')
    return text.encode()


def replacements(revision, edits):
    """All old-text matches are local to a section and refer to the same revision."""
    grouped = {}
    for edit in edits:
        ordinal = revision.resolve(edit.section)
        source = revision.text(revision.spans[ordinal])
        new = single(edit.text)
        if edit.old is None:
            start, stop = 0, len(source)
        else:
            old = single(edit.old)
            start = source.find(old)
            if not old or start < 0 or source.find(old, start + 1) >= 0:
                raise ValueError('Old text must occur exactly once inside the selected section')
            stop = start + len(old)
        grouped.setdefault(ordinal, []).append((start, stop, new))
    result = {}
    for ordinal, parts in grouped.items():
        source = revision.text(revision.spans[ordinal])
        cursor, new = 0, bytearray()
        for left, right, text in sorted(parts):
            if left < cursor:
                raise ValueError('Overlapping section edits')
            new.extend(source[cursor:left])
            new.extend(text)
            cursor = right
        new.extend(source[cursor:])
        if not new:
            raise ValueError('Cannot remove a section')
        if new != source:
            result[ordinal] = bytes(new)
    return result


def splice(revision, changes, append):
    grouped = {}
    for ordinal, new in changes.items():
        span = revision.spans[ordinal]
        grouped.setdefault(span.file, []).append((span.start, span.end, new))
    files = list(revision.files)
    for index, parts in grouped.items():
        name, data = files[index]
        out, cursor = bytearray(), 0
        for start, end, text in sorted(parts):
            out.extend(data[cursor:start])
            out.extend(text)
            cursor = end
        out.extend(data[cursor:])
        files[index] = (name, bytes(out))
    if append:
        name, data = files[-1]
        newline = b'\r\n' if b'\r\n' in data else b'\n'
        lines = [single(line) for line in append]
        if not all(lines):
            raise ValueError('Append complete, named sections')
        files[-1] = name, data + (b'' if data.endswith(b'\n') else newline) + newline.join(lines) + newline
    return tuple(files)


def verify_scope(before, after, changes, append):
    """The native index must identify exactly the requested edits and new sections."""
    if len(after.spans) != len(before.spans) + len(append):
        raise ValueError('Unexpected change to section count')
    for old in before.spans:
        current = after.spans[old.ordinal]
        expected = changes.get(old.ordinal, before.text(old))
        if (old.name, old.file) != (current.name, current.file) or after.text(current) != expected:
            raise ValueError('Keep existing section names, ordinals, files and boundaries')
    for span, line in zip(after.spans[len(before.spans):], append, strict=True):
        if (span.file != len(after.files) - 1 or after.names.get(span.name) != span.ordinal
                or after.text(span) != single(line)):
            raise ValueError('Append exactly one uniquely named function per line')


def compact_change(old, new):
    """Trim whole code points. Offsets in transport are UTF-8 bytes within the section."""
    a, b = old.decode(), new.decode()
    head = tail = 0
    shorter = min(len(a), len(b))
    while head < shorter and a[head] == b[head]:
        head += 1
    while head + tail < shorter and a[-tail - 1] == b[-tail - 1]:
        tail += 1
    return [len(a[:head].encode()), len(a[:len(a) - tail].encode()), b[head:len(b) - tail]]


def packet(base, current, compiler, targets):
    changes = []
    for old in base.spans:
        before, after = base.text(old), current.text(current.spans[old.ordinal])
        if before != after:
            changes.append([old.ordinal, *compact_change(before, after)])
    append = [current.text(s).decode() for s in current.spans[len(base.spans):]]
    result = dict(format=LEGACY, compiler_sha256=compiler, targets=list(targets),
                  base_sha256=base.sha, project_sha256=current.sha, bundle_sha256=digest(current.tape),
                  changes=changes, append=append)
    if current.resolved is not None:
        result.update(format=FORMAT, resolved_sha256=dict(current.resolved))
    return result


def replay(invoke, files, compiler, targets, document):
    """Never select files, tools, targets or paths using untrusted packet fields."""
    if not isinstance(document, dict) or document.get('format') not in (LEGACY, FORMAT):
        raise ValueError('Expected an H0 project packet')
    if (document.get('compiler_sha256') != compiler or document.get('targets') != list(targets)
            or document.get('base_sha256') != fingerprint(files)):
        raise ValueError('Different compiler, configured targets or original project')
    rows, append = document.get('changes'), document.get('append')
    if not isinstance(rows, list) or not isinstance(append, list) or len(rows) + len(append) > 8192:
        raise ValueError('Invalid project packet edits')
    original = Revision(invoke, files, targets, initial=True, pin=False)
    changes = {}
    for row in rows:
        if not isinstance(row, list) or len(row) != 4 or any(type(v) is not int for v in row[:3]):
            raise ValueError('Invalid edit coordinates')
        ordinal, start, end, text = row
        if not 0 <= ordinal < len(original.spans) or ordinal in changes:
            raise ValueError('Invalid or repeated section ordinal')
        old = original.text(original.spans[ordinal])
        if not 0 <= start <= end <= len(old):
            raise ValueError('Edit outside section')
        old[:start].decode()
        old[end:].decode()
        changes[ordinal] = old[:start] + single(text) + old[end:]
    result = Revision(invoke, splice(original, changes, append), targets, pin=document['format'] == FORMAT)
    verify_scope(original, result, changes, append)
    if packet(original, result, compiler, targets) != document:
        raise ValueError('Project edits do not match a canonical checked result')
    return result


LocationField = Literal['id', 'name', 'path', 'line']
FindField = Literal[LocationField, 'matches', 'excerpt']
OpenField = Literal[LocationField, 'text']
ImpactField = Literal[LocationField, 'hops', 'via', 'imported']
SMALL_FIELDS = frozenset(('id', 'line', 'matches', 'hops', 'via', 'imported'))


def check_fields(fields, kind):
    if fields is None:
        return
    choices = get_args(kind)
    if (not isinstance(fields, list) or not 1 <= len(fields) <= len(choices)
            or any(f not in choices for f in fields) or len(set(fields)) != len(fields)):
        raise ValueError('Select distinct fields from ' + ', '.join(choices))


def present(result, fields):
    if fields is not None:
        result['fields'] = fields
        result['rows'] = [[row.get(f, False if f == 'imported' else None) for f in fields]
                          for row in result['rows']]
    return result


def page(rows, offset, limit, fields):
    maximum = 8192 if fields and SMALL_FIELDS.issuperset(fields) else 128
    if (type(offset) is not int or type(limit) is not int
            or not 0 <= offset <= 8192 or not 1 <= limit <= maximum):
        raise ValueError(f'Use an offset in 0..8192 and a limit in 1..{maximum}')
    end = offset + limit
    return dict(total=len(rows), next=end if end < len(rows) else None, rows=rows[offset:end])


class Project:
    """One trusted, immutable input list and a small stack of validated revisions."""

    def __init__(self, invoke, files, compiler, targets, *, parse=None):
        self.invoke = invoke
        self.compiler = compiler
        self.parse = parse
        self.targets = tuple(targets)
        self.base = self.current = Revision(invoke, files, targets, initial=True, parse=parse)
        self.history = deque(maxlen=8)
        self.ref = secrets.token_hex(8)
        self.lock = RLock()

    def guard(self, ref):
        if ref != self.ref:
            raise ValueError('Stale project revision. Read the current draft before editing.')

    def status(self):
        state = self.current
        return dict(ref=self.ref, files=len(state.files), sections=len(state.spans),
                    targets=list(self.targets), project_sha256=state.sha,
                    checked=not state.errors, diagnostics=state.errors,
                    diagnostic_sections=state.locations, undo=len(self.history),
                    changed=[name for (name, data), (_, old) in zip(state.files, self.base.files)
                             if data != old], append_to=state.files[-1][0])

    def find(self, literal='', name_prefix='', path='', offset=0, limit=32, ref=None, fields=None):
        if ref is not None or offset:
            self.guard(ref)
        check_fields(fields, FindField)
        if len(literal.encode()) > 1024:
            raise ValueError('Search for at most 1024 UTF-8 bytes')
        rev, rows = self.current, []
        for span in rev.spans:
            if (path and rev.files[span.file][0] != path) or not span.name.startswith(name_prefix):
                continue
            row = rev.location(span.ordinal)
            if literal:
                section = rev.text(span).decode()
                first = section.find(literal)
                if first < 0:
                    continue
                row.update(matches=section.count(literal),
                           excerpt=section[max(0, first - 48):first + len(literal) + 48])
            rows.append(row)
        return present(dict(ref=self.ref, **page(rows, offset, limit, fields)), fields)

    def open(self, sections, ref=None, fields=None):
        if ref is not None:
            self.guard(ref)
        check_fields(fields, OpenField)
        rev, rows, size = self.current, [], 0
        for key in sections:
            span = rev.spans[rev.resolve(key)]
            raw = rev.text(span)
            size += len(raw)
            if size > MAX_EDIT:
                raise ValueError('Open at most 64 KiB of sections at once')
            rows.append(dict(**rev.location(span.ordinal), text=raw.decode()))
        return present(dict(ref=self.ref, rows=rows), fields)

    def impact(self, sections, direction='callers', depth=1, target=None, offset=0, limit=32, ref=None,
               fields=None):
        if ref is not None or offset:
            self.guard(ref)
        check_fields(fields, ImpactField)
        rev = self.current
        target = self.targets[0] if target is None else target
        if target not in rev.graphs:
            raise ValueError('Select a configured target with a successful check')
        graph = rev.graphs[target]
        seeds = list(dict.fromkeys(rev.resolve(key, len(graph.callers)) for key in sections))
        found = list(graph.walk(seeds, direction, depth))
        result = page(found, offset, limit, fields)
        result['rows'] = [dict(**rev.location(node), hops=hops, via=via) for node, hops, via in result['rows']]
        return present(dict(ref=self.ref, target=target, roots=seeds, **result), fields)

    def edit(self, ref, edits, append=(), export=False):
        self.guard(ref)
        if not 1 <= len(edits) + len(append) <= 128:
            raise ValueError('Submit 1 to 128 edits and additions')
        size = sum(len(single(e.text)) + (len(single(e.old)) if e.old is not None else 0) for e in edits)
        if size + sum(len(single(s)) for s in append) > MAX_EDIT:
            raise ValueError('Edit text exceeds 64 KiB')
        before = self.current
        changes = replacements(before, edits)
        if not changes and not append:
            raise ValueError('No section changed')
        try:
            before.check_inputs(self.invoke)
            candidate = Revision(self.invoke, splice(before, changes, append), self.targets, parse=self.parse)
        except Rejected as error:
            return dict(accepted=False, ref=self.ref, operation=error.operation,
                        diagnostic=error.text, diagnostic_section=error.location)
        verify_scope(before, candidate, changes, append)
        self.history.append(before)
        self.current = candidate
        self.ref = secrets.token_hex(8)
        result = dict(accepted=True, ref=self.ref, project_sha256=candidate.sha,
                      targets=list(self.targets), check_only=True)
        if export:
            result['packet'] = packet(self.base, candidate, self.compiler, self.targets)
        return result

    def undo(self, ref):
        self.guard(ref)
        if not self.history:
            raise ValueError('No earlier draft in history')
        self.current = self.history.pop()
        self.ref = secrets.token_hex(8)
        return self.status()

    def snapshot(self, ref):
        self.guard(ref)
        fresh = Revision(self.invoke, self.current.files, self.targets)
        if (fresh.tape != self.current.tape or fresh.graphs != self.current.graphs
                or fresh.resolved != self.current.resolved):
            raise ValueError('Compiler inputs changed. Reopen the project.')
        return packet(self.base, fresh, self.compiler, self.targets)


def materialize(result, output):
    """Create a separate, complete project tree. Never open an existing file for writing."""
    output.mkdir(exist_ok=False)
    out = output.resolve(strict=True)
    for name, data in result.files:
        with source_path(out, name, create=True).open('xb') as stream:
            stream.write(data)
    with (out / 'project.txt').open('xb') as manifest:
        for name, _ in result.files:
            manifest.write(name.encode() + b'\n')
    if load_files(out, out / 'project.txt') != result.files:
        raise ValueError('Project read-back did not match the validated files')


def build_bytes(invoke, target, src, *, resolved=False):
    limit = MAX_RESOLVED if resolved else FRAME
    if not 0 < len(src) <= limit:
        raise ValueError('Build input size outside the native limit')
    mode = (REPLAY if resolved else BUILD)[target]
    proc = invoke(mode, src)
    if proc.returncode or proc.stderr or not 0 < len(proc.stdout) <= MAX_BINARY:
        # Build modes return binary bytes, never treat partial output as a diagnostic.
        action = 'replay' if resolved else 'build'
        raise ValueError(f'Native {action} failed for {target} (status {proc.returncode})')
    return proc.stdout


def checked_write(path, data):
    with path.open('xb') as dest:
        dest.write(data)
    if path.read_bytes() != data:
        raise ValueError('Read-back differs from build output')


def product(target, src, binary):
    return dict(source=target + '.h0', source_bytes=len(src), resolved_sha256=digest(src),
                program=PROGRAM[target], program_bytes=len(binary), program_sha256=digest(binary))


def build_project(invoke, revision, stamp, targets, output):
    """Compile and independently replay all targets before creating the output."""
    products, pending = {}, {}
    for target in targets:
        source = resolve(invoke, target, revision.tape)
        if revision.resolved[target] != digest(source):
            raise ValueError(f'Resolved source changed for {target}')
        binary = build_bytes(invoke, target, revision.tape)
        if build_bytes(invoke, target, source, resolved=True) != binary:
            raise ValueError(f'Normal and resolved builds differ for {target}')
        products[target] = product(target, source, binary)
        pending[target] = source, binary
    receipt = dict(format=RECEIPT, compiler_sha256=stamp, project_sha256=revision.sha,
                   bundle_sha256=digest(revision.tape), files=len(revision.files), targets=products)
    record = (json.dumps(receipt, sort_keys=True, indent=2) + '\n').encode()
    output.mkdir(exist_ok=False)
    materialize(revision, output / 'source')
    for target, (src, binary) in pending.items():
        checked_write(output / (target + '.h0'), src)
        exe = output / PROGRAM[target]
        checked_write(exe, binary)
        if target == 'linux' and os.name != 'nt':
            exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    checked_write(output / 'h0-build.json', record)
    return dict(receipt_sha256=digest(record), **receipt)


def regular(path, limit):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit or
            getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError('Expected a regular build artifact within size limits')
    with path.open('rb') as source:
        data = source.read(limit + 1)
    if len(data) != info.st_size:
        raise ValueError('Build artifact size changed')
    return data


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate JSON keys')
    return result


def verify_build(invoke, output, stamp, expected=None):
    """Use fixed local names and configured native modes only. Never run a product."""
    raw = regular(output / 'h0-build.json', 16384)
    if expected is not None and digest(raw) != expected.lower():
        raise ValueError('Unexpected build receipt hash')
    receipt = json.loads(raw.decode(), object_pairs_hook=unique_fields)
    fields = {'format', 'compiler_sha256', 'project_sha256', 'bundle_sha256', 'files', 'targets'}
    if (not isinstance(receipt, dict) or set(receipt) != fields or receipt['format'] != RECEIPT
            or not isinstance(receipt['targets'], dict) or type(receipt['files']) is not int):
        raise ValueError('Expected an H0 build receipt')
    producer = receipt['compiler_sha256']
    if not isinstance(producer, str) or len(producer) != 64 or any(c not in '0123456789abcdef' for c in producer):
        raise ValueError('Invalid producer compiler hash')
    targets = receipt['targets']
    validate_targets(targets)
    source = output / 'source'
    info = source.lstat()
    if (not stat.S_ISDIR(info.st_mode)
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError('Expected an unlinked source directory')
    manifest = source / 'project.txt'
    regular(manifest, FRAME)
    files = load_files(source, manifest)
    if (len(files) != receipt.get('files') or fingerprint(files) != receipt.get('project_sha256')
            or digest(bundle(invoke, files)[0]) != receipt.get('bundle_sha256')):
        raise ValueError('Project source differs from receipt')
    for target, entry in targets.items():
        src = regular(output / (target + '.h0'), MAX_RESOLVED)
        src.decode()
        binary = regular(output / PROGRAM[target], MAX_BINARY)
        if product(target, src, binary) != entry:
            raise ValueError(f'Artifacts differ from receipt for {target}')
        if build_bytes(invoke, target, src, resolved=True) != binary:
            raise ValueError(f'Replay differs for {target}')
    return dict(verified=True, receipt_sha256=digest(raw), compiler_sha256=stamp,
                same_compiler=stamp == producer, targets=list(targets))


def inspect_project(result, stamp, targets):
    return dict(checked=not result.errors, compiler_sha256=stamp, project_sha256=result.sha,
                bundle_sha256=digest(result.tape), files=len(result.files), sections=len(result.spans),
                targets=list(targets), resolved_sha256=result.resolved, diagnostics=result.errors,
                graphs={target: dict(sections=len(graph.callers), calls=graph.calls)
                        for target, graph in result.graphs.items()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    root = Path(__file__).resolve().parent
    compiler_name = 'h0-windows-x64.exe' if sys.platform == 'win32' else 'h0-linux-x64'
    parser.add_argument('--compiler', type=Path, default=root / 'build' / compiler_name,
                        help='Trusted compiler (default adjacent host build)')
    parser.add_argument('--compiler-sha256')
    parser.add_argument('--toolchain-root', type=Path, default=root)
    parser.add_argument('--project', type=Path, help='Original host manifest')
    parser.add_argument('--project-root', type=Path, help='Defaults to the current directory')
    parser.add_argument('--project-target', action='append', choices=GRAPH, help='Repeat in server order')
    parser.add_argument('--packet', type=Path, help='Apply this checked packet first. Use - for stdin.')
    parser.add_argument('--out', type=Path, help='New directory with an existing parent')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--check', action='store_true', help='Report graph and input hashes without writing')
    group.add_argument('--build', action='store_true', help='Compile all targets and save verified artifacts')
    group.add_argument('--verify', type=Path, metavar='DIR', help='Replay an existing build without using std/')
    parser.add_argument('--receipt-sha256', help='Expected receipt hash with --verify')
    args = parser.parse_args()
    if args.verify:
        if any((args.project, args.project_target, args.project_root, args.out, args.packet)):
            parser.error('--verify takes a build directory without project, packet or output options')
    else:
        if not args.project or args.receipt_sha256 is not None:
            parser.error('Use --project MANIFEST. Only --verify takes --receipt-sha256.')
        if args.check and args.out:
            parser.error('--check writes the result to stdout and does not take --out')
        if not args.check and not args.out:
            parser.error('Use --out NEW for a build or packet restoration')
    try:
        compiler = args.compiler.resolve(strict=True)
        stamp = digest(compiler.read_bytes())
        if args.compiler_sha256 is not None and args.compiler_sha256.lower() != stamp:
            raise ValueError('Unexpected compiler hash')
        targets = args.project_target or ['windows' if sys.platform == 'win32' else 'linux']

        def invoke(mode, payload):
            if stamp != digest(compiler.read_bytes()):
                raise ValueError('The compiler changed during revalidation')
            return subprocess.run([compiler, mode], cwd=args.toolchain_root, input=payload,
                                  capture_output=True, timeout=60)

        if args.verify:
            print(json.dumps(verify_build(invoke, args.verify, stamp, args.receipt_sha256)))
            return
        validate_targets(targets)
        files = load_files(args.project_root or Path.cwd(), args.project)
        if args.packet or not (args.build or args.check):
            packet_limit = 8 * 1024 * 1024
            raw = (sys.stdin.buffer.read(packet_limit + 1) if not args.packet or args.packet == Path('-')
                   else regular(args.packet, packet_limit))
            if len(raw) > packet_limit:
                raise ValueError('Packet exceeds 8 MiB')
            document = json.loads(raw.decode(), object_pairs_hook=unique_fields)
            result = replay(invoke, files, stamp, targets, document)
            if result.resolved is None and (args.check or args.build):
                raise ValueError('Legacy packets support source restoration only')
        else:
            result = Revision(invoke, files, targets, initial=True)
        if args.check or result.errors:
            print(json.dumps(inspect_project(result, stamp, targets)))
            if result.errors:
                raise SystemExit(2)
        elif args.build:
            print(json.dumps(build_project(invoke, result, stamp, targets, args.out)))
        else:
            materialize(result, args.out)
            print(json.dumps(dict(project_sha256=result.sha, bundle_sha256=digest(result.tape),
                                  files=len(files), targets=targets, resolved_sha256=result.resolved)))
    except Rejected as rejection:
        print(json.dumps(dict(checked=False, operation=rejection.operation, diagnostic=rejection.text)))
        raise SystemExit(2)
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
