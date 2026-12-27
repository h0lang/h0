"""Time the H0 JSON indexer and a streaming JSONL application on identical inputs."""
import argparse
import hashlib
import json
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import time


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write(path, data):
    with path.open('xb') as dest:
        dest.write(data)
    if sys.platform == 'linux':
        path.chmod(0o755)


def payloads():
    yield 'ascii', 'A tool read the current draft and returned the requested section. ' * 1024
    yield 'korean', '에이전트가 자료를 읽고 수정할 함수와 그 함수를 호출하는 위치를 찾았습니다. ' * 640
    yield 'escaped', 'print("the request is ready")\nif slots:\n    log.write("accepted\\n")\n' * 768
    yield 'short', 'ready'


def encode(obj):
    return json.dumps(obj, separators=(',', ':'), ensure_ascii=False).encode()


def stream(path, value, mib):
    # Exercise all three conditions along with a missing final LF.
    base = dict(id=12, data=value)
    chunk = b'\n'.join(encode(item) for item in
                       (base, dict(base, error=None), dict(base, error={'code': -1}))) + b'\n'
    size = max(1, (mib << 20) // len(chunk))
    repeat = max(1, min(size, (1 << 20) // len(chunk)))
    data = chunk * repeat
    fingerprint = hashlib.sha256()
    with path.open('xb') as out:
        for _ in range(size // repeat):
            out.write(data)
            fingerprint.update(data)
        tail = chunk * (size % repeat) + encode(base)
        out.write(tail)
        fingerprint.update(tail)
    return fingerprint.hexdigest(), f'{size * 3 + 1},{size}\n'.encode()


def measure(paths, arguments, source, rounds, expected=None):
    reference = expected
    elapsed = {label: [] for label in paths}
    for n in range(rounds + 1):
        for key in list(paths)[::1 if n % 2 == 0 else -1]:
            with source.open('rb') as stream_in:
                start = time.perf_counter_ns()
                result = subprocess.run([paths[key], *arguments], stdin=stream_in, capture_output=True,
                                        check=True, timeout=120)
                ms = (time.perf_counter_ns() - start) / 1e6
            if reference is None:
                reference = result.stdout
            if result.stdout != reference or result.stderr:
                raise ValueError('Different application outputs')
            if n:
                elapsed[key].append(round(ms, 3))
    medians = {k: statistics.median(v) for k, v in elapsed.items()}
    return dict(samples_ms=elapsed, median_ms=medians, answer=reference.decode().strip(),
                speedup=round(medians['before'] / medians['after'], 2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--before', required=True, type=Path, help='rebuilt baseline checkout')
    parser.add_argument('--after', default=Path(__file__).resolve().parents[1], type=Path)
    parser.add_argument('--work', type=Path, required=True, help='new directory for input files and binaries')
    parser.add_argument('--rounds', type=int, default=5)
    parser.add_argument('--mib', type=int, default=256, help='approximate bytes indexed per process in MiB')
    parser.add_argument('--stream-mib', type=int, default=64)
    args = parser.parse_args()
    if min(args.rounds, args.mib, args.stream_mib) <= 0:
        parser.error('rounds and input sizes must be positive')
    roots = dict(before=args.before.resolve(), after=args.after.resolve())
    folder = args.work.resolve()
    folder.mkdir()
    win = sys.platform == 'win32'
    compiler = 'h0-windows-x64.exe' if win else 'h0-linux-x64'
    compilers = {k: path / 'build' / compiler for k, path in roots.items()}
    report = dict(host=platform.system(), machine=platform.machine(), python=platform.python_version(),
                  compilers={k: sha(v.read_bytes()) for k, v in compilers.items()},
                  libraries={key: {name: sha((base / 'std' / name).read_bytes()) for name in ('json.h0', 'utf.h0')}
                             for key, base in roots.items()}, programs={}, index={}, stream={})
    paths = {}
    for task, source in [('index', 'bench/agent_json.h0'), ('stream', 'examples/agent-events.h0')]:
        program = (roots['after'] / source).read_bytes()
        paths[task] = {}
        info = dict(source_sha256=sha(program))
        for key, binary in compilers.items():
            executable = folder / (task + '-' + key + ('.exe' if win else ''))
            data = subprocess.check_output([binary, '0' if win else '1'], input=program, cwd=roots[key],
                                           timeout=90)
            write(executable, data)
            paths[task][key] = executable
            info[key] = dict(bytes=len(data), sha256=sha(data))
        report['programs'][task] = info
    for name, value in payloads():
        item = encode(dict(id=12, data=value, error=None))
        source = folder / (name + '.json')
        with source.open('xb') as handle:
            handle.write(item)
        passes = max(1, (args.mib << 20) // len(item))
        indexing = measure(paths['index'], [str(passes)], source, args.rounds)
        indexing.update(input_sha256=sha(item), input_bytes=len(item), passes=passes)
        report['index'][name] = indexing
        source = folder / (name + '.jsonl')
        fingerprint, expected = stream(source, value, args.stream_mib)
        streaming = measure(paths['stream'], [], source, args.rounds, expected)
        streaming.update(input_sha256=fingerprint, input_bytes=source.stat().st_size)
        report['stream'][name] = streaming
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
