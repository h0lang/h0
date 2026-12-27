"""Measure a real stdio echo round trip with identical client messages.

Run with the Python MCP SDK in requirements-mcp-compiler.txt. This comparison
includes process creation and imports only in the first-reply measurement.
It does not measure model inference or the cost of a general MCP client.
"""
import argparse
import asyncio
import hashlib
import importlib.metadata
import json
import platform
import statistics
import sys
import time
from pathlib import Path


def serve():
    from mcp.server import MCPServer

    server = MCPServer('h0-stdio', version='1.0.0', log_level='WARNING')

    @server.tool(structured_output=False)
    def echo(text: str) -> str:
        """Return the given text."""
        return text

    server.run(transport='stdio')


def frame(method, params, request_id=None):
    message = dict(jsonrpc='2.0', method=method, params=params)
    if request_id is not None:
        message['id'] = request_id
    return json.dumps(message, ensure_ascii=False, separators=(',', ':')).encode() + b'\n'


def inputs(count):
    yield frame('initialize', dict(protocolVersion='2025-11-25', capabilities={},
                                   clientInfo=dict(name='h0-bench', version='1')), 0)
    yield frame('notifications/initialized', {})
    yield frame('tools/list', {}, 1)
    for index in range(count + 1):
        text = f'row {index} "one" \\ \n 한글 🙂 ' + 'x' * (index % 8 * 32)
        yield frame('tools/call', dict(name='echo', arguments=dict(text=text)), index + 2)


async def session(command, tape, expected):
    start = time.perf_counter_ns()
    child = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)

    async def request(data, key):
        child.stdin.write(data)
        await child.stdin.drain()
        response = json.loads(await child.stdout.readline())
        if response.get('jsonrpc') != '2.0' or response.get('id') != key:
            raise ValueError('Mismatched JSON-RPC envelope')
        return response['result']

    async def answer(i):
        result = await request(tape[i + 3], i + 2)
        content = result['content']
        if (result.get('isError') or len(content) != 1 or content[0]['type'] != 'text'
                or content[0]['text'] != expected[i]):
            raise ValueError(f'Mismatched text at {i}')

    try:
        async with asyncio.timeout(180):
            info = await request(tape[0], 0)
            if info['protocolVersion'] != '2025-11-25' or 'tools' not in info['capabilities']:
                raise ValueError('Expected MCP 2025-11-25 with tools')
            child.stdin.write(tape[1])
            tools = (await request(tape[2], 1))['tools']
            if [t['name'] for t in tools] != ['echo']:
                raise ValueError('Expected one echo tool')
            await answer(0)
            first = time.perf_counter_ns()
            for i in range(1, len(expected)):
                await answer(i)
            end = time.perf_counter_ns()
    finally:
        child.stdin.close()
        async with asyncio.timeout(15):
            if await child.stdout.read() or await child.wait():
                raise RuntimeError('Unexpected server output or exit')
    return {'first_ms': round((first - start) / 1e6, 3),
            'warm_ms': round((end - first) / 1e6, 3)}


async def run(args):
    binary = args.native.resolve(strict=True)
    tape = list(inputs(args.calls))
    expected = [json.loads(x)['params']['arguments']['text'] for x in tape[3:]]
    commands = {'sdk': [sys.executable, '-B', str(Path(__file__).resolve()), '--serve'],
                'native': [str(binary)]}
    runs = {name: [] for name in commands}
    for i in range(args.rounds):
        for name in list(commands)[::1 if i % 2 == 0 else -1]:
            runs[name].append(await session(commands[name], tape, expected))
    median = {name: {key: statistics.median(r[key] for r in series)
                     for key in ('first_ms', 'warm_ms')} for name, series in runs.items()}
    return dict(os=platform.system(), machine=platform.machine(), python=platform.python_version(),
                mcp=importlib.metadata.version('mcp'), rounds=args.rounds,
                warm_calls=args.calls, input_bytes=sum(map(len, tape)),
                input_sha256=hashlib.sha256(b''.join(tape)).hexdigest(),
                binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                runs=runs, median=median, sdk_over_native={
                    key: round(value / median['native'][key], 2)
                    for key, value in median['sdk'].items()})


if __name__ == '__main__':
    if sys.argv[1:] == ['--serve']:
        serve()
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument('native', type=Path, help='Built examples/agent-echo.h0 for this host')
        parser.add_argument('--rounds', type=int, default=5)
        parser.add_argument('--calls', type=int, default=512)
        args = parser.parse_args()
        if args.rounds < 1 or args.calls < 1:
            parser.error('rounds and calls must be positive')
        print(json.dumps(asyncio.run(run(args)), indent=2))
