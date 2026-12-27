"""Reserve one retry per ten queued jobs in the bundled H0 example.

Start the project MCP server, edit two files, save the packet and build
both revisions. Only --run executes the queue programs. Use trusted input.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]
WIN = sys.platform == 'win32'
COMPILER = ROOT / 'build' / ('h0-windows-x64.exe' if WIN else 'h0-linux-x64')
PYTHON = [sys.executable, '-S', '-B']
PROJECT = ['--project', ROOT / 'examples/agent-plan/project.txt', '--project-root', ROOT,
           '--project-target', 'windows', '--project-target', 'linux']


def edit(child):
    def send(method, params, ident=None):
        request = dict(jsonrpc='2.0', method=method, params=params)
        if ident is not None:
            request['id'] = ident
        child.stdin.write(json.dumps(request).encode() + b'\n')
        child.stdin.flush()
        if ident is None:
            return
        line = child.stdout.readline()
        if not line:
            raise SystemExit('Project session closed')
        reply = json.loads(line)
        if reply.get('id') != ident or 'error' in reply:
            raise SystemExit(reply.get('error', 'Unexpected reply ID'))
        return reply['result']

    def call(ident, name, **args):
        result = send('tools/call', dict(name=name, arguments=args), ident)
        if result.get('isError'):
            raise SystemExit(result['content'][0]['text'])
        return result['structuredContent']

    info = send('initialize', dict(protocolVersion='2025-11-25', capabilities={},
                                   clientInfo=dict(name='queue-example', version='1')), 1)
    if info['protocolVersion'] != '2025-11-25' or 'tools' not in info['capabilities']:
        raise SystemExit('Expected MCP 2025-11-25 with tools')
    send('notifications/initialized', {})
    impact = call(2, 'h0_impact', sections=['capacity'], depth=3, fields=['name', 'hops'])
    callers = [name for name, hops in impact['rows'] if hops == 1]
    if callers != ['admit'] or impact['next'] is not None:
        raise SystemExit('Expected the original queue example')
    opened = call(3, 'h0_open', ref=impact['ref'], sections=['capacity', *callers], fields=['name', 'text'])
    original = dict(opened['rows'])
    changes = [
        dict(section='capacity', old='3capacity {div_zero(sub_sat(a,b),c)}',
             text='4capacity {sub_sat(div_zero(sub_sat(a,b),c),d)}'),
        dict(section='admit', old='capacity(a,b,c)', text='capacity(a,b,c,reserve(d))'),
    ]
    for change in changes:
        if original[change['section']].count(change['old']) != 1:
            raise SystemExit('Expected the original queue implementation')
    result = call(4, 'h0_edit', ref=opened['ref'], edits=changes, append=['1reserve {ceil_div(a,10)}'], export=True)
    if not result['accepted']:
        raise SystemExit(result['diagnostic'])
    return impact['rows'], result['packet']


def demo(out, run):
    stamp = hashlib.sha256(COMPILER.read_bytes()).hexdigest()
    pin = ['--compiler', COMPILER, '--compiler-sha256', stamp, '--toolchain-root', ROOT]
    server = [*PYTHON, ROOT / 'mcp-compiler.py', *pin, *PROJECT, '--worker', '--no-sdk']
    with subprocess.Popen(server, cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            callers, packet = edit(child)
        finally:
            child.stdin.close()
        if child.wait(timeout=15):
            raise SystemExit('Project server exited unsuccessfully')

    out.mkdir(exist_ok=False)
    change = out / 'change.json'
    with change.open('xb') as stream:
        stream.write(json.dumps(packet, indent=2).encode() + b'\n')
    host = [*PYTHON, ROOT / 'h0_project.py', *pin]
    summary = dict(callers=callers, packet=str(change))
    for name, extra in [('original', []), ('revised', ['--packet', change])]:
        folder = out / name
        args = [*host, '--build', *PROJECT, *extra, '--out', folder]
        receipt = json.loads(subprocess.check_output(args, cwd=ROOT))
        check = [*host, '--verify', folder, '--receipt-sha256', receipt['receipt_sha256']]
        verified = json.loads(subprocess.check_output(check, cwd=ROOT))
        if not verified['verified']:
            raise SystemExit('Unverified build')
        summary[name] = dict(directory=str(folder), receipt=verified['receipt_sha256'])
    if run:
        for name in ('original', 'revised'):
            binary = out / name / ('program.exe' if WIN else 'program')
            output = subprocess.check_output([binary, '1000', '200', '100', '12'], cwd=out, timeout=10)
            summary[name]['output'] = output.decode().strip()
    print(json.dumps(summary, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path, help='New folder with an existing parent')
    parser.add_argument('--run', action='store_true', help='Also execute both trusted queue programs')
    options = parser.parse_args()
    if options.out.exists() or not options.out.parent.is_dir():
        parser.error('Choose a new directory under an existing folder')
    demo(options.out.absolute(), options.run)
