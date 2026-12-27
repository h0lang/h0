"""End-to-end JSONL comparison for examples/agent-query.h0, standard library only."""
import argparse
import hashlib
import json
from pathlib import Path
import platform
import statistics
import subprocess
import time


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def streams(records, context):
    # Separate paths and grouped paths request the same 32 fields. Construct
    # the two expected response streams directly from the original values.
    fields = ('id', 'name', 'duration_ms', 'error')
    paths = [f'/calls/{i}/{key}' for i in range(8) for key in fields]
    prefix = [b'[' + encode(path) + b',' for path in paths]
    grouped = b'[' + encode(paths) + b','
    single, batch, separate_results, group_results = (bytearray() for _ in range(4))
    for record in range(records):
        calls = [{'id': record*8 + i, 'name': ('search', 'read', 'edit', 'build')[i % 4],
                  'duration_ms': (record + i) % 256, 'error': None if (i + record) % 11 else 'busy'}
                 for i in range(8)]
        doc = encode(dict(record=record, calls=calls, context=context)) + b']\n'
        values = [[0, call[key]] for call in calls for key in fields]
        for item, field in zip(prefix, values):
            single.extend(item)
            single.extend(doc)
            separate_results.extend(encode(field) + b'\n')
        batch.extend(grouped)
        batch.extend(doc)
        group_results.extend(encode([0, values]) + b'\n')
    return {'separate': (single, separate_results), 'grouped': (batch, group_results)}


def compare(exe, streams, rounds):
    milliseconds = {name: [] for name in streams}
    for i in range(rounds+1):
        for name in list(streams) if i % 2 else list(reversed(streams)):
            data, expected = streams[name]
            start = time.perf_counter_ns()
            p = subprocess.run([exe], input=data, capture_output=True, timeout=120, check=True)
            elapsed = (time.perf_counter_ns()-start)/1e6
            if p.stdout != expected:
                raise RuntimeError((name, 'unexpected output', digest(p.stdout)))
            if i:
                milliseconds[name].append(round(elapsed, 3))
    result = {}
    for name, (data, output) in streams.items():
        result[name] = dict(input_bytes=len(data), output_bytes=len(output),
                            input_sha256=digest(data), output_sha256=digest(output),
                            milliseconds=milliseconds[name],
                            median_ms=statistics.median(milliseconds[name]))
    for metric, key in [('input_ratio', 'input_bytes'), ('speedup', 'median_ms')]:
        result[metric] = round(result['separate'][key] / result['grouped'][key], 3)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--query', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--rounds', type=int, default=5)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error('choose a positive number of rounds')
    exe = args.query.resolve(strict=True)
    result = dict(host=platform.system()+' '+platform.machine(), query_sha256=digest(exe.read_bytes()),
                  documents=256, fields_per_doc=32, rounds=args.rounds,
                  method='One process per stream including pipe I/O. One warmup, alternate order.')
    for label, text in [('short', ''), ('context', '작업 기록. Tool output line 42.\n' * 256)]:
        result[label] = compare(exe, streams(result['documents'], text), args.rounds)
    with args.out.open('x', encoding='utf-8', newline='\n') as out:
        json.dump(result, out, indent=2)
        out.write('\n')


if __name__ == '__main__':
    main()
