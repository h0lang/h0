"""Replay local model completions against real MCP servers built from this checkout.

Run on x64 Windows or Linux with a rebuilt H0 compiler. A fresh directory
holds all generated libraries, native binaries, requests and replies.
Review the trusted checkout and recorded expressions before executing.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import random
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
HOST = 'h0-windows-x64.exe' if os.name == 'nt' else 'h0-linux-x64'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def run(command, data=b''):
    result = subprocess.run(command, input=data, cwd=ROOT, capture_output=True, timeout=60)
    if result.returncode:
        raise RuntimeError((result.returncode, result.stdout[:256], result.stderr[:256]))
    return result.stdout


def workload(name):
    rng = random.Random(19)
    top = (1 << 64) - 1

    def number():
        index = rng.randrange(8)
        return [0, 1, top, 65535, 7, 1024, rng.randrange(999), rng.randrange(1 << 64)][index]

    def label():
        return rng.choice(['', '한글', 'a', 'a\0b', '\t"', '😎', 'HEADER', 'a'*4096, '\n', chr(127)])

    for _ in range(256):
        a, b, c = number(), number(), number()
        s, t = label(), label()
        w = s.encode()
        start = rng.randrange(len(w)+2)
        if name == 'slots':
            yield dict(quota=a, used=b, cost=c), max(0, a-b)//c if c else 0
        elif name == 'batches':
            yield dict(tasks=a, workers=b), (a+b-1)//b if b else 0
        elif name == 'tag_size':
            yield dict(label=s, padding=a), (len(w)+a) & top
        elif name == 'field':
            value = int.from_bytes(w[start:start+2], 'little') if start+2 <= len(w) else c
            yield dict(data=s, offset=start, missing=c), value
        elif name == 'leftover':
            yield dict(total=a, spent=b, protected=c), max(0, a-b-c)
        elif name == 'pair_bytes':
            yield dict(prefix=s, suffix=t), len((s+t).encode())
        elif name == 'gap':
            yield dict(first=a, second=b), abs(a-b)
        elif name == 'quota_add':
            yield dict(balance=a, credit=b), min(top, a+b)
        elif name == 'page_count':
            yield dict(length=a, page_size=b), (a+b-1)//b if b else 0
        elif name == 'spare':
            yield dict(available=a, queued=b, maximum=c), min(max(0, a-b), c)
        elif name == 'read_id':
            value = int.from_bytes(w[start:start+4], 'big') if start+4 <= len(w) else c
            yield dict(payload=s, index=start, default_id=c), value
        elif name == 'octet':
            yield dict(message=s, position=start, default_value=c), w[start] if start < len(w) else c
        elif name == 'envelope':
            v = label()
            yield dict(head=s, body=t, tail=v), len((s+t+v).encode())
        elif name == 'same_size':
            yield dict(left=s, right=t), int(len(w) == len(t.encode()))
        else:
            raise ValueError(name)


def session(directory, library, *, batch=False):
    directory.mkdir()
    compiler = ROOT / 'build' / HOST
    source = run([compiler, '74'], library)
    (directory / 'input.h0').write_bytes(library)
    (directory / 'server.h0').write_bytes(source)
    catalog = json.loads(run([compiler, '75'], library))
    binary = directory / ('server.exe' if os.name == 'nt' else 'server')
    binary.write_bytes(run([compiler, '0' if os.name == 'nt' else '1'], source))
    if os.name != 'nt':
        binary.chmod(0o700)
    settings = dict(protocolVersion='2025-11-25', clientInfo=dict(name='h0', version='1'), capabilities={})
    requests = [dict(jsonrpc='2.0', method='initialize', params=settings, id=1),
                dict(jsonrpc='2.0', method='notifications/initialized'),
                dict(jsonrpc='2.0', method='tools/list', params={}, id=2)]
    expected = []
    for tool in catalog['tools']:
        rows = list(workload(tool['name']))
        if batch:
            rows = [(dict(items=[args for args, _ in rows]), [answer for _, answer in rows])]
        for arguments, answer in rows:
            params = dict(name=tool['name'], arguments=arguments)
            requests.append(dict(jsonrpc='2.0', method='tools/call', params=params, id=3+len(expected)))
            expected.append(answer)
    wire = b''.join((json.dumps(x, ensure_ascii=False, separators=(',', ':')) + '\n').encode() for x in requests)
    replies = run([binary], wire)
    (directory / 'requests.jsonl').write_bytes(wire)
    (directory / 'replies.jsonl').write_bytes(replies)
    rows = [json.loads(row) for row in replies.split(b'\n') if row]
    if len(rows) != len(expected)+2 or rows[1]['result'] != catalog:
        raise RuntimeError('Live catalog or message count changed')
    matched = 0
    for i, row in enumerate(rows[2:]):
        result = row['result']
        structured = result['structuredContent']
        if row['id'] != i+3 or json.loads(result['content'][0]['text']) != structured:
            raise RuntimeError('Mismatched request ID or content')
        matched += structured == dict(value=expected[i])
    return matched, len(expected), digest(wire), digest(replies)


def bind(directory, trial, data):
    directory.mkdir()
    expression = directory / 'expression'
    expression.write_bytes(trial['body'].encode())
    command = [sys.executable, '-B', ROOT / 'scalar-expression-grammar.py', *trial['flags']]
    # The original model prompts used the Windows CLI's CRLF line endings
    # inside the brief and LF in the enclosing template.
    def windows(data):
        return data.replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')

    grammar = windows(run(command))
    brief = windows(run(command + ['--brief'])).decode().strip()
    prompt = data['template'].format(system=data['system'], brief=brief, task=trial['task']).encode()
    if digest(grammar) != trial['grammar_windows_sha256'] or digest(prompt) != trial['prompt_sha256']:
        raise RuntimeError('Changed grammar or prompt')
    (directory / 'grammar.gbnf').write_bytes(grammar)
    (directory / 'prompt.txt').write_bytes(prompt)
    return run(command + ['--bind', expression])


def replay(out, *, batch=False):
    data = json.loads((ROOT / 'bench/results/named-tools.json').read_bytes())
    out.mkdir()
    for name, trials in data['runs'].items():
        group = out / name
        group.mkdir()
        total = matched = complete = 0
        for i, trial in enumerate(trials):
            dest = group / str(i)
            library = bind(dest, trial, data)
            n, count, _, response = session(dest / 'native', library)
            if n != trial['matched'] or response != trial['response_sha256'] or count != data['cases_per_tool']:
                raise RuntimeError('Replay changed for ' + trial['function'])
            total += count
            matched += n
            complete += n == count
        print(name, f'{complete}/{len(trials)} tools, {matched}/{total} calls', flush=True)
    library = (ROOT / 'examples/tools/generated.h0').read_bytes()
    n, count, request, response = session(out / 'combined', library)
    if (n != count or request != data['combined']['input_sha256']
            or response != data['combined']['output_sha256']):
        raise RuntimeError('Combined tool replay changed')
    print('combined', f'{n}/{count} calls, SHA-256 {response}')
    if batch:
        # Keep the same bodies and input order. Each mapped tool now
        # receives all 256 inputs in one array and returns one array.
        mapped = library.replace(b'#tool ', b'#tool[] ')
        n, calls, request, response = session(out / 'batch', mapped, batch=True)
        if n != calls or calls * data['cases_per_tool'] != count:
            raise RuntimeError('Mapped tool replay changed')
        print('batch', f'{count} answers in {calls} calls, SHA-256 {response}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True, help='New directory for replay artifacts')
    parser.add_argument('--batch', action='store_true', help='Also map each combined tool over its recorded inputs')
    args = parser.parse_args()
    replay(args.out.resolve(), batch=args.batch)
