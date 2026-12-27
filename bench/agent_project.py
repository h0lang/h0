"""Run a real two-file compiler refactor through both H0 MCP interfaces."""
import argparse
import asyncio
from contextlib import asynccontextmanager
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import time
from types import SimpleNamespace

from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client
import tiktoken

from agent_roundtrip import Meter, apply, connect, digest
from h0_project import load_files, replay


# Fold the two ASCII case ranges and adjacent whitespace predicates in
# the RV64 identifier and word-store scanners. Use the same assignments
# on both sides. The old API takes complete checked sections.
EDITS = [
    dict(section='rfo_ident', old='OOAGc65Lc90AGc97Lc122Ec95', text='OL-|c32\t97\t25Ec95'),
    dict(section='rfo_ident', old='OOOAGe48Le57AGe65Le90AGe97Le122Ee95',
         text='OOL-e48\t9L-|e32\t97\t25Ee95'),
    dict(section='rws_space', old='OOOEa9Ea10Ea13Ea32', text='OOL-a9\t1Ea13Ea32'),
]
KEYS = list(dict.fromkeys(e['section'] for e in EDITS))
DEPTH = 5


@asynccontextmanager
async def project(root, compiler, before, target, encoders, *, jsonl=False, no_sdk=False):
    args = ['-B', str(root / 'mcp-compiler.py'), '--compiler', str(compiler),
            '--compiler-sha256', digest(compiler.read_bytes()), '--worker',
            '--toolchain-root', str(before), '--project-root', str(before),
            '--project', str(before / 'bootstrap/modules.txt'), '--project-target', target]
    keep = ('TEMP', 'TMP', 'TMPDIR', 'PYTHONPATH', 'PYTHONPYCACHEPREFIX', 'XDG_CACHE_HOME')
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update(PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1')
    if jsonl:
        # A separate transport, measured separately from both SDK sessions.
        with subprocess.Popen([sys.executable, '-S', *args, '--jsonl'], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, env=env, cwd=root) as child:
            class Lines:
                async def call_tool(self, name, arguments):
                    child.stdin.write(json.dumps(dict(name=name, arguments=arguments)).encode() + b'\n')
                    child.stdin.flush()
                    data = json.loads(child.stdout.readline())
                    return SimpleNamespace(is_error='error' in data, structured_content=data.get('result'), content=[])

            try:
                client = Lines()
                if (await client.call_tool('h0_status', {})).is_error:
                    raise RuntimeError('Project input failed')
                yield Meter(client, encoders), {'o200k_base': 0}
            finally:
                child.stdin.close()
            if child.wait(timeout=15):
                raise RuntimeError('Project process failed')
        return
    if no_sdk:
        args = ['-S', *args, '--no-sdk']
    params = StdioServerParameters(command=sys.executable, args=args, env=env, cwd=str(root))
    async with Client(stdio_client(params), mode='auto', cache=None, read_timeout_seconds=30) as client:
        meter = Meter(client, encoders)
        tools = (await client.list_tools()).tools
        schemas = [dict(name=t.name, description=t.description, inputSchema=t.input_schema) for t in tools]
        yield meter, meter.measure(schemas)


async def previous(meter, roots):
    distances = dict.fromkeys(roots, 0)
    queue = list(roots)
    for node in queue:
        if distances[node] >= DEPTH:
            continue
        row = await meter.invoke('h0_focus', selector=str(node))
        if row['omitted_neighbors'] or row['diagnostic']:
            raise RuntimeError('Incomplete neighborhood from the baseline')
        for item in row['neighbors']:
            if item[0] in '<=':
                other = int(item[1:].split()[0])
                if other not in distances:
                    queue.append(other)
                    distances[other] = distances[node] + 1
    focus = await meter.invoke('h0_focus_many', selectors=KEYS)
    replacements = focus['sections'].copy()
    for item in EDITS:
        name, old = item['section'], item['old']
        if replacements[name].count(old) != 1:
            raise ValueError('Expected one source match')
        replacements[name] = replacements[name].replace(old, item['text'])
    result = await meter.invoke('h0_propose_many', ref=focus['ref'], sections=replacements, reply='patch')
    return {k: v for k, v in distances.items() if v}, result


async def current(meter, *, selected=False):
    async def read(name, fields, **args):
        if selected:
            args['fields'] = fields
        reply = await meter.invoke(name, sections=KEYS, **args)
        if selected:
            if reply['fields'] != fields:
                raise ValueError('Unexpected column order')
            reply['rows'] = [dict(zip(fields, row, strict=True)) for row in reply['rows']]
        return reply

    impact = await read('h0_impact', ['id', 'hops'], depth=DEPTH, limit=128)
    if impact['next'] is not None:
        raise ValueError('More results than one page')
    focus = await read('h0_open', ['name', 'text'], ref=impact['ref'])
    for item in EDITS:
        if not any(r['name'] == item['section'] and r['text'].count(item['old']) == 1 for r in focus['rows']):
            raise ValueError('Expected one source match')
    result = await meter.invoke('h0_edit', ref=focus['ref'], edits=EDITS, export=True)
    return {r['id']: r['hops'] for r in impact['rows']}, result


def fixed_point(directory, images, candidate, before, target_mode):
    """Explicit opt-in for a trusted compiler refactor across code generator changes."""
    directory.mkdir(exist_ok=False)
    suffix = '.exe' if sys.platform == 'win32' else ''
    hashes = [[digest(data) for data in images]]
    for generation in (1, 2):
        outputs = []
        for side, image in zip(('before', 'after'), images, strict=True):
            tool = directory / f'{side}-{generation}{suffix}'
            with tool.open('xb') as stream:
                stream.write(image)
            if sys.platform != 'win32':
                tool.chmod(0o700)
            outputs.append(subprocess.check_output([tool, target_mode], input=candidate, cwd=before, timeout=120))
        if outputs[0] != outputs[1]:
            raise ValueError('Refactored compilers did not converge')
        if generation == 2 and outputs != images:
            raise ValueError('Refactored compilers did not reach a fixed point')
        hashes.append([digest(data) for data in outputs])
        images = outputs
    return hashes


async def run(before, after, rounds, self_host_output=None, include_no_sdk=False):
    encoders = [tiktoken.get_encoding('o200k_base')]
    target = 'linux' if sys.platform == 'linux' else 'windows'
    tool = 'h0-linux-x64' if target == 'linux' else 'h0-windows-x64.exe'
    old, new = before / 'build' / tool, after / 'build' / tool
    doc = before / 'build/stage1.h0'
    tape = doc.read_bytes()
    files = load_files(before, before / 'bootstrap/modules.txt')

    def invoke(mode, data):
        return subprocess.run([new, mode], input=data, cwd=before, capture_output=True, timeout=30)

    index = subprocess.check_output([old, '23'], input=tape, cwd=before)
    names = [row.split()[3] for row in index.decode().splitlines()]
    roots = [names.index(key) for key in KEYS]
    reference = None
    samples = dict(before=[], after=[], jsonl=[])
    if include_no_sdk:
        samples['no_sdk'] = []
        samples['fields'] = []
    for n in range(rounds):
        for side in list(samples)[::1 if n % 2 == 0 else -1]:
            start = time.perf_counter()
            session = (connect(before, old, doc, target, encoders, True, batch_edits=True) if side == 'before'
                       else project(after, new, before, target, encoders,
                                    jsonl=side == 'jsonl', no_sdk=side in ('no_sdk', 'fields')))
            async with session as (meter, schema):
                startup = round((time.perf_counter() - start) * 1000, 3)
                distances, result = await (previous(meter, roots) if side == 'before' else
                                           current(meter, selected=side == 'fields'))
                if not result['accepted']:
                    raise RuntimeError('Compiler refused a refactor')
                active = round(sum(c['ms'] for c in meter.calls), 3)
                definition = schema['o200k_base']
                rpc = meter.totals(meter.calls)['o200k_base']
                samples[side].append(dict(startup_ms=startup, calls_ms=active, cold_ms=round(startup + active, 3),
                                          calls=len(meter.calls), schema_tokens=definition, rpc_tokens=rpc,
                                          with_schema_tokens=definition + rpc))
            # Validate both receipts outside the timer. Reassemble the original
            # files and recheck the project packet with the configured binary.
            candidate = (apply(tape, result) if side == 'before' else
                         replay(invoke, files, digest(new.read_bytes()), [target], result['packet']).tape)
            if reference is None:
                reference = distances, candidate
            if reference != (distances, candidate):
                raise ValueError('Different impact distances or patched compiler bytes')
    target_mode = '1' if target == 'linux' else '0'
    emitted = [subprocess.check_output([exe, target_mode], input=candidate, cwd=before)
               for exe in (old, new)]
    generations = None
    if self_host_output is not None:
        generations = fixed_point(self_host_output.resolve(), emitted, candidate, before, target_mode)
    elif emitted[0] != emitted[1]:
        raise ValueError('Refactored compilers differ')
    binary_hash = digest(emitted[0]) if generations is None else generations[-1][0]
    medians = {k: {name: statistics.median(row[name] for row in data) for name in data[0]}
               for k, data in samples.items()}
    ratio = {name: round(medians['before'][name] / medians['after'][name], 2)
             for name in ('calls_ms', 'cold_ms', 'rpc_tokens', 'with_schema_tokens', 'calls')}
    modules = {path: digest((after / path).read_bytes()) for path in ('mcp-compiler.py', 'h0_project.py')}
    extra = {}
    if include_no_sdk:
        modules['h0_project_stdio.py'] = digest((after / 'h0_project_stdio.py').read_bytes())
        for side in ('no_sdk', 'fields'):
            extra['before_over_' + side] = {name: round(medians['before'][name] / medians[side][name], 2)
                                            for name in ratio}
    print(json.dumps(dict(host=platform.system(), machine=platform.machine(), python=platform.python_version(),
                          packages={p: version(p) for p in ('mcp', 'tiktoken')},
                          project_modules_sha256=modules,
                          compiler_sha256=[digest(v.read_bytes()) for v in (old, new)], source_sha256=digest(tape),
                          candidate_sha256=digest(candidate), binary_sha256=binary_hash,
                          generation_sha256=generations, files=len(files),
                          sections=len(names), selectors=KEYS, depth=DEPTH, callers=len(distances),
                          samples=samples, medians=medians, before_over_after=ratio, **extra), indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--before', type=Path, required=True)
    parser.add_argument('--after', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--rounds', type=int, default=3)
    parser.add_argument('--include-no-sdk', action='store_true',
                        help='Also run the SDK client against standard-library MCP with full and selected fields')
    parser.add_argument('--self-host-output', type=Path, metavar='NEW',
                        help='Run the trusted edited compilers to verify convergence across backend changes')
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error('positive --rounds required')
    asyncio.run(run(args.before.resolve(), args.after.resolve(), args.rounds,
                    args.self_host_output, args.include_no_sdk))
