"""Compare two compiled agent-query programs on identical grouped requests."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import platform
import random
from statistics import median
import subprocess
import time


def encode(value, *, escaped=False):
    return json.dumps(value, ensure_ascii=escaped, separators=(',', ':')).encode()


def escape(token):
    return token.replace('~', '~0').replace('/', '~1')


def stream(shape, width, selected, records):
    """Choose keys by ordinal and collect expected values before serializing."""
    rng = random.Random(314159)
    requests, replies = bytearray(), bytearray()
    for row in range(records):
        keys = [rng.randrange(width) for _ in range(selected)]
        if shape == 'flat':
            doc = {f'tool_{i:05d}': row + i for i in range(width)}
            paths = [f'/tool_{i:05d}' for i in keys]
            values = [row + i for i in keys]
        elif shape == 'escaped':
            labels = [f'작업/{i}~🧰' for i in range(width)]
            doc = {key: i + row for i, key in enumerate(labels)}
            paths = ['/' + escape(labels[i]) for i in keys]
            values = [row + i for i in keys]
        elif shape == 'array':
            events = [{'id': i, 'status': ('ok', 'error', 'done')[(i + row) % 3]} for i in range(width)]
            doc = dict(events=events)
            paths = [f'/events/{i}/status' for i in keys]
            values = [events[i]['status'] for i in keys]
        elif shape == 'catalog':
            tools = {f'tool_{i:05d}': dict(enabled=i % 7 != 0, budget=(3*i + row) % 1000)
                     for i in range(width)}
            doc = dict(tools=tools)
            paths = [f'/tools/tool_{i:05d}/budget' for i in keys]
            values = [(3*i + row) % 1000 for i in keys]
        else:
            raise ValueError(shape)
        requests.extend(b'[' + encode(paths) + b',' + encode(doc, escaped=shape == 'escaped') + b']\n')
        replies.extend(encode([0, [[0, value] for value in values]]) + b'\n')
    return requests, replies


def measure(programs, rounds, shape, width, selected, records):
    data, expected = stream(shape, width, selected, records)
    samples = {key: [] for key in programs}
    for n in range(rounds + 1):
        order = list(programs)
        if n % 2 == 0:
            order.reverse()
        for key in order:
            start = time.perf_counter_ns()
            result = subprocess.run([programs[key]], input=data, capture_output=True, check=True, timeout=120)
            elapsed = (time.perf_counter_ns() - start) / 1e6
            if result.stdout != expected or result.stderr:
                raise ValueError(f'{key} returned unexpected output on {shape}')
            if n:
                samples[key].append(round(elapsed, 3))
    medians = {k: median(times) for k, times in samples.items()}
    return dict(shape=shape, width=width, paths=selected, records=records,
                input_bytes=len(data), output_bytes=len(expected),
                input_sha256=sha256(data).hexdigest(), output_sha256=sha256(expected).hexdigest(),
                samples_ms=samples, median_ms=medians,
                speedup=round(medians['before'] / medians['after'], 3))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--before', required=True, type=Path, help='Original agent-query executable')
    parser.add_argument('--after', required=True, type=Path, help='Updated agent-query executable')
    parser.add_argument('--rounds', type=int, default=5)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error('Use a positive round count')
    programs = dict(before=args.before.resolve(), after=args.after.resolve())
    cases = [('flat', 12000, 256, 12), ('catalog', 4096, 256, 24), ('escaped', 1024, 128, 32),
             ('array', 4096, 256, 64), ('catalog', 16, 32, 2048), ('catalog', 4096, 4, 64)]
    result = dict(host=platform.system(), machine=platform.machine(), rounds=args.rounds,
                  programs={k: sha256(p.read_bytes()).hexdigest() for k, p in programs.items()},
                  cases=[measure(programs, args.rounds, *case) for case in cases])
    with args.out.open('x', encoding='utf-8', newline='\n') as dest:
        json.dump(result, dest, indent=2)
        dest.write('\n')


if __name__ == '__main__':
    main()
