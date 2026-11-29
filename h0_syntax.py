"""Classic interchange grammar and the checked H0 syntax tree."""
import re
from base64 import b64decode, b64encode
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from h0_float import (DECIMAL, FLOAT_BINARY, FLOAT_CASTS, FLOAT_COMPARE, FLOAT_OPERATIONS, FLOAT_OPERATORS,
                      FLOAT_TYPES, FLOAT_WIDTHS, constant_cast, decimal_bits, short_decimal)

VERSION = "0.0.148"
WIN32_PROC_PREFIX = "win32_proc__"
WIN32_VIEWPTR = "win32_viewptr"
MAX = (1 << 64) - 1
NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*\Z")
BYTE_BODY = r'(?:[^"\r\n\\]|\\[^\r\n])*'
BYTE_ESCAPES = {"0": 0, "n": 10, "r": 13, "t": 9, '"': 34, "\\": 92}
BYTE_SPELLINGS = {value: "\\" + key for key, value in BYTE_ESCAPES.items()}
HEX_BYTE = re.compile(r"[0-9a-fA-F]{2}")
REPEAT_BYTE = re.compile(r"([0-9]+):([0-9a-fA-F]{2})")
DENSE_BYTES = re.compile(r"([A-Za-z0-9+/]+);")
BYTE_RUN = re.compile(rb"(.)\1{7,}", re.DOTALL)
MAX_REPEAT_LITERAL = 1 << 20


def decode_bytes(body, *, rust=False, repeat=False, fragments=None, dense=False):
    data = bytearray()
    repeated = False
    index = 0
    while index < len(body):
        char = body[index]
        index += 1
        if char != "\\":
            data.extend(char.encode("ascii" if rust else "utf-8"))
            continue
        escape = body[index:index + 1]
        index += 1
        if escape == "x":
            match = HEX_BYTE.match(body, index)
            if not match:
                raise ValueError("expected two hexadecimal digits in a byte escape")
            data.append(int(match[0], 16))
            index = match.end()
        elif repeat and escape == "*":
            match = REPEAT_BYTE.match(body, index)
            if not match:
                raise ValueError("expected a repeat count and hexadecimal byte after \\*")
            digits = match[1].lstrip("0")
            if len(digits) > 7:
                raise ValueError("repeated byte literal exceeds 1 MiB")
            count = int(digits or "0")
            if len(data) + count > MAX_REPEAT_LITERAL:
                raise ValueError("repeated byte literal exceeds 1 MiB")
            data.extend(bytes((int(match[2], 16),)) * count)
            index = match.end()
            repeated = True
        elif dense and escape == "z":
            match = DENSE_BYTES.match(body, index)
            if match is None or len(match[1]) % 4 == 1:
                raise ValueError("expected unpadded base64 followed by ;")
            if len(match[1]) * 3 // 4 > MAX_REPEAT_LITERAL:
                raise ValueError("base64 byte block exceeds 1 MiB")
            encoded = match[1].encode("ascii")
            decoded = b64decode(encoded + b"=" * (-len(encoded) % 4), validate=True)
            if b64encode(decoded).rstrip(b"=") != encoded:
                raise ValueError("nonzero base64 padding bits")
            data.extend(decoded)
            index = match.end()
        elif fragments and escape in fragments:
            data.extend(fragments[escape])
        elif rust and escape == "'":
            data.append(39)
        elif rust and escape == "\n":
            while index < len(body) and body[index] in " \t\n\r":
                index += 1
        elif escape in BYTE_ESCAPES:
            data.append(BYTE_ESCAPES[escape])
        else:
            raise ValueError("invalid escape in byte literal")
    if repeated and len(data) > MAX_REPEAT_LITERAL:
        raise ValueError("repeated byte literal exceeds 1 MiB")
    return bytes(data)


def quote_bytes(data, *, ascii_only=False, compact_runs=False):
    if compact_runs and len(data) <= MAX_REPEAT_LITERAL:
        parts = []
        start = 0
        for match in BYTE_RUN.finditer(data):
            parts.append(quote_bytes(data[start:match.start()], ascii_only=ascii_only)[1:-1])
            parts.append(f"\\*{match.end() - match.start()}:{match[1].hex()}")
            start = match.end()
        if parts:
            parts.append(quote_bytes(data[start:], ascii_only=ascii_only)[1:-1])
            return '"' + "".join(parts) + '"'
    parts = []
    for char in data.decode("ascii" if ascii_only else "utf-8", errors="surrogateescape"):
        value = ord(char)
        if value in BYTE_SPELLINGS:
            parts.append(BYTE_SPELLINGS[value])
        elif char.isprintable():
            parts.append(char)
        else:
            parts.extend(f"\\x{byte:02x}" for byte in char.encode("utf-8", errors="surrogateescape"))
    return '"' + "".join(parts) + '"'


TOKEN = re.compile(
    r'b"' + BYTE_BODY + r'"|'
    + DECIMAL.pattern + r"(?:f64)?|"
    r"\s+|\#[^\n]*|0[xX][0-9a-fA-F]+|[0-9]+|[A-Za-z_][A-Za-z_0-9]*"
    r"|<<=|>>=|[+*/%&|^\-]=|==|!=|<=|>=|<<|>>|&&|\|\||~>|[(){}\[\];,=+*/%&|^\-<>!?~@:$]"
)
LEVELS = ("||", "&&", "|", "^", "&", "== !=", "< <= > >=", "<< >>", "+ -", "* / %")
PREC = {op: level for level, ops in enumerate(LEVELS, 1) for op in ops.split()}
ASSIGN = {"=", "+=", "-=", "*=", "/=", "%=", "<<=", ">>=", "&=", "^=", "|="}
SCALAR_INTRINSICS = {"pop": 1, "clz64": 1, "ctz64": 1, "rol": 2, "sar": 2, "sdiv": 2, "srem": 2, "select": 3}
TEXT_PREDICATES = {"str_equal", "str_different", "str_has_prefix", "str_has_suffix"}
STRING_OPERATIONS = {"string_copy": 1, "string_join": 2, "string_freeze": 1, "string_into_bytes": 1}
SIGNED_OPERATORS = {"/": "i64_div", "%": "i64_rem", ">>": "i64_sar", "<": "i64_lt", "<=": "i64_le",
                    ">": "i64_gt", ">=": "i64_ge"}
SIGNED_COMPARISONS = {"<", "<=", ">", ">="}
SIGNED_CASTS = {"signed_bits": 1, "unsigned_bits": 1}
SIGNED_OPERATIONS = dict.fromkeys(SIGNED_OPERATORS.values(), 2) | SIGNED_CASTS
NARROW_WIDTHS = {"u8": 8, "u16": 16, "u32": 32}
NARROW_SIGNED_WIDTHS = {"i8": 8, "i16": 16, "i32": 32}
INTEGER_WIDTHS = NARROW_WIDTHS | NARROW_SIGNED_WIDTHS
NARROW_BINARY = {"+": "add", "-": "sub", "*": "mul", "/": "div", "%": "rem", "<<": "shl",
                 ">>": "shr", "&": "and", "|": "or", "^": "xor"}
NARROW_SIGNED_BINARY = NARROW_BINARY | {">>": "sar", "<": "lt", "<=": "le", ">": "gt", ">=": "ge"}
NARROW_UNARY = {"-": "neg", "~": "not"}
NARROW_OPERATORS = {(width, op, count): f"{width}_{suffix}" for width in INTEGER_WIDTHS
                    for count, operators in ((1, NARROW_UNARY),
                                             (2, NARROW_SIGNED_BINARY if width in NARROW_SIGNED_WIDTHS else NARROW_BINARY))
                    for op, suffix in operators.items()}
NARROW_OPERATIONS = ({name: key[2] for key, name in NARROW_OPERATORS.items()}
                     | dict.fromkeys((*INTEGER_WIDTHS, "widen", "signed_widen"), 1))
NARROW_SIGNED_OPERATIONS = {name for name in NARROW_OPERATIONS if name.split("_", 1)[0] in NARROW_SIGNED_WIDTHS}
NARROW_SIGNED_OPERATIONS.add("signed_widen")
FIXED_INTEGERS = {"i64", *INTEGER_WIDTHS}
FIXED_SCALARS = FIXED_INTEGERS | FLOAT_TYPES.keys()
BIG_ENDIAN_LOADS = {"load16be": 2, "load32be": 4, "load64be": 8}
BIG_ENDIAN_STORES = {"store16be": 2, "store32be": 4, "store64be": 8}
WORD_LOADS = {"load16": 2, "load32": 4, "load64": 8} | BIG_ENDIAN_LOADS
WORD_STORES = {"store16": 2, "store32": 4, "store64": 8} | BIG_ENDIAN_STORES
ELEMENT_LOADS = {f"_element{width * 8}": width for width in (2, 4, 8)}
ELEMENT_STORES = {f"_set_element{width * 8}": width for width in (1, 2, 4, 8)}
MEMORY_LOADS = WORD_LOADS | ELEMENT_LOADS
MEMORY_STORES = WORD_STORES | ELEMENT_STORES
ARRAY_WIDTHS = INTEGER_WIDTHS | FLOAT_TYPES | {"u64": 64, "i64": 64, "char": 32, "bool": 8}
ARRAY_SHIFTS = {kind: (width // 8).bit_length() - 1 for kind, width in ARRAY_WIDTHS.items()}
ARRAY_VIEWS = {prefix + kind: (kind, prefix == "m") for kind in ARRAY_WIDTHS for prefix in ("a", "m")}
SHARED_ARRAYS = {"a" + kind for kind in ARRAY_WIDTHS}
ARRAY_OWNERS = {"o" + kind: (kind, True) for kind in ARRAY_WIDTHS}
VECTOR_TYPES = {"v" + kind: kind for kind in ARRAY_WIDTHS}
VECTOR_NEW = "vector_new"
VECTOR_PUSH = "vector_push"
VECTOR_TRUNCATE = "vector_truncate"
VECTOR_EXTEND = "vector_extend"
VECTOR_CALLS = {VECTOR_NEW: 1, VECTOR_PUSH: 2, VECTOR_TRUNCATE: 2, VECTOR_EXTEND: 2}
ARRAY_PARAMS = ARRAY_VIEWS | ARRAY_OWNERS
ARRAY_LOANS = {"l" + kind: (kind, False) for kind in ARRAY_WIDTHS}
ARRAY_ACCESS = ARRAY_PARAMS | ARRAY_LOANS
OWNED_TYPES = {"owner", "String"} | ARRAY_OWNERS.keys() | VECTOR_TYPES.keys()
ALLOCATIONS = {"alloc", "array_alloc", "array_clone", "record_new"}
ARRAY_CODES = dict(zip("UYKQIEHJFDCB", ("u64", "u8", "u16", "u32", "i64", "i8", "i16", "i32",
                                          "f32", "f64", "char", "bool")))
ARRAY_VIEW_OPTIONS = {"qa" + code: "a" + element for code, element in ARRAY_CODES.items()}
ARRAY_RANGE = "array_range"
RECORD_MODES = "pwg"
ARRAY_EDITS = {"array_resize": 2, "array_splice": 4}
ARRAY_SPLICE_COPY = "array_splice_copy"
ARRAY_INT = re.compile(r"-?(?:0[xX][0-9a-fA-F]+|[0-9]+)\Z")
UTF8_DECODERS = {"utf8_char": "qC", "utf8_packed_char": "option"}
TEXT_VIEW_OPTIONS = {"try_str": 1, "str_range": 3, "str_strip_prefix": 2, "str_strip_suffix": 2}
INTRINSICS = (SCALAR_INTRINSICS | dict.fromkeys(("char", "try_char", "ord", "str", "bytes_of", "bool", "bool_to_u64",
                                               "str_byte_len"), 1) | dict.fromkeys(TEXT_PREDICATES, 2)
              | STRING_OPERATIONS | SIGNED_OPERATIONS | NARROW_OPERATIONS | FLOAT_OPERATIONS
              | dict.fromkeys(WORD_LOADS, 2) | dict.fromkeys(UTF8_DECODERS, 2)
              | TEXT_VIEW_OPTIONS | ARRAY_EDITS | VECTOR_CALLS | {ARRAY_SPLICE_COPY: 4, ARRAY_RANGE: 3})
VARIANTS = {"I": ("result", True), "F": ("result", False),
            "H": ("option", True), "J": ("option", False)}
SUM_TYPES = {"result", "option"}
VIEW_OPTIONS = {"qV", "qW"} | ARRAY_VIEW_OPTIONS.keys()
TAG_LAYOUTS = {
    "option": ("option", "u64", ""),
    "result": ("result", "u64", "u64"),
    "qV": ("option", "bytes", ""),
    "qW": ("option", "str", ""),
    **{tag: ("option", payload, "") for tag, payload in ARRAY_VIEW_OPTIONS.items()},
    **{"q" + code: ("option", scalar, "") for code, scalar in ARRAY_CODES.items() if code != "U"},
    **{"r" + ok + err: ("result", ARRAY_CODES[ok], ARRAY_CODES[err])
       for ok in ARRAY_CODES for err in ARRAY_CODES if (ok, err) != ("U", "U")},
}
TYPED_TAGS = TAG_LAYOUTS.keys() - SUM_TYPES
OPTION_PAYLOADS = {ok: tag for tag, (family, ok, _) in TAG_LAYOUTS.items() if family == "option"}
BULK = {"fill": 1, "copy": 1, "slide": 3} | dict.fromkeys(WORD_STORES, 2)
CLASSIC_BULK = {"f": "fill", "c": "copy", "m": "slide", "2": "store16", "4": "store32", "8": "store64",
                "H": "store16be", "W": "store32be", "D": "store64be"}
JUMPS = {"break", "continue"}
LOOPS = {"for", "while", "repeat"}
CLASSIC_JUMPS = {"b": "break", "n": "continue"}


class H0Error(ValueError):
    pass


class SourceError(H0Error):
    def __init__(self, message, path, row, col, *, code=None, edit=None):
        super().__init__(f"{path}:{row}:{col}: {message}")
        self.message = message
        self.path = path
        self.location = row, col
        self.code = code
        self.edit = edit


def integer_literal(node):
    if node.kind == "num":
        return node.args[0]
    if node.kind == "un" and node.args[0] == "-" and node.args[1].kind == "num":
        return -node.args[1].args[0]
    return None


def fits_i64_literal(node):
    value = integer_literal(node)
    return value is not None and -(1 << 63) <= value < 1 << 63


def fits_narrow_literal(node, width):
    value = integer_literal(node)
    if value is None:
        return False
    if width in NARROW_SIGNED_WIDTHS:
        limit = 1 << (NARROW_SIGNED_WIDTHS[width] - 1)
        return -limit <= value < limit
    return 0 <= value < 1 << NARROW_WIDTHS[width]


@lru_cache(maxsize=512)
def record_layout(kind):
    if len(kind) < 2 or kind[0] not in RECORD_MODES or any(code not in ARRAY_CODES for code in kind[1:]):
        return ()
    fields = []
    offset = 0
    for code in kind[1:]:
        element = ARRAY_CODES[code]
        fields.append((element, offset))
        offset += ARRAY_WIDTHS[element] // 8
    return tuple(fields)


def record_size(shape):
    last, offset = record_layout(shape)[-1]
    return offset + ARRAY_WIDTHS[last] // 8


def owned_record(kind):
    return bool(kind and kind.startswith("g") and record_layout(kind))


def owned_type(kind):
    return kind in OWNED_TYPES or owned_record(kind)


@dataclass(frozen=True, slots=True)
class Node:
    kind: str
    args: tuple
    pos: int
    byte_params: tuple = ()
    mut_params: tuple = ()
    owner_params: tuple = ()
    owner_result: bool = False
    internal: bool = False
    tag_result: str = ""
    tag_params: tuple = ()
    element_type: str = ""
    field_offset: int = 0

    @property
    def owns_signature(self):
        return bool(self.owner_params or self.owner_result)

    @property
    def tagged_signature(self):
        return bool(self.tag_params or self.tag_result)


class Parser:
    def __init__(self, source, path):
        self.path = path
        self.lines = [0, *(match.end() for match in re.finditer("\n", source))]
        self.tokens = []
        self.index = 0
        pos = 0
        while pos < len(source):
            match = TOKEN.match(source, pos)
            if not match:
                self.fail(f"unexpected character {source[pos]!r}", pos)
            token = match[0]
            if not (token[0].isspace() or token.startswith("#")):
                self.tokens.append((token, pos))
            pos = match.end()
        self.tokens.append(("", pos))

    def fail(self, message, pos=None):
        if pos is None:
            pos = self.tokens[self.index][1]
        line = bisect_right(self.lines, pos)
        col = pos - self.lines[line - 1] + 1
        raise SourceError(message, self.path, line, col)

    @property
    def token(self):
        return self.tokens[self.index][0]

    def take(self):
        if not self.token:
            self.fail("unexpected end of input")
        result = self.tokens[self.index]
        self.index += 1
        return result

    def eat(self, token):
        if self.token == token:
            self.take()
            return True
        return False

    def expect(self, token):
        if not self.eat(token):
            self.fail(f"expected {token!r}, got {self.token or 'end of input'!r}")

    def name(self):
        token, pos = self.take()
        if not NAME.fullmatch(token):
            self.fail("expected identifier", pos)
        return token

    def args(self, item):
        self.expect("(")
        items = []
        if self.token != ")":
            items.append(item())
            while self.eat(","):
                items.append(item())
        self.expect(")")
        return tuple(items)

    def parameter(self):
        name = self.name()
        kind = "u64"
        if self.eat(":"):
            kind, pos = self.take()
            if (kind not in {"b", "m", "o", "r", "q", "char", "str", "bool", "String"}
                    | FIXED_SCALARS | ARRAY_PARAMS.keys() | VECTOR_TYPES.keys() | TYPED_TAGS
                    and not record_layout(kind)):
                self.fail("unknown parameter type", pos)
        return name, kind

    def scalar_literal(self, kind, pos):
        self.expect("(")
        items = []
        if self.token != ")":
            while True:
                sign = "-" if self.eat("-") else ""
                items.append(sign + self.take()[0])
                if not self.eat(","):
                    break
        self.expect(")")
        try:
            if owned_record(kind):
                payload = encode_record_literal(kind, items) if items else ""
                return Node("record_new", (kind, payload), pos)
            if record_layout(kind):
                return Node("record_literal", (kind, encode_record_literal(kind, items)), pos)
            return Node("array_literal", (kind, encode_array_literal(kind, items)), pos)
        except ValueError as error:
            self.fail(str(error), pos)

    def parse(self):
        functions = []
        while self.token:
            pos = self.tokens[self.index][1]
            external = self.eat("+")
            internal = False if external else self.eat("-")
            name = self.name()
            parameters = self.args(self.parameter)
            params = tuple(p for p, _ in parameters)
            spans = tuple(i for i, (_, kind) in enumerate(parameters) if kind in {"b", "m"})
            mutable = tuple(i for i, (_, kind) in enumerate(parameters) if kind == "m")
            owners = tuple(i for i, (_, kind) in enumerate(parameters) if kind == "o")
            types = {"r": "result", "q": "option", "char": "char", "str": "str", "bool": "bool",
                     "String": "String"} | {kind: kind for kind in FIXED_SCALARS | ARRAY_OWNERS.keys() | VECTOR_TYPES.keys() | SHARED_ARRAYS | TYPED_TAGS}
            tags = tuple((i, types.get(kind, kind)) for i, (_, kind) in enumerate(parameters)
                         if kind in types or kind in ARRAY_PARAMS or record_layout(kind))
            result = self.take()[0] if self.eat(":") else ""
            if result and result != "o" and result not in types and not owned_record(result):
                self.fail("unknown result type", pos)
            if external:
                self.expect(";")
                body = ()
            else:
                body = self.block()
            functions.append(Node("extern" if external else "fn", (name, params, body), pos, spans, mutable,
                                  owners, result == "o", internal, result if owned_record(result) else types.get(result, ""), tags))
        if not functions:
            self.fail("expected a function")
        return validate(functions, self.fail)

    def block(self):
        self.expect("{")
        statements = []
        while self.token != "}":
            statement = self.statement()
            statements.append(statement)
            if statement.kind in {"set", "ret", "store", "do", "trybind", *BULK, *JUMPS} and self.token != "}":
                self.expect(";")
            else:
                self.eat(";")
        self.expect("}")
        return tuple(statements)

    def statement(self):
        token, pos = self.take()
        if token == "^":
            return Node("ret", (self.expr(),), pos)
        if token == "!":
            return Node("do", (self.expr(),), pos)
        if token == "%":
            name = self.name()
            self.expect(":")
            return Node("trybind", (name, self.expr()), pos)
        if token == "$":
            kind, at = self.take()
            if kind in CLASSIC_JUMPS:
                self.expect(",")
                depth, origin = self.take()
                if not re.fullmatch(r"[0-9]{1,5}", depth) or int(depth) > 65535:
                    self.fail("expected a loop depth from 0 to 65535", origin)
                return Node(CLASSIC_JUMPS[kind], (int(depth),), pos)
            if kind in CLASSIC_BULK:
                operation = CLASSIC_BULK[kind]
                self.expect(",")
                target = self.name()
                operands = []
                for _ in range(BULK[operation]):
                    self.expect(",")
                    operands.append(self.expr())
                return Node(operation, (target, *operands), pos)
            if kind not in {"r", "q"}:
                self.fail("expected r or q match", at)
            self.expect(",")
            value = self.expr()
            self.expect(",")
            yes = self.name()
            no = ""
            if kind == "r":
                self.expect(",")
                no = self.name()
            yes_body = self.block()
            self.expect(":")
            return Node("match", ("result" if kind == "r" else "option", value, yes, yes_body,
                                  no, self.block()), pos)
        if token == ":":
            source = self.name()
            if self.eat("@"):
                shape, source = source, self.name()
                self.expect(",")
                row = self.name()
                self.expect(":")
                index = self.expr()
                return Node("record_edit", (source, shape, index, row, self.block()), pos)
            self.expect(",")
            left = self.name()
            self.expect(",")
            right = self.name()
            self.expect(":")
            return Node("split", (source, self.expr(), left, right, self.block()), pos)
        if token == "?":
            test = self.expr()
            yes = self.block()
            no = ()
            if self.token == ":" and self.tokens[self.index + 1][0] == "{":
                self.take()
                no = self.block()
            return Node("if", (test, yes, no), pos)
        if token == "@":
            name = self.name()
            self.expect(":")
            return Node("for", (name, self.expr(), self.block()), pos)
        if token in {"~", "~>"}:
            return Node("while" if token == "~" else "repeat", (self.expr(), self.block()), pos)
        if NAME.fullmatch(token):
            if self.eat("["):
                index = self.expr()
                self.expect("]")
                self.expect("=")
                return Node("store", (token, index, self.expr()), pos)
            op, op_pos = self.take()
            if op not in ASSIGN:
                self.fail("expected assignment operator", op_pos)
            return Node("set", (token, op, self.expr()), pos)
        self.fail(f"unexpected statement {token!r}", pos)

    def expr(self, minimum=1):
        token, pos = self.take()
        if token in "-!~":
            result = Node("un", (token, self.expr(11)), pos)
        elif token == ":":
            constructor, at = self.take()
            if constructor.startswith("a") and constructor[1:] in ARRAY_WIDTHS:
                result = self.scalar_literal(constructor[1:], pos)
            elif record_layout(constructor) and constructor[0] in "pg":
                if constructor.startswith("p") and self.eat("@"):
                    self.expect("(")
                    view = self.expr()
                    self.expect(",")
                    result = Node("record_at", (constructor, view, self.expr()), pos)
                    self.expect(")")
                else:
                    result = self.scalar_literal(constructor, pos)
            elif constructor in ARRAY_OWNERS:
                self.expect("(")
                result = Node("array_alloc", (constructor[1:], self.expr()), pos)
                self.expect(")")
            elif constructor not in VARIANTS and not (constructor[:-1] in TYPED_TAGS and constructor[-1] in VARIANTS):
                self.fail("unknown tagged constructor", at)
            else:
                tag, constructor = constructor[:-1], constructor[-1]
                value = ()
                if constructor != "J":
                    self.expect("(")
                    value = (self.expr(),)
                    self.expect(")")
                result = Node("typed_variant", (tag, constructor, value), pos) if tag else Node("variant", (constructor, value), pos)
        elif token == "[":
            result = Node("alloc", (self.expr(),), pos)
            self.expect("]")
        elif token == "&":
            result = Node("move", (self.name(),), pos)
        elif token == "(":
            result = self.expr()
            self.expect(")")
        elif token.startswith('b"'):
            try:
                result = Node("bytes", (decode_bytes(token[2:-1], repeat=True).hex(),), pos)
            except ValueError as error:
                self.fail(str(error), pos)
        elif DECIMAL.fullmatch(token.removesuffix("f64")):
            kind = "f64" if token.endswith("f64") else "f32"
            try:
                bits = decimal_bits(token.removesuffix("f64"), FLOAT_TYPES[kind])
            except ValueError as error:
                self.fail(str(error), pos)
            number = Node("num", (bits,), pos)
            result = Node("call", (f"{kind}_literal", (number,)), pos)
        elif token[0].isdigit():
            is_hex = token.lower().startswith("0x")
            digits = (token[2:] if is_hex else token).lstrip("0") or "0"
            if len(digits) > (16 if is_hex else 20):
                self.fail("literal exceeds u64", pos)
            value = int(digits, 16 if is_hex else 10)
            if value > MAX:
                self.fail("literal exceeds u64", pos)
            result = Node("num", (value,), pos)
        elif NAME.fullmatch(token):
            if self.token == "(":
                result = Node("call", (token, self.args(self.expr)), pos)
            else:
                result = Node("var", (token,), pos)
        else:
            self.fail(f"unexpected expression {token!r}", pos)
        while minimum <= 12 and self.eat("["):
            if self.eat("]"):
                result = Node("len", (result,), pos)
            else:
                index = self.expr()
                if self.eat(":"):
                    result = (Node("tail", (result, index), pos) if self.token == "]"
                              else Node("slice", (result, index, self.expr()), pos))
                else:
                    result = Node("load", (result, index), pos)
                self.expect("]")
        while PREC.get(self.token, 0) >= minimum:
            op, op_pos = self.take()
            right = self.expr(PREC[op] + 1)
            result = Node("bin", (op, result, right), op_pos)
        return result


def moved_names(node):
    if isinstance(node, Node):
        if node.kind == "move":
            yield node.args[0]
        else:
            yield from moved_names(node.args)
    elif isinstance(node, tuple):
        for child in node:
            yield from moved_names(child)


def replaces_owner(node):
    if node.kind != "set":
        return False
    name, op, rhs = node.args
    return op == "=" and rhs.kind == "call" and name in moved_names(rhs)


def validate(functions, fail, *, allow_byte_array_coercion=True, redundant_widen=None):
    from h0_guard import PROTECT, guarded_callbacks, guarded_scope

    functions = tuple(functions)
    guards = guarded_callbacks(functions, fail)
    guarded_scope(functions, guards, fail)
    signatures = {name: ("u64",) * arity for name, arity in INTRINSICS.items()}
    signatures["ord"] = ("char",)
    signatures["str"] = ("bytes",)
    signatures["bytes_of"] = ("str",)
    signatures["bool_to_u64"] = ("bool",)
    signatures["str_byte_len"] = ("str",)
    signatures["str_range"] = ("str", "u64", "u64")
    signatures["try_str"] = ("bytes",)
    signatures.update(dict.fromkeys(("str_strip_prefix", "str_strip_suffix"), ("str", "str")))
    signatures.update(dict.fromkeys(TEXT_PREDICATES, ("str", "str")))
    signatures.update(string_copy=("str",), string_join=("str", "str"), string_freeze=("owner",),
                      string_into_bytes=("String",))
    signatures.update(dict.fromkeys(SIGNED_OPERATORS.values(), ("i64", "i64")))
    signatures.update(unsigned_bits=("i64",), i64_sar=("i64", "u64"))
    signatures.update(dict.fromkeys(NARROW_WIDTHS, ("unsigned",)))
    signatures.update(dict.fromkeys(NARROW_SIGNED_WIDTHS, ("integer",)))
    signatures["widen"] = ("narrow",)
    signatures["signed_widen"] = ("signed_narrow",)
    signatures.update((name, (width,) if count == 1 else (width, "u64" if op in {"<<", ">>"} else width))
                      for (width, op, count), name in NARROW_OPERATORS.items())
    signatures.update((name, (name[:3], name[:3])) for name in FLOAT_BINARY)
    signatures.update((name, (source,)) for name, (source, _) in FLOAT_CASTS.items())
    signatures.update(dict.fromkeys(WORD_LOADS, ("bytes", "u64")))
    signatures.update(dict.fromkeys(UTF8_DECODERS, ("bytes", "u64")))
    for kind in FLOAT_TYPES:
        signatures.update({f"{kind}_bits": (kind,), f"{kind}_neg": (kind,), f"{kind}_from_bits": ("unsigned",)})
    results = {"char": "char", "try_char": "qC", "str": "str", "bytes_of": "bytes", "bool": "bool"} | dict.fromkeys(TEXT_PREDICATES, "bool")
    results.update(string_copy="String", string_join="String", string_freeze="String", string_into_bytes="owner")
    results.update(dict.fromkeys(TEXT_VIEW_OPTIONS, "qW"))
    results.update((name, "bool" if op in SIGNED_COMPARISONS else "i64") for op, name in SIGNED_OPERATORS.items())
    results["signed_bits"] = "i64"
    results.update((width, width) for width in INTEGER_WIDTHS)
    results.update((name, "bool" if op in SIGNED_COMPARISONS else width)
                   for (width, op, _), name in NARROW_OPERATORS.items())
    results["signed_widen"] = "i64"
    results.update((name, "bool" if op in FLOAT_COMPARE else name[:3]) for name, op in FLOAT_BINARY.items())
    results.update((name, target) for name, (_, target) in FLOAT_CASTS.items())
    results.update((name, f"u{8 * width}") for name, width in WORD_LOADS.items())
    results.update(UTF8_DECODERS)
    for kind in FLOAT_TYPES:
        results.update({f"{kind}_literal": kind, f"{kind}_from_bits": kind, f"{kind}_neg": kind,
                        f"{kind}_bits": f"u{FLOAT_TYPES[kind]}"})
    mutable_views = {"mut", *(kind for kind, (_, mutable) in ARRAY_VIEWS.items() if mutable)}
    loan_types = OWNED_TYPES | mutable_views | {"loan"} | ARRAY_LOANS.keys()
    readable_types = {
        "bytes": {"owner", "loan", "mut"},
        "view": {"bytes", "owner", "loan", "mut", "str", "String"},
        "read_str": {"str", "String"},
        "mut": {"owner"},
        "unsigned": {"u64", *NARROW_WIDTHS},
        "integer": {"u64", *FIXED_INTEGERS},
        "narrow": NARROW_WIDTHS,
        "signed_narrow": NARROW_SIGNED_WIDTHS,
    }
    for kind, (element, mutable) in ARRAY_VIEWS.items():
        readable = {"o" + element}
        if not mutable:
            readable.update(("m" + element, "l" + element))
        if allow_byte_array_coercion:
            readable.update({"mut", "owner"} if mutable else {"bytes", "owner", "loan", "mut"})
        readable_types[kind] = readable
    resolved = {}

    def mutable_parameter(kind):
        return kind in mutable_views or (kind.startswith("w") and bool(record_layout(kind)))

    def record_field(node, layout):
        if node.kind != "num" or node.args[0] >= len(layout):
            fail("record field must be a constant index within its layout", node.pos)
        return layout[node.args[0]]
    for function in functions:
        name, params, _ = function.args
        if name in signatures or name in ELEMENT_LOADS:
            fail(f"duplicate or reserved function {name!r}", function.pos)
        if len(set(params)) != len(params):
            fail("duplicate parameter", function.pos)
        if function.owns_signature and (name == "main" or function.kind == "extern"):
            fail("owned signatures require a named internal function", function.pos)
        if name == "main" and function.internal:
            fail("program entry cannot be private", function.pos)
        if (function.tagged_signature and (function.kind == "extern"
                or name == "main" and (function.tag_result
                    or any(ty not in ARRAY_VIEWS and (not record_layout(ty) or owned_record(ty))
                           for _, ty in function.tag_params)))):
            fail("tagged signatures require a named function in the unit", function.pos)
        tags = dict(function.tag_params)
        signatures[name] = tuple("owner" if i in function.owner_params else "mut" if i in function.mut_params
                                 else "bytes" if i in function.byte_params else tags.get(i, "u64")
                                 for i in range(len(params)))
        results[name] = "owner" if function.owner_result else (function.tag_result or "u64")

    def references(node, name):
        if isinstance(node, Node):
            if node.kind in {"var", "move"}:
                return node.args[0] == name
            return references(node.args, name)
        return isinstance(node, tuple) and any(references(child, name) for child in node)

    def view_root(node):
        while True:
            if node.kind in {"slice", "tail", "array_slice", "array_tail", "record_bytes"}:
                node = node.args[0]
            elif node.kind == "call" and node.args[0] == "bytes_of":
                node = node.args[1][0]
            else:
                break
        return node.args[0]

    def consume(node, scope, protected, expected=None, *, nested=False):
        if node.kind == "alloc":
            expect(node.args[0], scope)
            ty = "owner"
        elif node.kind == "record_new":
            ty = node.args[0]
        elif node.kind in {"array_alloc", "array_clone"}:
            element, operand = node.args
            actual = expression(operand, scope)
            if actual in {mode + element for mode in "amol"}:
                resolved[id(node)] = replace(node, kind="array_clone")
            elif node.kind == "array_clone" or actual != "u64":
                fail(f"expected a u64 count or {element} array", operand.pos)
            ty = "o" + element
        elif node.kind == "move":
            name = node.args[0]
            ty = expression(Node("var", (name,), node.pos), scope)
            if not owned_type(ty):
                fail("move needs an owned byte buffer, String, array, vector or record", node.pos)
            if name in protected:
                fail("cannot move an outer owner inside a repeated block", node.pos)
            scope[name] = "moved"
        else:
            ty = expression(node, scope, effects=protected, nested_owner=nested)
        if expected is not None and ty != expected:
            message = ("expected an owned String" if expected == "String" else
                       f"expected an owned {expected[1:]} array" if expected in ARRAY_OWNERS else
                       f"expected an owned {expected[1:]} vector" if expected in VECTOR_TYPES else
                       f"expected an owned record with layout {expected[1:]}" if owned_record(expected) else
                       "expected an owned byte buffer")
            fail(message, node.pos)
        return ty

    def expression(node, scope, effects=None, *, nested_owner=False, expected_tag=None):
        a = node.args
        if node.kind == "var":
            if a[0] not in scope:
                fail(f"unknown variable {a[0]!r}", node.pos)
            ty = scope[a[0]]
            if ty == "mutex":
                fail("protected buffer is only accessible through a guarded call", node.pos)
            if ty == "moved":
                fail(f"buffer {a[0]!r} was moved", node.pos)
            if ty == "suspended":
                fail(f"cannot access {a[0]!r} while its split views are live", node.pos)
            if ty == "record_suspended":
                fail(f"cannot access {a[0]!r} while its record row is borrowed", node.pos)
            return ty
        if node.kind == "record_bytes" or (node.kind == "call" and a[0] == "bytes_of"):
            operands = a if node.kind == "record_bytes" else a[1]
            if len(operands) != 1:
                fail("bytes_of expects 1 argument", node.pos)
            view, = operands
            actual = expression(view, scope)
            if record_layout(actual):
                resolved[id(node)] = replace(node, kind="record_bytes", args=(view,), element_type=actual)
                return "bytes" if actual.startswith("p") else "loan"
            if node.kind == "record_bytes":
                fail("expected a record view", view.pos)
            require_type(view, actual, "read_str")
            return "loan" if actual == "String" else "bytes"
        if node.kind == "call":
            if a[0] == PROTECT:
                fail("mutex protection must immediately follow a fresh byte allocation", node.pos)
            if a[0] in guards:
                name, args = a
                if len(args) != len(signatures[name]):
                    fail("guarded call has the wrong number of arguments", node.pos)
                first = args[0]
                if first.kind != "var" or scope.get(first.args[0]) != "mutex":
                    fail("guarded call requires a protected buffer", first.pos)
                if effects is None:
                    fail("guarded call must be a statement or the entire assignment or return", node.pos)
                for arg in args[1:]:
                    expect(arg, scope)
                return "u64"
            name, args = a
            if name not in signatures:
                fail(f"unknown function {name!r}", node.pos)
            expected = signatures[name]
            if len(args) != len(expected):
                fail(f"{name} expects {len(expected)} arguments", node.pos)
            if name == VECTOR_TRUNCATE:
                source, count = args
                if effects is None:
                    fail("vector truncate must be the entire assignment, statement or return", node.pos)
                ty = expression(source, scope)
                if source.kind != "var" or ty not in VECTOR_TYPES:
                    fail("vector truncate needs a named vector", source.pos)
                expect(count, scope)
                resolved[id(node)] = replace(node, element_type=VECTOR_TYPES[ty])
                return "u64"
            if name in {VECTOR_NEW, VECTOR_PUSH, VECTOR_EXTEND}:
                if effects is None:
                    fail("vector operations must be the entire assignment, statement or return", node.pos)
                source = args[0]
                if name == VECTOR_NEW:
                    source_type = expression(source, scope)
                    if source_type not in ARRAY_ACCESS:
                        fail("expected a typed array to create a vector", source.pos)
                    element = ARRAY_ACCESS[source_type][0]
                else:
                    operation = "vector push" if name == VECTOR_PUSH else "vector extend"
                    if source.kind not in {"move", "call"}:
                        fail(f"{operation} needs a moved vector or a fresh owner", source.pos)
                    value = args[1]
                    for owner in moved_names(source):
                        if references(value, owner):
                            fail(f"moved owner {owner!r} is used by another operand of the same call", value.pos)
                    ty = consume(source, scope, effects, nested=True)
                    if ty not in VECTOR_TYPES:
                        fail(f"{operation} needs an owned vector", source.pos)
                    element = VECTOR_TYPES[ty]
                    if name == VECTOR_PUSH:
                        expect(value, scope, element)
                    elif expression(value, scope) not in {mode + element for mode in "amol"}:
                        fail(f"vector extend needs a {element} array", value.pos)
                resolved[id(node)] = replace(node, element_type=element)
                return "v" + element
            if name == ARRAY_RANGE:
                source, start, end = args
                ty = expression(source, scope)
                if ty not in SHARED_ARRAYS:
                    fail("array range needs an immutable typed array view", source.pos)
                expect(start, scope)
                expect(end, scope)
                resolved[id(node)] = replace(node, element_type=ty[1:])
                return OPTION_PAYLOADS[ty]
            if name in ARRAY_EDITS or name == ARRAY_SPLICE_COPY:
                source, *operands = args
                action = name.removeprefix("array_").replace("_", " ")
                if effects is None:
                    fail(f"array {action} must be the entire assignment, statement or return", node.pos)
                if name == ARRAY_SPLICE_COPY:
                    ty = expression(source, scope)
                    if ty not in ARRAY_ACCESS:
                        fail("array splice copy needs a typed array view", source.pos)
                    element = ARRAY_ACCESS[ty][0]
                else:
                    if source.kind not in {"move", "call", *ALLOCATIONS}:
                        fail(f"array {action} needs a moved array or a fresh owner", source.pos)
                    for owner in moved_names(source):
                        for operand in operands:
                            if references(operand, owner):
                                fail(f"moved owner {owner!r} is used by another operand of the same call", operand.pos)
                    ty = consume(source, scope, effects, nested=True)
                    if name == "array_splice" and ty in VECTOR_TYPES:
                        element = VECTOR_TYPES[ty]
                    else:
                        if ty not in ARRAY_OWNERS:
                            fail(f"array {action} needs an owned typed array", source.pos)
                        element = ARRAY_OWNERS[ty][0]
                if name != "array_resize":
                    start, end, replacement = operands
                    expect(start, scope)
                    expect(end, scope)
                    if expression(replacement, scope) not in {mode + element for mode in "amol"}:
                        fail(f"array splice replacement needs a {element} array", replacement.pos)
                else:
                    expect(operands[0], scope)
                vector = ty in VECTOR_TYPES
                resolved[id(node)] = replace(node, element_type=ty if vector else element)
                return ty if vector else "o" + element
            if name == "select":
                condition(args[0], scope)
                if expected_tag is None and args[1].kind == "variant" and args[1].args[0] == "J":
                    alternative = expression(args[2], scope)
                    if alternative in TYPED_TAGS and TAG_LAYOUTS[alternative][0] == "option":
                        expected_tag = alternative
                selected = (expect(args[1], scope, expected_tag) if expected_tag is not None else expression(args[1], scope))
                if (selected in TAG_LAYOUTS or selected in {"bytes", "str"}
                        or selected in ARRAY_VIEWS and not ARRAY_VIEWS[selected][1]
                        or selected.startswith("p") and record_layout(selected)):
                    # Require the same immutable type. A temporary loan must not
                    # acquire the lifetime of the other arm of a selection.
                    actual = expect(args[2], scope, selected)
                    if actual != selected:
                        fail("selection needs two values of the same immutable type", args[2].pos)
                    resolved[id(node)] = replace(node, element_type=selected)
                else:
                    if selected != "char":
                        check_condition(selected, args[1], scalar=True)
                    expect(args[2], scope, selected)
                return selected
            if name in FLOAT_WIDTHS and name.endswith("_literal"):
                width = FLOAT_WIDTHS[name]
                if args[0].kind != "num" or args[0].args[0] >= 1 << width:
                    fail(f"f{width} literal bits must be a {width}-bit constant", args[0].pos)
            if name == "char" and args[0].kind == "num" and not valid_character(args[0].args[0]):
                fail("invalid Unicode scalar value", args[0].pos)
            if name == "str" and args[0].kind == "bytes" and not valid_utf8(args[0].args[0]):
                fail("invalid UTF-8", args[0].pos)
            result = results.get(name, "u64")
            mutating = any(map(mutable_parameter, expected))
            if nested_owner and mutating:
                fail("nested owner pipelines cannot take mutable loans; bind the intermediate result first", node.pos)
            if effects is None and (owned_type(result) or mutating or any(map(owned_type, expected))):
                fail("mutable call must be a statement or the entire assignment or return"
                     if mutating else "ownership call must be a statement or the entire assignment or return", node.pos)
            shared, exclusive = set(), set()
            for i, (arg, ty) in enumerate(zip(args, expected)):
                if owned_type(ty):
                    if arg.kind not in {"move", "call", *ALLOCATIONS}:
                        fail("owned argument requires a move, allocation or owned call result", arg.pos)
                    for owner in moved_names(arg):
                        if any(references(other, owner) for j, other in enumerate(args) if j != i):
                            fail(f"moved owner {owner!r} is used by another operand of the same call", arg.pos)
                    consume(arg, scope, effects, ty, nested=True)
                    continue
                returns_array = result in SHARED_ARRAYS or result in ARRAY_VIEW_OPTIONS
                returns_view = result == "str" or result in VIEW_OPTIONS or returns_array
                actual = expect(arg, scope, "read_str" if ty == "str" and not returns_view else ty,
                                widen_at=node.pos if name == "widen" else None)
                if name in FLOAT_WIDTHS and name.endswith("_from_bits"):
                    candidate = resolved.get(id(arg), arg)
                    if candidate.kind == "call" and candidate.args[0] == "u32" and name == "f32_from_bits":
                        candidate, = candidate.args[1]
                    if candidate.kind == "num":
                        bits = replace(candidate, args=(candidate.args[0] & ((1 << FLOAT_WIDTHS[name]) - 1),))
                        resolved[id(node)] = replace(node, args=(f"{name[:3]}_literal", (bits,)))
                if returns_view and ty == "bytes" and actual != "bytes":
                    fail("a string view requires immutable backing bytes" if result == "str"
                         else "an array view requires immutable backing bytes" if returns_array
                         else "an optional view requires immutable backing bytes", arg.pos)
                if returns_array and ty in SHARED_ARRAYS and actual not in {ty, "bytes"}:
                    fail("a returned array view requires immutable backing", arg.pos)
                if returns_view and ty.startswith("p") and record_layout(ty) and actual not in {ty, "bytes"}:
                    fail("a returned record view requires immutable backing bytes", arg.pos)
                writable = mutable_parameter(ty)
                if writable and arg.kind != "var":
                    fail("mutable argument must name an owner or mutable parameter", arg.pos)
                if actual in loan_types or mutable_parameter(actual) or owned_record(actual):
                    root_name = view_root(arg)
                    if root_name in exclusive or (writable and root_name in shared):
                        fail(f"overlapping borrow of {root_name!r} in one call", arg.pos)
                    (exclusive if writable else shared).add(root_name)
            return result
        elif node.kind == "bytes":
            return "bytes"
        elif node.kind == "array_literal":
            return "a" + a[0]
        elif node.kind == "record_literal":
            return a[0]
        elif node.kind == "record_at":
            shape, view, index = a
            if not shape.startswith("p") or not record_layout(shape):
                fail("expected a shared record layout", node.pos)
            if expression(view, scope) != "bytes":
                fail("record selection requires immutable backing bytes", view.pos)
            expect(index, scope)
            return shape
        elif node.kind in {"len", "load", "slice", "tail", "array_len", "array_load", "array_slice", "array_tail", "record_load"}:
            access = node.kind.removeprefix("array_")
            view = a[0]
            ty = expression(view, scope)
            if layout := record_layout(ty):
                if node.kind == "len":
                    resolved[id(node)] = (Node("num", (len(layout),), node.pos)
                                          if view.kind in {"var", "record_literal"}
                                          else replace(node, element_type=ty))
                    return "u64"
                if node.kind not in {"load", "record_load"}:
                    fail("record views support field access and field count", node.pos)
                element, offset = record_field(a[1], layout)
                resolved[id(node)] = replace(node, kind="record_load", element_type=element, field_offset=offset)
                return element
            if node.kind == "record_load":
                fail("expected a record view", node.pos)
            if ty in VECTOR_TYPES:
                for index in a[1:]:
                    expect(index, scope)
                resolved[id(node)] = replace(node, element_type=ty)
                if access == "len":
                    return "u64"
                element = VECTOR_TYPES[ty]
                return element if access == "load" else "l" + element
            if ty in ARRAY_ACCESS:
                element, _ = ARRAY_ACCESS[ty]
                for index in a[1:]:
                    expect(index, scope)
                resolved[id(node)] = replace(node, kind="array_" + access, element_type=element)
                if access == "len":
                    return "u64"
                if access == "load":
                    return element
                return ty if ty.startswith("a") else "l" + element
            if access != node.kind:
                fail("expected an array view", node.pos)
            if node.kind == "len":
                require_type(view, ty, "view")
                if ty == "str":
                    resolved[id(node)] = replace(node, kind="call", args=("str_byte_len", a))
                return "u64"
            require_type(view, ty, "bytes")
            for index in a[1:]:
                expect(index, scope)
            if node.kind in {"slice", "tail"}:
                return "bytes" if ty == "bytes" else "loan"
        elif node.kind == "un":
            ty = expression(a[1], scope)
            if a[0] == "-" and ty in FLOAT_TYPES:
                resolved[id(node)] = replace(node, kind="call", args=(f"{ty}_neg", (a[1],)))
                return ty
            check_condition(ty, a[1], numeric=a[0] != "!")
            if name := NARROW_OPERATORS.get((ty, a[0], 1)):
                resolved[id(node)] = replace(node, kind="call", args=(name, (a[1],)))
            return "bool" if a[0] == "!" and ty in FIXED_INTEGERS else ty
        elif node.kind == "bin":
            op, left, right = a
            left_type = expression(left, scope)
            if left_type == "u64" and op not in {"<<", ">>"} and integer_literal(left) is not None:
                right_type = expression(right, scope)
                if right_type in FIXED_INTEGERS:
                    expect(left, scope, right_type)
                    left_type = right_type
                elif right_type == "u64":
                    return "u64"
                else:
                    fail("expected a u64 value", right.pos)
            if left_type == "bool" and op in {"==", "!=", "&&", "||"}:
                expect(right, scope, "bool")
                return "bool"
            if left_type in FLOAT_TYPES:
                intrinsic = FLOAT_OPERATORS[left_type].get(op)
                if intrinsic is None:
                    fail(f"{op} is not an {left_type} operator", node.pos)
                expect(right, scope, left_type)
                resolved[id(node)] = replace(node, kind="call", args=(intrinsic, (left, right)))
                return "bool" if op in FLOAT_COMPARE else left_type
            if left_type in {"str", "String"} and op in {"==", "!="}:
                expect(right, scope, "read_str")
                intrinsic = "str_equal" if op == "==" else "str_different"
                resolved[id(node)] = replace(node, kind="call", args=(intrinsic, (left, right)))
                return "bool"
            if left_type in FIXED_INTEGERS:
                expect(right, scope, "u64" if op in {"<<", ">>"} else left_type)
                name = (SIGNED_OPERATORS.get(op) if left_type == "i64"
                        else NARROW_OPERATORS.get((left_type, op, 2)))
                if name:
                    resolved[id(node)] = replace(node, kind="call", args=(name, (left, right)))
                return "bool" if op in SIGNED_COMPARISONS | {"==", "!=", "&&", "||"} else left_type
            if left_type != "u64" and (left_type != "char" or op not in {"==", "!=", "<", "<=", ">", ">="}):
                fail("expected a u64 value", left.pos)
            expect(right, scope, left_type)
        elif node.kind in {"move", *ALLOCATIONS}:
            fail("allocate or move into a fresh owner binding", node.pos)
        elif node.kind in {"variant", "typed_variant"}:
            tag, constructor, payload = a if node.kind == "typed_variant" else (expected_tag, *a)
            family, success = VARIANTS[constructor]
            if tag is None and constructor == "H":
                payload_type = expression(payload[0], scope)
                tag = OPTION_PAYLOADS.get(payload_type)
                if tag is None:
                    fail("Some payload must be a scalar or immutable view", payload[0].pos)
                if tag in TYPED_TAGS:
                    resolved[id(node)] = replace(node, element_type=tag)
                return tag
            tag = family if tag is None else tag
            actual_family, ok, err = TAG_LAYOUTS[tag]
            if actual_family != family:
                fail(f"expected an {'Option' if actual_family == 'option' else 'Result'}", node.pos)
            if payload:
                actual = expect(payload[0], scope, ok if success else err)
                if tag in VIEW_OPTIONS and actual != ok:
                    fail("an optional view requires immutable backing bytes", payload[0].pos)
            if node.kind == "variant" and tag in TYPED_TAGS:
                resolved[id(node)] = replace(node, element_type=tag)
            return tag
        return "u64"

    def expect(node, scope, expected="u64", effects=None, *, widen_at=None):
        if expected in FIXED_INTEGERS and integer_literal(node) is not None:
            fits = fits_i64_literal(node) if expected == "i64" else fits_narrow_literal(node, expected)
            if not fits:
                fail(f"{expected} literal exceeds its integer range", node.pos)
            literal = replace(node)
            cast = "signed_bits" if expected == "i64" else expected
            resolved[id(node)] = replace(node, kind="call", args=(cast, (literal,)))
            return expected
        actual = expression(node, scope, effects, expected_tag=expected if expected in TAG_LAYOUTS else None)
        return require_type(node, actual, expected, widen_at=widen_at)

    def require_type(node, ty, expected, *, widen_at=None):
        if ty != expected and record_layout(expected):
            modes = ({"mut", "owner"} if expected.startswith("w")
                     else {"bytes", "owner", "loan", "mut", "w" + expected[1:]})
            if not owned_record(expected) and (ty in modes or ty == "g" + expected[1:]):
                return ty
        if ty != expected and ty not in readable_types.get(expected, ()):
            if expected == "narrow" and ty == "u64" and node.kind == "load":
                text = "expected a u8, u16 or u32 value for widening. A byte slice read already returns u64"
                if redundant_widen is not None and widen_at is not None:
                    redundant_widen(text, node.pos, widen_at)
                fail(text, node.pos)
            fail({"bytes": "expected a borrowed byte slice", "view": "expected a borrowed byte slice or str",
                  "mut": "expected an exclusive mutable byte buffer",
                  "owner": "expected an owned byte buffer",
                  "u64": "expected a u64 value", "result": "expected a Result", "option": "expected an Option",
                  "char": "expected a char value", "str": "expected a str value",
                  "read_str": "expected a str or String value", "String": "expected an owned String",
                  "bool": "expected a bool value", "unsigned": "expected an unsigned integer",
                  "narrow": "expected a u8, u16 or u32 value"}.get(expected, f"expected an {expected} value"), node.pos)
        return ty

    def check_condition(ty, node, *, numeric=False, scalar=False):
        allowed = {"u64", *FIXED_INTEGERS} if numeric else {"bool", "u64", *FIXED_INTEGERS}
        if ty not in allowed and not (scalar and ty in FLOAT_TYPES):
            fail("expected an integer value" if numeric else "expected a bool or integer value", node.pos)
        return ty

    def condition(node, scope, *, scalar=False):
        return check_condition(expression(node, scope), node, scalar=scalar)

    def block(statements, inherited, result, protected=frozenset(), loops=0):
        scope = inherited.copy()
        returns = False
        previous = None
        for node in statements:
            preceding, previous = previous, node
            if returns:
                fail("unreachable statement", node.pos)
            a = node.args
            if node.kind == "set_pair":
                left, right, first, second = a
                if left == right or scope.get(left) != "u64" or scope.get(right) != "u64":
                    fail("parallel assignments require distinct writable u64 registers", node.pos)
                expect(first, scope, "u64")
                expect(second, scope, "u64")
            elif node.kind == "set":
                name, op, rhs = a
                if rhs.kind in {"move", *ALLOCATIONS}:
                    if op != "=" or name in scope:
                        fail("allocate or move into a fresh owner binding", node.pos)
                    scope[name] = consume(rhs, scope, protected)
                    continue
                if op != "=" and (width := scope.get(name)) in FIXED_SCALARS:
                    operator = op[:-1]
                    expect(rhs, scope, "u64" if operator in {"<<", ">>"} else width)
                    if width in FLOAT_TYPES:
                        intrinsic = FLOAT_OPERATORS[width].get(operator)
                        if intrinsic is None:
                            fail(f"{op} is not an {width} update", node.pos)
                    else:
                        intrinsic = (SIGNED_OPERATORS.get(operator) if width == "i64"
                                     else NARROW_OPERATORS.get((width, operator, 2)))
                    if intrinsic:
                        left = Node("var", (name,), node.pos)
                        compute = Node("call", (intrinsic, (left, rhs)), rhs.pos)
                        resolved[id(node)] = replace(node, args=(name, "=", compute))
                    continue
                existing = scope.get(name)
                replacing = (owned_type(existing) and replaces_owner(node)
                             and (results.get(rhs.args[0]) == existing
                                  or (existing in ARRAY_OWNERS and rhs.args[0] in ARRAY_EDITS)
                                  or (existing in VECTOR_TYPES and rhs.args[0] in {VECTOR_PUSH, VECTOR_EXTEND, "array_splice"})))
                effects = (protected - {name} if replacing else protected) if op == "=" else None
                ty = expression(rhs, scope, effects=effects,
                                expected_tag=existing if existing in TAG_LAYOUTS else None)
                if rhs.kind == "call" and owned_type(ty):
                    if replacing and ty != existing:
                        fail(f"cannot change the type of {name!r}", rhs.pos)
                    if name in scope and (not replacing or scope[name] != "moved"):
                        fail("owned result requires a fresh binding or a move from its replacement target", rhs.pos)
                    scope[name] = ty
                    continue
                if ty in loan_types or mutable_parameter(ty) or owned_record(ty):
                    fail("owner-derived views are temporary; use a move to transfer ownership", rhs.pos)
                if op != "=" and name not in scope:
                    fail(f"unknown variable {name!r}", node.pos)
                if op != "=" and (ty != "u64" or scope[name] != "u64"):
                    fail("compound update requires u64 operands", node.pos)
                if name in scope and scope[name] != ty:
                    fail(f"cannot change the type of {name!r}", node.pos)
                scope[name] = ty
            elif node.kind in {"store", "array_store", "record_store"}:
                name, index, value = a
                ty = expression(Node("var", (name,), node.pos), scope)
                if ty in VECTOR_TYPES and node.kind == "store":
                    expect(index, scope)
                    expect(value, scope, VECTOR_TYPES[ty])
                    resolved[id(node)] = replace(node, element_type=ty)
                    continue
                if layout := record_layout(ty):
                    if not ty.startswith(("w", "g")):
                        fail("record write needs a writable record view", node.pos)
                    element, offset = record_field(index, layout)
                    expect(value, scope, element)
                    resolved[id(node)] = replace(node, kind="record_store", element_type=element, field_offset=offset)
                    continue
                if node.kind == "record_store":
                    fail("expected a writable record view", node.pos)
                if ty in ARRAY_ACCESS:
                    element, mutable = ARRAY_ACCESS[ty]
                    if not mutable:
                        fail("array write needs a mutable array view", node.pos)
                    expect(index, scope)
                    expect(value, scope, element)
                    resolved[id(node)] = replace(node, kind="array_store", element_type=element)
                    continue
                if node.kind == "array_store":
                    fail("expected a mutable array view", node.pos)
                if ty not in {"owner", "mut"}:
                    fail("byte write needs an owned byte buffer or mutable parameter", node.pos)
                expect(index, scope)
                expect(value, scope, "unsigned")
            elif node.kind in BULK:
                name, *operands = a
                expect(Node("var", (name,), node.pos), scope, "mut")
                if node.kind == "copy":
                    expect(operands[0], scope, "bytes")
                    if view_root(operands[0]) == name:
                        fail(f"overlapping borrow of {name!r} in copy; use a slide", node.pos)
                elif node.kind in WORD_STORES:
                    expect(operands[0], scope)
                    expect(operands[1], scope, "unsigned")
                else:
                    for operand in operands:
                        expect(operand, scope)
            elif node.kind == "ret":
                if owned_type(result):
                    if a[0].kind not in {"call", "move", *ALLOCATIONS}:
                        fail("owned return requires a move, allocation or owned call result", a[0].pos)
                    consume(a[0], scope, protected, result)
                elif result in SHARED_ARRAYS:
                    actual = expect(a[0], scope, result, effects=protected)
                    if actual != result:
                        fail("a returned array view requires immutable backing", a[0].pos)
                else:
                    expect(a[0], scope, result, effects=protected)
                returns = True
            elif node.kind in JUMPS:
                if not 0 <= a[0] < loops:
                    fail(f"{node.kind} targets a loop outside the current scope", node.pos)
                returns = True
            elif node.kind == "trybind":
                name, value = a
                if result not in TAG_LAYOUTS or name in scope:
                    fail("propagation requires a tagged return and a fresh binding", node.pos)
                source = expression(value, scope, effects=protected)
                family, ok, err = TAG_LAYOUTS.get(source, ("", "", ""))
                target, _, target_err = TAG_LAYOUTS[result]
                if family != target:
                    require_type(value, source, target)
                if err != target_err:
                    fail("propagation requires the same error type", value.pos)
                if source in VIEW_OPTIONS:
                    resolved[id(node)] = replace(node, element_type=source)
                scope[name] = ok
            elif node.kind == "do":
                if a[0].kind != "call":
                    fail("discard instruction requires a function call", node.pos)
                if a[0].args[0] == PROTECT:
                    args = a[0].args[1]
                    if (PROTECT not in signatures or len(args) != 1 or args[0].kind != "var" or preceding is None
                            or preceding.kind != "set" or preceding.args[0] != args[0].args[0]
                            or preceding.args[2].kind != "alloc" or scope.get(args[0].args[0]) != "owner"):
                        fail("mutex protection must immediately follow a fresh byte allocation", node.pos)
                    scope[args[0].args[0]] = "mutex"
                    continue
                expression(a[0], scope, effects=protected)
            elif node.kind == "if":
                condition(a[0], scope)
                yes_returns, yes = block(a[1], scope, result, protected, loops)
                no_returns, no = block(a[2], scope, result, protected, loops)
                for name in scope:
                    if (not yes_returns and yes[name] == "moved") or (not no_returns and no[name] == "moved"):
                        scope[name] = "moved"
                returns = yes_returns and no_returns
            elif node.kind == "match":
                kind, value, yes_name, yes_body, no_name, no_body = a
                source = expression(value, scope, effects=protected)
                family, ok, err = TAG_LAYOUTS.get(source, ("", "", ""))
                if family != kind:
                    require_type(value, source, kind)
                if source in VIEW_OPTIONS:
                    resolved[id(node)] = replace(node, element_type=source)
                if yes_name in scope or (no_name and no_name in scope):
                    fail("match payload requires a fresh binding", node.pos)
                yes_returns, yes = block(yes_body, scope | {yes_name: ok}, result, protected, loops)
                no_returns, no = block(no_body, (scope | {no_name: err}) if no_name else scope,
                                       result, protected, loops)
                for name in scope:
                    if (not yes_returns and yes[name] == "moved") or (not no_returns and no[name] == "moved"):
                        scope[name] = "moved"
                returns = yes_returns and no_returns
            elif node.kind == "for":
                name, end, body = a
                if name in scope:
                    fail(f"range variable {name!r} already exists", node.pos)
                expect(end, scope)
                block(body, scope | {name: "u64"}, result, protected | scope.keys(), loops + 1)
            elif node.kind == "record_edit":
                source, shape, index, row, body = a
                if not shape.startswith("w") or not record_layout(shape):
                    fail("expected a writable record layout", node.pos)
                if row in scope:
                    fail("record edit requires a fresh row binding", node.pos)
                expect(Node("var", (source,), node.pos), scope, "mut")
                expect(index, scope)
                returns, after = block(body, scope | {source: "record_suspended", row: shape}, result, protected, loops)
                for name in scope:
                    if name != source:
                        scope[name] = after[name]
            elif node.kind in {"split", "array_split"}:
                source, pivot, left, right, body = a
                view = Node("var", (source,), node.pos)
                ty = expression(view, scope)
                if ty in ARRAY_ACCESS:
                    element, mutable = ARRAY_ACCESS[ty]
                    if not mutable:
                        fail("array split needs a mutable array view", node.pos)
                    resolved[id(node)] = replace(node, kind="array_split", element_type=element)
                    split_type = "m" + element
                else:
                    if node.kind == "array_split":
                        fail("expected a mutable array view", node.pos)
                    require_type(view, ty, "mut")
                    split_type = "mut"
                expect(pivot, scope)
                if left == right or left in scope or right in scope:
                    fail("split views require two distinct fresh bindings", node.pos)
                returns, after = block(body, scope | {source: "suspended", left: split_type, right: split_type},
                                       result, protected, loops)
                for name in scope:
                    if name != source:
                        scope[name] = after[name]
            else:
                test, body = a
                condition(test, scope)
                body_returns, _ = block(body, scope, result, protected | scope.keys(), loops + 1)
                if test.kind == "call" and test.args[0] == "bool":
                    test = test.args[1][0]
                returns = test.kind == "num" and test.args[0] != 0 and not any(
                    kind == "break" for kind, _ in loop_transfers(body))
                if node.kind == "repeat" and body_returns and not any(loop_transfers(body)):
                    returns = True
        return returns, scope

    for function in functions:
        name, params, body = function.args
        if function.kind == "fn" and not block(body, dict(zip(params, signatures[name])), results[name])[0]:
            fail(f"{name} must return a value on all paths", function.pos)

    def resolve(value):
        if isinstance(value, tuple):
            return tuple(map(resolve, value))
        if isinstance(value, Node):
            value = resolved.get(id(value), value)
            args = resolve(value.args)
            return value if args == value.args else replace(value, args=args)
        return value

    functions = tuple(functions)
    return resolve(functions) if resolved else functions


def valid_character(value):
    return 0 <= value <= 0x10ffff and not 0xd800 <= value <= 0xdfff


def encode_array_literal(element, items):
    width = ARRAY_WIDTHS[element]
    size = width // 8
    if len(items) * size > MAX_REPEAT_LITERAL:
        raise ValueError("array literal exceeds 1 MiB")
    data = bytearray()
    signed = element.startswith("i")
    mask = (1 << width) - 1
    for item in items:
        negative = item.startswith("-")
        digits = item.removeprefix("-")
        hextype = digits.lower().startswith("0x")
        if element in FLOAT_TYPES and not hextype:
            if not (DECIMAL.fullmatch(digits) or re.fullmatch(r"[0-9]+", digits)):
                raise ValueError(f"invalid {element} array element")
            bits = decimal_bits(digits, width) | (int(negative) << (width - 1))
        else:
            if not ARRAY_INT.fullmatch(item):
                raise ValueError(f"invalid {element} array element")
            digits = (digits[2:] if hextype else digits).lstrip("0") or "0"
            if len(digits) > (16 if hextype else 20):
                raise ValueError(f"{element} array element is outside its range")
            bits = int(digits, 16 if hextype else 10)
            bits = -bits if negative else bits
            lo, hi = (-(1 << (width - 1)), (1 << (width - 1)) - 1) if signed else (0, mask)
            if not lo <= bits <= hi:
                raise ValueError(f"{element} array element is outside its range")
            if (element == "bool" and bits > 1) or (element == "char" and not valid_character(bits)):
                raise ValueError(f"invalid {element} array element")
        data.extend((bits & mask).to_bytes(size, "little"))
    return data.hex()


def array_literal_items(element, payload):
    width = ARRAY_WIDTHS[element]
    size = width // 8
    data = bytes.fromhex(payload)
    for offset in range(0, len(data), size):
        value = int.from_bytes(data[offset:offset + size], "little", signed=element.startswith("i"))
        if element in FLOAT_TYPES:
            sign = 1 << (width - 1)
            decimal = short_decimal(value & (sign - 1), width)
            yield hex(value) if decimal is None else ("-" if value & sign else "") + decimal.removesuffix(".0")
        else:
            yield str(value)


def check_array_payload(element, data):
    size = ARRAY_WIDTHS[element] // 8
    if len(data) > MAX_REPEAT_LITERAL or len(data) % size:
        raise ValueError("array literal has an invalid byte length")
    if element == "bool" and any(value > 1 for value in data):
        raise ValueError("invalid bool array element")
    if element == "char" and any(not valid_character(int.from_bytes(data[i:i + size], "little"))
                                 for i in range(0, len(data), size)):
        raise ValueError("invalid char array element")


def encode_record_literal(shape, items):
    layout = record_layout(shape)
    if len(layout) != len(items):
        raise ValueError("record literal needs one value per field")
    return "".join(encode_array_literal(element, (item,)) for (element, _), item in zip(layout, items))


def record_literal_items(shape, payload):
    for element, offset in record_layout(shape):
        end = offset + ARRAY_WIDTHS[element] // 8
        yield from array_literal_items(element, payload[2 * offset:2 * end])


def check_record_payload(shape, data):
    if len(data) != record_size(shape):
        raise ValueError("record literal byte length does not match its layout")
    for element, offset in record_layout(shape):
        check_array_payload(element, data[offset:offset + ARRAY_WIDTHS[element] // 8])


def valid_utf8(hex_bytes):
    try:
        bytes.fromhex(hex_bytes).decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def lower_builtin_types(functions, *, utf8_prefixes=None, float_abi=False, native_array_ranges=False, native_vector_growth=False,
                        preserve_array_views=False,
                        share_utf8=False):
    """Lower built-in scalar and text types to the target representations."""
    from h0_opt import BLOCK_FIELDS, binding_names, byte_prefix_entry, nodes, reachable_functions, scalar_upper_bound, total_index_bound

    names = {fn.args[0] for fn in functions}

    def fresh(name):
        while name in names:
            name += "_"
        names.add(name)
        return name

    char_helper = fresh("h0_checked_char_impl")
    try_char_helper = fresh("h0_try_char_impl")
    utf8_helpers = {name: fresh("h0_" + name + "_impl") for name in UTF8_DECODERS}
    shared_utf8 = fresh("h0_utf8_decode_impl")
    str_helper = fresh("h0_checked_str_impl")
    try_str_helper = fresh("h0_try_str_impl")
    str_range_helper = fresh("h0_str_range_impl")
    array_range_helper = fresh("h0_checked_array_range")
    equal_helper = fresh("h0_str_equal_impl")
    prefix_helper = fresh("h0_str_prefix_impl")
    suffix_helper = fresh("h0_str_suffix_impl")
    strip_prefix_helper = fresh("h0_str_strip_prefix_impl")
    strip_suffix_helper = fresh("h0_str_strip_suffix_impl")
    comparisons = {}
    string_helpers = {name: fresh("h0_" + name + "_impl") for name in STRING_OPERATIONS}
    array_sizes = {size: fresh(f"h0_array_bytes_{size}") for size in (2, 4, 8)}
    array_clones = {size: fresh(f"h0_array_clone_{size}") for size in (2, 4, 8)}
    resize_array = fresh("h0_resize_array_storage")
    splice_array = fresh("h0_splice_array_storage")
    splice_array_copy = fresh("h0_copy_spliced_array_storage")
    vector_new = fresh("h0_make_vector")
    vector_grow = fresh("h0_grow_vector")
    vector_size = fresh("h0_vector_bytes")
    vector_truncate = fresh("h0_truncate_vector")
    vector_extend = fresh("h0_extend_vector")
    vector_splice = fresh("h0_splice_vector")
    vector_view = fresh("h0_borrow_vector")
    vector_helpers = {(op, width): fresh(f"h0_vector_{op}{width}")
                      for op in ("push", "load", "store") for width in (8, 16, 32, 64)}
    vector_used = set()
    needed = set()

    def comparison(exact=False, suffix=False):
        key = exact, suffix
        if key not in comparisons:
            fallback = equal_helper if exact else suffix_helper if suffix else prefix_helper
            for fn in functions:
                if fn.internal and fn.byte_params == (0, 1):
                    entry = byte_prefix_entry(fn)
                    if entry is not None and entry[0] == fn.args[1][0] and entry[2:] == key:
                        fallback = fn.args[0]
                        break
            comparisons[key] = fallback
        helper = comparisons[key]
        needed.add(helper)
        return helper
    needed_sizes = set()
    needed_clones = set()
    record_selectors = {}
    record_offsets = {}

    def utf8_forwarder(fn):
        _, params, body = fn.args
        if fn.byte_params == (0,) and not fn.mut_params and len(params) == 2 and len(body) == 1:
            match body[0]:
                case Node("ret", (Node("call", (mode, (Node("var", (a,)), Node("var", (b,))))),)):
                    if mode in UTF8_DECODERS and (a, b) == params:
                        return mode
        return None

    if share_utf8:
        modes = {node.args[0] for fn in reachable_functions(functions) for node in nodes(fn.args[2])
                 if node.kind == "call" and node.args[0] in UTF8_DECODERS}
        share_utf8 = modes == UTF8_DECODERS.keys()
    utf8_forwarders = {fn.args[0]: mode for fn in functions if share_utf8 and fn.internal
                       and (mode := utf8_forwarder(fn))}

    def utf8_call(mode, args, pos):
        if share_utf8:
            needed.add(shared_utf8)
            width_mask = 0xe00000 if mode == "utf8_packed_char" else 0
            return Node("call", (shared_utf8, (*args, Node("num", (width_mask,), pos))), pos)
        needed.add(mode)
        return Node("call", (utf8_helpers[mode], args), pos)

    def check_char(value):
        if (value.kind == "num" and valid_character(value.args[0])) or scalar_upper_bound(value) < 0xd800:
            return value
        needed.add("char")
        return Node("call", (char_helper, (value,)), value.pos)

    def invalid_scalar(value):
        pos = value.pos
        above = Node("bin", (">", value, Node("num", (0x10ffff,), pos)), pos)
        delta = Node("bin", ("-", value, Node("num", (0xd800,), pos)), pos)
        surrogate = Node("bin", ("<=", delta, Node("num", (0x7ff,), pos)), pos)
        return Node("bin", ("||", above, surrogate), pos)

    def char_variant(value):
        if value.kind == "num" and not valid_character(value.args[0]):
            return Node("variant", ("J", ()), value.pos)
        return Node("variant", ("H", (value,)), value.pos)

    def char_return(value):
        pos = value.pos
        if value.kind == "num" or scalar_upper_bound(value) < 0xd800:
            return (Node("ret", (char_variant(value),), pos),)
        prefix = ()
        if value.kind != "var":
            name = fresh("h0_char_scalar")
            while name in function_bindings:
                name = fresh(name)
            prefix = (Node("set", (name, "=", value), pos),)
            value = Node("var", (name,), pos)
        miss = Node("ret", (Node("variant", ("J", ()), pos),), pos)
        hit = Node("ret", (char_variant(value),), pos)
        return (*prefix, Node("if", (invalid_scalar(value), (miss,), ()), pos), hit)

    def utf8_decoder(name):
        from h0_tape import Tape

        shared = name == shared_utf8
        packed = name == "utf8_packed_char"
        lead, width, scalar, index, byte = "defgh" if shared else "cdefg"
        ascii_result = ("H|d&c2097152" if shared else "H|2097152c" if packed else r"H\c&c127")
        minimum = fr"<{scalar}\iE{width}2" + "\t128" + fr"\iE{width}3" + "\t2048\t65536"
        if shared or packed:
            encoded = f"S{width}21"
            if shared:
                encoded = "&c" + encoded
            tail = f"?O{minimum}O>{scalar}1114111L-{scalar}55296\t2047.J H|{encoded}{scalar}"
        else:
            tail = fr"?{minimum}.J \K{scalar}"
        header = "3-'a~" if shared else "2-'a~" if packed else "2-'a%qC"
        source = (f"{header} ?GbZa.J {lead}Bab ?<{lead}128.{ascii_result} ?O<{lead}194>{lead}244.J "
                  f"{width}++2G{lead}224G{lead}240 ?>{width}-Zab.J {scalar}&{lead}-T128{width}1 "
                  f"@-{width}1\t3 {byte}Ba++b{index}1 ?DT{byte}6\t2.J {scalar}|S{scalar}6&{byte}63 " + tail)
        return Tape(source, "utf8-decoder", flat=True).parse()[0]

    def check_str(value):
        if value.kind == "bytes" and valid_utf8(value.args[0]):
            return value
        needed.add("str")
        return Node("call", (str_helper, (value,)), value.pos)

    def normalize_bool(value):
        zero = Node("num", (0,), value.pos)
        if value.kind == "num":
            return Node("num", (int(value.args[0] != 0),), value.pos)
        if value.kind == "un" and value.args[0] == "!":
            return value
        if value.kind == "bin" and value.args[0] in {"==", "!=", "<", "<=", ">", ">=", "&&", "||"}:
            return value
        return Node("bin", ("!=", value, zero), value.pos)

    def truncate(value, bits):
        mask = (1 << bits) - 1
        if value.kind == "num":
            return Node("num", (value.args[0] & mask,), value.pos)
        return Node("bin", ("&", value, Node("num", (mask,), value.pos)), value.pos)

    def sign_extend(value, bits):
        if value.kind == "num":
            low = value.args[0] & ((1 << bits) - 1)
            sign = 1 << (bits - 1)
            return Node("num", (((low ^ sign) - sign) & MAX,), value.pos)
        shift = Node("num", (64 - bits,), value.pos)
        high = Node("bin", ("<<", value, shift), value.pos)
        return Node("call", ("sar", (high, shift)), value.pos)

    def decode_element(read, element, *, truth=False):
        if element in NARROW_SIGNED_WIDTHS:
            return sign_extend(read, NARROW_SIGNED_WIDTHS[element])
        if element == "bool":
            return read if truth else normalize_bool(read)
        return check_char(read) if element == "char" else read

    def signed_compare(operator, left, right, pos):
        sign = Node("num", (1 << 63,), pos)
        left, right = (Node("bin", ("^", operand, sign), pos) for operand in (left, right))
        return Node("bin", (operator, left, right), pos)

    def array_bytes(element, count):
        size = ARRAY_WIDTHS[element] // 8
        if size == 1:
            return count
        if count.kind == "num" and count.args[0] <= MAX // size:
            return replace(count, args=(count.args[0] * size,))
        if (bound := total_index_bound(count)) is not None and bound <= MAX // size:
            shift = Node("num", (size.bit_length() - 1,), count.pos)
            return Node("bin", ("<<", count, shift), count.pos)
        needed_sizes.add(size)
        return Node("call", (array_sizes[size], (count,)), count.pos)

    def local_fields(fn):
        templates = {node.args[0]: node.args[2].args[1] for node in nodes(fn.args[2])
                     if node.kind == "set" and node.args[2].kind == "record_new"}
        if not templates:
            return {}
        counts = Counter(binding_names(fn))
        candidates = {name: {} for name in templates if counts[name] == 1}

        def visit(value):
            if isinstance(value, tuple):
                for item in value:
                    visit(item)
            elif isinstance(value, Node):
                kind, args = value.kind, value.args
                if kind == "record_load" and args[0].kind == "var":
                    fields = candidates.get(args[0].args[0])
                    if fields is not None:
                        fields.setdefault(value.field_offset, (value.element_type, False))
                        return
                if kind == "record_store" and args[0] in candidates:
                    candidates[args[0]][value.field_offset] = value.element_type, True
                    visit(args[2])
                elif kind in {"var", "move"}:
                    candidates.pop(args[0], None)
                else:
                    visit(args)

        visit(fn.args[2])
        registers = {}
        serial = 0
        for name, fields in candidates.items():
            registers[name] = {}
            for offset, (element, written) in sorted(fields.items()):
                register = None
                if written:
                    while (register := f"_h0field{serial}") in counts:
                        serial += 1
                    serial += 1
                registers[name][offset] = register, record_bits(templates[name], offset, element)
        return registers

    def record_bits(payload, offset, element):
        size = ARRAY_WIDTHS[element] // 8
        return int.from_bytes(bytes.fromhex(payload[2 * offset:2 * (offset + size)]), "little",
                              signed=element.startswith("i")) & MAX

    def bounded_record_rows(body):
        program = tuple(nodes(body))
        rows = set()
        if not any(node.kind in {"record_at", "record_edit"} for node in program):
            return rows
        for loop in program:
            match loop:
                case Node("for", (index, Node("bin", ("/" | ">>" as op,
                         Node("len", (Node("var", (source,)),)), Node("num", (n,)))), steps)):
                    size = (1 << (n & 63)) if op == ">>" else n
                case _:
                    continue
            inside = tuple(nodes(steps))
            if any(node.kind == "set" and node.args[0] in {index, source} for node in inside):
                continue
            for node in inside:
                match node:
                    case Node("record_at", (shape, Node("var", (view,)), Node("var", (position,)))) if (
                            source == view and index == position and size == record_size(shape)):
                        rows.add(id(node))
                    case Node("record_edit", (view, shape, Node("var", (position,)), _, _)) if (
                            source == view and index == position and size == record_size(shape)):
                        rows.add(id(node))
        return rows

    def record_edit_slot(stem):
        while stem in function_bindings:
            stem += "_"
        function_bindings.add(stem)
        return stem

    def lower_block(statements):
        body = []
        for statement in statements:
            if statement.kind == "ret":
                value = statement.args[0]
                if value.kind == "call" and value.args[0] == "try_char":
                    body.extend(char_return(lower(value.args[1][0])))
                    continue
            if statement.kind == "set":
                name, op, value = statement.args
                if value.kind == "record_new" and name in scalar_records:
                    for register, bits in scalar_records[name].values():
                        if register is not None:
                            number = Node("num", (bits,), value.pos)
                            body.append(replace(statement, args=(register, "=", number)))
                    continue
                if value.kind == "record_new" or (value.kind == "array_clone" and value.args[1].kind == "array_literal"):
                    payload = value.args[1] if value.kind == "record_new" else value.args[1].args[1]
                    size = record_size(value.args[0]) if value.kind == "record_new" else len(payload) // 2
                    count = Node("num", (size,), value.pos)
                    body.append(replace(statement, args=(name, op, Node("alloc", (count,), value.pos))))
                    if payload:
                        body.append(Node("copy", (name, Node("bytes", (payload,), value.pos)), statement.pos))
                    continue
            body.append(lower(statement))
        return tuple(body)

    def lower(value, *, truth=False):
        if isinstance(value, tuple):
            return tuple(map(lower, value))
        if isinstance(value, Node):
            kind, args = value.kind, value.args
            # Truth tests already distinguish zero from every nonzero value.
            if kind == "call" and args[0] == "bool":
                operand = lower(args[1][0], truth=truth)
                return operand if truth else normalize_bool(operand)
            if kind == "call" and args[0] == "bool_to_u64":
                return lower(args[1][0], truth=truth)
            if kind == "record_edit":
                source, shape, index, row, body = args
                size = record_size(shape)
                stride = Node("num", (size,), value.pos)
                index = lower(index)
                scaled = index if size == 1 else Node("bin", ("*", index, stride), value.pos)
                proved = id(value) in proven_record_rows
                if proved or scalar_upper_bound(index) <= MAX // size:
                    offset = scaled
                elif index.kind in {"num", "var"}:
                    limit = Node("num", (MAX // size,), value.pos)
                    overflow = Node("bin", (">", index, limit), value.pos)
                    # The first split rejects MAX, or leaves a zero-length tail
                    # which cannot hold a record. Both checks precede the body.
                    offset = Node("call", ("select", (overflow, Node("num", (MAX,), value.pos), scaled)), value.pos)
                else:
                    if size not in record_offsets:
                        record_offsets[size] = fresh(f"h0_record_offset_{size}")
                    offset = Node("call", (record_offsets[size], (index,)), value.pos)
                body = lower_block(body)
                if native_array_ranges and size <= 0xffffffff:
                    return Node("record_window", (source, offset, size, row, body, not proved), value.pos)
                before, tail, after = (record_edit_slot(stem) for stem in ("_h0_before", "_h0_tail", "_h0_after"))
                inner = Node("split", (tail, stride, row, after, body), value.pos)
                return Node("split", (source, offset, before, tail, (inner,)), value.pos)
            if fields := BLOCK_FIELDS.get(kind):
                args = tuple(lower_block(arg) if i in fields else
                             lower(arg, truth=i == 0 and kind in {"if", "while", "repeat"})
                             for i, arg in enumerate(args))
            elif (kind == "un" and args[0] == "!") or (kind == "bin" and args[0] in {"&&", "||"}):
                args = (args[0], *(lower(operand, truth=True) for operand in args[1:]))
            elif kind == "call" and args[0] == "select":
                test, yes, no = args[1]
                operands = (lower(test, truth=True), lower(yes, truth=truth), lower(no, truth=truth))
                if value.element_type:
                    tag = TAG_LAYOUTS.get(value.element_type)
                    kind = "select_tag" if tag and value.element_type not in VIEW_OPTIONS else "select_view"
                    return Node(kind, operands, value.pos, element_type=tag[0] if tag else value.element_type)
                args = ("select", operands)
            else:
                args = lower(args)
            if value.element_type in VECTOR_TYPES and kind in {"len", "load", "store", "slice", "tail"}:
                element = VECTOR_TYPES[value.element_type]
                width = ARRAY_WIDTHS[element]
                if kind in {"slice", "tail"}:
                    needed.update((vector_view, vector_size))
                    source, *indices = args
                    view = Node("call", (vector_view, (source,)), value.pos)
                    if native_array_ranges and width > 8:
                        return Node("array_" + kind, (view, *indices), value.pos, element_type=element)
                    offsets = tuple(array_bytes(element, index) for index in indices)
                    return Node(kind, (view, *offsets), value.pos)
                if kind == "len":
                    needed.add(vector_size)
                    length = Node("call", (vector_size, args), value.pos)
                    offset = Node("num", (ARRAY_SHIFTS[element],), value.pos)
                    return Node("bin", (">>", length, offset), value.pos) if width > 8 else length
                vector_used.add((kind, width))
                if kind == "store":
                    owner = Node("var", (args[0],), value.pos)
                    call = Node("call", (vector_helpers[kind, width], (owner, *args[1:])), value.pos)
                    return Node("do", (call,), value.pos)
                read = Node("call", (vector_helpers[kind, width], args), value.pos)
                return decode_element(read, element, truth=truth)
            if preserve_array_views and kind in {
                    "array_literal", "array_len", "array_load", "array_store", "array_slice", "array_tail", "array_split"}:
                return replace(value, args=args)
            if kind == "trybind":
                source_view = value.element_type in VIEW_OPTIONS
                result_view = result_tag in VIEW_OPTIONS
                if source_view != result_view:
                    absent = (Node("option_view", (), value.pos) if result_view
                              else Node("variant", ("J", ()), value.pos))
                    args = (*args, absent)
            if kind in {"variant", "typed_variant"}:
                tag = args[0] if kind == "typed_variant" else value.element_type
                if tag in VIEW_OPTIONS:
                    typed_view = tag if preserve_array_views and tag in ARRAY_VIEW_OPTIONS else ""
                    return Node("option_view", args[-1], value.pos, element_type=typed_view)
            if kind == "typed_variant":
                return Node("variant", args[1:], value.pos)
            if kind in {"array_literal", "record_literal"}:
                return Node("bytes", (args[1],), value.pos)
            if kind == "record_bytes":
                view, = args
                size = record_size(value.element_type)
                if view.kind == "bytes" and size <= len(view.args[0]) // 2:
                    return Node("bytes", (view.args[0][:2 * size],), value.pos)
                return Node("slice", (view, Node("num", (0,), value.pos),
                                      Node("num", (size,), value.pos)), value.pos)
            if kind == "record_at":
                shape, view, index = args
                size = record_size(shape)
                if index.kind == "num" and (start := size * index.args[0]) <= MAX - size:
                    end = start + size
                    if view.kind == "bytes" and end <= len(view.args[0]) // 2:
                        return Node("bytes", (view.args[0][2 * start:2 * end],), value.pos)
                    return Node("slice", (view, Node("num", (start,), value.pos),
                                          Node("num", (end,), value.pos)), value.pos)
                if id(value) in proven_record_rows:
                    stride = Node("num", (size,), value.pos)
                    start = Node("bin", ("*", index, stride), value.pos)
                    end = Node("bin", ("+", start, stride), value.pos)
                    return Node("slice", (view, start, end), value.pos)
                if size not in record_selectors:
                    record_selectors[size] = fresh(f"h0_record_at_{size}")
                return Node("call", (record_selectors[size], (view, index)), value.pos)
            if kind == "len" and (layout := record_layout(value.element_type)):
                # The field count is fixed, but evaluating a row can trap.
                evaluate = Node("bin", ("&", replace(value, args=args, element_type=""), Node("num", (0,), value.pos)), value.pos)
                return Node("bin", ("+", evaluate, Node("num", (len(layout),), value.pos)), value.pos)
            if kind == "record_new":
                shape, payload = args
                if payload:
                    needed.add("string_copy")
                    data = Node("bytes", (payload,), value.pos)
                    return Node("call", (string_helpers["string_copy"], (data,)), value.pos)
                count = Node("num", (record_size(shape),), value.pos)
                return Node("alloc", (count,), value.pos)
            if kind in {"array_alloc", "array_clone"}:
                element, operand = args
                if kind == "array_clone":
                    size = ARRAY_WIDTHS[element] // 8
                    if size == 1 or operand.kind == "bytes":
                        needed.add("string_copy")
                        return Node("call", (string_helpers["string_copy"], (operand,)), value.pos)
                    needed_clones.add(size)
                    return Node("call", (array_clones[size], (operand,)), value.pos)
                return Node("alloc", (array_bytes(element, operand),), value.pos)
            if kind in {"array_slice", "array_tail"}:
                view, *indices = args
                if (native_array_ranges and ARRAY_SHIFTS[value.element_type]
                        and (view.kind != "bytes" or any(index.kind != "num" for index in indices))):
                    return replace(value, args=args)
                offsets = tuple(array_bytes(value.element_type, index) for index in indices)
                if view.kind == "bytes" and all(index.kind == "num" for index in offsets):
                    payload = view.args[0]
                    start = offsets[0].args[0]
                    end = offsets[1].args[0] if len(offsets) == 2 else len(payload) // 2
                    if start <= end <= len(payload) // 2:
                        return Node("bytes", (payload[2 * start:2 * end],), value.pos)
                return replace(value, kind=kind.removeprefix("array_"), args=(view, *offsets))
            if kind == "array_split":
                source, pivot, left, right, body = args
                if native_array_ranges and ARRAY_SHIFTS[value.element_type]:
                    return replace(value, args=args)
                return replace(value, kind="split", args=(source, array_bytes(value.element_type, pivot), left, right, body))
            if kind in {"record_load", "record_store"}:
                element = value.element_type
                width = ARRAY_WIDTHS[element]
                offset = Node("num", (value.field_offset,), value.pos)
                if kind == "record_store":
                    if args[0] in scalar_records:
                        register, _ = scalar_records[args[0]][value.field_offset]
                        return Node("set", (register, "=", args[2]), value.pos)
                    return replace(value, kind="_set_element8" if width == 8 else f"store{width}",
                                   args=(args[0], offset, args[2]))
                if args[0].kind == "var" and args[0].args[0] in scalar_records:
                    register, bits = scalar_records[args[0].args[0]][value.field_offset]
                    return Node("num", (bits,), value.pos) if register is None else Node("var", (register,), value.pos)
                if args[0].kind == "bytes":
                    payload = args[0].args[0]
                    if value.field_offset + width // 8 <= len(payload) // 2:
                        return Node("num", (record_bits(payload, value.field_offset, element),), value.pos)
                operands = (args[0], offset)
                read = (replace(value, kind="load", args=operands) if width == 8
                        else replace(value, kind="call", args=(f"load{width}", operands)))
                return decode_element(read, element, truth=truth)
            if kind in {"array_len", "array_load", "array_store"}:
                element = value.element_type
                width = ARRAY_WIDTHS[element]
                size = width // 8
                data = bytes.fromhex(args[0].args[0]) if kind != "array_store" and args[0].kind == "bytes" else None
                if kind == "array_len":
                    if data is not None:
                        return Node("num", (len(data) // size,), value.pos)
                    length = replace(value, kind="len", args=args)
                    shift = Node("num", (size.bit_length() - 1,), value.pos)
                    return Node("bin", (">>", length, shift), value.pos) if width > 8 else length
                if kind == "array_store":
                    return replace(value, kind=f"_set_element{width}", args=args)
                if data is not None and args[1].kind == "num" and args[1].args[0] < len(data) // size:
                    offset = args[1].args[0] * size
                    bits = int.from_bytes(data[offset:offset + size], "little", signed=element.startswith("i"))
                    return Node("num", (bits & MAX,), value.pos)
                read = (replace(value, kind="load", args=args) if width == 8
                        else replace(value, kind="call", args=(f"_element{width}", args)))
                return decode_element(read, element, truth=truth)
            if value.kind == "call":
                if args[0] == VECTOR_NEW:
                    mask = Node("num", (ARRAY_WIDTHS[value.element_type] // 8 - 1,), value.pos)
                    needed.add(vector_new)
                    return Node("call", (vector_new, (*args[1], mask)), value.pos)
                if args[0] == VECTOR_PUSH:
                    width = ARRAY_WIDTHS[value.element_type]
                    vector_used.add(("push", width))
                    return Node("call", (vector_helpers["push", width], args[1]), value.pos,
                                element_type="v" + value.element_type)
                if args[0] == VECTOR_TRUNCATE:
                    needed.add(vector_truncate)
                    shift = Node("num", (ARRAY_SHIFTS[value.element_type],), value.pos)
                    return Node("call", (vector_truncate, (*args[1], shift)), value.pos)
                if args[0] == VECTOR_EXTEND:
                    mask = Node("num", (ARRAY_WIDTHS[value.element_type] // 8 - 1,), value.pos)
                    needed.add(vector_extend)
                    return Node("call", (vector_extend, (*args[1], mask)), value.pos)
                if args[0] == ARRAY_RANGE:
                    if preserve_array_views or native_array_ranges:
                        return replace(value, kind="array_range", args=args[1])
                    shift = Node("num", (ARRAY_SHIFTS[value.element_type],), value.pos)
                    needed.add(array_range_helper)
                    return Node("call", (array_range_helper, (*args[1], shift)), value.pos)
                if args[0] == "array_resize":
                    owner, count = args[1]
                    needed.add("array_resize")
                    return Node("call", (resize_array, (owner, array_bytes(value.element_type, count))), value.pos)
                if args[0] in {"array_splice", ARRAY_SPLICE_COPY}:
                    source, start, end, replacement = args[1]
                    vector = value.element_type in VECTOR_TYPES
                    element = VECTOR_TYPES[value.element_type] if vector else value.element_type
                    mask = Node("num", (ARRAY_WIDTHS[element] // 8 - 1,), value.pos)
                    if vector:
                        needed.add(vector_splice)
                        return Node("call", (vector_splice, (source, array_bytes(element, start),
                                                             array_bytes(element, end), replacement, mask)), value.pos)
                    needed.add(args[0])
                    helper = splice_array_copy if args[0] == ARRAY_SPLICE_COPY else splice_array
                    return Node("call", (helper, (source, array_bytes(element, start),
                                                  array_bytes(element, end), replacement, mask)), value.pos)
                if args[0] == "char":
                    return check_char(args[1][0])
                if args[0] == "try_char":
                    scalar = args[1][0]
                    if scalar.kind == "num" or scalar_upper_bound(scalar) < 0xd800:
                        return char_variant(scalar)
                    needed.add("try_char")
                    return Node("call", (try_char_helper, (scalar,)), value.pos)
                if args[0] in UTF8_DECODERS:
                    return utf8_call(args[0], args[1], value.pos)
                if args[0] in utf8_forwarders:
                    return utf8_call(utf8_forwarders[args[0]], args[1], value.pos)
                if args[0] == "str":
                    return check_str(args[1][0])
                if args[0] == "try_str":
                    operand, = args[1]
                    if operand.kind == "bytes":
                        view = (operand,) if valid_utf8(operand.args[0]) else ()
                        return Node("option_view", view, value.pos)
                    needed.add("try_str")
                    return Node("call", (try_str_helper, (operand,)), value.pos)
                if args[0] == "str_range":
                    needed.add(str_range_helper)
                    return Node("call", (str_range_helper, args[1]), value.pos)
                if args[0] in {"str_strip_prefix", "str_strip_suffix"}:
                    suffix = args[0] == "str_strip_suffix"
                    left, right = args[1]
                    if left.kind == right.kind == "bytes":
                        data, part = left.args[0], right.args[0]
                        hit = data.endswith(part) if suffix else data.startswith(part)
                        if not hit:
                            return Node("option_view", (), value.pos)
                        offset, end = (0, len(data) - len(part)) if suffix else (len(part), len(data))
                        start = Node("num", (offset // 2,), value.pos)
                        stop = Node("num", (end // 2,), value.pos)
                        view = Node("slice", (left, start, stop), value.pos)
                        return Node("option_view", (view,), value.pos)
                    helper = strip_suffix_helper if suffix else strip_prefix_helper
                    needed.add(helper)
                    comparison(suffix=suffix)
                    return Node("call", (helper, (left, right)), value.pos)
                if args[0] in {"ord", "bytes_of"}:
                    return args[1][0]
                if args[0] in SIGNED_CASTS:
                    return args[1][0]
                if args[0] in {"widen", "signed_widen"}:
                    return args[1][0]
                if (width := FLOAT_WIDTHS.get(args[0])) is not None:
                    op = args[0][4:]
                    if op in {"literal", "bits"}:
                        return args[1][0]
                    if op == "from_bits":
                        return truncate(args[1][0], width) if width < 64 else args[1][0]
                    if op == "neg":
                        sign = Node("num", (1 << (width - 1),), value.pos)
                        return Node("bin", ("^", args[1][0], sign), value.pos)
                    if args[0] in FLOAT_CASTS and args[1][0].kind == "num":
                        bits = constant_cast(args[0], args[1][0].args[0])
                        return Node("num", (bits,), value.pos)
                    needed.add(args[0])
                if args[0] in NARROW_WIDTHS:
                    return truncate(args[1][0], NARROW_WIDTHS[args[0]])
                if args[0] in NARROW_SIGNED_WIDTHS:
                    return sign_extend(args[1][0], NARROW_SIGNED_WIDTHS[args[0]])
                if args[0] in narrow_operators:
                    width, operator, count = narrow_operators[args[0]]
                    bits = INTEGER_WIDTHS[width]
                    operands = args[1]
                    if operator in {"<<", ">>"}:
                        operands = (operands[0], truncate(operands[1], bits.bit_length() - 1))
                    if width in NARROW_SIGNED_WIDTHS and operator in SIGNED_OPERATORS:
                        if operator in SIGNED_COMPARISONS:
                            return signed_compare(operator, *operands, value.pos)
                        compute = Node("call", (signed_intrinsics[operator], operands), value.pos)
                        return sign_extend(compute, bits) if operator == "/" else compute
                    compute = Node("un" if count == 1 else "bin", (operator, *operands), value.pos)
                    if width in NARROW_SIGNED_WIDTHS:
                        return sign_extend(compute, bits) if operator in {"+", "-", "*", "<<"} else compute
                    return truncate(compute, bits) if count == 1 or operator in {"+", "-", "*", "<<"} else compute
                if args[0] in signed_operators:
                    operator = signed_operators[args[0]]
                    left, right = args[1]
                    if operator in SIGNED_COMPARISONS:
                        return signed_compare(operator, left, right, value.pos)
                    return Node("call", (signed_intrinsics[operator], (left, right)), value.pos)
                if args[0] == "str_byte_len":
                    return Node("len", args[1], value.pos)
                if (args[0] in WORD_LOADS and args[1][0].kind == "bytes" and args[1][1].kind == "num"):
                    data = bytes.fromhex(args[1][0].args[0])
                    start = args[1][1].args[0]
                    width = WORD_LOADS[args[0]]
                    if start <= len(data) - width:
                        order = "big" if args[0] in BIG_ENDIAN_LOADS else "little"
                        return Node("num", (int.from_bytes(data[start:start + width], order),), value.pos)
                if args[0] in string_helpers:
                    needed.add(args[0])
                    return Node("call", (string_helpers[args[0]], args[1]), value.pos)
                if args[0] in TEXT_PREDICATES:
                    prefix = args[0] == "str_has_prefix"
                    suffix = args[0] == "str_has_suffix"
                    different = args[0] == "str_different"
                    left, right = args[1]
                    if left.kind == right.kind == "bytes":
                        a, b = left.args[0], right.args[0]
                        same = a.startswith(b) if prefix else a.endswith(b) if suffix else a == b
                        return Node("num", (int(same != different),), value.pos)
                    helper = comparison(exact=not (prefix or suffix), suffix=suffix)
                    call = Node("call", (helper, (left, right)), value.pos)
                    return Node("un", ("!", call), value.pos) if different else call
            return value if args == value.args else replace(value, args=args)
        return value

    signed_operators = {name: op for op, name in SIGNED_OPERATORS.items()}
    signed_intrinsics = {"/": "sdiv", "%": "srem", ">>": "sar"}
    narrow_operators = {name: key for key, name in NARROW_OPERATORS.items()}
    result = []
    checks = {"char": check_char, "str": check_str, "bool": normalize_bool}
    checks.update((kind, lambda value, n=width: sign_extend(value, n))
                  for kind, width in NARROW_SIGNED_WIDTHS.items())
    scalar_widths = NARROW_WIDTHS | {"f32": 32}

    def checked_scalar(kind, value):
        if kind in scalar_widths:
            return truncate(value, scalar_widths[kind])
        return checks[kind](value) if kind in checks else value

    def check_tag(fn, index, ty):
        family, ok, err = TAG_LAYOUTS[ty]
        if not ({ok, err} & (checks.keys() | scalar_widths.keys())):
            return ()
        name = fn.args[1][index]
        pos = fn.pos
        taken = set(binding_names(fn))

        def branch(kind, ctor):
            if not kind:
                return "", ()
            payload = fresh("h0_tag_payload")
            while payload in taken:
                payload = fresh(payload)
            var = Node("var", (payload,), pos)
            value = checked_scalar(kind, var)
            if value == var:
                return payload, ()
            tagged = (Node("option_view", (value,), pos) if ty in VIEW_OPTIONS
                      else Node("variant", (ctor, (value,)), pos))
            return payload, (Node("set", (name, "=", tagged), pos),)

        yes_name, yes = branch(ok, "H" if family == "option" else "I")
        no_name, no = branch(err, "F")
        return (Node("match", (family, Node("var", (name,), pos), yes_name, yes, no_name, no), pos,
                     element_type=ty if ty in VIEW_OPTIONS else ""),)

    for fn in functions:
        name, params, body = fn.args
        result_tag = fn.tag_result
        if name in utf8_forwarders:
            continue
        if not share_utf8 and (mode := utf8_forwarder(fn)):
            _, params, body = utf8_decoder(mode).args
            fn = replace(fn, args=(name, params, body))
        function_bindings = set(binding_names(fn))
        scalar_records = local_fields(fn)
        proven_record_rows = bounded_record_rows(body)
        array_params = tuple(i for i, ty in fn.tag_params if ty in ARRAY_VIEWS)
        mutable_arrays = tuple(i for i, ty in fn.tag_params if ty in ARRAY_VIEWS and ARRAY_VIEWS[ty][1])
        records = tuple((i, ty) for i, ty in fn.tag_params if record_layout(ty) and not owned_record(ty))
        guards = tuple(
            Node("set", (params[i], "=", checked_scalar(ty, var)), fn.pos)
            for i, ty in fn.tag_params if (ty in checks or ty in scalar_widths) and not fn.internal
            for var in (Node("var", (params[i],), fn.pos),)
        )
        if not fn.internal:
            guards += tuple(guard for i, ty in fn.tag_params if ty in TYPED_TAGS for guard in check_tag(fn, i, ty))
        byte_params = tuple(sorted((*fn.byte_params, *array_params, *(i for i, _ in records),
                                    *(i for i, ty in fn.tag_params if ty == "str"))))
        owner_params = tuple(sorted((*fn.owner_params, *(i for i, ty in fn.tag_params if owned_type(ty)))))
        result.append(replace(fn, args=(name, params, guards + lower_block(body)), byte_params=byte_params,
                              mut_params=tuple(sorted((*fn.mut_params, *mutable_arrays,
                                                       *(i for i, ty in records if ty.startswith("w"))))),
                              owner_params=owner_params, owner_result=fn.owner_result or owned_type(fn.tag_result),
                              tag_params=tuple((i, TAG_LAYOUTS[ty][0] if ty in TAG_LAYOUTS and ty not in VIEW_OPTIONS
                                                else "qV" if ty in ARRAY_VIEW_OPTIONS and not preserve_array_views else ty)
                                               for i, ty in fn.tag_params
                                               if ty not in checks and ty not in {"String"} | FIXED_SCALARS
                                               and (ty not in ARRAY_PARAMS or preserve_array_views and ty in ARRAY_VIEWS)
                                               and not record_layout(ty)),
                              tag_result="" if owned_type(fn.tag_result) or fn.tag_result in {"char", "bool"} | FIXED_SCALARS
                              else "bytes" if fn.tag_result in SHARED_ARRAYS and not preserve_array_views
                              else "qV" if fn.tag_result in ARRAY_VIEW_OPTIONS and not preserve_array_views
                              else TAG_LAYOUTS[fn.tag_result][0]
                              if fn.tag_result in TAG_LAYOUTS and fn.tag_result not in VIEW_OPTIONS else fn.tag_result))
    for name, helper in (utf8_helpers | {shared_utf8: shared_utf8}).items():
        if name in needed:
            decoder = utf8_decoder(name)
            _, params, body = decoder.args
            result_tag = decoder.tag_result
            function_bindings = set(binding_names(decoder))
            scalar_records = {}
            proven_record_rows = set()
            result.append(replace(decoder, args=(helper, params, lower_block(body)), tag_result="option"))
    for size in sorted(needed_sizes):
        result.extend(Parser(
            f"-{array_sizes[size]}(a){{?a>{MAX // size}{{^1/(a-a)}}^a*{size}}}",
            "checked-array-length",
        ).parse())
    for size in sorted(needed_clones):
        result.extend(Parser(
            f"-{array_clones[size]}(a:b):o{{n=a[]&{MAX - size + 1};b=[n];$c,b,a[0:n];^&b}}",
            "owned-array-copy",
        ).parse())
    for size, helper in record_selectors.items():
        view, index, offset = (Node("var", (name,), 0) for name in ("a", "i", "s"))
        stride = Node("num", (size,), 0)
        limit = Node("num", ((MAX - size) // size,), 0)
        overflow = Node("bin", (">", index, limit), 0)
        empty = Node("num", (0,), 0)
        bad = Node("slice", (view, Node("num", (1,), 0), empty), 0)
        start = Node("bin", ("*", index, stride), 0)
        end = Node("bin", ("+", offset, stride), 0)
        span = Node("slice", (view, offset, end), 0)
        body = (Node("if", (overflow, (Node("ret", (bad,), 0),), ()), 0),
                Node("set", ("s", "=", start), 0), Node("ret", (span,), 0))
        result.append(Node("fn", (helper, ("a", "i"), body), 0, byte_params=(0,), internal=True, tag_result="bytes"))
    for size, helper in record_offsets.items():
        result.extend(Parser(f"-{helper}(i){{?i>{MAX // size}{{^1/(i-i)}}^i*{size}}}", "record-offset").parse())
    if float_abi:
        result.extend(Node("extern", (name, ("a", "b")[:FLOAT_OPERATIONS[name]], ()), 0)
                      for name in sorted(needed & FLOAT_OPERATIONS.keys()))
    if "char" in needed:
        result.extend(Parser(
            f"-{char_helper}(a){{?a>1114111||(a>=55296&&a<=57343){{^1/(a-a)}}^a}}",
            "char-runtime",
        ).parse())
    if "try_char" in needed:
        scalar = Node("var", ("a",), 0)
        result.append(Node("fn", (try_char_helper, ("a",), char_return(scalar)), 0, internal=True, tag_result="option"))
    if str_range_helper in needed:
        # The input is validated UTF-8. A continuation byte is the only
        # possible non-boundary within it. The optional byte view has the
        # same lowered layout as the optional string view.
        helper, = Parser(
            f"-{str_range_helper}(a:b,b,c):qV{{n=a[];"
            "?b>c||c>n||(b<n&&(a[b]&192)==128)||(b<c&&c<n&&(a[c]&192)==128){^:qVJ}"
            "^:qVH(a[b:c])}",
            "string-range",
        ).parse()
        name, params, body = helper.args
        result.append(replace(helper, args=(name, params, lower_block(body))))
    if array_range_helper in needed:
        helper, = Parser(
            f"-{array_range_helper}(a:b,p,q,s):qV{{"
            "?p>q||q>(a[]>>s){^:qVJ}^:qVH(a[(p<<s):(q<<s)])}",
            "array-range",
        ).parse()
        name, params, body = helper.args
        result.append(replace(helper, args=(name, params, lower_block(body))))
    for helper, mismatch in ((equal_helper, "!="), (prefix_helper, ">")):
        if helper in needed:
            result.extend(Parser(
                f"-{helper}(a:b,b:b){{?b[]{mismatch}a[]{{^0}}@i:b[]{{?a[i]!=b[i]{{^0}}}}^1}}",
                "string-predicates",
            ).parse())
    if suffix_helper in needed:
        result.extend(Parser(
            f"-{suffix_helper}(a:b,b:b){{?b[]>a[]{{^0}}d=a[]-b[];@i:b[]{{?a[d+i]!=b[i]{{^0}}}}^1}}",
            "string-suffix",
        ).parse())
    for name, suffix, span in ((strip_prefix_helper, False, "a[b[]:]"),
                               (strip_suffix_helper, True, "a[0:a[]-b[]]")):
        if name in needed:
            test = comparisons[False, suffix]
            _, helper = Parser(
                f"+{test}(a:b,b:b);-{name}(a:b,b:b):qV{{?!{test}(a,b){{^:qVJ}}^:qVH({span})}}",
                "strip-string",
            ).parse()
            result.append(replace(helper, args=(name, helper.args[1], lower_block(helper.args[2]))))
    string_runtime = {
        "string_copy": "(a:b):o{b=[a[]];$c,b,a;^&b}",
        "string_join": "(a:b,b:b):o{p=a[];n=p+b[];?n<p{^[1/(n-n)]}c=[n];:c,l,r:p{$c,l,a;$c,r,b}^&c}",
        "string_into_bytes": "(a:o):o{^&a}",
    }
    for name, body in string_runtime.items():
        if name in needed:
            result.extend(Parser("-" + string_helpers[name] + body, "owned-string-runtime").parse())
    if "string_freeze" in needed:
        owner = Node("var", ("a",), 0)
        validate_text = Node("do", (check_str(owner),), 0)
        handoff = Node("ret", (Node("move", ("a",), 0),), 0)
        result.append(Node("fn", (string_helpers["string_freeze"], ("a",), (validate_text, handoff)),
                           0, owner_params=(0,), owner_result=True, internal=True))
    if needed & {"array_splice", ARRAY_SPLICE_COPY}:
        # z and n contain only whole-element bytes. The three disjoint destination
        # spans fill the final allocation without copying the removed range.
        copy_sections = (
            "k=z-r;h=k+n;?h<k{^[1/(h-h)]}c=[h];"
            ":c,l,t:p{$c,l,a[0:p];:t,s,u:n{$c,s,b[0:n];$c,u,a[q:z]}}^&c}"
        )
    if "array_splice" in needed:
        result.extend(Parser(
            f"-{splice_array}(a:o,p,q,b:b,m):o{{"
            "n=b[]&~m;z=a[];?p>q||q>z{^[1/(p-p)]}"
            "r=q-p;?r==n{?n{:a,l,t:p{:t,s,u:n{$c,s,b[0:n]}}}^&a}" + copy_sections,
            "typed-array-splice",
        ).parse())
    if ARRAY_SPLICE_COPY in needed:
        result.extend(Parser(
            f"-{splice_array_copy}(a:b,p,q,b:b,m):o{{"
            "n=b[]&~m;z=a[]&~m;?p>q||q>z{^[1/(p-p)]}r=q-p;" + copy_sections,
            "typed-array-splice-copy",
        ).parse())
    if vector_used or needed & {vector_new, vector_size, vector_truncate, vector_extend, vector_splice}:
        # Vector storage is an eight-byte live-length header followed by capacity
        # bytes. A zero-sized owner is the allocation-free empty vector.
        runtime = []
        if vector_used or needed & {vector_size, vector_truncate, vector_extend, vector_splice}:
            runtime.append(f"-{vector_size}(a:b){{?a[]{{^load64(a,0)}}^0}}")
        if vector_truncate in needed:
            runtime.append(f"-{vector_truncate}(a:m,n,s){{p={vector_size}(a);?n<(p>>s){{$8,a,0,n<<s}}^0}}")
        if vector_new in needed:
            runtime.append(
                f"-{vector_new}(a:b,m):o{{n=a[]&~m;?!n{{^[0]}}?n>{MAX-8}{{^[1/(n-n)]}}"
                "b=[n+8];$8,b,0,n;:b,l,r:8{$c,r,a[0:n]}^&b}"
            )
        if needed & {vector_extend, vector_splice} or any(op == "push" for op, _ in vector_used):
            grow_tail = ("^&a}" if native_vector_growth else
                         f"p=0;?d{{p=8+{vector_size}(a)}}b=[h];:b,l,r:p{{$c,l,a[0:p]}}^&b}}")
            runtime.append(
                f"-{vector_grow}(a:o,n):o{{d=a[];h=40;?d{{g=d-8;"
                f"?g<={(MAX-8)//2}{{g=8+g*2;?g>h{{h=g}}}}}}?h<n{{h=n}}"
                + grow_tail
            )
        if vector_extend in needed:
            runtime.append(
                f"-{vector_extend}(a:o,b:b,m):o{{z=b[]&~m;?!z{{^&a}}p={vector_size}(a);"
                f"?z>{MAX-8}-p{{^[1/(z-z)]}}n=p+z;r=n+8;?a[]<r{{a={vector_grow}(&a,r)}}"
                "j=p+8;:a,l,t:j{:t,s,u:z{$c,s,b[0:z]}}$8,a,0,n;^&a}"
            )
        if vector_splice in needed:
            runtime.append(
                f"-{vector_splice}(a:o,p,q,b:b,m):o{{l={vector_size}(a);?p>q||q>l{{^[1/(p-p)]}}"
                f"z=b[]&~m;r=q-p;?!z&&!r{{^&a}}k=l-r;?z>{MAX-8}-k{{^[1/(z-z)]}}"
                f"n=k+z;h=n+8;?a[]<h{{a={vector_grow}(&a,h)}}j=8+p;"
                "?z!=r&&q<l{$m,a,8+q,8+l,j+z}"
                "?z{:a,f,t:j{:t,s,u:z{$c,s,b[0:z]}}}$8,a,0,n;^&a}"
            )
        for op, width in sorted(vector_used):
            helper = vector_helpers[op, width]
            size = width // 8
            write = "a[j]=x" if width == 8 else f"${size},a,j,x"
            if op == "push":
                runtime.append(
                    f"-{helper}(a:o,x):o{{p={vector_size}(a);?p>{MAX-8-size}{{^[1/(p-p)]}}"
                    f"n=p+{size};r=n+8;?a[]<r{{a={vector_grow}(&a,r)}}"
                    f"j=p+8;{write};$8,a,0,n;^&a}}"
                )
                continue
            offset = f"?i>=({vector_size}(a)>>{size.bit_length()-1}){{^1/(i-i)}}j=8+i*{size};"
            if op == "load":
                read = "a[j]" if width == 8 else f"load{width}(a,j)"
                if width in (16, 32):
                    read = f"widen({read})"
                runtime.append(f"-{helper}(a:b,i){{{offset}^{read}}}")
            else:
                runtime.append(f"-{helper}(a:m,i,x){{{offset}{write};^0}}")
        for fn in Parser("".join(runtime), "vector-runtime").parse():
            name, params, body = fn.args
            if name == vector_grow and native_vector_growth:
                handoff = body[-1]
                cap = Node("var", ("h",), handoff.pos)
                allocate = Node("realloc_vector", (handoff.args[0], cap), handoff.pos)
                body = (*body[:-1], replace(handoff, args=(allocate,)))
            result.append(replace(fn, args=(name, params, lower_block(body))))
    if vector_view in needed:
        source = Node("var", ("a",), 0)
        length = Node("len", (source,), 0)
        empty = Node("if", (Node("un", ("!", length), 0), (Node("ret", (source,), 0),), ()), 0)
        header = Node("num", (8,), 0)
        live = Node("call", (vector_size, (source,)), 0)
        end = Node("bin", ("+", header, live), 0)
        view = Node("ret", (Node("slice", (source, header, end), 0),), 0)
        result.append(Node("fn", (vector_view, ("a",), (empty, view)), 0,
                           byte_params=(0,), tag_result="bytes", internal=True))
    needs_utf8_validator = bool(needed & {"str", "try_str"})
    if needs_utf8_validator or "array_resize" in needed:
        from h0_tape import Tape

        path = Path(__file__).with_name("std") / "bytes.h0"
        byte_module = Tape(path.read_text(encoding="utf-8"), path).parse()
    if "array_resize" in needed:
        from h0_link import STANDARD_ABI

        ordinal = next(i for i, name in STANDARD_ABI["bytes"].items() if name == "resize")
        function = byte_module[ordinal]
        _, params, body = function.args
        result.append(replace(function, args=(resize_array, params, body)))
    if needs_utf8_validator:
        # Section 6 is std/bytes.utf8_count. Its private helpers follow it.
        validator = byte_module[6:9]
        mapping = {fn.args[0]: fresh("h0_utf8_" + fn.args[0]) for fn in validator}

        def rename(value):
            if isinstance(value, tuple):
                return tuple(map(rename, value))
            if isinstance(value, Node):
                args = rename(value.args)
                if value.kind in {"call", "fn"}:
                    args = (mapping[args[0]], *args[1:])
                return replace(value, args=args)
            return value

        result.extend(map(rename, validator))
        param = Node("var", ("a",), 0)
        length = Node("len", (param,), 0)
        unchecked = param
        scan = ()
        if utf8_prefixes is not None:
            prefix = fresh("h0_utf8_unchecked_suffix")
            utf8_prefixes.add(prefix)
            # The portable fallback leaves the entire view for scalar validation.
            result.append(Node("fn", (prefix, ("a",), (Node("ret", (length,), 0),)),
                               0, (0,), internal=True))
            prefix_call = Node("call", (prefix, (param,)), 0)
            scan = (Node("set", ("remaining", "=", prefix_call), 0),)
            remainder = Node("var", ("remaining",), 0)
            bad_prefix = Node("bin", ("==", remainder, Node("num", (MAX,), 0)), 0)
            start = Node("bin", ("-", length, remainder), 0)
            unchecked = Node("tail", (param, start), 0)
        test = Node("call", (mapping[validator[0].args[0]], (unchecked,)), 0)

        def validator_body(valid, invalid):
            match = Node("match", ("option", test, "n", (valid,), "", (invalid,)), 0)
            if not scan:
                return (match,)
            return (*scan, Node("if", (bad_prefix, (invalid,), ()), 0), match)

        if "str" in needed:
            zero = Node("bin", ("-", length, length), 0)
            trap = Node("bin", ("/", Node("num", (1,), 0), zero), 0)
            invalid = Node("ret", (Node("tail", (param, trap), 0),), 0)
            valid = Node("ret", (param,), 0)
            result.append(Node("fn", (str_helper, ("a",), validator_body(valid, invalid)), 0,
                               (0,), internal=True, tag_result="str"))
        if "try_str" in needed:
            valid = Node("ret", (Node("option_view", (param,), 0),), 0)
            invalid = Node("ret", (Node("option_view", (), 0),), 0)
            result.append(Node("fn", (try_str_helper, ("a",), validator_body(valid, invalid)), 0,
                               (0,), internal=True, tag_result="qW"))
    return tuple(result)


def to_ir(value):
    if isinstance(value, Node):
        if value.kind == "num":
            return ["num", str(value.args[0])]
        fields = ["local" if value.internal else value.kind, *(to_ir(arg) for arg in value.args)]
        if value.byte_params or value.mut_params or value.owns_signature or value.tagged_signature:
            fields.append(list(value.byte_params))
        if value.mut_params or value.owns_signature or value.tagged_signature:
            fields.append(list(value.mut_params))
        if value.owns_signature or value.tagged_signature:
            fields.extend((list(value.owner_params), value.owner_result))
        if value.tagged_signature:
            fields.append([value.tag_result, to_ir(value.tag_params)])
        return fields
    if isinstance(value, tuple):
        return [to_ir(item) for item in value]
    return value


def loop_transfers(value, depth=0):
    """Find transfers that target the loop immediately outside this syntax tree."""
    if isinstance(value, Node):
        if value.kind in JUMPS:
            if value.args[0] == depth:
                yield value.kind, depth
        else:
            yield from loop_transfers(value.args, depth + (value.kind in LOOPS))
    elif isinstance(value, tuple):
        for child in value:
            yield from loop_transfers(child, depth)


def always_returns(statements):
    if not statements:
        return False
    last = statements[-1]
    return (last.kind in {"ret", *JUMPS} or (last.kind == "if" and all(map(always_returns, last.args[1:])))
            or (last.kind == "match" and always_returns(last.args[3]) and always_returns(last.args[5]))
            or (last.kind in {"split", "array_split", "record_edit", "record_window"} and always_returns(last.args[4]))
            or (last.kind in {"while", "repeat"} and last.args[0].kind == "num" and last.args[0].args[0] != 0
                and not any(kind == "break" for kind, _ in loop_transfers(last.args[1])))
            or (last.kind == "repeat" and always_returns(last.args[1]) and not any(loop_transfers(last.args[1]))))


def pack(functions):
    def expr(node, minimum=1):
        kind, a = node.kind, node.args
        if kind == "bytes":
            return "b" + quote_bytes(bytes.fromhex(a[0]), compact_runs=True)
        if kind == "array_literal":
            return ":a" + a[0] + "(" + ",".join(array_literal_items(*a)) + ")"
        if kind in {"record_literal", "record_new"}:
            values = ",".join(record_literal_items(*a)) if a[1] else ""
            return ":" + a[0] + "(" + values + ")"
        if kind == "record_at":
            return ":" + a[0] + "@(" + expr(a[1]) + "," + expr(a[2]) + ")"
        if kind == "record_bytes":
            return "bytes_of(" + expr(a[0]) + ")"
        if kind in {"array_alloc", "array_clone"}:
            return ":o" + a[0] + "(" + expr(a[1]) + ")"
        if kind in {"num", "var"}:
            return str(a[0])
        if kind == "un":
            return a[0] + expr(a[1], 11)
        if kind == "call":
            return a[0] + "(" + ",".join(map(expr, a[1])) + ")"
        if kind == "alloc":
            return "[" + expr(a[0]) + "]"
        if kind == "move":
            return "&" + a[0]
        if kind == "typed_variant":
            tag, ctor, payload = a
            return ":" + tag + ctor + ("(" + expr(payload[0]) + ")" if payload else "")
        if kind == "variant":
            return ":" + a[0] + ("(" + expr(a[1][0]) + ")" if a[1] else "")
        if kind in {"len", "load", "slice", "tail", "array_len", "array_load", "array_slice", "array_tail", "record_load"}:
            index = ":".join(expr(item) for item in a[1:]) + (":" if kind in {"tail", "array_tail"} else "")
            return expr(a[0], 12) + "[" + index + "]"
        op, left, right = a
        level = PREC[op]
        result = expr(left, level) + op + expr(right, level + 1)
        return f"({result})" if level < minimum else result

    def block(statements):
        parts = ["{"]
        for index, node in enumerate(statements):
            kind, a = node.kind, node.args
            if kind == "ret":
                parts.append("^" + expr(a[0]))
            elif kind == "set":
                parts.append(a[0] + a[1] + expr(a[2]))
            elif kind in {"store", "array_store", "record_store"}:
                parts.append(a[0] + "[" + expr(a[1]) + "]=" + expr(a[2]))
            elif kind in JUMPS:
                parts.append(("$b," if kind == "break" else "$n,") + str(a[0]))
            elif kind in BULK:
                opcode = next(code for code, operation in CLASSIC_BULK.items() if operation == kind)
                parts.append(",".join(("$" + opcode, a[0], *(expr(value) for value in a[1:]))))
            elif kind == "do":
                parts.append("!" + expr(a[0]))
            elif kind == "trybind":
                parts.append("%" + a[0] + ":" + expr(a[1]))
            elif kind == "match":
                kind, value, yes_name, yes_body, no_name, no_body = a
                names = "," + yes_name + ("," + no_name if no_name else "")
                parts.append(("$r," if kind == "result" else "$q,") + expr(value) + names
                             + block(yes_body) + ":" + block(no_body))
            elif kind == "if":
                parts.append("?" + expr(a[0]) + block(a[1]))
                if a[2]:
                    parts.append(":" + block(a[2]))
            elif kind == "for":
                parts.append("@" + a[0] + ":" + expr(a[1]) + block(a[2]))
            elif kind in {"split", "array_split"}:
                source, pivot, left, right, body = a
                parts.append(f":{source},{left},{right}:" + expr(pivot) + block(body))
            elif kind == "record_edit":
                source, shape, at, row, body = a
                parts.append(f":{shape}@{source},{row}:" + expr(at) + block(body))
            else:
                parts.append(("~>" if kind == "repeat" else "~") + expr(a[0]) + block(a[1]))
            if kind in {"set", "ret", "store", "array_store", "record_store", "do", "trybind", *BULK, *JUMPS} and index + 1 < len(statements):
                parts.append(";")
        return "".join(parts) + "}"

    chunks = []
    for fn in functions:
        name, params, body = fn.args
        suffixes = {"result": ":r", "option": ":q", "char": ":char", "str": ":str", "bool": ":bool",
                    "String": ":String"} | {kind: ":" + kind for kind in FIXED_SCALARS | ARRAY_PARAMS.keys() | VECTOR_TYPES.keys() | TYPED_TAGS}
        tag_suffix = {i: ":" + ty if record_layout(ty) else suffixes[ty] for i, ty in fn.tag_params}
        signature = name + "(" + ",".join(p + (":o" if i in fn.owner_params else ":m" if i in fn.mut_params
                                                else ":b" if i in fn.byte_params else tag_suffix.get(i, ""))
                                           for i, p in enumerate(params)) + ")"
        if fn.owner_result:
            signature += ":o"
        if fn.tag_result:
            signature += ":" + fn.tag_result if owned_record(fn.tag_result) else suffixes[fn.tag_result]
        chunks.append("+" + signature + ";" if fn.kind == "extern"
                      else ("-" if fn.internal else "") + signature + block(body))
    return "".join(chunks)
