"""Translate checked H0 into Python or Rust with explicit u64 semantics."""
from h0_float import FLOAT_BINARY, FLOAT_CASTS, FLOAT_COMPARE
from h0_host import FILE_REPLACE, GUI_OPERATIONS, TCP_OPERATIONS, check_operation, operation_name, prepare_optional_host_calls
from h0_opt import nodes, reachable_functions
from h0_rust_runtime import foreign_args, runtime
from h0_syntax import (ARRAY_OWNERS, ARRAY_SPLICE_COPY, ARRAY_VIEW_OPTIONS, ARRAY_VIEWS, ARRAY_WIDTHS, BIG_ENDIAN_LOADS, BIG_ENDIAN_STORES,
                       ELEMENT_LOADS, ELEMENT_STORES, MAX_REPEAT_LITERAL,
                       H0Error, JUMPS, MEMORY_LOADS, MEMORY_STORES, Node, SHARED_ARRAYS, VECTOR_EXTEND, VECTOR_NEW, VECTOR_PUSH, VECTOR_TYPES, VERSION, VIEW_OPTIONS, always_returns,
                       loop_transfers, quote_bytes, validate)

COMPARISONS = {"==", "!=", "<", "<=", ">", ">="}
RUST_TAG = {"result": "Result<u64, u64>", "option": "Option<u64>"}
RUST_VIEW_ELEMENTS = {element for element in ARRAY_WIDTHS if element.startswith(("i", "u")) or element == "bool"}


def can_export_rust_array_views(functions):
    if not (any(fn.tag_result in ARRAY_VIEW_OPTIONS or
                any(ty in ARRAY_VIEWS or ty in ARRAY_VIEW_OPTIONS for _, ty in fn.tag_params) for fn in functions)
            or any(node.kind == "array_literal" for node in nodes(functions))):
        return False
    for fn in functions:
        if fn.tag_result in ARRAY_OWNERS or fn.tag_result in VECTOR_TYPES:
            return False
        if fn.tag_result in SHARED_ARRAYS and fn.tag_result[1:] not in RUST_VIEW_ELEMENTS:
            return False
        if fn.tag_result in ARRAY_VIEW_OPTIONS and ARRAY_VIEW_OPTIONS[fn.tag_result][1:] not in RUST_VIEW_ELEMENTS:
            return False
        for _, ty in fn.tag_params:
            if (ty in ARRAY_OWNERS or ty in VECTOR_TYPES
                    or ty in ARRAY_VIEWS and (fn.kind == "extern" or ty[1:] not in RUST_VIEW_ELEMENTS)):
                return False
            if ty in ARRAY_VIEW_OPTIONS and ARRAY_VIEW_OPTIONS[ty][1:] not in RUST_VIEW_ELEMENTS:
                return False
    for node in nodes(functions):
        if (node.kind in {"array_alloc", "array_clone"}
                or node.kind == "call" and node.args[0] in {ARRAY_SPLICE_COPY, VECTOR_NEW, VECTOR_PUSH, VECTOR_EXTEND}):
            return False
        if node.kind == "array_literal" and node.args[0] not in RUST_VIEW_ELEMENTS:
            return False

    def fail(message, _):
        raise H0Error(message)

    # A Rust &[T] cannot name arbitrary input bytes. Retain byte-backed
    # emission when the original unit relies on such a call coercion.
    try:
        validate(functions, fail, allow_byte_array_coercion=False)
    except H0Error:
        return False
    return True

PYTHON_FLOAT = """import math as _math
import struct as _struct

def _fp32(bits):
    return _struct.unpack('<f', _struct.pack('<I', bits))[0]

def _fpbits(value):
    try:
        return _struct.unpack('<I', _struct.pack('<f', value))[0]
    except OverflowError:
        return 0xff800000 if value < 0 else 0x7f800000

def _fp64(bits):
    return _struct.unpack('<d', _struct.pack('<Q', bits))[0]

def _fpbits64(value):
    return _struct.unpack('<Q', _struct.pack('<d', value))[0]

def _fpdiv(a, b):
    if b != 0:
        return a / b
    if a == 0 or _math.isnan(a):
        return _math.nan
    sign = _math.copysign(1, a) * _math.copysign(1, b)
    return _math.copysign(_math.inf, sign)
"""

PYTHON_FLOAT_CASTS = """def _fptoint(value, signed):
    if _math.isnan(value):
        return 0
    lower, upper = (-(1 << 63), (1 << 63) - 1) if signed else (0, _M)
    if value <= lower:
        return lower & _M
    return (upper if value >= upper else int(value)) & _M
"""

PYTHON_WORD_ACCESS = """def _word_at(data, index, width):
    if not 0 <= index <= len(data) - width:
        raise IndexError('word access out of bounds')
    return _memory(data)[index:index+width]
"""

PYTHON_VIEWS = """def _memory(data):
    return data.view if isinstance(data, _Slice) else memoryview(data)

class _Slice:
    def __init__(self, view, root, offset):
        self.view, self.root, self.offset = view, root, offset

    def __len__(self):
        return len(self.view)

    def __getitem__(self, index):
        return self.view[index]

    def __setitem__(self, index, value):
        self.view[index] = value

def _location(data):
    if isinstance(data, _Slice):
        return data.root, data.offset
    if isinstance(data, memoryview):
        return data.obj, None
    return data, 0

def _overlap(a, b):
    ar, ao = _location(a)
    br, bo = _location(b)
    return bool(a and b and ar is br and
                (ao is None or bo is None or (ao < bo + len(b) and bo < ao + len(a))))

def _view(data, start, end):
    if not 0 <= start <= end <= len(data):
        raise IndexError('byte slice range out of bounds')
    root, offset = _location(data)
    return _Slice(_memory(data)[start:end], root, None if offset is None else offset + start)

def _tail(data, start):
    return _view(data, start, len(data))

def _split(data, pivot):
    return _view(data, 0, pivot), _view(data, pivot, len(data))

def _fill(data, value):
    _memory(data)[:] = bytes([value & 255]) * len(data)

def _copy(data, source):
    if len(data) != len(source):
        raise ValueError('byte slice copy length mismatch')
    if _overlap(data, source):
        raise ValueError('overlapping byte slice copy')
    _memory(data)[:] = _memory(source)

def _slide(data, start, end, dest):
    if not 0 <= start <= end <= len(data) or not 0 <= dest <= len(data) - (end - start):
        raise IndexError('byte slide range out of bounds')
    view = _memory(data)
    view[dest:dest + end - start] = bytes(view[start:end])
"""


class Python:
    header = [
        f"# Generated by H0 {VERSION}.",
        "_M = (1 << 64) - 1",
        "def _rol(a, b):",
        "    return ((a << (b & 63)) | (a >> (-b & 63))) & _M",
        "def _sar(a, b):",
        "    sign = 1 << 63",
        "    return (((a ^ sign) >> (b & 63)) - (sign >> (b & 63))) & _M",
        "def _signed(a):",
        "    return (a ^ (1 << 63)) - (1 << 63)",
        "def _quotient(a, b):",
        "    return (abs(a) // abs(b)) * (-1 if (a < 0) != (b < 0) else 1)",
        "def _sdiv(a, b):",
        "    return _quotient(_signed(a), _signed(b)) & _M",
        "def _srem(a, b):",
        "    a, b = _signed(a), _signed(b)",
        "    return (a - _quotient(a, b) * b) & _M",
    ]
    empty = ["pass"]
    term = ""

    def num(self, value):
        return str(value)

    def unary(self, op, value):
        if op == "!":
            return f"int(not {value})"
        return f"(({op}{value}) & _M)"

    def binary(self, op, a, b):
        if op in COMPARISONS:
            return f"int({a} {op} {b})"
        if op in {"&&", "||"}:
            word = "and" if op == "&&" else "or"
            return f"int(bool({a}) {word} bool({b}))"
        if op in {"<<", ">>"}:
            b = f"({b} & 63)"
        value = f"({a} {'//' if op == '/' else op} {b})"
        return f"({value} & _M)" if op in {"+", "-", "*", "<<"} else value

    def call(self, name, args, external, spans, mutable):
        if name in MEMORY_LOADS:
            view, index = args
            width = MEMORY_LOADS[name]
            offset = f"({index}) * {width}" if name in ELEMENT_LOADS else index
            order = "big" if name in BIG_ENDIAN_LOADS else "little"
            return f"int.from_bytes(_word_at({view}, {offset}, {width}), '{order}')"
        if name in FLOAT_CASTS:
            source, target = FLOAT_CASTS[name]
            value, = args
            if source == "f64":
                decoded = f"_fp64({value})"
                return (f"_fpbits({decoded})" if target == "f32"
                        else f"_fptoint({decoded}, {target == 'i64'})")
            if source == "f32":
                return f"_fpbits64(_fp32({value}))"
            if source == "i64":
                value = f"_signed({value})"
            return f"_fpbits64(float({value}))"
        if name in FLOAT_BINARY:
            op = FLOAT_BINARY[name]
            width = name[1:3]
            left, right = (f"_fp{width}({arg})" for arg in args)
            bits = "_fpbits" if width == "32" else "_fpbits64"
            if op in FLOAT_COMPARE:
                return f"int({left} {op} {right})"
            if op == "/":
                return f"{bits}(_fpdiv({left}, {right}))"
            return f"{bits}({left} {op} {right})"
        if name == "pop":
            return f"({args[0]}).bit_count()"
        if name == "clz64":
            return f"(64 - ({args[0]}).bit_length())"
        if name == "ctz64":
            return f"_ctz64({args[0]})"
        if name == "select":
            return f"(({args[1]}) if ({args[0]}) else ({args[2]}))"
        target = "_" + name if name in {"rol", "sar", "sdiv", "srem"} else "h0_" + name
        if name in external:
            args = tuple(f"_memory({arg}).toreadonly()" if i in spans and i not in mutable
                         else f"_memory({arg})" if i in mutable else arg for i, arg in enumerate(args))
        return f"{target}({', '.join(args)})"

    def length(self, view):
        return f"len({view})"

    def load(self, view, index):
        return f"({view})[{index}]"

    def slice(self, view, start, end):
        return f"_view({view}, {start}, {end})"

    def tail(self, view, start):
        return f"_tail({view}, {start})"

    def alloc(self, size):
        return f"bytearray({size})"

    def store(self, view, index, value):
        return f"{view}[{index}] = ({value}) & 255"

    def bulk(self, kind, view, operands):
        return f"_{kind}({', '.join((view, *operands))})"

    def split(self, view, pivot, left, right):
        return f"{left}, {right} = _split({view}, {pivot})"

    def variant(self, name, value):
        return f"({name in {'I', 'H'}}, {value})"

    def function(self, name, params, external, spans, mutable, owners, owned_result, internal, tagged, tags):
        args = [param + (": bytearray" if i in mutable or i in owners else ": bytes" if i in spans else "")
                for i, param in enumerate(params)]
        declaration = f"def h0_{name}({', '.join(args)}):"
        if external:
            return [declaration, f'    raise NotImplementedError("bind h0_{name} to an external function")']
        out = [declaration]
        for i in mutable:
            out.append(f"    if type({params[i]}) is not bytearray and "
                       f"(not isinstance({params[i]}, _Slice) or {params[i]}.view.readonly):"
                       " raise TypeError('expected writable bytes')")
        if mutable:
            for i in spans:
                if i not in mutable:
                    out.append(f"    if type(_location({params[i]})[0]) not in (bytes, bytearray):"
                               " raise TypeError('expected a bytes-backed shared buffer')")
        for k, i in enumerate(spans):
            for j in spans[k + 1:]:
                if i in mutable or j in mutable:
                    out.append(f"    if _overlap({params[i]}, {params[j]}):"
                               " raise ValueError('overlapping byte buffers')")
        return out

    def assign(self, name, value, declare):
        return f"{name} = {value}"

    def start(self, keyword, test):
        return f"{keyword} {test}:"

    def range(self, name, end):
        return f"for {name} in range({end}):"

    def else_line(self):
        return "else:"

    def end(self):
        return None


class Rust:
    header = [f"// Generated by H0 {VERSION}. Compile with Rust edition 2021.",
              "#![allow(unused_mut, unused_parens)]"]
    empty = []
    term = ";"

    def num(self, value):
        return f"{value}u64"

    def unary(self, op, value):
        if op == "!":
            return f"(({value} == 0) as u64)"
        if op == "-":
            return f"({value}).wrapping_neg()"
        return f"(!{value})"

    def binary(self, op, a, b):
        wrap = {"+": "add", "-": "sub", "*": "mul", "<<": "shl", ">>": "shr"}
        if op in wrap:
            rhs = f"({b}) as u32" if op in {"<<", ">>"} else b
            return f"({a}).wrapping_{wrap[op]}({rhs})"
        if op in {"&&", "||"}:
            return f"((({a} != 0) {op} ({b} != 0)) as u64)"
        if op in COMPARISONS:
            return f"(({a} {op} {b}) as u64)"
        return f"({a} {op} {b})"

    def call(self, name, args, external, spans, mutable):
        if name in MEMORY_LOADS:
            view, index = args
            width = MEMORY_LOADS[name]
            offset = f"({index}).checked_mul({width}).unwrap()" if name in ELEMENT_LOADS else index
            order = "be" if name in BIG_ENDIAN_LOADS else "le"
            return (f"{{ let nb_view = &({view}); let nb_index = usize::try_from({offset}).unwrap(); "
                    f"let nb_end = nb_index.checked_add({width}).unwrap(); "
                    f"u{8 * width}::from_{order}_bytes(nb_view[nb_index..nb_end].try_into().unwrap()) as u64 }}")
        if name in FLOAT_CASTS:
            source, target = FLOAT_CASTS[name]
            value, = args
            if source in {"f32", "f64"}:
                value = f"{source}::from_bits(({value}) as u{source[1:]})"
            elif source == "i64":
                value = f"(({value}) as i64)"
            result = f"({value} as {target})"
            if target in {"f32", "f64"}:
                result += ".to_bits()"
            return f"({result} as u64)"
        if name in FLOAT_BINARY:
            op = FLOAT_BINARY[name]
            width = name[1:3]
            left, right = (f"f{width}::from_bits(({arg}) as u{width})" for arg in args)
            value = f"({left} {op} {right})"
            return f"({value} as u64)" if op in FLOAT_COMPARE else f"({value}.to_bits() as u64)"
        if name == "pop":
            return f"(({args[0]}).count_ones() as u64)"
        if name == "clz64":
            return f"(({args[0]}).leading_zeros() as u64)"
        if name == "ctz64":
            return f"(({args[0]}).trailing_zeros() as u64)"
        if name == "select":
            return f"(if {args[0]} != 0 {{ {args[1]} }} else {{ {args[2]} }})"
        if name == "rol":
            return f"({args[0]}).rotate_left(({args[1]}) as u32)"
        if name == "sar":
            return f"((({args[0]}) as i64).wrapping_shr(({args[1]}) as u32) as u64)"
        if name in {"sdiv", "srem"}:
            method = "div" if name == "sdiv" else "rem"
            return f"((({args[0]}) as i64).wrapping_{method}(({args[1]}) as i64) as u64)"
        if name not in external:
            args = tuple(f"&mut ({arg})" if i in mutable else f"&({arg})" if i in spans else arg
                         for i, arg in enumerate(args))
            return f"h0_{name}({', '.join(args)})"
        declarations = []
        flattened = []
        for i, value in enumerate(args):
            # Evaluate every H0 operand once, including any checks in a subview.
            slot = f"nb_arg_{i}"
            borrow = "&mut " if i in mutable else "&" if i in spans else ""
            declarations.append(f"let {slot} = {borrow}({value});")
            if i in spans:
                method = "as_mut_ptr" if i in mutable else "as_ptr"
                flattened.extend((f"{slot}.{method}()", f"({slot}.len() as u64)"))
            else:
                flattened.append(slot)
        return "unsafe { " + " ".join(declarations + [f"h0_{name}({', '.join(flattened)})"]) + " }"

    def length(self, view):
        return f"(({view}).len() as u64)"

    def load(self, view, index):
        return f"(({view})[usize::try_from({index}).unwrap()] as u64)"

    def slice(self, view, start, end):
        return f"(&({view})[usize::try_from({start}).unwrap()..usize::try_from({end}).unwrap()])"

    def tail(self, view, start):
        return f"(&({view})[usize::try_from({start}).unwrap()..])"

    def alloc(self, size):
        return f"vec![0u8; usize::try_from({size}).unwrap()]"

    def store(self, view, index, value):
        return f"{view}[usize::try_from({index}).unwrap()] = ({value}) as u8;"

    def bulk(self, kind, view, operands):
        if kind == "fill":
            return f"{view}.fill(({operands[0]}) as u8);"
        if kind == "copy":
            return f"{view}.copy_from_slice(&({operands[0]}));"
        start, end, dest = (f"usize::try_from({value}).unwrap()" for value in operands)
        return f"{view}.copy_within({start}..{end}, {dest});"

    def split(self, view, pivot, left, right):
        return f"let (mut {left}, mut {right}) = {view}.split_at_mut(usize::try_from({pivot}).unwrap());"

    def variant(self, name, value):
        return "None" if name == "J" else {"I": "Ok", "F": "Err", "H": "Some"}[name] + f"({value})"

    def function(self, name, params, external, spans, mutable, owners, owned_result, internal, tagged, tags):
        if external:
            return [f'unsafe extern "C" {{ fn h0_{name}({foreign_args(params, spans, mutable)}) -> u64; }}']
        if spans or owners or owned_result or internal or tagged or tags:
            returns_bytes = tagged in {"str", "bytes"}
            returns_array = tagged in SHARED_ARRAYS
            returns_view = returns_bytes or returns_array or tagged in VIEW_OPTIONS
            borrow = "&'h0 " if returns_view else "&"
            shared = f"{borrow}[u8]"

            def optional_type(tag):
                element = ARRAY_VIEW_OPTIONS.get(tag, "au8")[1:]
                return f"Option<{borrow}[{element}]>"

            def arg_type(i):
                tag = tags.get(i)
                if tag in ARRAY_VIEWS:
                    element, writable = ARRAY_VIEWS[tag]
                    return f"{'&mut ' if writable else borrow}[{element}]"
                if i in owners:
                    return "Vec<u8>"
                if i in spans:
                    return "&mut [u8]" if i in mutable else shared
                return optional_type(tag) if tag in VIEW_OPTIONS else RUST_TAG.get(tag, "u64")

            args = ", ".join(f"mut {param}: {arg_type(i)}" for i, param in enumerate(params))
            result = ("Vec<u8>" if owned_result else shared if returns_bytes else optional_type(tagged) if tagged in VIEW_OPTIONS
                      else f"&'h0 [{tagged[1:]}]" if returns_array
                      else RUST_TAG.get(tagged, "u64"))
            lifetime = "<'h0>" if returns_view else ""
            return [f"{'' if internal else 'pub '}fn h0_{name}{lifetime}({args}) -> {result} {{"]
        args = ", ".join(f"mut {param}: u64" for param in params)
        return ["#[no_mangle]", f'pub extern "C" fn h0_{name}({args}) -> u64 {{']

    def assign(self, name, value, declare):
        binding = "let mut " if declare else ""
        return f"{binding}{name} = {value};"

    def start(self, keyword, test):
        return f"{keyword} {test} != 0 {{"

    def range(self, name, end):
        return f"for mut {name} in 0u64..{end} {{"

    def else_line(self):
        return "} else {"

    def end(self):
        return "}"


def emit(functions, target, *, executable=False, exit_code=False):
    from h0_guard import uses_mutex
    from h0_syntax import lower_builtin_types

    functions = tuple(functions)
    if uses_mutex(functions):
        raise H0Error("mutex operations require a hosted x64 build")

    functions = lower_builtin_types(functions, preserve_array_views=target == "rs" and can_export_rust_array_views(functions))
    functions = prepare_optional_host_calls(functions)
    if target == "rs" and any(operation_name(fn) == FILE_REPLACE for fn in functions):
        raise H0Error("Rust export does not support std/fs.replace")
    if target == "rs" and any(operation_name(fn) in GUI_OPERATIONS for fn in functions):
        raise H0Error("Rust export does not support std/gui window operations")
    lang = Python() if target == "py" else Rust()
    lines = list(lang.header)
    hosted = {}
    entry = None
    if target == "rs":
        if executable or exit_code:
            main = next((fn for fn in functions if fn.kind == "fn" and fn.args[0] == "main"), None)
            if main is None:
                raise H0Error("a Rust executable needs an unnamed H0 entry")
            arrays = {i: ty for i, ty in main.tag_params if ty in ARRAY_VIEWS}
            entry = tuple(arrays.get(i, "m" if i in main.mut_params else "r" if i in main.byte_params else "s")
                          for i in range(len(main.args[1])))
        if any(operation_name(fn) for fn in functions):
            functions = reachable_functions(functions)
            calls = {node.args[0] for fn in functions for node in nodes(fn.args[2]) if node.kind == "call"}
            for fn in functions:
                op = operation_name(fn)
                if op:
                    check_operation(fn, op)
                    hosted[fn.args[0]] = op
            hosted = {name: op for name, op in hosted.items() if name in calls}
            if any(op in TCP_OPERATIONS for op in hosted.values()):
                raise H0Error("Rust export does not support std/net")
    external = {fn.args[0] for fn in functions if fn.kind == "extern"}
    spans = {fn.args[0]: fn.byte_params for fn in functions}
    mutable = {fn.args[0]: fn.mut_params for fn in functions}
    owning = {fn.args[0]: fn.owner_params for fn in functions}
    owned_results = {fn.args[0] for fn in functions if fn.owner_result}
    if target == "py":
        lines.extend(PYTHON_VIEWS.splitlines())
        if any(node.kind in MEMORY_STORES or node.kind == "call" and node.args[0] in MEMORY_LOADS for node in nodes(functions)):
            lines.extend(PYTHON_WORD_ACCESS.splitlines())
        calls = {node.args[0] for node in nodes(functions) if node.kind == "call"}
        if calls & (FLOAT_BINARY.keys() | FLOAT_CASTS.keys()):
            lines.extend(PYTHON_FLOAT.splitlines())
        if calls & {"f64_to_u64", "f64_to_i64"}:
            lines.extend(PYTHON_FLOAT_CASTS.splitlines())
        lines.extend(["class _LoopJump(Exception):", "    pass"])
        if any(node.kind == "call" and node.args[0] == "ctz64" for node in nodes(tuple(functions))):
            lines.extend(["def _ctz64(value):", "    return ((value - 1) & ~value & _M).bit_count()"])

    def reads(value, name):
        if isinstance(value, Node):
            return value.args[0] == name if value.kind == "var" else reads(value.args, name)
        return isinstance(value, tuple) and any(reads(item, name) for item in value)

    def expr(node):
        kind, a = node.kind, node.args
        if kind == "num":
            return lang.num(a[0])
        if kind == "bytes":
            data = bytes.fromhex(a[0])
            if target == "py":
                return repr(data)
            if 16 <= len(data) <= MAX_REPEAT_LITERAL and data.count(data[:1]) == len(data):
                return f"(&[{data[0]}u8; {len(data)}] as &[u8])"
            return "b" + quote_bytes(data, ascii_only=True) + ".as_slice()"
        if kind == "array_literal":
            element, raw = a
            payload = bytes.fromhex(raw)
            width = ARRAY_WIDTHS[element] // 8
            elements = [int.from_bytes(payload[i:i + width], "little", signed=element.startswith("i"))
                        for i in range(0, len(payload), width)]
            values = ", ".join(("true" if value else "false") if element == "bool" else f"{value}{element}"
                               for value in elements)
            return f"(&[{values}] as &[{element}])"
        if kind == "var":
            return "v_" + a[0]
        if kind == "option_view":
            if target == "py":
                return expr(a[0]) if a else "None"
            element = ARRAY_VIEW_OPTIONS.get(node.element_type, "au8")[1:]
            return f"Some({expr(a[0])})" if a else f"None::<&[{element}]>"
        if kind == "array_range":
            source, start, end = map(expr, a)
            return (f"{{ let nb_view = {source}; match (usize::try_from({start}), usize::try_from({end})) {{ "
                    "(Ok(p), Ok(q)) => nb_view.get(p..q), _ => None } }")
        if kind in {"select_view", "select_tag"}:
            choice = lang.call("select", tuple(map(expr, a)), external, (), ())
            if target == "rs" and kind == "select_tag" and all(arm.kind == "variant" for arm in a[1:]):
                return f"{{ let nb_choice: {RUST_TAG[node.element_type]} = {choice}; nb_choice }}"
            return choice
        if kind == "call":
            return lang.call(a[0], tuple(map(expr, a[1])), external,
                             spans.get(a[0], ()), mutable.get(a[0], ()))
        if kind == "un":
            return lang.unary(a[0], expr(a[1]))
        if kind in {"len", "array_len"}:
            return lang.length(expr(a[0]))
        if kind in {"load", "array_load"}:
            return lang.load(expr(a[0]), expr(a[1]))
        if kind in {"tail", "array_tail"}:
            return lang.tail(*map(expr, a))
        if kind in {"slice", "array_slice"}:
            return lang.slice(*(expr(item) for item in a))
        if kind == "alloc":
            return lang.alloc(expr(a[0]))
        if kind == "move":
            return "v_" + a[0]
        if kind == "variant":
            return lang.variant(a[0], expr(a[1][0]) if a[1] else "0")
        return lang.binary(a[0], expr(a[1]), expr(a[2]))

    def append_end(indent):
        if lang.end():
            lines.append(indent + lang.end())

    temporary = 0
    loops = []

    def statement_expr(node, indent):
        nonlocal temporary
        if target != "rs" or node.kind != "call" or not mutable.get(node.args[0]):
            return expr(node)
        name, args = node.args
        rendered = []
        for i, arg in enumerate(args):
            value = expr(arg)
            if i not in spans[name] and arg.kind not in {"num", "var", "move"}:
                slot = f"nb_scalar_{temporary}"
                temporary += 1
                binding = "let mut" if i in owning[name] else "let"
                lines.append(f"{indent}{binding} {slot} = {value};")
                value = slot
            rendered.append(value)
        return lang.call(name, rendered, external, spans[name], mutable[name])

    def loop(opening, body, scope, depth, cleanup, update_first=None):
        nonlocal temporary
        target_id = temporary
        temporary += 1
        indent = "    " * depth
        labeled = {kind for kind, distance in loop_transfers(body) if distance}
        label = f"'nb_loop_{target_id}: " if target == "rs" and labeled else ""
        lines.append(indent + label + opening)
        if update_first is not None:
            lines.append(indent + "    " + update_first)
        loops.append((len(cleanup), target_id))
        try:
            if target == "py" and labeled:
                lines.append(indent + "    try:")
                block(body, scope, depth + 2, cleanup)
                lines.extend([indent + "    except _LoopJump as _jump:",
                              indent + f"        if _jump.args[0] != {target_id}: raise"])
                for kind in sorted(labeled):
                    lines.append(indent + f"        if _jump.args[1] == {kind!r}: {kind}")
            else:
                block(body, scope, depth + 1, cleanup)
        finally:
            loops.pop()
        append_end(indent)

    def block(statements, inherited, depth, cleanup=()):
        nonlocal temporary
        scope = inherited.copy()
        owners = []
        indent = "    " * depth
        if not statements:
            lines.extend(indent + text for text in lang.empty)
        for node in statements:
            kind, a = node.kind, node.args
            if kind == "ret":
                value = statement_expr(a[0], indent)
                lines.append(f"{indent}return {value}{lang.term}")
            elif kind in JUMPS:
                distance = a[0]
                base, target_id = loops[-1 - distance]
                if target == "rs":
                    label = f" 'nb_loop_{target_id}" if distance else ""
                    lines.append(f"{indent}{kind}{label};")
                else:
                    exited = (*cleanup, *owners)[base:]
                    if exited:
                        lines.append(f"{indent}del {', '.join(reversed(exited))}")
                    jump = f"raise _LoopJump({target_id}, {kind!r})" if distance else kind
                    lines.append(indent + jump)
            elif kind == "trybind":
                name, rhs, *failure = a
                value = statement_expr(rhs, indent)
                if target == "rs":
                    lines.append(f"{indent}let mut v_{name} = ({value})?;")
                else:
                    tag = f"_tag_{temporary}"
                    temporary += 1
                    lines.append(f"{indent}{tag} = {value}")
                    clear_moved(rhs, indent)
                    if node.element_type in VIEW_OPTIONS:
                        missing = expr(failure[0]) if failure else "None"
                        lines.append(f"{indent}if {tag} is None: return {missing}")
                        lines.append(f"{indent}v_{name} = {tag}")
                    else:
                        missing = expr(failure[0]) if failure else tag
                        lines.append(f"{indent}if not {tag}[0]: return {missing}")
                        lines.append(f"{indent}v_{name} = {tag}[1]")
                scope.add(name)
            elif kind == "match":
                family, rhs, yes_name, yes, no_name, no = a
                value = statement_expr(rhs, indent)
                if target == "rs":
                    variants = ("Ok", "Err") if family == "result" else ("Some", "None")
                    lines.append(f"{indent}match {value} {{")
                    for constructor, payload, branch in zip(variants, (yes_name, no_name), (yes, no)):
                        pattern = f"{constructor}(mut v_{payload})" if payload else constructor
                        lines.append(f"{indent}    {pattern} => {{")
                        block(branch, scope | ({payload} if payload else set()), depth + 2)
                        lines.append(indent + "    },")
                    lines.append(indent + "}")
                else:
                    tag = f"_tag_{temporary}"
                    temporary += 1
                    lines.append(f"{indent}{tag} = {value}")
                    clear_moved(rhs, indent)
                    view = node.element_type in VIEW_OPTIONS
                    test, payload = (f"{tag} is not None", tag) if view else (f"{tag}[0]", f"{tag}[1]")
                    lines.append(f"{indent}if {test}:")
                    lines.append(f"{indent}    v_{yes_name} = {payload}")
                    if yes:
                        block(yes, scope | {yes_name}, depth + 1, (*cleanup, *owners))
                    lines.append(f"{indent}else:")
                    if no_name:
                        lines.append(f"{indent}    v_{no_name} = {tag}[1]")
                    if no or not no_name:
                        block(no, scope | ({no_name} if no_name else set()), depth + 1, (*cleanup, *owners))
            elif kind == "do":
                value = statement_expr(a[0], indent)
                lines.append(f"{indent}{value}{lang.term}")
                clear_moved(a[0], indent)
            elif kind == "set":
                name, op, rhs = a
                fresh = name not in scope
                variable = "v_" + name
                value = statement_expr(rhs, indent)
                if op != "=":
                    value = lang.binary(op[:-1], variable, value)
                elif target == "rs" and fresh and rhs.kind == "variant":
                    family = "result" if rhs.args[0] in {"I", "F"} else "option"
                    variable += f": {RUST_TAG[family]}"
                lines.append(indent + lang.assign(variable, value, fresh))
                scope.add(name)
                if target == "py" and fresh and (rhs.kind in {"alloc", "move"}
                                                or (rhs.kind == "call" and rhs.args[0] in owned_results)):
                    owners.append(variable)
                clear_moved(rhs, indent, keep=name)
            elif kind == "store":
                name, index, value = a
                lines.append(indent + lang.store("v_" + name, expr(index), expr(value)))
            elif kind == "array_store":
                name, index, value = a
                element = node.element_type
                value = f"({expr(value)})"
                rhs = f"{value} != 0" if element == "bool" else f"{value} as {element}"
                offset = f"nb_index_{temporary}"
                temporary += 1
                # Rust assignments evaluate the RHS first. H0 checks the
                # destination before evaluating the RHS.
                lines.extend((f"{indent}let {offset} = usize::try_from({expr(index)}).unwrap();",
                              f"{indent}let _checked_{offset} = v_{name}[{offset}];",
                              f"{indent}v_{name}[{offset}] = {rhs};"))
            elif kind in MEMORY_STORES:
                name, index, value = a
                width = MEMORY_STORES[kind]
                offset = expr(index)
                if target == "rs":
                    if kind in ELEMENT_STORES:
                        offset = f"({offset}).checked_mul({width}).unwrap()"
                    stored = expr(value)
                    if kind in BIG_ENDIAN_STORES:
                        data = f"(({stored}) as u{8 * width}).to_be_bytes()"
                    else:
                        data = f"({stored}).to_le_bytes()"
                    lines.extend((indent + "{",
                                  f"{indent}    let nb_start = usize::try_from({offset}).unwrap();",
                                  f"{indent}    let nb_end = nb_start.checked_add({width}).unwrap();",
                                  f"{indent}    assert!(nb_end <= v_{name}.len());",
                                  f"{indent}    let nb_data = {data};",
                                  f"{indent}    v_{name}[nb_start..nb_end].copy_from_slice(&nb_data[..{width}]);",
                                  indent + "}"))
                else:
                    if kind in ELEMENT_STORES:
                        offset = f"({offset}) * {width}"
                    lines.append(f"{indent}_word_dst = _word_at(v_{name}, {offset}, {width})")
                    mask = (1 << (8 * width)) - 1
                    order = "big" if kind in BIG_ENDIAN_STORES else "little"
                    lines.append(f"{indent}_word_dst[:] = ({expr(value)} & {mask}).to_bytes({width}, '{order}')")
                    lines.append(f"{indent}del _word_dst")
            elif kind in {"fill", "copy", "slide"}:
                name, *operands = a
                rendered = tuple(map(expr, operands))
                if target == "rs" and kind != "copy" and any(reads(value, name) for value in operands):
                    # Vec's mutable dereference conflicts with reading it inside method arguments.
                    names = tuple(f"_bulk_arg_{temporary + i}" for i in range(len(rendered)))
                    temporary += len(names)
                    lines.extend(f"{indent}let {arg} = {value};" for arg, value in zip(names, rendered))
                    rendered = names
                lines.append(indent + lang.bulk(kind, "v_" + name, rendered))
            elif kind in {"split", "array_split"}:
                name, pivot, left, right, body = a
                opening = lang.split("v_" + name, expr(pivot), "v_" + left, "v_" + right)
                if target == "rs":
                    lines.extend([indent + "{", indent + "    " + opening])
                    if body:
                        block(body, scope | {left, right}, depth + 1)
                    append_end(indent)
                else:
                    lines.append(indent + opening)
                    if body:
                        block(body, scope | {left, right}, depth, (*cleanup, *owners, "v_" + left, "v_" + right))
                    lines.append(f"{indent}del v_{left}, v_{right}")
            elif kind == "for":
                name, end, body = a
                loop(lang.range("v_" + name, expr(end)), body, scope | {name}, depth, (*cleanup, *owners))
            elif kind == "while":
                test, body = a
                unconditional = test.kind == "num" and test.args[0] != 0
                opening = "loop {" if target == "rs" and unconditional else lang.start("while", expr(test))
                loop(opening, body, scope, depth, (*cleanup, *owners))
            elif kind == "repeat":
                test, body = a
                if target == "rs" and always_returns((node,)):
                    loop("loop {", body, scope, depth, (*cleanup, *owners))
                    continue
                first = f"nb_first_{temporary}"
                if target == "rs":
                    lines.append(f"{indent}let mut {first} = true;")
                    opening = f"while {first} || ({expr(test)}) != 0 {{"
                    update = f"{first} = false;"
                else:
                    lines.append(f"{indent}{first} = True")
                    opening = lang.start("while", f"{first} or ({expr(test)})")
                    update = f"{first} = False"
                loop(opening, body, scope, depth, (*cleanup, *owners), update)
            else:
                test, body, *branches = a
                lines.append(indent + lang.start(kind, expr(test)))
                block(body, scope, depth + 1, (*cleanup, *owners))
                if branches and branches[0]:
                    lines.append(indent + lang.else_line())
                    block(branches[0], scope, depth + 1, (*cleanup, *owners))
                append_end(indent)
        if owners and statements[-1].kind not in {"ret", *JUMPS}:
            lines.append(f"{indent}del {', '.join(reversed(owners))}")

    def clear_moved(node, indent, *, keep=None):
        if target != "py":
            return
        if node.kind == "move":
            if node.args[0] != keep:
                lines.append(f"{indent}v_{node.args[0]} = None")
        elif node.kind == "call":
            for operand in node.args[1]:
                clear_moved(operand, indent, keep=keep)

    for fn in functions:
        name, params, body = fn.args
        if target == "rs" and operation_name(fn):
            continue
        lines.append("")
        lines.extend(lang.function(name, ["v_" + p for p in params], fn.kind == "extern",
                                   fn.byte_params, fn.mut_params, fn.owner_params, fn.owner_result, fn.internal,
                                   fn.tag_result, dict(fn.tag_params)))
        if fn.kind == "fn":
            block(body, set(params), 1)
            append_end("")
    suffix = runtime(hosted.values(), entry, exit_code)
    if suffix:
        lines.extend(["", suffix.rstrip("\n")])
    return "\n".join(lines) + "\n"
