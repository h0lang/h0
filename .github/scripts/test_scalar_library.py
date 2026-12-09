"""Native behavior and actual CLI module-loading checks; writes only flat files."""
import hashlib
import itertools
import json
import os
from pathlib import Path
import random
import secrets
import subprocess

ROOT = Path(os.environ.get('H0_TEST_TOOLCHAIN_ROOT', Path(__file__).resolve().parents[2])).resolve(strict=True)
OUT = Path(os.environ.get('H0_TEST_OUTPUT_DIR', os.environ.get('RUNNER_TEMP', str(ROOT)))).resolve(strict=True)
assert OUT.is_dir()
WINDOWS = os.name == 'nt'
CLI = Path(os.environ.get('H0_TEST_CLI', ROOT / ('h0.cmd' if WINDOWS else 'h0'))).resolve(strict=True)
MASK = 2**64 - 1
PREFIX = 'h0-scalar-library-' + secrets.token_hex(8)

PRIMITIVES = [
    ('add_wrap', 2, lambda a, b: (a + b) & MASK),
    ('sub_wrap', 2, lambda a, b: (a - b) & MASK),
    ('mul_wrap', 2, lambda a, b: (a * b) & MASK),
    ('min_u64', 2, min), ('max_u64', 2, max),
    ('distance', 2, lambda a, b: abs(a - b)),
    ('add_sat', 2, lambda a, b: min(a + b, MASK)),
    ('sub_sat', 2, lambda a, b: max(a - b, 0)),
    ('div_zero', 2, lambda a, b: a // b if b else 0),
    ('mod_zero', 2, lambda a, b: a % b if b else 0),
    ('rotate_left', 2, lambda a, b: ((a << (b % 64)) | (a >> ((-b) % 64))) & MASK),
    ('rotate_right', 2, lambda a, b: ((a >> (b % 64)) | (a << ((-b) % 64))) & MASK),
    ('mask_low', 1, lambda a: MASK if a >= 64 else (1 << a) - 1),
    ('is_power_two', 1, lambda a: int(a != 0 and a.bit_count() == 1)),
    ('ones', 1, int.bit_count), ('parity', 1, lambda a: a.bit_count() % 2),
    ('clamp_u64', 3, lambda a, b, c: max(b, min(a, c))),
    ('midpoint', 2, lambda a, b: (a + b) // 2),
    ('clear_lowest', 1, lambda a: a & (a - 1)),
    ('ceil_div', 2, lambda a, b: (a + b - 1) // b if b else 0),
]
COMPOSITIONS = [
    ('cap_distance', 3, lambda a, b, c: min(abs(a - b), c),
     '3cap_distance d:distance\tab :min_u64\tdc'),
    ('average_up', 2, lambda a, b: (a + b + 1) // 2,
     '2average_up c:midpoint\tab +c&^ab1'),
    ('align_down', 2, lambda a, b: a - a % b if b else a,
     '2align_down ?!b.a -a:mod_zero\tab'),
    ('rotate_xor', 3, lambda a, b, c: (((a << (b % 64)) | (a >> ((-b) % 64))) & MASK) ^ c,
     '3rotate_xor d:rotate_left\tab ^dc'),
    ('mask_excluding', 2, lambda a, b: (MASK if a >= 64 else (1 << a) - 1) & (MASK ^ b),
     '2mask_excluding c:mask_low\ta &c~b'),
    ('clamp_unordered', 3, lambda a, b, c: max(min(b, c), min(a, max(b, c))),
     '3clamp_unordered d:min_u64\tbc e:max_u64\tbc :clamp_u64\tade'),
]


def cases(arity, rng, ordered=False):
    edges = [0, 1, 2, 3, 31, 32, 63, 64, 65, 2**32 - 1,
             2**32, 2**63 - 1, 2**63, MASK - 1, MASK]
    if arity == 1:
        values = [(value,) for value in edges]
    elif arity == 2:
        values = list(itertools.product([0, 1, 2, 63, 64, 2**63, MASK], repeat=2))
    else:
        # Both endpoint orders, exact endpoints, high values and zero caps.
        values = [(0, 0, 0), (MASK, 0, MASK), (0, MASK, 1), (MASK, 1, 0),
                  (0, 1, MASK), (MASK, MASK, MASK), (64, 1, 63), (64, 63, 1),
                  (MASK, MASK - 1, 0), (1, MASK, 2), (2**63, 0, MASK)]
    while len(values) < 128:
        values.append(tuple(rng.getrandbits(64) for _ in range(arity)))
    if ordered:
        values = [(a, min(b, c), max(b, c)) for a, b, c in values]
    return values


def cli(*args, executable=CLI):
    arguments = list(map(str, args))
    environment = os.environ.copy()
    if WINDOWS:
        environment['H0_SCALAR_CLI_IMPLEMENTATION'] = str(ROOT / 'bootstrap/h0-cli.ps1')
        # Expand private environment references once. Literal percent-delimited
        # text inside their values is not parsed as part of the command string.
        # The repository wrapper forwards %* without CALL (no second expansion).
        parts = [str(executable), *arguments]
        assert all('"' not in part and '\r' not in part and '\n' not in part for part in parts)
        names = ['H0_SCALAR_CLI_ARGUMENT_' + str(index) for index in range(len(parts))]
        environment.update(zip(names, parts))
        command = 'cmd.exe /d /v:off /s /c "' + ' '.join('"%' + name + '%"' for name in names) + '"'
    else:
        command = ['sh', str(executable), *arguments]
    result = subprocess.run(command, cwd=ROOT, env=environment,
                            capture_output=True, timeout=90)
    if result.returncode:
        raise AssertionError(result.stdout.decode(errors='replace') + result.stderr.decode(errors='replace'))
    return result


def build_run(tape, label, extra=(), wrapper=CLI):
    source = OUT / (PREFIX + '-' + label + '.h0')
    binary = OUT / (PREFIX + '-' + label + ('.exe' if WINDOWS else ''))
    with source.open('x', encoding='utf-8', newline='\n') as handle:
        handle.write(tape)
    cli('build', source, '-o', binary, *extra, executable=wrapper)
    result = subprocess.run([str(binary)], cwd=ROOT, capture_output=True, timeout=15)
    return source, result.returncode


def batch_fixture(name):
    # Relocate only the thin wrapper's implementation lookup. All new fixture
    # files stay in OUT, including when the toolchain itself is read-only.
    text = (ROOT / 'h0.cmd').read_text(encoding='utf-8')
    anchor = '"%~dp0bootstrap\\h0-cli.ps1"'
    assert text.count(anchor) == 1
    text = text.replace(anchor, '"%H0_SCALAR_CLI_IMPLEMENTATION%"', 1)
    path = OUT / (PREFIX + name)
    with path.open('x', encoding='utf-8', newline='\r\n') as handle:
        handle.write(text)
    return path


def main():
    rng = random.Random(20261209)
    assertions = []
    inventory = []
    for row in PRIMITIVES + COMPOSITIONS:
        name, arity, oracle = row[:3]
        values = cases(arity, rng, ordered=name == 'clamp_u64')
        for inputs in values:
            expected = oracle(*inputs)
            assert 0 <= expected <= MASK
            call = ':' + name + '\t' + '\t'.join(map(str, inputs))
            assertions.append('?D' + call + '\t' + str(expected) + '.1')
        inventory.append({'export': name, 'cases': len(values)})
    wrappers = '\n'.join(row[3] for row in COMPOSITIONS) + '\n'
    tape = '# std/scalar.h0\n0 ' + ' '.join(assertions) + ' 0\n' + wrappers
    source, result = build_run(tape, 'all')
    assert result == 0, 'Imported library behavior failed'
    for target in ['win', 'linux', 'rv64']:
        cli('check', source, '--target', target)
    # The same module specified through both routes must be appended only once.
    cli('check', source, '--with', 'std/scalar.h0')
    _, result = build_run('0 ?D:distance\t3\t8\t5.1 0\n', 'explicit',
                          ('--with', 'std/scalar.h0'))
    assert result == 0
    # This wrong answer is valid H0 and compiles, but must fail the oracle.
    _, result = build_run('# std/scalar.h0\n0 ?D:bad\t1\t1\t2.1 0\n2bad c:add_wrap\tab 0\n', 'wrong-control')
    assert result == 1, 'Compiled wrong-result control was not rejected'
    example = ROOT / 'examples/scalar-library.h0'
    example_binary = OUT / (PREFIX + '-example' + ('.exe' if WINDOWS else ''))
    cli('build', example, '-o', example_binary)
    assert subprocess.run([str(example_binary)], cwd=ROOT, timeout=15).returncode == 0
    wrapper = CLI
    if WINDOWS:
        wrapper = batch_fixture(' wrapper with spaces.cmd')
    space_source, result = build_run('# std/scalar.h0\n0 ?D:distance\t3\t8\t5.1 0\n',
                                     'source and output with spaces', wrapper=wrapper)
    assert result == 0
    cli('check', space_source, executable=wrapper)
    os.environ['H0_SCALAR_EXPANSION_SENTINEL'] = 'WRONG_EXPANDED_FILENAME'
    if WINDOWS:
        wrapper = batch_fixture(' wrapper %H0_SCALAR_EXPANSION_SENTINEL% ! &.cmd')
    literal_source, result = build_run('# std/scalar.h0\n0 ?D:distance\t3\t8\t5.1 0\n',
        'literal %H0_SCALAR_EXPANSION_SENTINEL% ! & ^ (path)', wrapper=wrapper)
    assert result == 0
    cli('check', literal_source, executable=wrapper)
    report = {'platform': 'windows-x64' if WINDOWS else 'linux-x64',
              'library_sha256': hashlib.sha256((ROOT / 'std/scalar.h0').read_bytes()).hexdigest(),
              'assertions': len(assertions), 'inventory': inventory,
              'actual_CLI_auto_module_loading': True, 'explicit_with_loading': True,
              'auto_and_explicit_deduplicated': True, 'source_check_targets': ['win', 'linux', 'rv64'],
              'compiled_wrong_result_rejected': True, 'new_directories_created': False,
              'repository_example_executed': True,
              'source_and_output_paths_with_spaces': True,
              'batch_wrapper_path_with_spaces': WINDOWS,
              'literal_percent_and_shell_metacharacter_paths': True,
              'batch_fixture_implementation_path_relocated': WINDOWS,
              'all_verifier_artifacts_in_selected_output_directory': True,
              'model_calls': 0, 'scope': 'Finite pure-u64 behavior assertions, not arbitrary-input proof or model accuracy.'}
    path = OUT / (PREFIX + '-verification.json')
    with path.open('x', encoding='utf-8') as handle:
        json.dump(report, handle, indent=2)
    print('H0_SCALAR_LIBRARY_VERIFIED ' + json.dumps(report))


if __name__ == '__main__':
    main()
