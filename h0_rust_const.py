"""Evaluate scalar Rust const expressions for a given pointer width."""

import operator
import re

from h0_syntax import decode_bytes


WIDTHS = {"u8": 8, "u16": 16, "u32": 32, "u64": 64}
LITERAL = re.compile(r"(0x[0-9a-fA-F]+|0o[0-7]+|0b[01]+|[0-9]+)(u64|u32|u16|usize|u8)?\Z")
LIMITS = {f"{kind}::{suffix}": (kind, value)
          for kind, width in WIDTHS.items() for suffix, value in (("MIN", 0), ("MAX", (1 << width) - 1))}
COMPARE = {"==": operator.eq, "!=": operator.ne, "<": operator.lt, ">": operator.gt,
           "<=": operator.le, ">=": operator.ge}
ARITHMETIC = {"+": operator.add, "-": operator.sub, "*": operator.mul,
              "/": operator.floordiv, "%": operator.mod, "&": operator.and_, "|": operator.or_,
              "^": operator.xor, "<<": operator.lshift, ">>": operator.rshift}
WRAPPING = {"wrapping_add": "+", "wrapping_sub": "-", "wrapping_mul": "*"}


def unsigned_literal(source):
    match = LITERAL.fullmatch(source.replace("_", ""))
    if match is None:
        return None
    digits, kind = match.groups()
    base = {"0x": 16, "0o": 8, "0b": 2}.get(digits[:2], 10)
    return kind, int(digits, base)


class Constants:
    def __init__(self, fail, aliases=None, *, associated=None, usize_bits=64):
        self.fail = fail
        self.aliases = aliases or {}
        self.associated = associated
        self.widths = WIDTHS | {"usize": usize_bits}
        self.limits = LIMITS | {"usize::MIN": ("usize", 0), "usize::MAX": ("usize", (1 << usize_bits) - 1),
                                "usize::BITS": ("u32", usize_bits)}
        self.declarations = {}
        self.values = {}
        self.active = set()
        self.functions = {}
        self.calls = {}
        self.active_calls = set()

    def for_usize(self, bits):
        """Evaluate the same declarations with an independent target and value cache."""
        target = Constants(self.fail, self.aliases, associated=self.associated, usize_bits=bits)
        target.aliases = self.aliases
        target.declarations = self.declarations
        target.functions = self.functions
        return target

    def reference(self, owner, spelling, node=None):
        if self.associated is not None and node is not None and node.type == "scoped_identifier":
            if key := self.associated(owner, node):
                return key
        scope = self.aliases.get(owner)
        return scope.get(spelling) if scope is not None else spelling

    def declare(self, name, kind, node):
        if kind not in self.widths and kind != "bool":
            self.fail(node, "const requires u8, u16, u32, u64, usize or bool")
        if name in self.declarations:
            self.fail(node, "duplicate Rust constant")
        self.declarations[name] = kind, node

    def evaluate(self, name, at):
        if name in self.active:
            self.fail(at, f"cyclic Rust constant {name!r}")
        if name not in self.values:
            kind, node = self.declarations[name]
            self.active.add(name)
            try:
                self.values[name] = self.expression(node, kind, name)[1]
            finally:
                self.active.remove(name)
        return self.values[name]

    def define_function(self, name, params, body):
        self.functions[name] = params, body

    def validate_functions(self):
        for name, (params, body) in self.functions.items():
            scope = dict.fromkeys(params, ("u64", 0))
            self.expression(body, "u64", name, scope=scope, live=False, tail=True)

    def invoke(self, name, arguments, at):
        key = name, arguments
        if key in self.calls:
            return self.calls[key]
        if key in self.active_calls:
            self.fail(at, f"recursive Rust const call repeats its arguments: {name!r}")
        if len(self.active_calls) >= 48 or len(self.calls) >= 10000:
            self.fail(at, "Rust const evaluation limit exceeded")
        params, body = self.functions[name]
        scope = {param: ("u64", arg) for param, arg in zip(params, arguments)}
        self.active_calls.add(key)
        try:
            result = self.expression(body, "u64", name, scope=scope, tail=True)[1]
            self.calls[key] = result
            return result
        finally:
            self.active_calls.remove(key)

    def expression(self, node, expected, owner, *, live=True, scope=None, tail=False):
        scope = {} if scope is None else scope

        def text(at):
            return at.text.decode("utf-8")

        def field(name):
            return node.child_by_field_name(name)

        def operands(at):
            return [child for child in at.named_children if child.type not in {"line_comment", "block_comment"}]

        def value(child, kind=None, run=live, *, tail_position=False):
            return self.expression(child, kind, owner, live=run, scope=scope, tail=tail_position)

        def spelling(at):
            return re.sub(r"\s+", "", text(at))

        def hint(at):
            match at.type:
                case "identifier" | "scoped_identifier" | "type_identifier":
                    raw = spelling(at)
                    if raw in scope:
                        return scope[raw][0]
                    return self.declarations.get(self.reference(owner, raw, at), self.limits.get(raw, (None,)))[0]
                case "integer_literal":
                    return (unsigned_literal(text(at)) or (None,))[0]
                case "char_literal" if text(at).startswith("b'"):
                    return "u8"
                case "boolean_literal":
                    return "bool"
                case "parenthesized_expression" | "unary_expression":
                    return hint(operands(at)[0])
                case "type_cast_expression":
                    return spelling(at.child_by_field_name("type"))
                case "binary_expression":
                    operation = text(at.child_by_field_name("operator"))
                    if operation in COMPARE or operation in {"&&", "||"}:
                        return "bool"
                    lhs = hint(at.child_by_field_name("left"))
                    return lhs if lhs or operation in {"<<", ">>"} else hint(at.child_by_field_name("right"))
                case "call_expression":
                    callee = at.child_by_field_name("function")
                    if spelling(callee) in self.functions:
                        return "u64"
                    if callee.type == "field_expression":
                        return hint(callee.child_by_field_name("value"))
                case _:
                    return None

        def binary_operation(left, op, right):
            compare = op in COMPARE
            boolean = op in {"&&", "||"}
            shift = op in {"<<", ">>"}
            kind = "bool" if boolean else (None if compare else expected)
            kind = kind or hint(left) or (None if shift else hint(right))
            lhs_kind, lhs = value(left, kind)
            rhs_kind, rhs = value(right, None if shift else lhs_kind or kind,
                                  live and (not boolean or bool(lhs) == (op == "&&")))
            operand_kind = lhs_kind or (None if shift else rhs_kind) or kind
            if not lhs_kind and operand_kind:
                _, lhs = value(left, operand_kind)
            if operand_kind is None or (not shift and rhs_kind not in {None, operand_kind}):
                self.fail(node, "const operands need compatible fixed-width types")
            if compare:
                return "bool", int(COMPARE[op](lhs, rhs))
            if boolean:
                return "bool", int((lhs and rhs) if op == "&&" else (lhs or rhs))
            if op not in ARITHMETIC or operand_kind not in self.widths and op not in {"&", "|", "^"}:
                self.fail(node, f"unsupported const operator {op!r}")
            if shift and rhs_kind not in {None, *self.widths}:
                self.fail(node, "const shift count must be unsigned")
            bits = self.widths.get(operand_kind, 1)
            if not live:
                return operand_kind, 0
            if op in {"/", "%"} and rhs == 0:
                self.fail(node, "Rust const division by zero")
            if shift and rhs >= bits:
                self.fail(node, "Rust const shift count overflows its operand")
            result = ARITHMETIC[op](lhs, rhs)
            return operand_kind, result & ((1 << bits) - 1) if shift else result

        match node.type:
            case "integer_literal":
                literal = unsigned_literal(text(node))
                if literal is None:
                    self.fail(node, "const literal must be an unsigned integer")
                kind, result = literal
                kind = kind or expected
                if kind == "bool":
                    self.fail(node, "integer literal cannot be bool")
                if kind and result >= 1 << self.widths[kind]:
                    self.fail(node, f"Rust const literal exceeds {kind}")
            case "boolean_literal":
                kind, result = "bool", int(text(node) == "true")
            case "char_literal" if text(node).startswith("b'"):
                try:
                    data = decode_bytes(text(node)[2:-1], rust=True)
                except ValueError as error:
                    self.fail(node, str(error))
                if len(data) != 1:
                    self.fail(node, "expected a single Rust byte")
                kind, result = "u8", data[0]
            case "identifier" | "scoped_identifier" | "type_identifier":
                raw = spelling(node)
                name = self.reference(owner, raw, node)
                if raw in scope:
                    kind, result = scope[raw]
                elif name in self.declarations:
                    kind = self.declarations[name][0]
                    result = self.evaluate(name, node) if live else 0
                elif raw in self.limits:
                    kind, result = self.limits[raw]
                else:
                    self.fail(node, f"unknown Rust constant {raw!r}")
            case "parenthesized_expression":
                return value(operands(node)[0], expected, tail_position=tail)
            case "block":
                scope = scope.copy()
                statements = operands(node)
                if not statements:
                    self.fail(node, "Rust const block needs a scalar result")
                for declaration in statements[:-1]:
                    if declaration.type != "let_declaration":
                        self.fail(declaration, "Rust const block supports local bindings before the result")
                    binding = declaration.child_by_field_name("pattern")
                    annotation = declaration.child_by_field_name("type")
                    initializer = declaration.child_by_field_name("value")
                    if (binding is None or binding.type != "identifier" or initializer is None
                            or any(child.type == "mutable_specifier" for child in operands(declaration))):
                        self.fail(declaration, "Rust const let requires an initialized scalar binding")
                    ty = spelling(annotation) if annotation is not None else None
                    if ty is not None and ty not in {*self.widths, "bool"}:
                        self.fail(annotation, "Rust const binding needs a fixed-width scalar type")
                    local = value(initializer, ty)
                    if local[0] not in {*self.widths, "bool"}:
                        self.fail(initializer, "Rust const binding needs a typed initializer")
                    scope[spelling(binding)] = local
                return value(statements[-1], expected, tail_position=tail)
            case "expression_statement":
                child, = operands(node)
                if not text(node).rstrip().endswith(";") or child.type == "return_expression":
                    return value(child, expected, tail_position=tail)
                self.fail(node, "Rust const block needs a scalar result")
            case "return_expression":
                children = operands(node)
                if not tail or len(children) != 1:
                    self.fail(node, "Rust const return needs a scalar value in tail position")
                return value(children[0], expected)
            case "if_expression":
                alternative = field("alternative")
                if alternative is None or expected not in {*self.widths, "bool"}:
                    self.fail(node, "Rust const if needs an else branch and an expected scalar type")
                _, condition = value(field("condition"), "bool")
                _, yes = value(field("consequence"), expected, live and bool(condition), tail_position=tail)
                _, no = value(operands(alternative)[0], expected, live and not condition, tail_position=tail)
                kind, result = expected, yes if condition else no
            case "binary_expression":
                left, right = field("left"), field("right")
                kind, result = binary_operation(left, text(field("operator")), right)
            case "unary_expression" if text(node.children[0]) == "!":
                kind, operand = value(operands(node)[0], expected)
                if kind not in {*self.widths, "bool"}:
                    self.fail(node, "const complement needs a fixed-width operand")
                result = ((1 << self.widths.get(kind, 1)) - 1) ^ operand
            case "type_cast_expression":
                kind = spelling(field("type"))
                input_kind, operand = value(field("value"))
                if kind not in self.widths or input_kind not in {*self.widths, "bool"}:
                    self.fail(node, "const cast needs a typed fixed-width source and unsigned destination")
                result = operand & ((1 << self.widths[kind]) - 1)
            case "call_expression":
                callee = field("function")
                args = operands(field("arguments"))
                if callee.type == "field_expression":
                    method = text(callee.child_by_field_name("field"))
                    receiver = callee.child_by_field_name("value")
                    counting = method in {"count_ones", "count_zeros", "leading_zeros", "trailing_zeros"}
                    kind, lhs = value(receiver, None if counting else expected)
                    if kind not in self.widths:
                        self.fail(receiver, "const integer methods need a fixed-width unsigned receiver")
                    width = self.widths[kind]
                    if counting and not args:
                        if method == "leading_zeros":
                            result = width - lhs.bit_length()
                        elif method == "trailing_zeros":
                            result = (lhs & -lhs).bit_length() - 1 if lhs else width
                        else:
                            ones = lhs.bit_count()
                            result = ones if method == "count_ones" else width - ones
                        kind = "u32"
                    elif method in {"rotate_left", "rotate_right"} and len(args) == 1:
                        _, shift = value(args[0], "u32")
                        shift = (shift if method == "rotate_left" else -shift) % width
                        result = ((lhs << shift) | (lhs >> (width - shift))) & ((1 << width) - 1)
                    elif method in WRAPPING and len(args) == 1:
                        _, rhs = value(args[0], kind)
                        result = ARITHMETIC[WRAPPING[method]](lhs, rhs) & ((1 << width) - 1)
                    else:
                        self.fail(node, "unsupported Rust const integer method or argument count")
                else:
                    name = spelling(callee)
                    if name not in self.functions or name in scope:
                        self.fail(callee, "call in a Rust const expression requires a supported const fn")
                    if len(args) != len(self.functions[name][0]):
                        self.fail(node, "incorrect Rust const fn argument count")
                    arguments = tuple(value(arg, "u64")[1] for arg in args)
                    kind, result = "u64", self.invoke(name, arguments, node) if live else 0
            case _:
                self.fail(node, f"unsupported Rust const expression {node.type}")
        if expected and kind != expected:
            self.fail(node, f"expected a Rust {expected} const expression")
        if live and kind in self.widths and not 0 <= result < 1 << self.widths[kind]:
            self.fail(node, f"Rust const arithmetic overflows {kind}")
        return kind, result if live else 0
