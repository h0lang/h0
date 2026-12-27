"""Record cold CLI capacity and link times. Uses only the Python standard library."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import time


def digest(data):
    return hashlib.sha256(data).hexdigest()


def dense():
    """A root calls 8,172 workers, each of which calls 11 of the first 19 leaves."""
    rows, edges = [], []

    def calls(caller, targets):
        edges.extend((caller, target) for target in targets)
        return ' '.join(('Y:' if j+1 < len(targets) else ':') + str(n) for j, n in enumerate(targets))

    rows.append('0 ' + calls(0, range(20, 8192)))
    rows.extend(f'0-leaf{i} {i}' for i in range(1, 20))
    for i in range(20, 8192):
        rows.append(f'0-v{i} ' + calls(i, [(i+j) % 19 + 1 for j in range(11)]))
    graph = '8192\n' + ''.join(f'{a} {b}\n' for a, b in edges)
    return ('\n'.join(rows) + '\n').encode(), graph.encode()


def chain():
    # The root starts at the end. Each subsequent dependency precedes its caller.
    rows = ['0 :8191', '0-v1 79'] + [f'0-v{i} :{i-1}' for i in range(2, 8192)]
    return ('\n'.join(rows) + '\n').encode()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--before', type=Path, required=True)
    cli.add_argument('--after', type=Path, required=True)
    cli.add_argument('--rounds', type=int, default=5)
    cli.add_argument('--out', type=Path, required=True)
    args = cli.parse_args()
    if args.rounds < 1:
        cli.error('use a positive number of rounds')
    binaries = {'before': args.before.resolve(), 'after': args.after.resolve()}
    graph_mode, build_mode = ('64', '0') if os.name == 'nt' else ('65', '1')
    report = dict(host=platform.system()+' '+platform.machine(), rounds=args.rounds,
                  compiler_sha256={k: digest(p.read_bytes()) for k, p in binaries.items()},
                  timing='fresh process per sample, CLI stdin and stdout included, one warmup each')
    network, edges = dense()
    for label, mode, source, graph in (
            ('dense_graph', graph_mode, network, edges),
            ('full_call_table', graph_mode, b'0 '+b'Y:1 '*98303+b':1\n0- 45\n', b'2\n'+b'0 1\n'*98304),
            ('reverse_chain_build', build_mode, chain(), None),
            ('small_build', build_mode, b'0 :1\n0- 45\n', None)):
        samples = {name: [] for name in binaries}
        result = dict(mode=int(mode), source_bytes=len(source), source_sha256=digest(source))
        if graph is not None:
            result['source_calls'] = graph.count(b'\n') - 1
            result['graph_bytes'] = len(graph)
        for step in range(args.rounds+1):
            for name in (list(binaries) if step % 2 else list(reversed(binaries))):
                start = time.perf_counter_ns()
                p = subprocess.run([binaries[name], mode], input=source, capture_output=True, timeout=120)
                elapsed = (time.perf_counter_ns()-start) / 1e6
                if step:
                    samples[name].append(round(elapsed, 3))
                if p.returncode:
                    if name != 'before' or graph is None or not p.stdout.startswith(b'error E135'):
                        raise RuntimeError((label, name, p.returncode, p.stdout[:100]))
                    status = 'E135'
                else:
                    if not p.stdout or (graph is not None and p.stdout != graph):
                        raise RuntimeError((label, name, 'unexpected output'))
                    status = 'ok'
                observation = dict(status=status, stdout_sha256=digest(p.stdout))
                if result.setdefault(name, observation) != observation:
                    raise RuntimeError((label, name, 'inconsistent output'))
        for name, times in samples.items():
            result[name].update(milliseconds=times, median_ms=round(statistics.median(times), 3))
        if graph is None:
            result['same_binary'] = result['before']['stdout_sha256'] == result['after']['stdout_sha256']
            result['build_speedup'] = round(result['before']['median_ms']/result['after']['median_ms'], 3)
        report[label] = result
    with args.out.open('x', encoding='utf-8', newline='\n') as handle:
        json.dump(report, handle, indent=2)
        handle.write('\n')


if __name__ == '__main__':
    main()
