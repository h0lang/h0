"""Compare sequential MCP stdio calls to the same H0 functions exported with #tool[].

Build and run the trusted example from this checkout. No SDK or model is needed.
Each sample sends the same inputs and receives the same ordered array of answers.
"""
import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import json
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[1]
LIBRARY = ROOT / 'examples/tools/batch.h0'
WINDOWS = sys.platform == 'win32'
COMPILER = ROOT / 'build' / ('h0-windows-x64.exe' if WINDOWS else 'h0-linux-x64')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()


def message(method, params, ident=None):
    obj = dict(jsonrpc='2.0', method=method, params=params)
    if ident is not None:
        obj['id'] = ident
    return encode(obj) + b'\n'


def workloads(count):
    numbers, chunks, reads, selections, labels = [], [], [], [], []
    for i in range(count):
        tasks, workers = i * 65537 + 17, (i * 13) % 71
        numbers.append((dict(tasks=tasks, workers=workers), (tasks + workers - 1) // workers if workers else 0))
        limit, used, reserve, chunk = 65536, i * 37 % 70001, i % 2500, i % 512 + 1
        chunks.append((dict(limit=limit, used=used, reserve=reserve, chunk=chunk),
                       max(0, limit - used - reserve) // chunk))
        text = f'작업 {i} "ok"\n🙂'
        data = text.encode()
        offset = i % (len(data) + 2)
        reads.append((dict(text=text, offset=offset), data[offset] if offset < len(data) else None))
        result = [None, i, dict(name=text, done=bool(i % 2)), [i, False]][i % 4]
        document = {'id': i, 'a/b': [{'name': 'tool', 'value': result}]}
        selections.append((dict(document=document, path='/a~1b/0/value'), result))
        prefix = f'#{i % 17} '
        labels.append((dict(prefix=prefix, text=text), prefix + text))
    return dict(rounds=numbers, context=chunks, byte_at=reads, select=selections, label=labels)


def build(out, mapped):
    name = 'batch' if mapped else 'single'
    library = LIBRARY.read_bytes()
    if not mapped:
        library = library.replace(b'#tool[]', b'#tool')

    def run(mode, data):
        return subprocess.check_output([COMPILER, str(mode)], input=data, cwd=ROOT, timeout=60)

    tape = run(74, library)
    schema = json.loads(run(75, library))
    binary = run(0 if WINDOWS else 1, tape)
    path = out / (name + ('.exe' if WINDOWS else ''))
    with path.open('xb') as stream:
        stream.write(binary)
    if not WINDOWS:
        path.chmod(0o700)
    return path, schema, dict(library=sha(library), generated=sha(tape), executable=sha(binary))


def exchange(child, line):
    child.stdin.write(line)
    child.stdin.flush()
    reply = child.stdout.readline()
    if not reply:
        raise RuntimeError('Unexpected EOF')
    return reply


def result(reply, ident):
    obj = json.loads(reply)
    if obj.get('jsonrpc') != '2.0' or obj.get('id') != ident:
        raise ValueError('Unexpected response ID or envelope')
    return obj['result']


@contextmanager
def session(binary, catalog):
    init = dict(protocolVersion='2025-11-25', clientInfo=dict(name='h0-batch', version='1'), capabilities={})
    with subprocess.Popen([binary], cwd=binary.parent, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            info = result(exchange(child, message('initialize', init, 1)), 1)
            if info['protocolVersion'] != init['protocolVersion'] or 'tools' not in info['capabilities']:
                raise ValueError('Unexpected protocol')
            child.stdin.write(message('notifications/initialized', {}))
            if result(exchange(child, message('tools/list', {}, 2)), 2) != catalog:
                raise ValueError('Different tool schema')
            yield child
        finally:
            child.stdin.close()
        if child.wait(timeout=15) or child.stdout.read():
            raise RuntimeError('Unexpected exit or trailing reply')


def workload(name, rows, size):
    lines = []
    for start in range(0, len(rows), size or 1):
        items = [args for args, _ in rows[start:start + (size or 1)]]
        arguments = dict(items=items) if size else items[0]
        lines.append(message('tools/call', dict(name=name, arguments=arguments), len(lines) + 3))
    return lines


def sample(child, lines, expected, mapped):
    start = time.perf_counter_ns()
    replies = [exchange(child, line) for line in lines]
    elapsed = time.perf_counter_ns() - start
    answers = []
    for ident, reply in enumerate(replies, start=3):
        value = result(reply, ident)
        if value.get('isError') or json.loads(value['content'][0]['text']) != value['structuredContent']:
            raise ValueError('Mismatched tool result')
        item = value['structuredContent']['value']
        answers.extend(item if mapped else [item])
    if encode(answers) != expected:
        raise ValueError('Changed answers or row order')
    return round(elapsed / 1e6, 6), sum(map(len, replies))


def run(out, rounds, count, sizes):
    out.mkdir(exist_ok=False)
    binaries = {flag: build(out, flag) for flag in (False, True)}
    measured = {}
    for name, rows in workloads(count).items():
        expected = encode([value for _, value in rows])
        wire = {size: workload(name, rows, size) for size in [0, *sizes]}
        series = {}
        with ExitStack() as stack:
            clients = {flag: stack.enter_context(session(binary, catalog))
                       for flag, (binary, catalog, _) in binaries.items()}
            for iteration in range(rounds + 1):
                for size in list(wire)[::1 if iteration % 2 == 0 else -1]:
                    lines = wire[size]
                    elapsed, received = sample(clients[bool(size)], lines, expected, bool(size))
                    if iteration == 0:
                        series[size] = dict(calls=len(lines), sent=sum(map(len, lines)), received=received, ms=[])
                        continue
                    if received != series[size]['received']:
                        raise ValueError('Response size changed')
                    series[size]['ms'].append(elapsed)
        for entry in series.values():
            entry['median_ms'] = statistics.median(entry['ms'])
            entry['speedup'] = round(series[0]['median_ms'] / entry['median_ms'], 2)
            entry['wire_ratio'] = round((series[0]['sent'] + series[0]['received']) /
                                        (entry['sent'] + entry['received']), 2)
        measured[name] = dict(output_sha256=sha(expected), single=series[0],
                              batch={size: series[size] for size in sizes})
    return dict(host=platform.system(), machine=platform.machine(), python=platform.python_version(),
                compiler_sha256=sha(COMPILER.read_bytes()), single_sha256=binaries[False][2],
                batch_sha256=binaries[True][2], rounds=rounds, rows=count, workloads=measured)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True, help='New directory for the two executable servers')
    parser.add_argument('--rounds', type=int, default=7)
    parser.add_argument('--rows', type=int, default=2048)
    parser.add_argument('--sizes', type=int, nargs='+', default=[1, 16, 256, 1024])
    args = parser.parse_args()
    if (args.rounds < 1 or not 1 <= args.rows <= 65536 or len(set(args.sizes)) != len(args.sizes)
            or not all(1 <= size <= 1024 for size in args.sizes)):
        parser.error('Use positive rounds, 1..65536 rows and distinct sizes from 1 to 1024')
    print(json.dumps(run(args.out.resolve(), args.rounds, args.rows, args.sizes), indent=2))
