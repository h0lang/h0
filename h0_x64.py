"""Compile checked H0 directly to Windows x86-64 machine code."""
from bisect import bisect_left
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, replace
from itertools import accumulate
import re
from struct import pack

from h0_float import FLOAT_BINARY, FLOAT_CASTS, FLOAT_COMPARE, FLOAT_WIDTHS
from h0_guard import PARALLEL_PREFIX, PROTECT, guarded_callbacks
from h0_host import FILE_REPLACE, check_operation, operation_name
from h0_opt import (BLOCK_FIELDS, added_value, alternating_byte_pair, argument_selection, ascii_prefix_entry, bit_field, borrowed_byte_index, borrowed_byte_store, borrowed_byte_update, borrowed_length_result, borrowed_length_selection, borrowed_prefix_copy,
                    borrowed_prefix_copy_leaf, byte_extremum_reduction, byte_product_reduction, byte_update_loop, byte_predicate_loop, byte_prefix_entry,
                    byte_rotate_xor_pattern, byte_scan, byte_sum_target, byte_xor_reduction, checked_byte_view, checked_countdown, checked_decimal_formatter, checked_decimal_parser, checked_word_read, checked_word_store,
                    combine_unsigned_width_checks, compact_private_calls, condition_upper_bounds,
                    counted_index_sum, find_return_table, fold_constants, fuse_affix_strips, immediate_on_right, indexed_byte_product,
                    initializes_buffer, inline_borrowed_expressions, inline_loop_calls, invariant_scalar_update, little_endian_word_read, literal_read,
                    loop_length_views, lower_tail_recursion, masked_element_reduction, nodes, pack_static_bytes, paired_byte_reduction,
                    population_parity, predicated_update, prefix_xor_argument, prefix_xor_count, prepare_anchored_byte_searches, prepare_word_lower_bounds, project_checked_word_reads, reachable_functions,
                    record_loop_bounds, reflected_crc32, reflected_crc_table, scalar_bitwise_fold, scalar_upper_bound, sign_extension, signed_comparison_operands, square_sum_accumulator, square_sum_entry,
                    stored_remainder_and_quotient, substitute_scalar, total_index_bound, unsigned_division_operands, unsigned_or_width, utf8_tail_table,
                    utf8_triples_table, word_sum_reduction)
from h0_pe import align, image
from h0_syntax import ARRAY_SHIFTS, ARRAY_WIDTHS, BIG_ENDIAN_LOADS, BIG_ENDIAN_STORES, ELEMENT_LOADS, ELEMENT_STORES, H0Error, INTRINSICS, JUMPS, LOOPS, MAX, MEMORY_LOADS, MEMORY_STORES, Node, VARIANTS, VECTOR_TYPES, VIEW_OPTIONS, always_returns, to_ir
from h0_syntax import WIN32_PROC_PREFIX, WIN32_VIEWPTR

RAX, RCX, RDX, RSP, R8, R9, R10, R11 = 0, 1, 2, 4, 8, 9, 10, 11
# Small dispatches retain direct branches. The table pays off at higher fan-out.
JUMP_TABLE_MIN = 24
RSI, RDI = 6, 7
NONVOLATILE = (3, 12, 13, 14, 15, RSI, RDI)
ARGUMENTS = (RCX, RDX, R8, R9)
EQ, NE, BELOW, ABOVE_EQ, BELOW_EQ, ABOVE, SIGN = 4, 5, 2, 3, 6, 7, 8
SIGNED_LE, SIGNED_GT = 14, 15
CONDITIONS = {"==": EQ, "!=": NE, "<": BELOW, ">=": ABOVE_EQ, "<=": BELOW_EQ, ">": ABOVE}
SIGNED_CONDITIONS = {"<": 12, ">=": 13, "<=": SIGNED_LE, ">": SIGNED_GT}
FLOAT_ARITHMETIC = {"+": 0x58, "-": 0x5c, "*": 0x59, "/": 0x5e}
BINARY = {"+": b"\x01", "-": b"\x29", "&": b"\x21", "|": b"\x09", "^": b"\x31"}
VALUE_OPERAND = {op: bytes((code[0] + 2,)) for op, code in BINARY.items()} | {"*": b"\x0f\xaf"}
IMMEDIATE = {"+": 0, "|": 1, "&": 4, "-": 5, "^": 6}
MODULE = "KERNEL32.dll"
WINSOCK = "WS2_32.dll"
WIN32_IMPORT = re.compile(r"win32_([A-Za-z][A-Za-z0-9]*)__([A-Za-z_][A-Za-z0-9_]*)")
LINUX_IMPORT = re.compile(r"linux_([A-Za-z][A-Za-z0-9_]*)_([0-9]+)__([A-Za-z_][A-Za-z0-9_]*)")
LINUX_LIBC_IMPORT = re.compile(r"linux_libc__([A-Za-z_][A-Za-z0-9_]*)")
# Serializing CPUID probes only pay off on large inputs.
WORD_SUM_AVX2_BYTES = 65536
BYTE_PRODUCT_AVX2_BYTES = 65536


def assigns(value, name):
    if isinstance(value, Node):
        return (value.kind == "set" and value.args[0] == name) or assigns(value.args, name)
    return isinstance(value, tuple) and any(assigns(item, name) for item in value)


def strided_index(index):
    offset = 0
    if index.kind == "bin" and index.args[0] == "+":
        _, index, field = immediate_on_right(index.args)
        if field.kind != "num":
            return None
        offset, = field.args
    if index.kind != "bin":
        return None
    match immediate_on_right(index.args):
        case ("<<", Node("var", (name,)), Node("num", (shift,))) if 1 <= shift <= 3:
            return name, shift, offset
        case ("*", Node("var", (name,)), Node("num", (stride,))) if stride in (2, 4, 8):
            return name, stride.bit_length() - 1, offset
    return None


def strided_reads(body, index, views):
    if not views:
        return None
    reads = Counter()
    for position, node in enumerate(nodes(body)):
        if position == 64:
            return None
        if node.kind in LOOPS | {"split", "record_window", "match", "trybind", "move"}:
            return None
        if field := record_field(node, index):
            reads[field[:2]] += 1
    for (view, shift), count in reads.most_common():
        if count > 1 and view in views and not assigns(body, view):
            return view, shift
    return None


def record_field(value, index):
    match value:
        case Node("load", (source, address)):
            width = 1
        case Node("call", (name, (source, address))) if name in MEMORY_LOADS and name not in ELEMENT_LOADS and name not in BIG_ENDIAN_LOADS:
            width = MEMORY_LOADS[name]
        case _:
            return None
    if source.kind == "var" and (field := strided_index(address)) is not None:
        name, shift, offset = field
        if name == index and offset + width <= 1 << shift:
            return source.args[0], shift, offset, width
    return None


def record_test(node, index):
    negate = node.kind == "un" and node.args[0] == "!"
    value = node.args[1] if negate else node
    if value.kind == "bin" and value.args[0] in {"==", "!="}:
        op, expr, key = immediate_on_right(value.args)
        equal = (op == "==") != negate
    else:
        expr, key, equal = value, Node("num", (0,), value.pos), negate

    def read(expr):
        mask = MAX
        if expr.kind == "bin" and expr.args[0] == "&":
            _, expr, bits = immediate_on_right(expr.args)
            if bits.kind != "num":
                return None, 0
            mask = bits.args[0]
        field = record_field(expr, index)
        return (field, mask & ((1 << (field[3] * 8)) - 1)) if field else (None, 0)

    field, mask = read(expr)
    if field is None and expr is not value:
        field, mask = read(key)
        key = expr
    if field is None or field[3] not in (1, 2) or not mask:
        return None
    if not equal:
        if mask & (mask - 1) or key.kind != "num" or key.args[0] not in (0, mask):
            return None
        key = Node("num", (key.args[0] ^ mask,), key.pos)
    if (key.kind == "num" and key.args[0] & ~mask) or (key.kind == "var" and mask != (1 << (field[3] * 8)) - 1):
        return None
    return (field, mask, key) if key.kind in {"num", "var"} else None


def record_helpers(functions, reserved):
    """Describe helper expressions whose reads fit within one complete record."""
    helpers = {}
    for fn in functions:
        name, params, body = fn.args
        if (fn.kind != "fn" or not fn.internal or name in reserved or fn.byte_params != (0,)
                or fn.mut_params or fn.tagged_signature or fn.owns_signature or len(params) != 2
                or not 2 <= len(body) <= 3 or body[-1].kind != "ret"):
            continue
        view, index = params
        bindings = {param: Node("var", (param,), fn.pos) for param in params}
        prefix = []
        for stmt in body[:-1]:
            if stmt.kind != "set" or stmt.args[1] != "=" or stmt.args[0] in bindings:
                break
            key, _, value = stmt.args
            field = record_field(value, index)
            if field is None or field[0] != view:
                break
            prefix.append(field)
            bindings[key] = value
        else:
            ret = body[-1].args[0]
            if any(node.kind not in {"var", "num", "un", "bin", "load", "call"}
                   or node.kind == "var" and node.args[0] not in bindings
                   or node.kind == "call" and node.args[0] not in {*MEMORY_LOADS, "select"} for node in nodes(ret)):
                continue
            expr = substitute_scalar(ret, bindings)
            inputs = [record_field(node, index) for node in nodes(expr) if node.kind == "load"
                      or node.kind == "call" and node.args[0] in MEMORY_LOADS]
            if all(field and field[:2] == prefix[0][:2] for field in (*prefix, *inputs)):
                helpers[name] = params, expr, prefix[0][1]
    return helpers


@dataclass(frozen=True)
class RecordReduction:
    target: str
    view: str
    shift: int
    mask: int
    expected: int
    keys: tuple
    amount: int | None
    offset: int
    width: int
    exclude: tuple | None
    ordered: tuple | None
    difference: bool
    maximum: bool
    temporary: str | None


def maximum_update(statement):
    match statement:
        case Node("if", (Node("bin", (op, a, b)), (Node("set", (target, "=", selected)),), ())):
            if op in {"<", "<="}:
                op, a, b = ({"<": ">", "<=": ">="}[op], b, a)
            if op in {">", ">="} and b.kind == "var" and b.args == (target,) and to_ir(a) == to_ir(selected):
                return target, selected
    return None


def record_maximum(index, body):
    predicate = None
    if len(body) == 1 and (direct := maximum_update(body[0])):
        return (*direct, predicate, None)
    if len(body) == 1 and body[0].kind == "if" and not body[0].args[2]:
        predicate, body, _ = body[0].args
    if len(body) == 1 and (direct := maximum_update(body[0])):
        return (*direct, predicate, None)
    if len(body) == 2 and body[0].kind == "set" and (update := maximum_update(body[1])):
        name, op, value = body[0].args
        target, chosen = update
        if op == "=" and name not in {target, index} and chosen.kind == "var" and chosen.args == (name,):
            return target, value, predicate, name
    return None


def masked_record_reduction(index, body, helpers=None):
    maximum = record_maximum(index, body)
    if not maximum and len(body) != 1:
        return None
    helper_views = set()

    def expose(value):
        if helpers and value.kind == "call" and (helper := helpers.get(value.args[0])):
            args = value.args[1]
            if len(args) == 2 and args[0].kind == "var" and args[1].kind == "var" and args[1].args == (index,):
                params, expr, shift = helper
                helper_views.add((args[0].args[0], shift))
                return substitute_scalar(expr, dict(zip(params, args)))
        return value

    statement = body[0]
    temporary = None
    if maximum:
        target, selected, test, temporary = maximum
    elif update := predicated_update(statement):
        target, op, test, selected, default = update
        if op != "+=" or default.kind != "num" or default.args != (0,):
            return None
    elif statement.kind == "set":
        target = statement.args[0]
        term = added_value(statement, target)
        if term is None:
            return None
        term = expose(term)
        if term.kind == "call" and term.args[0] == "select":
            test, selected, default = term.args[1]
            if default.kind != "num" or default.args != (0,):
                return None
        else:
            if not (term.kind == "bin" and term.args[0] in {"==", "!=", "&&"}
                    or term.kind == "un" and term.args[0] == "!"):
                return None
            test, selected = term, Node("num", (1,), term.pos)
    else:
        return None
    if target == index:
        return None

    fields = None
    selected = expose(selected)
    pending = [test] if test is not None else []
    if selected.kind == "call" and selected.args[0] == "select":
        extra, value, fallback = selected.args[1]
        if fallback.kind == "num" and fallback.args == (0,):
            pending.append(extra)
            selected = value
    mask = expected = 0
    keys = []
    exclude = ordered = None
    while pending:
        condition = expose(pending.pop())
        if condition.kind == "bin" and condition.args[0] == "&&":
            pending.extend(condition.args[1:])
            continue
        match = record_test(condition, index)
        if not match:
            if condition.kind != "bin":
                return None
            op, left, right = immediate_on_right(condition.args)
            if op == "<":
                op, left, right = ">", right, left
            first, second = record_field(left, index), record_field(right, index)
            if first is None or first[3] != 2 or (fields is not None and fields != first[:2]):
                return None
            fields = first[:2]
            if op == "!=" and right.kind == "num" and right.args[0] <= 65535 and exclude is None:
                exclude = first[2], right.args[0]
            elif op == ">" and second and second[:2] == fields and second[3] == 2 and ordered is None:
                ordered = first[2], second[2]
            else:
                return None
            continue
        (view, shift, offset, _), bits, key = match
        if fields is not None and fields != (view, shift):
            return None
        fields = view, shift
        bit = offset * 8
        if mask & (bits << bit):
            return None
        mask |= bits << bit
        if key.kind == "num":
            expected |= key.args[0] << bit
        elif key.args[0] in {index, target}:
            return None
        else:
            keys.append((key.args[0], bit, bits))

    amount = selected.args[0] if selected.kind == "num" else None
    if maximum and amount is not None:
        return None
    difference = False
    offset = width = 0
    if amount is None:
        if selected.kind == "call" and selected.args[0] == "widen":
            selected, = selected.args[1]
        if ordered is not None:
            if selected.kind != "bin" or selected.args[0] != "-":
                return None
            left, right = (record_field(arg, index) for arg in selected.args[1:])
            if (left, right) != ((*fields, ordered[0], 2), (*fields, ordered[1], 2)):
                return None
            difference = True
        else:
            field = record_field(selected, index)
            if (field is None or (fields is not None and field[:2] != fields)
                    or ((maximum or exclude is not None) and field[3] > 2)):
                return None
            view, shift, offset, width = field
            fields = view, shift
    if fields is None or helper_views - {fields}:
        return None
    view, shift = fields
    return RecordReduction(target, view, shift, mask, expected, tuple(keys), amount, offset, width,
                           exclude, ordered, difference, maximum is not None, temporary)


def request_record_proofs(functions, reserved, helpers=None):
    requested = set()
    for fn in functions:
        name, params, body = fn.args
        if fn.kind != "fn" or name in reserved:
            continue
        views = {params[i] for i in fn.byte_params if i not in fn.mut_params}
        if not views:
            continue
        pending = list(body)
        while pending:
            loop = pending.pop()
            for field in BLOCK_FIELDS.get(loop.kind, ()):
                pending.extend(loop.args[field])
            if loop.kind == "for":
                index, limit, steps = loop.args
                reduction = masked_record_reduction(index, steps, helpers)
                fields = ((reduction.view, reduction.shift) if reduction and reduction.view in views
                          else strided_reads(steps, index, views))
                if fields and not assigns(steps, index):
                    view, shift = fields
                    if view not in loop_length_views(limit, shift):
                        requested.add(id(loop))
    return requested


def scalar_immediate(op, value):
    return (op in {"<<", ">>"} or (op == "&" and value <= 0xffffffff)
            or ((op in IMMEDIATE or op == "*" or op in CONDITIONS)
                and (value < 1 << 31 or value >= (1 << 64) - (1 << 31))))


def test_mask_width(mask):
    if mask < 1 << 8:
        return 1
    if mask < 1 << 16:
        return 2
    if mask < 1 << 32:
        return 4
    if mask >= (1 << 64) - (1 << 31):
        return 8
    return None


def condition_mask(test):
    condition = NE
    if test.kind == "bin" and test.args[0] in {"==", "!="}:
        op, value, zero = immediate_on_right(test.args)
        if zero.kind != "num" or zero.args[0]:
            return None
        test = value
        condition = CONDITIONS[op]
    if field := bit_field(test):
        source, offset, width = field
        return source, ((1 << width) - 1) << offset, condition
    if test.kind == "bin":
        op, source, immediate = immediate_on_right(test.args)
        if immediate.kind == "num":
            if op == "&" and immediate.args[0]:
                return source, immediate.args[0], condition
            if op == ">>" and (shift := immediate.args[0] & 63):
                return source, (MAX << shift) & MAX, condition
    return None


def float_bits_operand(node, width):
    bits = (1 << width) - 1
    while node.kind == "bin":
        op, operand, mask = immediate_on_right(node.args)
        if op != "&" or mask.kind != "num" or mask.args[0] & bits != bits:
            break
        node = operand
    return node


def float_registers(node, width):
    node = float_bits_operand(node, width)
    if node.kind in {"var", "num"}:
        return 1
    if (node.kind == "call" and FLOAT_WIDTHS.get(node.args[0]) == width
            and FLOAT_BINARY.get(node.args[0]) in FLOAT_ARITHMETIC):
        left, right = node.args[1]
        return max(float_registers(left, width), 1 + float_registers(right, width))
    return 7  # A general expression may clobber every volatile XMM register.


def float_leaf(node, width):
    node = float_bits_operand(node, width)
    return (node.kind, node.args[0]) if node.kind in {"var", "num"} else None


def float_leaves(node, width):
    node = float_bits_operand(node, width)
    if key := float_leaf(node, width):
        yield key
    else:
        for operand in node.args[1]:
            yield from float_leaves(operand, width)


def specialize_float_cast(name, operand):
    if name == "f64_from_u64" and scalar_upper_bound(operand) < 1 << 63:
        return "f64_from_i64"
    return name


def leaf_scalar(node):
    """Expressions that need no stack space and preserve argument registers."""
    if operand := population_parity(node):
        return leaf_scalar(operand)
    if node.kind == "un":
        return leaf_scalar(node.args[1])
    if node.kind == "call" and node.args[0] in FLOAT_BINARY:
        left, right = node.args[1]
        width = FLOAT_WIDTHS[node.args[0]]
        return max(float_registers(left, width), 1 + float_registers(right, width)) <= 6
    if node.kind == "call" and node.args[0] in FLOAT_CASTS:
        name, (operand,) = node.args
        return (specialize_float_cast(name, operand) in {"f64_from_i64", "f64_from_f32", "f64_to_f32"}
                and leaf_scalar(operand))
    if node.kind == "call" and node.args[0] == "rol":
        value, count = node.args[1]
        return count.kind == "num" and leaf_scalar(value)
    if node.kind == "bin":
        op, left, right = immediate_on_right(node.args)
        if operands := signed_comparison_operands(op, left, right):
            left, right = operands
        if op in {"&&", "||"}:
            return leaf_scalar(left) and leaf_scalar(right)
        if op == "-" and left.kind == "num" and scalar_immediate("+", left.args[0]):
            return leaf_scalar(right)
        return ((right.kind == "num" and scalar_immediate(op, right.args[0])
                 or right.kind == "var" and (op in VALUE_OPERAND or op in CONDITIONS)) and leaf_scalar(left))
    return node.kind in {"num", "var"}


def division_pair(first, second):
    if first.kind != "set" or second.kind != "set":
        return None
    quotient, first_op, div = first.args
    remainder, second_op, rem = second.args
    if first_op != "=" or second_op != "=" or div.kind != "call" or rem.kind != "call":
        return None
    if div.args[0] != "sdiv" or rem.args[0] != "srem":
        return None
    operands = div.args[1]
    for part in nodes(operands):
        if part.kind == "call" and part.args[0] in {"sar", "rol", "pop"}:
            continue
        if part.kind not in {"bin", "un", "num", "var"} or (part.kind == "var" and part.args[0] == quotient):
            return None
    if to_ir(operands) == to_ir(rem.args[1]):
        return quotient, remainder, operands
    return None


def dynamic_unsigned_division_operands(left, right, excluded=()):
    operands = unsigned_division_operands(left, right, excluded)
    return operands if operands and operands[1].kind != "num" else None


def signed_reciprocal(divisor):
    """Find an upward-rounded multiplier with at most one unit of error in x*m*d/2**k."""
    for exponent in range(64, 127):
        scale = 1 << exponent
        multiplier = (scale + divisor - 1) // divisor
        if multiplier > MAX:
            break
        # Positive inputs are strictly below 2**63. At the negative endpoint,
        # reaching the next integer exactly is valid because we take the ceiling.
        if multiplier * divisor - scale <= scale >> 63:
            return multiplier, exponent - 64
    return None


def unsigned_reciprocal(divisor):
    for shift in range(divisor.bit_length()):
        scale = 1 << (64 + shift)
        multiplier = (scale + divisor - 1) // divisor
        if multiplier > MAX:
            break
        # The upward error stays below the smallest gap to the next quotient.
        if MAX * (multiplier * divisor - scale) < scale:
            return multiplier, shift
    return None


def unsigned_constant_divisor(node):
    if node.kind == "bin" and node.args[0] in {"/", "%"}:
        divisor = node.args[2]
        if divisor.kind == "num" and divisor.args[0] > 1:
            return divisor.args[0]
    return None


def byte_fill_pattern(statement, view, index, scope):
    if statement.kind != "store":
        return None
    target, offset, value = statement.args
    if target != view or offset.kind != "var" or offset.args != (index,):
        return None
    key = Node("num", (0,), value.pos)
    if value.kind == "bin" and value.args[0] == "^":
        _, value, key = value.args
        if key.kind != "num" and (key.kind != "var" or key.args[0] not in scope):
            return None
    stride = 1
    if value.kind == "bin" and value.args[0] == "*":
        _, value, factor = value.args
        if factor.kind != "num":
            return None
        stride = factor.args[0] & 255
    return (stride, key) if value.kind == "var" and value.args == (index,) else None


def affine_local(statement, rest, index, scope):
    if statement.kind != "set":
        return None
    target, update, rhs = statement.args
    if update != "=" or target in scope or target == index or assigns(rest, target):
        return None
    if rhs.kind != "bin" or rhs.args[0] != "+":
        return None
    _, product, seed = rhs.args
    if product.kind != "bin" or product.args[0] != "*" or seed.kind not in {"num", "var"}:
        return None
    if seed.kind == "var" and (seed.args[0] not in scope or assigns(rest, seed.args[0])):
        return None
    _, counter, stride = product.args
    if counter.kind == "var" and counter.args == (index,) and stride.kind == "num":
        return target, seed, stride.args[0]
    return None


def register_plan(params, pairs, body, paired, *, calls=False, reserved=()):
    weights = {}
    views = {params[i] for i in pairs}

    def visit(value, weight):
        nonlocal calls
        if isinstance(value, tuple):
            for child in value:
                visit(child, weight)
        elif isinstance(value, Node):
            kind, args = value.kind, value.args
            if kind in {"var", "set", "for"}:
                weights[args[0]] = weights.get(args[0], 0) + weight
            if kind == "set":
                rhs = args[2]
                if rhs.kind in {"alloc", "move", "variant", "slice", "tail", "array_slice", "array_tail", "array_range", "bytes"} or (rhs.kind == "call" and rhs.args[0] in paired):
                    views.add(args[0])
            if kind in {"len", "load", "slice", "tail", "array_slice", "array_tail", "array_range"} and args[0].kind == "var":
                views.add(args[0].args[0])
            if kind in {"split", "array_split"}:
                views.update((args[0], args[2], args[3]))
            if kind == "record_window":
                views.update((args[0], args[3]))
            calls |= kind == "call" and args[0] not in INTRINSICS and args[0] not in ELEMENT_LOADS
            visit(args, min(weight * 8, 4096) if kind in LOOPS else weight)

    visit(body, 1)
    bank = (reg for reg in (NONVOLATILE if calls else (R10, R11, *NONVOLATILE)) if reg not in reserved)
    locations = {}
    for name in sorted(weights, key=weights.get, reverse=True):
        if weights[name] < 2:
            break
        for component in range(2 if name in views else 1):
            reg = next(bank, None)
            # Caller-saved registers in leaf functions need no prologue save.
            if reg is None or (reg in NONVOLATILE and weights[name] < 8):
                return locations
            locations[name, component] = ~reg
    return locations


class Code:
    def __init__(self):
        self.data = bytearray()
        self.labels = {}
        self.references = []
        self.trap_guards = set()
        self.zero_slots = {}
        self.literals = {}
        self.imports = {}
        self.functions = []
        self.stack_shrinks = {}
        self.table_entries = {}
        self.prefix_transfer = None
        self.uninitialized_heap = None
        self.vector_reallocator = None
        self.avx2_probe = None

    def emit(self, *chunks):
        for chunk in chunks:
            self.data.extend(chunk)

    def mark(self, label):
        self.labels[label] = len(self.data)

    def rel(self, opcode, label):
        self.references.append((len(self.data), opcode, label))
        self.emit(opcode)
        self.emit(bytes(4))

    def jump(self, label, condition=None, *, trap_guard=False):
        if trap_guard:
            self.trap_guards.add(len(self.data))
        self.rel(b"\xe9" if condition is None else bytes((0x0f, 0x80 + condition)), label)

    def table_entry(self, base, target):
        self.table_entries[len(self.data)] = base, target
        self.emit(bytes(4))

    def call_import(self, module, name, *, tail=False):
        self.emit(b"\xff\x25" if tail else b"\xff\x15")
        self.imports.setdefault((module, name), []).append(len(self.data))
        self.emit(bytes(4))

    def zero_address(self, reg, slot):
        """Load the RIP-relative address of an eight-byte writable PE slot."""
        self.rex(True, reg, 0)
        self.emit(bytes((0x8d, ((reg & 7) << 3) | 5)))
        self.zero_slots.setdefault(slot, []).append(len(self.data))
        self.emit(bytes(4))

    def rex(self, wide, reg, rm):
        prefix = 0x40 | (int(wide) << 3) | ((reg >> 3) << 2) | (rm >> 3)
        if prefix != 0x40:
            self.emit(bytes((prefix,)))

    def regs(self, opcode, rm, reg, wide=True):
        self.rex(wide, reg, rm)
        self.emit(opcode, bytes((0xc0 | ((reg & 7) << 3) | (rm & 7),)))

    @staticmethod
    def displacement(base, offset):
        if not offset and base & 7 != 5:
            return 0, b""
        if -128 <= offset <= 127:
            return 0x40, pack("<b", offset)
        return 0x80, pack("<i", offset)

    def mem(self, opcode, reg, base, offset, wide=True):
        self.rex(wide, reg, base)
        mode, displacement = self.displacement(base, offset)
        self.emit(opcode, bytes((mode | ((reg & 7) << 3) | (base & 7),)))
        if base & 7 == RSP:
            self.emit(b"\x24")
        self.emit(displacement)

    def load(self, reg, offset):
        self.mem(b"\x8b", reg, RSP, offset)

    def save(self, offset, reg=RAX):
        self.mem(b"\x89", reg, RSP, offset)

    def mov(self, dst, src, *, wide=True):
        if dst != src:
            self.regs(b"\x89", dst, src, wide=wide)

    def byte_at(self, reg, base, index, *, write=None):
        self.indexed_mem(write if write is not None else b"\x0f\xb6", reg, base, index, wide=False,
                         byte_register=write is not None)

    def indexed_mem(self, opcode, reg, base, index, offset=0, *, wide=True, byte_register=False, shift=0):
        rex = 0x40 | (int(wide) << 3) | ((reg >> 3) << 2) | ((index >> 3) << 1) | (base >> 3)
        if rex != 0x40 or (byte_register and reg >= 4):
            self.emit(bytes((rex,)))
        mode, displacement = self.displacement(base, offset)
        self.emit(opcode, bytes((mode | ((reg & 7) << 3) | 4, (shift << 6) | ((index & 7) << 3) | (base & 7))),
                  displacement)

    def scaled_sum(self, dest, source, factor, bias):
        """LEA dest, [source + source * (factor - 1) + bias]."""
        mode, displacement = self.displacement(source, bias)
        rex = 0x48 | (dest >> 3) << 2 | (source >> 3) * 3
        modrm = mode | (dest & 7) << 3 | 4
        scale = (factor - 1).bit_length() - 1
        sib = scale << 6 | (source & 7) << 3 | (source & 7)
        self.emit(bytes((rex, 0x8d, modrm, sib)), displacement)

    def index_sum(self, scratch=RCX):
        # Divide the even factor before multiplying modulo 2**64.
        self.mem(b"\x8d", scratch, RAX, -1)
        self.imm8(scratch, 1, 1)  # (n - 1) | 1
        self.regs(b"\xd1", RAX, 5)  # floor(n / 2)
        self.regs(b"\x0f\xaf", scratch, RAX)

    def prefix_xor(self, count, previous, mask):
        self.mem(b"\x8d", previous, count, -1)
        self.mov(RAX, count)
        self.regs(b"\xd1", RAX, 5)  # shr rax, 1: carry gets the low bit.
        self.regs(b"\x19", mask, mask)  # sbb: expand carry to a mask.
        self.regs(BINARY["&"], mask, previous)
        self.mask(RAX, 1)
        self.regs(BINARY["|"], RAX, mask)

    def square_sum(self):
        self.scaled_sum(RDX, RAX, 2, -1)
        self.index_sum()
        self.regs(b"\x0f\xaf", RDX, RAX)
        self.immediate(RCX, 0xaaaaaaaaaaaaaaab)  # inverse of 3 modulo 2**64
        self.regs(b"\x0f\xaf", RCX, RAX)

    def mask(self, reg, value):
        if value == 0xffffffff:
            self.regs(b"\x89", reg, reg, wide=False)  # Clear the upper word.
        elif value <= 127:
            self.regs(b"\x83", reg, 4, wide=False)
            self.emit(bytes((value,)))
        elif reg == RAX:
            self.emit(b"\x25", pack("<I", value))
        else:
            self.regs(b"\x81", reg, 4, wide=False)
            self.emit(pack("<I", value))

    def immediate(self, reg, value):
        wide = value > 0xffffffff
        self.rex(wide, 0, reg)
        self.emit(bytes((0xb8 + (reg & 7),)), pack("<Q" if wide else "<I", value))

    def imm8(self, reg, group, value):
        self.regs(b"\x83", reg, group)
        self.emit(pack("<b", value))

    def swap_accumulator_bytes(self, width):
        if width == 2:
            self.emit(b"\x86\xe0")  # xchg al, ah
        else:
            self.rex(width == 8, 0, RAX)
            self.emit(b"\x0f\xc8")  # bswap eax/rax

    def compare_immediate(self, reg, value):
        if value == 0:
            self.test(reg)
        elif value <= 127:
            self.imm8(reg, 7, value)
        else:
            self.regs(b"\x81", reg, 7)
            self.emit(pack("<I", value))

    def test(self, reg=RAX):
        self.regs(b"\x85", reg, reg)

    def test_immediate(self, reg, width, mask, offset=None):
        if width == 2:
            self.emit(b"\x66")
        opcode = b"\xf6" if width == 1 else b"\xf7"
        if offset is not None:
            self.mem(opcode, 0, reg, offset, wide=width == 8)
        elif reg == RAX:
            self.rex(width == 8, 0, reg)
            self.emit(b"\xa8" if width == 1 else b"\xa9")
        else:
            if width == 1 and 4 <= reg < 8:
                self.emit(b"\x40")
            self.regs(opcode, reg, 0, wide=width == 8)
        size = min(width, 4)
        self.emit((mask & ((1 << (size * 8)) - 1)).to_bytes(size, "little"))

    def count_leading_zeros(self):
        self.immediate(RCX, 127)
        self.regs(b"\x0f\xbd", RAX, RAX)  # bsr rax, rax
        self.regs(b"\x0f\x44", RCX, RAX)  # cmovz rax, rcx
        self.imm8(RAX, 6, 63)  # XOR computes 63 - index, or 64 for 127.

    def count_trailing_zeros(self):
        self.immediate(RCX, 64)
        self.regs(b"\x0f\xbc", RAX, RAX)  # bsf rax, rax
        self.regs(b"\x0f\x44", RCX, RAX)  # cmovz rax, rcx

    def population_parity(self, scratch, width):
        for shift in (32, 16):
            if width > shift:
                self.mov(scratch, RAX)
                self.regs(b"\xc1", scratch, 5, wide=shift == 32)
                self.emit(bytes((shift,)))
                self.regs(b"\x31", RAX, scratch, wide=False)
        if width > 8:
            self.emit(b"\x30\xe0")  # xor al, ah
        else:
            self.emit(b"\x84\xc0")  # test al, al
        self.setcc(11)  # setnp, the parity flag is clear for an odd byte

    def compare(self, left, right):
        self.regs(b"\x39", left, right)

    def setcc(self, condition):
        self.emit(bytes((0x0f, 0x90 + condition, 0xc0)), b"\x0f\xb6\xc0")

    @staticmethod
    def stack_adjustment(frame, allocate):
        if not frame:
            return b""
        group = b"\xec" if allocate else b"\xc4"
        if frame < 128:
            return b"\x48\x83" + group + pack("<B", frame)
        return b"\x48\x81" + group + pack("<I", frame)

    def epilogue(self, frame, saved=()):
        self.emit(self.stack_adjustment(frame, False))
        for reg, _ in reversed(saved):
            self.rex(False, 0, reg)
            self.emit(bytes((0x58 | (reg & 7),)))
        self.emit(b"\xc3")

    def function(self, name, frame, registers=()):
        self.mark(name)
        saved = []
        for reg in registers:
            self.rex(False, 0, reg)
            self.emit(bytes((0x50 | (reg & 7),)))
            saved.append((reg, len(self.data) - self.labels[name]))
        if frame is None:
            self.emit(b"\x48\x81\xec", bytes(4))
        else:
            self.emit(self.stack_adjustment(frame, True))
        return tuple(saved)

    def set_frame(self, at, frame):
        adjustment = self.stack_adjustment(frame, True)
        if len(adjustment) == 7:
            self.data[at:at + 7] = adjustment
        else:
            self.stack_shrinks[at] = adjustment

    def end_function(self, name, frame, saved=()):
        prologue = (saved[-1][1] if saved else 0) + len(self.stack_adjustment(frame, True))
        if prologue:
            self.functions.append((self.labels[name], len(self.data), frame, saved, prologue))

    def resolve(self):
        data, offsets = pack_static_bytes(self.literals)
        self.labels.update((literal, len(self.data) + at) for literal, at in offsets.items())
        self.emit(data)
        branches = {at: (label, len(opcode) + 2) for at, opcode, label in self.references
                    if opcode == b"\xe9" or len(opcode) == 2 and opcode[0] == 0x0f and 0x80 <= opcode[1] <= 0x8f}
        fixed_savings = {at: 7 - len(code) for at, code in self.stack_shrinks.items()}
        trap_destinations = {}

        def destination(at, label, address):
            if at in trap_destinations:
                return address(trap_destinations[at] + 5) - 2
            return address(self.labels[label])

        def relax():
            short = {at: saving for at, (_, saving) in branches.items()}
            # Start short so overlapping branches can both fit.
            while True:
                sites = sorted(short.keys() | fixed_savings.keys())
                saved = [0, *accumulate(short.get(at, 0) + fixed_savings.get(at, 0) for at in sites)]

                def address(offset):
                    return offset - saved[bisect_left(sites, offset)]

                wide = [at for at in short
                        if not -128 <= destination(at, branches[at][0], address) - address(at) - 2 <= 127]
                if not wide:
                    return short, address
                for at in wide:
                    del short[at]

        short, address = relax()
        # Put a shared UD2 after a jump that already skips this location.
        # Only the long checks in the same function can use it. Clearing the
        # pending checks prevents another island between a check and its UD2.
        pending, islands = [], set()
        if self.trap_guards.difference(short):
            for at, opcode, label in self.references:
                if at in self.trap_guards and at not in short:
                    pending.append((at, self.labels[label]))
                elif opcode == b"\xe9" and pending:
                    end = at + 5
                    pending = [(check, trap) for check, trap in pending if end <= trap and end - check - 6 <= 127]
                    if len(pending) >= 2:
                        islands.add(at)
                        fixed_savings[at] = -2
                        trap_destinations.update((check, at) for check, _ in pending)
                        pending.clear()
        if islands:
            compact_short, compact_address = relax()
            if compact_address(len(self.data)) < address(len(self.data)):
                short, address = compact_short, compact_address
            else:
                islands.clear()
                trap_destinations.clear()

        compiled = bytearray()
        start = 0
        references = {at: (opcode, label) for at, opcode, label in self.references}
        for at in sorted(references.keys() | self.stack_shrinks.keys() | self.table_entries.keys()):
            compiled.extend(self.data[start:at])
            if at in self.stack_shrinks:
                compiled.extend(self.stack_shrinks[at])
                start = at + 7
                continue
            if at in self.table_entries:
                base, target = self.table_entries[at]
                displacement = address(self.labels[target]) - address(self.labels[base])
                compiled.extend(pack("<i", displacement))
                start = at + 4
                continue
            opcode, label = references[at]
            end = at + len(opcode) + 4
            distance = destination(at, label, address) - address(end) + (2 if at in islands else 0)
            if at in short:
                byte = 0xeb if opcode == b"\xe9" else opcode[-1] - 0x10
                compiled.extend(pack("<Bb", byte, distance))
            else:
                compiled.extend(opcode + pack("<i", distance))
            if at in islands:
                compiled.extend(b"\x0f\x0b")
            start = end
        compiled.extend(self.data[start:])
        self.data = compiled
        self.labels = {label: address(at) for label, at in self.labels.items()}
        self.imports = {key: [address(at) for at in sites] for key, sites in self.imports.items()}
        self.zero_slots = {key: [address(at) for at in sites] for key, sites in self.zero_slots.items()}
        self.functions = [(address(start), address(end), frame, saved, prologue)
                          for start, end, frame, saved, prologue in self.functions]
        return self.data


class Lower:
    def __init__(self, fn, code, signatures, qualify, paired, owned, heap, *, windows_heap, loop_bounds=None, row_helpers=None):
        self.fn = fn
        self.code = code
        self.signatures = signatures
        self.qualify = qualify
        self.paired = paired
        self.owned = owned
        self.heap = heap
        self.windows_heap = windows_heap
        self.outgoing = max(4, max(signatures.values())) * 8
        self.slots = 0
        self.peak = 0
        self.loops = []
        self.owners = []
        self.exit = object()
        self.trap = object()
        self.has_trap = False
        self.bounds = set()
        self.strided_read_bound = None
        self.loop_bounds = loop_bounds or {}
        self.row_helpers = row_helpers or {}
        self.scalar_bounds = {}
        self.right_scratch_live = False

    def narrow_unsigned_division(self, *operands):
        return all(value.kind == "load" or scalar_upper_bound(value, self.scalar_bound) < 1 << 32
                   for value in operands)

    def scalar_bound(self, name):
        return self.scalar_bounds.get(name, MAX)

    def refine_scalar_bounds(self, test, truth):
        for name, limit in condition_upper_bounds(test, truth).items():
            self.scalar_bounds[name] = min(self.scalar_bound(name), limit)

    @contextmanager
    def condition_scope(self, test, truth):
        before = self.scalar_bounds
        self.scalar_bounds = before.copy()
        try:
            self.refine_scalar_bounds(test, truth)
            yield
        finally:
            self.scalar_bounds = before

    def forget_scalar_assignments(self, body):
        if self.scalar_bounds:
            for statement in nodes(body):
                if statement.kind in {"set", "trybind"}:
                    self.scalar_bounds.pop(statement.args[0], None)

    def slot(self, size=1):
        offset = self.outgoing + self.slots * 8
        self.slots += size
        self.peak = max(self.peak, self.slots)
        return offset

    def binding(self, name, view=False):
        parts = []
        for component in range(2 if view else 1):
            loc = self.locations.get((name, component))
            parts.append(self.slot() if loc is None else loc)
        return parts[0], parts[1] if view else None

    def load(self, reg, loc):
        if loc < 0:
            self.code.mov(reg, ~loc)
        else:
            self.code.load(reg, loc)

    def save(self, loc, reg=RAX):
        if loc < 0:
            self.code.mov(~loc, reg)
        else:
            self.code.save(loc, reg)

    def compare(self, reg, loc):
        self.read_operand(b"\x3b", reg, loc)

    def read_operand(self, opcode, reg, loc, *, wide=True):
        if loc < 0:
            self.code.regs(opcode, ~loc, reg, wide=wide)
        else:
            self.code.mem(opcode, reg, RSP, loc, wide=wide)

    def narrow_binary(self, value, mask, scope):
        if mask not in {255, 65535, 0xffffffff} or value.kind != "bin":
            return False
        op, left, right = value.args
        if op not in VALUE_OPERAND or right.kind != "var":
            return False
        c = self.code
        source = scope[left.args[0]][0] if left.kind == "var" else 0
        operand = scope[right.args[0]][0]
        if op == "+" and source < 0 and operand < 0:
            c.indexed_mem(b"\x8d", RAX, ~source, ~operand, wide=False)
        else:
            self.expression(left, scope)
            self.read_operand(VALUE_OPERAND[op], RAX, operand, wide=False)
        if mask < 0xffffffff:
            c.emit(b"\x0f\xb6\xc0" if mask == 255 else b"\x0f\xb7\xc0")
        return True

    def select_scalar(self, args, scope, dest=RAX):
        test, yes, no = args
        if any(arm.kind not in {"num", "var"} for arm in (yes, no)):
            return False
        if test.kind == "bin":
            op, left, right = test.args
            if op in {">", "<="} and left.kind == right.kind == "var":
                # Reversing the comparison lets CMOV consume only carry.
                test = Node("bin", ("<" if op == ">" else ">=", right, left), test.pos)
        condition = self.condition_flags(test, scope)
        if yes.kind == "var" and scope[yes.args[0]][0] == ~dest:
            yes, no = no, yes
            condition ^= 1
        if no.kind == "var":
            self.load(dest, scope[no.args[0]][0])
        else:
            self.code.immediate(dest, no.args[0])
        opcode = bytes((0x0f, 0x40 + condition))
        if yes.kind == "var":
            self.read_operand(opcode, dest, scope[yes.args[0]][0])
        else:
            self.code.immediate(RCX, yes.args[0])
            self.code.regs(opcode, RCX, dest)
        return True

    def rotate_update(self, name, rhs, scope, dest):
        if rhs.kind != "bin" or rhs.args[0] not in VALUE_OPERAND:
            return False
        op, shift, operand = rhs.args
        if (shift.kind != "call" or shift.args[0] not in {"rol", "sar"}
                or operand.kind != "var" or operand.args[0] == name):
            return False
        intrinsic, (source, count) = shift.args
        if source.kind != "var" or source.args[0] != name or count.kind != "num":
            return False
        if shift_count := count.args[0] & 63:
            self.code.regs(b"\xc1", dest, 7 if intrinsic == "sar" else 0)
            self.code.emit(bytes((shift_count,)))
        self.read_operand(VALUE_OPERAND[op], dest, scope[operand.args[0]][0])
        return True

    def check(self, condition):
        self.has_trap = True
        self.code.jump(self.trap, condition, trap_guard=True)

    def operands(self, left, right, scope):
        c = self.code
        if operands := dynamic_unsigned_division_operands(left, right):
            self.operands(*operands, scope)
            wide = not self.narrow_unsigned_division(*operands)
            self.unsigned_divmod(wide=wide)
            if left.args[0] == "/":
                c.mov(RCX, RDX, wide=wide)
            else:
                c.mov(RCX, RAX, wide=wide)
                c.mov(RAX, RDX, wide=wide)
            return
        self.expression(left, scope)
        if right.kind == "num":
            c.immediate(RCX, right.args[0])
        elif right.kind == "var":
            self.load(RCX, scope[right.args[0]][0])
        # These expressions only touch R9 through this spill path. A nested
        # expression uses the stack when its parent already holds R9.
        elif not self.right_scratch_live and all(
                node.kind in {"num", "var", "un", "bin"}
                or node.kind == "call" and (node.args[0] in INTRINSICS or node.args[0] in ELEMENT_LOADS)
                for node in nodes(right)):
            c.mov(R9, RAX)
            self.right_scratch_live = True
            self.expression(right, scope)
            self.right_scratch_live = False
            c.mov(RCX, RAX)
            c.mov(RAX, R9)
        else:
            saved = self.slot()
            c.save(saved)
            self.expression(right, scope)
            c.mov(RCX, RAX)
            c.load(RAX, saved)
            self.slots -= 1

    def call_arguments(self, operands, scope):
        c = self.code
        if all(operand.kind in {"num", "var"} for operand in operands):
            index = 0
            for operand in operands:
                sources = (tuple(slot for slot in scope[operand.args[0]] if slot is not None)
                           if operand.kind == "var" else (None,))
                for source in sources:
                    dest = ARGUMENTS[index] if index < 4 else RAX
                    if source is None:
                        c.immediate(dest, operand.args[0])
                    else:
                        self.load(dest, source)
                    if index >= 4:
                        c.save(index * 8)
                    index += 1
            return
        slots = []
        for operand in operands:
            view = self.expression(operand, scope)
            offset = self.slot(2 if view else 1)
            c.save(offset)
            slots.append(offset)
            if view:
                c.save(offset + 8, RDX)
                slots.append(offset + 8)
        for index, offset in enumerate(slots):
            dest = ARGUMENTS[index] if index < 4 else RAX
            c.load(dest, offset)
            if index >= 4:
                c.save(index * 8)

    def width_condition_flags(self, test, scope):
        if width := unsigned_or_width(test):
            either, bits, overflow = width
            self.expression(either, scope)
            if bits:
                self.code.regs(b"\xc1", RAX, 5)
                self.code.emit(bytes((bits,)))
            else:
                self.code.test()
            return NE if overflow else EQ
        return None

    def mask_condition_flags(self, test, scope):
        if not (matched := condition_mask(test)):
            return None
        source, mask, condition = matched
        c = self.code
        location = scope[source.args[0]][0] if source.kind == "var" else None
        if location is not None and location >= 0:
            first = ((mask & -mask).bit_length() - 1) // 8
            width = test_mask_width(mask >> (first * 8))
            if width is not None and width <= 4:
                # A memory operand must remain within the scalar's eight bytes.
                start = min(first, 8 - width)
                c.test_immediate(RSP, width, mask >> (start * 8), location + start)
                return condition
        width = test_mask_width(mask)
        single_bit = not (mask & (mask - 1))
        if width is None and not single_bit:
            return None
        if location is not None and location < 0:
            reg = ~location
        else:
            self.expression(source, scope)
            reg = RAX
        if width is None:
            c.regs(b"\x0f\xba", reg, 4)  # BT, with the selected bit in carry.
            c.emit(bytes((mask.bit_length() - 1,)))
            return ABOVE_EQ if condition == EQ else BELOW
        if width == 2 and mask & 255 == 0 and reg < 4:
            c.emit(bytes((0xf6, 0xc4 | reg, mask >> 8)))  # TEST ah, ch, dh or bh.
        else:
            c.test_immediate(reg, width, mask)
        return condition

    def condition_flags(self, test, scope):
        c = self.code
        if test.kind == "un" and test.args[0] == "!":
            return self.condition_flags(test.args[1], scope) ^ 1
        if (condition := self.width_condition_flags(test, scope)) is not None:
            return condition
        if (condition := self.mask_condition_flags(test, scope)) is not None:
            return condition
        if test.kind == "bin" and test.args[0] in CONDITIONS:
            op, left, right = test.args
            signed = signed_comparison_operands(op, left, right)
            if signed:
                left, right = signed
            loc = scope[left.args[0]][0] if left.kind == "var" else 0
            reg = ~loc if loc < 0 else RAX
            if right.kind == "num" and (right.args[0] < 1 << 31 or signed and right.args[0] >= (1 << 64) - (1 << 31)):
                if reg == RAX:
                    self.expression(left, scope)
                immediate = right.args[0]
                if signed and not immediate:
                    c.test(reg)
                else:
                    c.compare_immediate(reg, immediate if immediate < 1 << 31 else immediate - (1 << 64))
            elif right.kind == "var" or (right.kind == "len" and right.args[0].kind == "var"):
                if reg == RAX:
                    self.expression(left, scope)
                bound = scope[right.args[0]][0] if right.kind == "var" else scope[right.args[0].args[0]][1]
                self.compare(reg, bound)
            else:
                self.operands(left, right, scope)
                c.compare(RAX, RCX)
            return SIGNED_CONDITIONS[op] if signed else CONDITIONS[op]
        self.expression(test, scope)
        c.test()
        return NE

    def branch(self, test, scope, target, truth):
        if test.kind == "un" and test.args[0] == "!":
            self.branch(test.args[1], scope, target, not truth)
            return
        if combined := combine_unsigned_width_checks(test):
            test = combined
        if test.kind == "bin" and test.args[0] in {"&&", "||"}:
            op, left, right = test.args
            require_both = truth == (op == "&&")
            skip = object() if require_both else target
            self.branch(left, scope, skip, not truth if require_both else truth)
            with self.condition_scope(left, op == "&&"):
                self.branch(right, scope, target, truth)
            if require_both:
                self.code.mark(skip)
            return
        condition = self.condition_flags(test, scope)
        self.code.jump(target, condition ^ int(not truth))

    def jump_target(self, kind, distance):
        return self.loops[-1 - distance][kind != "break"]

    def is_owner(self, node):
        return node.kind in {"alloc", "move", "realloc_vector"} or (node.kind == "call" and node.args[0] in self.owned)

    def release(self, base):
        for pointer, _ in reversed(self.owners[base:]):
            self.load(RCX, pointer)
            self.code.rel(b"\xe8", self.heap[1])

    def return_value(self, pair, tail=False):
        c = self.code
        if self.owners:
            depth = self.slots
            slot = self.slot(2 if pair else 1)
            c.save(slot)
            if pair:
                c.save(slot + 8, RDX)
            self.release(0)
            c.load(RAX, slot)
            if pair:
                c.load(RDX, slot + 8)
            self.slots = depth
        if not tail:
            c.jump(self.exit)

    def expression(self, node, scope, *, uninitialized=False):
        depth = self.slots
        is_view = self.value(node, scope, uninitialized=uninitialized)
        self.slots = depth
        return is_view

    def immediate_binary(self, op, value):
        c = self.code
        if op == "&" and value <= 0xffffffff:
            c.mask(RAX, value)
        elif op in {"<<", ">>"}:
            if count := value & 63:
                c.regs(b"\xc1", RAX, 4 if op == "<<" else 5)
                c.emit(bytes((count,)))
        else:
            signed = (value ^ (1 << 63)) - (1 << 63)
            short = -128 <= signed <= 127
            if op == "*":
                c.regs(b"\x6b" if short else b"\x69", RAX, RAX)
            else:
                c.regs(b"\x83" if short else b"\x81", RAX, 7 if op in CONDITIONS else IMMEDIATE[op])
            c.emit(pack("<b" if short else "<i", signed))
            if op in CONDITIONS:
                c.setcc(CONDITIONS[op])

    def leaf_operand(self, node, scope):
        """Consume an input register directly when the result has no later reads."""
        if node.kind == "var":
            return ~scope[node.args[0]][0]
        if node.kind == "bin" and node.args[0] == "&":
            _, left, right = immediate_on_right(node.args)
            if left.kind == "var" and right.kind == "num" and right.args[0] <= 0xffffffff:
                reg = ~scope[left.args[0]][0]
                self.code.mask(reg, right.args[0])
                return reg
        self.expression(node, scope)
        return RAX

    def static_byte(self, view, index, scope, literal, *, leaf=False):
        c = self.code
        length, byte, safe = literal
        if byte is None or not safe:
            if leaf:
                offset = self.leaf_operand(index, scope)
            else:
                self.expression(index, scope)
                offset = RAX
            base = RCX if offset == RAX else RAX
            if not safe:
                if length <= 0x7fffffff:
                    c.compare_immediate(offset, length)
                else:
                    c.immediate(base, length)
                    c.compare(offset, base)
                self.check(ABOVE_EQ)
            if byte is None:
                label, = view.args
                c.literals[label] = None
                c.rel(bytes((0x48, 0x8d, 5 | base << 3)), label)
                c.byte_at(RAX, base, offset)
                return
        c.immediate(RAX, byte)

    def value(self, node, scope, *, uninitialized=False):
        c = self.code
        kind, args = node.kind, node.args
        if kind == "num":
            c.immediate(RAX, args[0])
        elif kind == "bytes":
            c.literals[args[0]] = None
            c.rel(b"\x48\x8d\x05", args[0])  # lea rax, [rip + data]
            c.immediate(RDX, len(args[0]) // 2)
            return True
        elif kind == "var":
            offset, length = scope[args[0]]
            self.load(RAX, offset)
            if length is not None:
                self.load(RDX, length)
            return length is not None
        elif kind == "un":
            operator, operand = args
            if operator == "!" and (condition := self.mask_condition_flags(operand, scope)) is not None:
                c.setcc(condition ^ 1)
            else:
                self.expression(operand, scope)
                if operator == "!":
                    c.test()
                    c.setcc(EQ)
                else:
                    c.regs(b"\xf7", RAX, 3 if operator == "-" else 2)
        elif kind == "bin":
            op, left, right = immediate_on_right(args)
            if signed_comparison_operands(op, left, right):
                c.setcc(self.condition_flags(node, scope))
            elif operand := population_parity(node):
                self.expression(operand, scope)
                scratch = R10 if any(~RCX in binding for binding in scope.values()) else RCX
                c.population_parity(scratch, scalar_upper_bound(operand).bit_length())
            elif (condition := self.width_condition_flags(node, scope)) is not None:
                c.setcc(condition)
            elif op in {"==", "!="} and (condition := self.mask_condition_flags(node, scope)) is not None:
                c.setcc(condition)
            elif op in {"&&", "||"}:
                self.expression(left, scope)
                skipped = object()
                c.test()
                c.jump(skipped, EQ if op == "&&" else NE)
                with self.condition_scope(left, op == "&&"):
                    self.expression(right, scope)
                c.mark(skipped)
                c.test()
                c.setcc(NE)
            elif op == "|" and (count := prefix_xor_count(node)) is not None:
                if count.kind == "var":
                    location = scope[count.args[0]][0]
                else:
                    location = scope[count.args[0].args[0]][1]
                if location < 0:
                    source = ~location
                else:
                    self.load(RAX, location)
                    source = RAX
                # Leaf expressions read incoming arguments directly. Framed
                # functions use R10/R11 for promoted locals.
                uses_arg_regs = any(~RCX in binding or ~RDX in binding for binding in scope.values())
                previous, mask = (R10, R11) if uses_arg_regs else (RDX, RCX)
                c.prefix_xor(source, previous, mask)
            elif op == "&" and right.kind == "num" and self.narrow_binary(left, right.args[0], scope):
                pass
            elif right.kind == "num" and scalar_immediate(op, right.args[0]):
                self.expression(left, scope)
                self.immediate_binary(op, right.args[0])
            elif op == "-" and left.kind == "num" and scalar_immediate("+", left.args[0]):
                self.expression(right, scope)
                c.regs(b"\xf7", RAX, 3)  # neg
                if left.args[0]:
                    self.immediate_binary("+", left.args[0])
            elif divisor := unsigned_constant_divisor(node):
                self.expression(left, scope)
                self.constant_unsigned_division(op, divisor)
            elif right.kind == "var" and (op in VALUE_OPERAND or op in CONDITIONS):
                self.expression(left, scope)
                self.read_operand(VALUE_OPERAND.get(op, b"\x3b"), RAX, scope[right.args[0]][0])
                if op in CONDITIONS:
                    c.setcc(CONDITIONS[op])
            else:
                self.operands(left, right, scope)
                wide = op not in {"/", "%"} or not self.narrow_unsigned_division(left, right)
                self.binary(op, wide=wide)
        elif kind in {"select_view", "select_tag"}:
            self.intrinsic("select", args, scope, paired=True)
            return True
        elif kind == "call":
            name, operands = args
            if name in INTRINSICS or name in ELEMENT_LOADS:
                self.intrinsic(name, operands, scope)
                return False
            self.call_arguments(operands, scope)
            c.rel(b"\xe8", self.qualify(name))
            return name in self.paired
        elif kind == "alloc":
            self.expression(args[0], scope)
            empty = object()
            size = self.slot()
            c.immediate(RDX, 0)
            c.test()
            self.check(SIGN)
            c.jump(empty, EQ)
            c.save(size)
            c.mov(RCX, RAX)
            allocate = self.heap[0]
            if uninitialized:
                if c.uninitialized_heap is None:
                    c.uninitialized_heap = object()
                allocate = c.uninitialized_heap
            c.rel(b"\xe8", allocate)
            c.test()
            self.check(EQ)
            c.load(RDX, size)
            c.mark(empty)
            return True
        elif kind == "realloc_vector":
            self.expression(args[0], scope)
            pointer, size = self.slot(), self.slot()
            c.save(pointer)
            self.expression(args[1], scope)
            c.test()
            self.check(SIGN)
            c.save(size)
            c.mov(RDX, RAX)
            c.load(RCX, pointer)
            if c.vector_reallocator is None:
                c.vector_reallocator = object()
            c.rel(b"\xe8", c.vector_reallocator)
            c.test()
            self.check(EQ)
            c.load(RDX, size)
            return True
        elif kind == "move":
            pointer, size = scope[args[0]]
            self.load(RAX, pointer)
            self.load(RDX, size)
            c.immediate(RCX, 0)
            self.save(pointer, RCX)
            self.save(size, RCX)
            return True
        elif kind == "option_view":
            if args:
                self.expression(args[0], scope)
            else:
                c.immediate(RAX, 0)
                c.immediate(RDX, MAX)
            return True
        elif kind == "variant":
            constructor, payload = args
            if payload:
                self.expression(payload[0], scope)
                c.mov(RDX, RAX)
            else:
                c.immediate(RDX, 0)
            c.immediate(RAX, int(VARIANTS[constructor][1]))
            return True
        elif kind == "len":
            if args[0].kind == "var":
                self.load(RAX, scope[args[0].args[0]][1])
            else:
                self.expression(args[0], scope)
                c.mov(RAX, RDX)
        elif kind == "load" and (literal := literal_read(*args)):
            self.static_byte(*args, scope, literal)
        elif kind in {"load", "slice", "tail", "array_slice", "array_tail", "array_range"}:
            shift = ARRAY_SHIFTS[node.element_type] if kind.startswith("array_") else 0
            if args[0].kind == "var":
                view, length = scope[args[0].args[0]]
            else:
                self.expression(args[0], scope)
                view = self.slot(2)
                length = view + 8
                c.save(view)
                c.save(length, RDX)
            if kind == "load":
                if self.load_strided_field(view, length, args[1], scope, 1):
                    return False
                bound = scope[args[1].args[0]][0] if args[1].kind == "var" else 0
                index = ~bound if bound < 0 else RAX
                if index == RAX:
                    self.expression(args[1], scope)
                if (view, length, bound) not in self.bounds or args[1].kind != "var":
                    self.compare(index, length)
                    self.check(ABOVE_EQ)
                base = ~view if view < 0 else RCX
                if view >= 0:
                    self.load(RCX, view)
                c.byte_at(RAX, base, index)
            elif kind in {"tail", "array_tail"}:
                self.expression(args[1], scope)
                self.load(RDX, length)
                if shift:
                    c.mov(RCX, RDX)
                    c.regs(b"\xc1", RCX, 5)
                    c.emit(bytes((shift,)))
                c.compare(RAX, RCX if shift else RDX)
                self.check(ABOVE)
                if shift:
                    c.regs(b"\xc1", RAX, 4)
                    c.emit(bytes((shift,)))
                c.regs(b"\x29", RDX, RAX)
                self.load(RCX, view)
                c.regs(b"\x01", RAX, RCX)
                return True
            else:
                absent = object() if kind == "array_range" else None
                if absent is not None and args[1].kind == "var":
                    start = scope[args[1].args[0]][0]
                else:
                    self.expression(args[1], scope)
                    start = self.slot()
                    c.save(start)
                self.expression(args[2], scope)
                if shift:
                    self.load(RDX, length)
                    c.regs(b"\xc1", RDX, 5)
                    c.emit(bytes((shift,)))
                    c.compare(RAX, RDX)
                else:
                    self.compare(RAX, length)
                if absent is None:
                    self.check(ABOVE)
                else:
                    c.jump(absent, ABOVE)
                self.load(RCX, start)
                c.compare(RCX, RAX)
                if absent is None:
                    self.check(ABOVE)
                else:
                    c.jump(absent, ABOVE)
                if shift and absent is None:
                    for reg in (RAX, RCX):
                        c.regs(b"\xc1", reg, 4)
                        c.emit(bytes((shift,)))
                c.mov(RDX, RAX)
                c.regs(b"\x29", RDX, RCX)
                self.load(RAX, view)
                if absent is None:
                    c.regs(b"\x01", RAX, RCX)
                else:
                    if shift:
                        c.regs(b"\xc1", RDX, 4)
                        c.emit(bytes((shift,)))
                    c.indexed_mem(b"\x8d", RAX, RAX, RCX, shift=shift)
                    done = object()
                    c.jump(done)
                    c.mark(absent)
                    c.immediate(RAX, 0)
                    c.immediate(RDX, MAX)
                    c.mark(done)
                return True
        else:
            raise H0Error(f"x64 backend cannot lower expression {kind!r}")
        return False

    def intrinsic(self, name, args, scope, *, paired=False):
        c = self.code
        if name in MEMORY_LOADS:
            view, index = args
            width = MEMORY_LOADS[name]
            opcode = b"\x0f\xb7" if width == 2 else b"\x8b"
            if name in ELEMENT_LOADS and view.kind == "bytes":
                payload, = view.args
                self.expression(index, scope)
                count = len(payload) // (2 * width)
                bound = total_index_bound(index)
                if bound is None or bound >= count:
                    c.compare_immediate(RAX, count)
                    self.check(ABOVE_EQ)
                c.literals[payload] = None
                c.rel(b"\x48\x8d\x0d", payload)
                c.indexed_mem(opcode, RAX, RCX, RAX, wide=width == 8, shift=width.bit_length() - 1)
                return
            if view.kind == "var":
                pointer, length = scope[view.args[0]]
            else:
                self.expression(view, scope)
                pointer = self.slot(2)
                length = pointer + 8
                c.save(pointer)
                c.save(length, RDX)
            if name in ELEMENT_LOADS or not self.load_strided_field(pointer, length, index, scope, width):
                self.word_address(pointer, length, index, scope, width, scaled=name in ELEMENT_LOADS)
                c.mem(opcode, RAX, RCX, 0, wide=width == 8)
            if name in BIG_ENDIAN_LOADS:
                c.swap_accumulator_bytes(width)
            return
        if name in FLOAT_BINARY:
            self.float_operation(FLOAT_BINARY[name], args, scope, FLOAT_WIDTHS[name])
            return
        if name == "select":
            test, yes, no = args
            if paired or not self.select_scalar(args, scope):
                other, done = object(), object()
                self.branch(test, scope, other, False)
                with self.condition_scope(test, True):
                    self.expression(yes, scope)
                c.jump(done)
                c.mark(other)
                with self.condition_scope(test, False):
                    self.expression(no, scope)
                c.mark(done)
            return
        if name in {"sdiv", "srem"}:
            self.signed_division(name, *args, scope)
            return
        extend = {32: b"\x63", 16: b"\x0f\xbf", 8: b"\x0f\xbe"}
        if name == "sar" and (extension := sign_extension(args)) and extension[1] in extend:
            source, bits = extension
            self.expression(source, scope)
            c.regs(extend[bits], RAX, RAX)
            return
        self.expression(args[0], scope)
        if name in FLOAT_CASTS:
            self.float_cast(specialize_float_cast(name, args[0]))
            return
        if name == "clz64":
            c.count_leading_zeros()
            return
        if name == "ctz64":
            c.count_trailing_zeros()
            return
        if name in {"rol", "sar"}:
            opcode = 7 if name == "sar" else 0
            if args[1].kind == "num":
                if count := args[1].args[0] & 63:
                    c.regs(b"\xc1", RAX, opcode)
                    c.emit(bytes((count,)))
                return
            saved = self.slot()
            c.save(saved)
            self.expression(args[1], scope)
            c.mov(RCX, RAX)
            c.load(RAX, saved)
            c.regs(b"\xd3", RAX, opcode)
            return
        # SWAR popcount keeps x64 baseline compatibility without a feature test.
        c.mov(RCX, RAX)
        c.regs(b"\xd1", RCX, 5)
        c.immediate(RDX, 0x5555555555555555)
        c.regs(b"\x21", RCX, RDX)
        c.regs(b"\x29", RAX, RCX)
        c.mov(RCX, RAX)
        c.regs(b"\xc1", RCX, 5)
        c.emit(b"\x02")
        c.immediate(RDX, 0x3333333333333333)
        c.regs(b"\x21", RCX, RDX)
        c.regs(b"\x21", RAX, RDX)
        c.regs(b"\x01", RAX, RCX)
        c.mov(RCX, RAX)
        c.regs(b"\xc1", RCX, 5)
        c.emit(b"\x04")
        c.regs(b"\x01", RAX, RCX)
        c.immediate(RCX, 0x0f0f0f0f0f0f0f0f)
        c.regs(b"\x21", RAX, RCX)
        c.immediate(RCX, 0x0101010101010101)
        c.regs(b"\x0f\xaf", RCX, RAX)
        c.regs(b"\xc1", RAX, 5)
        c.emit(b"\x38")

    def float_register(self, node, xmm, scope, width, *, resident=None, scratch=None):
        c = self.code
        wide = width == 64
        node = float_bits_operand(node, width)
        move_to_xmm = b"\x0f\x6e"
        if resident is not None and (source := resident.get(float_leaf(node, width))) is not None:
            if source != xmm:
                c.regs(b"\x0f\x28", source, xmm, wide=False)  # movaps
        elif node.kind == "var":
            c.emit(b"\x66")
            self.read_operand(move_to_xmm, xmm, scope[node.args[0]][0], wide=wide)
        elif node.kind == "num":
            c.immediate(RAX, node.args[0])
            c.emit(b"\x66")
            c.regs(move_to_xmm, RAX, xmm, wide=wide)
        else:
            left, right = node.args[1]
            self.float_register(left, xmm, scope, width, resident=resident, scratch=scratch)
            right_reg = resident.get(float_leaf(right, width)) if resident is not None else None
            if right_reg is None:
                right_reg = xmm + 1 if scratch is None else scratch
                self.float_register(right, right_reg, scope, width, resident=resident,
                                    scratch=None if scratch is None else scratch + 1)
            opcode = FLOAT_ARITHMETIC[FLOAT_BINARY[node.args[0]]]
            c.regs(bytes((0xf2 if wide else 0xf3, 0x0f, opcode)), right_reg, xmm, wide=False)

    def float_operation(self, operator, args, scope, width):
        c = self.code
        wide = width == 64
        left, right = args
        if max(float_registers(left, width), 1 + float_registers(right, width)) <= 6:
            self.float_register(left, 0, scope, width)
            self.float_register(right, 1, scope, width)
        else:
            self.operands(*args, scope)
            for xmm, reg in enumerate((RAX, RCX)):
                c.emit(b"\x66")
                c.regs(b"\x0f\x6e", reg, xmm, wide=wide)
        if operator not in FLOAT_COMPARE:
            opcode = FLOAT_ARITHMETIC[operator]
            c.emit(bytes((0xf2 if wide else 0xf3, 0x0f, opcode, 0xc1)))
            c.emit(b"\x66")
            c.regs(b"\x0f\x7e", RAX, 0, wide=wide)
            return
        left, right = (1, 0) if operator in {"<", "<="} else (0, 1)
        if wide:
            c.emit(b"\x66")
        c.regs(b"\x0f\x2e", right, left, wide=False)
        if operator == "==":
            c.emit(b"\x0f\x9b\xc0\x0f\x94\xc4\x20\xe0\x0f\xb6\xc0")  # ordered AND equal
        elif operator == "!=":
            c.emit(b"\x0f\x9a\xc0\x0f\x95\xc4\x08\xe0\x0f\xb6\xc0")  # unordered OR unequal
        else:
            c.setcc(ABOVE if operator in {"<", ">"} else ABOVE_EQ)

    def float_cast(self, name):
        c = self.code
        if name in {"f64_to_u64", "f64_to_i64"}:
            self.float_to_integer(name == "f64_to_u64")
            return

        if name == "f64_from_u64":
            large, packed = object(), object()
            c.test()
            c.jump(large, SIGN)
            c.emit(b"\xf2\x48\x0f\x2a\xc0")  # cvtsi2sd xmm0, rax
            c.jump(packed)
            c.mark(large)
            # Convert half with a sticky low bit, then double the exact power-of-two scale.
            c.mov(RCX, RAX)
            c.imm8(RCX, 4, 1)
            c.regs(b"\xd1", RAX, 5)
            c.regs(b"\x0b", RCX, RAX)
            c.emit(b"\xf2\x48\x0f\x2a\xc0\xf2\x0f\x58\xc0")
            c.mark(packed)
        elif name == "f64_from_i64":
            c.emit(b"\xf2\x48\x0f\x2a\xc0")
        elif name == "f64_from_f32":
            c.emit(b"\x66\x0f\x6e\xc0\xf3\x0f\x5a\xc0")  # movd; cvtss2sd
        else:
            c.emit(b"\x66\x48\x0f\x6e\xc0\xf2\x0f\x5a\xc0")  # movq; cvtsd2ss
        c.emit(b"\x66")
        c.regs(b"\x0f\x7e", RAX, 0, wide=name != "f64_to_f32")

    def float_to_integer(self, unsigned):
        c = self.code
        high, fits, zero, done = object(), object(), object(), object()
        c.emit(b"\x66\x48\x0f\x6e\xc0")  # movq xmm0, rax
        if unsigned:
            c.test()
            c.jump(zero, SIGN)
        else:
            c.mov(RDX, RAX)
            c.regs(b"\x0f\xba", RAX, 6)  # btr: compare the magnitude without the sign bit
            c.emit(b"\x3f")
        c.immediate(RCX, 0x43e0000000000000)  # 2^63
        c.compare(RAX, RCX)
        c.jump(fits, BELOW)
        if unsigned:
            c.immediate(RDX, 0x43f0000000000000)  # 2^64
            c.compare(RAX, RDX)
            c.jump(high, ABOVE_EQ)
            c.emit(b"\x66\x48\x0f\x6e\xc9\xf2\x0f\x5c\xc1")  # subtract 2^63
            c.emit(b"\xf2\x48\x0f\x2c\xc0")  # cvttsd2si rax, xmm0
            c.regs(b"\x0f\xba", RAX, 5)  # bts: restore the high bit of the result
            c.emit(b"\x3f")
            c.jump(done)
        c.mark(high)
        c.immediate(RCX, 0x7ff0000000000000)
        c.compare(RAX, RCX)
        c.jump(zero, ABOVE)
        if unsigned:
            c.immediate(RAX, MAX)
        else:
            c.immediate(RAX, 1 << 63)
            c.test(RDX)
            c.jump(done, SIGN)
            c.imm8(RAX, 5, 1)
        c.jump(done)
        c.mark(fits)
        c.emit(b"\xf2\x48\x0f\x2c\xc0")
        c.jump(done)
        c.mark(zero)
        c.regs(b"\x31", RAX, RAX, wide=False)
        c.mark(done)

    def signed_division(self, name, left, right, scope, *, both=False):
        c = self.code
        if right.kind == "num" and right.args[0]:
            sign = 1 << 63
            divisor = (right.args[0] ^ sign) - sign
            magnitude = abs(divisor)
            power = not (magnitude & (magnitude - 1))
            reciprocal = None if power else signed_reciprocal(magnitude)
            if power or reciprocal is not None:
                self.expression(left, scope)
                self.constant_signed_division(name, divisor, reciprocal, both)
                return
        self.operands(left, right, scope)
        if (right.kind != "num" and left.kind == "call" and left.args[0] == "sar"
                and (extension := sign_extension(left.args[1])) and extension[1] <= 32):
            if (right.kind == "call" and right.args[0] == "sar"
                    and (other := sign_extension(right.args[1])) and other[1] <= 32):
                self.word_signed_division(name, both, overflow=extension[1] == 32)
            else:
                self.bounded_signed_division(name, extension[1], both)
            return
        normal, done = object(), object()
        if right.kind != "num":
            c.compare_immediate(RCX, -1)
            c.jump(normal, NE)
            if name == "sdiv":
                c.regs(b"\xf7", RAX, 3)
            if both or name == "srem":
                c.immediate(RDX if both else RAX, 0)
            c.jump(done)
            c.mark(normal)
        c.emit(b"\x48\x99")  # cqo
        c.regs(b"\xf7", RCX, 7)  # idiv rcx
        if name == "srem":
            c.mov(RAX, RDX)
        c.mark(done)

    def word_signed_division(self, name, both, *, overflow):
        c = self.code
        if overflow:
            divide, done = object(), object()
            c.compare_immediate(RAX, 1 << 31)
            c.jump(divide, NE)
            c.compare_immediate(RCX, -1)
            c.jump(divide, NE)
            c.immediate(RAX, 1 << 31 if name == "sdiv" else 0)
            if both:
                c.immediate(RDX, 0)
            c.jump(done)
            c.mark(divide)
        c.emit(b"\x99")  # cdq
        c.regs(b"\xf7", RCX, 7, wide=False)
        if name == "sdiv":
            c.regs(b"\x63", RAX, RAX)
        if both or name == "srem":
            c.regs(b"\x63", RDX, RDX if both else RAX)
        if overflow:
            c.mark(done)

    def bounded_signed_division(self, name, bits, both):
        c = self.code
        wide, divide, small_quotient, done = (object() for _ in range(4))
        c.regs(b"\x63", RCX, R8)
        c.compare(R8, RCX)
        c.jump(wide, NE)
        # Compare unsigned magnitudes while both operands still fit i32. NEG
        # yields the correct magnitude bits even at the negative endpoint.
        c.mov(R8, RAX)
        c.regs(b"\xf7", R8, 3, wide=False)
        c.regs(b"\x0f\x48", RAX, R8, wide=False)  # cmovs r8d, eax
        c.mov(RDX, RCX)
        c.regs(b"\xf7", RDX, 3, wide=False)
        c.regs(b"\x0f\x48", RCX, RDX, wide=False)
        c.compare(R8, RDX)
        c.jump(small_quotient, BELOW)
        c.compare_immediate(RCX, -1)
        c.jump(divide, NE)
        if name == "sdiv":
            c.regs(b"\xf7", RAX, 3)
        if both or name == "srem":
            c.immediate(RDX if both else RAX, 0)
        c.jump(done)

        c.mark(divide)
        c.emit(b"\x99")  # cdq
        c.regs(b"\xf7", RCX, 7, wide=False)  # idiv ecx
        if name == "sdiv":
            c.regs(b"\x63", RAX, RAX)
        if both or name == "srem":
            c.regs(b"\x63", RDX, RDX if both else RAX)
        c.jump(done)

        c.mark(wide)
        if bits == 32:
            # +2**31 is the only positive divisor outside i32 whose magnitude
            # can equal the dividend's. This one case yields quotient -1.
            c.immediate(R8, 1 << 31)
            c.compare(RCX, R8)
            c.jump(small_quotient, NE)
            c.immediate(R8, (-(1 << 31)) & MAX)
            c.compare(RAX, R8)
            c.jump(small_quotient, NE)
            if name == "sdiv":
                c.immediate(RAX, MAX)
            if both or name == "srem":
                c.immediate(RDX if both else RAX, 0)
            c.jump(done)
        c.mark(small_quotient)
        if both:
            c.mov(RDX, RAX)
        if name == "sdiv":
            c.immediate(RAX, 0)
        c.mark(done)

    def constant_signed_division(self, name, divisor, reciprocal, both):
        c = self.code
        magnitude = abs(divisor)
        remainder = name == "srem" or both
        if magnitude == 1:
            if name == "sdiv" and divisor < 0:
                c.regs(b"\xf7", RAX, 3)
            if remainder:
                c.immediate(RDX if both else RAX, 0)
            return
        if remainder or (reciprocal is not None and reciprocal[0] >> 63):
            c.mov(R8, RAX)
        if reciprocal is None:
            c.mov(RDX, RAX)
            c.regs(b"\xc1", RDX, 7)
            c.emit(b"\x3f")
            c.immediate(RCX, magnitude - 1)
            c.regs(b"\x21", RDX, RCX)
            c.regs(b"\x01", RAX, RDX)
            c.regs(b"\xc1", RAX, 7)
            c.emit(bytes((magnitude.bit_length() - 1,)))
        else:
            multiplier, shift = reciprocal
            c.immediate(RCX, multiplier)
            c.regs(b"\xf7", RCX, 5)  # signed high product in RDX
            if multiplier >> 63:
                c.regs(b"\x01", RDX, R8)
            if shift:
                c.regs(b"\xc1", RDX, 7)
                c.emit(bytes((shift,)))
            c.mov(RAX, RDX)
            c.regs(b"\xc1", RAX, 5)
            c.emit(b"\x3f")
            c.regs(b"\x01", RAX, RDX)
        if divisor < 0:
            c.regs(b"\xf7", RAX, 3)
        if remainder:
            c.immediate(RDX, divisor & MAX)
            c.regs(b"\x0f\xaf", RAX, RDX)
            c.regs(b"\x29", R8, RDX)
            c.mov(RDX if both else RAX, R8)

    def reciprocal_high_product(self, multiplier, shift):
        c = self.code
        c.immediate(RCX, multiplier)
        c.regs(b"\xf7", RCX, 4)  # unsigned high product in RDX
        if shift:
            c.regs(b"\xc1", RDX, 5)
            c.emit(bytes((shift,)))

    def constant_unsigned_division(self, op, divisor):
        c = self.code
        remainder = op == "%"
        if divisor >= 1 << 63:
            c.immediate(RCX, divisor)
            if remainder:
                c.mov(RDX, RAX)
                c.regs(b"\x29", RAX, RCX)
                c.regs(b"\x0f\x42", RDX, RAX)  # cmovb: restore n after borrowing
            else:
                c.compare(RAX, RCX)
                c.setcc(ABOVE_EQ)
            return

        exact = unsigned_reciprocal(divisor)
        if exact is None and not remainder:
            shift = divisor.bit_length() - 1
            scale = 1 << (65 + shift)
            # The rounded multiplier has a leading bit beyond u64. Add its
            # contribution as a 65-bit sum and preserve the carry in the shift.
            multiplier = (scale + divisor - 1) // divisor - (1 << 64)
            c.mov(R8, RAX)
            c.immediate(RCX, multiplier)
            c.regs(b"\xf7", RCX, 4)
            c.regs(b"\x01", RDX, R8)
            c.regs(b"\xd1", RDX, 3)  # rcr rdx, 1
            c.regs(b"\xc1", RDX, 5)
            c.emit(bytes((shift,)))
            c.mov(RAX, RDX)
            return

        multiplier, shift = exact or ((1 << 64) // divisor, 0)
        if remainder:
            c.mov(R8, RAX)
        self.reciprocal_high_product(multiplier, shift)
        if not remainder:
            c.mov(RAX, RDX)
            return
        # The downward-rounded estimate is at most one below the true quotient.
        if exact and divisor < 1 << 31:
            short = divisor <= 127
            c.regs(b"\x6b" if short else b"\x69", RDX, RDX)
            c.emit(pack("<b" if short else "<i", divisor))
        else:
            c.immediate(RCX, divisor)
            c.regs(b"\x0f\xaf", RCX, RDX)
        c.regs(b"\x29", R8, RDX)
        c.mov(RAX, R8)
        if not exact:
            c.regs(b"\x29", RAX, RCX)
            c.regs(b"\x0f\x42", R8, RAX)

    def unsigned_divmod(self, *, wide):
        self.code.regs(b"\x31", RDX, RDX, wide=False)
        self.code.regs(b"\xf7", RCX, 6, wide=wide)

    def binary(self, op, *, wide=True):
        c = self.code
        if op in BINARY:
            c.regs(BINARY[op], RAX, RCX)
        elif op in CONDITIONS:
            c.compare(RAX, RCX)
            c.setcc(CONDITIONS[op])
        elif op == "*":
            c.regs(b"\x0f\xaf", RCX, RAX)
        elif op in {"/", "%"}:
            self.unsigned_divmod(wide=wide)
            if op == "%":
                c.mov(RAX, RDX, wide=wide)
        elif op in {"<<", ">>"}:
            c.regs(b"\xd3", RAX, 4 if op == "<<" else 5)
        else:
            raise H0Error(f"x64 backend cannot lower operator {op!r}")

    def assign_division_pair(self, first, second, scope):
        if pair := division_pair(first, second):
            quotient, remainder, operands = pair
            self.signed_division("sdiv", *operands, scope, both=True)
            outputs = ((quotient, RAX), (remainder, RDX))
        else:
            if first.args[1] != "=" or second.kind != "set" or second.args[1] != "=":
                return False
            left, right = first.args[2], second.args[2]
            operands = dynamic_unsigned_division_operands(left, right, (first.args[0],))
            if operands is None:
                return False
            self.operands(*operands, scope)
            self.unsigned_divmod(wide=not self.narrow_unsigned_division(*operands))
            outputs = tuple((statement.args[0], RAX if statement.args[2].args[0] == "/" else RDX)
                            for statement in (first, second))
        for target, reg in outputs:
            self.scalar_bounds.pop(target, None)
            if target not in scope:
                scope[target] = self.binding(target)
            loc = scope[target][0]
            self.bounds = {bound for bound in self.bounds if loc not in bound}
            self.save(loc, reg)
        return True

    def store_address(self, name, offset, scope):
        c = self.code
        pointer, size = scope[name]
        self.expression(offset, scope)
        if offset.kind != "var" or (pointer, size, scope[offset.args[0]][0]) not in self.bounds:
            self.compare(RAX, size)
            self.check(ABOVE_EQ)
        self.load(RCX, pointer)
        c.regs(b"\x01", RCX, RAX)

    def word_address(self, pointer, length, index, scope, width, *, scaled):
        c = self.code
        if not scaled and index.kind == "num" and index.args[0] <= 127:
            offset, = index.args
            self.load(RDX, length)
            c.compare_immediate(RDX, offset + width)
            self.check(BELOW)
            self.load(RCX, pointer)
            if offset:
                c.imm8(RCX, 0, offset)
            return
        self.expression(index, scope)
        self.load(RDX, length)
        if scaled:
            shift = width.bit_length() - 1
            c.regs(b"\xc1", RDX, 5)
            c.emit(bytes((shift,)))
            c.compare(RAX, RDX)
            self.check(ABOVE_EQ)
            self.load(RCX, pointer)
            c.indexed_mem(b"\x8d", RCX, RCX, RAX, shift=shift)
            return
        c.compare_immediate(RDX, width)
        self.check(BELOW)
        c.imm8(RDX, 5, width)
        c.compare(RAX, RDX)
        self.check(ABOVE)
        self.load(RCX, pointer)
        c.regs(b"\x01", RCX, RAX)

    def load_strided_field(self, pointer, length, index, scope, width):
        if self.strided_read_bound is None or (field := strided_index(index)) is None:
            return False
        name, shift, offset = field
        if offset + width > 1 << shift or self.strided_read_bound != (pointer, length, scope[name][0], shift):
            return False
        self.load(RCX, pointer)
        self.load(RAX, scope[name][0])
        opcode = {1: b"\x0f\xb6", 2: b"\x0f\xb7", 4: b"\x8b", 8: b"\x8b"}[width]
        self.code.indexed_mem(opcode, RAX, RCX, RAX, offset, wide=width == 8, shift=shift)
        return True

    def store_divmod(self, args, following, scope):
        name, offset, value = args
        if not (pair := stored_remainder_and_quotient(value, following)):
            return False
        numerator, divisor, bias, target, _ = pair
        if divisor >= 1 << 31 or not (reciprocal := unsigned_reciprocal(divisor)):
            return False
        c = self.code
        self.store_address(name, offset, scope)
        c.mov(R9, RCX)
        self.load(RAX, scope[numerator.args[0]][0])
        c.mov(R8, RAX)
        self.reciprocal_high_product(*reciprocal)
        short = divisor <= 127
        c.regs(b"\x6b" if short else b"\x69", RDX, RCX)
        c.emit(pack("<b" if short else "<i", divisor))
        c.regs(b"\x29", R8, RCX)
        if bias:
            c.regs(b"\x80", R8, 0, wide=False)
            c.emit(bytes((bias,)))
        c.mem(b"\x88", R8, R9, 0, wide=False)
        if target not in scope:
            scope[target] = self.binding(target)
        at = scope[target][0]
        self.bounds = {bound for bound in self.bounds if at not in bound}
        self.scalar_bounds.pop(target, None)
        self.save(at, RDX)
        return True

    def dense_value_table(self, selector, results, scope):
        operation = common = None
        if all(result.kind == "num" for result in results):
            values = [result.args[0] for result in results]
        else:
            values = []
            for result in results:
                if result.kind != "bin":
                    return False
                op, left, right = immediate_on_right(result.args)
                if (op not in BINARY and op != "*" or left.kind != "var" or right.kind != "num"
                        or operation is not None and (operation != op or common != left.args[0])):
                    return False
                operation, common = op, left.args[0]
                values.append(right.args[0])

        c = self.code
        bits = max(values).bit_length()
        width = next(width for width in (1, 2, 4, 8) if bits <= 8 * width)
        literal = b"".join(value.to_bytes(width, "little") for value in values).hex()
        c.literals[literal] = None
        self.load(RAX, scope[selector][0])
        c.immediate(RCX, len(results) - 1)
        c.compare(RAX, RCX)
        c.regs(bytes((0x0f, 0x40 + ABOVE)), RCX, RAX)  # Clamp to the fallback entry.
        c.rel(b"\x48\x8d\x0d", literal)
        opcode = {1: b"\x0f\xb6", 2: b"\x0f\xb7"}.get(width, b"\x8b")
        c.indexed_mem(opcode, RAX, RCX, RAX, shift=width.bit_length() - 1, wide=width == 8)
        if operation is not None:
            c.mov(RCX, RAX)
            self.load(RAX, scope[common][0])
            self.binary(operation)
        self.return_value(False)
        return True

    def dense_jump_table(self, selector, arms, fallback, scope):
        results = (*arms, fallback)
        if self.dense_value_table(selector, results, scope):
            return
        c = self.code
        table, default = object(), object()
        labels = tuple(object() for _ in arms)
        self.load(RAX, scope[selector][0])
        c.test(RAX)
        c.jump(labels[0], EQ)
        c.compare_immediate(RAX, len(arms) - 1)
        c.jump(default, ABOVE)
        c.rel(b"\x48\x8d\x0d", table)  # lea rcx, [rip+table]
        c.indexed_mem(b"\x63", RAX, RCX, RAX, shift=2)  # movsxd rax, [rcx+rax*4]
        c.regs(b"\x01", RAX, RCX)
        c.regs(b"\xff", RAX, 4, wide=False)  # jmp rax
        c.mark(table)
        for label in labels:
            c.table_entry(table, label)
        for label, result in zip((*labels, default), results):
            c.mark(label)
            self.block((Node("ret", (result,), result.pos),), scope)

    def push_vector(self, pointer, capacity, value, helper, element, scope):
        c = self.code
        size = ARRAY_WIDTHS[element] // 8
        grow, done = object(), object()
        self.expression(value, scope)
        self.load(RCX, pointer)
        self.load(RDX, capacity)
        c.test(RDX)
        c.jump(grow, EQ)
        c.mem(b"\x8b", R10, RCX, 0)
        c.mem(b"\x8d", R9, R10, 8 + size)
        c.compare(R9, RDX)
        c.jump(grow, ABOVE)
        if size == 2:
            c.emit(b"\x66")
        c.indexed_mem(b"\x88" if size == 1 else b"\x89", RAX, RCX, R10, 8,
                      wide=size == 8, byte_register=size == 1)
        c.imm8(R9, 5, 8)
        c.mem(b"\x89", R9, RCX, 0)
        c.jump(done)
        c.mark(grow)
        c.mov(R8, RAX)
        c.rel(b"\xe8", self.qualify(helper))
        self.save(pointer)
        self.save(capacity, RDX)
        c.mark(done)

    def block(self, statements, inherited, tail=False, repeated=False, proven=(), condition=None):
        prefix_copy = borrowed_prefix_copy(self.fn) if statements is self.fn.args[2] else None
        c = self.code
        base = self.slots
        owner_base = len(self.owners)
        previous = self.bounds
        self.bounds = set(proven) if repeated else previous.copy()
        scalar_before = self.scalar_bounds
        self.scalar_bounds = {} if repeated else scalar_before.copy()
        if condition is not None:
            self.refine_scalar_bounds(condition, True)
        scope = inherited.copy()
        combined = False
        dispatch = find_return_table(statements, JUMP_TABLE_MIN)
        for index, node in enumerate(statements):
            if combined:
                combined = False
                continue
            kind, args = node.kind, node.args
            if dispatch and index == dispatch[0]:
                self.dense_jump_table(*dispatch[1], scope)
                break
            if prefix_copy and node is prefix_copy[0]:
                _, dest, source, limit = prefix_copy
                self.expression(limit, scope)
                c.mov(RCX, RAX)
                self.load(RSI, scope[source][0])
                self.load(RDI, scope[dest][0])
                c.emit(b"\xf3\xa4")  # rep movsb
                continue
            if kind == "set":
                if index + 1 < len(statements) and self.assign_division_pair(node, statements[index + 1], scope):
                    combined = True
                    continue
                name, op, rhs = args
                if op == "=" and name in scope and rhs.kind == "bin":
                    operation, left, right = rhs.args
                    if operation in BINARY and left.kind == "var" and left.args[0] == name:
                        op, rhs = operation + "=", right
                if name in scope:
                    self.bounds = {bound for bound in self.bounds if scope[name][0] not in bound}
                if op == "=" and name in scope and rhs.kind == "call" and rhs.element_type in VECTOR_TYPES:
                    helper, (owner, value) = rhs.args
                    if owner.kind == "move" and owner.args == (name,):
                        self.push_vector(*scope[name], value, helper, VECTOR_TYPES[rhs.element_type], scope)
                        self.scalar_bounds.pop(name, None)
                        continue
                if op in {"/=", "%="} and rhs.kind == "num" and rhs.args[0] > 1:
                    at = scope[name][0]
                    self.load(RAX, at)
                    self.constant_unsigned_division(op[:-1], rhs.args[0])
                    self.save(at)
                    self.scalar_bounds.pop(name, None)
                    continue
                if op == "=" and (location := self.locations.get((name, 0))) is not None:
                    dest = ~location
                    if (rhs.kind == "call" and rhs.args[0] == "select"
                            and self.select_scalar(rhs.args[1], scope, dest)):
                        self.scalar_bounds.pop(name, None)
                        scope[name] = (location, None)
                        continue
                    if name in scope and self.rotate_update(name, rhs, scope, dest):
                        self.scalar_bounds.pop(name, None)
                        continue
                if op[:-1] in IMMEDIATE and scope[name][0] < 0 and rhs.kind == "num" and rhs.args[0] <= 127:
                    self.scalar_bounds.pop(name, None)
                    c.imm8(~scope[name][0], IMMEDIATE[op[:-1]], rhs.args[0])
                    continue
                uninitialized = (self.windows_heap and rhs.kind == "alloc" and op == "=" and name not in scope
                                 and index + 1 < len(statements) and initializes_buffer(statements[index + 1], name))
                is_view = self.expression(rhs, scope, uninitialized=uninitialized)
                self.scalar_bounds.pop(name, None)
                fresh = name not in scope
                if fresh:
                    scope[name] = self.binding(name, is_view)
                offset, length = scope[name]
                if offset < 0 and op[:-1] in BINARY:
                    c.regs(BINARY[op[:-1]], ~offset, RAX)
                    continue
                if op != "=":
                    c.mov(RCX, RAX)
                    self.load(RAX, offset)
                    self.binary(op[:-1])
                self.save(offset)
                if length is not None:
                    self.save(length, RDX)
                if fresh and self.is_owner(rhs):
                    self.owners.append((offset, length))
            elif kind == "ret":
                pair = self.expression(args[0], scope)
                self.return_value(pair, tail and index + 1 == len(statements))
            elif kind == "do":
                self.expression(args[0], scope)
                if self.is_owner(args[0]):
                    c.mov(RCX, RAX)
                    c.rel(b"\xe8", self.heap[1])
            elif kind in {"store", *MEMORY_STORES}:
                if (kind == "store" and index + 1 < len(statements)
                        and self.store_divmod(args, statements[index + 1], scope)):
                    combined = True
                    continue
                name, offset, value = args
                mark = self.slots
                width = MEMORY_STORES.get(kind, 1)
                if width == 1:
                    self.store_address(name, offset, scope)
                else:
                    self.word_address(*scope[name], offset, scope, width, scaled=kind in ELEMENT_STORES)
                if value.kind in {"num", "var"}:
                    self.expression(value, scope)
                else:
                    address = self.slot()
                    c.save(address, RCX)
                    self.expression(value, scope)
                    c.load(RCX, address)
                if kind in BIG_ENDIAN_STORES:
                    c.swap_accumulator_bytes(width)
                if width == 2:
                    c.emit(b"\x66")
                c.mem(b"\x88" if width == 1 else b"\x89", RAX, RCX, 0, wide=width == 8)
                self.slots = mark
            elif kind == "fill":
                name, value = args
                pointer, size = scope[name]
                self.expression(value, scope)
                self.load(RDI, pointer)
                self.load(RCX, size)
                c.emit(b"\xf3\xaa")  # rep stosb
            elif kind == "copy":
                name, value = args
                pointer, size = scope[name]
                self.expression(value, scope)
                self.compare(RDX, size)
                self.check(NE)
                c.mov(RSI, RAX)
                self.load(RDI, pointer)
                c.mov(RCX, RDX)
                c.emit(b"\xf3\xa4")  # rep movsb
            elif kind == "slide":
                self.slide(args, scope)
            elif kind in {"split", "array_split"}:
                source, pivot, left, right, body = args
                mark = self.slots
                pointer, size = scope[source]
                self.expression(pivot, scope)
                shift = ARRAY_SHIFTS[node.element_type] if kind == "array_split" else 0
                if shift:
                    self.load(RDX, size)
                    c.regs(b"\xc1", RDX, 5)
                    c.emit(bytes((shift,)))
                    c.compare(RAX, RDX)
                else:
                    self.compare(RAX, size)
                self.check(ABOVE)
                if shift:
                    c.regs(b"\xc1", RAX, 4)
                    c.emit(bytes((shift,)))
                lptr, llen = self.binding(left, True)
                rptr, rlen = self.binding(right, True)
                self.save(llen)
                self.load(RCX, pointer)
                self.save(lptr, RCX)
                c.regs(b"\x01", RCX, RAX)
                self.save(rptr, RCX)
                self.load(RCX, size)
                c.regs(b"\x29", RCX, RAX)
                self.save(rlen, RCX)
                self.block(body, scope | {left: (lptr, llen), right: (rptr, rlen)})
                self.forget_scalar_assignments(body)
                self.slots = mark
                self.bounds.clear()
            elif kind == "record_window":
                source, offset, width, row, body, checked = args
                mark = self.slots
                pointer, size = scope[source]
                self.expression(offset, scope)
                c.immediate(RCX, width)
                if checked:
                    self.load(RDX, size)
                    c.compare(RDX, RCX)
                    self.check(BELOW)
                    c.regs(b"\x29", RDX, RCX)
                    c.compare(RAX, RDX)
                    self.check(ABOVE)
                row_ptr, row_len = self.binding(row, True)
                self.save(row_len, RCX)
                self.load(RDX, pointer)
                c.regs(b"\x01", RDX, RAX)
                self.save(row_ptr, RDX)
                self.block(body, scope | {row: (row_ptr, row_len)})
                self.forget_scalar_assignments(body)
                self.slots = mark
                self.bounds.clear()
            elif kind == "trybind":
                name, value, *failure = args
                self.expression(value, scope)
                view = node.element_type in VIEW_OPTIONS
                c.test(RDX if view else RAX)
                absent = SIGN if view else EQ
                if self.owners or failure:
                    success = object()
                    c.jump(success, absent ^ 1)
                    if failure:
                        self.expression(failure[0], scope)
                    self.return_value(True)
                    c.mark(success)
                else:
                    c.jump(self.exit, absent)
                offset, length = scope[name] = self.binding(name, view)
                self.save(offset, RAX if view else RDX)
                if view:
                    self.save(length, RDX)
                self.scalar_bounds.pop(name, None)
            elif kind == "match":
                _, value, yes_name, yes, no_name, no = args
                self.expression(value, scope)
                view = node.element_type in VIEW_OPTIONS
                offset = self.slot(2 if view else 1)
                payload = offset, offset + 8 if view else None
                self.save(offset, RAX if view else RDX)
                if view:
                    self.save(payload[1], RDX)
                other, done = object(), object()
                c.test(RDX if view else RAX)
                c.jump(other, SIGN if view else EQ)
                self.block(yes, scope | {yes_name: payload})
                c.jump(done)
                c.mark(other)
                self.block(no, scope | {no_name: payload} if no_name else scope)
                c.mark(done)
                self.forget_scalar_assignments((yes, no))
                self.bounds.clear()
                self.slots -= 2 if view else 1
            elif kind in JUMPS:
                self.release(self.loops[-1 - args[0]][2])
                c.jump(self.jump_target(kind, args[0]))
            elif kind == "if":
                test, yes, no = args
                if repeated and (update := predicated_update(node)):
                    target, op, condition, selected, fallback = update
                    if (target in scope and scope[target][1] is None
                            and all(arm.kind == "num" or arm.kind == "var" and scope[arm.args[0]][1] is None
                                    for arm in (selected, fallback))):
                        self.select_scalar((condition, selected, fallback), scope)
                        offset = scope[target][0]
                        self.bounds = {proof for proof in self.bounds if offset not in proof}
                        self.scalar_bounds.pop(target, None)
                        if offset < 0 and op[:-1] in BINARY:
                            c.regs(BINARY[op[:-1]], ~offset, RAX)
                        else:
                            c.mov(RCX, RAX)
                            self.load(RAX, offset)
                            self.binary(op[:-1])
                            self.save(offset)
                        continue
                if (not no and len(yes) == 1 and yes[0].kind in JUMPS
                        and len(self.owners) == self.loops[-1 - yes[0].args[0]][2]):
                    transfer = yes[0]
                    self.branch(test, scope, self.jump_target(transfer.kind, transfer.args[0]), True)
                else:
                    other, done = object(), object()
                    self.branch(test, scope, other, False)
                    with self.condition_scope(test, True):
                        self.block(yes, scope)
                    if no:
                        c.jump(done)
                    c.mark(other)
                    with self.condition_scope(test, False):
                        self.block(no, scope)
                    c.mark(done)
                if always_returns(yes):
                    self.refine_scalar_bounds(test, False)
                    self.forget_scalar_assignments(no)
                elif always_returns(no):
                    self.refine_scalar_bounds(test, True)
                    self.forget_scalar_assignments(yes)
                else:
                    self.forget_scalar_assignments((yes, no))
                # A surviving fallthrough after the guard implies index < view length.
                if not no and always_returns(yes) and test.kind == "bin" and test.args[0] == ">=":
                    _, item, bound = test.args
                    if item.kind == "var" and bound.kind == "len" and bound.args[0].kind == "var":
                        view, length = scope[bound.args[0].args[0]]
                        guarded = scope[item.args[0]][0]
                        self.bounds.add((view, length, guarded))
                else:
                    # Either arm may update an index or rebind a slice.
                    self.bounds.clear()
            elif kind in LOOPS:
                following = statements[index + 1] if index + 1 < len(statements) else None
                self.forget_scalar_assignments(node)
                self.loop(kind, args, scope, following, statements, index)
                self.bounds.clear()
            else:
                raise H0Error(f"x64 backend cannot lower instruction {kind!r}")
        if len(self.owners) > owner_base and not always_returns(statements):
            self.release(owner_base)
        del self.owners[owner_base:]
        self.slots = base
        self.bounds = previous
        self.scalar_bounds = scalar_before

    def compile_bitwise_fold(self, initial, op, bound_first):
        c = self.code
        remaining, key = (RCX, RDX) if bound_first else (RDX, RCX)
        even, head, done = object(), object(), object()
        c.mark(self.qualify(self.fn.args[0]))
        if initial:
            c.immediate(RAX, initial)
        else:
            c.regs(b"\x31", RAX, RAX, wide=False)
        count_bits = object()
        c.compare_immediate(remaining, 256)
        c.jump(count_bits, ABOVE_EQ)
        # Consecutive indices 2*j and 2*j+1 share their upper bits.
        c.regs(b"\xd1", remaining, 5)  # shr remaining, 1; carry marks the unpaired index.
        c.jump(even, ABOVE_EQ)
        c.mov(R8, remaining)
        c.regs(BINARY["+"], R8, R8)
        c.regs(BINARY[op], R8, key)
        c.regs(BINARY["+"], RAX, R8)
        c.mark(even)
        if op != "&":
            c.regs(BINARY["+"], RAX, remaining)
        if op != "^":
            bonus_done = object()
            c.regs(b"\xf6", key, 0, wide=False)  # test the low bit without changing the key.
            c.emit(b"\x01")
            c.jump(bonus_done, EQ)
            c.regs(BINARY["+"], RAX, remaining)
            c.mark(bonus_done)
        c.regs(b"\xd1", key, 5)  # shr key, 1
        c.imm8(remaining, 5, 1)
        c.jump(done, BELOW)
        c.mark(head)
        c.mov(R8, remaining)
        c.regs(BINARY[op], R8, key)
        c.regs(b"\xc1", R8, 4)  # Scale the term before updating the running sum.
        c.emit(b"\x02")
        c.regs(BINARY["+"], RAX, R8)
        c.imm8(remaining, 5, 1)
        c.jump(head, ABOVE_EQ)
        c.mark(done)
        c.emit(b"\xc3")
        c.mark(count_bits)
        self.bitwise_fold_by_bit(remaining, key, op)

    def bitwise_fold_by_bit(self, count, key, op):
        c = self.code
        head, no_tail, done = object(), object(), object()
        c.mov(R8, count)
        c.regs(b"\xd1", R8, 5)  # floor(count / 2)
        if op != "&":
            # Add the arithmetic series and count*key, then remove the shared bits below.
            c.mem(b"\x8d", R10, count, -1)
            c.imm8(R10, 1, 1)  # odd factor of count*(count-1)
            c.regs(b"\x0f\xaf", R8, R10)
            c.regs(BINARY["+"], RAX, R10)
            c.mov(R11, count)
            c.regs(b"\x0f\xaf", key, R11)
            c.regs(BINARY["+"], RAX, R11)
        c.test(key)
        c.jump(done, EQ)
        c.mark(head)
        c.mov(R9, key)
        c.regs(b"\xf7", R9, 3)
        c.regs(BINARY["&"], R9, key)  # lowest set bit m
        c.mov(R10, R9)
        c.regs(b"\xf7", R10, 3)
        c.regs(BINARY["&"], R10, R8)  # complete cycles: floor(count/2) & -m
        c.regs(b"\x85", count, R9)
        c.jump(no_tail, EQ)
        c.mem(b"\x8d", R11, R9, -1)
        c.regs(BINARY["&"], R11, count)
        c.regs(BINARY["+"], R10, R11)  # count & (m-1) in the final partial cycle
        c.mark(no_tail)
        c.regs(b"\x0f\xaf", R9, R10)
        if op == "^":
            c.regs(BINARY["+"], R10, R10)
        c.regs(BINARY["+" if op == "&" else "-"], RAX, R10)
        c.mem(b"\x8d", R11, key, -1)
        c.regs(BINARY["&"], key, R11)
        c.jump(head, NE)
        c.mark(done)
        c.emit(b"\xc3")

    def guard_view(self, pointer, length, *, nonempty=False, empty=None):
        """Check a view, then leave ZF set on zero or jump to an empty handler."""
        c = self.code
        ready = object() if empty is None else empty
        size_reg = ~length if length < 0 else RAX
        self.load(size_reg, length)
        c.test(size_reg)
        self.check(SIGN)  # Lengths must fit ptrdiff_t.
        if not nonempty:
            c.jump(ready, EQ)
        pointer_reg = ~pointer if pointer < 0 else RAX
        self.load(pointer_reg, pointer)
        c.test(pointer_reg)
        self.check(EQ)
        if empty is None:
            c.mark(ready)

    def compile_borrowed_length(self, op, swap, invert):
        c = self.code
        c.mark(self.qualify(self.fn.args[0]))
        self.guard_view(~RCX, ~RDX)
        self.guard_view(~R8, ~R9)
        left, right = (R9, RDX) if swap else (RDX, R9)
        c.compare(left, right)
        c.mov(RAX, RDX)
        condition = CONDITIONS[op] ^ int(not invert)
        c.regs(bytes((0x0f, 0x40 + condition)), R9, RAX)
        c.emit(b"\xc3")
        c.mark(self.trap)
        c.emit(b"\x0f\x0b")

    def compile_crc32(self, polynomial, seeded):
        c = self.code
        blocks, tail, pair, last, done = (object() for _ in range(5))
        c.mark(self.qualify(self.fn.args[0]))
        self.guard_view(~RCX, ~RDX)
        if seeded:
            c.mov(RAX, R8, wide=False)
            c.regs(b"\xf7", RAX, 2, wide=False)  # not eax
        else:
            c.immediate(RAX, 0xffffffff)
        c.test(RDX)
        c.jump(done, EQ)
        c.mov(R11, RDX)
        table = reflected_crc_table(polynomial, 8)
        second = tuple((word >> 8) ^ table[word & 255] for word in table)
        literal = pack("<512I", *table, *second).hex()
        c.literals.setdefault(literal, None)
        c.rel(b"\x4c\x8d\x0d", literal)  # lea r9, [rip + table]

        def update_word(offset):
            c.mem(b"\x0f\xb7", RDX, RCX, offset, wide=False)
            c.regs(b"\x31", RAX, RDX, wide=False)
            c.regs(b"\x0f\xb6", RAX, R10, wide=False)  # al
            c.regs(b"\x0f\xb6", 4, RDX, wide=False)    # ah, without a REX prefix
            c.regs(b"\xc1", RAX, 5, wide=False)
            c.emit(b"\x10")
            c.indexed_mem(b"\x33", RAX, R9, R10, 1024, wide=False, shift=2)
            c.indexed_mem(b"\x33", RAX, R9, RDX, wide=False, shift=2)

        c.compare_immediate(R11, 8)
        c.jump(tail, BELOW)
        c.mark(blocks)
        for offset in (0, 2, 4, 6):
            update_word(offset)
        c.imm8(RCX, 0, 8)
        c.imm8(R11, 5, 8)
        c.compare_immediate(R11, 8)
        c.jump(blocks, ABOVE_EQ)
        c.mark(tail)
        c.compare_immediate(R11, 2)
        c.jump(last, BELOW)
        c.mark(pair)
        update_word(0)
        c.imm8(RCX, 0, 2)
        c.imm8(R11, 5, 2)
        c.compare_immediate(R11, 2)
        c.jump(pair, ABOVE_EQ)
        c.mark(last)
        c.test(R11)
        c.jump(done, EQ)
        c.mem(b"\x0f\xb6", RDX, RCX, 0, wide=False)
        c.regs(b"\x31", RAX, RDX, wide=False)
        c.regs(b"\x0f\xb6", RAX, R10, wide=False)
        c.regs(b"\xc1", RAX, 5, wide=False)
        c.emit(b"\x08")
        c.indexed_mem(b"\x33", RAX, R9, R10, wide=False, shift=2)
        c.mark(done)
        c.regs(b"\xf7", RAX, 2, wide=False)
        c.emit(b"\xc3")
        c.mark(self.trap)
        c.emit(b"\x0f\x0b")

    def compile_anchored_search(self, minimum, anchor, checks):
        c = self.code
        vector, advance, vector_hit, scalar, step, found, missing = (object() for _ in range(7))
        distance = max(offset for offset, _ in checks)
        stride = 16 - distance
        groups = {anchor: []}
        for offset, value in checks:
            groups.setdefault(value, []).append(offset)
        pattern = dict(checks) | {0: anchor}
        paired = alternating_byte_pair(anchor, checks) is not None
        c.mark(self.qualify(self.fn.args[0]))
        self.guard_view(~RCX, ~RDX, empty=missing)
        c.immediate(RAX, minimum)
        c.compare(R8, RAX)
        c.regs(b"\x0f\x42", RAX, R8)  # cmovb r8, rax
        c.compare(R8, RDX)
        c.jump(missing, ABOVE_EQ)
        # Recover the result from the original and remaining lengths on a hit.
        c.mov(R10, RDX)
        c.regs(b"\x29", RDX, R8)
        c.regs(b"\x01", RCX, R8)

        def byte_mask(vector_key, output, temp):
            if temp:
                c.regs(b"\x66\x0f\x6f", 0, temp, wide=False)
            c.regs(b"\x66\x0f\x74", vector_key, temp, wide=False)
            c.emit(b"\x66")
            c.regs(b"\x0f\xd7", temp, output, wide=False)  # pmovmskb

        if len(groups) <= 4:
            c.compare_immediate(RDX, stride)
            c.jump(scalar, BELOW)
            for key, index in zip(groups, range(1, 5)):
                if key:
                    c.immediate(RAX, key * 0x01010101)
                    c.regs(b"\x66\x0f\x6e", RAX, index, wide=False)  # movd xmm, eax
                    c.regs(b"\x66\x0f\x70", index, index, wide=False)
                    c.emit(b"\x00")  # pshufd xmm, xmm, 0
                else:
                    c.regs(b"\x66\x0f\xef", index, index, wide=False)
            # Skip a long prefix without anchors in 64-byte chunks.
            bulk = object()
            c.compare_immediate(RDX, 64)
            c.jump(vector, BELOW)
            c.mark(bulk)
            for offset in (0, 16, 32, 48):
                dest = 5 if offset else 0
                c.mem(b"\xf3\x0f\x6f", dest, RCX, offset, wide=False)
                c.regs(b"\x66\x0f\x74", 1, dest, wide=False)
                if offset:
                    c.regs(b"\x66\x0f\xeb", 5, 0, wide=False)  # por xmm0, xmm5
            c.regs(b"\x66\x0f\xd7", 0, RAX, wide=False)
            c.test()
            c.jump(vector, NE)
            c.imm8(RCX, 0, 64)
            c.imm8(RDX, 5, 64)
            c.compare_immediate(RDX, 64)
            c.jump(bulk, ABOVE_EQ)
            c.compare_immediate(RDX, stride)
            c.jump(scalar, BELOW)
            c.mark(vector)
            c.mem(b"\xf3\x0f\x6f", 0, RCX, -distance, wide=False)
            if paired:
                # Compare both bytes in SIMD lanes, then keep pairs that have
                # another pair two lanes earlier. The shifts clear the first
                # three lanes because they cannot end a complete match.
                c.regs(b"\x66\x0f\x6f", 0, 5, wide=False)  # movdqa xmm5, xmm0
                c.regs(b"\x66\x0f\x74", 2, 5, wide=False)  # pcmpeqb xmm5, xmm2
                # Reject a block without the other byte before looking for pairs.
                c.emit(b"\x66\x0f\xd7\xc5")  # pmovmskb eax, xmm5
                c.regs(b"\x85", RAX, RAX, wide=False)
                c.jump(advance, EQ)
                c.regs(b"\x66\x0f\x74", 1, 0, wide=False)  # pcmpeqb xmm0, xmm1 (anchor)
                c.emit(b"\x66\x0f\x73\xfd\x01")  # pslldq xmm5, 1
                c.regs(b"\x66\x0f\xdb", 5, 0, wide=False)  # pand xmm0, xmm5
                c.regs(b"\x66\x0f\x6f", 0, 5, wide=False)
                c.emit(b"\x66\x0f\x73\xfd\x02")  # pslldq xmm5, 2
                c.regs(b"\x66\x0f\xdb", 5, 0, wide=False)
                c.emit(b"\x66\x0f\xd7\xc0")  # pmovmskb eax, xmm0
                c.regs(b"\x85", RAX, RAX, wide=False)
            else:
                byte_mask(1, RAX, 5 if len(groups) > 1 else 0)
                valid_lanes = 65535 << distance & 65535
                if groups[anchor]:
                    c.regs(b"\x89", R9, RAX, wide=False)
                c.mask(RAX, valid_lanes)
                c.jump(advance, EQ)
                for index, offsets in enumerate(groups.values(), 1):
                    if index != 1:
                        byte_mask(index, R9, 0 if index == len(groups) else 5)
                    previous = 0
                    for offset in sorted(set(offsets)):
                        c.regs(b"\xc1", R9, 4, wide=False)
                        c.emit(bytes((offset - previous,)))
                        c.regs(b"\x21", RAX, R9, wide=False)
                        previous = offset
            c.jump(vector_hit, NE)
            c.mark(advance)
            c.imm8(RCX, 0, stride)
            c.imm8(RDX, 5, stride)
            c.compare_immediate(RDX, stride)
            c.jump(vector, ABOVE_EQ)
        c.mark(scalar)
        c.test(RDX)
        c.jump(missing, EQ)
        width = distance + 1
        complete = width in (2, 4, 8) and len(checks) == distance and len(pattern) == width
        if complete:
            packed = bytes(pattern[offset] for offset in range(distance, -1, -1))
            if width == 8:
                c.immediate(R9, int.from_bytes(packed, "little"))
        tail = object()
        c.mark(tail)
        if complete:
            if width == 8:
                c.mem(b"\x39", R9, RCX, -distance)
            else:
                if width == 2:
                    c.emit(b"\x66")
                c.mem(b"\x81", 7, RCX, -distance, wide=False)
                c.emit(packed)
            c.jump(found, EQ)
        else:
            for offset, value in ((0, anchor), *checks):
                c.mem(b"\x80", 7, RCX, -offset, wide=False)
                c.emit(bytes((value,)))
                c.jump(step, NE)
            c.jump(found)
        c.mark(step)
        c.imm8(RCX, 0, 1)
        c.imm8(RDX, 5, 1)
        c.jump(tail, NE)
        c.mark(missing)
        c.emit(b"\x31\xc0\x31\xd2\xc3")  # None
        if len(groups) <= 4:
            c.mark(vector_hit)
            c.regs(b"\x0f\xbc", RAX, RAX, wide=False)
            c.imm8(RAX, 5, distance)
            c.regs(b"\x01", R10, RAX)
        c.mark(found)
        c.regs(b"\x29", R10, RDX)
        c.mem(b"\x8d", RDX, R10, 1)
        c.immediate(RAX, 1)
        c.emit(b"\xc3")
        c.mark(self.trap)
        c.emit(b"\x0f\x0b")

    def compile_borrowed_index(self, view, index):
        c = self.code
        c.mark(self.qualify(self.fn.args[0]))
        pointer, length, offset = (RCX, RDX, R8) if view == 0 else (RDX, R8, RCX)
        displacement = index is not None and index < 1 << 31
        if displacement:
            c.compare_immediate(length, index)
            self.check(BELOW_EQ)
        else:
            if index is not None:
                c.immediate(offset, index)
            c.compare(offset, length)
            self.check(ABOVE_EQ)
        self.guard_view(~pointer, ~length, nonempty=True)
        if displacement:
            c.mem(b"\x0f\xb6", RAX, pointer, index, wide=False)
        else:
            c.byte_at(RAX, pointer, offset)
        c.emit(b"\xc3")
        c.mark(self.trap)
        c.emit(b"\x0f\x0b")

    def compile_borrowed_store(self, op, kind, result):
        c = self.code
        c.mark(self.qualify(self.fn.args[0]))
        c.compare(R8, RDX)
        self.check(ABOVE_EQ)
        self.guard_view(~RCX, ~RDX, nonempty=True)
        if kind == "byte":
            value = R9
            if op is not None:
                c.byte_at(RAX, RCX, R8)
                c.regs(BINARY[op], RAX, R9, wide=False)
                value = RAX
            c.byte_at(value, RCX, R8, write=b"\x88")
            c.regs(b"\x0f\xb6", value, RAX, wide=False)
        else:
            write = b"\x88" if op is None else bytes((BINARY[op][0] - 1,))
            c.byte_at(R9, RCX, R8, write=write)
        if kind == "literal":
            c.immediate(RAX, result)
        elif kind == "argument":
            c.mov(RAX, R8 if result == 1 else R9)
        c.emit(b"\xc3")
        c.mark(self.trap)
        c.emit(b"\x0f\x0b")

    def compile_borrowed_update(self, op, limit, key, result):
        c = self.code
        done = object()
        c.mark(self.qualify(self.fn.args[0]))
        if result in {"len", "count"}:
            c.mov(RAX, RDX)
        elif isinstance(result, tuple):
            c.mov(RAX, ARGUMENTS[result[1] + 1])
        elif result == 0:
            c.regs(b"\x31", RAX, RAX, wide=False)
        else:
            c.immediate(RAX, result)
        self.guard_view(~RCX, ~RDX, empty=done)
        if limit is not None:
            if isinstance(limit, int):
                cap = R11
                c.immediate(cap, limit)
            else:
                cap = ARGUMENTS[limit[1] + 1]
            c.compare(RDX, cap)
            c.regs(b"\x0f\x47", cap, RDX)  # cmova rdx, cap
            if result == "count":
                c.mov(RAX, RDX)
            if not isinstance(limit, int):
                c.test(RDX)
                c.jump(done, EQ)
        if isinstance(key, tuple):
            mode, index = key
            c.mov(R8, ARGUMENTS[index + 1])
            if mode == "neg":
                c.regs(b"\xf7", R8, 3, wide=False)  # Only the low byte is used.
        else:
            c.immediate(R8, key)
        self.emit_byte_update(op, done, limit=limit if isinstance(limit, int) else None)
        c.emit(b"\xc3")
        c.mark(self.trap)
        c.emit(b"\x0f\x0b")

    def compile_decimal_formatter(self):
        c = self.code
        small, count_pairs, count_head, length_ready, pair, one, done, missing = (object() for _ in range(8))
        value, capacity, multiplier, remaining = R8, R9, R10, R11
        c.mark(self.qualify(self.fn.args[0]))
        self.guard_view(~RCX, ~RDX, empty=missing)
        c.compare_immediate(value, 10)
        c.jump(small, BELOW)

        def quotient_by_100():
            # n / 100 = (n >> 2) / 25. The shortened dividend is below 2**62,
            # so rounding 2**67 / 25 up adds less than 1/25 to the quotient.
            c.regs(b"\xc1", RAX, 5)
            c.emit(b"\x02")
            c.regs(b"\xf7", multiplier, 4)  # mul: the high word is in rdx.
            c.regs(b"\xc1", RDX, 5)
            c.emit(b"\x03")

        c.mov(capacity, RDX)
        c.immediate(multiplier, ((1 << 67) + 24) // 25)
        c.immediate(remaining, 1)
        c.mov(RAX, value)
        c.compare_immediate(RAX, 100)
        c.jump(count_head, BELOW)
        c.mark(count_pairs)
        quotient_by_100()
        c.mov(RAX, RDX)
        c.imm8(remaining, 0, 2)
        c.compare_immediate(RAX, 100)
        c.jump(count_pairs, ABOVE_EQ)
        c.mark(count_head)
        c.compare_immediate(RAX, 10)
        c.jump(length_ready, BELOW)
        c.imm8(remaining, 0, 1)
        c.mark(length_ready)
        c.compare(remaining, capacity)
        c.jump(missing, ABOVE)
        c.mov(capacity, remaining)  # Retain the return length.

        c.mark(pair)
        c.mov(RAX, value)
        quotient_by_100()
        c.regs(b"\x6b", RDX, RAX)
        c.emit(b"\x64")  # imul rax, rdx, 100
        c.regs(BINARY["-"], value, RAX)
        # For 0 <= r < 100, (r * 103) >> 10 is floor(r / 10). Pack the
        # tens and ones directly into the low and high byte of one word.
        c.regs(b"\x6b", value, RAX, wide=False)
        c.emit(b"\x67")
        c.regs(b"\xc1", RAX, 5, wide=False)
        c.emit(b"\x0a")
        c.regs(b"\x69", RAX, RAX, wide=False)
        c.emit(pack("<i", 1 - 10 * 256))
        c.regs(b"\xc1", value, 4, wide=False)
        c.emit(b"\x08")
        c.indexed_mem(b"\x8d", RAX, RAX, value, 0x3030, wide=False)
        c.imm8(remaining, 5, 2)
        c.emit(b"\x66")
        c.indexed_mem(b"\x89", RAX, RCX, remaining, wide=False)
        c.mov(value, RDX)
        c.jump(done, EQ)
        c.compare_immediate(remaining, 2)
        c.jump(pair, ABOVE_EQ)
        c.mark(one)
        c.imm8(value, 0, 48)
        c.mem(b"\x88", value, RCX, 0, wide=False)
        c.mark(done)
        c.mov(RAX, capacity)
        c.emit(b"\xc3")
        c.mark(small)
        c.immediate(capacity, 1)
        c.jump(one)
        c.mark(missing)
        c.regs(b"\x31", RAX, RAX, wide=False)
        c.emit(b"\xc3")
        c.mark(self.trap)
        c.emit(b"\x0f\x0b")

    def compile_decimal_parser(self):
        c = self.code
        words, prefix, digits, digit, success, missing = (object() for _ in range(6))
        wide, group, overflow = object(), object(), object()
        c.mark(self.qualify(self.fn.args[0]))
        self.guard_view(~RCX, ~RDX, empty=missing)
        c.mov(R8, RCX)
        c.regs(BINARY["+"], R8, RDX)  # End address.
        c.jump(self.trap, BELOW)
        c.compare_immediate(RDX, 4)
        c.jump(wide, ABOVE_EQ)
        c.mov(RDX, R8)
        c.regs(b"\x31", RAX, RAX, wide=False)

        def read_digit():
            c.mem(b"\x0f\xb6", R9, RCX, 0, wide=False)
            c.imm8(R9, 5, 48)
            c.compare_immediate(R9, 9)
            c.jump(missing, ABOVE)

        c.mark(digit)
        read_digit()
        c.regs(b"\x6b", RAX, RAX)
        c.emit(b"\x0a")  # imul rax, rax, 10
        c.regs(BINARY["+"], RAX, R9)
        c.imm8(RCX, 0, 1)
        c.compare(RCX, R8)
        c.jump(digit, NE)
        c.mark(overflow)
        c.compare(RCX, RDX)
        c.jump(success, EQ)
        read_digit()
        c.immediate(R11, 10)
        c.regs(b"\xf7", R11, 4)  # mul r11
        c.jump(missing, BELOW)
        c.regs(BINARY["+"], RAX, R9)
        c.jump(missing, BELOW)
        c.mark(success)
        c.mov(RDX, RAX)
        c.immediate(RAX, 1)
        c.emit(b"\xc3")

        c.mark(wide)
        c.compare_immediate(RDX, 20)
        c.mov(RDX, R8)
        c.jump(digits, BELOW)
        c.imm8(R8, 5, 1)  # The twentieth digit is checked separately.
        c.mem(b"\x8d", R9, RDX, -20)
        c.mov(RAX, R9)
        c.regs(BINARY["-"], RAX, RCX)
        c.jump(digits, EQ)
        c.compare_immediate(RAX, 8)
        c.jump(prefix, BELOW)
        c.mem(b"\x8d", R10, R9, -8)
        c.immediate(R11, 0x3030303030303030)
        c.mark(words)
        c.mem(b"\x39", R11, RCX, 0)  # cmp [rcx], r11
        c.jump(missing, NE)
        c.imm8(RCX, 0, 8)
        c.compare(RCX, R10)
        c.jump(words, BELOW_EQ)
        c.compare(RCX, R9)
        c.jump(digits, EQ)
        c.mark(prefix)
        c.mem(b"\x80", 7, RCX, 0, wide=False)
        c.emit(b"\x30")  # cmp byte [rcx], '0'
        c.jump(missing, NE)
        c.imm8(RCX, 0, 1)
        c.compare(RCX, R9)
        c.jump(prefix, NE)

        c.mark(digits)
        c.regs(b"\x31", RAX, RAX, wide=False)
        c.mem(b"\x8d", R11, R8, -4)
        c.mark(group)
        c.mem(b"\x8b", R9, RCX, 0, wide=False)
        c.mem(b"\x8d", R10, R9, -0x30303030, wide=False)
        c.regs(b"\x81", R9, 0, wide=False)
        c.emit(pack("<I", 0x46464646))
        # At the first invalid lane neither operation has an incoming carry
        # or borrow, and at least one sets that lane's high bit.
        c.regs(BINARY["|"], R9, R10, wide=False)
        c.regs(b"\xf7", R9, 0, wide=False)
        c.emit(pack("<I", 0x80808080))
        c.jump(missing, NE)

        # The byte lanes of r10 now contain 0..9. Form two base-100
        # pairs, then combine the pair values into one base-10000 digit.
        c.regs(b"\x69", R10, R10, wide=False)
        c.emit(pack("<I", 1 + 10 * 256))
        c.regs(b"\xc1", R10, 5, wide=False)
        c.emit(b"\x08")
        c.mask(R10, 0x00ff00ff)
        c.regs(b"\x69", R10, R10, wide=False)
        c.emit(pack("<I", 1 + 100 * 65536))
        c.regs(b"\xc1", R10, 5, wide=False)
        c.emit(b"\x10")
        c.regs(b"\x69", RAX, RAX)
        c.emit(pack("<I", 10000))
        c.regs(BINARY["+"], RAX, R10)
        c.imm8(RCX, 0, 4)
        c.compare(RCX, R11)
        c.jump(group, BELOW_EQ)
        c.compare(RCX, R8)
        c.jump(digit, NE)
        c.jump(overflow)
        c.mark(missing)
        for register in (RAX, RDX):
            c.regs(b"\x31", register, register, wide=False)
        c.emit(b"\xc3")
        c.mark(self.trap)
        c.emit(b"\x0f\x0b")

    def compile_checked_byte_view(self, kind):
        c = self.code
        miss = object()
        c.mark(self.qualify(self.fn.args[0]))
        self.guard_view(~RCX, ~RDX)
        end = R9 if kind == "slice" else RDX
        if kind == "slice":
            c.compare(end, RDX)
            c.jump(miss, ABOVE)
        c.compare(R8, end)
        c.jump(miss, ABOVE)
        c.mov(RAX, RCX)
        c.regs(b"\x01", RAX, R8)
        if kind == "slice":
            c.mov(RDX, end)
        c.regs(b"\x29", RDX, R8)
        c.emit(b"\xc3")
        c.mark(miss)
        c.regs(b"\x31", RAX, RAX, wide=False)
        c.immediate(RDX, MAX)
        c.emit(b"\xc3")
        c.mark(self.trap)
        c.emit(b"\x0f\x0b")

    def compile_checked_word_access(self, fallback=None, *, index_shift=3):
        c = self.code
        store = fallback is None
        tagged = not store and fallback.kind == "variant"
        missing = object()
        c.mark(self.qualify(self.fn.args[0]))
        self.guard_view(~RCX, ~RDX, empty=missing)
        if index_shift:
            c.regs(b"\xc1", RDX, 5)
            c.emit(b"\x03")  # shr rdx, 3: ignore partial trailing words.
        else:
            c.compare_immediate(RDX, 8)
            c.jump(missing, BELOW)
            c.imm8(RDX, 5, 8)  # sub rdx, 8: last complete byte offset.
        c.compare(R8, RDX)
        c.jump(missing, ABOVE_EQ if index_shift else ABOVE)
        if store:
            c.indexed_mem(b"\x89", R9, RCX, R8, shift=index_shift)
        else:
            c.indexed_mem(b"\x8b", RDX if tagged else RAX, RCX, R8, shift=index_shift)
        if store or tagged:
            c.immediate(RAX, 1)
        c.emit(b"\xc3")
        c.mark(missing)
        if not store and fallback.kind == "var":
            c.mov(RAX, R9)
        elif not store and fallback.kind == "num" and fallback.args[0]:
            c.immediate(RAX, fallback.args[0])
        else:
            c.regs(b"\x31", RAX, RAX, wide=False)
        if tagged:
            c.regs(b"\x31", RDX, RDX, wide=False)
        c.emit(b"\xc3")
        c.mark(self.trap)
        c.emit(b"\x0f\x0b")

    def compile_word_lower_bound(self):
        c = self.code
        head, narrow_high, step, done = (object() for _ in range(4))
        c.mark(self.qualify(self.fn.args[0]))
        self.guard_view(~RCX, ~RDX)
        c.regs(b"\x31", RAX, RAX, wide=False)
        c.regs(b"\xc1", RDX, 5)
        c.emit(b"\x03")  # shr rdx, 3: count complete words.
        c.jump(done, EQ)
        c.mark(head)
        c.indexed_mem(b"\x8d", R9, RAX, RDX)
        c.regs(b"\xd1", R9, 5)  # shr r9, 1: midpoint of the current interval.
        c.indexed_mem(b"\x39", R8, RCX, R9, shift=3)
        c.jump(narrow_high, ABOVE_EQ)
        c.mem(b"\x8d", RAX, R9, 1)
        c.jump(step)
        c.mark(narrow_high)
        c.mov(RDX, R9)
        c.mark(step)
        c.compare(RAX, RDX)
        c.jump(head, BELOW)
        c.mark(done)
        c.emit(b"\xc3")
        c.mark(self.trap)
        c.emit(b"\x0f\x0b")

    def compile_leaf(self):
        name, params, body = self.fn.args
        if table := utf8_tail_table(self.fn):
            self.compile_utf8_tail(table)
            return True
        if run := ascii_prefix_entry(self.fn):
            self.compile_ascii_run(reject_nul=run == "text")
            return True
        if checked_decimal_parser(self.fn):
            self.compile_decimal_parser()
            return True
        if checked_decimal_formatter(self.fn):
            self.compile_decimal_formatter()
            return True
        if word_store := checked_word_store(self.fn):
            self.compile_checked_word_access(index_shift=word_store[4])
            return True
        if word_read := checked_word_read(self.fn):
            fallback, index_shift = word_read
            self.compile_checked_word_access(fallback, index_shift=index_shift)
            return True
        if view := checked_byte_view(self.fn):
            self.compile_checked_byte_view(view)
            return True
        if self.compile_prefix_copy_leaf():
            return True
        if store := borrowed_byte_store(self.fn):
            self.compile_borrowed_store(*store)
            return True
        if read := borrowed_byte_index(self.fn):
            self.compile_borrowed_index(*read)
            return True
        if update := borrowed_byte_update(self.fn):
            self.compile_borrowed_update(*update)
            return True
        if length := borrowed_length_selection(self.fn):
            self.compile_borrowed_length(*length)
            return True
        if result := borrowed_length_result(self.fn):
            c = self.code
            c.mark(self.qualify(name))
            self.guard_view(~RCX, ~RDX)
            if result == "len":
                c.mov(RAX, RDX)
            else:
                c.setcc(CONDITIONS[result])
            c.emit(b"\xc3")
            c.mark(self.trap)
            c.emit(b"\x0f\x0b")
            return True
        if fold := scalar_bitwise_fold(self.fn):
            self.compile_bitwise_fold(*fold)
            return True
        if (self.fn.byte_params or self.fn.owns_signature or self.fn.tagged_signature
                or len(params) > len(ARGUMENTS)):
            return False
        match body:
            case (Node("for", (index, limit, updates)), Node("ret", (Node("var", (target,)),))) \
                    if counted_index_sum(index, updates, set(params)) == target and leaf_scalar(limit):
                c = self.code
                scope = {param: (~reg, None) for param, reg in zip(params, ARGUMENTS)}
                accumulator = ~scope[target][0]
                c.mark(self.qualify(name))
                self.expression(limit, scope)
                c.index_sum(R10 if accumulator == RCX else RCX)
                self.read_operand(VALUE_OPERAND["+"], RAX, scope[target][0])
                c.emit(b"\xc3")
                return True
        if (limit := square_sum_entry(params, body)) is not None and leaf_scalar(limit):
            scope = {param: (~reg, None) for param, reg in zip(params, ARGUMENTS)}
            self.code.mark(self.qualify(name))
            self.expression(limit, scope)
            self.code.square_sum()
            self.code.emit(b"\xc3")
            return True
        if len(body) != 1 or body[0].kind != "ret":
            return False
        value, = body[0].args
        if (index := prefix_xor_argument(value, params)) is not None:
            c = self.code
            count = ARGUMENTS[index]
            previous = R10 if count == RDX else RDX
            c.mark(self.qualify(name))
            c.prefix_xor(count, previous, RCX)
            c.emit(b"\xc3")
            return True
        lookup = value.kind == "load" and value.args[0].kind == "bytes" and leaf_scalar(value.args[1])
        divisor = unsigned_constant_divisor(value)
        selection = argument_selection(value, params)
        pair = (dynamic_unsigned_division_operands(*value.args[1:]) if value.kind == "bin"
                and value.args[0] not in {"&&", "||"} else None)
        stackless_pair = pair and pair[1].kind == "var" and leaf_scalar(pair[0])
        rotation = value.args[1] if value.kind == "call" and value.args[0] == "rol" else None
        register_rotate = rotation and rotation[1].kind == "var" and leaf_scalar(rotation[0])
        if not (lookup or selection or stackless_pair or register_rotate
                or (divisor and leaf_scalar(value.args[1])) or leaf_scalar(value)):
            return False

        c = self.code
        scope = {param: (~reg, None) for param, reg in zip(params, ARGUMENTS)}
        c.mark(self.qualify(name))
        add = immediate_on_right(value.args) if value.kind == "bin" and value.args[0] == "+" else None
        if lookup:
            self.static_byte(*value.args, scope, literal_read(*value.args), leaf=True)
        elif selection:
            self.select_scalar(value.args[1], scope)
        elif register_rotate:
            source, count = rotation
            self.expression(source, scope)
            c.mov(RCX, ~scope[count.args[0]][0])
            c.regs(b"\xd3", RAX, 0)  # rol rax, cl
        elif divisor:
            self.expression(value.args[1], scope)
            self.constant_unsigned_division(value.args[0], divisor)
        elif add and add[2].kind == "num" and 0 < add[2].args[0] < 1 << 31:
            _, source, bias = add
            scaled = immediate_on_right(source.args) if source.kind == "bin" and source.args[0] == "*" else None
            if scaled and scaled[2].kind == "num" and scaled[2].args[0] in {3, 5, 9}:
                reg = self.leaf_operand(scaled[1], scope)
                c.scaled_sum(RAX, reg, scaled[2].args[0], bias.args[0])
            else:
                c.mem(b"\x8d", RAX, self.leaf_operand(source, scope), bias.args[0])
        elif (value.kind == "bin" and value.args[0] == "-" and value.args[1].kind == "num"
              and scalar_immediate("+", value.args[1].args[0])):
            _, bias, source = value.args
            reg = self.leaf_operand(source, scope)
            if reg == RAX:
                c.regs(b"\xf7", RAX, 3)
                if bias.args[0]:
                    self.immediate_binary("+", bias.args[0])
            else:
                c.immediate(RAX, bias.args[0])
                c.regs(b"\x29", RAX, reg)
        else:
            self.expression(value, scope)
        c.emit(b"\xc3")
        if self.has_trap:
            c.mark(self.trap)
            c.emit(b"\x0f\x0b")
        # The Windows unwinder can simulate a return because RSP and all
        # nonvolatile registers are untouched. No function table row is needed.
        return True

    def compile_prefix_copy_leaf(self):
        if not (copy := borrowed_prefix_copy_leaf(self.fn)):
            return False
        dest, kind, result = copy
        c = self.code
        c.mark(self.qualify(self.fn.args[0]))
        done, reverse, disjoint = object(), object(), object()
        if kind == "len":
            c.mov(RAX, (RDX, R9)[result])
        elif kind == "count" or not result:
            c.regs(b"\x31", RAX, RAX, wide=False)
        else:
            c.immediate(RAX, result)
        self.guard_view(~RCX, ~RDX)
        self.guard_view(~R8, ~R9)
        c.jump(done, EQ)
        c.test(RDX)
        c.jump(done, EQ)
        c.mov(R11, R8)
        c.regs(b"\x29", R11, RCX)
        c.jump(reverse, BELOW)
        c.compare(R11, RDX)
        self.check(BELOW)
        c.jump(disjoint)
        c.mark(reverse)
        c.regs(b"\xf7", R11, 3)
        c.compare(R11, R9)
        self.check(BELOW)
        c.mark(disjoint)
        c.mov(R10, RDX)
        c.compare(RDX, R9)
        c.regs(b"\x0f\x47", R9, R10)  # cmova r10, r9
        if kind == "count":
            c.mov(RAX, R10)
        self.emit_prefix_copy(dest == 1, done)
        c.mark(done)
        c.emit(b"\xc3")
        c.mark(self.trap)
        c.emit(b"\x0f\x0b")
        return True

    def emit_prefix_copy(self, swap_views, done):
        """Inline small copies and tail-jump to the shared transfer for larger ones."""
        c = self.code
        four, one = object(), object()
        if swap_views:
            c.regs(b"\x87", RCX, R8)
        dest, source = RCX, R8
        if c.prefix_transfer is None:
            c.prefix_transfer = object()
        c.compare_immediate(R10, 8)
        c.jump(c.prefix_transfer, ABOVE_EQ)
        c.compare_immediate(R10, 2)
        c.jump(one, BELOW)
        for end, pointer in ((R11, source), (RDX, dest)):
            rex = 0x4a | (end >> 3) << 2 | (pointer >> 3)
            c.emit(bytes((rex, 0x8d, (end & 7) << 3 | 4, 0x10 | (pointer & 7))))  # lea end, [pointer+r10]

        def endpoints(width):
            for src, dst, offset in ((source, dest, 0), (R11, RDX, -width)):
                if width == 2:
                    c.emit(b"\x66")
                c.mem(b"\x8b", R9, src, offset, wide=width == 8)
                if width == 2:
                    c.emit(b"\x66")
                c.mem(b"\x89", R9, dst, offset, wide=width == 8)
            c.jump(done)

        c.compare_immediate(R10, 4)
        c.jump(four, ABOVE_EQ)
        endpoints(2)
        c.mark(four)
        endpoints(4)
        c.mark(one)
        c.mem(b"\x8a", R9, source, 0, wide=False)
        c.mem(b"\x88", R9, dest, 0, wide=False)

    def compile(self):
        if self.compile_leaf():
            return
        c = self.code
        name, params, body = self.fn.args
        if polynomial := reflected_crc32(self.fn):
            self.compile_crc32(polynomial, len(params) == 2)
            return
        affix = self.fn.tag_result == "qV"
        if pair := byte_prefix_entry(self.fn, affix=affix):
            self.compile_borrowed_prefix(pair[0] != params[0], pair[2], pair[3], affix=affix)
            return
        if pair := byte_prefix_entry(self.fn, ascii_case=True):
            self.compile_ascii_prefix(pair[0] != params[0])
            return
        pairs = {*self.fn.byte_params, *self.fn.owner_params, *(i for i, _ in self.fn.tag_params)}
        statement_nodes = tuple(nodes(body))
        kinds = {node.kind for node in statement_nodes}
        needs_copy = kinds & {"copy", "slide"} or borrowed_prefix_copy(self.fn)
        reserved = (RSI, RDI) if needs_copy else (RDI,) if "fill" in kinds else ()
        heap = bool(self.fn.owner_params) or any(self.is_owner(node) for node in statement_nodes)
        self.locations = register_plan(params, pairs, body, self.paired, calls=heap, reserved=reserved)
        registers = tuple(reg for reg in NONVOLATILE if ~reg in self.locations.values() or reg in reserved)
        label = self.qualify(name)
        saved = c.function(label, None, registers)
        allocation = len(c.data) - 7
        index = 0
        scope = {}
        stack_args = []
        for i, param in enumerate(params):
            view = i in pairs
            binding = self.binding(param, view)
            scope[param] = binding
            for location in binding[:2 if view else 1]:
                if index < 4:
                    self.save(location, ARGUMENTS[index])
                else:
                    c.load(RAX, 0x1000)
                    stack_args.append((len(c.data) - 4, 8 + index * 8))
                    self.save(location)
                index += 1
        self.owners = [scope[params[i]] for i in self.fn.owner_params]
        for i in self.fn.byte_params:
            offset, length = scope[params[i]]
            self.guard_view(offset, length)
        optional_views = {i for i, ty in self.fn.tag_params if ty in VIEW_OPTIONS}
        for i, ty in self.fn.tag_params:
            if ty in VIEW_OPTIONS:
                offset, length = scope[params[i]]
                absent = object()
                self.load(RAX, length)
                c.compare_immediate(RAX, -1)
                c.jump(absent, EQ)
                self.guard_view(offset, length)
                c.mark(absent)
        for i in self.fn.mut_params:
            for j in (*self.fn.byte_params, *sorted(optional_views)):
                if j == i or (j < i and j in self.fn.mut_params):
                    continue
                a, na = scope[params[i]]
                b, nb = scope[params[j]]
                ordered, disjoint = object(), object()
                for index, length in ((i, na), (j, nb)):
                    self.load(RAX, length)
                    c.test()
                    c.jump(disjoint, EQ)
                    if index in optional_views:
                        c.jump(disjoint, SIGN)
                self.load(RAX, a)
                self.load(RCX, b)
                c.compare(RAX, RCX)
                c.jump(ordered, BELOW_EQ)
                c.regs(b"\x29", RAX, RCX)
                self.compare(RAX, nb)
                self.check(BELOW)
                c.jump(disjoint)
                c.mark(ordered)
                c.regs(b"\x29", RCX, RAX)
                self.compare(RCX, na)
                self.check(BELOW)
                c.mark(disjoint)
        self.block(body, scope, tail=True)
        push_bytes = len(saved) * 8
        frame = align(self.outgoing + self.peak * 8 + push_bytes + 8, 16) - push_bytes - 8
        if frame + push_bytes >= 4096:
            raise H0Error(f"x64 stack frame for {name!r} exceeds the current single-page limit")
        c.set_frame(allocation, frame)
        for site, offset in stack_args:
            c.data[site:site + 4] = pack("<i", frame + push_bytes + offset)
        c.mark(self.exit)
        c.epilogue(frame, saved)
        if self.has_trap:
            c.mark(self.trap)
            c.emit(b"\x0f\x0b")
        c.end_function(label, frame, saved)

    def repeat_invariant_update(self, end, update, scope):
        target, op, amount = update
        c = self.code
        base = self.slots
        done = object()
        if end.kind == "num":
            if not end.args[0]:
                return
        else:
            if end.kind == "var":
                count = scope[end.args[0]][0]
                self.load(RAX, count)
            elif end.kind == "len" and end.args[0].kind == "var":
                count = scope[end.args[0].args[0]][1]
                self.load(RAX, count)
            else:
                self.expression(end, scope)
                count = self.slot()
                c.save(count)
            c.test()
            c.jump(done, EQ)

        self.expression(amount, scope)
        if op == "^":
            if end.kind != "num":
                self.load(RCX, count)
                c.emit(b"\xf6\xc1\x01")  # test cl, 1
                c.jump(done, EQ)
        elif end.kind != "num":
            self.read_operand(VALUE_OPERAND["*"], RAX, count)
        elif end.args[0] != 1:
            if scalar_immediate("*", end.args[0]):
                self.immediate_binary("*", end.args[0])
            else:
                c.immediate(RCX, end.args[0])
                c.regs(VALUE_OPERAND["*"], RCX, RAX)

        slot = scope[target][0]
        if op == "-":
            self.load(RCX, slot)
            c.regs(BINARY["-"], RCX, RAX)
            self.save(slot, RCX)
        elif op == "+" or end.kind != "num" or end.args[0] & 1:
            self.read_operand(VALUE_OPERAND[op], RAX, slot)
            self.save(slot)
        c.mark(done)
        self.slots = base

    def float_loop(self, index, end, body, scope):
        """Allocate XMM registers across call-free counted floating-point updates."""
        carried = {}
        references = Counter()
        updates = []
        available = {name for name, (_, span) in scope.items() if span is None}
        needed, width = 0, None
        for statement in body:
            if statement.kind != "set":
                return False
            name, op, rhs = statement.args
            if (name == index or op != "=" or rhs.kind != "call"
                    or FLOAT_BINARY.get(rhs.args[0]) not in FLOAT_ARITHMETIC):
                return False
            rhs_width = FLOAT_WIDTHS[rhs.args[0]]
            if width is not None and rhs_width != width:
                return False
            width = rhs_width
            needed = max(needed, float_registers(rhs, width))
            if name not in carried:
                carried[name] = len(carried)
            if len(carried) + needed > 6:
                return False
            leaves = tuple(float_leaves(rhs, width))
            if any(kind == "var" and atom not in available for kind, atom in leaves):
                return False
            references.update(leaves)
            updates.append((name, rhs, leaves))
            available.add(name)
        if not updates:
            return False

        in_use = {~loc for locations in scope.values() for loc in locations if loc is not None and loc < 0}
        counter = next((reg for reg in (R10, R11, RCX, RDX, R8, R9) if reg not in in_use), None)
        if counter is None:
            return False
        resident = {("var", name): reg for name, reg in carried.items()}
        invariants = (key for key, _ in references.most_common() if key not in resident)
        for _, key in zip(range(6 - needed - len(carried)), invariants):
            resident[key] = len(resident)
        scratch = len(resident)

        c = self.code
        head, done = object(), object()
        self.expression(end, scope)
        c.test()
        c.jump(done, EQ)
        c.mov(counter, RAX)
        for (kind, value), reg in resident.items():
            if kind == "num" or value in scope:
                self.float_register(Node(kind, (value,), end.pos), reg, scope, width)
        c.mark(head)
        for name, rhs, leaves in updates:
            key = ("var", name)
            reg = carried[name]
            # An in-place update can overwrite its leftmost input after reading it.
            output = reg if key not in leaves or leaves[0] == key and leaves.count(key) == 1 else scratch
            self.float_register(rhs, output, scope, width, resident=resident,
                                scratch=scratch + int(output == scratch))
            if output != reg:
                c.regs(b"\x0f\x28", output, reg, wide=False)
        c.imm8(counter, 5, 1)
        c.jump(head, NE)
        for name, reg in carried.items():
            if name not in scope:
                continue
            c.emit(b"\x66")
            c.regs(b"\x0f\x7e", RAX, reg, wide=width == 64)
            self.save(scope[name][0])
        c.mark(done)
        return True

    def loop(self, kind, args, scope, following, block, position):
        c = self.code
        if kind == "for":
            name, end, body = args
            scalars = {local for local, (_, size) in scope.items() if size is None}
            if reduction := word_sum_reduction(args, scope, scalars, block, position):
                target, view, width, big_endian, limit = reduction
                self.sum_word_prefix(scope[view], scope[target][0], end, scope, width, big_endian, limit)
                return
            if reduction := byte_xor_reduction(args, scope, scalars, block, position, minimum=16):
                target, view = reduction
                self.reduce_byte_xor(scope[view], scope[target][0], end, scope)
                return
            if reduction := byte_product_reduction(args, scope, scalars, block, position):
                target, left, right, limit = reduction
                self.reduce_byte_products(scope[target][0], left, right, end, scope, limit)
                return
            if target := counted_index_sum(name, body, scalars):
                self.expression(end, scope)
                c.index_sum()
                slot = scope[target][0]
                self.read_operand(VALUE_OPERAND["+"], RAX, slot)
                self.save(slot)
                return
            if update := invariant_scalar_update(name, body, scalars):
                self.repeat_invariant_update(end, update, scope)
                return
            if reduction := masked_record_reduction(name, body, self.row_helpers):
                target, view, shift = reduction.target, reduction.view, reduction.shift
                proved = (view, shift) in self.loop_bounds.get(id(block[position]), ())
                if (target in scalars and all(key in scalars for key, _, _ in reduction.keys)
                        and reduction.temporary not in scope
                        and view in scope and scope[view][1] is not None
                        and (proved or view in loop_length_views(end, shift))):
                    self.reduce_masked_records(scope[view], scope[target][0], end, scope, reduction)
                    return
            if filtered := masked_element_reduction(args, scalars, 8, block, position, byte_ranges=True):
                target, view, predicate, key, count, _, low = filtered
                self.reduce_masked_bytes(scope[view], scope[target][0], predicate, key, count, end, scope, low=low)
                return
            if extremum := byte_extremum_reduction(args, scalars, block, position):
                target, view, maximum, limit = extremum
                if limit >= 16:
                    self.reduce_byte_extremum(scope[view], scope[target][0], maximum, end, scope)
                    return
            for width in (16, 32):
                if filtered := masked_element_reduction(args, scalars, width, block, position):
                    target, view, predicate, key, count, _, _ = filtered
                    self.reduce_masked_words(scope[view], scope[target][0], predicate, key, count, end, scope, width)
                    return
            if self.float_loop(name, end, body, scope):
                return
        if kind == "while":
            scan = byte_scan(*args, scope)
            if scan:
                # The first guard to match a byte wins. Skipped zeroes contribute
                # nothing to a vector sum. Other skips need the ordinary loop.
                guards = {}
                for action, value in scan[-1]:
                    guards.setdefault(value, action)
                stops = [value for value, action in guards.items() if action == "break"]
                if len(stops) <= 1 and not any(value and action == "continue" for value, action in guards.items()):
                    self.scan_bytes(*scan[:-1], stops[0] if stops else None, guards.get(0) == "continue", scope)
                    return
        base = self.slots
        head, proceed, stop = object(), object(), object()
        self.loops.append((stop, proceed, len(self.owners)))
        if kind == "for":
            name, end, body = args
            if word := little_endian_word_read(args):
                target, view, start = word
                pointer, size = scope[view]
                self.load(RAX, scope[start][0])
                self.load(RDX, size)
                c.compare_immediate(RDX, 8)
                self.check(BELOW)
                c.imm8(RDX, 5, 8)
                c.compare(RAX, RDX)
                self.check(ABOVE)
                self.load(RCX, pointer)
                c.regs(b"\x01", RCX, RAX)
                c.mem(b"\x8b", RAX, RCX, 0)
                self.read_operand(b"\x0b", RAX, scope[target][0])
                self.save(scope[target][0])
                self.loops.pop()
                return
            if (pair := paired_byte_reduction(args)) is not None:
                op, accum, left, right = pair
                self.loops.pop()
                self.byte_pair_sum(op, end, scope[left][0], scope[right][0], scope[accum][0], scope)
                return
            if (weighted := indexed_byte_product(args, scope)) is not None:
                target, view = weighted
                self.loops.pop()
                self.sum_indexed_bytes(scope[view], scope[target][0], scope)
                return
            if (update := byte_update_loop(args)) is not None:
                view, op, key = update
                self.loops.pop()
                self.byte_update(scope[view], op, key, end, scope)
                return
            if search := byte_predicate_loop(args, scope, scalar_keys=scalars):
                view, predicate, reverse = search
                self.loops.pop()
                value, equal, result = predicate
                key = scope[value][0] if isinstance(value, str) else None
                self.byte_predicate(scope[view], value, equal, result, reverse=reverse, key=key)
                return
            if end.kind == "len" and end.args[0].kind == "var" and len(body) == 1:
                view = end.args[0].args[0]
                target = byte_sum_target(body[0], scope, view, name) if body[0].kind == "set" else None
                if target is not None:
                    small_result = False
                    match following:
                        case Node("ret", (Node("bin", ("&", Node("var", (result,)), Node("num", (mask,)))),)):
                            small_result = result == target and mask <= 255
                    self.loops.pop()
                    self.byte_sum(scope[view], scope[target][0], low_byte=small_result)
                    return
                rotate = byte_rotate_xor_pattern(body[0], view, name, scalars)
                if rotate is not None:
                    target, count, key = rotate
                    self.loops.pop()
                    self.byte_rotate_xor(scope[view], scope[target][0], count, key, scope)
                    return
                pattern = byte_fill_pattern(body[0], view, name, scope)
                if pattern is not None:
                    self.loops.pop()
                    self.byte_fill(scope[view], *pattern, scope)
                    return
            square = square_sum_accumulator(name, body)
            if square in scope:
                self.expression(end, scope)
                c.square_sum()
                self.read_operand(b"\x03", RAX, scope[square][0])
                self.save(scope[square][0])
                self.loops.pop()
                return
            affine = affine_local(body[0], body[1:], name, scope) if body else None
            if affine is not None:
                body = body[1:]
            reassigns_index = assigns(body, name)
            countdown = not reassigns_index and not any(
                node.kind == "var" and node.args == (name,) for node in nodes(body))
            if countdown:
                self.expression(end, scope)
            elif end.kind == "var" and not assigns(body, end.args[0]):
                limit = scope[end.args[0]][0]
                self.load(RAX, limit)
            elif end.kind == "len" and end.args[0].kind == "var" and not assigns(body, end.args[0].args[0]):
                limit = scope[end.args[0].args[0]][1]
                self.load(RAX, limit)
            else:
                limit = self.slot()
                self.expression(end, scope)
                c.save(limit)
            if end.kind != "num" or not end.args[0]:
                c.test()
                c.jump(stop, EQ)
            local, _ = self.binding(name)
            counter = self.slot() if reassigns_index else local
            if not countdown:
                c.immediate(RAX, 0)
            self.save(counter)
            loop_scope = scope.copy()
            if affine is not None:
                target, seed, stride = affine
                affine_location, _ = self.binding(target)
                self.expression(seed, scope)
                self.save(affine_location)
                loop_scope[target] = (affine_location, None)
            reg = ~counter if counter < 0 else RAX
            proven = () if countdown or reassigns_index else tuple(
                (*scope[view], local) for view in loop_length_views(end) if not assigns(body, view))
            inner_scope = loop_scope | {name: (local, None)}

            def iterations(head, proceed, read_bound=None):
                c.mark(head)
                if local != counter:
                    if counter >= 0:
                        self.load(reg, counter)
                    self.save(local, reg)
                previous = self.strided_read_bound
                self.strided_read_bound = read_bound
                self.block(body, inner_scope, repeated=True, proven=proven)
                self.strided_read_bound = previous
                c.mark(proceed)
                if affine is not None and stride:
                    destination = ~affine_location if affine_location < 0 else RAX
                    if affine_location >= 0:
                        self.load(RAX, affine_location)
                    if stride <= 127 or stride >= MAX - 127:
                        c.imm8(destination, 0, stride if stride <= 127 else stride - (MAX + 1))
                    else:
                        c.immediate(RCX, stride)
                        c.regs(b"\x01", destination, RCX)
                    if affine_location >= 0:
                        self.save(affine_location)
                if countdown:
                    if counter < 0:
                        c.regs(b"\xff", reg, 1)  # dec register
                    else:
                        c.mem(b"\xff", 1, RSP, counter)  # dec the private stack counter
                    c.jump(head, NE)
                else:
                    if counter >= 0:
                        self.load(reg, counter)
                    c.imm8(reg, 0, 1)
                    if counter >= 0:
                        self.save(counter, reg)
                    self.compare(reg, limit)
                    c.jump(head, BELOW)

            fields = (strided_reads(body, name, {view for view, (_, length) in scope.items() if length is not None})
                      if affine is None and not (countdown or reassigns_index) else None)
            if fields is None:
                iterations(head, proceed)
            else:
                view, field_shift = fields
                pointer, length = scope[view]
                proof = pointer, length, local, field_shift
                if ((view, field_shift) in self.loop_bounds.get(id(block[position]), ())
                        or view in loop_length_views(end, field_shift)):
                    iterations(head, proceed, proof)
                else:
                    # A failed precheck selects the original loop and its point-of-use traps.
                    slow, slow_proceed = object(), object()
                    self.load(RCX, length)
                    c.regs(b"\xc1", RCX, 5)
                    c.emit(bytes((field_shift,)))
                    self.compare(RCX, limit)
                    c.jump(slow, BELOW)
                    iterations(head, proceed, proof)
                    c.jump(stop)
                    self.loops[-1] = stop, slow_proceed, len(self.owners)
                    iterations(slow, slow_proceed)
        elif kind == "repeat":
            test, body = args
            c.mark(head)
            self.block(body, scope, repeated=True)
            c.mark(proceed)
            self.branch(test, scope, head, True)
        else:
            test, body = args
            if proof := checked_countdown(block[position - 1] if position else None, test, body):
                view, count = proof
                bound = (*scope[view], scope[count][0])
                self.branch(test, scope, stop, False)
                c.mark(head)
                self.block(body[:1], scope, repeated=True)
                self.block(body[1:], scope, repeated=True, proven=(bound,))
                c.mark(proceed)
                self.branch(test, scope, head, True)
            else:
                c.mark(head)
                c.mark(proceed)
                if test.kind != "num" or not test.args[0]:
                    self.branch(test, scope, stop, False)
                self.block(body, scope, repeated=True, condition=test)
                c.jump(head)
        c.mark(stop)
        self.loops.pop()
        self.slots = base

    def scan_bytes(self, index, view, total, limit, sentinel, skip_zero, scope):
        """Advance in batches only when all 64 scalar iterations can finish."""
        c = self.code
        vector, scalar, finish, done = (object() for _ in range(4))
        pointer, size = scope[view]
        index, total, limit = (scope[name][0] for name in (index, total, limit))
        self.load(RDX, size)
        self.load(RAX, index)
        c.compare(RAX, RDX)
        c.jump(done, ABOVE_EQ)
        self.load(RCX, pointer)
        c.regs(b"\x01", RCX, RAX)
        c.regs(b"\x29", RDX, RAX)
        self.load(R8, total)
        self.load(R9, limit)
        c.compare(R8, R9)
        c.jump(scalar, ABOVE_EQ)
        c.emit(b"\x66\x0f\xef\xc9")  # zero xmm1
        if sentinel is not None:
            c.immediate(RAX, sentinel * 0x0101010101010101)
            c.emit(b"\x66\x48\x0f\x6e\xd0", b"\x66\x0f\x6c\xd2")  # broadcast sentinel into xmm2
        c.mark(vector)
        c.compare_immediate(RDX, 64)
        c.jump(scalar, BELOW)
        c.emit(b"\x66\x0f\xef\xe4")  # zero xmm4 (batch sum)
        if sentinel is not None:
            c.emit(b"\x66\x0f\xef\xed")  # zero xmm5 (batch sentinel mask)
        for offset in range(0, 64, 16):
            c.mem(b"\xf3\x0f\x6f", 0, RCX, offset, wide=False)  # movdqu xmm0, [rcx+offset]
            if sentinel is not None:
                c.emit(b"\x66\x0f\x6f\xd8", b"\x66\x0f\x74\xda", b"\x66\x0f\xeb\xeb")
            c.emit(b"\x66\x0f\xf6\xc1", b"\x66\x0f\xd4\xe0")  # psadbw xmm0,xmm1; paddq xmm4,xmm0
        if sentinel is not None:
            c.emit(b"\x66\x0f\xd7\xc5")  # pmovmskb eax,xmm5
            c.test()
            c.jump(scalar, NE)
        c.emit(b"\x66\x0f\x6f\xdc", b"\x66\x0f\x73\xdb\x08")  # bring high lane down
        c.emit(b"\x66\x0f\xd4\xe3", b"\x66\x48\x0f\x7e\xe0")  # add lanes into rax
        c.regs(b"\x01", RAX, R8)
        c.jump(scalar, BELOW)  # Unsigned wrap could hide a prior limit crossing.
        c.compare(RAX, R9)
        c.jump(scalar, ABOVE_EQ)
        c.mov(R8, RAX)
        c.imm8(RCX, 0, 64)
        c.imm8(RDX, 5, 64)
        c.jump(vector)

        c.mark(scalar)
        c.test(RDX)
        c.jump(finish, EQ)
        c.mem(b"\x0f\xb6", RAX, RCX, 0, wide=False)
        c.imm8(RCX, 0, 1)
        c.imm8(RDX, 5, 1)
        if sentinel is not None:
            c.compare_immediate(RAX, sentinel)
            c.jump(finish, EQ)
        if skip_zero:
            c.test()
            c.jump(scalar, EQ)
        c.regs(b"\x01", R8, RAX)
        c.compare(R8, R9)
        c.jump(scalar, BELOW)
        c.mark(finish)
        self.load(RAX, size)
        c.regs(b"\x29", RAX, RDX)
        self.save(index)
        self.save(total, R8)
        c.mark(done)

    def byte_predicate(self, view, value, equal, result, *, reverse=False, key=None):
        """Return on a decisive byte, checking only complete vectors within the view."""
        c = self.code
        vector, group, tail, step, found, done, vector_hit, index_result = (object() for _ in range(8))
        position = result is None
        self.load(RCX, view[0])
        self.load(RDX, view[1])
        if reverse:
            c.regs(b"\x01", RCX, RDX)
        if key is not None:
            c.test(RDX)
            c.jump(done, EQ)
            self.load(R9, key)
            c.compare_immediate(R9, 255)
            if equal:
                c.jump(done, ABOVE)
            else:
                within_byte = object()
                c.jump(within_byte, BELOW_EQ)
                if reverse:
                    c.imm8(RCX, 5, 1)
                c.jump(found)
                c.mark(within_byte)
        c.compare_immediate(RDX, 16)
        c.jump(tail, BELOW)
        if key is not None or value:
            c.immediate(RAX, 0x0101010101010101 if key is not None else value * 0x0101010101010101)
            if key is not None:
                c.regs(b"\x0f\xaf", R9, RAX)  # repeat the byte across the word
            c.emit(b"\x66\x48\x0f\x6e\xc8", b"\x66\x0f\x6c\xc9")  # broadcast into xmm1
        else:
            c.emit(b"\x66\x0f\xef\xc9")
        merge = b"\x66\x0f\xeb" if equal else b"\x66\x0f\xdb"

        def load_compare(offset, dest):
            if reverse:
                offset = -offset - 16
            c.mem(b"\xf3\x0f\x6f", dest, RCX, offset, wide=False)
            c.regs(b"\x66\x0f\x74", 1, dest, wide=False)  # pcmpeqb

        def check_mask(target):
            c.emit(b"\x66\x0f\xd7\xc0")  # pmovmskb eax, xmm0
            if equal:
                c.test()
            else:
                c.compare_immediate(RAX, 65535)
            c.jump(target, NE)

        c.compare_immediate(RDX, 64)
        c.jump(group, BELOW)
        c.mark(vector)
        load_compare(0, 0)
        for offset in (16, 32, 48):
            load_compare(offset, 2)
            c.regs(merge, 2, 0, wide=False)
        check_mask(group if position else found)
        c.imm8(RCX, 0, -64 if reverse else 64)
        c.imm8(RDX, 5, 64)
        c.compare_immediate(RDX, 64)
        c.jump(vector, ABOVE_EQ)
        c.mark(group)
        c.compare_immediate(RDX, 16)
        c.jump(tail, BELOW)
        load_compare(0, 0)
        check_mask(vector_hit if position else found)
        c.imm8(RCX, 0, -16 if reverse else 16)
        c.imm8(RDX, 5, 16)
        c.jump(group)
        c.mark(tail)
        c.test(RDX)
        c.jump(done, EQ)
        c.mark(step)
        if reverse:
            c.imm8(RCX, 5, 1)
        c.mem(b"\x0f\xb6", RAX, RCX, 0, wide=False)
        if key is None:
            c.compare_immediate(RAX, value)
        else:
            c.compare(RAX, R9)
        c.jump(found, EQ if equal else NE)
        if not reverse:
            c.imm8(RCX, 0, 1)
        c.imm8(RDX, 5, 1)
        c.jump(step, NE)
        c.jump(done)
        if position:
            c.mark(vector_hit)
            if not equal:
                c.emit(b"\x35\xff\xff\x00\x00")  # invert the low sixteen bits
            c.regs(b"\x0f\xbd" if reverse else b"\x0f\xbc", RAX, RAX, wide=False)
            c.regs(b"\x01", RAX, RCX)
            if reverse:
                c.imm8(RAX, 5, 16)
            c.jump(index_result)
            c.mark(found)
            c.mov(RAX, RCX)
            c.mark(index_result)
            self.read_operand(VALUE_OPERAND["-"], RAX, view[0])
            c.mov(RDX, RAX)
            c.immediate(RAX, 1)
            self.return_value(True)
        else:
            c.mark(found)
            c.immediate(RAX, result)
            self.return_value(False)
        c.mark(done)

    def compile_utf8_unchecked_suffix(self):
        """Return unchecked suffix length, or MAX for malformed UTF-8."""
        c = self.code
        block, ascii_advance, nonascii, mixed = (object() for _ in range(4))
        ascii_entry, ascii_bulk, ascii_load, ascii_check = (object() for _ in range(4))
        dense, triples, dense_miss, tail, rewind, finish = (object() for _ in range(6))
        invalid = object()

        def vector_constant(opcode, register, byte):
            literal = (bytes((byte,)) * 16).hex()
            c.literals[literal] = None
            target = register if opcode == 0x6f else 5
            c.rel(b"\xf3\x0f\x6f" + bytes((5 | target << 3,)), literal)
            if opcode != 0x6f:
                c.regs(b"\x66\x0f" + bytes((opcode,)), target, register, wide=False)

        def copy_vector(dest, source):
            c.regs(b"\x66\x0f\x6f", source, dest, wide=False)

        def mask_from_vector(dest, source):
            c.emit(b"\x66")
            c.regs(b"\x0f\xd7", source, dest, wide=False)

        def lead_mask(threshold):
            # A signed comparison also matches ASCII. Keep only the high-bit lanes.
            copy_vector(1, 0)
            vector_constant(0x64, 1, threshold)
            mask_from_vector(RAX, 1)
            c.regs(BINARY["&"], RAX, R9, wide=False)

        c.mark(self.qualify(self.fn.args[0]))
        self.guard_view(~RCX, ~RDX)
        c.regs(b"\x31", R8, R8, wide=False)  # expected continuations from the prior block
        c.compare_immediate(RDX, 17)
        c.jump(tail, BELOW)
        c.mark(block)
        c.mem(b"\xf3\x0f\x6f", 0, RCX, 0, wide=False)
        mask_from_vector(R9, 0)
        c.test(R9)
        c.jump(nonascii, NE)
        c.test(R8)
        c.jump(invalid, NE)
        c.mark(ascii_entry)
        # Confirm an ASCII run before trying a wide batch on mixed input.
        c.compare_immediate(RDX, 80)
        c.jump(ascii_advance, BELOW)
        c.imm8(RCX, 0, 16)
        c.imm8(RDX, 5, 16)
        c.mem(b"\xf3\x0f\x6f", 0, RCX, 0, wide=False)
        mask_from_vector(R9, 0)
        c.test(R9)
        c.jump(nonascii, NE)
        c.mark(ascii_bulk)
        # OR four vectors before testing their high bits. Preserve the first
        # vector so a mixed batch can resume at its original scalar boundary.
        for vector in range(4):
            c.mem(b"\xf3\x0f\x6f", vector, RCX, vector * 16, wide=False)
        for source, dest in ((0, 1), (3, 2), (2, 1)):
            c.regs(b"\x66\x0f\xeb", source, dest, wide=False)
        mask_from_vector(R9, 1)
        c.test(R9)
        c.jump(ascii_check, NE)
        c.imm8(RCX, 0, 64)
        c.imm8(RDX, 5, 64)
        c.compare_immediate(RDX, 64)
        c.jump(ascii_bulk, ABOVE_EQ)
        c.jump(ascii_load)
        c.mark(ascii_advance)
        c.imm8(RCX, 0, 16)
        c.imm8(RDX, 5, 16)
        c.mark(ascii_load)
        c.compare_immediate(RDX, 17)
        c.jump(tail, BELOW)
        c.mem(b"\xf3\x0f\x6f", 0, RCX, 0, wide=False)
        c.mark(ascii_check)
        mask_from_vector(R9, 0)
        c.test(R9)
        c.jump(ascii_advance, EQ)

        c.mark(nonascii)
        c.compare_immediate(R9, 65535)
        c.jump(mixed, NE)
        c.test(R8)
        c.jump(mixed, NE)
        c.mem(b"\x0f\xb6", RAX, RCX, 0, wide=False)
        c.mask(RAX, 0xf0)
        c.compare_immediate(RAX, 0xe0)
        c.jump(dense, EQ)
        c.mark(mixed)
        vector_constant(0x6f, 1, 0xc0)
        c.regs(b"\x66\x0f\x64", 0, 1, wide=False)  # c0 > input selects 80..bf
        mask_from_vector(R10, 1)
        # Leads require a continuation one lane ahead, plus two and three
        # lanes ahead for longer sequences. High bits carry into the next block.
        c.mov(R11, R9, wide=False)
        c.regs(BINARY["^"], R11, R10, wide=False)
        c.regs(b"\xd1", R11, 4, wide=False)
        c.regs(BINARY["|"], R11, R8, wide=False)
        for shift, threshold in ((2, 0xdf), (3, 0xef)):
            lead_mask(threshold)
            c.regs(b"\xc1", RAX, 4, wide=False)
            c.emit(bytes((shift,)))
            c.regs(BINARY["|"], R11, RAX, wide=False)
        c.mov(R8, R11, wide=False)
        c.regs(b"\xc1", R8, 5, wide=False)
        c.emit(b"\x10")
        c.regs(BINARY["^"], R11, R10, wide=False)
        c.mask(R11, 0xffff)
        c.jump(invalid, NE)

        lead_mask(0xf4)
        c.jump(invalid, NE)
        copy_vector(3, 0)
        vector_constant(0xdb, 3, 0xfe)
        vector_constant(0x74, 3, 0xc0)  # c0 and c1 would encode overlong sequences
        # The extra byte makes lane 15's first continuation readable.
        c.mem(b"\xf3\x0f\x6f", 2, RCX, 1, wide=False)
        for lead, limit, below in ((0xe0, 0xa0, True), (0xed, 0x9f, False),
                                  (0xf0, 0x90, True), (0xf4, 0x8f, False)):
            copy_vector(1, 0)
            vector_constant(0x74, 1, lead)
            if below:
                vector_constant(0x6f, 4, limit)
                c.regs(b"\x66\x0f\x64", 2, 4, wide=False)
            else:
                copy_vector(4, 2)
                vector_constant(0x64, 4, limit)
            c.regs(b"\x66\x0f\xdb", 4, 1, wide=False)
            c.regs(b"\x66\x0f\xeb", 1, 3, wide=False)
        mask_from_vector(RAX, 3)
        c.test()
        c.jump(invalid, NE)
        c.imm8(RCX, 0, 16)
        c.imm8(RDX, 5, 16)
        c.compare_immediate(RDX, 17)
        c.jump(block, ABOVE_EQ)
        c.jump(tail)

        c.mark(dense)
        c.mov(R11, RCX)
        self.load_utf8_triple_masks()
        c.mark(triples)
        self.check_utf8_triples(dense_miss)
        c.imm8(R11, 0, 15)
        c.imm8(RDX, 5, 15)
        c.compare_immediate(RDX, 17)
        c.jump(triples, ABOVE_EQ)
        c.mov(RCX, R11)
        c.regs(b"\x31", R8, R8, wide=False)
        c.jump(tail)
        c.mark(dense_miss)
        c.mov(RCX, R11)
        c.regs(b"\x31", R8, R8, wide=False)
        c.mem(b"\xf3\x0f\x6f", 0, RCX, 0, wide=False)
        mask_from_vector(R9, 0)
        c.test(R9)
        c.jump(ascii_entry, EQ)
        c.jump(mixed)

        c.mark(tail)
        c.test(R8)
        c.jump(finish, EQ)
        c.mark(rewind)
        # Restore the lead of a partial scalar before handing the suffix back.
        c.imm8(RCX, 5, 1)
        c.imm8(RDX, 0, 1)
        c.mem(b"\xf6", 0, RCX, 0, wide=False)
        c.emit(b"\x40")
        c.jump(rewind, EQ)
        c.mark(finish)
        c.mov(RAX, RDX)
        c.emit(b"\xc3")
        c.mark(invalid)
        c.immediate(RAX, MAX)
        c.emit(b"\xc3")
        c.mark(self.trap)
        c.emit(b"\x0f\x0b")

    def load_utf8_triple_masks(self):
        c = self.code
        constants = (bytes.fromhex("f0c0c0" * 5 + "00"), bytes.fromhex("e08080" * 5 + "00"),
                     bytes((0xe0,)) * 16, bytes((0xed,)) * 16)
        for xmm, vector in enumerate(constants, 2):
            c.literals[vector.hex()] = None
            c.rel(b"\xf3\x0f\x6f" + bytes((5 | xmm << 3,)), vector.hex())

    def check_utf8_triples(self, mismatch):
        c = self.code
        # Check five complete triples. The sixteenth byte is readable and ignored.
        c.emit(b"\xf3")
        c.mem(b"\x0f\x6f", 0, R11, 0, wide=False)
        c.regs(b"\x66\x0f\x6f", 0, 1, wide=False)
        c.regs(b"\x66\x0f\xdb", 2, 1, wide=False)
        c.regs(b"\x66\x0f\x74", 3, 1, wide=False)
        c.regs(b"\x66\x0f\xd7", 1, RAX, wide=False)
        c.compare_immediate(RAX, 65535)
        c.jump(mismatch, NE)
        for xmm, result in ((4, RAX), (5, RCX)):
            c.regs(b"\x66\x0f\x6f", 0, 1, wide=False)
            c.regs(b"\x66\x0f\x74", xmm, 1, wide=False)
            c.regs(b"\x66\x0f\xd7", 1, result, wide=False)
        c.emit(b"\x66\x0f\x71\xf0\x02")  # psllw xmm0, 2
        c.emit(b"\x66")
        c.regs(b"\x0f\xd7", 0, R8, wide=False)
        c.regs(b"\xd1", R8, 5, wide=False)  # put the continuation bit on the lead lane
        c.regs(BINARY["&"], RCX, R8, wide=False)
        c.regs(b"\xf7", R8, 2, wide=False)
        c.regs(BINARY["&"], RAX, R8, wide=False)
        c.regs(BINARY["|"], RAX, RCX, wide=False)
        c.mask(RAX, 0x1249)
        c.jump(mismatch, NE)

    def compile_utf8_tail(self, table):
        c = self.code
        loop, advance, consume, two_tails, success, invalid = (object() for _ in range(6))
        multibyte, ascii_next, ascii_run, partial = (object() for _ in range(4))
        batch, triples, batch_miss, table_path = (object() for _ in range(4))
        use_triples = utf8_triples_table(table)

        def take_byte():
            c.mem(b"\x0f\xb6", RAX, R11, 0, wide=False)
            c.imm8(R11, 0, 1)
            c.imm8(RDX, 5, 1)
            c.imm8(R9, 0, 1)
            c.compare_immediate(RAX, 128)

        c.mark(self.qualify(self.fn.args[0]))
        self.guard_view(~RCX, ~RDX)
        c.compare(R8, RDX)
        c.jump(success, ABOVE_EQ)
        c.indexed_mem(b"\x8d", R11, RCX, R8)
        c.regs(BINARY["-"], RDX, R8)
        c.literals[table] = None
        c.rel(b"\x4c\x8d\x15", table)  # lea r10, [rip + descriptor table]

        c.mark(loop)
        take_byte()
        c.jump(ascii_next, BELOW)
        c.mark(multibyte)
        c.compare_immediate(RAX, 194)
        c.jump(invalid, BELOW)
        if use_triples:
            c.compare_immediate(RAX, 0xe0)
            c.jump(batch, ABOVE_EQ)
        c.mark(table_path)
        c.mask(RAX, 63)
        c.byte_at(RAX, R10, RAX)
        c.mov(R8, RAX, wide=False)
        c.mask(R8, 3)
        c.jump(invalid, EQ)
        c.compare(RDX, R8)
        c.jump(invalid, BELOW)

        # The first continuation selects one of the four allowed high nibbles.
        c.mem(b"\x0f\xb6", RCX, R11, 0, wide=False)
        for register in (RCX, RAX):
            c.regs(b"\xc1", register, 5, wide=False)
            c.emit(b"\x04")
        c.imm8(RCX, 5, 8)
        c.compare_immediate(RCX, 3)
        c.jump(invalid, ABOVE)
        c.regs(b"\x0f\xa3", RAX, RCX, wide=False)  # bt eax, ecx
        c.jump(invalid, ABOVE_EQ)  # No carry means the nibble is forbidden.

        c.compare_immediate(R8, 2)
        c.jump(consume, BELOW)
        c.jump(two_tails, ABOVE)
        c.mem(b"\x0f\xb6", RCX, R11, 1, wide=False)
        c.mask(RCX, 0xc0)
        c.compare_immediate(RCX, 0x80)
        c.jump(invalid, NE)
        c.jump(consume)
        c.mark(two_tails)
        c.mem(b"\x0f\xb7", RCX, R11, 1, wide=False)
        c.mask(RCX, 0xc0c0)
        c.compare_immediate(RCX, 0x8080)
        c.jump(invalid, NE)
        c.mark(consume)
        c.regs(BINARY["+"], R11, R8)
        c.regs(BINARY["-"], RDX, R8)
        c.mark(advance)
        c.test(RDX)
        c.jump(loop, NE)
        c.mark(success)
        c.mov(RDX, R9)
        c.immediate(RAX, 1)
        c.emit(b"\xc3")
        c.mark(ascii_next)
        c.test(RDX)
        c.jump(success, EQ)
        take_byte()
        c.jump(multibyte, ABOVE_EQ)
        c.mark(ascii_run)
        c.compare_immediate(RDX, 16)
        c.jump(advance, BELOW)
        c.emit(b"\xf3")
        c.mem(b"\x0f\x6f", 0, R11, 0, wide=False)
        c.emit(b"\x66\x0f\xd7\xc0")  # pmovmskb eax, xmm0
        c.test()
        c.jump(partial, NE)
        c.imm8(R11, 0, 16)
        c.imm8(RDX, 5, 16)
        c.imm8(R9, 0, 16)
        c.jump(ascii_run)
        c.mark(partial)
        c.regs(b"\x0f\xbc", RAX, RAX, wide=False)  # bsf eax, eax
        c.regs(BINARY["+"], R11, RAX)
        c.regs(BINARY["-"], RDX, RAX)
        c.regs(BINARY["+"], R9, RAX)
        c.jump(advance)
        if use_triples:
            c.mark(batch)
            c.compare_immediate(RAX, 0xef)
            c.jump(table_path, ABOVE)
            c.compare_immediate(RDX, 15)
            c.jump(table_path, BELOW)
            c.mem(b"\x0f\xb6", RCX, R11, 2, wide=False)
            c.mask(RCX, 0xf0)
            c.compare_immediate(RCX, 0xe0)
            c.jump(table_path, NE)

            # Return to the start of the current scalar for five complete triples.
            c.imm8(R11, 5, 1)
            c.imm8(RDX, 0, 1)
            c.imm8(R9, 5, 1)
            self.load_utf8_triple_masks()

            c.mark(triples)
            self.check_utf8_triples(batch_miss)
            c.imm8(R11, 0, 15)
            c.imm8(RDX, 5, 15)
            c.imm8(R9, 0, 5)
            c.compare_immediate(RDX, 16)
            c.jump(triples, ABOVE_EQ)
            c.jump(advance)

            c.mark(batch_miss)
            take_byte()
            c.jump(ascii_next, BELOW)
            c.compare_immediate(RAX, 194)
            c.jump(invalid, BELOW)
            c.jump(table_path)
        c.mark(invalid)
        for register in (RAX, RDX):
            c.regs(b"\x31", register, register, wide=False)
        c.emit(b"\xc3")
        c.mark(self.trap)
        c.emit(b"\x0f\x0b")

    def compile_ascii_run(self, *, reject_nul=False):
        c = self.code
        blocks, tail, byte, vector_hit, done = (object() for _ in range(5))
        c.mark(self.qualify(self.fn.args[0]))
        self.guard_view(~RCX, ~RDX)
        c.regs(b"\x31", R8, R8, wide=False)
        if reject_nul:
            c.regs(b"\x66\x0f\xef", 1, 1, wide=False)  # pxor xmm1, xmm1
        c.compare_immediate(RDX, 16)
        c.jump(tail, BELOW)
        c.mark(blocks)
        c.mem(b"\xf3\x0f\x6f", 0, RCX, 0, wide=False)
        if reject_nul:
            c.regs(b"\x66\x0f\x64", 1, 0, wide=False)  # pcmpgtb xmm0, xmm1
        c.emit(b"\x66\x0f\xd7\xc0")  # pmovmskb eax, xmm0
        if reject_nul:
            c.emit(b"\x35\xff\xff\x00\x00")  # invert the 16 lane results
        c.test()
        c.jump(vector_hit, NE)
        c.imm8(RCX, 0, 16)
        c.imm8(R8, 0, 16)
        c.imm8(RDX, 5, 16)
        c.compare_immediate(RDX, 16)
        c.jump(blocks, ABOVE_EQ)
        c.mark(tail)
        c.test(RDX)
        c.jump(done, EQ)
        c.mark(byte)
        if reject_nul:
            c.mem(b"\x0f\xb6", RAX, RCX, 0, wide=False)
            c.imm8(RAX, 5, 1)
            c.compare_immediate(RAX, 126)
            c.jump(done, ABOVE)
        else:
            c.mem(b"\xf6", 0, RCX, 0, wide=False)  # test byte ptr [rcx], 0x80
            c.emit(b"\x80")
            c.jump(done, NE)
        c.imm8(RCX, 0, 1)
        c.imm8(R8, 0, 1)
        c.imm8(RDX, 5, 1)
        c.jump(byte, NE)
        c.mark(done)
        c.mov(RAX, R8)
        c.emit(b"\xc3")
        c.mark(vector_hit)
        c.regs(b"\x0f\xbc", RAX, RAX, wide=False)  # bsf eax, eax
        c.regs(b"\x01", RAX, R8)
        c.emit(b"\xc3")
        c.mark(self.trap)
        c.emit(b"\x0f\x0b")

    def compile_ascii_prefix(self, swap):
        c = self.code
        vector, tail, byte, advance, equal, different = (object() for _ in range(6))
        c.mark(self.qualify(self.fn.args[0]))
        self.guard_view(~RCX, ~RDX)
        self.guard_view(~R8, ~R9)
        view, size, prefix, length = (R8, R9, RCX, RDX) if swap else (RCX, RDX, R8, R9)
        c.compare(size, length)
        c.jump(different, BELOW)
        c.compare_immediate(length, 16)
        c.jump(tail, BELOW)

        for xmm, value in ((2, 32), (3, -97 & 255), (4, 25)):
            c.immediate(RAX, value * 0x0101010101010101)
            c.emit(b"\x66\x48\x0f\x6e", bytes((0xc0 | xmm << 3,)))  # movq xmm, rax
            c.regs(b"\x66\x0f\x6c", xmm, xmm, wide=False)  # duplicate the lower qword
        c.regs(b"\x66\x0f\xef", 5, 5, wide=False)
        c.mark(vector)
        c.emit(b"\xf3")
        c.mem(b"\x0f\x6f", 0, view, 0, wide=False)
        c.emit(b"\xf3")
        c.mem(b"\x0f\x6f", 1, prefix, 0, wide=False)
        c.regs(b"\x66\x0f\xef", 1, 0, wide=False)  # diff = view XOR prefix
        c.regs(b"\x66\x0f\xeb", 2, 1, wide=False)  # fold prefix to lower case
        c.regs(b"\x66\x0f\xfc", 3, 1, wide=False)  # subtract 'a' with byte wrapping
        c.regs(b"\x66\x0f\xd8", 4, 1, wide=False)  # saturating subtract 'z' - 'a'
        c.regs(b"\x66\x0f\x74", 5, 1, wide=False)  # eligible letters have a zero
        c.regs(b"\x66\x0f\xdb", 2, 1, wide=False)  # ignore case bit only for those letters
        c.regs(b"\x66\x0f\xdf", 0, 1, wide=False)  # diff AND NOT case mask
        c.regs(b"\x66\x0f\x74", 5, 1, wide=False)
        c.emit(b"\x66\x0f\xd7\xc1", b"\x66\x83\xf8\xff")  # all 16 bytes must match
        c.jump(different, NE)
        c.imm8(view, 0, 16)
        c.imm8(prefix, 0, 16)
        c.imm8(length, 5, 16)
        c.compare_immediate(length, 16)
        c.jump(vector, ABOVE_EQ)

        c.mark(tail)
        c.test(length)
        c.jump(equal, EQ)
        c.mark(byte)
        c.mem(b"\x0f\xb6", RAX, view, 0, wide=False)
        c.mem(b"\x32", RAX, prefix, 0, wide=False)  # xor al, byte ptr [prefix]
        c.jump(advance, EQ)
        c.emit(b"\x3c\x20")
        c.jump(different, NE)
        c.mem(b"\x0f\xb6", RAX, prefix, 0, wide=False)
        c.imm8(RAX, 1, 32)
        c.imm8(RAX, 5, 97)
        c.compare_immediate(RAX, 25)
        c.jump(different, ABOVE)
        c.mark(advance)
        c.imm8(view, 0, 1)
        c.imm8(prefix, 0, 1)
        c.imm8(length, 5, 1)
        c.jump(byte, NE)
        c.mark(equal)
        c.immediate(RAX, 1)
        c.emit(b"\xc3")
        c.mark(different)
        c.emit(b"\x31\xc0\xc3")
        c.mark(self.trap)
        c.emit(b"\x0f\x0b")

    def compile_borrowed_prefix(self, swap, exact, suffix, *, affix=False):
        c = self.code
        bulk, vector, remainder, tail, octets, equal, different = (object() for _ in range(7))

        c.mark(self.qualify(self.fn.args[0]))
        self.guard_view(~RCX, ~RDX)
        self.guard_view(~R8, ~R9)
        view, size, prefix, length = (R8, R9, RCX, RDX) if swap else (RCX, RDX, R8, R9)
        c.compare(size, length)
        c.jump(different, NE if exact else BELOW)
        if affix:
            if suffix:
                c.mov(R10, view)
            else:
                c.indexed_mem(b"\x8d", R10, view, length)
            c.mov(R11, size)
            c.regs(b"\x29", R11, length)
        if suffix:
            c.regs(b"\x29", size, length)
            c.regs(b"\x01", view, size)
        c.compare_immediate(length, 16)
        c.jump(tail, BELOW)
        # Keep both ends fixed and advance one offset from -length to zero.
        c.indexed_mem(b"\x8d", view, view, length)
        c.indexed_mem(b"\x8d", prefix, prefix, length)
        c.regs(b"\xf7", length, 3)

        def compare_block(dest, offset):
            for vector_reg, pointer in ((dest, view), (1, prefix)):
                c.emit(b"\xf3")
                c.indexed_mem(b"\x0f\x6f", vector_reg, pointer, length, offset, wide=False)
            c.regs(b"\x66\x0f\x74", 1, dest, wide=False)  # pcmpeqb

        def check_comparison():
            c.emit(b"\x66\x0f\xd7\xc0")  # pmovmskb eax, xmm0
            c.emit(b"\x66\x83\xf8\xff")  # cmp ax, -1
            c.jump(different, NE)

        c.compare_immediate(length, -32)
        c.jump(vector, SIGNED_GT)
        c.mark(bulk)
        # Test both 16-byte masks with one extraction and mismatch branch.
        compare_block(0, 0)
        compare_block(2, 16)
        c.regs(b"\x66\x0f\xdb", 2, 0, wide=False)  # pand xmm0, xmm2
        check_comparison()
        c.imm8(length, 0, 32)
        c.compare_immediate(length, -32)
        c.jump(bulk, SIGNED_LE)
        c.compare_immediate(length, -16)
        c.jump(remainder, SIGNED_GT)
        c.mark(vector)
        compare_block(0, 0)
        check_comparison()
        c.imm8(length, 0, 16)
        c.mark(remainder)
        c.test(length)
        c.jump(equal, EQ)
        # Cover a nonempty remainder with the final 16 in-bounds bytes.
        c.imm8(length, 4, -16)
        c.jump(vector)
        c.mark(tail)
        c.test(length)
        c.jump(equal, EQ)
        c.mark(octets)
        c.mem(b"\x0f\xb6", RAX, view, 0, wide=False)
        c.mem(b"\x3a", RAX, prefix, 0, wide=False)  # cmp al, [prefix]
        c.jump(different, NE)
        c.imm8(view, 0, 1)
        c.imm8(prefix, 0, 1)
        c.imm8(length, 5, 1)
        c.jump(octets, NE)
        c.mark(equal)
        if affix:
            c.mov(RAX, R10)
            c.mov(RDX, R11)
        else:
            c.immediate(RAX, 1)
        c.emit(b"\xc3")
        c.mark(different)
        c.regs(b"\x31", RAX, RAX, wide=False)
        if affix:
            c.immediate(RDX, MAX)
        c.emit(b"\xc3")
        c.mark(self.trap)
        c.emit(b"\x0f\x0b")

    def byte_sum(self, view, target, *, low_byte=False):
        self.load(RCX, view[0])
        self.load(RDX, view[1])
        self.sum_byte_prefix(target, low_byte=low_byte)

    def sum_word_prefix(self, view, target, end, scope, width, big_endian, limit):
        c = self.code
        scalar, tail, each, done = (object() for _ in range(4))
        self.expression(end, scope)
        c.mov(RDX, RAX)
        self.load(RCX, view[0])

        minimum = (64 if big_endian else 16) // width
        if limit >= minimum:
            avx2_minimum = WORD_SUM_AVX2_BYTES // width
            if limit >= avx2_minimum:
                baseline = object()
                order = None
                if big_endian:
                    order = bytes(i for start in range(0, 16, width)
                                  for i in range(start + width - 1, start - 1, -1)).hex()
                    c.literals[order] = None
                c.compare_immediate(RDX, avx2_minimum)
                c.jump(baseline, BELOW)
                self.sum_word_avx2(width, order, baseline, tail)
                c.mark(baseline)
            c.compare_immediate(RDX, minimum)
            c.jump(scalar, BELOW)
            self.sum_word_sse2(width, big_endian)
            c.jump(tail)

        c.mark(scalar)
        c.regs(b"\x31", R9, R9, wide=False)
        c.mark(tail)
        c.test(RDX)
        c.jump(done, EQ)
        c.mark(each)
        c.mem(b"\x0f\xb7" if width == 2 else b"\x8b", RAX, RCX, 0, wide=width == 8)
        if big_endian:
            c.swap_accumulator_bytes(width)
        c.regs(BINARY["+"], R9, RAX)
        c.imm8(RCX, 0, width)
        c.imm8(RDX, 5, 1)
        c.jump(each, NE)
        c.mark(done)
        self.load(RAX, target)
        c.regs(BINARY["+"], RAX, R9)
        self.save(target)

    def sum_word_sse2(self, width, big_endian):
        c = self.code
        lanes = 16 // width
        wide, small, vector, fold = (object() for _ in range(4))
        c.emit(b"\x66\x0f\xef\xd2")  # u64 accumulator xmm2
        if not big_endian:
            c.emit(b"\x66\x0f\xef\xdb")  # second u64 accumulator xmm3
        if width < 8:
            c.emit(b"\x66\x0f\xef\xe4")  # xmm4 supplies zero for widening

        def accumulate(offset, accumulator):
            c.mem(b"\xf3\x0f\x6f", 0, RCX, offset, wide=False)
            if big_endian:
                c.emit(b"\x66\x0f\x6f\xc8", b"\x66\x0f\x71\xf0\x08",
                       b"\x66\x0f\x71\xd1\x08", b"\x66\x0f\xeb\xc1")  # swap bytes within each u16
                if width > 2:
                    order = b"\xb1" if width == 4 else b"\x1b"
                    c.emit(b"\xf2\x0f\x70\xc0", order, b"\xf3\x0f\x70\xc0", order)
            if width == 2:
                c.emit(b"\x66\x0f\x6f\xc8", b"\x66\x0f\x61\xc4", b"\x66\x0f\x69\xcc",
                       b"\x66\x0f\xfe\xc1")  # widen word pairs, then add as u32
            if width < 8:
                c.emit(b"\x66\x0f\x6f\xc8", b"\x66\x0f\x62\xc4", b"\x66\x0f\x6a\xcc",
                       b"\x66\x0f\xd4\xc1")  # widen dwords before adding to u64 totals
            c.regs(b"\x66\x0f\xd4", 0, accumulator, wide=False)

        if not big_endian:
            c.compare_immediate(RDX, 4 * lanes)
            c.jump(small, BELOW)
            c.mark(wide)
            for i in range(4):
                accumulate(16 * i, 2 + i % 2)
            c.imm8(RCX, 0, 64)
            c.imm8(RDX, 5, 4 * lanes)
            c.compare_immediate(RDX, 4 * lanes)
            c.jump(wide, ABOVE_EQ)
            c.mark(small)
            c.compare_immediate(RDX, lanes)
            c.jump(fold, BELOW)
        c.mark(vector)
        accumulate(0, 2)
        c.imm8(RCX, 0, 16)
        c.imm8(RDX, 5, lanes)
        c.compare_immediate(RDX, lanes)
        c.jump(vector, ABOVE_EQ)
        if not big_endian:
            c.mark(fold)
            c.emit(b"\x66\x0f\xd4\xd3")
        c.emit(b"\x66\x0f\x70\xca\x4e",
               b"\x66\x0f\xd4\xd1", b"\x66\x49\x0f\x7e\xd1")  # sum both lanes into r9

    def sum_word_avx2(self, width, order, baseline, tail):
        c = self.code
        vector = object()
        if c.avx2_probe is None:
            c.avx2_probe = object()
        c.mov(R8, RCX)
        c.mov(R9, RDX)
        c.rel(b"\xe8", c.avx2_probe)
        c.mov(RCX, R8)
        c.mov(RDX, R9)
        c.compare_immediate(RAX, 6)
        c.jump(baseline, NE)

        if order is not None:
            c.rel(b"\xc4\xe2\x7d\x5a\x2d", order)  # vpbroadcasti128 ymm5, [rip + order]
        c.emit(b"\xc5\xed\xef\xd2", b"\xc5\xe5\xef\xdb")  # clear ymm2/ymm3
        if width < 8:
            c.emit(b"\xc5\xdd\xef\xe4")  # clear ymm4 for zero extension
        c.mark(vector)
        for offset, add in ((0, b"\xc5\xed\xd4\xd0"), (32, b"\xc5\xe5\xd4\xd8")):
            c.mem(b"\xc5\xfe\x6f", 0, RCX, offset, wide=False)  # vmovdqu ymm0, [rcx + offset]
            if order is not None:
                c.emit(b"\xc4\xe2\x7d\x00\xc5")  # vpshufb ymm0, ymm0, ymm5
            if width == 2:
                c.emit(b"\xc5\xfd\x61\xcc", b"\xc5\xfd\x69\xc4",
                       b"\xc5\xfd\xfe\xc1")  # unpack words and add pairs as dwords
            if width < 8:
                c.emit(b"\xc5\xfd\x62\xcc", b"\xc5\xfd\x6a\xc4",
                       b"\xc5\xfd\xd4\xc1")  # unpack dwords and add pairs as qwords
            c.emit(add)  # vpaddq ymm2/ymm3, ymm2/ymm3, ymm0
        c.imm8(RCX, 0, 64)
        c.imm8(RDX, 5, 64 // width)
        c.compare_immediate(RDX, 64 // width)
        c.jump(vector, ABOVE_EQ)
        c.emit(b"\xc5\xed\xd4\xd3", b"\xc4\xe3\x7d\x39\xd1\x01",
               b"\xc5\xe9\xd4\xd1")  # combine ymm accumulators and fold high half into xmm2
        c.emit(b"\xc5\xf9\x70\xca\x4e", b"\xc5\xe9\xd4\xd1",
               b"\xc4\xc1\xf9\x7e\xd1")  # sum the last two lanes into r9
        c.emit(b"\xc5\xf8\x77")  # vzeroupper before returning to baseline code
        c.jump(tail)

    def reduce_byte_xor(self, view, target, end, scope):
        c = self.code
        blocks, vectors, vector, fold, tail, scalar, done = (object() for _ in range(7))
        self.expression(end, scope)
        c.mov(RDX, RAX)
        self.load(RCX, view[0])
        c.regs(b"\x31", RAX, RAX, wide=False)
        c.compare_immediate(RDX, 16)
        c.jump(tail, BELOW)
        c.emit(b"\x66\x0f\xef\xc9")  # pxor xmm1, xmm1
        c.compare_immediate(RDX, 64)
        c.jump(vectors, BELOW)
        c.mark(blocks)
        for offset in range(0, 64, 16):
            c.mem(b"\xf3\x0f\x6f", 0, RCX, offset, wide=False)
            c.emit(b"\x66\x0f\xef\xc8")  # pxor xmm1, xmm0
        c.imm8(RCX, 0, 64)
        c.imm8(RDX, 5, 64)
        c.compare_immediate(RDX, 64)
        c.jump(blocks, ABOVE_EQ)
        c.mark(vectors)
        c.compare_immediate(RDX, 16)
        c.jump(fold, BELOW)
        c.mark(vector)
        c.mem(b"\xf3\x0f\x6f", 0, RCX, 0, wide=False)
        c.emit(b"\x66\x0f\xef\xc8")
        c.imm8(RCX, 0, 16)
        c.imm8(RDX, 5, 16)
        c.compare_immediate(RDX, 16)
        c.jump(vector, ABOVE_EQ)
        c.mark(fold)
        c.emit(b"\x66\x48\x0f\x7e\xc8", b"\x66\x0f\x73\xd9\x08", b"\x66\x49\x0f\x7e\xc8")
        c.regs(b"\x31", RAX, R8)
        for shift in (32, 16, 8):
            c.mov(R8, RAX)
            c.regs(b"\xc1", R8, 5)
            c.emit(bytes((shift,)))
            c.regs(b"\x31", RAX, R8)
        c.regs(b"\x0f\xb6", RAX, RAX, wide=False)
        c.mark(tail)
        c.test(RDX)
        c.jump(done, EQ)
        c.mark(scalar)
        c.mem(b"\x32", RAX, RCX, 0, wide=False)  # xor al, [rcx]
        c.imm8(RCX, 0, 1)
        c.imm8(RDX, 5, 1)
        c.jump(scalar, NE)
        c.mark(done)
        self.read_operand(b"\x33", RAX, target)
        self.save(target)

    def sum_byte_prefix(self, target, *, low_byte=False):
        c = self.code
        tail, done = object(), object()
        if low_byte:
            self.byte_sum_mod256()
        else:
            self.byte_sum_wide()
        c.test(RDX)
        c.jump(done, EQ)
        c.mark(tail)
        c.mem(b"\x0f\xb6", R8, RCX, 0, wide=False)
        c.regs(b"\x01", RAX, R8)
        c.imm8(RCX, 0, 1)
        c.imm8(RDX, 5, 1)
        c.jump(tail, NE)
        c.mark(done)
        self.load(RDX, target)
        c.regs(b"\x01", RAX, RDX)
        self.save(target)

    def reduce_byte_extremum(self, view, target, maximum, end, scope):
        """Combine an unsigned byte minimum or maximum with an unrestricted seed."""
        c = self.code
        vector_op = b"\x66\x0f\xde" if maximum else b"\x66\x0f\xda"
        move_if_better = bytes((0x0f, 0x40 + (BELOW if maximum else ABOVE)))
        limit = 255 if maximum else 0
        blocks, vectors, vector, reduce, tail, scalar, saturated, done = (object() for _ in range(8))
        self.expression(end, scope)
        c.mov(RDX, RAX)
        self.load(RCX, view[0])
        self.load(RAX, target)
        c.compare_immediate(RAX, limit)
        c.jump(done, ABOVE_EQ if maximum else EQ)
        c.compare_immediate(RDX, 16)
        c.jump(tail, BELOW)
        for reg in (1, 2):
            c.regs(b"\x66\x0f\xef" if maximum else b"\x66\x0f\x74", reg, reg, wide=False)
        c.regs(b"\x66\x0f\x74" if maximum else b"\x66\x0f\xef", 4, 4, wide=False)
        c.compare_immediate(RDX, 64)
        c.jump(vectors, BELOW)
        c.mark(blocks)
        for lane in range(4):
            c.mem(b"\xf3\x0f\x6f", 0, RCX, lane * 16, wide=False)
            c.regs(vector_op, 0, 1 + (lane & 1), wide=False)
        # Any terminal byte fixes the result, and bounds prove the skipped reads total.
        c.regs(b"\x66\x0f\x6f", 1, 3, wide=False)
        c.regs(vector_op, 2, 3, wide=False)
        c.regs(b"\x66\x0f\x74", 4, 3, wide=False)
        c.emit(b"\x66")
        c.regs(b"\x0f\xd7", 3, R8, wide=False)
        c.test(R8)
        c.jump(saturated, NE)
        c.imm8(RCX, 0, 64)
        c.imm8(RDX, 5, 64)
        c.compare_immediate(RDX, 64)
        c.jump(blocks, ABOVE_EQ)
        c.mark(vectors)
        c.compare_immediate(RDX, 16)
        c.jump(reduce, BELOW)
        c.mark(vector)
        c.mem(b"\xf3\x0f\x6f", 0, RCX, 0, wide=False)
        c.regs(vector_op, 0, 1, wide=False)
        c.imm8(RCX, 0, 16)
        c.imm8(RDX, 5, 16)
        c.compare_immediate(RDX, 16)
        c.jump(vector, ABOVE_EQ)
        c.mark(reduce)
        c.regs(vector_op, 2, 1, wide=False)
        for prefix, pattern in ((0x66, 0x4e), (0x66, 0xb1), (0xf2, 0xb1)):
            c.regs(bytes((prefix, 0x0f, 0x70)), 1, 0, wide=False)
            c.emit(bytes((pattern,)))
            c.regs(vector_op, 0, 1, wide=False)
        c.regs(b"\x66\x0f\x6f", 1, 0, wide=False)
        c.emit(b"\x66\x0f\x71\xd0\x08")  # psrlw xmm0, 8
        c.regs(vector_op, 0, 1, wide=False)
        c.emit(b"\x66")
        c.regs(b"\x0f\x7e", R8, 1, wide=False)
        c.regs(b"\x0f\xb6", R8, R8, wide=False)
        c.compare(RAX, R8)
        c.regs(move_if_better, R8, RAX)
        c.mark(tail)
        c.test(RDX)
        c.jump(done, EQ)
        c.mark(scalar)
        c.mem(b"\x0f\xb6", R8, RCX, 0, wide=False)
        c.compare(RAX, R8)
        c.regs(move_if_better, R8, RAX)
        c.imm8(RCX, 0, 1)
        c.imm8(RDX, 5, 1)
        c.jump(scalar, NE)
        c.jump(done)
        c.mark(saturated)
        c.immediate(RAX, limit)
        c.mark(done)
        self.save(target)

    def reduce_masked_records(self, view, target, end, scope, reduction):
        """Compare packed record bits and accumulate selected fields with SSE2."""
        c = self.code
        stride = 1 << reduction.shift
        mask, expected, keys = reduction.mask, reduction.expected, reduction.keys
        amount, offset, width = reduction.amount, reduction.offset, reduction.width
        exclude, ordered, difference = reduction.exclude, reduction.ordered, reduction.difference
        maximum = reduction.maximum
        lanes = 16 // stride
        bits = stride * 8
        packed_shift = {2: b"\x66\x0f\x71", 4: b"\x66\x0f\x72", 8: b"\x66\x0f\x73"}[stride]
        equal = b"\x66\x0f\x75" if stride == 2 else b"\x66\x0f\x76"
        loads = {1: b"\x0f\xb6", 2: b"\x0f\xb7", 4: b"\x8b", 8: b"\x8b"}
        tail, vector, each, advance, finish, done = (object() for _ in range(6))

        # Leaf functions may keep live values in the packed loop's scratch registers.
        mark = self.slots
        live = {location for pair in scope.values() for location in pair}
        spills = {~reg: self.slot() for reg in (R10, R11) if ~reg in live}
        for location, slot in spills.items():
            self.save(slot, ~location)
        if spills:
            scope = {name: (spills.get(pointer, pointer), spills.get(length, length))
                     for name, (pointer, length) in scope.items()}
            view = spills.get(view[0], view[0]), spills.get(view[1], view[1])
            target = spills.get(target, target)

        self.expression(end, scope)
        c.mov(RDX, RAX)
        self.load(RCX, view[0])
        c.immediate(R8, expected)
        for key, bit, key_limit in keys:
            self.load(R10, scope[key][0])
            c.compare_immediate(R10, key_limit)
            c.jump(done, ABOVE)
            if bit:
                c.regs(b"\xc1", R10, 4)
                c.emit(bytes((bit,)))
            c.regs(b"\x09", R8, R10)
        c.immediate(R9, mask)
        c.regs(b"\x31", RAX, RAX, wide=False)
        c.compare_immediate(RDX, lanes)
        c.jump(tail, BELOW)

        def broadcast(source, xmm):
            if stride < 8:
                c.mov(RAX, source)
                c.regs(b"\x0f\xaf", R10, RAX)
                source = RAX
            c.emit(b"\x66")
            c.regs(b"\x0f\x6e", source, xmm)  # movq xmm, r64
            c.regs(b"\x66\x0f\x6c", xmm, xmm, wide=False)

        def word_at(xmm, offset):
            if offset:
                c.regs(packed_shift, xmm, 2, wide=False)
                c.emit(bytes((offset * 8,)))

        if stride < 8:
            c.immediate(R10, MAX // ((1 << bits) - 1))
        broadcast(R9, 1)
        broadcast(R8, 3)
        # XMM1 and XMM3 hold the filter. XMM2 accumulates qword sums or unsigned word maxima.
        c.regs(b"\x66\x0f\xef", 2, 2, wide=False)
        c.mark(vector)
        c.mem(b"\xf3\x0f\x6f", 0, RCX, 0, wide=False)
        c.regs(b"\x66\x0f\x6f", 0, 4, wide=False)
        c.regs(b"\x66\x0f\xdb", 1, 4, wide=False)
        c.regs(equal, 3, 4, wide=False)
        if stride == 8:
            c.regs(b"\x66\x0f\x70", 4, 5, wide=False)
            c.emit(b"\xb1")  # swap the two dwords of each record
            c.regs(b"\x66\x0f\xdb", 5, 4, wide=False)
        if exclude is not None:
            excluded_offset, excluded_value = exclude
            c.regs(b"\x66\x0f\x6f", 0, 5, wide=False)
            word_at(5, excluded_offset)
            if excluded_value == 65535:
                c.regs(b"\x66\x0f\x75", 3, 3, wide=False)
            else:
                c.immediate(RAX, excluded_value * 0x0001000100010001)
                c.emit(b"\x66\x48\x0f\x6e\xd8", b"\x66\x0f\x6c\xdb")
            c.regs(b"\x66\x0f\x75", 3, 5, wide=False)
            c.regs(b"\x66\x0f\xdf", 4, 5, wide=False)
            c.regs(b"\x66\x0f\x6f", 5, 4, wide=False)
            broadcast(R8, 3)
        if ordered is not None:
            left_word, right_word = ordered
            c.regs(b"\x66\x0f\x6f", 0, 5, wide=False)
            word_at(0, left_word)
            word_at(5, right_word)
            c.regs(b"\x66\x0f\xd9", 5, 0, wide=False)  # unsigned saturated word difference
            if not difference:
                c.regs(b"\x66\x0f\xef", 5, 5, wide=False)
                c.regs(b"\x66\x0f\x75", 5, 0, wide=False)
                c.regs(b"\x66\x0f\xdf", 4, 0, wide=False)
                c.regs(b"\x66\x0f\x6f", 0, 4, wide=False)
        if amount is not None:
            c.regs(b"\x66\x0f\x6f", 4, 0, wide=False)
            if exclude is not None or ordered is not None:
                c.regs(packed_shift, 0, 6, wide=False)
                c.emit(bytes((bits - 1,)))
            c.regs(packed_shift, 0, 2, wide=False)
            c.emit(bytes((bits - 1,)))
        else:
            if difference:
                offset, width = 0, 2
            left = (stride - width - offset) * 8
            right = (stride - width) * 8
            if left:
                c.regs(packed_shift, 0, 6, wide=False)
                c.emit(bytes((left,)))
            if right:
                c.regs(packed_shift, 0, 2, wide=False)
                c.emit(bytes((right,)))
            c.regs(b"\x66\x0f\xdb", 4, 0, wide=False)
        if maximum:
            # max(previous, next) = previous + saturated_subtract(next, previous)
            c.regs(b"\x66\x0f\xd9", 2, 0, wide=False)
            c.regs(b"\x66\x0f\xfd", 0, 2, wide=False)
        elif stride < 8:
            c.regs(b"\x66\x0f\xef", 4, 4, wide=False)
            if amount is not None or width == 1:
                c.regs(b"\x66\x0f\xf6", 4, 0, wide=False)
            else:
                # Widen before the partial adds so unsigned words cannot overflow.
                for word in ((True, False) if stride == 2 else (False,)):
                    c.regs(b"\x66\x0f\x6f", 0, 5, wide=False)
                    c.regs(b"\x66\x0f\x61" if word else b"\x66\x0f\x62", 4, 0, wide=False)
                    c.regs(b"\x66\x0f\x69" if word else b"\x66\x0f\x6a", 4, 5, wide=False)
                    c.regs(b"\x66\x0f\xfe" if word else b"\x66\x0f\xd4", 5, 0, wide=False)
        if not maximum:
            c.regs(b"\x66\x0f\xd4", 0, 2, wide=False)
        c.imm8(RCX, 0, 16)
        c.imm8(RDX, 5, lanes)
        c.compare_immediate(RDX, lanes)
        c.jump(vector, ABOVE_EQ)
        if maximum:
            distance = 8
            while distance >= stride:
                c.regs(b"\x66\x0f\x6f", 2, 4, wide=False)
                c.regs(b"\x66\x0f\x73", 4, 3, wide=False)
                c.emit(bytes((distance,)))
                c.regs(b"\x66\x0f\xd9", 2, 4, wide=False)
                c.regs(b"\x66\x0f\xfd", 4, 2, wide=False)
                distance //= 2
            c.emit(b"\x66\x0f\xc5\xc2\x00")  # pextrw eax, xmm2, 0
        else:
            c.emit(b"\x66\x0f\x6f\xe2", b"\x66\x0f\x73\xdc\x08",
                   b"\x66\x0f\xd4\xd4", b"\x66\x48\x0f\x7e\xd0")

        def accumulate(reg):
            if maximum:
                c.compare(reg, RAX)
                c.regs(b"\x0f\x47", reg, RAX)  # cmova
            else:
                c.regs(b"\x01", RAX, reg)

        c.mark(tail)
        c.test(RDX)
        c.jump(finish, EQ)
        c.mark(each)
        c.mem(loads[stride], R10, RCX, 0, wide=stride == 8)
        c.regs(b"\x21", R10, R9)
        c.compare(R10, R8)
        c.jump(advance, NE)
        if exclude is not None:
            c.mem(b"\x0f\xb7", R10, RCX, excluded_offset, wide=False)
            c.compare_immediate(R10, excluded_value)
            c.jump(advance, EQ)
        if ordered is not None:
            c.mem(b"\x0f\xb7", R10, RCX, left_word, wide=False)
            c.mem(b"\x0f\xb7", R11, RCX, right_word, wide=False)
            c.compare(R10, R11)
            c.jump(advance, BELOW_EQ)
        if amount is not None:
            c.imm8(RAX, 0, 1)
        elif difference:
            c.regs(b"\x29", R10, R11)
            accumulate(R10)
        else:
            c.mem(loads[width], R10, RCX, offset, wide=width == 8)
            accumulate(R10)
        c.mark(advance)
        c.imm8(RCX, 0, stride)
        c.imm8(RDX, 5, 1)
        c.jump(each, NE)
        c.mark(finish)
        if amount not in {None, 1}:
            c.immediate(R9, amount)
            c.regs(b"\x0f\xaf", R9, RAX)
        self.load(RDX, target)
        accumulate(RDX)
        self.save(target)
        c.mark(done)
        for location, slot in spills.items():
            self.load(~location, slot)
        self.slots = mark

    def reduce_masked_bytes(self, view, target, predicate, key, count, end, scope, *, low=0):
        """Sum selected byte values or unit lanes over an in-bounds prefix."""
        c = self.code
        selects_all_above_255 = predicate in {"<", "<=", "!="}

        if end.kind == "len":
            self.load(RDX, view[1])
        else:
            self.expression(end, scope)
            c.mov(RDX, RAX)
        self.load(RCX, view[0])

        def accumulate_all():
            if count:
                self.load(RAX, target)
                c.regs(b"\x01", RAX, RDX)
                self.save(target)
            else:
                self.sum_byte_prefix(target)

        if key.kind == "num" and key.args[0] > 255:
            if selects_all_above_255:
                accumulate_all()
            return

        outside, done = object(), object()
        if key.kind == "num":
            c.immediate(R9, key.args[0])
        else:
            self.load(R9, scope[key.args[0]][0])
            c.compare_immediate(R9, 255)
            c.jump(outside, ABOVE)
        blocks, vectors, unit, reduce, tail, advance, finish = (object() for _ in range(7))
        c.regs(b"\x31", RAX, RAX, wide=False)
        c.compare_immediate(RDX, 16)
        c.jump(tail, BELOW)
        dual = not count and not low
        for reg in ((2, 3, 5) if dual else (2, 3)):
            c.regs(b"\x66\x0f\xef", reg, reg, wide=False)
        if low or count:
            c.immediate(RAX, (low or 1) * 0x0101010101010101)
            c.emit(b"\x66\x48\x0f\x6e\xe8")  # movq xmm5, rax
            c.regs(b"\x66\x0f\x6c", 5, 5, wide=False)
        high_bit = (not low and key.kind == "num" and (
            key.args[0] == 127 and predicate in {">", "<="}
            or key.args[0] == 128 and predicate in {">=", "<"}))
        if not high_bit:
            if key.kind == "num":
                c.immediate(RAX, key.args[0] * 0x0101010101010101)
            else:
                c.immediate(RAX, 0x0101010101010101)
                c.regs(b"\x0f\xaf", R9, RAX)
            c.emit(b"\x66\x48\x0f\x6e\xc8")  # movq xmm1, rax
            c.regs(b"\x66\x0f\x6c", 1, 1, wide=False)

        def lanes(offset, total):
            c.mem(b"\xf3\x0f\x6f", 0, RCX, offset, wide=False)
            c.regs(b"\x66\x0f\x6f", 3 if high_bit else 0, 4, wide=False)
            inverted = predicate in {"<", ">", "!="}
            if low:
                c.regs(b"\x66\x0f\xf8", 5, 4, wide=False)  # psubb to get the byte offset
                c.regs(b"\x66\x0f\xd8", 1, 4, wide=False)  # psubusb to test offset <= span
                c.regs(b"\x66\x0f\x74", 3, 4, wide=False)
            elif high_bit:
                c.regs(b"\x66\x0f\x64", 0, 4, wide=False)
                inverted = predicate in {"<", "<="}
            elif predicate in {"==", "!="}:
                c.regs(b"\x66\x0f\x74", 1, 4, wide=False)
            else:
                clamp = b"\x66\x0f\xda" if predicate in {"<=", ">"} else b"\x66\x0f\xde"
                c.regs(clamp, 1, 4, wide=False)
                c.regs(b"\x66\x0f\x74", 0, 4, wide=False)
            if low and count:
                if inverted:
                    c.regs(b"\x66\x0f\x74", 3, 4, wide=False)
                c.regs(b"\x66\x0f\x6f", 3, 0, wide=False)
                c.regs(b"\x66\x0f\xf8", 4, 0, wide=False)  # negate 0xff masks to unit lanes
                selected = 0
            else:
                c.regs(b"\x66\x0f\xdf" if inverted else b"\x66\x0f\xdb", 5 if count else 0, 4, wide=False)
                selected = 4
            c.regs(b"\x66\x0f\xf6", 3, selected, wide=False)
            c.regs(b"\x66\x0f\xd4", selected, total, wide=False)

        c.compare_immediate(RDX, 64)
        c.jump(vectors, BELOW)
        c.mark(blocks)
        for lane in range(4):
            lanes(lane * 16, 5 if dual and lane & 1 else 2)
        c.imm8(RCX, 0, 64)
        c.imm8(RDX, 5, 64)
        c.compare_immediate(RDX, 64)
        c.jump(blocks, ABOVE_EQ)
        c.mark(vectors)
        c.compare_immediate(RDX, 16)
        c.jump(reduce, BELOW)
        c.mark(unit)
        lanes(0, 2)
        c.imm8(RCX, 0, 16)
        c.imm8(RDX, 5, 16)
        c.compare_immediate(RDX, 16)
        c.jump(unit, ABOVE_EQ)
        c.mark(reduce)
        if dual:
            c.regs(b"\x66\x0f\xd4", 5, 2, wide=False)
        c.emit(b"\x66\x0f\x6f\xda", b"\x66\x0f\x73\xdb\x08",
               b"\x66\x0f\xd4\xd3", b"\x66\x48\x0f\x7e\xd0")
        c.mark(tail)
        c.test(RDX)
        c.jump(finish, EQ)
        each = object()
        c.mark(each)
        c.mem(b"\x0f\xb6", R8, RCX, 0, wide=False)
        if low:
            c.mov(R9, R8)
            if low < 128:
                c.imm8(R9, 5, low)
            else:
                c.regs(b"\x81", R9, 5)
                c.emit(pack("<I", low))
            c.compare_immediate(R9, key.args[0])
        else:
            c.compare(R8, R9)
        c.jump(advance, CONDITIONS[predicate] ^ 1)
        if count:
            c.imm8(RAX, 0, 1)
        else:
            c.regs(b"\x01", RAX, R8)
        c.mark(advance)
        c.imm8(RCX, 0, 1)
        c.imm8(RDX, 5, 1)
        c.jump(each, NE)
        c.mark(finish)
        self.load(RDX, target)
        c.regs(b"\x01", RAX, RDX)
        self.save(target)
        if key.kind == "var":
            c.jump(done)
            c.mark(outside)
            if selects_all_above_255:
                accumulate_all()
            c.mark(done)

    def reduce_masked_words(self, view, target, predicate, key, count, end, scope, width):
        c = self.code
        step = width // 8
        lanes = 16 // step
        words = width == 16
        greater = b"\x66\x0f\x65" if words else b"\x66\x0f\x66"
        equal = b"\x66\x0f\x75" if words else b"\x66\x0f\x76"
        shift = b"\x66\x0f\x71" if words else b"\x66\x0f\x72"
        self.expression(end, scope)
        c.mov(RDX, RAX)
        self.load(RCX, view[0])
        if key.kind == "num":
            c.immediate(R9, key.args[0])
        else:
            self.load(R9, scope[key.args[0]][0])
        vector, oversized, tail, each, advance, finish = (object() for _ in range(6))
        c.regs(b"\x31", RAX, RAX, wide=False)
        c.compare_immediate(RDX, lanes)
        c.jump(tail, BELOW)
        # Packed comparisons require the full key to fit the lane width.
        if words:
            c.compare_immediate(R9, 65535)
            c.jump(oversized, ABOVE)
        else:
            c.mov(R8, R9, wide=False)
            c.compare(R8, R9)
            c.jump(oversized, NE)

        ordered = predicate not in {"==", "!="}
        reverse = predicate in {"<", ">="}
        inverted = predicate in {"!=", "<=", ">="}
        selected = 3 if reverse else 4
        zero = 4 if reverse else 3
        c.emit(b"\x66")
        c.regs(b"\x0f\x6e", R9, 1, wide=False)  # movd xmm1, r9d
        if words:
            c.emit(b"\xf2\x0f\x70\xc9\x00", b"\x66\x0f\x6c\xc9")  # broadcast low u16
        else:
            c.emit(b"\x66\x0f\x70\xc9\x00")  # broadcast low u32
        if ordered:
            c.emit(b"\x66\x0f\x76\xed", shift, b"\xf5", bytes((width - 1,)))
            c.regs(b"\x66\x0f\xef", 5, 1, wide=False)
        c.regs(b"\x66\x0f\xef", 2, 2, wide=False)
        if not reverse:
            c.regs(b"\x66\x0f\xef", zero, zero, wide=False)

        c.imm8(RDX, 5, lanes)
        c.mark(vector)
        c.mem(b"\xf3\x0f\x6f", 4 if count else 0, RCX, 0, wide=False)
        if not count:
            c.regs(b"\x66\x0f\x6f", 0, 4, wide=False)
        if ordered:
            c.regs(b"\x66\x0f\xef", 5, 4, wide=False)
        if reverse:
            c.regs(b"\x66\x0f\x6f", 1, 3, wide=False)
            c.regs(greater, 4, 3, wide=False)
            c.regs(b"\x66\x0f\xef", zero, zero, wide=False)
        else:
            c.regs(greater if ordered else equal, 1, 4, wide=False)
        if count:
            if inverted:
                c.regs(b"\x66\x0f\x76", 0, 0, wide=False)
                c.regs(b"\x66\x0f\xef", 0, selected, wide=False)
            c.regs(shift, selected, 2, wide=False)
            c.emit(bytes((width - 1,)))
        else:
            c.regs(b"\x66\x0f\xdf" if inverted else b"\x66\x0f\xdb", 0, selected, wide=False)
        if words:
            c.regs(b"\x66\x0f\x6f", selected, 0, wide=False)
            c.regs(b"\x66\x0f\x61", zero, selected, wide=False)
            c.regs(b"\x66\x0f\x69", zero, 0, wide=False)
            c.regs(b"\x66\x0f\xfe", 0, selected, wide=False)
        # Widen before adding to the u64 totals to preserve unsigned sums.
        c.regs(b"\x66\x0f\x6f", selected, 0, wide=False)
        c.regs(b"\x66\x0f\x62", zero, selected, wide=False)
        c.regs(b"\x66\x0f\x6a", zero, 0, wide=False)
        c.regs(b"\x66\x0f\xd4", 0, selected, wide=False)
        c.regs(b"\x66\x0f\xd4", selected, 2, wide=False)
        c.imm8(RCX, 0, 16)
        c.imm8(RDX, 5, lanes)
        c.jump(vector, ABOVE_EQ)
        c.imm8(RDX, 0, lanes)
        c.emit(b"\x66\x0f\x6f\xda", b"\x66\x0f\x73\xdb\x08",
               b"\x66\x0f\xd4\xd3", b"\x66\x48\x0f\x7e\xd0")
        c.jump(tail)

        c.mark(oversized)
        if predicate in {">", ">=", "=="}:
            c.jump(finish)
        elif count:
            c.mov(RAX, RDX)
            c.jump(finish)
        c.mark(tail)
        c.test(RDX)
        c.jump(finish, EQ)
        c.mark(each)
        c.mem(b"\x0f\xb7" if words else b"\x8b", R8, RCX, 0, wide=False)
        c.compare(R8, R9)
        c.jump(advance, CONDITIONS[predicate] ^ 1)
        if count:
            c.imm8(RAX, 0, 1)
        else:
            c.regs(BINARY["+"], RAX, R8)
        c.mark(advance)
        c.imm8(RCX, 0, step)
        c.imm8(RDX, 5, 1)
        c.jump(each, NE)
        c.mark(finish)
        self.load(RDX, target)
        c.regs(BINARY["+"], RAX, RDX)
        self.save(target)

    def reduce_byte_products(self, target, left, right, end, scope, limit):
        """Multiply adjacent signed word pairs and sum bounded batches."""
        c = self.code
        views = tuple(dict.fromkeys(view for factor in (left, right) for view in factor[:2] if view is not None))
        pointers = dict(zip(views, (RCX, RDX)))
        saved_slots = self.slots
        saved = [(reg, self.slot()) for reg in (R10, R11)
                 if ~reg != target and any(~reg in binding for binding in scope.values())]
        for reg, slot in saved:
            self.save(slot, reg)
        self.expression(end, scope)
        c.mov(R8, RAX)
        for view, pointer in pointers.items():
            self.load(pointer, scope[view][0])
        self.load(RAX, target)

        square = left == right
        tail, each, done, batch, vector = (object() for _ in range(5))
        factors = (left,) if square else (left, right)
        if limit >= BYTE_PRODUCT_AVX2_BYTES:
            baseline = object()
            c.compare_immediate(R8, BYTE_PRODUCT_AVX2_BYTES)
            c.jump(baseline, BELOW)
            if c.avx2_probe is None:
                c.avx2_probe = object()
            c.mov(R9, RAX)
            c.mov(R10, RCX)
            c.mov(R11, RDX)
            c.rel(b"\xe8", c.avx2_probe)
            c.compare_immediate(RAX, 6)
            c.mov(RDX, R11)
            c.mov(RCX, R10)
            c.mov(RAX, R9)
            c.jump(baseline, NE)
            self.byte_products_avx2(pointers, factors)
            c.mark(baseline)
        c.compare_immediate(R8, 16)
        c.jump(tail, BELOW)
        c.regs(b"\x66\x0f\xef", 2, 2, wide=False)
        for reg, (_, _, bias) in enumerate(factors, 4):
            if bias:
                literal = pack("<8h", *(bias,) * 8).hex()
                c.literals[literal] = None
                c.rel(b"\xf3\x0f\x6f" + bytes((5 | reg << 3,)), literal)

        def widen_bytes(output, view, high):
            c.mem(b"\xf3\x0f\x6f", output, pointers[view], 0, wide=False)
            c.regs(b"\x66\x0f\x68" if high else b"\x66\x0f\x60", 2, output, wide=False)

        def vector_factor(factor, output, high):
            view, subtract, bias = factor
            widen_bytes(output, view, high)
            if subtract is not None:
                scratch = 4 + output  # A difference does not reserve its bias register.
                widen_bytes(scratch, subtract, high)
                c.regs(b"\x66\x0f\xf9", scratch, output, wide=False)
            elif bias:
                c.regs(b"\x66\x0f\xfd", 4 + output, output, wide=False)

        c.mark(batch)
        self.byte_product_batch(4)
        c.regs(b"\x66\x0f\xef", 3, 3, wide=False)
        c.mark(vector)
        for high in (False, True):
            for output, factor in enumerate(factors):
                vector_factor(factor, output, high)
            c.regs(b"\x66\x0f\xf5", 0 if square else 1, 0, wide=False)
            c.regs(b"\x66\x0f\xfe", 0, 3, wide=False)
        for pointer in pointers.values():
            c.imm8(pointer, 0, 16)
        c.imm8(R9, 5, 1)
        c.jump(vector, NE)
        # Each factor is in [-255, 510], so even the horizontal sum fits i32.
        c.emit(b"\x66\x0f\x70\xc3\x4e", b"\x66\x0f\xfe\xd8",
               b"\x66\x0f\x70\xc3\xb1", b"\x66\x0f\xfe\xd8")
        c.emit(b"\x66\x41\x0f\x7e\xdb")  # movd r11d, xmm3
        c.regs(b"\x63", R11, R11)
        c.regs(BINARY["+"], RAX, R11)
        c.compare_immediate(R8, 16)
        c.jump(batch, ABOVE_EQ)
        c.mark(tail)
        c.test(R8)
        c.jump(done, EQ)
        c.mark(each)
        for reg, (view, subtract, bias) in zip((R10, R11), factors):
            c.mem(b"\x0f\xb6", reg, pointers[view], 0, wide=False)
            if subtract is not None:
                c.mem(b"\x0f\xb6", R9, pointers[subtract], 0, wide=False)
                c.regs(BINARY["-"], reg, R9)
            elif bias:
                c.immediate(R9, bias & MAX)
                c.regs(BINARY["+"], reg, R9)
        c.regs(b"\x0f\xaf", R10 if square else R11, R10)
        c.regs(BINARY["+"], RAX, R10)
        for pointer in pointers.values():
            c.imm8(pointer, 0, 1)
        c.imm8(R8, 5, 1)
        c.jump(each, NE)
        c.mark(done)
        self.save(target)
        for reg, slot in saved:
            self.load(reg, slot)
        self.slots = saved_slots

    def byte_product_batch(self, shift):
        c = self.code
        c.mov(R9, R8)
        c.regs(b"\xc1", R9, 5)
        c.emit(bytes((shift,)))
        c.immediate(R10, 256)
        c.compare(R9, R10)
        c.regs(b"\x0f\x47", R10, R9)  # min(remaining // stride, 256)
        c.mov(R10, R9)
        c.regs(b"\xc1", R10, 4)
        c.emit(bytes((shift,)))
        c.regs(BINARY["-"], R8, R10)

    def byte_products_avx2(self, pointers, factors):
        c = self.code
        batch, vector = object(), object()

        def packed(opcode, destination, source):
            vex = 0x85 | (15 - destination) << 3  # vvvv holds the left input.
            c.regs(bytes((0xc5, vex, opcode)), source, destination, wide=False)

        for reg, (_, _, bias) in enumerate(factors, 4):
            if bias:
                literal = pack("<8h", *(bias,) * 8).hex()
                c.literals[literal] = None
                c.rel(b"\xc4\xe2\x7d\x5a" + bytes((5 | reg << 3,)), literal)

        c.mark(batch)
        self.byte_product_batch(5)
        packed(0xef, 3, 3)
        c.mark(vector)
        for offset in (0, 16):
            for output, (view, subtract, bias) in enumerate(factors):
                c.mem(b"\xc4\xe2\x7d\x30", output, pointers[view], offset, wide=False)
                if subtract is not None:
                    scratch = 4 + output
                    c.mem(b"\xc4\xe2\x7d\x30", scratch, pointers[subtract], offset, wide=False)
                    packed(0xf9, output, scratch)
                elif bias:
                    packed(0xfd, output, 4 + output)
            packed(0xf5, 0, len(factors) - 1)
            packed(0xfe, 3, 0)
        for pointer in pointers.values():
            c.imm8(pointer, 0, 32)
        c.imm8(R9, 5, 1)
        c.jump(vector, NE)

        # 256 × 32 terms bounded by 510² still sum to a signed dword.
        c.emit(b"\xc4\xe3\x7d\x39\xd8\x01", b"\xc5\xe1\xfe\xd8",
               b"\xc5\xf9\x70\xc3\x4e", b"\xc5\xe1\xfe\xd8",
               b"\xc5\xf9\x70\xc3\xb1", b"\xc5\xe1\xfe\xd8",
               b"\xc4\xc1\x79\x7e\xdb")
        c.regs(b"\x63", R11, R11)
        c.regs(BINARY["+"], RAX, R11)
        c.compare_immediate(R8, 32)
        c.jump(batch, ABOVE_EQ)
        c.emit(b"\xc5\xf8\x77")  # vzeroupper before the SSE2 tail

    def sum_indexed_bytes(self, view, target, scope):
        c = self.code
        saved_slots = self.slots
        saved = [(reg, self.slot()) for reg in (R10, R11)
                 if ~reg != target and any(~reg in binding for binding in scope.values())]
        for reg, slot in saved:
            c.save(slot, reg)
        self.load(RCX, view[0])
        self.load(R8, view[1])
        self.load(R10, target)
        c.regs(b"\x31", R9, R9, wide=False)
        chunk, block, tail, each, done = (object() for _ in range(5))
        c.compare_immediate(R8, 16)
        c.jump(tail, BELOW)
        c.emit(b"\x66\x0f\xef\xd2")  # pxor xmm2, xmm2
        weights, step = pack("<8H", *range(8)).hex(), pack("<8H", *(8,) * 8).hex()
        c.literals[weights] = c.literals[step] = None
        c.mark(chunk)
        c.mov(R11, R8)
        c.regs(b"\xc1", R11, 5)
        c.emit(b"\x04")  # shr r11, 4
        c.immediate(RAX, 256)
        c.compare(R11, RAX)
        c.regs(b"\x0f\x47", RAX, R11)  # cmova r11, rax
        c.mov(RDX, R11)
        c.regs(b"\xc1", RDX, 4)
        c.emit(b"\x04")  # shl rdx, 4
        c.regs(BINARY["-"], R8, RDX)
        c.emit(b"\x66\x0f\xef\xe4", b"\x66\x0f\xef\xed")  # zero both accumulators
        c.rel(b"\xf3\x0f\x6f\x1d", weights)
        c.mark(block)
        c.mem(b"\xf3\x0f\x6f", 0, RCX, 0, wide=False)  # movdqu xmm0, [rcx]
        c.emit(b"\x66\x0f\x6f\xc8", b"\x66\x0f\xf6\xca",
               b"\x66\x0f\xd4\xe9")  # accumulate the unweighted byte sum
        c.emit(b"\x66\x0f\x6f\xc8", b"\x66\x0f\x60\xca",
               b"\x66\x0f\x68\xc2")  # zero-extend both halves to words
        c.emit(b"\x66\x0f\xf5\xcb", b"\x66\x0f\xfe\xe1")  # multiply and add the lower lane pairs
        c.rel(b"\xf3\x0f\x6f\x0d", step)  # the shared literal pool allows unaligned addresses
        c.emit(b"\x66\x0f\xfd\xd9", b"\x66\x0f\xf5\xc3",  # offsets for the upper eight bytes
               b"\x66\x0f\xfd\xd9", b"\x66\x0f\xfe\xe0")
        c.imm8(RCX, 0, 16)
        c.imm8(R11, 5, 1)
        c.jump(block, NE)

        # The sum of all 4096 local products fits in 31 bits. Only the
        # starting index correction needs wrapping 64-bit arithmetic.
        c.emit(b"\x66\x0f\x70\xc5\x4e", b"\x66\x0f\xd4\xe8",
               b"\x66\x48\x0f\x7e\xe8")  # sum both qword lanes into rax
        c.regs(b"\x0f\xaf", R9, RAX)
        c.regs(BINARY["+"], R9, RDX)
        c.emit(b"\x66\x0f\x70\xc4\x4e", b"\x66\x0f\xfe\xe0",
               b"\x66\x0f\x70\xc4\xb1", b"\x66\x0f\xfe\xe0",
               b"\x66\x0f\x7e\xe2")  # sum the weighted dword lanes into edx
        c.regs(BINARY["+"], RAX, RDX)
        c.regs(BINARY["+"], R10, RAX)
        c.compare_immediate(R8, 16)
        c.jump(chunk, ABOVE_EQ)
        c.mark(tail)
        c.test(R8)
        c.jump(done, EQ)
        c.mark(each)
        c.mem(b"\x0f\xb6", RAX, RCX, 0, wide=False)
        c.regs(b"\x0f\xaf", R9, RAX)
        c.regs(BINARY["+"], R10, RAX)
        c.imm8(RCX, 0, 1)
        c.imm8(R9, 0, 1)
        c.imm8(R8, 5, 1)
        c.jump(each, NE)
        c.mark(done)
        self.save(target, R10)
        for reg, slot in saved:
            c.load(reg, slot)
        self.slots = saved_slots

    def byte_pair_sum(self, op, end, left, right, target, scope):
        c = self.code
        each, done = object(), object()
        self.expression(end, scope)
        c.mov(R8, RAX)
        self.load(RCX, left)
        self.load(RDX, right)
        self.byte_sum_wide(pair=op)
        c.test(R8)
        c.jump(done, EQ)
        c.mark(each)
        c.mem(b"\x0f\xb6", R9, RCX, 0, wide=False)
        if op == "difference":
            c.mem(b"\x0f\xb6", R10, RDX, 0, wide=False)
            c.regs(b"\x29", R9, R10)   # subtract, then broadcast the borrow
            c.regs(b"\x19", R10, R10)
            c.regs(b"\x31", R9, R10)
            c.regs(b"\x29", R9, R10)
        else:
            c.mem(b"\x32", R9, RDX, 0, wide=False)  # xor r9b,[rdx]
        c.regs(b"\x01", RAX, R9)
        c.imm8(RCX, 0, 1)
        c.imm8(RDX, 0, 1)
        c.imm8(R8, 5, 1)
        c.jump(each, NE)
        c.mark(done)
        self.load(RDX, target)
        c.regs(b"\x01", RAX, RDX)
        self.save(target)

    def byte_sum_wide(self, *, pair=None):
        """Accumulate 64 bytes per iteration with SSE2 PSADBW."""
        c = self.code
        vector, reduce = object(), object()
        if pair != "difference":
            c.emit(b"\x66\x0f\xef\xc9")  # zero xmm1
        c.emit(b"\x66\x0f\xef\xd2")  # zero xmm2
        length = R8 if pair else RDX
        c.compare_immediate(length, 64)
        c.jump(reduce, BELOW)
        c.mark(vector)
        for offset in range(0, 64, 16):
            c.mem(b"\xf3\x0f\x6f", 0, RCX, offset, wide=False)  # movdqu xmm0, [rcx+offset]
            if pair is not None:
                c.mem(b"\xf3\x0f\x6f", 3, RDX, offset, wide=False)
                if pair == "xor":
                    c.emit(b"\x66\x0f\xef\xc3")  # pxor xmm0,xmm3
            c.emit(b"\x66\x0f\xf6\xc3" if pair == "difference" else b"\x66\x0f\xf6\xc1",
                   b"\x66\x0f\xd4\xd0")  # psadbw, paddq
        c.imm8(RCX, 0, 64)
        if pair:
            c.imm8(RDX, 0, 64)
        c.imm8(length, 5, 64)
        c.compare_immediate(length, 64)
        c.jump(vector, ABOVE_EQ)
        c.mark(reduce)
        c.emit(b"\x66\x0f\x6f\xda", b"\x66\x0f\x73\xdb\x08")  # copy upper lane down in xmm3
        c.emit(b"\x66\x0f\xd4\xd3", b"\x66\x48\x0f\x7e\xd0")  # add lanes and move to rax

    def byte_sum_mod256(self):
        """Sum into byte lanes because the caller immediately discards the high bits."""
        c = self.code
        peel, aligned, vector, remainder, block, reduce, done = (object() for _ in range(7))
        width = 256
        c.regs(b"\x31", RAX, RAX, wide=False)
        c.compare_immediate(RDX, 16)
        c.jump(done, BELOW)
        c.mark(peel)
        c.regs(b"\xf7", RCX, 0)
        c.emit(pack("<I", 15))
        c.jump(aligned, EQ)
        c.mem(b"\x0f\xb6", R8, RCX, 0, wide=False)
        c.regs(b"\x01", RAX, R8)
        c.imm8(RCX, 0, 1)
        c.imm8(RDX, 5, 1)
        c.jump(peel)
        c.mark(aligned)
        c.compare_immediate(RDX, 16)
        c.jump(done, BELOW)
        for lane in range(4):
            c.regs(b"\x66\x0f\xef", lane, lane, wide=False)
        c.regs(b"\x81", RDX, 5)
        c.emit(pack("<i", width))
        c.jump(remainder, SIGN)
        # Center the base so all block loads have an 8-bit displacement.
        c.regs(b"\x81", RCX, 0)
        c.emit(pack("<i", width // 2))
        c.mark(vector)
        for lane in range(width // 16):
            c.mem(b"\x66\x0f\xfc", lane % 4, RCX, lane * 16 - width // 2, wide=False)
        c.regs(b"\x81", RCX, 0)
        c.emit(pack("<i", width))
        c.regs(b"\x81", RDX, 5)
        c.emit(pack("<i", width))
        c.jump(vector, SIGN ^ 1)
        c.imm8(RCX, 0, -(width // 2))
        c.mark(remainder)
        c.regs(b"\x81", RDX, 0)
        c.emit(pack("<i", width))
        c.compare_immediate(RDX, 16)
        c.jump(reduce, BELOW)
        c.mark(block)
        c.mem(b"\x66\x0f\xfc", 0, RCX, 0, wide=False)
        c.imm8(RCX, 0, 16)
        c.imm8(RDX, 5, 16)
        c.compare_immediate(RDX, 16)
        c.jump(block, ABOVE_EQ)
        c.mark(reduce)
        for lane in range(1, 4):
            c.regs(b"\x66\x0f\xfc", lane, 0, wide=False)
        c.emit(b"\x66\x0f\xef\xe4", b"\x66\x0f\xf6\xc4")  # psadbw xmm0, xmm4
        c.emit(b"\x66\x0f\x6f\xc8", b"\x66\x0f\x73\xd9\x08",
               b"\x66\x0f\xd4\xc1", b"\x66\x49\x0f\x7e\xc0")
        c.regs(b"\x01", RAX, R8)
        c.mark(done)

    def byte_rotate_xor(self, view, target, count, key, scope):
        """Distribute the rotate over XOR to advance eight input bytes at a time."""
        c = self.code
        batch, tail, step, done = (object() for _ in range(4))

        def rotate(reg, distance, group=0):
            if distance & 63:
                c.regs(b"\xc1", reg, group)
                c.emit(bytes((distance & 63,)))

        def load_key(reg):
            if key.kind == "num":
                c.immediate(reg, key.args[0])
            else:
                self.load(reg, scope[key.args[0]][0])

        self.load(RCX, view[0])
        self.load(RDX, view[1])
        self.load(RAX, target)
        c.compare_immediate(RDX, 8)
        c.jump(tail, BELOW)
        if key is not None:
            load_key(R8)
            c.mov(R9, R8)
            # The invariant key contributes once at every rotation distance.
            for _ in range(7):
                rotate(R8, count)
                c.regs(b"\x31", R9, R8)
        c.mark(batch)
        rotate(RAX, 8 * count)
        if key is not None:
            c.regs(b"\x31", RAX, R9)
        if count in {8, 56}:
            # Full-byte rotations place each input in a distinct byte lane.
            c.mem(b"\x8b", R8, RCX, 0)
            if count == 8:
                c.rex(True, 0, R8)
                c.emit(b"\x0f\xc8")  # bswap r8
            else:
                rotate(R8, 8)
            c.regs(b"\x31", RAX, R8)
        else:
            for offset in range(8):
                c.mem(b"\x0f\xb6", R8, RCX, offset, wide=False)
                # Earlier bytes are rotated by each of the remaining steps.
                distance = ((7 - offset) * count) & 63
                rotate(R8, distance, 4 if distance <= 56 else 0)
                c.regs(b"\x31", RAX, R8)
        c.imm8(RCX, 0, 8)
        c.imm8(RDX, 5, 8)
        c.compare_immediate(RDX, 8)
        c.jump(batch, ABOVE_EQ)
        c.mark(tail)
        c.test(RDX)
        c.jump(done, EQ)
        if key is not None:
            load_key(R9)
        c.mark(step)
        c.mem(b"\x0f\xb6", R8, RCX, 0, wide=False)
        rotate(RAX, count)
        if key is not None:
            c.regs(b"\x31", R8, R9)
        c.regs(b"\x31", RAX, R8)
        c.imm8(RCX, 0, 1)
        c.imm8(RDX, 5, 1)
        c.jump(step, NE)
        c.mark(done)
        self.save(target)

    def slide(self, args, scope):
        c = self.code
        mark = self.slots
        name, start, end, dest = args
        pointer, size = scope[name]
        start_slot, end_slot = self.slot(), self.slot()
        self.expression(start, scope)
        c.save(start_slot)
        self.expression(end, scope)
        c.save(end_slot)
        self.expression(dest, scope)
        c.mov(RDX, RAX)
        self.compare(RDX, size)
        self.check(ABOVE)
        self.load(RCX, size)
        c.regs(b"\x29", RCX, RDX)  # Capacity after dest.
        c.load(RAX, end_slot)
        self.compare(RAX, size)
        self.check(ABOVE)
        c.load(R8, start_slot)
        c.compare(RAX, R8)
        self.check(BELOW)
        c.regs(b"\x29", RAX, R8)
        c.compare(RAX, RCX)
        self.check(ABOVE)
        c.mov(RCX, RAX)
        self.load(RSI, pointer)
        c.mov(RDI, RSI)
        c.regs(b"\x01", RSI, R8)
        c.regs(b"\x01", RDI, RDX)
        self.slots = mark
        move_bytes(c)

    def byte_update(self, view, op, key, end, scope):
        c = self.code
        mark = self.slots
        if end.kind == "len":
            length = view[1]
        else:
            self.expression(end, scope)
            length = self.slot()
            self.save(length)
        self.expression(key, scope)
        c.mov(R8, RAX)
        self.load(RCX, view[0])
        self.load(RDX, length)
        self.slots = mark
        self.emit_byte_update(op, object())

    def emit_byte_update(self, op, done, *, limit=None):
        """Update RCX/RDX using R8B, preserving RAX for a leaf return."""
        c = self.code
        batch, vector, tail, each = (object() for _ in range(4))
        byte_op, vector_op = {"+": (0x00, 0xfc), "&": (0x20, 0xdb), "^": (0x30, 0xef), "|": (0x08, 0xeb)}[op]

        def block(offset, *, half=False):
            load = b"\xf3\x0f\x7e" if half else b"\xf3\x0f\x6f"
            store = b"\x66\x0f\xd6" if half else b"\xf3\x0f\x7f"
            c.mem(load, 0, RCX, offset, wide=False)
            c.emit(bytes((0x66, 0x0f, vector_op, 0xc1)))
            c.mem(store, 0, RCX, offset, wide=False)

        if limit is None or limit >= 8:
            c.compare_immediate(RDX, 16 if limit is None else 8)
            c.jump(tail, BELOW)
            c.emit(b"\x66\x41\x0f\x6e\xc8", b"\x66\x0f\x60\xc9",  # movd; punpcklbw
                   b"\x66\x0f\x61\xc9", b"\x66\x0f\x70\xc9\x00")  # punpcklwd; pshufd
        if limit is None:
            c.compare_immediate(RDX, 64)
            c.jump(vector, BELOW)
            c.imm8(RDX, 5, 64)
            c.mark(batch)
            for offset in range(0, 64, 16):
                block(offset)
            c.imm8(RCX, 0, 64)
            c.imm8(RDX, 5, 64)
            c.jump(batch, ABOVE_EQ)
            c.imm8(RDX, 0, 64)  # Undo the last, unsuccessful reservation.
            c.compare_immediate(RDX, 16)
            c.jump(tail, BELOW)
            c.mark(vector)
            block(0)
            c.imm8(RCX, 0, 16)
            c.imm8(RDX, 5, 16)
            c.compare_immediate(RDX, 16)
            c.jump(vector, ABOVE_EQ)
        elif limit >= 8:
            if limit == 16:
                c.compare_immediate(RDX, 16)
                c.jump(vector, BELOW)
                block(0)
                c.jump(done)
                c.mark(vector)
            block(0, half=True)
            c.imm8(RCX, 0, 8)
            c.imm8(RDX, 5, 8)
        if limit is None or limit >= 8:
            c.mark(tail)
            c.test(RDX)
            c.jump(done, EQ)
        c.mark(each)
        c.emit(bytes((0x44, byte_op, 0x44, 0x11, 0xff)))  # op [rcx+rdx-1], r8b
        c.regs(b"\xff", RDX, 1)  # dec rdx
        c.jump(each, NE)
        c.mark(done)

    def byte_fill(self, view, stride, key, scope):
        """Write the low byte of (index * stride) XOR key in groups of 64."""
        c = self.code
        vector, tail, scalar, done = (object() for _ in range(4))
        unit = 0x0101010101010101
        self.expression(key, scope)
        c.mov(R9, RAX)
        self.load(RCX, view[0])
        self.load(RDX, view[1])
        c.immediate(R8, 0)
        c.compare_immediate(RDX, 64)
        c.jump(tail, BELOW)
        lanes = bytes((i * stride) & 255 for i in range(16))
        c.immediate(RAX, int.from_bytes(lanes[:8], "little"))
        c.emit(b"\x66\x48\x0f\x6e\xc0")  # movq xmm0,rax
        c.immediate(RAX, int.from_bytes(lanes[8:], "little"))
        c.emit(b"\x66\x48\x0f\x6e\xd8", b"\x66\x0f\x6c\xc3")  # join lanes into xmm0
        c.mov(RAX, R9)
        c.regs(b"\x81", RAX, 4)
        c.emit(pack("<I", 255))
        c.immediate(R8, unit)
        c.regs(b"\x0f\xaf", R8, RAX)
        c.emit(b"\x66\x48\x0f\x6e\xc8", b"\x66\x0f\x6c\xc9")  # broadcast key into xmm1
        c.immediate(RAX, ((stride * 16) & 255) * unit)
        c.emit(b"\x66\x48\x0f\x6e\xd0", b"\x66\x0f\x6c\xd2")  # broadcast step into xmm2
        c.mark(vector)
        for offset in range(0, 64, 16):
            c.emit(b"\x66\x0f\x6f\xd8", b"\x66\x0f\xef\xd9")  # copy xmm0 to xmm3 and XOR key
            c.mem(b"\xf3\x0f\x7f", 3, RCX, offset, wide=False)  # movdqu [rcx+offset],xmm3
            c.emit(b"\x66\x0f\xfc\xc2")  # paddb xmm0,xmm2
        c.imm8(RCX, 0, 64)
        c.imm8(RDX, 5, 64)
        c.compare_immediate(RDX, 64)
        c.jump(vector, ABOVE_EQ)
        c.emit(b"\x66\x41\x0f\x7e\xc0")  # movd r8d,xmm0
        c.mark(tail)
        c.test(RDX)
        c.jump(done, EQ)
        c.mark(scalar)
        c.mov(RAX, R8)
        c.regs(b"\x31", RAX, R9)
        c.mem(b"\x88", RAX, RCX, 0, wide=False)
        c.imm8(R8, 0, stride if stride < 128 else stride - 256)
        c.imm8(RCX, 0, 1)
        c.imm8(RDX, 5, 1)
        c.jump(scalar, NE)
        c.mark(done)


def move_bytes(c):
    """Emit memmove for RDI, RSI and RCX without changing the direction flag."""
    forward, align_dest, aligned, vector, tail, word, scalar, byte, done = (object() for _ in range(9))
    c.test(RCX)
    c.jump(done, EQ)
    c.compare(RDI, RSI)
    c.jump(done, EQ)
    c.jump(forward, BELOW)
    c.mov(RAX, RDI)
    c.regs(b"\x29", RAX, RSI)
    c.compare(RAX, RCX)
    c.jump(forward, ABOVE_EQ)

    c.regs(b"\x01", RSI, RCX)
    c.regs(b"\x01", RDI, RCX)
    c.compare_immediate(RCX, 64)
    c.jump(tail, BELOW)
    c.mov(RDX, RDI)
    c.imm8(RDX, 4, 15)
    c.jump(aligned, EQ)
    c.regs(b"\x29", RCX, RDX)
    c.mark(align_dest)
    c.imm8(RSI, 5, 1)
    c.imm8(RDI, 5, 1)
    c.mem(b"\x8a", RAX, RSI, 0, wide=False)
    c.mem(b"\x88", RAX, RDI, 0, wide=False)
    c.imm8(RDX, 5, 1)
    c.jump(align_dest, NE)
    c.mark(aligned)
    c.compare_immediate(RCX, 64)
    c.jump(tail, BELOW)
    c.mark(vector)
    c.imm8(RSI, 5, 64)
    c.imm8(RDI, 5, 64)
    for lane in range(4):
        c.mem(b"\xf3\x0f\x6f", lane, RSI, lane * 16, wide=False)  # movdqu xmm, [rsi+offset]
    for lane in range(4):
        c.mem(b"\x66\x0f\x7f", lane, RDI, lane * 16, wide=False)  # movdqa [rdi+offset], xmm
    c.imm8(RCX, 5, 64)
    c.compare_immediate(RCX, 64)
    c.jump(vector, ABOVE_EQ)
    c.mark(tail)
    c.compare_immediate(RCX, 8)
    c.jump(scalar, BELOW)
    c.mark(word)
    c.imm8(RSI, 5, 8)
    c.imm8(RDI, 5, 8)
    c.mem(b"\x8b", RAX, RSI, 0)
    c.mem(b"\x89", RAX, RDI, 0)
    c.imm8(RCX, 5, 8)
    c.compare_immediate(RCX, 8)
    c.jump(word, ABOVE_EQ)
    c.mark(scalar)
    c.test(RCX)
    c.jump(done, EQ)
    c.mark(byte)
    c.imm8(RSI, 5, 1)
    c.imm8(RDI, 5, 1)
    c.mem(b"\x8a", RAX, RSI, 0, wide=False)
    c.mem(b"\x88", RAX, RDI, 0, wide=False)
    c.imm8(RCX, 5, 1)
    c.jump(byte, NE)
    c.jump(done)

    c.mark(forward)
    c.emit(b"\xf3\xa4")  # rep movsb
    c.mark(done)


def host_transfer(c, label, reading):
    """Transfer a slice through a synchronous Win32 handle."""
    handle, data, left, total, count = range(40, 80, 8)
    loop, chunk, failed, done, finish = (object() for _ in range(5))
    frame = 88
    c.function(label, frame)
    c.save(handle, RCX)
    c.save(data, RDX)
    c.save(left, R8)
    c.immediate(RAX, 0)
    c.save(total)
    c.save(32)  # No OVERLAPPED structure.
    c.mark(loop)
    c.load(R8, left)
    c.test(R8)
    c.jump(done, EQ)
    c.immediate(RAX, 1 << 20)
    c.compare(R8, RAX)
    c.jump(chunk, BELOW_EQ)
    c.mov(R8, RAX)
    c.mark(chunk)
    c.load(RCX, handle)
    c.load(RDX, data)
    c.mem(b"\x8d", R9, RSP, count)
    c.call_import(MODULE, "ReadFile" if reading else "WriteFile")
    c.regs(b"\x85", RAX, RAX, wide=False)
    if reading:
        success = object()
        c.jump(success, NE)
        c.call_import(MODULE, "GetLastError")
        c.regs(b"\x89", RAX, RAX, wide=False)
        for eof in (38, 109):  # ERROR_HANDLE_EOF and ERROR_BROKEN_PIPE.
            c.compare_immediate(RAX, eof)
            c.jump(done, EQ)
        c.jump(failed)
        c.mark(success)
    else:
        c.jump(failed, EQ)
    c.mem(b"\x8b", RAX, RSP, count, wide=False)
    c.test()
    c.jump(done if reading else failed, EQ)
    c.mem(b"\x01", RAX, RSP, data)
    c.mem(b"\x29", RAX, RSP, left)
    c.mem(b"\x01", RAX, RSP, total)
    c.jump(loop)
    c.mark(failed)
    c.immediate(RAX, MAX)
    c.jump(finish)
    c.mark(done)
    c.load(RAX, total)
    c.mark(finish)
    c.epilogue(frame)
    c.end_function(label, frame)


def host_stream(c, label, operation, transfer):
    """Lower standard stream operations using the existing slice ABI."""
    op = {"get": -10, "stdin": -10, "put": -11, "stdout": -11, "stderr": -12}
    if operation not in op:
        c.mark(label)
        c.emit(b"\x31\xc0\xc3")  # Synchronous streams have no H0 output buffer to flush.
        return
    single = operation in {"get", "put"}
    data, length = 32, 40
    frame = 56
    c.function(label, frame)
    c.save(data, RCX)
    c.save(length, RDX)
    c.immediate(RCX, op[operation] & 0xffffffff)
    c.call_import(MODULE, "GetStdHandle")
    c.mov(RCX, RAX)
    if single:
        c.mem(b"\x8d", RDX, RSP, data)
        c.immediate(R8, 1)
    else:
        c.load(RDX, data)
        c.load(R8, length)
    c.rel(b"\xe8", transfer)
    if operation == "get":
        finish, byte = object(), object()
        c.compare_immediate(RAX, 1)
        c.jump(byte, EQ)
        c.jump(finish, ABOVE)
        c.immediate(RAX, 256)
        c.jump(finish)
        c.mark(byte)
        c.mem(b"\x0f\xb6", RAX, RSP, data, wide=False)
        c.mark(finish)
    c.epilogue(frame)
    c.end_function(label, frame)


def host_open(c, label, operation):
    """Validate and convert a UTF-8 path, then open a synchronous handle."""
    path, length, writing, heap, wide, handle = range(56, 104, 8)
    scan, convert, free, fail, finish, open_file, terminate = (object() for _ in range(7))
    frame = 104
    c.function(label, frame)
    c.test(RDX)
    c.jump(fail, EQ)
    c.compare_immediate(RDX, 0x7fffffff)
    c.jump(fail, ABOVE)
    c.save(path, RCX)
    c.save(length, RDX)
    if operation == "file_update":
        c.compare_immediate(R8, 1)
        c.jump(fail, ABOVE)
    if operation != "file_append":
        c.save(writing, R8)
    c.immediate(R10, 0)
    c.mark(scan)
    c.compare(R10, RDX)
    c.jump(convert, ABOVE_EQ)
    c.byte_at(RAX, RCX, R10)
    c.test()
    c.jump(fail, EQ)
    c.imm8(R10, 0, 1)
    c.jump(scan)
    c.mark(convert)
    c.call_import(MODULE, "GetProcessHeap")
    c.save(heap)
    c.mov(RCX, RAX)
    c.immediate(RDX, 0)
    c.load(R8, length)
    c.imm8(R8, 0, 1)
    c.regs(b"\x01", R8, R8)
    c.call_import(MODULE, "HeapAlloc")
    c.test()
    c.jump(fail, EQ)
    c.save(wide)
    c.save(32)
    c.load(R9, length)
    c.save(40, R9)
    c.load(R8, path)
    c.immediate(RCX, 65001)  # CP_UTF8
    c.immediate(RDX, 8)  # MB_ERR_INVALID_CHARS
    c.call_import(MODULE, "MultiByteToWideChar")
    c.regs(b"\x85", RAX, RAX, wide=False)
    c.jump(terminate, NE)
    c.immediate(RAX, MAX)
    c.jump(free)
    c.mark(terminate)
    c.regs(b"\x89", RAX, RAX, wide=False)
    c.load(RCX, wide)
    c.regs(b"\x01", RAX, RAX)
    c.regs(b"\x01", RAX, RCX)
    c.emit(b"\x66")
    c.mem(b"\xc7", 0, RAX, 0, wide=False)
    c.emit(b"\x00\x00")
    if operation == "file_append":
        c.immediate(RDX, 4)  # FILE_APPEND_DATA
        c.immediate(R10, 4)  # OPEN_ALWAYS
    elif operation == "file_update":
        c.immediate(RDX, 0xc0000000)  # GENERIC_READ | GENERIC_WRITE
        c.load(R10, writing)
        c.imm8(R10, 0, 3)  # 3 + create: OPEN_EXISTING or OPEN_ALWAYS
    else:
        c.load(RAX, writing)
        c.test()
        c.immediate(RDX, 0x80000000)  # GENERIC_READ
        c.immediate(R10, 3)  # OPEN_EXISTING
        c.jump(open_file, EQ)
        c.immediate(RDX, 0x40000000)  # GENERIC_WRITE
        c.immediate(R10, 2)  # CREATE_ALWAYS
    c.mark(open_file)
    c.save(32, R10)
    c.immediate(RAX, 0x80)  # FILE_ATTRIBUTE_NORMAL
    c.save(40)
    c.immediate(RAX, 0)
    c.save(48)
    c.immediate(R9, 0)
    c.immediate(R8, 7)  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
    c.call_import(MODULE, "CreateFileW")
    c.mark(free)
    c.save(handle)
    c.load(RCX, heap)
    c.immediate(RDX, 0)
    c.load(R8, wide)
    c.call_import(MODULE, "HeapFree")
    c.load(RAX, handle)
    c.jump(finish)
    c.mark(fail)
    c.immediate(RAX, MAX)
    c.mark(finish)
    c.epilogue(frame)
    c.end_function(label, frame)


def host_close(c, label):
    frame = 40
    c.function(label, frame)
    c.call_import(MODULE, "CloseHandle")
    c.regs(b"\x85", RAX, RAX, wide=False)
    c.emit(b"\x0f\x94\xc0\x0f\xb6\xc0\x48\xf7\xd8")  # Return -1 on failure, 0 on success.
    c.epilogue(frame)
    c.end_function(label, frame)


def host_file_seek(c, label):
    frame, position = 40, 32
    failed, relative, done = object(), object(), object()
    c.function(label, frame)
    c.compare_immediate(R8, 2)
    c.jump(failed, ABOVE)
    c.test(R8)
    c.jump(relative, NE)
    c.test(RDX)
    c.jump(failed, SIGN)
    c.mark(relative)
    c.mov(R9, R8)
    c.mem(b"\x8d", R8, RSP, position)
    c.call_import(MODULE, "SetFilePointerEx")
    c.regs(b"\x85", RAX, RAX, wide=False)
    c.jump(failed, EQ)
    c.load(RAX, position)
    c.test()
    c.jump(done, SIGN ^ 1)
    c.mark(failed)
    c.immediate(RAX, MAX)
    c.mark(done)
    c.epilogue(frame)
    c.end_function(label, frame)


def host_tcp_finish(c, label, frame, failed, finish):
    c.mark(failed)
    c.immediate(RAX, MAX)
    c.mark(finish)
    c.epilogue(frame)
    c.end_function(label, frame)


def host_tcp_retry(c, again, failed):
    c.call_import(WINSOCK, "WSAGetLastError")
    c.regs(b"\x81", RAX, 7, wide=False)
    c.emit(pack("<I", 10004))  # WSAEINTR
    c.jump(again, EQ)
    c.jump(failed)


def host_tcp_startup(c, label):
    frame = 440  # 32 bytes of shadow space and a Win64 WSADATA.
    c.function(label, frame)
    c.immediate(RCX, 0x0202)
    c.mem(b"\x8d", RDX, RSP, 32)
    c.call_import(WINSOCK, "WSAStartup")
    c.regs(b"\x85", RAX, RAX, wide=False)
    c.setcc(EQ)
    c.epilogue(frame)
    c.end_function(label, frame)


def tcp_destination(c, failed):
    """Pack a nonzero IPv4 address and port into the first sockaddr_in word."""
    c.test(RCX)
    c.jump(failed, EQ)
    c.immediate(RAX, 0xffffffff)
    c.compare(RCX, RAX)
    c.jump(failed, ABOVE)
    c.test(RDX)
    c.jump(failed, EQ)
    c.compare_immediate(RDX, 65535)
    c.jump(failed, ABOVE)
    c.emit(b"\x0f\xc9")  # bswap ecx
    c.regs(b"\xc1", RCX, 4)
    c.emit(b"\x20")
    c.emit(b"\x66\xc1\xc2\x08")  # rol dx, 8
    c.regs(b"\xc1", RDX, 4)
    c.emit(b"\x10")
    c.regs(b"\x09", RCX, RDX)
    c.imm8(RCX, 1, 2)  # AF_INET


def host_tcp_open(c, label, once, startup, *, connecting):
    address, socket, frame = 32, 48, 56
    prepared, close, failed, finish = (object() for _ in range(4))
    c.function(label, frame)
    if connecting:
        tcp_destination(c, failed)
    else:
        c.compare_immediate(RCX, 65535)
        c.jump(failed, ABOVE)
        c.compare_immediate(RDX, 1)
        c.jump(failed, ABOVE)
        c.emit(b"\x66\xc1\xc1\x08")  # rol cx, 8 (network byte order)
        c.regs(b"\xc1", RCX, 4)
        c.emit(b"\x10")
        c.imm8(RCX, 1, 2)  # sockaddr_in family AF_INET
        c.test(RDX)
        c.jump(prepared, NE)
        c.immediate(RAX, 0x0100007f00000000)  # 127.0.0.1 in the address field
        c.regs(b"\x09", RCX, RAX)
        c.mark(prepared)
    c.save(address, RCX)
    c.immediate(RAX, 0)
    c.save(address + 8)
    c.zero_address(RCX, once)
    c.rel(b"\x48\x8d\x15", startup)
    c.immediate(R8, 0)
    c.immediate(R9, 0)
    c.call_import(MODULE, "InitOnceExecuteOnce")
    c.regs(b"\x85", RAX, RAX, wide=False)
    c.jump(failed, EQ)
    c.immediate(RCX, 2)  # AF_INET
    c.immediate(RDX, 1)  # SOCK_STREAM
    c.immediate(R8, 6)   # IPPROTO_TCP
    c.call_import(WINSOCK, "socket")
    c.imm8(RAX, 7, -1)
    c.jump(failed, EQ)
    c.save(socket)
    c.mov(RCX, RAX)
    c.mem(b"\x8d", RDX, RSP, address)
    c.immediate(R8, 16)
    c.call_import(WINSOCK, "connect" if connecting else "bind")
    if not connecting:
        c.regs(b"\x85", RAX, RAX, wide=False)
        c.jump(close, NE)
        c.load(RCX, socket)
        c.immediate(RDX, 0x7fffffff)  # SOMAXCONN
        c.call_import(WINSOCK, "listen")
    c.regs(b"\x85", RAX, RAX, wide=False)
    c.jump(close, NE)
    c.load(RAX, socket)
    c.jump(finish)
    c.mark(close)
    c.load(RCX, socket)
    c.call_import(WINSOCK, "closesocket")
    host_tcp_finish(c, label, frame, failed, finish)


def host_tcp_port(c, label):
    address, length, frame = 32, 48, 56
    failed, finish = object(), object()
    c.function(label, frame)
    c.imm8(RCX, 7, -1)
    c.jump(failed, EQ)
    c.immediate(RAX, 0)
    c.save(address)
    c.save(address + 8)
    c.immediate(RAX, 16)
    c.save(length)
    c.mem(b"\x8d", RDX, RSP, address)
    c.mem(b"\x8d", R8, RSP, length)
    c.call_import(WINSOCK, "getsockname")
    c.regs(b"\x85", RAX, RAX, wide=False)
    c.jump(failed, NE)
    c.emit(b"\x66")
    c.mem(b"\x83", 7, RSP, address, wide=False)
    c.emit(b"\x02")
    c.jump(failed, NE)
    c.mem(b"\x0f\xb7", RAX, RSP, address + 2, wide=False)
    c.emit(b"\x66\xc1\xc0\x08")  # rol ax, 8 (host byte order)
    c.jump(finish)
    host_tcp_finish(c, label, frame, failed, finish)


def host_tcp_accept(c, label):
    handle, frame = 32, 40
    again, failed, finish = object(), object(), object()
    c.function(label, frame)
    c.imm8(RCX, 7, -1)
    c.jump(failed, EQ)
    c.save(handle, RCX)
    c.mark(again)
    c.load(RCX, handle)
    c.immediate(RDX, 0)
    c.immediate(R8, 0)
    c.call_import(WINSOCK, "accept")
    c.imm8(RAX, 7, -1)
    c.jump(finish, NE)
    host_tcp_retry(c, again, failed)
    host_tcp_finish(c, label, frame, failed, finish)


def host_tcp_transfer(c, label, reading):
    handle, data, size, frame = 32, 40, 48, 56
    again, empty, failed, finish = (object() for _ in range(4))
    c.function(label, frame)
    c.imm8(RCX, 7, -1)
    c.jump(failed, EQ)
    c.test(R8)
    c.jump(empty, EQ)
    c.immediate(RAX, 0x7fffffff)
    c.compare(R8, RAX)
    c.regs(b"\x0f\x47", RAX, R8)  # cmova r8, rax
    c.save(handle, RCX)
    c.save(data, RDX)
    c.save(size, R8)
    c.mark(again)
    c.load(RCX, handle)
    c.load(RDX, data)
    c.load(R8, size)
    c.immediate(R9, 0)
    c.call_import(WINSOCK, "recv" if reading else "send")
    c.regs(b"\x89", RAX, RAX, wide=False)
    c.regs(b"\x85", RAX, RAX, wide=False)
    c.jump(finish, SIGN ^ 1)
    host_tcp_retry(c, again, failed)
    c.mark(empty)
    c.immediate(RAX, 0)
    c.jump(finish)
    host_tcp_finish(c, label, frame, failed, finish)


def host_tcp_write_pair(c, label):
    handle, buffers, sent, frame = 56, 64, 96, 104
    first, again, ready, retry, empty, failed, finish = (object() for _ in range(7))
    c.function(label, frame)
    c.imm8(RCX, 7, -1)
    c.jump(failed, EQ)
    c.load(R10, frame + 40)  # Incoming right-hand length, after the return address and shadow space.
    c.test(R8)
    c.jump(first, NE)
    c.test(R10)
    c.jump(empty, EQ)
    c.mov(RDX, R9)
    c.mov(R8, R10)
    c.immediate(R10, 0)
    c.mark(first)
    c.immediate(RAX, 0x7fffffff)
    c.compare(R8, RAX)
    c.regs(b"\x0f\x47", RAX, R8)
    c.regs(b"\x29", RAX, R8)
    c.compare(R10, RAX)
    c.regs(b"\x0f\x47", RAX, R10)
    c.save(handle, RCX)
    c.save(buffers, R8)
    c.save(buffers + 8, RDX)
    c.save(buffers + 16, R10)
    c.save(buffers + 24, R9)
    c.immediate(RAX, 0)
    for arg in (32, 40, 48):
        c.save(arg)
    c.mark(again)
    c.load(RCX, handle)
    c.mem(b"\x8d", RDX, RSP, buffers)
    c.immediate(R8, 1)
    c.load(RAX, buffers + 16)
    c.test()
    c.jump(ready, EQ)
    c.imm8(R8, 0, 1)
    c.mark(ready)
    c.mem(b"\x8d", R9, RSP, sent)
    c.call_import(WINSOCK, "WSASend")
    c.regs(b"\x85", RAX, RAX, wide=False)
    c.jump(retry, SIGN)
    c.mem(b"\x8b", RAX, RSP, sent, wide=False)
    c.jump(finish)
    c.mark(retry)
    host_tcp_retry(c, again, failed)
    c.mark(empty)
    c.immediate(RAX, 0)
    c.jump(finish)
    host_tcp_finish(c, label, frame, failed, finish)


def host_tcp_close(c, label):
    frame = 40
    failed, finish = object(), object()
    c.function(label, frame)
    c.imm8(RCX, 7, -1)
    c.jump(failed, EQ)
    c.call_import(WINSOCK, "closesocket")
    c.regs(b"\x85", RAX, RAX, wide=False)
    c.jump(failed, NE)
    c.immediate(RAX, 0)
    c.jump(finish)
    host_tcp_finish(c, label, frame, failed, finish)


def host_heap(c, allocate, dispose):
    frame, argument = 40, 32
    referenced = {target for _, _, target in c.references}
    for label, flags in ((allocate, 8), (c.uninitialized_heap, 0)):
        if label is not None and label in referenced:
            c.function(label, frame)
            c.save(argument, RCX)
            c.call_import(MODULE, "GetProcessHeap")
            c.mov(RCX, RAX)
            c.immediate(RDX, flags)
            c.load(R8, argument)
            c.call_import(MODULE, "HeapAlloc")
            c.epilogue(frame)
            c.end_function(label, frame)

    done = object()
    c.function(dispose, frame)
    c.test(RCX)
    c.jump(done, EQ)
    c.save(argument, RCX)
    c.call_import(MODULE, "GetProcessHeap")
    c.mov(RCX, RAX)
    c.immediate(RDX, 0)
    c.load(R8, argument)
    c.call_import(MODULE, "HeapFree")
    c.mark(done)
    c.epilogue(frame)
    c.end_function(dispose, frame)

    if c.vector_reallocator is not None:
        frame, pointer, size = 56, 32, 40
        empty, done = object(), object()
        c.function(c.vector_reallocator, frame)
        c.save(pointer, RCX)
        c.save(size, RDX)
        c.call_import(MODULE, "GetProcessHeap")
        c.mov(RCX, RAX)
        c.immediate(RDX, 0)
        c.load(R8, pointer)
        c.load(R9, size)
        c.test(R8)
        c.jump(empty, EQ)
        c.call_import(MODULE, "HeapReAlloc")
        c.jump(done)
        c.mark(empty)
        c.mov(R8, R9)
        c.call_import(MODULE, "HeapAlloc")
        c.mark(done)
        c.epilogue(frame)
        c.end_function(c.vector_reallocator, frame)


def decode_hex_argument(c, label, *, utf16=True):
    """Replace a hex argument with its bytes, returning length or MAX."""
    next_char, digit, high, done, invalid = (object() for _ in range(5))
    c.mark(label)
    c.mov(RDX, RCX)  # Output stays behind the input cursor.
    c.immediate(R8, 0)
    c.immediate(R9, 1)  # No pending high nibble. A shifted nibble is a multiple of 16.
    c.mark(next_char)
    c.mem(b"\x0f\xb7" if utf16 else b"\x0f\xb6", RAX, RCX, 0, wide=False)
    c.test()
    c.jump(done, EQ)
    c.imm8(RCX, 0, 2 if utf16 else 1)
    c.imm8(RAX, 5, ord("0"))
    c.compare_immediate(RAX, 9)
    c.jump(digit, BELOW_EQ)
    c.imm8(RAX, 0, ord("0"))
    c.imm8(RAX, 1, 32)  # Fold ASCII uppercase to lowercase.
    c.imm8(RAX, 5, ord("a"))
    c.compare_immediate(RAX, 5)
    c.jump(invalid, ABOVE)
    c.imm8(RAX, 0, 10)
    c.mark(digit)
    c.compare_immediate(R9, 1)
    c.jump(high, EQ)
    c.regs(b"\x09", RAX, R9)
    c.mem(b"\x88", RAX, RDX, 0, wide=False)
    c.imm8(RDX, 0, 1)
    c.imm8(R8, 0, 1)
    c.immediate(R9, 1)
    c.jump(next_char)
    c.mark(high)
    c.regs(b"\xc1", RAX, 4)
    c.emit(b"\x04")  # Shift the first nibble left four bits.
    c.mov(R9, RAX)
    c.jump(next_char)
    c.mark(done)
    c.compare_immediate(R9, 1)
    c.jump(invalid, NE)
    c.mov(RAX, R8)
    c.emit(b"\xc3")
    c.mark(invalid)
    c.immediate(RAX, MAX)
    c.emit(b"\xc3")


def console_entry(c, arity, byte_params, main, exit_code=False):
    """Parse decimal u64 and hex byte-slice arguments for the native entry."""
    label, invalid, exit_process = object(), object(), object()
    decode_hex = object() if byte_params else None
    words = arity + len(byte_params)
    outgoing = max(5, words) * 8
    argv, count, result, handle, written, buffer = range(outgoing, outgoing + 48, 8)
    values = buffer + 24
    frame = align(values + words * 8 + 8, 16) - 8
    if frame >= 4096:
        raise H0Error("x64 entry point has too many command-line parameters")
    c.function(label, frame)
    c.call_import(MODULE, "GetCommandLineW")
    c.mov(RCX, RAX)
    c.mem(b"\x8d", RDX, RSP, count)
    c.call_import("SHELL32.dll", "CommandLineToArgvW")
    c.test()
    c.jump(invalid, EQ)
    c.save(argv)
    c.mem(b"\x8b", RAX, RSP, count, wide=False)
    c.immediate(RCX, arity + 1)
    c.compare(RAX, RCX)
    c.jump(invalid, NE)
    if len(byte_params) != arity:
        c.immediate(R11, 1844674407370955161)
    offset = values
    for i in range(arity):
        c.load(R10, argv)
        c.mem(b"\x8b", R10, R10, (i + 1) * 8)
        if i in byte_params:
            c.save(offset, R10)
            c.mov(RCX, R10)
            c.rel(b"\xe8", decode_hex)
            c.compare_immediate(RAX, -1)
            c.jump(invalid, EQ)
            c.save(offset + 8)
            offset += 16
            continue
        next_digit, multiply = object(), object()
        c.immediate(RAX, 0)
        c.mem(b"\x0f\xb7", RCX, R10, 0, wide=False)
        c.test(RCX)
        c.jump(invalid, EQ)
        c.mark(next_digit)
        c.imm8(RCX, 5, 48)
        c.imm8(RCX, 7, 9)
        c.jump(invalid, ABOVE)
        c.compare(RAX, R11)
        c.jump(invalid, ABOVE)
        c.jump(multiply, BELOW)
        c.imm8(RCX, 7, 5)
        c.jump(invalid, ABOVE)
        c.mark(multiply)
        c.regs(b"\x6b", RAX, RAX)
        c.emit(b"\x0a")
        c.regs(b"\x01", RAX, RCX)
        c.imm8(R10, 0, 2)
        c.mem(b"\x0f\xb7", RCX, R10, 0, wide=False)
        c.test(RCX)
        c.jump(next_digit, NE)
        c.save(offset)
        offset += 8
    for i in range(words):
        c.load(ARGUMENTS[i] if i < 4 else RAX, values + i * 8)
        if i >= 4:
            c.save(i * 8)
    c.rel(b"\xe8", main)
    if exit_code:
        c.immediate(RCX, 255)
        c.compare(RAX, RCX)
        valid_status = object()
        c.mov(RCX, RAX)
        c.jump(valid_status, BELOW_EQ)
        c.immediate(RCX, 1)
        c.mark(valid_status)
        c.jump(exit_process)
    else:
        print_result(c, result, handle, written, buffer)
        c.jump(exit_process)
    c.mark(invalid)
    c.immediate(RCX, 2)
    c.mark(exit_process)
    c.call_import(MODULE, "ExitProcess")
    c.emit(b"\x0f\x0b")
    c.end_function(label, frame)
    if decode_hex is not None:
        decode_hex_argument(c, decode_hex)
    return label


def print_result(c, result, handle, written, buffer):
    c.save(result)
    c.immediate(RCX, 0xfffffff5)  # STD_OUTPUT_HANDLE
    c.call_import(MODULE, "GetStdHandle")
    c.save(handle)
    c.load(RAX, result)
    c.mem(b"\x8d", R10, RSP, buffer + 20)
    c.mem(b"\xc6", 0, R10, 0, wide=False)
    c.emit(b"\n")
    c.immediate(RCX, 10)
    c.immediate(R8, 1)
    digit = object()
    c.mark(digit)
    c.regs(b"\x31", RDX, RDX, wide=False)
    c.regs(b"\xf7", RCX, 6)
    c.imm8(RDX, 0, 48)
    c.imm8(R10, 0, -1)
    c.mem(b"\x88", RDX, R10, 0, wide=False)
    c.imm8(R8, 0, 1)
    c.test()
    c.jump(digit, NE)
    c.load(RCX, handle)
    c.mov(RDX, R10)
    c.mem(b"\x8d", R9, RSP, written)
    c.immediate(RAX, 0)
    c.save(32)
    c.call_import(MODULE, "WriteFile")
    c.regs(b"\x85", RAX, RAX, wide=False)
    c.setcc(EQ)
    c.mov(RCX, RAX)


def emit_avx2_probe(c, label):
    """Return enabled XMM/YMM state bits on AVX2 hardware, or zero."""
    unavailable, checked = object(), object()
    saved = c.function(label, 0, (3,))
    c.regs(b"\x31", RAX, RAX, wide=False)
    c.emit(b"\x0f\xa2")  # CPUID: maximum basic leaf
    c.compare_immediate(RAX, 7)
    c.jump(unavailable, BELOW)
    c.immediate(RAX, 1)
    c.emit(b"\x0f\xa2")  # CPUID: OSXSAVE and AVX
    c.mask(RCX, 0x18000000)
    c.compare_immediate(RCX, 0x18000000)
    c.jump(unavailable, NE)
    c.immediate(RAX, 7)
    c.regs(b"\x31", RCX, RCX, wide=False)
    c.emit(b"\x0f\xa2")  # CPUID: AVX2
    c.test_immediate(3, 4, 1 << 5)
    c.jump(unavailable, EQ)
    c.regs(b"\x31", RCX, RCX, wide=False)
    c.emit(b"\x0f\x01\xd0")  # XGETBV: OS preserves both XMM and YMM
    c.mask(RAX, 6)
    c.jump(checked)
    c.mark(unavailable)
    c.regs(b"\x31", RAX, RAX, wide=False)
    c.mark(checked)
    c.epilogue(0, saved)
    c.end_function(label, 0, saved)


def windows_import(fn):
    if fn.kind != "extern" or windows_address_declaration(fn):
        return None
    match = WIN32_IMPORT.fullmatch(fn.args[0])
    if match:
        library, symbol = match.groups()
        return library.upper() + ".dll", symbol
    return None


def linux_import(fn, interpreter=None):
    if fn.kind != "extern":
        return None
    name = fn.args[0]
    if match := LINUX_LIBC_IMPORT.fullmatch(name):
        return linux_libc(interpreter), match[1]
    match = LINUX_IMPORT.fullmatch(name)
    if match:
        library, version, symbol = match.groups()
        return f"lib{library}.so.{version}", symbol
    return None


def linux_libc(interpreter):
    loader = (interpreter or "").rsplit("/", 1)[-1]
    return "libc.musl-x86_64.so.1" if loader == "ld-musl-x86_64.so.1" else "libc.so.6"


def windows_address_declaration(fn):
    name = fn.args[0]
    return fn.kind == "extern" and (name == WIN32_VIEWPTR or name.startswith(WIN32_PROC_PREFIX))


def windows_only(fn):
    return windows_address_declaration(fn) or windows_import(fn) is not None


def windows_addresses(functions):
    definitions = {fn.args[0]: fn for fn in functions if fn.kind == "fn"}
    addresses = {}
    for fn in functions:
        if not windows_address_declaration(fn):
            continue
        name, params, _ = fn.args
        if name == WIN32_VIEWPTR:
            if len(params) != 1 or fn.byte_params != (0,) or fn.mut_params:
                raise H0Error("win32_viewptr takes exactly one shared byte view")
            addresses[name] = None
        else:
            target = name[len(WIN32_PROC_PREFIX):]
            callback = definitions.get(target)
            if params:
                raise H0Error(f"Win32 callback address {name!r} takes no arguments")
            if callback is None or target == "main":
                raise H0Error(f"Win32 callback {target!r} requires a named H0 function")
            if callback.byte_params or callback.owns_signature or callback.tagged_signature:
                raise H0Error(f"Win32 callback {target!r} requires an untyped scalar signature")
            addresses[name] = target
    return addresses


def emit_windows_import(c, label, function, library, symbol):
    """Project H0 byte views to pointers and reuse the caller's Win64 frame."""
    c.mark(label)
    views = frozenset(function.byte_params)
    source = 0
    for target, _ in enumerate(function.args[1]):
        if source != target:
            register = ARGUMENTS[source] if source < len(ARGUMENTS) else RAX
            if register == RAX:
                c.load(RAX, 8 * (source + 1))
            if target < len(ARGUMENTS):
                c.mov(ARGUMENTS[target], register)
            else:
                c.save(8 * (target + 1), register)
        source += 1 + (target in views)
    c.call_import(library, symbol, tail=True)


def file_replace_runtime(functions, linux, freestanding):
    replacements = {fn.args[0]: fn for fn in functions if operation_name(fn) == FILE_REPLACE}
    if not replacements:
        return functions, set()
    if freestanding:
        raise H0Error("std/fs.replace requires a hosted x64 build")
    for fn in replacements.values():
        check_operation(fn, FILE_REPLACE)

    from pathlib import Path
    from h0_tape import Tape

    platform = "linux" if linux else "windows"
    source = Path(__file__).with_name("std") / f"fs-replace-{platform}.h0"
    runtime = Tape(source.read_text(encoding="utf-8"), source).parse()
    retained = {fn.args[0]: fn for fn in functions if fn.args[0] not in replacements}
    file_syscalls = set()
    for fn in runtime:
        name, params, body = fn.args
        if fn.kind == "fn":
            name, = replacements
            retained[name] = replace(fn, args=(name, params, body), internal=True)
            continue
        kernel_call = name.startswith("linux_fs__")
        if name in retained:
            existing = retained[name]
            if (kernel_call or existing.kind != "extern" or len(existing.args[1]) != len(params) or
                    existing.byte_params != fn.byte_params or existing.mut_params != fn.mut_params or
                    existing.owns_signature or existing.tagged_signature):
                raise H0Error(f"incompatible declaration {name!r} for std/fs.replace")
        else:
            retained[name] = fn
        if kernel_call:
            file_syscalls.add(name)
    return tuple(retained.values()), file_syscalls


def recursive_entry(functions):
    """Identify a call cycle reachable from the executable entry point."""
    calls = {fn.args[0]: {node.args[0] for node in nodes(fn.args[2]) if node.kind == "call"}
             for fn in functions if fn.kind == "fn"}
    visited = {"main"}
    active = {"main"}
    pending = [("main", iter(calls.get("main", ())))]
    while pending:
        name, children = pending[-1]
        target = next(children, None)
        if target is None:
            pending.pop()
            active.remove(name)
        elif target in active:
            return True
        elif target in calls and target not in visited:
            visited.add(target)
            active.add(target)
            pending.append((target, iter(calls[target])))
    return False


def emit_guarded_call(code, label, arity, callback):
    """Call checked code with only the payload view while the mutex word is held."""
    failed, retry, acquired = object(), object(), object()
    if callback is None:
        code.mark(label)
        code.compare_immediate(RDX, 8)
        code.jump(failed, BELOW)
        code.immediate(RAX, 0)
        code.emit(b"\xc3")
    else:
        words = arity + 1
        outgoing = max(4, words) * 8
        frame = ((outgoing + 15) & -16) + 8
        code.function(label, frame)
        code.compare_immediate(RDX, 8)
        code.jump(failed, BELOW)
        code.save(outgoing, RCX)
        for word in range(4, words):
            code.load(RAX, frame + (word + 1) * 8)
            code.save(word * 8)
        code.immediate(R10, 1)
        code.mark(retry)
        code.immediate(RAX, 0)
        code.emit(b"\xf0")
        code.mem(b"\x0f\xb1", R10, RCX, 0)  # lock cmpxchg [rcx],r10
        code.jump(acquired, EQ)
        code.emit(b"\xf3\x90")  # pause
        code.jump(retry)
        code.mark(acquired)
        code.imm8(RCX, 0, 8)
        code.imm8(RDX, 5, 8)
        code.rel(b"\xe8", callback)
        code.load(RDX, outgoing)
        code.mem(b"\xc7", 0, RDX, 0)
        code.emit(bytes(4))  # aligned release store on x64
        code.epilogue(frame)
    code.mark(failed)
    code.emit(b"\x0f\x0b")
    if callback is not None:
        code.end_function(label, frame)


def compile_image(functions, filename, library, freestanding=False, *, exit_code=False, linux=False,
                  windows_gui=False, elf_interpreter=None, opt="speed", stats=None):
    from h0_syntax import lower_builtin_types

    if windows_gui and (library or freestanding or linux):
        raise H0Error("Windows GUI builds require a hosted x64 PE executable")
    if elf_interpreter is not None and (not linux or not elf_interpreter.startswith("/")
                                        or "\0" in elf_interpreter or len(elf_interpreter.encode("utf-8")) >= 4096):
        raise H0Error("--elf-interpreter requires an absolute Linux loader path")
    functions, file_syscalls = file_replace_runtime(functions, linux, freestanding)

    def guard_error(message, _pos):
        raise H0Error(message)

    guards = guarded_callbacks(functions, guard_error)
    addresses = windows_addresses(functions)
    if addresses and (linux or freestanding):
        raise H0Error("Win32 addresses require a hosted x64 PE build")
    utf8_prefixes = set()
    functions = lower_builtin_types(functions, utf8_prefixes=utf8_prefixes, native_array_ranges=True,
                                    native_vector_growth=not linux)
    process_syscalls = ()
    if linux:
        from h0_linux_x64 import (DEFAULT_INTERPRETER, PROCESS_SYSCALLS, dynamic_elf_image, elf_image,
                                 elf_library, emit_file_syscall, emit_linux_export, emit_linux_import,
                                 emit_process_syscall, linux_entry, linux_heap, linux_host, linux_transfer)
        process_syscalls = PROCESS_SYSCALLS

    functions = lower_tail_recursion(functions)
    # The native UTF-8 emitter supplies the reserved suffix bodies.
    if opt != "size":
        functions = inline_borrowed_expressions(functions, reserved=utf8_prefixes)
    functions = fold_constants(inline_loop_calls(compact_private_calls(functions, max_nodes=24 if opt == "size" else 128)))
    functions = fuse_affix_strips(project_checked_word_reads(functions))
    if any(operation_name(fn) for fn in functions):
        functions = reachable_functions(functions)
        calls = {node.args[0] for fn in functions for node in nodes(fn.args[2]) if node.kind == "call"}
        functions = tuple(fn for fn in functions if not operation_name(fn) or fn.args[0] in calls)
    functions, searches = prepare_anchored_byte_searches(functions)
    functions, word_searches = prepare_word_lower_bounds(functions)
    reserved = utf8_prefixes.union(searches, word_searches)
    row_helpers = record_helpers(functions, reserved)
    requested = request_record_proofs(functions, reserved, row_helpers)
    loop_bounds = record_loop_bounds(functions, reserved=reserved, requested=requested)
    signatures = {}
    hosted = {}
    imported = {}
    entry = None
    owned = {fn.args[0] for fn in functions if fn.owner_result}
    paired = owned | {fn.args[0] for fn in functions if fn.tag_result}
    needs_heap = any(fn.owns_signature or any(node.kind == "alloc" for node in nodes(fn.args[2]))
                     or (linux and operation_name(fn) in {"file_open", "file_append", "file_update"}) for fn in functions)
    if freestanding and needs_heap:
        raise H0Error("x64 owned buffers require a PE image with process heap imports")
    heap = (object(), object()) if needs_heap else None
    for fn in functions:
        name, params, _ = fn.args
        operation = operation_name(fn)
        if operation:
            check_operation(fn, operation)
            if freestanding:
                raise H0Error(f"x64 host operation {operation!r} requires a PE image")
            hosted[name] = operation
        elif binding := windows_import(fn):
            if linux or freestanding:
                raise H0Error(f"Windows DLL import {name!r} requires a hosted x64 PE build")
            imported[name] = binding
        elif binding := linux_import(fn, elf_interpreter):
            if not linux or freestanding or library:
                raise H0Error(f"Linux library import {name!r} requires a hosted x64 ELF executable")
            imported[name] = binding
        elif fn.kind == "extern" and (name == PROTECT or name in guards):
            if freestanding:
                raise H0Error("mutex operations require a hosted x64 build")
        elif fn.kind == "extern" and name in process_syscalls:
            if library or freestanding:
                raise H0Error(f"{name!r} requires a hosted x64 ELF executable")
        elif fn.kind != "fn" and name not in addresses and name not in file_syscalls:
            raise H0Error(f"x64 backend cannot link external {name!r}")
        signatures[name] = len(params) + len(fn.byte_params) + len(fn.owner_params) + len(fn.tag_params)
        if name == "main":
            entry = fn
    if freestanding and entry is None:
        raise H0Error("freestanding x64 needs an unnamed entry at byte zero")
    if not (library or freestanding) and entry is None:
        raise H0Error("x64 executables require an unnamed entry")
    c = Code()
    labels = {name: object() for name in signatures}
    winsock_once, winsock_startup = object(), object()
    if freestanding:
        functions = (entry, *(fn for fn in functions if fn is not entry))
    transfers = {}
    fn_ends = {}
    fn_callees = {}
    fn_set = {fn.args[0] for fn in functions if fn.kind == "fn"}
    for fn in functions:
        name = fn.args[0]
        if name in addresses:
            c.mark(labels[name])
            if (target := addresses[name]) is None:
                c.mov(RAX, RCX)
            else:
                c.rel(b"\x48\x8d\x05", labels[target])
            c.emit(b"\xc3")
            continue
        if name in file_syscalls:
            emit_file_syscall(c, labels[name], fn)
            continue
        if name == PROTECT or name in guards:
            target = labels[guards[name]] if name in guards else None
            if name.startswith(PARALLEL_PREFIX):
                from h0_mutex_x64 import emit_parallel_mutex
                if linux and library:
                    raise H0Error("parallel mutex operations require a hosted Linux x64 executable")
                libc = linux_libc(elf_interpreter)
                thread_library = ("libpthread.so.0" if libc == "libc.so.6" else libc) if linux else None
                emit_parallel_mutex(c, labels[name], target, thread_library)
            else:
                emit_guarded_call(c, labels[name], len(fn.args[1]), target)
            continue
        if fn.kind == "extern" and name in process_syscalls:
            emit_process_syscall(c, labels[name], fn)
            continue
        if name in imported:
            emitter = emit_linux_import if linux else emit_windows_import
            emitter(c, labels[name], fn, *imported[name])
            continue
        if name not in hosted:
            fn_callees[name] = tuple(sorted({
                node.args[0] for node in nodes(fn.args[2])
                if node.kind == "call" and node.args[0] in fn_set
            }))
            lower = Lower(fn, c, signatures, labels.__getitem__, paired, owned, heap, windows_heap=not linux,
                          loop_bounds=loop_bounds, row_helpers=row_helpers)
            if name in utf8_prefixes:
                lower.compile_utf8_unchecked_suffix()
            elif name in searches:
                lower.compile_anchored_search(*searches[name][1:])
            elif name in word_searches:
                lower.compile_word_lower_bound()
            else:
                lower.compile()
            end_label = object()
            c.mark(end_label)
            fn_ends[name] = end_label
            continue
        operation = hosted[name]
        if linux:
            linux_host(c, labels[name], operation, transfers, heap)
        elif operation in {"tcp_listen", "tcp_connect"}:
            host_tcp_open(c, labels[name], winsock_once, winsock_startup, connecting=operation == "tcp_connect")
        elif operation == "tcp_port":
            host_tcp_port(c, labels[name])
        elif operation == "tcp_accept":
            host_tcp_accept(c, labels[name])
        elif operation in {"tcp_read", "tcp_write"}:
            host_tcp_transfer(c, labels[name], operation == "tcp_read")
        elif operation == "tcp_write_pair":
            host_tcp_write_pair(c, labels[name])
        elif operation == "tcp_close":
            host_tcp_close(c, labels[name])
        elif operation in {"file_open", "file_append", "file_update"}:
            host_open(c, labels[name], operation)
        elif operation == "file_close":
            host_close(c, labels[name])
        elif operation == "file_seek":
            host_file_seek(c, labels[name])
        elif operation in {"file_read_handle", "file_write_handle"}:
            reading = operation == "file_read_handle"
            c.mark(labels[name])
            c.jump(transfers.setdefault(reading, object()))
        else:
            reading = operation in {"get", "stdin"}
            transfer = None if operation.startswith("flush") else transfers.setdefault(reading, object())
            host_stream(c, labels[name], operation, transfer)
    for reading, label in transfers.items():
        (linux_transfer if linux else host_transfer)(c, label, reading)
    if winsock_once in c.zero_slots:
        host_tcp_startup(c, winsock_startup)
    if c.prefix_transfer is not None:
        label = c.prefix_transfer
        saved = c.function(label, 8, (RSI, RDI))
        c.mov(RDI, RCX)
        c.mov(RSI, R8)
        c.mov(RCX, R10)
        c.emit(b"\xf3\xa4")  # rep movsb
        c.epilogue(8, saved)
        c.end_function(label, 8, saved)
    if heap is not None:
        (linux_heap if linux else host_heap)(c, *heap)
    if c.avx2_probe is not None:
        emit_avx2_probe(c, c.avx2_probe)

    def record_stats(resolved_code):
        if stats is None:
            return
        by_start = {start: (frame, len(saved) * 8) for start, _, frame, saved, _ in c.functions}
        frames_out, sizes_out = {}, {}
        for fn in functions:
            name = fn.args[0]
            if name not in fn_ends:
                continue
            start = c.labels[labels[name]]
            end = c.labels[fn_ends[name]]
            frame, push_bytes = by_start.get(start, (0, 0))
            frames_out[name] = frame + push_bytes + 8  # +8 for CALL return address on x64
            sizes_out[name] = end - start
        stats.update(
            frames=frames_out,
            sizes=sizes_out,
            helpers={name: 0 for name in frames_out},
            callees={name: fn_callees.get(name, ()) for name in frames_out},
            exported=tuple(fn.args[0] for fn in functions
                           if fn.args[0] in frames_out
                           and not (fn.internal or fn.owns_signature or fn.tagged_signature)),
            total_code_bytes=len(resolved_code),
        )

    if freestanding:
        code = c.resolve()
        record_stats(code)
        return bytes(code)
    public = {}
    if library:
        public = {fn.args[0]: "h0_" + fn.args[0] for fn in functions
                  if fn.kind == "fn" and not (fn.internal or fn.owns_signature or fn.tagged_signature)}
    if linux:
        if library:
            exports = {name: object() for name in public.values()}
            for symbol, name in public.items():
                emit_linux_export(c, exports[name], labels[symbol], signatures[symbol])
            code = c.resolve()
            record_stats(code)
            return elf_library(code, {name: c.labels[label] for name, label in exports.items()})
        preserve_env = any(fn.kind == "extern" and fn.args[0] == "linux_process__exec" for fn in functions)
        launcher = linux_entry(c, len(entry.args[1]), entry.byte_params, labels["main"], exit_code,
                               dynamic=bool(c.imports), stack_errors=not c.imports and recursive_entry(functions),
                               preserve_env=preserve_env)
        code = c.resolve()
        record_stats(code)
        if c.imports:
            return dynamic_elf_image(code, c.labels[launcher], c.imports, elf_interpreter or DEFAULT_INTERPRETER)
        if elf_interpreter is not None:
            raise H0Error("--elf-interpreter requires a Linux library import")
        return elf_image(code, c.labels[launcher])
    entry_label = None if library else console_entry(
        c, len(entry.args[1]), entry.byte_params, labels["main"], exit_code or windows_gui)
    code = c.resolve()
    record_stats(code)
    exports = {name: c.labels[labels[symbol]] for symbol, name in public.items()}
    return image(code, c.functions, exports if library else {}, c.imports, c.labels.get(entry_label), library, filename,
                 zero_slots=c.zero_slots, windows_gui=windows_gui)
