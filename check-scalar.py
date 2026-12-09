"""Check deterministic, pure u64 H0 exports against explicit JSON fixtures.

Requires Python 3.10+ and a native seed compiler for the current Windows/Linux
x64 host. No packages or network access. Generated files stay in an existing
output directory; this program never creates directories or removes artifacts.
Candidate code executes locally. Fixtures are assertions supplied by the caller,
not a proof of correctness. Readback reruns the first failing call eight times;
functions with effects or nondeterministic results are outside this tool's scope.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys

MAX = 2**64 - 1


def decimal(value):
    if not isinstance(value, str) or not re.fullmatch(r'0|[1-9][0-9]{0,19}', value):
        raise ValueError('Fixture values must be canonical unsigned decimal strings')
    if int(value) > MAX:
        raise ValueError('Fixture value exceeds u64 maximum')
    return value


def load_fixtures(path):
    data = json.loads(path.read_text(encoding='utf-8'))
    name, arity, cases = data['export'], data['arity'], data['cases']
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', name):
        raise ValueError('Invalid export name')
    if type(arity) is not int or not 1 <= arity <= 26:
        raise ValueError('Arity must be an integer from 1 to 26')
    if not isinstance(cases, list) or not 1 <= len(cases) <= 4096:
        raise ValueError('Supply between 1 and 4096 cases')
    for case in cases:
        if not isinstance(case['arguments'], list) or len(case['arguments']) != arity:
            raise ValueError('Fixture argument count does not match arity')
        for value in case['arguments']:
            decimal(value)
        decimal(case['expected'])
    return name, cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compiler', type=Path, required=True, help='Native host seed executable')
    parser.add_argument('--source', type=Path, required=True, help='Exports and optional helpers, without an entrypoint')
    parser.add_argument('--fixtures', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True, help='Existing directory for retained artifacts')
    args = parser.parse_args()
    report = {'schema_version': 1, 'scope': 'Caller-supplied fixtures for deterministic pure u64 exports',
              'new_directories_created': False}
    try:
        compiler = args.compiler.resolve(strict=True)
        out = args.output.resolve(strict=True)
        if not out.is_dir():
            raise ValueError('--output must be an existing directory')
        name, cases = load_fixtures(args.fixtures)
        source = args.source.read_bytes()
        source.decode('utf-8')
        mode = 0 if os.name == 'nt' else 1
        suffix = '.exe' if os.name == 'nt' else ''
        prefix = 'h0-scalar-' + secrets.token_hex(8)
        report.update(export=name, fixture_count=len(cases), platform='windows-x64' if mode == 0 else 'linux-x64',
                      compiler_sha256=hashlib.sha256(compiler.read_bytes()).hexdigest(),
                      source_sha256=hashlib.sha256(source).hexdigest(), artifacts=[])

        def native(body, label):
            tape = ('0 ' + body + '\n').encode() + source
            src = out / (prefix + '-' + label + '.h0')
            with src.open('xb') as handle:
                handle.write(tape)
            report['artifacts'].append(str(src))
            check = subprocess.run([str(compiler), str(5+mode)], input=tape, capture_output=True, timeout=30)
            if check.returncode:
                report.update(status='source_error', diagnostic=(check.stdout+check.stderr).decode('utf-8',errors='replace'))
                raise RuntimeError('Native source check failed')
            build = subprocess.run([str(compiler), str(mode)], input=tape, capture_output=True, timeout=30)
            if build.returncode:
                report.update(status='build_error', diagnostic=(build.stdout+build.stderr).decode('utf-8',errors='replace'))
                raise RuntimeError('Native build failed')
            binary = out / (prefix + '-' + label + suffix)
            with binary.open('xb') as handle:
                handle.write(build.stdout)
            if mode:
                binary.chmod(0o700)
            report['artifacts'].append(str(binary))
            run = subprocess.run([str(binary)], capture_output=True, timeout=10)
            return run.returncode

        def call(case):
            return ':' + name + '\t' + '\t'.join(case['arguments'])

        for start in range(0, len(cases), 128):
            batch = cases[start:start+128]
            body = ' '.join('?D' + call(c) + '\t' + c['expected'] + '.' + str(i+1) for i,c in enumerate(batch)) + ' 0'
            code = native(body, 'batch-' + str(start))
            if code == 0:
                continue
            if not 1 <= code <= len(batch):
                report.update(status='execution_error', native_exit=code)
                raise RuntimeError('Candidate terminated outside the fixture-result protocol')
            index = start + code - 1
            case = cases[index]
            actual = 0
            for byte in range(8):
                chunk = native('&T' + call(case) + '\t' + str(8*byte) + '\t255', 'readback-' + str(byte))
                if not 0 <= chunk <= 255:
                    report.update(status='execution_error', native_exit=chunk)
                    raise RuntimeError('Candidate terminated during value readback')
                actual |= chunk << (8*byte)
            if str(actual) == case['expected']:
                report.update(status='inconsistent_readback', fixture_index_zero_based=index)
                raise RuntimeError('Failure did not reproduce during readback; check purity and determinism')
            report.update(status='mismatch', first_mismatch={'index_zero_based':index, 'arguments':case['arguments'],
                          'expected':case['expected'], 'actual':str(actual)},
                          readback_note='Actual value assembled from eight repeated native calls; requires deterministic purity')
            print(json.dumps(report, indent=2))
            return 1
        report.update(status='pass', cases_passed=len(cases))
        print(json.dumps(report, indent=2))
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.TimeoutExpired) as error:
        report.setdefault('status', 'input_or_execution_error')
        report['error'] = str(error)
        print(json.dumps(report, indent=2))
        return 2


if __name__ == '__main__':
    sys.exit(main())
