"""Synchronous 2025-11-25 MCP stdio for the seven H0 project operations.

The only schemas accepted here come from the local functions returned by
project_handlers. Keep the SDK transport for other protocols or features.
"""
import inspect
import json
import sys
from types import UnionType
from typing import Annotated, Literal, NamedTuple, Union, get_args, get_origin

from h0_project import Edit, unique_fields


VERSION = '2025-11-25'
LINE = 1024 * 1024
PRIMITIVES = {str: 'string', int: 'integer', bool: 'boolean'}


class Bounds(NamedTuple):
    min_length: int = 0
    max_length: int | None = None


def shape(annotation):
    """Translate just the types used by the project handlers. Fail closed on additions."""
    if annotation in PRIMITIVES:
        return dict(type=PRIMITIVES[annotation])
    if annotation is Edit:
        return signature(Edit)
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is Annotated:
        base, bounds = args
        schema = shape(base)
        if not isinstance(bounds, Bounds) or schema['type'] not in ('array', 'string'):
            raise TypeError('Unexpected project input constraints')
        unit = 'Items' if schema['type'] == 'array' else 'Length'
        if bounds.min_length:
            schema['min' + unit] = bounds.min_length
        if bounds.max_length is not None:
            schema['max' + unit] = bounds.max_length
        return schema
    if origin in (Union, UnionType) and len(args) == 2 and args[1] is type(None):
        return dict(anyOf=[shape(args[0]), dict(type='null')])
    if origin is Literal and all(type(a) is str for a in args):
        return dict(type='string', enum=list(args))
    if origin is list and len(args) == 1:
        return dict(type='array', items=shape(args[0]))
    raise TypeError('Unsupported project input type')


def signature(handler):
    properties, required = {}, []
    for key, param in inspect.signature(handler).parameters.items():
        prop = properties[key] = shape(param.annotation)
        if param.default is inspect.Parameter.empty:
            required.append(key)
        else:
            prop['default'] = param.default
    return dict(type='object', properties=properties, required=required, additionalProperties=False)


def check(value, schema, path):
    """Check only the above shapes, using the same limits advertised on discovery."""
    if 'anyOf' in schema:
        if value is None:
            return
        schema = schema['anyOf'][0]
    kind = schema['type']
    if kind == 'object' and type(value) is dict:
        props = schema['properties']
        for key in schema['required']:
            if key not in value:
                raise ValueError(f'Missing {path}.{key}')
        for key, item in value.items():
            if key not in props:
                raise ValueError(f'Unexpected field in {path}')
            check(item, props[key], path + '.' + key)
    elif kind == 'array' and type(value) is list:
        if not schema.get('minItems', 0) <= len(value) <= schema.get('maxItems', LINE):
            raise ValueError(f'Invalid array length for {path}')
        for i, item in enumerate(value):
            check(item, schema['items'], f'{path}[{i}]')
    elif kind == 'string' and type(value) is str:
        if not schema.get('minLength', 0) <= len(value) <= schema.get('maxLength', LINE):
            raise ValueError(f'Invalid string length for {path}')
        if 'enum' in schema and value not in schema['enum']:
            raise ValueError(f'Invalid choice for {path}')
    elif PRIMITIVES.get(type(value)) != kind:
        raise ValueError(f'Expected {kind} for {path}')


def catalog(handlers, writes):
    for fn in handlers:
        name = fn.__name__
        hints = dict(readOnlyHint=name not in writes, destructiveHint=False, openWorldHint=False)
        if name in writes:
            hints['idempotentHint'] = False
        yield dict(name=name, description=inspect.getdoc(fn), inputSchema=signature(fn),
                   outputSchema=dict(type='object'), annotations=hints)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def error(code, message, ident=None):
    return dict(jsonrpc='2.0', id=ident, error=dict(code=code, message=message))


class Session:
    def __init__(self, handlers, writes, version, instructions):
        self.handlers = {fn.__name__: fn for fn in handlers}
        self.tools = {tool['name']: tool for tool in catalog(handlers, writes)}
        self.version = version
        self.instructions = instructions
        self.initialized = False
        self.ready = False

    def call(self, name, args):
        try:
            check(args, self.tools[name]['inputSchema'], 'arguments')
            if name == 'h0_edit':
                args = dict(args, edits=[Edit(**item) for item in args['edits']])
            value = self.handlers[name](**args)
        except ValueError as exc:
            return dict(content=[dict(type='text', text=str(exc))], isError=True)
        return dict(content=[dict(type='text', text=encode(value))], structuredContent=value)

    def dispatch(self, request):
        if (not isinstance(request, dict) or request.get('jsonrpc') != '2.0'
                or not isinstance(request.get('method'), str)):
            return error(-32600, 'Invalid Request')
        name = request['method']
        params = request.get('params', {})
        if 'id' not in request:
            # Notifications never invoke a tool, even if the method is tools/call.
            if self.initialized and name == 'notifications/initialized' and isinstance(params, dict):
                self.ready = True
            return None
        ident = request['id']
        if type(ident) not in (int, str):
            return error(-32600, 'Invalid Request')
        if not isinstance(params, dict):
            return error(-32602, 'Invalid params', ident)
        if name == 'ping':
            value = {}
        elif name == 'initialize':
            if self.initialized:
                return error(-32600, 'Already initialized', ident)
            client = params.get('clientInfo')
            if (not isinstance(params.get('protocolVersion'), str)
                    or not isinstance(params.get('capabilities'), dict)
                    or not isinstance(client, dict)
                    or any(not isinstance(client.get(k), str) for k in ('name', 'version'))):
                return error(-32602, 'Invalid params', ident)
            value = dict(protocolVersion=VERSION, capabilities=dict(tools={}),
                         serverInfo=dict(name='h0-project', version=self.version), instructions=self.instructions)
            self.initialized = True
        elif not self.ready:
            return error(-32002, 'Server not initialized', ident)
        elif name == 'tools/list':
            if 'cursor' in params:
                return error(-32602, 'Invalid params', ident)
            value = dict(tools=list(self.tools.values()))
        elif name == 'tools/call':
            tool, args = params.get('name'), params.get('arguments', {})
            if not isinstance(tool, str) or tool not in self.handlers or not isinstance(args, dict):
                return error(-32602, 'Invalid params', ident)
            value = self.call(tool, args)
        else:
            return error(-32601, 'Method not found', ident)
        return dict(jsonrpc='2.0', id=ident, result=value)


def read_line(stream):
    line = stream.readline(LINE + 1)
    if len(line) <= LINE:
        return line
    while line and not line.endswith(b'\n'):
        line = stream.readline(LINE + 1)
    return None


def serve(handlers, writes, version, instructions):
    session = Session(handlers, writes, version, instructions)
    while True:
        line = read_line(sys.stdin.buffer)
        if line == b'':
            return
        if line is None:
            response = error(-32600, 'Record too large')
        else:
            try:
                request = json.loads(line.decode(), object_pairs_hook=unique_fields)
                # Reject unpaired surrogate escapes and non-finite numbers
                # before any handler can change the draft.
                encode(request).encode()
            except (UnicodeError, json.JSONDecodeError, RecursionError):
                response = error(-32700, 'Parse error')
            except ValueError:
                response = error(-32600, 'Invalid Request')
            else:
                response = session.dispatch(request)
        if response is not None:
            sys.stdout.buffer.write(encode(response).encode() + b'\n')
            sys.stdout.buffer.flush()
