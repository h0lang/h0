"""Time fresh Windows H0 command processes and check all resulting bytes."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import shutil
from statistics import median
import subprocess
import time


STEPS = {
    'self-host': ['self-host'],
    'check': ['check', 'examples/agent-events.h0'],
    'schema': ['tools', 'examples/tools/batch.h0', '--schema'],
    'server': ['tools', 'examples/tools/batch.h0', '-o', 'server.exe'],
}


def measure(tree, folder):
    folder.mkdir()
    shutil.copyfile(tree / 'h0.cmd', folder / 'h0.cmd')
    for name in ('bootstrap', 'examples', 'std'):
        shutil.copytree(tree / name, folder / name)
    temp = folder / 'temp'
    temp.mkdir()
    # The old launcher can fail if Windows PowerShell inherits PowerShell 7's
    # module path. Give both implementations the same clean environment.
    env = {k: v for k, v in os.environ.items() if k.upper() != 'PSMODULEPATH'}
    env.update(TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp))
    elapsed, outputs = {}, {}
    for name, args in STEPS.items():
        start = time.perf_counter_ns()
        proc = subprocess.run(['cmd.exe', '/d', '/c', 'h0.cmd', *args], cwd=folder,
                              capture_output=True, env=env, timeout=180, check=True)
        elapsed[name] = round((time.perf_counter_ns() - start) / 1e6, 3)
        if proc.stderr:
            raise ValueError(f'Unexpected stderr from {name}')
        outputs[name] = proc.stdout
    if outputs['check'].strip() != b'ok' or not json.loads(outputs['schema']):
        raise ValueError('Missing check or schema result')
    for name in ('build/stage1.h0', 'build/h0-windows-x64.exe', 'build/h0-linux-x64', 'server.exe'):
        outputs[name] = (folder / name).read_bytes()
        if not outputs[name]:
            raise ValueError(f'Empty file {name}')
    return elapsed, {k: sha256(v).hexdigest() for k, v in outputs.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--before', type=Path, required=True)
    parser.add_argument('--after', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--work', type=Path, required=True)
    parser.add_argument('--rounds', type=int, default=5)
    args = parser.parse_args()
    if os.name != 'nt' or args.rounds <= 0:
        parser.error('Use Windows and a positive round count')
    roots = {'before': args.before.resolve(), 'after': args.after.resolve()}
    work = args.work.resolve()
    work.mkdir()
    sources = {}
    for key, root in roots.items():
        paths = [root / 'h0.cmd', *sorted((root / 'bootstrap').glob('*.ps1'))]
        sources[key] = {p.name: sha256(p.read_bytes()).hexdigest() for p in paths}
    samples = {name: {key: [] for key in roots} for name in STEPS}
    reference = None
    for n in range(args.rounds + 1):
        for key in (list(roots) if n % 2 else list(reversed(roots))):
            elapsed, outputs = measure(roots[key], work / f'{n}-{key}')
            if reference is None:
                reference = outputs
            if reference != outputs:
                raise ValueError(f'Output changed for {key} at round {n}')
            if n:
                for name, value in elapsed.items():
                    samples[name][key].append(value)
            print(n, key, elapsed, flush=True)
    result = dict(host=platform.system(), version=platform.version(), machine=platform.machine(),
                  rounds=args.rounds, warmups=1, input_sha256=sources, output_sha256=reference, commands={})
    for name, values in samples.items():
        medians = {key: median(row) for key, row in values.items()}
        result['commands'][name] = dict(arguments=STEPS[name], samples_ms=values, median_ms=medians,
                                        speedup=round(medians['before'] / medians['after'], 3))
    with (work / 'results.json').open('x', encoding='utf-8', newline='\n') as file:
        json.dump(result, file, indent=2)
        file.write('\n')


if __name__ == '__main__':
    main()
