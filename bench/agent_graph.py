"""Compare native graph queries with the previous persistent focus protocol.

Use the same real, bundled compiler source in both workers. Restrict the
comparison to the old focus projection (no self or host neighbors).
"""
import argparse
from contextlib import contextmanager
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


@contextmanager
def worker(root, binary):
    with subprocess.Popen([binary, '63'], cwd=root, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
        def send(mode, payload):
            process.stdin.write(bytes([mode]) + len(payload).to_bytes(4, 'little') + payload)
            process.stdin.flush()
            buf = bytearray()
            while len(buf) <= 4 << 20:
                chunk = process.stdout.read1(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) >= 3 and buf[-3] == 255:
                    if buf[-2:] == b'\0\n' and 255 not in buf[:-3]:
                        return bytes(buf[:-3])
                    break
            raise RuntimeError(f'Native mode {mode} rejected the request or returned a malformed frame')

        try:
            yield send
        finally:
            process.stdin.close()
        if process.wait(timeout=15):
            raise RuntimeError('Compiler worker failed')


def old_neighbors(call, tape, target, node):
    focus = call(49, f'{target}\n{node}\n'.encode() + tape)
    links, lines = [], iter(focus.split(b'\n'))
    for line in lines:
        if not line:
            break
        if line[:1] not in (b'<', b'>', b'='):
            raise ValueError('Invalid edge')
        links.append((int(line[1:].split(b' ', 1)[0]), line[0]))
    next(lines)
    next(lines)
    if int(next(lines)) != node:
        raise ValueError('Focus response points to a different section')
    return links


def native_graph(call, tape, target, names):
    header, *lines = call(64 + target, tape).splitlines()
    if int(header) != len(names):
        raise ValueError('Use the bundled self-host source without implicit imports')
    pairs = [dict() for _ in names]
    for line in lines:
        src, dst = map(int, line.split())
        if src == dst:
            continue
        for node, neighbor, flag in ((src, dst, 1), (dst, src, 2)):
            if not names[neighbor].startswith(b'_h0_host_'):
                pairs[node][neighbor] = pairs[node].get(neighbor, 0) | flag
    return [sorted((k, b' ><='[v]) for k, v in row.items()) for row in pairs]


def measure(job, versions, rounds):
    samples = {version: [] for version in versions}
    reference = None
    for n in range(rounds):
        for version in list(versions)[::1 if n % 2 == 0 else -1]:
            start = time.perf_counter_ns()
            answer, requests = job(versions[version], version == 'after')
            elapsed = (time.perf_counter_ns() - start) / 1e6
            if reference is None:
                reference = answer
            if answer != reference:
                raise ValueError(f'Unequal results for {version}')
            samples[version].append(round(elapsed, 3))
            if n == 0 and version == 'before':
                old_requests = requests
    med = {k: statistics.median(v) for k, v in samples.items()}
    return dict(samples_ms=samples, median_ms=med, speedup=round(med['before'] / med['after'], 2),
                requests=dict(before=old_requests, after=requests), result_sha256=sha(reference))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--before', type=Path, required=True, help='rebuilt baseline checkout')
    parser.add_argument('--after', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--rounds', type=int, default=5)
    parser.add_argument('--all', action='store_true', help='also time one full comparison (several minutes)')
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error('positive --rounds required')
    target = int(sys.platform == 'linux')
    roots = {'before': args.before.resolve(), 'after': args.after.resolve()}
    binary = ('h0-windows-x64.exe', 'h0-linux-x64')[target]
    paths = {k: root / 'build' / binary for k, root in roots.items()}
    tape = (roots['before'] / 'build/stage1.h0').read_bytes()
    report = dict(host=platform.system(), machine=platform.machine(), python=platform.python_version(),
                  compiler_sha256={k: sha(v.read_bytes()) for k, v in paths.items()},
                  source_sha256=sha(tape), source_bytes=len(tape))
    with worker(roots['before'], paths['before']) as old, worker(roots['after'], paths['after']) as new:
        versions = dict(before=old, after=new)
        # Resolve the input once, identically for both. Do not reuse any
        # neighborhood, focus result or graph between timed jobs.
        index = old(23, tape)
        if new(23, tape) != index:
            raise ValueError('Inconsistent indexes')
        names = [row.split()[3] for row in index.splitlines()]
        report['sections'] = len(names)
        start = names.index(b'fl')

        def check(call, _):
            return call(5 + target, tape), 1

        def impact(call, fast):
            graph = native_graph(call, tape, target, names) if fast else None
            distances = {start: 0}
            queue, queries = [start], 0
            for node in queue:
                if distances[node] >= 3:
                    continue
                links = graph[node] if fast else old_neighbors(call, tape, target, node)
                queries += 1
                for other, direction in links:
                    if direction in b'<=' and other not in distances:
                        queue.append(other)
                        distances[other] = distances[node] + 1
            report['affected_including_fl'] = len(distances)
            return json.dumps(distances, sort_keys=True).encode(), 1 if fast else queries

        def whole(call, fast):
            rows = native_graph(call, tape, target, names) if fast else [
                old_neighbors(call, tape, target, i) for i in range(len(names))]
            return json.dumps(rows, separators=(',', ':')).encode(), 1 if fast else len(names)

        for fn in versions.values():
            check(fn, None)
        report['check'] = measure(check, versions, args.rounds)
        report['fl_callers_to_depth_3'] = measure(impact, versions, args.rounds)
        if args.all:
            report['all_neighbors'] = measure(whole, versions, 1)
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
