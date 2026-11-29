"""Shared optimizations for source packing and native lowering."""

from collections import Counter, defaultdict
from dataclasses import replace
from itertools import groupby
from math import isqrt
import operator
from struct import unpack

from h0_float import FLOAT_BINARY, FLOAT_COMPARE
from h0_syntax import (ASSIGN, BIG_ENDIAN_LOADS, BULK, ELEMENT_LOADS, FIXED_INTEGERS, INTRINSICS, JUMPS, LOOPS, MAX, NARROW_OPERATIONS, SCALAR_INTRINSICS, SHARED_ARRAYS,
                       SIGNED_COMPARISONS, SIGNED_OPERATIONS, TEXT_PREDICATES, TYPED_TAGS, WIN32_PROC_PREFIX, WORD_LOADS, Node, always_returns, to_ir)


CONSTANT_BINARY = {
    "+": operator.add, "-": operator.sub, "*": operator.mul, "/": operator.floordiv,
    "%": operator.mod, "&": operator.and_, "|": operator.or_, "^": operator.xor,
    "<<": lambda a, b: a << (b & 63), ">>": lambda a, b: a >> (b & 63),
    "==": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le,
    ">": operator.gt, ">=": operator.ge, "&&": lambda a, b: bool(a and b), "||": lambda a, b: bool(a or b),
}
CONSTANT_UNARY = {"-": operator.neg, "~": operator.invert, "!": operator.not_}
COMPARISON_COMPLEMENTS = {"==": "!=", "!=": "==", "<": ">=", ">=": "<", ">": "<=", "<=": ">"}
BLOCK_FIELDS = {"fn": (2,), "if": (1, 2), "for": (2,), "while": (1,), "repeat": (1,),
                "split": (4,), "array_split": (4,), "record_edit": (4,), "record_window": (4,), "match": (3, 5)}


def initializes_buffer(statement, owner):
    """Prove a fresh buffer is fully written before it can be read or escape."""
    destinations = {owner}
    for part in nodes(statement):
        if part.kind == "split":
            destinations.update(part.args[2:4])

    def pure_integer(value):
        if value.kind == "num":
            return True
        if value.kind == "var":
            return value.args[0] not in destinations
        if value.kind == "un":
            return pure_integer(value.args[1])
        if value.kind == "bin":
            return value.args[0] not in {"/", "%"} and all(map(pure_integer, value.args[1:]))
        if value.kind == "len":
            return read_view(value.args[0])
        return (value.kind == "call" and value.args[0] in {"pop", "clz64", "ctz64", "rol", "sar"}
                and all(map(pure_integer, value.args[1])))

    def read_view(value):
        if value.kind == "bytes":
            return True
        if value.kind == "var":
            return value.args[0] not in destinations
        return (value.kind in {"slice", "tail"} and read_view(value.args[0])
                and all(map(pure_integer, value.args[1:])))

    def covers(part, destination):
        if part.kind == "fill":
            target, value = part.args
            return target == destination and pure_integer(value)
        if part.kind == "copy":
            target, source = part.args
            return target == destination and read_view(source)
        if part.kind == "split":
            target, pivot, left, right, body = part.args
            if target != destination or not pure_integer(pivot) or len(body) != 2:
                return False
            first, second = body
            return (covers(first, left) and covers(second, right)
                    or covers(first, right) and covers(second, left))
        if part.kind != "for":
            return False
        name, bound, body = part.args
        if (bound.kind != "len" or bound.args[0].kind != "var" or bound.args[0].args != (destination,)
                or len(body) != 1 or body[0].kind != "store"):
            return False
        target, index, value = body[0].args
        return target == destination and index.kind == "var" and index.args == (name,) and pure_integer(value)

    return covers(statement, owner)


def return_table(statements, start=0):
    """Recognize a terminal 0-based run of tests on the same register."""
    if start >= len(statements) or statements[-1].kind != "ret":
        return None
    selector = None
    arms = []

    def add(test, value):
        nonlocal selector
        match test:
            case Node("un", ("!", Node("var", (name,)))) if not arms:
                index = 0
            case Node("bin", ("==", Node("var", (name,)), Node("num", (index,)))):
                pass
            case Node("bin", ("==", Node("num", (index,)), Node("var", (name,)))):
                pass
            case _:
                return False
        if index != len(arms) or selector not in (None, name):
            return False
        selector = name
        arms.append(value)
        return True

    for i in range(start, len(statements) - 1):
        branch = statements[i]
        match branch:
            case Node("if", (test, (Node("ret", (value,)),), ())) if add(test, value):
                pass
            case _:
                return None
    fallback, = statements[-1].args
    while fallback.kind == "call" and fallback.args[0] == "select":
        test, value, other = fallback.args[1]
        if not add(test, value):
            break
        fallback = other
    return (selector, arms, fallback) if len(arms) >= 3 else None


def find_return_table(statements, minimum):
    if not statements or statements[-1].kind != "ret":
        return None
    end = len(statements) - 1
    tail, = statements[end].args
    selects = 0
    while tail.kind == "call" and tail.args[0] == "select":
        tail = tail.args[1][2]
        selects += 1
    first = end
    while first and statements[first - 1].kind == "if":
        first -= 1
    for start in range(first, min(end, end + selects - minimum) + 1):
        if (table := return_table(statements, start)) and len(table[1]) >= minimum:
            return start, table
    return None


def balance_dense_returns(functions):
    """Compile dense terminal dispatch as range tests after lowering scalar types."""
    def balance(block):
        if not (dispatch := find_return_table(block, 12)):
            return block
        start, (selector, arms, fallback) = dispatch
        pos = block[start].pos
        value = Node("var", (selector,), pos)

        def branch(operator, limit, body):
            condition = Node("bin", (operator, value, Node("num", (limit,), pos)), pos)
            return Node("if", (condition, body, ()), pos)

        def ret(result):
            return Node("ret", (result,), result.pos)

        def search(lo, hi):
            if hi - lo == 1:
                if hi == len(arms):
                    return branch("==", lo, (ret(arms[lo]),)), ret(fallback)
                return (ret(arms[lo]),)
            mid = (lo + hi) // 2
            return (branch("<", mid, search(lo, mid)), *search(mid, hi))

        # Keep the first arm cheap. Only the rightmost interval can
        # contain out-of-range selectors, so it checks the last key.
        return (*block[:start], branch("==", 0, (ret(arms[0]),)), *search(1, len(arms)))

    def rewrite(node):
        fields = BLOCK_FIELDS.get(node.kind, ())
        if not fields:
            return node
        args = list(node.args)
        for field in fields:
            args[field] = balance(tuple(map(rewrite, args[field])))
        return replace(node, args=tuple(args)) if tuple(args) != node.args else node

    return tuple(map(rewrite, functions))


def immediate_on_right(args):
    op, left, right = args
    if left.kind == "num" and right.kind != "num" and op in {"+", "*", "&", "|", "^", "==", "!="}:
        return op, right, left
    return args


def signed_comparison_operands(op, left, right):
    """Undo sign-bit bias when the target can compare signed values directly."""
    if op not in SIGNED_COMPARISONS:
        return None
    bias = 1 << 63

    def unbiased(value):
        if value.kind == "num":
            return replace(value, args=(value.args[0] ^ bias,))
        if value.kind == "bin":
            op, other, mask = immediate_on_right(value.args)
            if op == "^" and mask.kind == "num" and mask.args == (bias,):
                return other
        return None

    if left.kind == right.kind == "num":
        return None
    a, b = unbiased(left), unbiased(right)
    return (a, b) if a is not None and b is not None else None


def population_parity(node):
    """Return the operand of a population count observed only modulo two."""
    if node.kind != "bin" or node.args[0] != "&":
        return None
    _, value, mask = immediate_on_right(node.args)
    if mask.kind == "num" and mask.args == (1,) and value.kind == "call" and value.args[0] == "pop":
        return value.args[1][0]
    return None


def bit_field(node):
    """Recognize a right-aligned contiguous field in a u64 expression."""
    if node.kind != "bin":
        return None
    op, source, right = immediate_on_right(node.args)
    if right.kind != "num":
        return None
    value = right.args[0]
    if op == "&" and value and value & (value + 1) == 0:
        offset = 0
        if source.kind == "bin" and source.args[0] == ">>" and source.args[2].kind == "num":
            _, source, shift = source.args
            offset = shift.args[0] & 63
        return source, offset, min(value.bit_length(), 64 - offset)
    if op == ">>" and source.kind == "bin" and source.args[0] == "<<" and source.args[2].kind == "num":
        _, source, shift = source.args
        left, right_count = shift.args[0] & 63, value & 63
        if left <= right_count:
            return source, right_count - left, 64 - right_count
    return None


def bit_fields_as_shifts(functions):
    """Offer Tape a shift spelling for large masks and field extracts."""
    def visit(value):
        if isinstance(value, tuple):
            return tuple(map(visit, value))
        if not isinstance(value, Node):
            return value
        pos = value.pos
        if value.kind == "num":
            number, = value.args
            if 1 << 32 <= number < MAX and not number & (number + 1):
                return Node("bin", (">>", Node("num", (MAX,), pos),
                                    Node("num", (64 - number.bit_length(),), pos)), pos)
        if value.kind == "bin" and value.args[0] == "&" and (field := bit_field(value)):
            source, offset, width = field
            if offset and width >= 12:
                source = visit(source)
                left, right = 64 - offset - width, 64 - width
                if left:
                    source = Node("bin", ("<<", source, Node("num", (left,), pos)), pos)
                return Node("bin", (">>", source, Node("num", (right,), pos)), pos)
        return replace(value, args=visit(value.args))

    return visit(tuple(functions))


def power_of_two_products(functions):
    """Offer a wrapping shift as a Tape spelling for multiplication by a power of two."""

    def shift(right):
        if right.kind == "num":
            value, = right.args
            if value and value & (value - 1) == 0:
                return replace(right, args=(value.bit_length() - 1,))
        return None

    def visit(node):
        if isinstance(node, tuple):
            return tuple(map(visit, node))
        if not isinstance(node, Node):
            return node
        args = visit(node.args)
        if node.kind == "bin" and args[0] == "*":
            _, left, right = immediate_on_right(args)
            if amount := shift(right):
                args = "<<", left, amount
        elif node.kind == "set" and args[1] == "*=":
            name, _, right = args
            if amount := shift(right):
                args = name, "<<=", amount
        return node if args == node.args else replace(node, args=args)

    return visit(tuple(functions))


def sign_extension(args):
    shifted, right = args
    if shifted.kind != "bin" or shifted.args[0] != "<<" or right.kind != "num":
        return None
    _, source, left = shifted.args
    count = right.args[0] & 63
    if count and left.kind == "num" and (left.args[0] & 63) == count:
        return source, 64 - count
    return None


def byte_sum_target(statement, scope, view, index):
    target, op, rhs = statement.args
    if target not in scope or target == view:
        return None
    if op == "=" and rhs.kind == "bin" and rhs.args[0] == "+":
        left, right = rhs.args[1:]
        if left.kind == "var" and left.args == (target,):
            op, rhs = "+=", right
    if op == "+=" and rhs.kind == "load":
        data, offset = rhs.args
        if data.kind == offset.kind == "var" and data.args == (view,) and offset.args == (index,):
            return target
    return None


def byte_rotate_xor_pattern(statement, view, index, scalars):
    if statement.kind != "set":
        return None
    target, update, rhs = statement.args
    if update != "=" or target not in scalars:
        return None
    terms = []
    pending = [rhs]
    while pending and len(terms) + len(pending) <= 3:
        value = pending.pop()
        if value.kind == "bin" and value.args[0] == "^":
            pending.extend(value.args[1:])
        else:
            terms.append(value)
    if pending:
        return None
    rotate, byte, key = None, False, None
    for term in terms:
        match term:
            case Node("call", ("rol", (Node("var", (name,)), Node("num", (count,))))) if name == target and rotate is None:
                rotate = count & 63
            case Node("load", (Node("var", (source,)), Node("var", (offset,)))) if (source, offset) == (view, index) and not byte:
                byte = True
            case Node("num", _) if key is None:
                key = term
            case Node("var", (name,)) if key is None and name not in {target, index} and name in scalars:
                key = term
            case _:
                return None
    return (target, rotate, key) if rotate is not None and byte else None


def byte_predicate_pattern(statement, view, index, scalar_keys):
    match statement:
        case Node("if", (test, (Node("ret", (Node("num", (result,)),)),), ())) if result in (0, 1):
            pass
        case Node("if", (test, (Node("ret", (Node("variant", ("H", (Node("var", (name,)),))),)),), ())) if name == index:
            result = None
        case _:
            return None
    match test:
        case Node("bin", (op, left, right)) if op in {"==", "!="}:
            if right.kind == "load":
                left, right = right, left
            if right.kind == "num" and right.args[0] <= 255:
                value = right.args[0]
            elif right.kind == "var" and right.args[0] in scalar_keys:
                value = right.args[0]
            else:
                return None
        case Node("un", ("!", left)):
            op, value = "==", 0
        case _:
            op, value, left = "!=", 0, test
    match left:
        case Node("load", (Node("var", (source,)), Node("var", (offset,)))) if (source, offset) == (view, index):
            return value, op == "==", result
    return None


def checked_countdown(guard, test, body):
    """Find a byte index bounded by the guard and the first decrement."""
    match guard, test:
        case (Node("if", (Node("bin", (">", Node("var", (count,)),
                                            Node("len", (Node("var", (view,)),)))), exits, ())),
              Node("var", (name,))) if count == name and always_returns(exits):
            pass
        case _:
            return None
    if not body:
        return None
    match body[0]:
        case Node("set", (target, "-=", Node("num", (1,)))) if target == count:
            pass
        case Node("set", (target, "=", Node("bin", ("-", Node("var", (old,)), Node("num", (1,)))))) if target == old == count:
            pass
        case _:
            return None
    if any(node.kind == "set" and node.args[0] in (count, view) for node in nodes(body[1:])):
        return None
    if any(node.kind in {"store", "array_store", "record_store", *BULK} and node.args[0] == view
           and node.args[1].kind == "var" and node.args[1].args == (count,) for node in nodes(body[1:])):
        return view, count
    return None


def reverse_index(statement, bound, counter):
    match statement:
        case Node("set", (index, "=", Node("bin", ("-", Node("bin", ("-", end, Node("num", (1,)))),
                                                  Node("var", (ordinal,)))))):
            if (end.kind == bound.kind == "len" and end.args[0].kind == bound.args[0].kind == "var"
                    and end.args[0].args == bound.args[0].args and ordinal == counter and index != counter):
                return index
    return None


def byte_predicate_loop(args, scope, *, scalar_keys=()):
    index, end, body = args
    if end.kind != "len" or end.args[0].kind != "var":
        return None
    view, = end.args[0].args
    if len(body) == 1:
        if predicate := byte_predicate_pattern(body[0], view, index, scalar_keys):
            return view, predicate, False
    elif len(body) == 2:
        actual = reverse_index(body[0], end, index)
        if actual is not None and actual not in scope:
            predicate = byte_predicate_pattern(body[1], view, actual, scalar_keys)
            if predicate is not None and predicate[-1] is None:
                return view, predicate, True
    return None


def prepare_anchored_byte_searches(functions):
    """Recognize searches that check fixed preceding bytes at each anchor hit."""
    finders = set()
    candidates = []
    for fn in functions:
        name, params, body = fn.args
        if (fn.kind != "fn" or len(params) != 2 or fn.byte_params != (0,)
                or fn.mut_params or fn.owns_signature or fn.tag_result != "option" or fn.tag_params):
            continue
        view, key = params
        if not body or to_ir(body[-1]) != ["ret", ["variant", "J", []]]:
            continue
        if len(body) == 2 and body[0].kind == "for":
            if byte_predicate_loop(body[0].args, {}, scalar_keys=(key,)) == (view, (key, True, None), False):
                finders.add(name)
        elif len(body) == 3:
            candidates.append(fn)
    searches = {}
    for fn in candidates:
        if search := anchored_byte_search(fn, finders):
            searches[fn.args[0]] = search
    if searches:
        calls = {node.args[0] for fn in functions if fn.args[0] not in searches
                 for node in nodes(fn.args[2]) if node.kind == "call"}
        unused = {search[0] for search in searches.values()} - calls
        functions = tuple(fn for fn in functions if not fn.internal or fn.args[0] not in unused)
    return functions, searches


def anchored_byte_search(fn, finders):
    _, (view, index), (clamp, loop, _) = fn.args
    match clamp, loop:
        case (Node("if", (test, (Node("set", (dest, "=", Node("num", (minimum,)))),), ())),
              Node("while", (bound, (find, skip, check, advance)))) if dest == index and 0 < minimum <= 8:
            if (to_ir(test) != ["bin", "<", ["var", index], ["num", str(minimum)]]
                    or scan_bounds(bound, "<") != (index, view)
                    or to_ir(added_value(advance, index)) != ["num", "1"]):
                return None
        case _:
            return None
    match find, added_value(skip, index):
        case (Node("trybind", (hit, Node("call", (finder, (tail, Node("num", (anchor,))))))),
              Node("var", (offset,))) if finder in finders and hit == offset and anchor <= 255:
            if to_ir(tail) != ["tail", ["var", view], ["var", index]]:
                return None
        case _:
            return None
    match check:
        case Node("if", (test, (Node("ret", (result,)),), ())):
            if to_ir(result) != ["variant", "H", [["bin", "+", ["var", index], ["num", "1"]]]]:
                return None
        case _:
            return None
    checks = []
    for term in conjunctions(test):
        match term:
            case Node("bin", ("==", Node("load", (Node("var", (source,)),
                     Node("bin", ("-", Node("var", (cursor,)), Node("num", (distance,)))))),
                     Node("num", (value,)))) if (source, cursor) == (view, index) and 0 < distance <= minimum and value <= 255:
                checks.append((distance, value))
            case _:
                return None
    # These bytes are in bounds. A nearby non-anchor byte can reject a hit first.
    checks.sort(key=lambda check: (check[1] == anchor, check[0]))
    return finder, minimum, anchor, checks


def alternating_byte_pair(anchor, checks):
    if len(checks) != 3:
        return None
    preceding = dict(checks)
    other = preceding.get(1)
    if other is not None and other != anchor and preceding.get(2) == anchor and preceding.get(3) == other:
        return other
    return None


def conjunctions(test):
    if test.kind == "bin" and test.args[0] == "&&":
        yield from conjunctions(test.args[1])
        yield from conjunctions(test.args[2])
    else:
        yield test


def checked_decimal_parser(fn):
    """Match a read-only decimal u64 accumulator with the full overflow guard."""
    _, params, body = fn.args
    if (len(params) != 1 or fn.byte_params != (0,) or fn.mut_params
            or fn.owns_signature or fn.tag_result != "option" or fn.tag_params):
        return False
    match body:
        case (empty, Node("set", (total, "=", Node("num", (0,)))),
              Node("for", (index, bound, (Node("set", (digit, "=", load)), invalid, overflow, step))),
              result):
            view = ["var", params[0]]
            length = ["len", view]
            acc, c = ["var", total], ["var", digit]
            limit = ["num", str(MAX // 10)]
            missing = [["ret", ["variant", "J", []]]]
            return (
                to_ir(empty) == ["if", ["un", "!", length], missing, []]
                and to_ir(bound) == length
                and to_ir(load) == ["bin", "-", ["load", view, ["var", index]], ["num", "48"]]
                and to_ir(invalid) == ["if", ["bin", ">", c, ["num", "9"]], missing, []]
                and to_ir(overflow) == ["if", ["bin", "||", ["bin", ">", acc, limit],
                                            ["bin", "&&", ["bin", "==", acc, limit],
                                             ["bin", ">", c, ["num", str(MAX % 10)]]]], missing, []]
                and to_ir(step) == ["set", total, "=", ["bin", "+", ["bin", "*", acc, ["num", "10"]], c]]
                and to_ir(result) == ["ret", ["variant", "H", [acc]]]
            )
    return False


def checked_decimal_formatter(fn):
    """Match unsigned decimal output whose capacity is checked before any write."""
    _, params, body = fn.args
    if (fn.kind != "fn" or params != ("a", "b") or fn.byte_params != (0,) or fn.mut_params != (0,)
            or fn.owns_signature or fn.tagged_signature or len(body) != 8):
        return False

    def number(value):
        return ["num", str(value)]

    def binary(op, left, right):
        return ["bin", op, left, right]

    view, value, count, cursor = (["var", name] for name in "abcd")
    return to_ir(body) == [
        ["set", "c", "=", number(1)],
        ["set", "d", "=", value],
        ["while", binary(">=", cursor, number(100)),
         [["set", "d", "/=", number(100)], ["set", "c", "+=", number(2)]]],
        ["set", "c", "+=", binary(">=", cursor, number(10))],
        ["set", "d", "=", count],
        ["if", binary(">", cursor, ["len", view]), [["ret", number(0)]], []],
        ["while", cursor, [
            ["set", "d", "-=", number(1)],
            ["store", "a", cursor, binary("+", number(48), binary("%", value, number(10)))],
            ["set", "b", "/=", number(10)],
        ]],
        ["ret", count],
    ]


def total_index_bound(node):
    """Upper bound only for scalar expressions that can be discarded safely."""
    if node.kind == "num":
        return node.args[0]
    if node.kind == "var":
        return MAX
    if node.kind == "len" and node.args[0].kind == "var":
        return MAX
    if node.kind == "bin":
        op, left, right = node.args
        if field := bit_field(node):
            source, offset, width = field
            bound = total_index_bound(source)
            return None if bound is None else min(bound >> offset, (1 << width) - 1)
        if op == "&":
            a, b = total_index_bound(left), total_index_bound(right)
            if a is not None and b is not None:
                return min(a, b)
        if op == "+":
            a, b = total_index_bound(left), total_index_bound(right)
            if a is not None and b is not None:
                return min(MAX, a + b)
        if op in {"-", "|", "^"}:
            a, b = total_index_bound(left), total_index_bound(right)
            if a is not None and b is not None:
                return MAX if op == "-" else (1 << max(a, b).bit_length()) - 1
        if op == ">>" and right.kind == "num":
            a = total_index_bound(left)
            if a is not None:
                return a >> (right.args[0] & 63)
        if op == "%" and right.kind == "num" and right.args[0]:
            a = total_index_bound(left)
            if a is not None:
                return min(a, right.args[0] - 1)
    return None


def literal_read(view, index):
    """Return the length, a known byte if any, and whether bounds are proven."""
    if view.kind != "bytes":
        return None
    data, = view.args
    size = len(data) // 2
    if index.kind == "num" and index.args[0] < size:
        start = index.args[0] * 2
        return size, int(data[start:start + 2], 16), True
    byte = int(data[:2], 16) if size and data == data[:2] * size else None
    bound = total_index_bound(index)
    return size, byte, bound is not None and bound < size


def inline_static_array_reads(fn):
    """Expose immutable word tables used exclusively by element reads."""
    _, _, body = fn.args
    declarations = {stmt.args[0]: stmt.args[2] for stmt in body if stmt.kind == "set"
                    and stmt.args[1] == "=" and stmt.args[2].kind == "bytes"}
    if not declarations:
        return fn
    bindings = Counter(binding_names(fn))
    uses = Counter()
    reads = Counter()
    for part in nodes(body):
        if part.kind == "var" and part.args[0] in declarations:
            uses[part.args[0]] += 1
        elif part.kind == "call" and part.args[0] in ELEMENT_LOADS:
            view = part.args[1][0]
            if view.kind == "var" and view.args[0] in declarations:
                reads[view.args[0]] += 1
    literals = {name: value for name, value in declarations.items()
                if bindings[name] == 1 and uses[name] == reads[name] and reads[name]}
    if not literals:
        return fn

    def visit(value):
        if isinstance(value, tuple):
            return tuple(map(visit, value))
        if isinstance(value, Node):
            if value.kind == "var" and value.args[0] in literals:
                return literals[value.args[0]]
            return replace(value, args=visit(value.args))
        return value

    remaining = tuple(visit(stmt) for stmt in body if stmt.kind != "set" or stmt.args[0] not in literals)
    return replace(fn, args=(*fn.args[:2], remaining))


def pack_static_bytes(literals, *, share=True):
    """Lay out immutable byte literals, sharing full prefixes and suffixes."""
    decoded = {label: bytes.fromhex(label) for label in literals}
    values = tuple(dict.fromkeys(decoded.values()))
    parents = {}
    for suffix in (False, True) if share and len(values) > 1 else ():
        ordered = sorted((value[::-1] if suffix else value, value) for value in values)
        # Every extension of a prefix sorts together, with the prefix first.
        for (key, value), (next_key, longer) in zip(ordered, ordered[1:]):
            if next_key.startswith(key):
                parents.setdefault(value, (longer, len(longer) - len(value) if suffix else 0))

    spans = {}
    for value in sorted(values, key=len, reverse=True):
        if value in parents:
            parent, shift = parents[value]
            root, start = spans[parent]
            spans[value] = root, start + shift
        else:
            spans[value] = value, 0

    data = bytearray()
    roots = {}
    for value in values:
        if value not in parents:
            roots[value] = len(data)
            data.extend(value)
    offsets = {}
    for label, value in decoded.items():
        root, start = spans[value]
        offsets[label] = roots[root] + start
    return data, offsets


def literal_window(view):
    """Return the original data, byte offset, and length of a checked static window."""
    if view.kind == "bytes":
        data, = view.args
        return data, 0, len(data) // 2
    if view.kind not in {"slice", "tail"}:
        return None
    source, start, *end = view.args
    if start.kind != "num" or (end and end[0].kind != "num"):
        return None
    base = literal_window(source)
    if base is None:
        return None
    data, offset, size = base
    lower = start.args[0]
    upper = end[0].args[0] if end else size
    if lower <= upper <= size:
        return data, offset + lower, upper - lower
    return None


def byte_progression(item, data, pos):
    """Replace a proven in-range byte read by its affine formula when possible."""
    spacing = 1
    if item.kind == "bin" and item.args[0] == "&":
        _, _, mask = immediate_on_right(item.args)
        if mask.kind == "num" and mask.args[0]:
            spacing = mask.args[0] & -mask.args[0]
    sampled = data[::spacing]
    first = sampled[0]

    def number(value):
        return Node("num", (value,), pos)

    def binary(op, left, right):
        return Node("bin", (op, left, right), pos)

    if len(sampled) == 1:
        return number(first)
    step = sampled[1] - first
    if not step:
        return number(first) if sampled.count(first) == len(sampled) else None
    last = first + step * (len(sampled) - 1)
    straight = 0 <= last <= 255 and sampled == bytes(range(first, last + step, step))
    if not straight:
        step = (step + 128) % 256 - 128
        cycle = bytes((first + step * i) & 255 for i in range(min(len(sampled), 256)))
        if not sampled.startswith(cycle):
            return None
        if len(sampled) > len(cycle):
            cycles, tail = divmod(len(sampled), len(cycle))
            if sampled != cycle * cycles + cycle[:tail]:
                return None
    if step % spacing == 0:
        step //= spacing
    else:
        item = binary(">>", item, number(spacing.bit_length() - 1))
    scale = abs(step)
    if scale & (scale - 1) == 0:
        term = binary("<<", item, number(scale.bit_length() - 1)) if scale > 1 else item
    else:
        term = binary("*", number(scale), item)
    if step < 0:
        value = binary("-", number(first), term)
    else:
        value = binary("+", number(first), term) if first else term
    return value if straight else binary("&", value, number(255))


def byte_period(data, index):
    """Find a period that can use a mask or replace an existing remainder."""
    candidates = set()
    period = 2
    while period * 2 <= len(data):
        candidates.add(period)
        period *= 2
    if index.kind == "bin" and index.args[0] == "%":
        modulus = index.args[2]
        if modulus.kind == "num" and modulus.args[0] == len(data):
            for factor in range(2, isqrt(len(data)) + 1):
                if len(data) % factor == 0:
                    candidates.update((factor, len(data) // factor))
    for period in sorted(candidates):
        if data[:period] == data[period:period * 2] and data[period:] == data[:-period]:
            return period
    return None


def periodic_index(item, period):
    mask = period - 1
    power_of_two = period & mask == 0
    if item.kind == "bin":
        op, left, right = immediate_on_right(item.args)
        if right.kind == "num":
            value = right.args[0]
            if op == "%" and value and value % period == 0:
                item = left
            elif power_of_two and op == "&":
                item = left
                mask &= value
    op, limit = ("&", mask) if power_of_two else ("%", period)
    return Node("bin", (op, item, Node("num", (limit,), item.pos)), item.pos)


def observe_range(node):
    """Simplify scalar reads without rewriting views that escape the read."""
    if node.kind not in {"len", "load"}:
        return node
    view, *index = node.args
    while view.kind == "tail" and view.args[1].kind == "num" and view.args[1].args[0] == 0:
        view = view.args[0]

    def number(value):
        return Node("num", (value,), node.pos)

    if window := literal_window(view):
        data, offset, size = window
        if not index:
            return number(size)
        item, = index
        if item.kind == "num":
            if item.args[0] < size:
                at = (offset + item.args[0]) * 2
                return number(int(data[at:at + 2], 16))
        elif size:
            # A checked read sees only its own window. Keep the full window
            # for unknown indices, and drop unreachable bytes for proven ones.
            bound = total_index_bound(item)
            if bound == 0:
                return number(int(data[2 * offset:2 * offset + 2], 16))
            keep = size if bound is None else min(size, bound + 1)
            if bound is not None and bound < size:
                reachable = bytes.fromhex(data[2 * offset:2 * (offset + keep)])
                if formula := byte_progression(item, reachable, node.pos):
                    return formula
                if period := byte_period(reachable, item):
                    pattern = reachable[:period]
                    item = periodic_index(item, period)
                    if formula := byte_progression(item, pattern, node.pos):
                        return formula
                    literal = Node("bytes", (pattern.hex(),), view.pos)
                    return replace(node, args=(literal, item))
            if view.kind != "bytes" or keep < size:
                payload = data[2 * offset:2 * (offset + keep)]
                literal = Node("bytes", (payload,), view.pos)
                return replace(node, args=(literal, item))
    elif not index and view.kind in {"slice", "tail"}:
        source, start, *end = view.args
        if base := literal_window(source):
            size = base[2]
            if not end:
                bound = total_index_bound(start)
                if bound is not None and bound <= size:
                    return Node("bin", ("-", number(size), start), node.pos)
            elif start.kind == "num" and start.args[0] == 0:
                bound = total_index_bound(end[0])
                if bound is not None and bound <= size:
                    return end[0]
    return node if view is node.args[0] else replace(node, args=(view, *index))


def unsigned_power_division(op, divisor):
    if op in {"/", "%"} and divisor and divisor & (divisor - 1) == 0:
        return (">>", divisor.bit_length() - 1) if op == "/" else ("&", divisor - 1)
    return None


def quotient_comparison(node):
    """Compare an unsigned constant quotient by testing the dividend's threshold."""
    op, quotient, limit = node.args
    if quotient.kind == "num":
        quotient, limit = limit, quotient
        op = {"<": ">", "<=": ">=", ">": "<", ">=": "<="}.get(op, op)
    if limit.kind != "num" or quotient.kind != "bin" or quotient.args[0] != "/":
        return None
    _, numerator, divisor = quotient.args
    if divisor.kind != "num" or divisor.args[0] <= 1:
        return None
    stop, = limit.args
    if op in {"==", "!="}:
        if stop:
            return None
        stop = 1
        comparison = "<" if op == "==" else ">="
    else:
        stop += op in {"<=", ">"}
        comparison = "<" if op in {"<", "<="} else ">="
    threshold = divisor.args[0] * stop
    if 0 < threshold <= MAX:
        return replace(node, args=(comparison, numerator, Node("num", (threshold,), limit.pos)))
    # Even a constant answer must evaluate a checked load or other trapping dividend.
    zero = Node("num", (0,), node.pos)
    discarded = replace(node, args=("&", numerator, zero))
    truth = threshold > MAX if comparison == "<" else threshold == 0
    return replace(node, args=("|", discarded, Node("num", (1,), node.pos))) if truth else discarded


def constant_equality(node):
    """Solve equality against a constant through wrapping offsets and bit masks."""
    op, value, limit = immediate_on_right(node.args)
    if op not in {"==", "!="} or limit.kind != "num" or value.kind != "bin":
        return None
    expected, = limit.args
    care = MAX
    possible = True
    while value.kind == "bin":
        operation, left, right = immediate_on_right(value.args)
        # Carries into observed bits are independent of discarded high bits.
        low_bits = care & (care + 1) == 0
        if operation == "-" and left.kind == "num" and low_bits:
            expected, value = (left.args[0] - expected) & care, right
            continue
        if right.kind != "num":
            break
        constant, = right.args
        if operation == "^":
            expected ^= constant
        elif operation == "&":
            possible &= not (expected & care & ~constant)
            care &= constant
        elif operation == "|":
            possible &= not (~expected & care & constant)
            care &= ~constant
        elif low_bits and operation in {"+", "-"}:
            expected = (expected + (constant if operation == "-" else -constant)) & care
        else:
            break
        value = left

    if not possible or care == 0:
        if total_index_bound(value) is not None:
            return Node("num", (int(possible == (op == "==")),), node.pos)
        # A checked read or call must still execute when the comparison is constant.
        care, expected = 0, int(not possible)
    else:
        expected &= care
    if care != MAX:
        value = Node("bin", ("&", value, replace(limit, args=(care,))), value.pos)
    args = (op, value, replace(limit, args=(expected,)))
    return replace(node, args=args) if args != node.args else None


def range_index_accumulator(update, index):
    match update:
        case Node("set", (target, "+=", Node("var", (term,)))) if term == index and target != index:
            return target
        case Node("set", (target, "=", Node("bin", ("+", Node("var", (left,)), Node("var", (right,)))))) \
                if target != index and {left, right} == {target, index}:
            return target
    return None


def counted_index_sum(index, body, scalars):
    if len(body) == 1:
        target = range_index_accumulator(body[0], index)
        if target in scalars:
            return target
    return None


def invariant_scalar_update(index, body, scalars):
    if len(body) != 1 or body[0].kind != "set":
        return None
    target, op, value = body[0].args
    if target == index or target not in scalars:
        return None
    if op == "=" and value.kind == "bin":
        operator, left, right = value.args
        if operator in {"+", "^"} and right.kind == "var" and right.args == (target,):
            left, right = right, left
        if operator in {"+", "-", "^"} and left.kind == "var" and left.args == (target,):
            op, value = operator + "=", right
    if op not in {"+=", "-=", "^="}:
        return None
    allowed = scalars - {index, target}
    for node in nodes(value):
        if node.kind == "var" and node.args[0] in allowed:
            continue
        if node.kind == "call" and node.args[0] in INTRINSICS:
            continue
        if node.kind not in {"num", "bin", "un"}:
            return None
    return target, op[:-1], value


def square_sum_accumulator(index, body):
    """Find an accumulator updated only by the square of its loop index."""
    match body:
        case (Node("set", (target, "+=", term)),):
            pass
        case (Node("set", (target, "=", Node("bin", ("+", Node("var", (source,)), term)))),) if source == target:
            pass
        case (Node("set", (target, "=", Node("bin", ("+", term, Node("var", (source,)))))),) if source == target:
            pass
        case _:
            return None
    match term:
        case Node("bin", ("*", Node("var", (left,)), Node("var", (right,)))) if left == right == index != target:
            return target
    return None


def square_sum_entry(params, body):
    match body:
        case (Node("set", (target, "=", Node("num", (0,)))), Node("for", (index, limit, updates)),
              Node("ret", (Node("var", (result,)),))) if target == result and target not in params:
            if (square_sum_accumulator(index, updates) == target
                    and all(node.kind != "var" or node.args[0] in params for node in nodes(limit))):
                return limit
    return None


def range_index_sum(body):
    match body:
        case (Node("set", (acc, "=", Node("num", (0,)))), Node("for", (index, end, (update,))),
              Node("ret", (Node("var", (result,)),))) if acc == result:
            pass
        case _:
            return None
    if range_index_accumulator(update, index) != acc:
        return None
    bound = total_index_bound(end)
    operands = tuple(nodes(end))
    if bound is None or len(operands) > 8 or any(part.kind == "var" and part.args == (acc,) for part in operands):
        return None

    def bin_op(op, left, right):
        return Node("bin", (op, left, right), end.pos)

    one = Node("num", (1,), end.pos)
    previous = bin_op("-", end, one)
    if bound <= 1 << 32:
        if end.kind == "bin" and end.args[0] == "+":
            _, addend, increment = immediate_on_right(end.args)
            if increment.kind == "num" and increment.args == (1,):
                previous = addend
        return bin_op(">>", bin_op("*", end, previous), one)
    # Divide the even factor first, so the product may wrap without losing a bit.
    return bin_op("*", bin_op(">>", end, one), bin_op("|", previous, one))


def range_byte_fill(node):
    match node:
        case Node("for", (index, Node("len", (Node("var", (view,)),)),
                          (Node("store", (target, Node("var", (offset,)), value)),))) if (view, index) == (target, offset):
            if total_index_bound(value) is not None and not any(
                    part.kind == "var" and part.args == (index,) for part in nodes(value)):
                return Node("fill", (view, value), node.pos)
    return None


def little_endian_word_read(args):
    """Recognize an eight-byte scalar OR reduction independent of the accumulator."""
    index, end, body = args
    if end.kind != "num" or end.args != (8,) or len(body) != 1:
        return None
    match body[0]:
        case Node("set", (target, "|=", shifted)):
            pass
        case Node("set", (target, "=", Node("bin", ("|", Node("var", (previous,)), shifted)))) \
                if previous == target:
            pass
        case _:
            return None
    if target == index:
        return None
    match shifted:
        case Node("bin", ("<<",
                  Node("load", (Node("var", (view,)), Node("bin", ("+", Node("var", (start,)),
                                                                               Node("var", (offset,)))))),
                  (Node("bin", ("*", Node("var", (shift,)), Node("num", (8,)))) |
                   Node("bin", ("<<", Node("var", (shift,)), Node("num", (3,))))))) \
                if offset == shift == index and start not in {index, target}:
            return target, view, start
    return None


def word_index_guard(test, view, index):
    match test:
        case Node("bin", (">=", Node("var", (checked,)), Node("bin", (">>",
                  Node("len", (Node("var", (sized,)),)), Node("num", (3,)))))):
            return (sized, checked) == (view, index)
    return False


def checked_word_offset(setup, test, view, index, params):
    match setup, test:
        case ([Node("set", (start, "=", Node("bin", ("<<", Node("var", (scaled,)), Node("num", (3,))))))], _) \
                if scaled == index and start not in params and word_index_guard(test, view, index):
            return start, 3
        case ([], Node("bin", ("||",
                  Node("bin", ("<", Node("len", (Node("var", (sized,)),)), Node("num", (8,)))),
                  Node("bin", (">", Node("var", (checked,)), Node("bin", ("-",
                       Node("len", (Node("var", (remaining,)),)), Node("num", (8,))))))))) \
                if sized == remaining == view and checked == index:
            return index, 0
    return None


def checked_byte_view(fn):
    """Recognize a checked byte range returned as an optional view."""
    _, params, body = fn.args
    if (len(params) not in (2, 3) or fn.byte_params != (0,) or fn.mut_params
            or fn.owns_signature or fn.tag_params or fn.tag_result != "qV"):
        return None
    match body:
        case (Node("if", (guard, (miss,), ())), hit):
            pass
        case (Node("if", (guard, (miss,), (hit,))),):
            pass
        case _:
            return None
    if to_ir(miss) != ["ret", ["option_view"]]:
        return None
    view, start, *end = (["var", name] for name in params)
    length = ["len", view]
    if not end:
        expected = ["ret", ["option_view", ["tail", view, start]]]
        if to_ir(hit) == expected and to_ir(guard) == ["bin", ">", start, length]:
            return "tail"
        return None
    end, = end
    expected = ["ret", ["option_view", ["slice", view, start, end]]]
    ordered, bounded = ["bin", ">", start, end], ["bin", ">", end, length]
    if to_ir(hit) == expected and to_ir(guard) in (["bin", "||", ordered, bounded],
                                                  ["bin", "||", bounded, ordered]):
        return "slice"
    return None


def checked_word_read(fn):
    """Return the default and index shift of a fully checked word read."""
    _, params, body = fn.args
    if (len(params) not in (2, 3) or fn.byte_params != (0,) or fn.owns_signature
            or fn.tag_params or fn.tag_result not in ("", "option")):
        return None
    view, index, *defaults = params
    match body:
        case (Node("if", (test, (Node("ret", (miss,)),), ())),
              *setup,
              Node("set", (target, "=", Node("num", (0,)))),
              Node("for", args),
              Node("ret", (hit,))):
            offset = checked_word_offset(setup, test, view, index, params)
            if offset is None:
                return None
            start, index_shift = offset
            if target in (*params, start) or little_endian_word_read(args) != (target, view, start):
                return None
            if fn.tag_result:
                match hit, miss:
                    case (Node("variant", ("H", (Node("var", (result,)),))), Node("variant", ("J", ()))) \
                            if not defaults and result == target:
                        return miss, index_shift
            elif (hit.kind == "var" and hit.args == (target,)
                  and (miss.kind == "num" or miss.kind == "var" and miss.args == tuple(defaults))):
                return miss, index_shift
    return None


def prepare_word_lower_bounds(functions):
    """Find binary searches whose checked reads always have a whole word."""
    lengths, readers = set(), set()
    for fn in functions:
        name, params, body = fn.args
        if fn.kind != "fn" or fn.byte_params != (0,) or fn.mut_params or fn.owns_signature or fn.tag_params:
            continue
        if len(params) == 1 and not fn.tag_result and len(body) == 1:
            if to_ir(body) == [["ret", ["bin", ">>", ["len", ["var", params[0]]], ["num", "3"]]]]:
                lengths.add(name)
        elif fn.tag_result == "option" and (reader := checked_word_read(fn)) and reader[1] == 3:
            readers.add(name)

    def variable(slot):
        return ["var", slot]

    def binary(op, left, right):
        return ["bin", op, left, right]

    searches = set()
    replaced_calls = set()
    view, key, lo, hi, mid, word = map(variable, "abcdef")
    one = ["num", "1"]
    for fn in functions:
        name, params, body = fn.args
        if (fn.kind != "fn" or params != ("a", "b") or fn.byte_params != (0,) or fn.mut_params
                or fn.owns_signature or fn.tagged_signature or len(body) != 4):
            continue
        calls = [node.args[0] for node in nodes(body) if node.kind == "call"]
        if len(calls) != 2 or calls[0] not in lengths or calls[1] not in readers:
            continue
        size, read = calls
        expected = [
            ["set", "c", "=", ["num", "0"]],
            ["set", "d", "=", ["call", size, [view]]],
            ["while", binary("<", lo, hi), [
                ["set", "e", "=", binary("+", lo, binary(">>", binary("-", hi, lo), one))],
                ["match", "option", ["call", read, [view, mid]], "f", [
                    ["if", binary("<", word, key),
                     [["set", "c", "=", binary("+", mid, one)]], [["set", "d", "=", mid]]]
                ], "", [["ret", lo]]],
            ]],
            ["ret", lo],
        ]
        # lo <= hi <= len(view) / 8, so the midpoint and all eight bytes fit.
        if to_ir(body) == expected:
            searches.add(name)
            replaced_calls.update(calls)
    if searches:
        live_calls = {node.args[0] for fn in functions if fn.args[0] not in searches
                      for node in nodes(fn.args[2]) if node.kind == "call"}
        unused = replaced_calls - live_calls
        functions = tuple(fn for fn in functions if not fn.internal or fn.args[0] not in unused)
    return functions, searches


def project_checked_word_reads(functions):
    """Fold a direct Option projection into its checked word reader."""
    functions = tuple(functions)
    readers = {fn.args[0]: fn for fn in functions if fn.tag_result == "option" and checked_word_read(fn)}
    if not readers:
        return functions

    def project(fn):
        name, params, body = fn.args
        if (fn.kind != "fn" or fn.byte_params != (0,) or fn.owns_signature or fn.tagged_signature
                or len(params) not in (2, 3)):
            return fn
        view, index, *defaults = params
        match body:
            case (Node("match", ("option", Node("call", (target, (Node("var", (a,)), Node("var", (b,))))),
                  bound, (Node("ret", (Node("var", (result,)),)),), _, (Node("ret", (miss,)),))),) \
                    if (a, b) == (view, index) and result == bound and target in readers:
                if miss.kind != "num" and (miss.kind != "var" or miss.args != tuple(defaults)):
                    return fn
                reader = readers[target]
                _, reader_params, (guard, *steps, finish) = reader.args
                if defaults:
                    used = bindings(reader)
                    default = "__h0_word_default"
                    while default in used:
                        default += "_"
                    reader_params = (*reader_params, default)
                    if miss.kind == "var":
                        miss = replace(miss, args=(default,))
                test, (failure,), empty = guard.args
                guard = replace(guard, args=(test, (replace(failure, args=(miss,)),), empty))
                _, payload = finish.args[0].args
                finish = replace(finish, args=payload)
                return replace(fn, args=(name, reader_params, (guard, *steps, finish)))
        return fn

    rewritten = tuple(map(project, functions))
    return reachable_functions(rewritten) if rewritten != functions else functions


def checked_word_store(fn):
    """Recognize all eight stores behind a complete word-index or byte-offset check."""
    _, params, body = fn.args
    if (len(params) != 3 or fn.byte_params != (0,) or fn.mut_params != (0,)
            or fn.tagged_signature or fn.owns_signature):
        return None
    view, index, value = params
    match body:
        case (Node("if", (test, (Node("ret", (Node("num", (0,)),)),), ())),
              *setup, Node("for", (lane, Node("num", (8,)), (store,))) as loop,
              Node("ret", (Node("num", (1,)),))):
            pass
        case _:
            return None

    offset = checked_word_offset(setup, test, view, index, params)
    if offset is None:
        return None
    start, index_shift = offset

    match store:
        case Node("store", (destination,
                  Node("bin", ("+", Node("var", (offset,)), Node("var", (addend,)))),
                  Node("bin", (">>", Node("var", (payload,)),
                      (Node("bin", ("*", Node("var", (shift,)), Node("num", (8,)))) |
                       Node("bin", ("<<", Node("var", (shift,)), Node("num", (3,))))))))) \
                if destination == view and offset == start and addend == shift == lane and payload == value:
            return loop.args, view, start, value, index_shift
    return None


def range_count(index, end, pos):
    if end.kind in {"num", "var"} or end.kind == "len" and end.args[0].kind == "var":
        return end
    return Node("var", (index,), pos)


def scoped_range_update(count, end, update):
    if count is end:
        return update
    # The original range index is a fresh name and does not escape this block.
    pos = update.pos
    bind = Node("set", (count.args[0], "=", end), pos)
    return Node("if", (Node("num", (1,), pos), (bind, update), ()), pos)


def repeated_shift(index, end, target, op, step, pos):
    if op == "*=":
        if not step or step & (step - 1):
            return None
        op, step = "<<=", step.bit_length() - 1
    step &= 63
    if not step:
        return Node("do", (end,), pos)

    def number(value):
        return Node("num", (value,), pos)

    value = Node("var", (target,), pos)
    limit = 63 // step
    if end.kind == "num":
        count = end.args[0]
        result = (number(0) if count > limit else
                  Node("bin", (op[:-1], value, number(count * step)), pos))
        return Node("set", (target, "=", result), pos)

    bound = total_index_bound(end)
    needs_limit = bound is None or bound > limit
    count = range_count(index, end, pos) if needs_limit else end
    amount = count if step == 1 else Node("bin", ("*", count, number(step)), pos)
    result = Node("bin", (op[:-1], value, amount), pos)
    if needs_limit:
        exceeds = Node("bin", (">", count, number(limit)), pos)
        result = Node("call", ("select", (exceeds, number(0), result)), pos)
    update = Node("set", (target, "=", result), pos)
    return scoped_range_update(count, end, update)


def stable_scalar_operand(value, excluded):
    return all(part.kind in {"num", "bin", "un", "len"}
               or part.kind == "var" and part.args[0] not in excluded
               or part.kind == "call" and part.args[0] in INTRINSICS for part in nodes(value))


def rotation_operands(op, first, second):
    """Recognize two wrapping shifts implementing one rotation."""
    if op not in {"|", "^", "+"} or first.kind != "bin" or second.kind != "bin":
        return None
    if first.args[0] == ">>":
        first, second = second, first
    if first.args[0] != "<<" or second.args[0] != ">>":
        return None
    value, count = first.args[1:]
    repeated, complement = second.args[1:]
    if to_ir(value) != to_ir(repeated) or not stable_scalar_operand(value, ()):
        return None

    def without_mask(amount):
        while amount.kind == "bin" and amount.args[0] == "&":
            _, source, mask = immediate_on_right(amount.args)
            if mask.kind != "num" or mask.args[0] & 63 != 63:
                break
            amount = source
        return amount

    def opposite_count(amount, inverse):
        if inverse.kind == "un" and inverse.args[0] == "-":
            return to_ir(amount) == to_ir(without_mask(inverse.args[1]))
        if inverse.kind == "bin" and inverse.args[0] == "-":
            _, base, source = inverse.args
            return (base.kind == "num" and (base.args[0] & 63) == 0
                    and to_ir(amount) == to_ir(without_mask(source)))
        return False

    count, complement = map(without_mask, (count, complement))
    if count.kind == complement.kind == "num":
        distance = count.args[0] & 63
        if distance and (complement.args[0] & 63) == 64 - distance:
            return value, replace(count, args=(distance,))
    elif op == "|" and stable_scalar_operand(count, ()):
        # OR is idempotent if both shifts wrap to zero. XOR and addition are not.
        if opposite_count(count, complement) or opposite_count(complement, count):
            return value, count
    return None


def unsigned_division_operands(left, right, excluded=()):
    if left.kind != "bin" or right.kind != "bin" or {left.args[0], right.args[0]} != {"/", "%"}:
        return None
    operands = left.args[1:]
    if (all(stable_scalar_operand(operand, excluded) for operand in operands)
            and to_ir(operands) == to_ir(right.args[1:])):
        return operands
    return None


def bitwise_divmod_return(params, body):
    """Find a bitwise return using the quotient and remainder of the same operands."""
    changed = ()
    match body:
        case (Node("ret", (Node("bin", (op, first, second)) as value,)),):
            pass
        case (Node("set", (a, "=", first)), Node("set", (b, "=", second)),
              Node("ret", (Node("bin", (op, Node("var", (left,)), Node("var", (right,)))) as result,))):
            if a == b or {a, b} != {left, right} or a in params or b in params:
                return None
            changed = (a,)
            value = replace(result, args=(op, first, second))
        case _:
            return None
    if op in {"&", "|", "^"} and (operands := unsigned_division_operands(first, second, changed)):
        return value, operands
    return None


def stored_remainder_and_quotient(value, following):
    """Find a scalar remainder byte followed by assignment of the same quotient."""
    bias = 0
    if value.kind == "bin" and value.args[0] == "+":
        _, value, add = immediate_on_right(value.args)
        if add.kind != "num":
            return None
        bias = add.args[0] & 255
    match value:
        case Node("bin", ("%", Node("var", (source,)) as numerator, Node("num", (constant,)))):
            if not constant or not constant & (constant - 1):
                return None
        case _:
            return None
    if following.kind != "set":
        return None
    target, op, quotient = following.args
    if op == "/=":
        if target != source or quotient.kind != "num" or quotient.args != (constant,):
            return None
        quotient = Node("bin", ("/", numerator, quotient), following.pos)
    elif op != "=" or not unsigned_division_operands(value, quotient):
        return None
    return numerator, constant, bias, target, quotient


def repeated_masked_accumulation(index, end, target, value, pos):
    if value.kind != "bin" or value.args[0] != "&":
        return None
    _, term, mask = immediate_on_right(value.args)
    if mask.kind != "num" or mask.args[0] & (mask.args[0] + 1) or term.kind != "bin":
        return None
    op, seed, operand = term.args
    if op in {"+", "^"} and operand.kind == "var" and operand.args == (target,):
        seed, operand = operand, seed
    if (op not in {"+", "-", "^"} or seed.kind != "var" or seed.args != (target,)
            or not stable_scalar_operand(operand, {index, target})):
        return None

    count = range_count(index, end, pos)
    if op == "^":
        odd = Node("bin", ("&", count, Node("num", (1,), pos)), pos)
        bits = Node("un", ("-", odd), pos)
        delta = Node("bin", ("&", operand, bits), pos)
    else:
        delta = Node("bin", ("*", count, operand), pos)
    merged = Node("bin", (op, seed, delta), pos)
    masked = Node("bin", ("&", merged, mask), pos)
    # A zero count does not mask the seed or evaluate the operand.
    result = Node("call", ("select", (count, masked, seed)), pos)
    return scoped_range_update(count, end, Node("set", (target, "=", result), pos))


def prefix_xor_value(count, pos):
    one = Node("num", (1,), pos)
    odd = Node("bin", ("&", count, one), pos)
    odd_mask = Node("un", ("-", odd), pos)
    previous = Node("bin", ("-", count, one), pos)
    upper = Node("bin", ("&", previous, odd_mask), pos)
    half = Node("bin", (">>", count, one), pos)
    low = Node("bin", ("&", half, one), pos)
    # The XOR of each complete group of four is zero.
    return Node("bin", ("|", upper, low), pos)


def prefix_xor_count(value):
    match value:
        case Node("bin", ("|", _, Node("bin", ("&", Node("bin", (">>", count, _)), _)))):
            # Only combine repeated reads with no effects or traps.
            if count.kind == "var" or count.kind == "len" and count.args[0].kind == "var":
                if to_ir(value) == to_ir(prefix_xor_value(count, value.pos)):
                    return count
    return None


def prefix_xor_argument(value, params):
    count = prefix_xor_count(value)
    if count is not None and count.kind == "var" and count.args[0] in params:
        return params.index(count.args[0])
    return None


def range_index_xor(index, end, target, pos):
    count = range_count(index, end, pos)
    delta = prefix_xor_value(count, pos)
    update = Node("set", (target, "^=", delta), pos)
    return scoped_range_update(count, end, update)


def repeated_accumulation(node):
    index, end, body = node.args
    if len(body) != 1 or body[0].kind != "set":
        return None
    target, op, value = body[0].args
    if target == index:
        return None
    if op == "=" and value.kind == "bin":
        if masked := repeated_masked_accumulation(index, end, target, value, node.pos):
            return masked
        binary, left, right = value.args
        if binary in {"+", "*", "^", "&", "|"} and right.kind == "var" and right.args == (target,):
            left, right = right, left
        if left.kind == "var" and left.args == (target,):
            op, value = binary + "=", right
    if op in {"<<=", ">>=", "*="} and value.kind == "num":
        return repeated_shift(index, end, target, op, value.args[0], node.pos)
    if op == "^=" and value.kind == "var" and value.args == (index,):
        return range_index_xor(index, end, target, node.pos)
    idempotent = op in {"&=", "|="}
    if not idempotent and (op not in {"+=", "-=", "^="} or total_index_bound(value) is None):
        return None
    pos = node.pos
    if idempotent:
        if not stable_scalar_operand(value, {index, target}):
            return None
        # An empty range must skip the mask, which may trap.
        update = replace(body[0], args=(target, op, value))
        return Node("if", (end, (update,), ()), pos)
    if any(part.kind == "var" and part.args[0] in {index, target} for part in nodes(value)):
        return None
    if op == "^=":
        odd = Node("bin", ("&", end, Node("num", (1,), pos)), pos)
        delta = Node("call", ("select", (odd, value, Node("num", (0,), pos))), pos)
    else:
        delta = Node("bin", ("*", end, value), pos)
    return Node("set", (target, op, delta), pos)


def returned_masked_product(value, name, seed):
    match value:
        case Node("call", ("select", (count, Node("bin", ("&", total, Node("num", (mask,)) as limit)),
                                     Node("var", (unchanged,))))):
            if unchanged != name or seed.args[0] & mask != seed.args[0]:
                return None
        case _:
            return None
    match total:
        case Node("bin", ("+" | "-", Node("var", (initial,)), Node("bin", ("*", factor, operand)) as product)):
            if (initial != name or to_ir(count) != to_ir(factor)
                    or total_index_bound(count) is None or total_index_bound(operand) is None
                    or any(part.kind == "var" and part.args == (name,) for part in nodes(product))):
                return None
            merged = product if total.args[0] == "+" and seed.args == (0,) else replace(
                total, args=(total.args[0], seed, product))
            return Node("bin", ("&", merged, limit), value.pos)
    return None


def returned_accumulation(body):
    match body:
        case (Node("set", (name, "=", value)), Node("ret", (Node("var", (result,)),))) if name == result:
            match value:
                case Node("bin", ("<<" | ">>", _, _)) | Node(
                        "call", ("select", (_, Node("num", (0,)), Node("bin", ("<<" | ">>", _, _))))):
                    return value
                case Node("call", ("select", (_, Node("bin", ("&", _, Node("num", _))), Node("var", _)))):
                    return value
        case (Node("set", (name, "=", seed)), Node("set", (target, op, delta)),
              Node("ret", (Node("var", (result,)),))) if name == target == result:
            if op == "=" and seed.kind == "num":
                return returned_masked_product(delta, name, seed)
            if (seed.kind in {"num", "var"} and op in {"+=", "-=", "^="}
                    and not any(part.kind == "var" and part.args == (name,) for part in nodes(delta))):
                if seed.kind == "num" and seed.args == (0,) and op in {"+=", "^="}:
                    return delta
                return Node("bin", (op[:-1], seed, delta), delta.pos)
        case (Node("set", (name, "=", seed)),
              Node("if", (test, (Node("set", (target, op, mask)),), ())),
              Node("ret", (Node("var", (result,)),))) if name == target == result:
            if (seed.kind in {"num", "var"} and op in {"&=", "|="}
                    and not any(part.kind == "var" and part.args == (name,) for part in nodes((test, mask)))):
                identity = MAX if op == "&=" else 0
                update = mask if seed.kind == "num" and seed.args == (identity,) else (
                    Node("bin", (op[:-1], seed, mask), mask.pos))
                return Node("call", ("select", (test, update, seed)), test.pos)
    return None


def min_selection_operands(bound):
    """Match the conditional form of a minimum before proving operands stable."""
    match bound:
        case Node("call", ("select", (Node("bin", (op, left, right)), yes, no))) if op in {"<", "<=", ">", ">="}:
            smaller, larger = (left, right) if op in {"<", "<="} else (right, left)
            if to_ir(yes) == to_ir(smaller) and to_ir(no) == to_ir(larger):
                return left, right
    return None


def loop_length_views(bound, element_shift=0):
    def view(node):
        if element_shift:
            match node:
                case Node("bin", (">>", length, Node("num", (shift,)))) if shift == element_shift:
                    node = length
                case Node("bin", ("/", length, Node("num", (stride,)))) if stride == 1 << element_shift:
                    node = length
                case _:
                    return None
        match node:
            case Node("len", (Node("var", (name,)),)):
                return name
        return None

    if (direct := view(bound)) is not None:
        return (direct,)
    if operands := min_selection_operands(bound):
        views = {}
        for term in operands:
            if (name := view(term)) is not None:
                views[name] = None
            elif total_index_bound(term) is None:
                return ()
        return tuple(views)
    return ()


def byte_update_loop(args):
    match args:
        case (index, end, (Node("store", (target, Node("var", (offset,)), value)),)) \
                if index == offset and target in loop_length_views(end):
            def reads_target(element):
                match element:
                    case Node("load", (Node("var", (source,)), Node("var", (position,)))):
                        return (source, position) == (target, index)
                return False

            if reads_target(value):
                return target, "|", Node("num", (0,), value.pos)
            if value.kind != "bin" or value.args[0] not in {"+", "-", "&", "^", "|"}:
                return None
            op, left, right = value.args
            operands = ((left, right),) if op == "-" else ((left, right), (right, left))
            for element, key in operands:
                if reads_target(element) and total_index_bound(key) is not None and not any(
                    part.kind == "var" and part.args == (index,) for part in nodes(key)
                ):
                    if op == "-":
                        zero = Node("num", (0,), key.pos)
                        return target, "+", Node("bin", ("-", zero, key), key.pos)
                    return target, op, key
    return None


def borrowed_byte_update(fn):
    _, params, body = fn.args
    if (len(params) > 3 or fn.byte_params != (0,) or fn.mut_params != (0,)
            or fn.tagged_signature or fn.owns_signature or len(body) != 2
            or body[0].kind != "for" or body[1].kind != "ret"):
        return None
    update = byte_update_loop(body[0].args)
    if update is None or update[0] != params[0]:
        return None
    _, op, key = update
    end = body[0].args[1]
    limit = None
    if end.kind != "len":
        terms = min_selection_operands(end) or ()
        cap = next((term for term in terms if term.kind != "len"), None)
        if cap is None:
            return None
        if cap.kind == "var" and cap.args[0] in params[1:]:
            limit = ("arg", params.index(cap.args[0]))
        elif cap.kind == "num" and 0 < cap.args[0] <= 16:
            limit = cap.args[0]
        else:
            return None
    match key:
        case Node("num", (value,)):
            key = value & 255
        case Node("var", (name,)) if name in params[1:]:
            key = ("arg", params.index(name))
        case Node("bin", ("-", Node("num", (0,)), Node("var", (name,)))) if name in params[1:]:
            key = ("neg", params.index(name))
        case Node("bin", ("-", Node("num", (0,)), Node("num", (value,)))):
            key = -value & 255
        case _:
            return None
    result, = body[1].args
    match result:
        case Node("num", (value,)):
            return op, limit, key, value
        case Node("len", (Node("var", (name,)),)) if name == params[0]:
            return op, limit, key, "len"
        case Node("var", (name,)) if name in params[1:]:
            return op, limit, key, ("arg", params.index(name))
    if limit is not None and to_ir(result) == to_ir(end):
        return op, limit, key, "count"
    return None


def constant_overwrite_loop(fn):
    """Fold a checked range whose iterations have no effects and yield one value."""
    if fn.mut_params or fn.owns_signature or fn.tagged_signature:
        return fn
    name, params, statements = fn.args
    views = {params[i] for i in fn.byte_params}
    scalars = set(params) - views
    match statements:
        case (Node("for", (index, bound, body)), Node("ret", (Node("var", (result,)),)) as ret):
            pass
        case (Node("set", (counter, "=", Node("num", (0,)))),
              Node("while", (Node("bin", ("<", Node("var", (index,)), bound)), body)),
              Node("ret", (Node("var", (result,)),)) as ret) if counter == index and counter != result:
            match body:
                case (*body, Node("set", (advanced, "+=", Node("num", (1,))))) if advanced == counter:
                    pass
                case _:
                    return fn
        case _:
            return fn
    if result not in scalars or index in views:
        return fn
    if any(part.kind == "var" and part.args[0] not in views for part in nodes(bound)):
        return fn
    checked = {width: views.intersection(loop_length_views(bound, width.bit_length() - 1))
               for width in (1, 2, 4, 8)}
    if not any(checked.values()):
        return fn
    # None means the expression may have an effect or trap. An empty set
    # means a total expression whose value can be any u64.
    unknown = frozenset()
    boolean = frozenset({0, 1})
    known = dict.fromkeys(scalars | {index}, unknown)

    def limit(values):
        return values if len(values) <= 8 else unknown

    def load(view, offset, width, scaled=False):
        if view.kind != "var" or view.args[0] not in checked[width]:
            return None
        if width != 1 and not scaled:
            match offset:
                case Node("bin", ("<<", candidate, Node("num", (shift,)))) if shift == width.bit_length() - 1:
                    offset = candidate
                case _:
                    return None
        return unknown if offset.kind == "var" and offset.args == (index,) else None

    def value_of(value):
        if value.element_type:
            return None
        match value:
            case Node("num", (integer,)):
                return frozenset({integer})
            case Node("var", (variable,)):
                return known.get(variable)
            case Node("load", (view, offset)):
                return load(view, offset, 1)
            case Node("call", (kind, (view, offset))) if kind in WORD_LOADS:
                return load(view, offset, WORD_LOADS[kind])
            case Node("call", (kind, (view, offset))) if kind in ELEMENT_LOADS:
                return load(view, offset, ELEMENT_LOADS[kind], scaled=True)
            case Node("call", ("select", (test, yes, no))):
                condition = value_of(test)
                if condition is None:
                    return None
                if condition and 0 not in condition:
                    return value_of(yes)
                if condition == {0}:
                    return value_of(no)
                a, b = value_of(yes), value_of(no)
                if a is None or b is None:
                    return None
                return limit(a | b) if a and b else unknown
            case Node("un", (op, operand)) if op in CONSTANT_UNARY:
                source = value_of(operand)
                if source is None:
                    return None
                if not source:
                    return boolean if op == "!" else unknown
                return frozenset(CONSTANT_UNARY[op](item) & MAX for item in source)
            case Node("bin", (op, left, right)) if op in CONSTANT_BINARY:
                a, b = value_of(left), value_of(right)
                if a is None or b is None or op in {"/", "%"} and (not b or 0 in b):
                    return None
                if not a or not b:
                    return boolean if op in COMPARISON_COMPLEMENTS or op in {"&&", "||"} else unknown
                return limit(frozenset(CONSTANT_BINARY[op](x, y) & MAX for x in a for y in b))
        return None

    for statement in body:
        if statement.kind != "set" or statement.element_type:
            return fn
        destination, assignment, value = statement.args
        if assignment != "=" or destination == index or destination in views:
            return fn
        possible = value_of(value)
        if possible is None:
            return fn
        known[destination] = possible
    if len(known[result]) != 1:
        return fn

    constant, = known[result]
    when_nonempty = Node("num", (constant,), ret.pos)
    selected = Node("call", ("select", (bound, when_nonempty, ret.args[0])), ret.pos)
    return replace(fn, args=(name, params, (replace(ret, args=(selected,)),)))


def fold_constants(functions):
    def number(node, value):
        return Node("num", (value & MAX,), node.pos)

    def observed_low_bits(value, mask):
        if value.kind != "bin":
            return value
        op, left, right = value.args
        if op == "&" and right.kind == "num" and right.args[0] & mask == mask:
            return observed_low_bits(left, mask)
        if op in {"+", "-", "*", "&", "|", "^"}:
            return replace(value, args=(op, observed_low_bits(left, mask), observed_low_bits(right, mask)))
        return value

    def returned_local_choice(initial, branch, result):
        if initial.kind != "set" or branch.kind != "if" or result.kind != "ret":
            return None
        name, assignment, default = initial.args
        test, yes, no = branch.args
        if assignment != "=" or default.kind != "num":
            return None

        def value_of(arm):
            if len(arm) == 1 and arm[0].kind == "set" and arm[0].args[:2] == (name, "="):
                return arm[0].args[2]
            return None

        chosen = value_of(yes)
        otherwise = value_of(no) if no else default
        if chosen is None or otherwise is None:
            return None
        if any(part.kind == "var" and part.args == (name,) for part in nodes((test, chosen, otherwise))):
            return None
        if any(part.kind in {"alloc", "move", "array_alloc", "array_clone", "record_new"}
               or (part.kind == "call" and part.args[0] not in INTRINSICS)
               for part in nodes((chosen, otherwise))):
            return None

        value, = result.args
        if value.kind == "var" and value.args == (name,):
            left, right = chosen, otherwise
        elif value.kind == "bin":
            if chosen.kind != "num" and otherwise.kind != "num":
                return None
            op, a, b = value.args
            if op in {"&&", "||"}:
                return None
            if a.kind == "var" and a.args == (name,) and b.kind == "num":
                left, right = (visit(replace(value, args=(op, arm, b))) for arm in (chosen, otherwise))
            elif b.kind == "var" and b.args == (name,) and a.kind == "num":
                left, right = (visit(replace(value, args=(op, a, arm))) for arm in (chosen, otherwise))
            else:
                return None
        else:
            return None
        return replace(result, args=(Node("call", ("select", (test, left, right)), branch.pos),))

    def identity_update(statement):
        if update := byte_update_loop(statement.args):
            _, op, key = update
            key = visit(key)
            return key.kind == "num" and key.args[0] & 255 == (255 if op == "&" else 0)
        return False

    def opposite(left, right):
        match left:
            case Node("bin", ("-", Node("num", (0,)), operand)):
                return to_ir(operand) == to_ir(right)
        return False

    def fuse_byte_updates(first, second):
        a = byte_update_loop(first.args)
        b = byte_update_loop(second.args)
        if not a or not b or a[:2] != b[:2]:
            return None
        index, end, (store,) = first.args
        if to_ir(second.args[1]) != to_ir(end):
            return None
        view, op, left_key = a
        right_key = b[2]
        if any(part.kind == "var" and part.args == (index,) for part in nodes(right_key)):
            return None
        if op == "+" and (opposite(left_key, right_key) or opposite(right_key, left_key)):
            key = number(store, 0)
        elif op in {"&", "|", "^"} and to_ir(left_key) == to_ir(right_key):
            key = number(store, 0) if op == "^" else left_key
        else:
            key = visit(Node("bin", (op, left_key, right_key), store.pos))
        if key.kind == "num":
            key = number(key, key.args[0] & 255)
        offset = store.args[1]
        element = Node("load", (Node("var", (view,), store.pos), offset), store.pos)
        value = Node("bin", (op, element, key), store.pos)
        return replace(first, args=(index, end, (replace(store, args=(view, offset, value)),)))

    def on_edge(bounds, test, truth):
        learned = condition_upper_bounds(test, truth)
        if not learned:
            return bounds
        refined = bounds.copy()
        for name, limit in learned.items():
            refined[name] = min(refined.get(name, MAX), limit)
        return refined

    def quotient_truth(value, *, negate=False):
        if value.kind == "bin" and value.args[0] == "/":
            op = "==" if negate else "!="
            test = Node("bin", (op, value, number(value, 0)), value.pos)
            return quotient_comparison(test)
        return None

    def block(statements, incoming=None):
        bounds = dict(incoming or ())
        folded = []
        for statement in statements:
            statement = visit(statement, bounds)
            if statement is None:
                continue
            writes = (statement,)
            if statement.kind == "if":
                test, yes, no = statement.args
                ends_yes, ends_no = always_returns(yes), always_returns(no)
                if ends_yes != ends_no:
                    bounds = on_edge(bounds, test, ends_no)
                    writes = yes if ends_no else no
            if bounds:
                for name in block_binding_names(writes):
                    bounds.pop(name, None)
            if statement.kind == "if":
                test, yes, no = statement.args
                if test.kind == "num":
                    chosen = yes if test.args[0] else no
                    if not chosen:
                        continue
                    if len(chosen) == 1 and chosen[0].kind in {"ret", *JUMPS}:
                        # These instructions introduce no bindings that could escape the branch.
                        statement = chosen[0]
            if statement.kind == "for":
                if identity_update(statement):
                    continue
                if folded and folded[-1].kind == "for":
                    if fused := fuse_byte_updates(folded[-1], statement):
                        if identity_update(fused):
                            folded.pop()
                        else:
                            folded[-1] = fused
                        continue
            if len(folded) >= 2 and (choice := returned_local_choice(*folded[-2:], statement)) is not None:
                folded[-2:] = [choice]
                break
            folded.append(statement)
            if always_returns((statement,)):
                break
        return tuple(folded)

    def visit(node, bounds=None):
        if bounds is None:
            bounds = {}
        if isinstance(node, tuple):
            return tuple(visit(child, bounds) for child in node)
        if not isinstance(node, Node):
            return node
        if node.kind == "un" and node.args[0] == "!":
            if (test := quotient_truth(node.args[1], negate=True)) is not None:
                return visit(test, bounds)
        if node.kind == "bin":
            op, left, right = node.args
            if op in COMPARISON_COMPLEMENTS and (test := quotient_comparison(node)) is not None:
                return visit(test, bounds)
            if op in {"&&", "||"}:
                left, right = quotient_truth(left) or left, quotient_truth(right) or right
            left = visit(left, bounds)
            if left.kind == "num":
                a = left.args[0]
                if (op == "&&" and not a) or (op == "||" and a):
                    return number(node, int(bool(a)))
            right = visit(right, on_edge(bounds, left, op == "&&") if op in {"&&", "||"} else bounds)
            if left.kind == right.kind == "num":
                a, b = left.args[0], right.args[0]
                if op not in {"/", "%"} or b:
                    return number(node, CONSTANT_BINARY[op](a, b))
            if op in {"==", "!="}:
                candidate = replace(node, args=(op, left, right))
                if (test := constant_equality(candidate)) is not None:
                    return visit(test, bounds)
            if op in {"+", "*", "&", "|", "^"}:
                inner, outside = (right, left) if left.kind == "num" else (left, right)
                if outside.kind == "num" and inner.kind == "bin" and inner.args[0] == op:
                    _, a, b = inner.args
                    factor, literal = (b, a) if a.kind == "num" else (a, b)
                    if literal.kind == "num":
                        left = factor
                        right = number(node, CONSTANT_BINARY[op](literal.args[0], outside.args[0]))
            if right.kind == "num":
                if op in {"/", "%"} and right.args[0] and left.kind == "bin" and left.args[2].kind == "num":
                    first_op, source, first = left.args
                    divisor, earlier = right.args[0], first.args[0]
                    if op == "/" and (first_op == ">>" or (first_op == "/" and earlier)):
                        product = divisor * ((1 << (earlier & 63)) if first_op == ">>" else earlier)
                        left = source
                        op, immediate = ("/", product) if product <= MAX else ("&", 0)
                        right = number(node, immediate)
                    elif op == first_op == "%" and earlier and earlier % divisor == 0:
                        left = source
                if op in {"/", "%"} and scalar_upper_bound(left, lambda name: bounds.get(name, MAX)) < right.args[0]:
                    if op == "%":
                        return left
                    # Preserve evaluation of checked reads and other trapping operands.
                    op, right = "&", number(node, 0)
                if lowered := unsigned_power_division(op, right.args[0]):
                    op, immediate = lowered
                    right = number(node, immediate)
                if op == ">>":
                    shift = right.args[0] & 63
                    if not shift:
                        return left
                    if left.kind == "bin" and left.args[0] == ">>" and left.args[2].kind == "num":
                        _, source, earlier = left.args
                        shift += earlier.args[0] & 63
                        left = source
                        op, immediate = (">>", shift) if shift < 64 else ("&", 0)
                        right = number(node, immediate)
                if op == "&" and right.args[0] == 0 and total_index_bound(left) is not None:
                    return number(node, 0)
                if op == "&" and right.args[0] in {255, 65535, 0xffffffff}:
                    mask = right.args[0]
                    if scalar_upper_bound(left) <= mask:
                        return left
                    left = observed_low_bits(left, mask)
            if op == "&" and left.kind == "num" and left.args == (1,) and right.kind == "call" and right.args[0] == "pop":
                return replace(node, args=(op, right, left))
            if rotation := rotation_operands(op, left, right):
                return Node("call", ("rol", rotation), node.pos)
            return replace(node, args=(op, left, right))
        if node.kind == "call" and node.args[0] == "select":
            condition, yes, no = node.args[1]
            condition = visit(quotient_truth(condition) or condition, bounds)
            if condition.kind == "num":
                chosen = visit(yes if condition.args[0] else no, bounds)
                if (chosen.kind == "variant" and chosen.args[0] != "H"
                        and chosen.element_type in TYPED_TAGS):
                    return replace(chosen, kind="typed_variant", args=(chosen.element_type, *chosen.args))
                return chosen
            selection = replace(node, args=("select", (condition, visit(yes, on_edge(bounds, condition, True)),
                                                       visit(no, on_edge(bounds, condition, False)))))
            if operands := min_selection_operands(selection):
                bounds = tuple(map(total_index_bound, operands))
                if None not in bounds and 0 in bounds:
                    return number(node, 0)
            return selection
        if node.kind == "if":
            test, yes, no = node.args
            test = visit(quotient_truth(test) or test, bounds)
            return replace(node, args=(test, block(yes, on_edge(bounds, test, True)),
                                       block(no, on_edge(bounds, test, False))))
        control = {"for": 1, "while": 0}.get(node.kind)
        fields = BLOCK_FIELDS.get(node.kind, ())
        body_bounds = bounds
        if fields and bounds:
            written = set(block_binding_names((node,)))
            body_bounds = {name: limit for name, limit in bounds.items() if name not in written}
        # A while test is re-evaluated after the body may have rebound variables.
        operand_bounds = body_bounds if node.kind in {"while", "repeat"} else bounds
        bound = None
        if control is not None:
            value = node.args[control]
            bound = visit((quotient_truth(value) or value) if node.kind == "while" else value, operand_bounds)
        if bound is not None and bound.kind == "num" and not bound.args[0]:
            return None
        if node.kind == "while":
            body_bounds = on_edge(body_bounds, bound, True)
        args = tuple(bound if i == control else block(arg, body_bounds) if i in fields
                     else visit((quotient_truth(arg) or arg) if node.kind == "repeat" and i == 0 else arg, operand_bounds)
                     for i, arg in enumerate(node.args))
        if node.kind == "store":
            # The store observes only the low eight bits of its value.
            name, index, value = args
            args = (name, index, observed_low_bits(value, 255))
        if node.kind == "fn":
            total = range_index_sum(args[2]) or returned_accumulation(args[2])
            if total is not None:
                args = (*args[:2], (Node("ret", (visit(total),), total.pos),))
        node = observe_range(replace(node, args=args))
        if node.kind == "fn":
            node = constant_overwrite_loop(inline_static_array_reads(node))
        if node.kind == "for" and (fill := range_byte_fill(node)) is not None:
            return fill
        if node.kind == "for" and (update := repeated_accumulation(node)) is not None:
            return visit(update)
        args = node.args
        if node.kind == "set" and args[1] in {"/=", "%="} and args[2].kind == "num":
            if lowered := unsigned_power_division(args[1][0], args[2].args[0]):
                op, immediate = lowered
                return replace(node, args=(args[0], op + "=", number(node, immediate)))
        if node.kind == "call" and args[0] in {"sdiv", "srem"}:
            left, divisor = args[1]
            if (divisor.kind == "num" and divisor.args[0] < 1 << 63
                    and scalar_upper_bound(left) < 1 << 63):
                if lowered := unsigned_power_division("/" if args[0] == "sdiv" else "%", divisor.args[0]):
                    op, immediate = lowered
                    return visit(Node("bin", (op, left, number(node, immediate)), node.pos))
        if node.kind == "load" and args[0].kind == "bytes":
            _, byte, safe = literal_read(*args)
            if byte is not None and safe:
                return number(node, byte)
        if node.kind == "un" and args[1].kind == "num":
            return number(node, CONSTANT_UNARY[args[0]](args[1].args[0]))
        if node.kind == "un" and args[0] == "!" and args[1].kind == "bin":
            op, left, right = args[1].args
            if op in COMPARISON_COMPLEMENTS:
                return Node("bin", (COMPARISON_COMPLEMENTS[op], left, right), node.pos)
        if node.kind == "call" and args[0] in SCALAR_INTRINSICS and all(arg.kind == "num" for arg in args[1]):
            value = args[1][0].args[0]
            if args[0] == "pop":
                return number(node, value.bit_count())
            if args[0] == "clz64":
                return number(node, 64 - value.bit_length())
            if args[0] == "ctz64":
                return number(node, (value & -value).bit_length() - 1 if value else 64)
            if args[0] in {"sdiv", "srem"}:
                divisor = args[1][1].args[0]
                if not divisor:
                    return replace(node, args=args)
                sign = 1 << 63
                left, right = (value ^ sign) - sign, (divisor ^ sign) - sign
                quotient = abs(left) // abs(right)
                if (left < 0) != (right < 0):
                    quotient = -quotient
                return number(node, quotient if args[0] == "sdiv" else left - quotient * right)
            shift = args[1][1].args[0] & 63
            if args[0] == "sar":
                sign = 1 << 63
                return number(node, ((value ^ sign) - sign) >> shift)
            return number(node, value << shift | value >> (-shift & 63))
        return node

    return visit(tuple(functions))


def nodes(value):
    if isinstance(value, Node):
        yield value
        yield from nodes(value.args)
    elif isinstance(value, tuple):
        for child in value:
            yield from nodes(child)


def compact_boolean_tests(functions):
    """Drop Boolean materialization where only zero versus nonzero is observed."""
    def visit(node, truth=False):
        if isinstance(node, tuple):
            return tuple(map(visit, node))
        if not isinstance(node, Node):
            return node
        kind, args = node.kind, node.args
        if kind == "un" and args[0] == "!":
            value = visit(args[1], True)
            if truth and value.kind == "un" and value.args[0] == "!":
                return value.args[1]
            args = "!", value
        elif kind == "bin":
            op, left, right = args
            if op in {"==", "!="} and left.kind == "num" and left.args == (0,):
                left, right = right, left
            if right.kind == "num" and right.args == (0,):
                if op in {"==", "<="}:
                    return Node("un", ("!", visit(left, True)), node.pos)
                if truth and op in {"!=", ">"}:
                    return visit(left, True)
            predicate = op in {"&&", "||"}
            args = op, visit(left, predicate), visit(right, predicate)
        elif kind in {"if", "while", "repeat"}:
            args = (visit(args[0], True), *map(visit, args[1:]))
        elif kind == "call" and args[0] == "select":
            test, yes, no = args[1]
            args = "select", (visit(test, True), visit(yes, truth), visit(no, truth))
        else:
            args = visit(args)
        return node if args == node.args else replace(node, args=args)

    return visit(tuple(functions))


def complement_predicates(functions):
    """Offer a negation spelling that preserves short-circuit evaluation order."""
    def negate(test, pos):
        if test.kind == "bin":
            op, left, right = test.args
            if op in COMPARISON_COMPLEMENTS:
                return Node("bin", (COMPARISON_COMPLEMENTS[op], left, right), pos)
            if op in {"&&", "||"}:
                return Node("bin", ("||" if op == "&&" else "&&",
                                    negate(left, left.pos), negate(right, right.pos)), pos)
        return Node("un", ("!", test), pos)

    def visit(node):
        if isinstance(node, tuple):
            return tuple(map(visit, node))
        if not isinstance(node, Node):
            return node
        args = visit(node.args)
        if node.kind == "un" and args[0] == "!":
            return negate(args[1], node.pos)
        return node if args == node.args else replace(node, args=args)

    return visit(tuple(functions))


def or_variables(value):
    """Return the scalar names in an OR of variables, or empty on other terms."""
    match value:
        case Node("var", (name,)):
            return (name,)
        case Node("bin", ("|", left, right)):
            a, b = or_variables(left), or_variables(right)
            if a and b:
                return a + b
    return ()


def combine_unsigned_width_checks(test):
    """Combine pure equal-width limit tests without changing evaluation effects."""
    if test.kind != "bin" or test.args[0] not in {"&&", "||"}:
        return None
    join, left, right = test.args
    inside = join == "&&"

    def upper_test(node):
        if node.kind != "bin":
            return None
        op, value, limit = node.args
        if value.kind == "num":
            value, limit = limit, value
            op = {"<": ">", ">": "<", "<=": ">=", ">=": "<="}.get(op, op)
        if limit.kind != "num" or not or_variables(value):
            return None
        limit, = limit.args
        op = op if inside else COMPARISON_COMPLEMENTS.get(op)
        if op in {"<", "<="}:
            return value, limit - int(op == "<")
        return None

    first, second = upper_test(left), upper_test(right)
    if not first or not second:
        return None
    a, mask = first
    b, other = second
    if mask != other or not 0 <= mask < MAX or mask & (mask + 1) or or_variables(a) == or_variables(b):
        return None
    either = Node("bin", ("|", a, b), test.pos)
    return replace(test, args=("<=" if inside else ">", either, Node("num", (mask,), test.pos)))


def unsigned_or_width(test):
    """Recognize an OR whose highest bits determine a comparison."""
    test = combine_unsigned_width_checks(test) or test
    match test:
        case Node("bin", ((">" | "<=") as op, Node("bin", ("|", _, _)) as value, Node("num", (mask,)))):
            if mask < MAX and not mask & (mask + 1):
                return value, mask.bit_length(), op == ">"
    return None


def compact_unsigned_ranges(functions):
    """Offer a single wrapping comparison for interval tests on one scalar slot."""
    reversed_ops = {"==": "==", "!=": "!=", "<": ">", "<=": ">=", ">": "<", ">=": "<="}

    def comparison(node):
        match node:
            case Node("bin", (op, Node("var") as value, Node("num", (limit,)))) if op in reversed_ops:
                return value, op, limit
            case Node("bin", (op, Node("num", (limit,)), Node("var") as value)) if op in reversed_ops:
                return value, reversed_ops[op], limit
        return None

    def limits(op, value):
        return {"==": (value, value), "<": (0, value - 1), "<=": (0, value),
                ">": (value + 1, MAX), ">=": (value, MAX)}.get(op)

    def range_test(node, value, low, high, invert):
        def number(integer):
            return Node("num", (integer,), node.pos)

        if low > high or (low, high) == (0, MAX):
            return number(int((low <= high) != invert))
        if low == high:
            op, bound = "==", low
        elif low == 0:
            op, bound = "<=", high
        elif high == MAX:
            op, bound = ">=", low
        else:
            value = Node("bin", ("-", value, number(low)), value.pos)
            op, bound = "<=", high - low
        return Node("bin", (COMPARISON_COMPLEMENTS[op] if invert else op, value, number(bound)), node.pos)

    def visit(node):
        if isinstance(node, tuple):
            return tuple(map(visit, node))
        if not isinstance(node, Node):
            return node
        args = visit(node.args)
        if args != node.args:
            node = replace(node, args=args)
        if node.kind != "bin" or node.args[0] not in {"&&", "||"}:
            return node
        if combined := combine_unsigned_width_checks(node):
            return combined
        join, left, right = node.args
        first, second = comparison(left), comparison(right)
        if not first or not second or first[0].args != second[0].args:
            return node
        value, op_a, a = first
        _, op_b, b = second
        invert = join == "||"
        if ((invert and op_a == op_b == "==") or (not invert and op_a == op_b == "!=")) and abs(a - b) <= 1:
            return range_test(node, value, min(a, b), max(a, b), not invert)
        if invert:
            op_a, op_b = COMPARISON_COMPLEMENTS[op_a], COMPARISON_COMPLEMENTS[op_b]
        one, two = limits(op_a, a), limits(op_b, b)
        if one is None or two is None:
            return node
        return range_test(node, value, max(one[0], two[0]), min(one[1], two[1]), invert)

    return visit(tuple(functions))


def merge_exit_guards(functions):
    """Share adjacent exits while evaluating their tests in the original order."""
    def key(stmt):
        match stmt:
            case Node("if", (_, (terminal,), ())) if terminal.kind in {"ret", *JUMPS}:
                return to_ir(terminal)
        return None

    def combine_tests(group, lo, hi):
        if hi - lo == 1:
            return group[lo].args[0]
        middle = (lo + hi) // 2
        left = combine_tests(group, lo, middle)
        right = combine_tests(group, middle, hi)
        return Node("bin", ("||", left, right), left.pos)

    def block(statements):
        result = []
        for exit_key, adjacent in groupby(map(visit, statements), key=key):
            group = tuple(adjacent)
            if exit_key is None or len(group) == 1:
                result.extend(group)
            else:
                first = group[0]
                result.append(replace(first, args=(combine_tests(group, 0, len(group)), *first.args[1:])))
        return tuple(result)

    def visit(node):
        fields = BLOCK_FIELDS.get(node.kind, ())
        if not fields:
            return node
        return replace(node, args=tuple(block(arg) if i in fields else arg for i, arg in enumerate(node.args)))

    typed_calls = typed_truth_calls(functions)
    return tuple(fn if uses_typed_truth(fn, typed_calls) else visit(fn) for fn in functions)


def typed_truth_calls(functions):
    return TEXT_PREDICATES | WORD_LOADS.keys() | (SIGNED_OPERATIONS.keys() - {"unsigned_bits"}) | (NARROW_OPERATIONS.keys() - {"widen"}) | {
        name for name, op in FLOAT_BINARY.items() if op in FLOAT_COMPARE
    } | {"bool"} | {
        fn.args[0] for fn in functions if fn.tag_result in {"bool"} | FIXED_INTEGERS
    }


def uses_typed_truth(fn, typed_calls):
    return (any(ty in {"bool"} | FIXED_INTEGERS for _, ty in fn.tag_params)
            or any(node.kind == "call" and node.args[0] in typed_calls for node in nodes(fn.args[2])))


def compact_return_selection(functions, *, direct_booleans=True):
    """Use a lazy scalar selection for return-only branches."""
    scalar_calls = INTRINSICS.keys() | {fn.args[0] for fn in functions
                                      if not (fn.mut_params or fn.owns_signature or fn.tag_result)}
    typed_calls = typed_truth_calls(functions)

    def boolean(test, invert):
        match test:
            case Node("bin", (op, left, right)) if op in COMPARISON_COMPLEMENTS:
                return replace(test, args=(COMPARISON_COMPLEMENTS[op], left, right)) if invert else test
            case Node("un", ("!", child)):
                return boolean(child, False) if invert else test
            case Node("bin", ("&&" | "||", _, _)) if not invert:
                return test
        if invert:
            return Node("un", ("!", test), test.pos)
        if scalar_upper_bound(test) <= 1:
            return test
        return Node("bin", ("!=", test, Node("num", (0,), test.pos)), test.pos)

    def select_value(test, yes, no, pos, direct):
        if direct and yes.kind == no.kind == "num" and (yes.args[0], no.args[0]) in {(1, 0), (0, 1)}:
            return boolean(test, yes.args[0] == 0)
        return Node("call", ("select", (test, yes, no)), pos)

    def selection(test, yes, no, direct):
        if any(arm.kind == "call" and arm.args[0] not in scalar_calls for arm in (yes, no)):
            return None
        return Node("ret", (select_value(test, yes, no, test.pos, direct),), test.pos)

    def block(statements, direct):
        statements = tuple(visit(stmt, direct) for stmt in statements)
        match statements[-2:]:
            case (Node("if", (test, (Node("ret", (yes,)),), ())), Node("ret", (no,))):
                if combined := selection(test, yes, no, direct):
                    return (*statements[:-2], combined)
        return statements

    def visit(node, direct):
        if isinstance(node, tuple):
            return tuple(visit(child, direct) for child in node)
        if not isinstance(node, Node):
            return node
        fields = BLOCK_FIELDS.get(node.kind, ())
        if fields or direct:
            args = tuple(block(arg, direct) if i in fields else visit(arg, direct) for i, arg in enumerate(node.args))
            if args != node.args:
                node = replace(node, args=args)
        match node:
            case Node("if", (test, (Node("ret", (yes,)),), (Node("ret", (no,)),))):
                return selection(test, yes, no, direct) or node
            case Node("call", ("select", (test, yes, no))) if direct:
                return select_value(test, yes, no, node.pos, direct)
        return node

    return tuple(visit(fn, direct_booleans and not uses_typed_truth(fn, typed_calls))
                 if not (fn.owner_result or fn.tag_result) else fn for fn in functions)


def canonical_scalar_selections(functions):
    """Offer a positional spelling for equivalent scalar min/max selections."""
    def operand(node):
        match node:
            case Node("var", (name,)):
                return "var", name
            case Node("len", (Node("var", (name,)),)):
                return "len", name
        return None

    def visit(node, positions):
        if isinstance(node, tuple):
            return tuple(visit(child, positions) for child in node)
        if not isinstance(node, Node):
            return node
        args = visit(node.args, positions)
        if args != node.args:
            node = replace(node, args=args)
        match node:
            case Node("call", ("select", (Node("bin", (op, left, right)) as test, yes, no))):
                length, cap = (left, right) if left.kind == "len" else (right, left)
                if (length.kind == "len" and operand(length) and cap.kind in {"num", "var"}
                        and min_selection_operands(node)):
                    test = replace(test, args=("<", length, cap))
                    return replace(node, args=("select", (test, length, cap)))
                a, b, on_true, on_false = map(operand, (left, right, yes, no))
                if not a or not b or a[0] != b[0] or a == b or (on_true, on_false) not in ((a, b), (b, a)):
                    return node
                if op == "==":
                    return no
                if op == "!=":
                    return yes
                if op in {"<", "<=", ">", ">="}:
                    minimum = (op in {"<", "<="}) == (on_true == a)
                    comparison = "<" if minimum else ">"
                    last = len(positions)
                    reverse = (positions.get(a[1], last), a[1]) > (positions.get(b[1], last), b[1])
                    if not reverse and op == comparison and on_true == a:
                        return node
                    if reverse:
                        left, right = right, left
                    test = replace(test, args=(comparison, left, right))
                    return replace(node, args=("select", (test, left, right)))
        return node

    return tuple(visit(fn, {name: index for index, name in enumerate(fn.args[1])}) for fn in functions)


def block_binding_names(statements):
    for stmt in statements:
        a = stmt.args
        if stmt.kind in {"set", "trybind", "for"}:
            yield a[0]
        elif stmt.kind == "match":
            yield a[2]
            if a[4]:
                yield a[4]
        elif stmt.kind in {"split", "array_split"}:
            yield a[2]
            yield a[3]
        elif stmt.kind in {"record_edit", "record_window"}:
            yield a[3]
        for field in BLOCK_FIELDS.get(stmt.kind, ()):
            yield from block_binding_names(a[field])


def binding_names(fn):
    _, params, body = fn.args
    yield from params
    yield from block_binding_names(body)


def bindings(fn):
    return set(binding_names(fn))


def record_loop_bounds(functions, *, reserved=(), requested=None):
    """Prove count <= byte length >> shift for strides up to eight bytes."""
    if requested is not None and not requested:
        return {}
    units = {}
    private = set()
    for fn in functions:
        name, params, body = fn.args
        if fn.kind != "fn" or name in reserved:
            continue
        tree = tuple(nodes(body))
        stable = {key for key, count in Counter(binding_names(fn)).items() if count == 1}
        views = {i: params[i] for i in fn.byte_params if i not in fn.mut_params and params[i] in stable}
        paired = {*fn.byte_params, *fn.owner_params, *(i for i, _ in fn.tag_params)}
        scalars = {i for i, param in enumerate(params) if i not in paired and param in stable}
        lets = {node.args[0]: node.args[2] for node in tree
                if node.kind == "set" and node.args[1] == "=" and node.args[0] in stable}
        calls = tuple(node.args for node in tree if node.kind == "call")
        loops = tuple(node for node in tree if node.kind == "for" and (requested is None or id(node) in requested))
        returns = tuple(node.args[0] for node in tree if node.kind == "ret"
                        and not (fn.tagged_signature or fn.owns_signature))
        units[name] = params, views, scalars, lets, calls, loops, returns
        if fn.internal and name != "main" and views and scalars and not (fn.tagged_signature or fn.owns_signature):
            private.add(name)

    def infer(value, views, lets, inputs, results, seen=frozenset()):
        match value:
            case Node("num", (0,)):
                return {(view, shift) for view in views for shift in range(4)}
            case Node("var", (key,)):
                if key in lets and key not in seen and len(seen) < 32:
                    return infer(lets[key], views, lets, inputs, results, seen | {key})
                return inputs.get(key, set())
            case Node("len", (Node("var", (view,)),)) if view in views:
                return {(view, 0)}
            case Node("bin", (op, left, Node("num", (right,)))) if op in {">>", "/"}:
                if op == "/" and (not right or right & (right - 1)):
                    return set()
                shift = right & 63 if op == ">>" else right.bit_length() - 1
                return {(view, bound) for view, previous in infer(left, views, lets, inputs, results, seen)
                        for bound in range(min(3, previous + shift) + 1)}
            case Node("call", ("select", _)):
                terms = min_selection_operands(value)
                if terms and all(part.kind in {"var", "num", "len", "bin", "un"} for part in nodes(terms)):
                    return set.union(*(infer(term, views, lets, inputs, results, seen) for term in terms))
            case Node("call", (target, args)):
                return {(args[i].args[0], shift) for i, shift in results.get(target, ())
                        if args[i].kind == "var" and args[i].args[0] in views}
        return set()

    inputs, results = {}, {}
    while True:
        incoming, outgoing, proven = {}, {}, {}
        for name, (params, views, _, lets, calls, loops, returns) in units.items():
            by_name = {key: i for i, key in views.items()}
            seeded = {key: set() for key in params}
            for arg, view, shift in inputs.get(name, ()):
                seeded[params[arg]].add((views[view], shift))

            def bounds(value):
                return infer(value, by_name, lets, seeded, results)

            if views and returns:
                common = set.intersection(*(bounds(value) for value in returns))
                if common:
                    outgoing[name] = {(by_name[view], shift) for view, shift in common}
            for loop in loops:
                if views and (facts := bounds(loop.args[1])):
                    proven[id(loop)] = facts
            for target, args in calls:
                if target not in private:
                    continue
                _, target_views, target_scalars, *_ = units[target]
                selected = defaultdict(list)
                for i in target_views:
                    arg = args[i]
                    if arg.kind == "var" and arg.args[0] in by_name:
                        selected[arg.args[0]].append(i)
                facts = {(i, j, shift) for i in target_scalars
                         for view, shift in bounds(args[i]) for j in selected.get(view, ())}
                # A private callee may rely only on facts shared by all call sites.
                if target in incoming:
                    incoming[target].intersection_update(facts)
                else:
                    incoming[target] = facts
        incoming = {name: facts for name, facts in incoming.items() if facts}
        if incoming == inputs and outgoing == results:
            return proven
        inputs, results = incoming, outgoing


def fuse_scalar_temporaries(functions):
    """Forward adjacent single-use scalar computations without moving traps or effects."""
    def rewrite(fn):
        if fn.kind != "fn":
            return fn
        name, params, body = fn.args
        writes = Counter(binding_names(fn))
        reads = Counter(node.args[0] for node in nodes(body) if node.kind == "var")

        def fuse(first, second):
            if first.kind != "set" or second.kind not in {"set", "ret"}:
                return None
            target, op, value = first.args
            if op != "=" or writes[target] != 1 or reads[target] != 1 or value.kind != "bin":
                return None
            use = second.args[-1]

            def reads_target(node):
                return node.kind == "var" and node.args == (target,)

            if reads_target(use):
                updated = value
            elif use.kind == "bin" and any(map(reads_target, use.args[1:])):
                operator, left, right = use.args
                updated = replace(use, args=(operator, value if reads_target(left) else left,
                                              value if reads_target(right) else right))
            else:
                return None
            if total_index_bound(value) is None:
                return None
            return replace(second, args=(*second.args[:-1], updated))

        def block(statements):
            result = []
            for stmt in statements:
                fields = BLOCK_FIELDS.get(stmt.kind, ())
                if fields:
                    stmt = replace(stmt, args=tuple(block(arg) if i in fields else arg
                                                    for i, arg in enumerate(stmt.args)))
                if result and (combined := fuse(result[-1], stmt)) is not None:
                    result[-1] = combined
                else:
                    result.append(stmt)
                if (stmt.kind == "ret" and len(result) >= 3
                        and (pair := bitwise_divmod_return(params, tuple(result[-3:])))):
                    result[-3:] = [replace(result[-1], args=(pair[0],))]
            return tuple(result)

        return replace(fn, args=(name, params, block(body)))

    return tuple(map(rewrite, functions))


def inline_candidates(functions, max_nodes=24):
    uses = Counter(node.args[0] for fn in functions for node in nodes(fn.args[2]) if node.kind == "call")
    allowed = {"ret", "set", "if", "trybind", "match", "var", "num", "un", "bin", "len", "load", "slice", "tail", "call", "variant"}
    options = {}
    for fn in functions:
        name, _, body = fn.args
        if (fn.kind != "fn" or not (fn.internal or fn.tagged_signature)
                or fn.byte_params or fn.owns_signature or fn.tag_result in SHARED_ARRAYS | {"str", "bytes"}
                or uses[name] != 1):
            continue
        tree = tuple(nodes(body))
        if len(tree) <= max_nodes and all(node.kind in allowed for node in tree):
            options[name] = fn, {node.args[0] for node in tree if node.kind == "call"} - INTRINSICS.keys()
    chosen = {}
    while True:
        ready = {name: fn for name, (fn, calls) in options.items()
                 if name not in chosen and calls <= chosen.keys()}
        if not ready:
            return chosen
        chosen.update(ready)


def win32_callback_targets(functions):
    return {fn.args[0][len(WIN32_PROC_PREFIX):] for fn in functions
            if fn.kind == "extern" and fn.args[0].startswith(WIN32_PROC_PREFIX)}


def callback_targets(functions):
    from h0_guard import CALLBACK_PREFIXES

    return win32_callback_targets(functions) | {
        fn.args[0][len(prefix):] for fn in functions if fn.kind == "extern"
        for prefix in CALLBACK_PREFIXES if fn.args[0].startswith(prefix)
    }


def reachable_functions(functions):
    """Keep exports and the private bodies they can call."""
    definitions = {fn.args[0]: fn for fn in functions if fn.kind == "fn"}
    reachable = {name for name, fn in definitions.items() if not fn.internal or name == "main"}
    reachable.update(definitions.keys() & callback_targets(functions))
    if not reachable:
        return tuple(functions)
    pending = list(reachable)
    while pending:
        name = pending.pop()
        for node in nodes(definitions[name].args[2]):
            if node.kind == "call":
                target = node.args[0]
                if target in definitions and target not in reachable:
                    reachable.add(target)
                    pending.append(target)
    return tuple(fn for fn in functions if fn.kind == "extern" or fn.args[0] in reachable)


def substitute_scalar(node, names):
    if isinstance(node, tuple):
        return tuple(substitute_scalar(child, names) for child in node)
    if not isinstance(node, Node):
        return node
    if node.kind == "var":
        return names[node.args[0]]
    if node.kind == "set":
        name, op, expr = node.args
        return replace(node, args=(names[name].args[0], op, substitute_scalar(expr, names)))
    return replace(node, args=substitute_scalar(node.args, names))


def scalar_call_bindings(fn, call, fresh):
    _, params, body = fn.args
    changed = {node.args[0] for node in nodes(body) if node.kind == "set"}
    names, prefix = {}, []
    for param, arg in zip(params, call.args[1]):
        if arg.kind in {"var", "num"} and param not in changed:
            names[param] = arg
        else:
            temp = fresh(call.pos)
            prefix.append(Node("set", (temp.args[0], "=", arg), call.pos))
            names[param] = temp
    names.update((local, fresh(call.pos)) for local in sorted(changed - names.keys()))

    return prefix, substitute_scalar(body, names)


def argument_selection(value, params, *, lengths=False):
    """Recognize a comparison choosing between two scalar arguments."""
    if len(params) != 2 or value.kind != "call" or value.args[0] != "select":
        return None
    test, yes, no = value.args[1]
    if test.kind != "bin" or test.args[0] not in {"<", "<=", ">", ">=", "==", "!="}:
        return None
    op, left, right = test.args
    if lengths:
        if any(node.kind != "len" for node in (left, right, yes, no)):
            return None
        left, right, yes, no = (node.args[0] for node in (left, right, yes, no))
    if any(node.kind != "var" for node in (left, right, yes, no)):
        return None
    operands = tuple(node.args[0] for node in (left, right))
    arms = tuple(node.args[0] for node in (yes, no))
    reverse = params[::-1]
    if operands in (params, reverse) and arms in (params, reverse):
        return op, operands == reverse, arms == reverse
    return None


def borrowed_length_selection(fn):
    _, params, body = fn.args
    if (len(params) == 2 and fn.byte_params == (0, 1) and not fn.mut_params
            and not (fn.owns_signature or fn.tagged_signature) and len(body) == 1 and body[0].kind == "ret"):
        return argument_selection(body[0].args[0], params, lengths=True)
    return None


def borrowed_length_result(fn):
    _, params, body = fn.args
    if (fn.byte_params != (0,) or fn.owns_signature or fn.tagged_signature
            or len(body) != 1 or body[0].kind != "ret"):
        return None

    def is_length(value):
        match value:
            case Node("len", (Node("var", (name,)),)):
                return name == params[0]
        return False

    value, = body[0].args
    if is_length(value):
        return "len"
    if value.kind == "un" and value.args[0] == "!" and is_length(value.args[1]):
        return "=="
    if value.kind == "bin":
        op, left, right = immediate_on_right(value.args)
        if op in {"==", "!=", "<=", ">"} and right.kind == "num" and right.args == (0,) and is_length(left):
            return "==" if op in {"==", "<="} else "!="
    return None


def borrowed_byte_index(fn):
    _, params, body = fn.args
    if (len(params) not in {1, 2} or len(fn.byte_params) != 1 or fn.owns_signature or fn.tagged_signature
            or len(body) != 1 or body[0].kind != "ret"):
        return None
    view, = fn.byte_params
    match body[0].args[0]:
        case Node("load", (Node("var", (name,)), index)) if name == params[view]:
            if len(params) == 1 and index.kind == "num":
                return view, index.args[0]
            if len(params) == 2 and index.kind == "var" and index.args == (params[1 - view],):
                return view, None
    return None


def borrowed_byte_store(fn):
    _, params, body = fn.args
    if (len(params) != 3 or fn.byte_params != (0,) or fn.mut_params != (0,)
            or fn.owns_signature or fn.tagged_signature or len(body) != 2):
        return None
    if body[0].kind != "store" or body[1].kind != "ret":
        return None
    name, index, byte = body[0].args
    if name != params[0] or index.kind != "var" or index.args != (params[1],):
        return None
    def same_byte(value):
        match value:
            case Node("load", (Node("var", (source,)), Node("var", (offset,)))):
                return (source, offset) == (name, params[1])
        return False

    def operand(value):
        return value.kind == "var" and value.args == (params[2],)

    op = None
    if not operand(byte):
        if byte.kind != "bin":
            return None
        op, left, right = byte.args
        if op not in {"+", "-", "&", "|", "^"}:
            return None
        if not (same_byte(left) and operand(right) or op != "-" and operand(left) and same_byte(right)):
            return None
    result, = body[1].args
    if result.kind == "num":
        return op, "literal", result.args[0]
    if result.kind == "var" and result.args[0] in params[1:]:
        return op, "argument", params.index(result.args[0])
    if same_byte(result):
        return op, "byte", None
    return None


def condition_upper_bounds(test, truth):
    """Collect unsigned bounds that hold on the selected condition edge."""
    match test:
        case Node("var", (name,)) if not truth:
            return {name: 0}
        case Node("un", ("!", operand)):
            return condition_upper_bounds(operand, not truth)
        case Node("bin", (("&&" | "||") as op, left, right)) if truth == (op == "&&"):
            bounds = condition_upper_bounds(left, truth)
            for name, limit in condition_upper_bounds(right, truth).items():
                bounds[name] = min(bounds.get(name, MAX), limit)
            return bounds
        case Node("bin", (op, left, right)) if op in COMPARISON_COMPLEMENTS:
            if left.kind == "num":
                left, right = right, left
                op = {">": "<", ">=": "<=", "<": ">", "<=": ">="}.get(op, op)
            if right.kind == "num":
                op = op if truth else COMPARISON_COMPLEMENTS[op]
                limit, = right.args
                if op == "<" and limit:
                    return dict.fromkeys(or_variables(left), limit - 1)
                if op in {"<=", "=="}:
                    return dict.fromkeys(or_variables(left), limit)
    return {}


def scalar_upper_bound(value, variable_bound=None):
    """Bound u64 expressions from their operands and optional proven variable ranges."""

    def bound(value):
        match value:
            case Node("var", (name,)) if variable_bound is not None:
                return variable_bound(name)
            case Node("num", (number,)):
                return number
            case Node("load", _):
                return 255
            case Node("bin", ("&", left, right)):
                return min(bound(left), bound(right))
            case Node("bin", ("+", left, right)):
                return min(MAX, bound(left) + bound(right))
            case Node("bin", ("-", Node("num", (left,)), right)) if bound(right) <= left:
                return left
            case Node("bin", ("*", left, right)):
                return min(MAX, bound(left) * bound(right))
            case Node("bin", ("|" | "^", left, right)):
                return (1 << max(bound(left), bound(right)).bit_length()) - 1
            case Node("bin", ("<<", left, Node("num", (shift,)))):
                return min(MAX, bound(left) << (shift & 63))
            case Node("bin", (">>", left, Node("num", (shift,)))):
                return bound(left) >> (shift & 63)
            case Node("bin", ("/", numerator, Node("num", (divisor,)))) if divisor:
                return bound(numerator) // divisor
            case Node("bin", ("/", numerator, _)):
                return bound(numerator)
            case Node("bin", ("%", numerator, Node("num", (divisor,)))) if divisor:
                return min(bound(numerator), divisor - 1)
            case Node("bin", ("%", numerator, _)):
                return bound(numerator)
            case Node("call", ("select", (_, yes, no))):
                return max(bound(yes), bound(no))
        return MAX
    return bound(value)


def elide_rust_buffer_allocations(functions):
    """Keep only the length of Rust Vec allocations with no observable storage."""
    constructors, observers = {}, set()
    for fn in functions:
        name, params, body = fn.args
        if fn.kind != "fn" or not fn.internal or len(body) != 1 or body[0].kind != "ret":
            continue
        result, = body[0].args
        if (fn.owner_result and not (fn.owner_params or fn.byte_params or fn.tagged_signature)
                and result.kind == "alloc"):
            constructors[name] = fn
        if (fn.byte_params == (0,) and not (fn.mut_params or fn.owns_signature or fn.tagged_signature)
                and len(params) == 1 and result.kind == "len"
                and result.args[0].kind == "var" and result.args[0].args == params):
            observers.add(name)

    def replace_uses(value, name):
        if isinstance(value, tuple):
            result = []
            for child in value:
                changed = replace_uses(child, name)
                if changed is None:
                    return None
                result.append(changed)
            return tuple(result)
        if not isinstance(value, Node):
            return value
        kind, args = value.kind, value.args
        if kind == "do" and args[0].kind == "call" and args[0].args[0] in observers:
            # A discard statement must stay a call.
            if any(arg.kind == "var" and arg.args == (name,) for arg in args[0].args[1]):
                return None
        if kind in {"len", "call"}:
            operands = args if kind == "len" else args[1] if args[0] in observers else ()
            if len(operands) == 1 and operands[0].kind == "var" and operands[0].args == (name,):
                return operands[0]
        if kind in {"var", "set", "move", "store", "array_store", "record_store", "split", "array_split", "record_edit", "record_window", *BULK} and args[0] == name:
            return None
        replaced = replace_uses(args, name)
        return replace(value, args=replaced) if replaced is not None else None

    def rewrite(fn):
        if fn.kind != "fn":
            return fn
        used = bindings(fn)
        next_id = 0

        def fresh(position):
            nonlocal next_id
            while True:
                name = f"_length{next_id}"
                next_id += 1
                if name not in used:
                    used.add(name)
                    return Node("var", (name,), position)

        def block(statements):
            result = list(statements)
            for i in range(len(result) - 1, -1, -1):
                stmt = result[i]
                fields = BLOCK_FIELDS.get(stmt.kind, ())
                if fields:
                    result[i] = replace(stmt, args=tuple(block(arg) if j in fields else arg
                                                         for j, arg in enumerate(stmt.args)))
                if stmt.kind != "set":
                    continue
                name, op, rhs = stmt.args
                if op != "=":
                    continue
                factory = constructors.get(rhs.args[0]) if rhs.kind == "call" else None
                if factory is not None:
                    _, params, factory_body = factory.args
                    size = factory_body[0].args[0].args[0]
                    proof = substitute_scalar(size, dict(zip(params, rhs.args[1])))
                elif rhs.kind == "alloc":
                    size = proof = rhs.args[0]
                else:
                    continue
                # Keep Vec capacity checks valid on the 32-bit targets too.
                if scalar_upper_bound(proof) >= 1 << 31:
                    continue
                uses = replace_uses(tuple(result[i + 1:]), name)
                if uses is None:
                    continue
                prefix = ()
                if factory is not None:
                    if len(params) == 1 and size.kind == "var" and size.args == params:
                        size = proof
                    else:
                        prefix, expanded = scalar_call_bindings(factory, rhs, fresh)
                        size = expanded[0].args[0].args[0]
                result[i:] = [*prefix, replace(stmt, args=(name, "=", size)), *uses]
            return tuple(result)

        name, params, body = fn.args
        return replace(fn, args=(name, params, block(body)))

    originals = tuple(functions)
    rewritten = tuple(map(rewrite, originals))
    return reachable_functions(rewritten) if rewritten != originals else originals


def lower_tail_recursion(functions):
    """Reuse the current frame for direct self calls in return position."""
    functions = tuple(functions)
    ownership_calls = {fn.args[0] for fn in functions if fn.owns_signature}

    def rewrite(fn):
        if fn.kind != "fn" or fn.mut_params or fn.owns_signature or fn.tag_params:
            return fn
        name, params, body = fn.args
        syntax = tuple(nodes(body))
        if not any(node.kind == "call" and node.args[0] == name for node in syntax):
            return fn
        # An owned local must live across the recursive call and be disposed on unwind.
        if any(node.kind in {"alloc", "move"} or node.kind == "call" and node.args[0] in ownership_calls
               for node in syntax):
            return fn
        used = bindings(fn)
        serial = 0
        changed = False

        def transfer(args, pos, depth):
            nonlocal changed, serial
            updates = [(param, arg) for param, arg in zip(params, args)
                       if arg.kind != "var" or arg.args != (param,)]
            # Read-only views here come from validated parameters, checked subviews,
            # or static literals. The same assignments can carry their pairs around the loop.
            changed = True
            stores, deferred = [], []
            for i, (param, value) in enumerate(updates):
                if any(part.kind == "var" and part.args == (param,)
                       for _, later in updates[i + 1:] for part in nodes(later)):
                    temp = f"_tail{serial}"
                    while temp in used:
                        serial += 1
                        temp = f"_tail{serial}"
                    used.add(temp)
                    stores.append(Node("set", (temp, "=", value), pos))
                    deferred.append(Node("set", (param, "=", Node("var", (temp,), pos)), pos))
                else:
                    stores.append(Node("set", (param, "=", value), pos))
            return (*stores, *deferred, Node("continue", (depth,), pos))

        def tail(value, pos, depth):
            match value:
                case Node("call", (target, args)) if target == name:
                    return transfer(args, pos, depth)
                case Node("call", ("select", (test, yes, no))):
                    success, failure = tail(yes, pos, depth), tail(no, pos, depth)
                    if success is not None or failure is not None:
                        left = success if success is not None else (Node("ret", (yes,), pos),)
                        right = failure if failure is not None else (Node("ret", (no,), pos),)
                        return (Node("if", (test, left, right), pos),)
            return None

        def block(statements, depth=0):
            result = []
            for stmt in statements:
                if stmt.kind == "ret" and (steps := tail(stmt.args[0], stmt.pos, depth)) is not None:
                    result.extend(steps)
                    continue
                nested = depth + int(stmt.kind in LOOPS)
                fields = BLOCK_FIELDS.get(stmt.kind, ())
                result.append(replace(stmt, args=tuple(block(arg, nested) if i in fields else arg
                                                       for i, arg in enumerate(stmt.args))) if fields else stmt)
            return tuple(result)

        steps = block(body)
        if not changed:
            return fn
        match steps:
            case (Node("if", (test, (Node("ret", _) as done,), retry)), *rest) if not retry or not rest:
                updates = retry or tuple(rest)
                if updates and updates[-1].kind == "continue" and updates[-1].args == (0,):
                    condition = (test.args[1] if test.kind == "un" and test.args[0] == "!"
                                 else Node("un", ("!", test), test.pos))
                    loop = Node("while", (condition, updates[:-1]), fn.pos)
                    return replace(fn, args=(name, params, (loop, done)))
        loop = Node("while", (Node("num", (1,), fn.pos), steps), fn.pos)
        return replace(fn, args=(name, params, (loop,)))

    return tuple(map(rewrite, functions))


def inline_loop_calls(functions, max_nodes=160, *, collapse_only=False):
    """Expose one static scalar update per callee, retaining public exports."""
    uses = Counter(node.args[0] for node in nodes(functions) if node.kind == "call")
    candidates = {}
    for fn in functions:
        name, _, body = fn.args
        if (fn.kind != "fn" or fn.byte_params or fn.owns_signature or fn.tagged_signature or uses[name] != 1
                or not body or body[-1].kind != "ret" or any(node.kind != "set" for node in body[:-1])):
            continue
        tree = tuple(nodes(body))
        if len(tree) <= max_nodes and all(node.kind in {"ret", "set", "var", "num", "un", "bin"}
                or node.kind == "call" and node.args[0] in INTRINSICS for node in tree):
            candidates[name] = fn
    if not candidates:
        return functions

    def rewrite(fn):
        used = bindings(fn)
        if len(used) > 200:
            return fn
        next_id = 0

        def fresh(position):
            nonlocal next_id
            while True:
                name = f"_hot{next_id}"
                next_id += 1
                if name not in used:
                    used.add(name)
                    return Node("var", (name,), position)

        def block(body, in_loop=False, counted=None):
            for stmt in body:
                if (stmt.kind == "set" and in_loop and len(used) < 200
                        and (not collapse_only or counted is not None)):
                    target, op, value = stmt.args
                    if op == "=" and value.kind == "call" and (callee := candidates.get(value.args[0])):
                        prefix, expanded = scalar_call_bindings(callee, value, fresh)
                        updates = (*prefix, *expanded[:-1], replace(stmt, args=(target, op, expanded[-1].args[0])))
                        if not collapse_only or repeated_accumulation(Node("for", (*counted, updates), stmt.pos)):
                            yield from updates
                            continue
                hot = in_loop or stmt.kind in LOOPS
                fields = BLOCK_FIELDS.get(stmt.kind, ())
                bound = stmt.args[:2] if stmt.kind == "for" and len(stmt.args[2]) == 1 else None
                yield replace(stmt, args=tuple(tuple(block(arg, hot, bound)) if i in fields else arg
                                                for i, arg in enumerate(stmt.args)))

        name, params, body = fn.args
        return replace(fn, args=(name, params, tuple(block(body))))

    rewritten = tuple(map(rewrite, functions))
    return functions if rewritten == functions else reachable_functions(rewritten)


def compact_private_calls(functions, max_nodes=24):
    functions = reachable_functions(functions)
    allowed = {"ret", "set", "if", "var", "num", "un", "bin", "call"}
    choices = {}
    for name, fn in inline_candidates(functions, max_nodes=max_nodes).items():
        if (fn.internal and not fn.tagged_signature
                and all(node.kind in allowed and (node.kind != "call" or node.args[0] in INTRINSICS)
                        for node in nodes(fn.args[2]))):
            choices[name] = fn
    if not choices:
        return functions

    def expressions(value):
        if isinstance(value, tuple):
            return tuple(map(expressions, value))
        if not isinstance(value, Node):
            return value
        args = expressions(value.args)
        if value.kind == "call" and args[0] in choices and all(arg.kind in {"var", "num"} for arg in args[1]):
            _, params, body = choices[args[0]].args
            if len(body) == 1 and body[0].kind == "ret":
                return substitute_scalar(body[0].args[0], dict(zip(params, args[1])))
        return replace(value, args=args)

    def first_call(value):
        path = []
        while value.kind in {"un", "bin"}:
            path.append(value)
            value = value.args[1]
        return value, path

    def rewrite(fn):
        if fn.kind == "extern":
            return fn
        used = bindings(fn)
        next_id = 0

        def fresh(position):
            nonlocal next_id
            while True:
                name = f"_inline{next_id}"
                next_id += 1
                if name not in used:
                    used.add(name)
                    return Node("var", (name,), position)

        def block(body):
            result = []
            for stmt in body:
                fields = BLOCK_FIELDS.get(stmt.kind, ())
                args = tuple(block(arg) if i in fields else expressions(arg) for i, arg in enumerate(stmt.args))
                if stmt.kind == "ret":
                    call, path = first_call(args[0])
                    if call.kind == "call" and call.args[0] in choices:
                        result.extend(expand_return(call, path))
                        continue
                result.append(replace(stmt, args=args))
            return tuple(result)

        def expand_return(call, path):
            prefix, expanded = scalar_call_bindings(choices[call.args[0]], call, fresh)

            def resume(stmt):
                if stmt.kind == "if":
                    test, yes, no = stmt.args
                    return replace(stmt, args=(test, tuple(map(resume, yes)), tuple(map(resume, no))))
                if stmt.kind == "ret":
                    value, = stmt.args
                    for parent in reversed(path):
                        value = replace(parent, args=(parent.args[0], value, *parent.args[2:]))
                    return replace(stmt, args=(value,))
                return stmt

            return (*prefix, *map(resume, expanded))

        name, params, body = fn.args
        return replace(fn, args=(name, params, block(body)))

    return reachable_functions(tuple(map(rewrite, functions)))


def inline_borrowed_expressions(functions, max_nodes=30, *, reserved=()):
    """Expose small immutable byte reads without changing argument evaluation."""
    allowed = {"var", "num", "un", "bin", "len", "load"}
    intrinsics = {"load16", "load32", "load64", "widen", "select"}
    candidates = {}
    for fn in functions:
        name, params, body = fn.args
        if (fn.kind == "fn" and name not in reserved and fn.internal and fn.byte_params and not fn.mut_params
                and not (fn.owns_signature or fn.tagged_signature) and len(body) == 1 and body[0].kind == "ret"):
            candidates[name] = params, body[0].args[0]
    if not candidates:
        return functions

    choices = {}

    def rewrite(value):
        if isinstance(value, tuple):
            return tuple(map(rewrite, value))
        if not isinstance(value, Node):
            return value
        args = rewrite(value.args)
        if value.kind == "call" and (target := choices.get(args[0])):
            params, expression = target
            if all(argument.kind in {"var", "num"} for argument in args[1]):
                return substitute_scalar(expression, dict(zip(params, args[1])))
        return value if args == value.args else replace(value, args=args)

    while candidates:
        before = len(choices)
        for name, (params, expression) in tuple(candidates.items()):
            expanded = rewrite(expression)
            tree = tuple(nodes(expanded))
            if len(tree) <= max_nodes and all(item.kind in allowed or
                    item.kind == "call" and item.args[0] in intrinsics for item in tree):
                choices[name] = params, expanded
                del candidates[name]
        if len(choices) == before:
            break
    if not choices:
        return functions

    rewritten = tuple(rewrite(fn) for fn in functions)
    return functions if rewritten == functions else reachable_functions(rewritten)


def adjacent_private_calls(functions):
    """Propose an order with frequently connected private sections next to each other."""
    output = []
    for private, run in groupby(functions, key=lambda fn: fn.kind == "fn" and fn.internal):
        group = tuple(run)
        if not private or len(group) < 2:
            output.extend(group)
            continue
        remaining = {fn.args[0]: fn for fn in group}
        calls = Counter((name, node.args[0]) for name, fn in remaining.items() for node in nodes(fn.args[2])
                        if node.kind == "call" and node.args[0] in remaining and node.args[0] != name)
        degree = Counter()
        for (caller, callee), count in calls.items():
            degree[caller] += count
            degree[callee] += count
        previous = None
        while remaining:
            # Prefer a backward edge on ties because :< fits in one token in both encodings.
            name = max(remaining, key=lambda candidate: (calls[previous, candidate] + calls[candidate, previous],
                                                         calls[candidate, previous], degree[candidate]))
            output.append(remaining.pop(name))
            previous = name
    return tuple(output)


def payload_update(body, payload):
    if len(body) != 1 or body[0].kind != "set":
        return None
    target, op, rhs = body[0].args
    if target == payload:
        return None
    if op == "=" and rhs.kind == "bin":
        operator, old, value = rhs.args
        if operator + "=" in ASSIGN and old.kind == "var" and old.args == (target,):
            op, rhs = operator + "=", value
    if rhs.kind == "var" and rhs.args == (payload,):
        return target, op
    return None


def returns_option_or_zero(success, failure, payload):
    return (len(success) == len(failure) == 1 and success[0].kind == failure[0].kind == "ret"
            and success[0].args[0].kind == "var" and success[0].args[0].args == (payload,)
            and failure[0].args[0].kind == "num" and failure[0].args[0].args == (0,))


def scalar_forwarder(fn, externals):
    _, params, body = fn.args
    if fn.byte_params or fn.owns_signature or fn.tagged_signature or len(body) != 1 or body[0].kind != "ret":
        return None
    value, = body[0].args
    if value.kind == "call" and value.args[0] in externals:
        name, operands = value.args
        if len(operands) == len(params) and all(
                arg.kind == "var" and arg.args == (param,) for arg, param in zip(operands, params)):
            return name
    return None


def scalar_bitwise_fold(fn):
    """Find a wrapping sum of total bitwise terms over a counted range."""
    _, params, body = fn.args
    if len(params) != 2 or fn.byte_params or fn.tagged_signature or fn.owns_signature:
        return None
    match body:
        case (Node("set", (acc, "=", Node("num", (initial,)))),
              Node("for", (index, Node("var", (bound,)), (Node("set", (target, "+=", expression)),))),
              Node("ret", (Node("var", (result,)),))) if acc == target == result and acc not in (*params, index):
            pass
        case _:
            return None
    match expression:
        case Node("bin", ("&" | "|" | "^" as op, Node("var", (a,)), Node("var", (b,)))):
            key = b if a == index else a if b == index else None
        case _:
            return None
    if index in params or (bound, key) not in (params, params[::-1]):
        return None
    return initial, op, bound == params[0]


def byte_reduction(args):
    index, end, body = args
    if end.kind != "len" or end.args[0].kind != "var" or len(body) != 1 or body[0].kind != "set":
        return None
    view = end.args[0].args[0]
    name, op, rhs = body[0].args
    if op == "=" and rhs.kind == "bin":
        operator, left, right = rhs.args
        if operator == "+" and left.kind == "var" and left.args == (name,):
            op, rhs = "+=", right
    if name != index and op == "+=" and rhs.kind == "load":
        source, offset = rhs.args
        if source.kind == offset.kind == "var" and source.args == (view,) and offset.args == (index,):
            return name, view
    return None


def indexed_byte_product(args, scope):
    """Find a wrapping sum of index times byte, optionally skipping zero bytes."""
    index, end, body = args
    if end.kind != "len" or end.args[0].kind != "var" or not body or body[-1].kind != "set":
        return None
    view, = end.args[0].args
    target = body[-1].args[0]
    if target not in scope or target == index:
        return None
    term = added_value(body[-1], target)
    if not term or term.kind != "bin" or term.args[0] != "*":
        return None
    _, a, b = term.args
    if a.kind == "var" and a.args == (index,):
        byte = b
    elif b.kind == "var" and b.args == (index,):
        byte = a
    else:
        return None

    def byte_at_index(node):
        return (node.kind == "load" and all(operand.kind == "var" for operand in node.args)
                and tuple(operand.args[0] for operand in node.args) == (view, index))

    if len(body) == 1:
        return (target, view) if byte_at_index(byte) else None
    if len(body) > 3 or byte.kind != "var" or byte.args[0] in scope or byte.args == (index,):
        return None
    first = body[0]
    if first.kind != "set" or first.args[:2] != (byte.args[0], "=") or not byte_at_index(first.args[2]):
        return None
    if len(body) == 3:
        test = jump_test(body[1], "continue", 0)
        match test:
            case Node("un", ("!", Node("var", operand))) if operand == byte.args:
                pass
            case Node("bin", ("==", a, b)) if (
                    (a.kind == "num" and a.args == (0,) and b.kind == "var" and b.args == byte.args)
                    or (b.kind == "num" and b.args == (0,) and a.kind == "var" and a.args == byte.args)):
                pass
            case _:
                return None
    return target, view


def borrowed_prefix_sum(fn):
    """Recognize a stackless sum of min(view length, a small constant) bytes."""
    _, params, body = fn.args
    if len(params) != 1 or fn.byte_params != (0,) or fn.tagged_signature or fn.owns_signature:
        return None
    match body:
        case (Node("set", (accumulator, "=", Node("num", (0,)))),
              Node("for", (index, end, loop)), Node("ret", (Node("var", (result,)),))) if result == accumulator:
            operands = min_selection_operands(end)
            if operands is None:
                return None
            for length, bound in (operands, operands[::-1]):
                if (bound.kind == "num" and 0 < bound.args[0] <= 16
                        and byte_reduction((index, length, loop)) == (accumulator, params[0])):
                    return bound.args[0]
    return None


def jump_test(statement, kind, depth):
    match statement:
        case Node("if", (test, (Node(jump, (level,)),), ())) if jump == kind and level == depth:
            return test
    return None


def paired_byte_reduction(args):
    index, end, body = args
    views = loop_length_views(end)
    if len(views) != 2 or len(body) != 1 or body[0].kind != "set":
        return None
    target = body[0].args[0]
    term = added_value(body[0], target)
    if target == index or term is None:
        return None

    def view_name(value):
        match value:
            case Node("load", (Node("var", (view,)), Node("var", (offset,)))) if offset == index:
                return view
        return None

    match term:
        case Node("bin", ("^", left, right)):
            a, b = view_name(left), view_name(right)
            if {a, b} == set(views):
                return "xor", target, a, b
        case Node("call", ("select", (Node("bin", (comparison, left, right)),
                                      Node("bin", ("-", x, y)), Node("bin", ("-", u, v))))) \
                if comparison in {">", ">=", "<", "<="}:
            a, b = view_name(left), view_name(right)
            if {a, b} == set(views):
                larger, smaller = (a, b) if comparison in {">", ">="} else (b, a)
                if (view_name(x), view_name(y), view_name(u), view_name(v)) == (larger, smaller, smaller, larger):
                    return "difference", target, a, b
    return None


def utf8_tail_table(fn):
    """Recognize the continuation-table loop over a borrowed view and two scalar cursors."""
    _, params, body = fn.args
    if (fn.kind != "fn" or params != ("a", "b", "c") or fn.byte_params != (0,) or fn.mut_params
            or fn.owns_signature or fn.tag_result != "option" or fn.tag_params):
        return None
    if len(body) != 3 or body[1].kind != "while" or len(body[1].args[1]) not in (13, 14):
        return None
    statement = body[1].args[1][5]
    if statement.kind != "set" or statement.args[2].kind != "load":
        return None
    table = statement.args[2].args[0]
    if table.kind != "bytes" or len(table.args[0]) != 128:
        return None

    def var(name):
        return ["var", name]

    def num(value):
        return ["num", str(value)]

    def binary(op, left, right):
        return ["bin", op, left, right]

    def reject(test):
        return ["if", test, [["ret", ["variant", "J", []]]], []]

    def load(index):
        return ["load", var("a"), index]

    cursor, n, lead, descriptor, width, group = map(var, "bdefgh")
    steps = [
        ["set", "e", "=", load(cursor)],
        ["set", "b", "+=", num(1)],
        ["set", "c", "+=", num(1)],
        ["if", binary("<", lead, num(128)), [["continue", 0]], []],
        reject(binary("<", lead, num(194))),
        ["set", "f", "=", ["load", to_ir(table), binary("&", lead, num(63))]],
        ["set", "g", "=", binary("&", descriptor, num(3))],
        reject(binary("||", ["un", "!", width], binary(">", width, binary("-", n, cursor)))),
        ["set", "h", "=", binary("-", binary(">>", load(cursor), num(4)), num(8))],
        reject(binary(">", group, num(3))),
        reject(["un", "!", binary("&", binary(">>", descriptor, binary("+", group, num(4))), num(1))]),
    ]
    def tail_mismatch(offset):
        byte = load(binary("+", cursor, offset))
        return binary("!=", binary("&", byte, num(192)), num(128))

    if len(body[1].args[1]) == 13:
        offset = binary("+", var("i"), num(1))
        steps.append(["for", "i", binary("-", width, num(1)), [reject(tail_mismatch(offset))]])
    else:
        for op, total, offset in ((">=", 2, 1), ("==", 3, 2)):
            steps.append(reject(binary("&&", binary(op, width, num(total)), tail_mismatch(num(offset)))))
    steps.append(["set", "b", "+=", width])
    expected = [
        ["set", "d", "=", ["len", var("a")]],
        ["while", binary("<", cursor, n), steps],
        ["ret", ["variant", "H", [var("c")]]],
    ]
    return table.args[0] if to_ir(body) == expected else None


def utf8_triples_table(table):
    """Check that the three-byte leads use the standard continuation bounds."""
    return bytes.fromhex(table)[0x20:0x30] == bytes((0xc2,) + (0xf2,) * 12 + (0x32, 0xf2, 0xf2))


def ascii_prefix_entry(fn):
    """Identify bounded scans over ASCII or nonzero ASCII prefixes."""
    _, params, body = fn.args
    if (fn.kind != "fn" or len(params) != 1 or fn.byte_params != (0,) or fn.mut_params
            or fn.owns_signature or fn.tagged_signature):
        return None
    match body:
        case (Node("for", (index, Node("len", (Node("var", (source,)),)), (
                    Node("if", (test, (Node("ret", (Node("var", (result,)),)),), ())),))),
              Node("ret", (Node("len", (Node("var", (fallback,)),)),))):
            if (source, fallback) != params * 2 or index != result:
                return None
        case _:
            return None
    match test:
        case Node("bin", ("&", load, Node("num", (128,)))):
            mode = "ascii"
        case Node("bin", (">", Node("bin", ("-", load, Node("num", (1,)))), Node("num", (126,)))):
            mode = "text"
        case _:
            return None
    match load:
        case Node("load", (Node("var", (view,)), Node("var", (offset,)))) if view == source and offset == index:
            return mode
    return None


def affix_view_result(view, part, suffix):
    data, other = ["var", view], ["var", part]
    length = ["len", other]
    span = (["slice", data, ["num", "0"], ["bin", "-", ["len", data], length]]
            if suffix else ["tail", data, length])
    return ["ret", ["option_view", span]]


def fuse_affix_strips(functions):
    """Fuse private comparisons used exclusively to return trimmed views."""
    by_name = {fn.args[0]: fn for fn in functions}
    candidates = defaultdict(list)
    for fn in functions:
        name, params, body = fn.args
        if (not fn.internal or fn.byte_params != (0, 1) or len(params) != 2 or fn.mut_params
                or fn.owns_signature or fn.tag_params or fn.tag_result != "qV"):
            continue
        match body:
            case (Node("if", (Node("un", ("!", Node("call", (callee, operands)))), (miss,), ())), hit):
                pass
            case _:
                continue
        if to_ir(operands) != [["var", param] for param in params] or to_ir(miss) != ["ret", ["option_view"]]:
            continue
        comparator = by_name.get(callee)
        if comparator is None or not comparator.internal:
            continue
        if not (entry := byte_prefix_entry(comparator)) or entry[2] or entry[0] != comparator.args[1][0]:
            continue
        if to_ir(hit) != affix_view_result(*params, entry[3]):
            continue
        compare_params = comparator.args[1]
        guard, *setup, loop, _ = comparator.args[2]
        step, = loop.args[2]
        guard = replace(guard, args=(guard.args[0], (miss,), ()))
        step = replace(step, args=(step.args[0], (miss,), ()))
        loop = replace(loop, args=(*loop.args[:2], (step,)))
        hit = substitute_scalar(hit, dict(zip(params, (Node("var", (p,), fn.pos) for p in compare_params))))
        candidates[callee].append((name, replace(fn, args=(name, compare_params, (guard, *setup, loop, hit)))))
    if not candidates:
        return functions
    uses = Counter(node.args[0] for fn in functions for node in nodes(fn.args[2]) if node.kind == "call")
    replacements, aliases, removed = {}, {}, set()
    for callee, wrappers in candidates.items():
        if uses[callee] != len(wrappers):
            continue
        name, body = wrappers[0]
        replacements[name] = body
        aliases.update((wrapper, name) for wrapper, _ in wrappers[1:])
        removed.add(callee)
    if not replacements:
        return functions

    def redirect(node):
        if isinstance(node, tuple):
            return tuple(map(redirect, node))
        if not isinstance(node, Node):
            return node
        args = redirect(node.args)
        if node.kind == "call" and args[0] in aliases:
            args = aliases[args[0]], args[1]
        return node if args == node.args else replace(node, args=args)

    kept = tuple(replacements.get(fn.args[0], fn) for fn in functions
                 if fn.args[0] not in removed and fn.args[0] not in aliases)
    return tuple(map(redirect, kept)) if aliases else kept


def byte_prefix_entry(fn, *, ascii_case=False, affix=False):
    """Recognize a bounded byte prefix, suffix, or equality test."""
    _, params, body = fn.args
    if (fn.kind != "fn" or len(params) != 2 or fn.byte_params != (0, 1) or fn.mut_params
            or fn.owns_signature or fn.tag_params or fn.tag_result != ("qV" if affix else "")):
        return None
    miss_kind = ["ret", ["option_view"]] if affix else ["ret", ["num", "0"]]
    match body:
        case (Node("if", (guard, (miss,), ())),
              *setup,
              Node("for", (index, end, steps)),
              Node("ret", _) as hit):
            pass
        case _:
            return None
    match guard, end:
        case (Node("bin", (">" | "!=", Node("len", (Node("var", (prefix,)),)), Node("len", (Node("var", (view,)),)))),
              Node("len", (Node("var", (limit,)),))) if prefix == limit and {prefix, view} == set(params):
            exact = guard.args[0] == "!="
        case _:
            return None
    if (affix and (exact or ascii_case or view != params[0])) or to_ir(miss) != miss_kind:
        return None
    if to_ir(hit) != (affix_view_result(view, prefix, bool(setup)) if affix else ["ret", ["num", "1"]]):
        return None
    offset = None
    if setup:
        match setup:
            case [Node("set", (offset, "=", Node("bin", ("-", Node("len", (Node("var", (a,)),)),
                                                         Node("len", (Node("var", (b,)),))))))] \
                    if (a, b) == (view, prefix) and offset not in (a, b, index) and not (exact or ascii_case):
                pass
            case _:
                return None
    if ascii_case:
        if exact or len(steps) != 4 or any(step.kind != "set" for step in steps[:3]):
            return None
        left, right, folded = (step.args[0] for step in steps[:3])
        if len({left, right, folded, view, prefix, index}) != 6:
            return None
        vi, la, lb, lower = (["var", reg] for reg in (index, left, right, folded))
        xor = ["bin", "^", la, lb]
        delta = ["bin", "-", lower, ["num", "97"]]
        opposite_case = ["bin", "&&", ["bin", "==", xor, ["num", "32"]],
                         ["bin", "<=", delta, ["num", "25"]]]
        case_mismatch = ["bin", "||", ["bin", "!=", xor, ["num", "32"]],
                         ["bin", ">", delta, ["num", "25"]]]
        expected = [
            ["set", left, "=", ["load", ["var", view], vi]],
            ["set", right, "=", ["load", ["var", prefix], vi]],
            ["set", folded, "=", ["bin", "|", lb, ["num", "32"]]],
        ]
        actual = to_ir(steps)
        if actual[:3] == expected:
            for mismatch in (["un", "!", opposite_case], case_mismatch):
                different = ["bin", "&&", ["bin", "!=", la, lb], mismatch]
                if actual[3] == ["if", different, [["ret", ["num", "0"]]], []]:
                    return view, prefix, False, False
        return None

    match steps:
        case (Node("if", (different, (missing,), ())),) if to_ir(missing) == miss_kind:
            pass
        case _:
            return None
    match different:
        case Node("bin", ("!=", Node("load", (Node("var", (left,)), i)),
                                Node("load", (Node("var", (right,)), j)))) if {left, right} == {view, prefix}:
            if left == prefix:
                i, j = j, i
            if j.kind != "var" or j.args != (index,):
                return None
            if offset is None and i.kind == "var" and i.args == (index,):
                return view, prefix, exact, False
            match i:
                case Node("bin", ("+", Node("var", (a,)), Node("var", (b,)))) if offset and {a, b} == {index, offset}:
                    return view, prefix, False, True
    return None


def borrowed_prefix_copy(fn):
    """Match an initial copy between two views checked for disjointness at entry."""
    _, params, body = fn.args
    if len(fn.byte_params) != 2 or not fn.mut_params or not body:
        return None
    stmt = body[0]
    match stmt:
        case Node("for", (index, limit, (
            Node("store", (dest, Node("var", (i,)),
                           Node("load", (Node("var", (source,)), Node("var", (j,)))))),))):
            if index != i or index != j:
                return None
        case Node("split", (dest, limit, head, _, (
            Node("copy", (target, Node("slice", (Node("var", (source,)), Node("num", (0,)),
                                                Node("len", (Node("var", (view,)),)))))),))):
            if head != target or head != view:
                return None
        case _:
            return None
    if (dest != source and {dest, source} == {params[i] for i in fn.byte_params}
            and params.index(dest) in fn.mut_params and {dest, source} == set(loop_length_views(limit))):
        return stmt, dest, source, limit
    return None


def borrowed_prefix_copy_leaf(fn):
    _, params, body = fn.args
    if (len(params) != 2 or len(body) != 2 or body[1].kind != "ret"
            or fn.owns_signature or fn.tagged_signature):
        return None
    if not (copy := borrowed_prefix_copy(fn)):
        return None
    _, dest, _, limit = copy
    operands = min_selection_operands(limit)
    if not operands or any(operand.kind != "len" for operand in operands):
        return None
    result, = body[1].args
    match result:
        case Node("len", (Node("var", (name,)),)) if name in params:
            return params.index(dest), "len", params.index(name)
        case Node("num", (value,)):
            return params.index(dest), "literal", value
        case _ if to_ir(result) == to_ir(limit):
            return params.index(dest), "count", None
    return None


def compact_prefix_copies(functions):
    """Offer the counted form of an initial split/copy to the Tape packer."""
    packed = []
    for fn in functions:
        copy = borrowed_prefix_copy(fn)
        if copy and copy[0].kind == "split":
            stmt, dest, source, limit = copy
            index = stmt.args[2]  # The split's head was a fresh scoped binding.
            offset = Node("var", (index,), stmt.pos)
            byte = Node("load", (Node("var", (source,), stmt.pos), offset), stmt.pos)
            write = Node("store", (dest, offset, byte), stmt.pos)
            loop = Node("for", (index, limit, (write,)), stmt.pos)
            name, params, body = fn.args
            fn = replace(fn, args=(name, params, (loop, *body[1:])))
        packed.append(fn)
    return tuple(packed)


def paired_reduction_entry(fn):
    """Recognize a whole function that sums a pair of read-only byte views."""
    _, params, body = fn.args
    if (len(params) != 2 or fn.byte_params != (0, 1) or fn.mut_params
            or fn.tagged_signature or fn.owns_signature or len(body) != 3):
        return None
    match body:
        case (Node("set", (accumulator, "=", Node("num", (0,)))),
              Node("for", args), Node("ret", (Node("var", (result,)),))):
            if accumulator == result and (pair := paired_byte_reduction(args)):
                operation, target, left, right = pair
                if target == accumulator and {left, right} == set(params):
                    return operation
    return None


def scan_bounds(test, operator):
    match test:
        case Node("bin", (op, Node("var", (index,)), Node("len", (Node("var", (view,)),)))) if op == operator:
            return index, view
    return None


def added_value(statement, target):
    match statement:
        case Node("set", (name, "+=", value)) if name == target:
            return value
        case Node("set", (name, "=", Node("bin", ("+", Node("var", (left,)), value)))) if name == left == target:
            return value
    return None


def compact_counted_guards(functions):
    """Offer a guarded addition in place of a skip followed by a loop-tail addition."""
    def visit(value):
        if isinstance(value, tuple):
            return tuple(map(visit, value))
        if not isinstance(value, Node):
            return value
        args = visit(value.args)
        if value.kind == "for":
            index, end, steps = args
            if (len(steps) >= 2 and steps[-1].kind == "set"
                    and added_value(steps[-1], steps[-1].args[0]) is not None
                    and (test := jump_test(steps[-2], "continue", 0)) is not None):
                if test.kind == "bin" and test.args[0] in COMPARISON_COMPLEMENTS:
                    op, left, right = test.args
                    active = replace(test, args=(COMPARISON_COMPLEMENTS[op], left, right))
                else:
                    active = Node("un", ("!", test), test.pos)
                branch = Node("if", (active, (steps[-1],), ()), steps[-2].pos)
                args = index, end, (*steps[:-2], branch)
        return value if args == value.args else replace(value, args=args)

    return visit(tuple(functions))


def predicated_update(statement):
    """Extract a conditional scalar update and the operand used on each path."""
    if statement.kind != "if":
        return None
    test, yes, no = statement.args
    if len(yes) != 1 or yes[0].kind != "set":
        return None

    def update(node):
        name, op, value = node.args
        if op == "=" and value.kind == "bin":
            operator, left, right = value.args
            if left.kind == "var" and left.args == (name,):
                return name, operator + "=", right
        return name, op, value

    target, op, selected = update(yes[0])
    identities = {"+=": 0, "-=": 0, "^=": 0, "|=": 0, "&=": MAX, "*=": 1}
    if op not in identities:
        return None
    if not no:
        fallback = Node("num", (identities[op],), statement.pos)
    elif len(no) == 1 and no[0].kind == "set":
        alt_target, alt_op, fallback = update(no[0])
        if (alt_target, alt_op) != (target, op):
            return None
    else:
        return None
    return target, op, test, selected, fallback


def reduction_bound(end, scalars, block, position):
    """Find an in-bounds proof through dominating scalar assignments."""
    proof = end
    for i in range(position - 1, -1, -1):
        statement = block[i]
        if proof.kind != "var" or statement.kind != "set":
            break
        name, assign, value = statement.args
        if name not in scalars:
            break
        if proof.args == (name,):
            if assign != "=":
                break
            proof = value
        elif total_index_bound(value) is None:
            break
    return proof


def word_sum_reduction(args, scope, scalars, block, position):
    """Prove a wrapping u64 sum over a contiguous prefix of complete words."""
    index, end, body = args
    if not 1 <= len(body) <= 3 or body[-1].kind != "set":
        return None
    target = body[-1].args[0]
    if target not in scalars or target == index or (term := added_value(body[-1], target)) is None:
        return None
    for statement in reversed(body[:-1]):
        if statement.kind != "set":
            return None
        name, op, value = statement.args
        if op != "=" or name == index or name in scope:
            return None
        variables = [node for node in nodes(term) if node.kind == "var"]
        if sum(node.args == (name,) for node in variables) != 1:
            return None
        bindings = {node.args[0]: node for node in variables}
        bindings[name] = value
        term = substitute_scalar(term, bindings)
    match term:
        case Node("call", (load, (Node("var", (view,)), offset))):
            pass
        case _:
            return None
    width = WORD_LOADS.get(load) or ELEMENT_LOADS.get(load)
    if width not in (2, 4, 8) or view not in scope or view in scalars:
        return None
    shift = width.bit_length() - 1
    if load in ELEMENT_LOADS:
        if offset.kind != "var" or offset.args != (index,):
            return None
    elif offset.kind == "bin":
        op, left, right = immediate_on_right(offset.args)
        scale = shift if op == "<<" else width if op == "*" else None
        if left.kind != "var" or left.args != (index,) or right.kind != "num" or right.args != (scale,):
            return None
    else:
        return None
    proof = reduction_bound(end, scalars, block, position)
    if view not in loop_length_views(proof, shift):
        return None
    limit = min(map(scalar_upper_bound, min_selection_operands(proof) or (proof,)))
    if limit < 16 // width:
        return None
    return target, view, width, load in BIG_ENDIAN_LOADS, limit


def byte_product_reduction(args, scope, scalars, block, position):
    """Prove a dot product of narrow affine expressions over byte views."""
    index, end, body = args
    if not 1 <= len(body) <= 5 or body[-1].kind != "set":
        return None
    target = body[-1].args[0]
    if target not in scalars or (term := added_value(body[-1], target)) is None:
        return None
    for statement in reversed(body[:-1]):
        if statement.kind != "set":
            return None
        local, op, value = statement.args
        if op != "=" or local == index or local in scope:
            return None
        bindings = {node.args[0]: node for node in nodes(term) if node.kind == "var"}
        if local not in bindings:
            return None
        bindings[local] = value
        term = substitute_scalar(term, bindings)
    if term.kind != "bin" or term.args[0] != "*":
        return None

    proof = reduction_bound(end, scalars, block, position)
    safe_views = set(loop_length_views(proof)) - scalars
    safe_views.intersection_update(scope)
    limit = min(map(scalar_upper_bound, min_selection_operands(proof) or (proof,)))
    if limit < 16:
        return None

    def source(value):
        match value:
            case Node("load", (Node("var", (view,)), Node("var", (offset,)))) if (
                offset == index and view in safe_views
            ):
                return view
        return None

    def affine(value):
        if view := source(value):
            return view, None, 0
        if value.kind != "bin":
            return None
        op, left, right = value.args
        if op == "+" and left.kind == "num":
            left, right = right, left
        base = source(left)
        if base is None:
            return None
        if op == "-" and (other := source(right)) is not None:
            return base, other, 0
        if op not in {"+", "-"} or right.kind != "num":
            return None
        bias = right.args[0]
        if bias >= 1 << 63:
            bias -= 1 << 64
        if not -255 <= bias <= 255:
            return None
        return base, None, bias if op == "+" else -bias

    left, right = map(affine, term.args[1:])
    if left is None or right is None:
        return None
    if len({view for view in (*left[:2], *right[:2]) if view is not None}) > 2:
        return None
    return target, left, right, limit


def byte_xor_reduction(args, scope, scalars, block, position, *, minimum):
    """Find a byte prefix reduction with a stable accumulator and no other effects."""
    index, end, body = args
    if not 1 <= len(body) <= 2 or body[-1].kind != "set":
        return None
    target, op, value = body[-1].args
    if target not in scalars or target == index:
        return None
    if op == "=" and value.kind == "bin" and value.args[0] == "^":
        _, left, right = value.args
        if right.kind == "var" and right.args == (target,):
            left, right = right, left
        if left.kind != "var" or left.args != (target,):
            return None
        value = right
    elif op != "^=":
        return None
    if len(body) == 2:
        first = body[0]
        if (first.kind != "set" or first.args[1] != "=" or first.args[0] in scope or first.args[0] == index
                or value.kind != "var" or value.args != first.args[:1]):
            return None
        value = first.args[2]
    match value:
        case Node("load", (Node("var", (view,)), Node("var", (offset,)))) if offset == index:
            proof = reduction_bound(end, scalars, block, position)
            if (view in loop_length_views(proof)
                    and min(map(scalar_upper_bound, min_selection_operands(proof) or (proof,))) >= minimum):
                return target, view
    return None


def reflected_crc_table(polynomial, width):
    table = []
    for value in range(1 << width):
        for _ in range(width):
            value = (value >> 1) ^ (polynomial if value & 1 else 0)
        table.append(value)
    return tuple(table)


def reflected_crc32(fn):
    """Verify a byte-wise reflected recurrence, including every table entry or bit step."""
    _, params, body = fn.args
    if (len(params) not in (1, 2) or fn.byte_params != (0,) or fn.mut_params
            or fn.owns_signature or fn.tagged_signature or len(body) != 3):
        return None

    def var(name):
        return ["var", name]

    def num(value):
        return ["num", str(value)]

    def binary(op, left, right):
        return ["bin", op, left, right]

    mask = num(0xffffffff)

    def finalized(value):
        return binary("&", ["un", "~", value], mask)

    match to_ir(body):
        case [["set", crc, "=", initial], ["for", index, end, steps], ["ret", result]]:
            pass
        case _:
            return None
    value = var(crc)
    view = var(params[0])
    if (crc in params or index in (*params, crc) or initial != (mask if len(params) == 1 else finalized(var(params[1])))
            or end != ["len", view] or result not in (finalized(value), binary("^", value, mask))):
        return None
    byte = ["load", view, var(index)]
    if not steps or steps[0] not in (["set", crc, "^=", byte], ["set", crc, "=", binary("^", value, byte)]):
        return None
    shift = binary(">>", value, num(1))
    low = binary("&", value, num(1))
    match steps[1:]:
        case [["for", bit, ["num", "8"], [["if", test, yes, no]]]]:
            if (bit in (*params, crc, index) or test not in (low, binary("==", low, num(1)))
                    or no not in ([["set", crc, ">>=", num(1)]], [["set", crc, "=", shift]])):
                return None
            match yes:
                case [["set", target, "=", ["bin", "^", shifted, ["num", polynomial]]]] if target == crc and shifted == shift:
                    number = int(polynomial)
                    return number if 0 < number <= 0xffffffff else None
        case [first, second] if first == second:
            match first:
                case ["set", target, "=", ["bin", "^", shifted, ["call", "_element32", [["bytes", payload], lookup]]]]:
                    if (target == crc and shifted == binary(">>", value, num(4))
                            and lookup == binary("&", value, num(15)) and len(payload) == 128):
                        table = unpack("<16I", bytes.fromhex(payload))
                        polynomial = table[8]
                        if polynomial and table == reflected_crc_table(polynomial, 4):
                            return polynomial
    return None


def byte_extremum_reduction(args, scalars, block, position):
    """Recognize a minimum or maximum over an in-bounds byte prefix."""
    index, end, body = args
    local = source = None

    def direct_read(value):
        match value:
            case Node("load", (Node("var", (view,)), Node("var", (offset,)))) if offset == index:
                return view
        return None

    if len(body) == 2 and body[0].kind == "set":
        local, assign, read = body[0].args
        source = direct_read(read)
        if assign != "=" or local in scalars or local == index or source is None:
            return None
        body = body[1:]
    if len(body) != 1:
        return None
    update = body[0]
    inverted = False
    match update:
        case Node("if", (test, (Node("set", (target, "=", selected)),), ())):
            pass
        case Node("set", (target, "=", Node("call", ("select", (test, yes, no))))):
            if yes.kind == "var" and yes.args == (target,):
                selected, inverted = no, True
            elif no.kind == "var" and no.args == (target,):
                selected = yes
            else:
                return None
        case _:
            return None
    if target not in scalars or target == index:
        return None

    def byte_view(value):
        if local is not None and value.kind == "var" and value.args == (local,):
            return source
        return direct_read(value)

    view = byte_view(selected)
    if view is None or (source is not None and view != source):
        return None
    while test.kind == "un" and test.args[0] == "!":
        test = test.args[1]
        inverted = not inverted
    if test.kind != "bin" or test.args[0] not in {"<", "<=", ">", ">="}:
        return None
    op, left, right = test.args
    reversed_operands = False
    if left.kind == "var" and left.args == (target,):
        left, right = right, left
        reversed_operands = True
    if right.kind != "var" or right.args != (target,) or byte_view(left) != view:
        return None
    proof = reduction_bound(end, scalars, block, position)
    if view not in loop_length_views(proof):
        return None
    maximum = (op in {">", ">="}) ^ reversed_operands ^ inverted
    bounds = min_selection_operands(proof) or (proof,)
    limit = min((size for term in bounds if (size := total_index_bound(term)) is not None), default=MAX)
    return target, view, maximum, limit


def byte_interval(test, element_view, invert):
    """Reduce a byte interval to a wrapping offset and unsigned span."""
    op, left, right = test.args
    if op in {"<=", ">"} and right.kind == "num":
        match left:
            case Node("bin", ("-", value, Node("num", (low,)))) if (view := element_view(value)) is not None:
                high = low + right.args[0]
                if 0 < low <= high <= 255:
                    return view, low, high, invert != (op == ">")
    if op not in {"&&", "||"}:
        return None
    outside = op == "||"
    bounds = []
    for clause in (left, right):
        if clause.kind != "bin":
            return None
        cmp, value, limit = clause.args
        if value.kind == "num":
            value, limit = limit, value
            cmp = {"<": ">", ">": "<", "<=": ">=", ">=": "<="}.get(cmp, cmp)
        if limit.kind != "num" or (view := element_view(value)) is None:
            return None
        bounds.append((view, COMPARISON_COMPLEMENTS.get(cmp) if outside else cmp, limit.args[0]))
    bounds.sort(key=lambda term: term[1] in {"<", "<="})
    (view, lower, low), (other, upper, high) = bounds
    if view != other or lower not in {">", ">="} or upper not in {"<", "<="}:
        return None
    low += lower == ">"
    high -= upper == "<"
    if 0 < low <= high <= 255:
        return view, low, high, invert != outside
    return None


def masked_element_reduction(args, scalars, width, block, position, *, byte_ranges=False):
    """Recognize unsigned sums and counts over a proved in-bounds prefix."""
    index, end, body = args
    if not body:
        return None

    element_read = f"_element{width}"

    def indexed_view(node):
        match node:
            case Node("load", (Node("var", (source,)), Node("var", (position,)))) if width == 8 and position == index:
                return source
            case Node("call", (name, (Node("var", (source,)), Node("var", (position,))))) if (
                    width != 8 and name == element_read and position == index):
                return source
        return None

    local = None
    source = None
    if len(body) > 1 and body[0].kind == "set":
        local, assign, read = body[0].args
        source = indexed_view(read)
        if assign != "=" or local in scalars or local == index or source is None:
            return None
        body = body[1:]
    def element_view(value):
        return source if local is not None and value.kind == "var" and value.args == (local,) else indexed_view(value)

    zero = Node("num", (0,), body[-1].pos)
    invert = False
    if len(body) == 2 and (test := jump_test(body[0], "continue", 0)) is not None and body[1].kind == "set":
        target = body[1].args[0]
        selected = added_value(body[1], target)
        fallback = zero
        invert = True
    elif len(body) != 1:
        return None
    elif branch := predicated_update(body[0]):
        target, op, test, selected, fallback = branch
        if op != "+=":
            return None
    elif body[0].kind == "set":
        target = body[0].args[0]
        term = added_value(body[0], target)
        if term is None:
            return None
        fallback = zero
        if term.kind == "call" and term.args[0] == "select":
            test, selected, fallback = term.args[1]
        elif term.kind == "bin" and term.args[0] in {"*", "&"}:
            op, left, right = term.args
            selected, test = (left, right) if element_view(left) is not None else (right, left)
            if op == "&":
                if test.kind != "un" or test.args[0] != "-":
                    return None
                test = test.args[1]
        else:
            test = term
            selected = Node("num", (1,), term.pos)
    else:
        return None

    if selected is None or target not in scalars:
        return None
    if selected.kind == "num" and selected.args == (0,):
        selected, fallback = fallback, selected
        invert = not invert
    if fallback.kind != "num" or fallback.args != (0,):
        return None
    while test.kind == "un" and test.args[0] == "!":
        test = test.args[1]
        invert = not invert
    if test.kind != "bin":
        return None
    low = 0
    if byte_ranges and width == 8 and (interval := byte_interval(test, element_view, invert)):
        view, low, high, outside = interval
        op = ">" if outside else "<="
        right = Node("num", (high - low,), test.pos)
    else:
        op, left, right = test.args
        if op not in COMPARISON_COMPLEMENTS:
            return None
        if invert:
            op = COMPARISON_COMPLEMENTS[op]
        if element_view(right) is not None:
            left, right = right, left
            op = {"<": ">", "<=": ">=", ">": "<", ">=": "<="}.get(op, op)
        view = element_view(left)
    count = selected.kind == "num" and selected.args == (1,)
    if view is None or (source is not None and view != source) or (not count and element_view(selected) != view):
        return None
    if right.kind != "num" and (right.kind != "var" or right.args[0] not in scalars - {target}):
        return None

    # Prove a cached bound using its reaching assignment. Stop at changes
    # that can leave the bound referring to a previous version of the view.
    proof = reduction_bound(end, scalars, block, position)
    if view not in loop_length_views(proof, (width // 8).bit_length() - 1):
        return None
    return target, view, op, right, count, proof, low


def scan_iterations(test, body, scope):
    bounds = scan_bounds(test, "<")
    if bounds:
        return bounds, body, 0, None
    if test.kind != "num" or not test.args[0] or not body:
        return None
    bounds = scan_bounds(jump_test(body[0], "break", 0), ">=")
    if bounds is None:
        return None
    match body[1:]:
        case (Node("set", (quota, "=", Node("num", (0,)))),
              Node("while", (Node("bin", ("<", Node("var", (counter,)), Node("num", (count,)))), inner))):
            # A private positive quota may only restart an otherwise identical iteration.
            if (counter == quota and quota not in scope and count and len(inner) >= 2
                    and scan_bounds(jump_test(inner[0], "break", 1), ">=") == bounds):
                match added_value(inner[-1], quota):
                    case Node("num", (1,)):
                        return bounds, inner[1:-1], 1, quota
    return bounds, body[1:], 0, None


def byte_scan(test, body, scope):
    plan = scan_iterations(test, body, scope)
    return match_byte_scan(plan, scope) if plan else None


def match_byte_scan(plan, scope):
    (index, view), core, depth, quota = plan
    if index not in scope or not 4 <= len(core) <= 6:
        return None
    load, advance, *checks, update, stop = core
    match load, added_value(advance, index):
        case (Node("set", (byte, "=", Node("load", (Node("var", (src,)), Node("var", (offset,)))))),
              Node("num", (1,))) if (src, offset) == (view, index) and byte not in scope and byte != quota:
            pass
        case _:
            return None
    match jump_test(stop, "break", depth):
        case Node("bin", (">=", Node("var", (total,)), Node("var", (limit,)))) if (
                total != index and total in scope and limit in scope and limit not in (total, index)):
            pass
        case _:
            return None
    match added_value(update, total):
        case Node("var", (value,)) if value == byte:
            pass
        case _:
            return None

    guards = []
    for check in checks:
        for kind in ("break", "continue"):
            match jump_test(check, kind, depth):
                case Node("bin", ("==", Node("var", (name,)), Node("num", (value,)))) if name == byte and value < 256:
                    guards.append((kind, value))
                    break
                case Node("un", ("!", Node("var", (name,)))) if name == byte:
                    guards.append((kind, 0))
                    break
        else:
            return None
    return index, view, total, limit, guards


def flatten_byte_scan(test, body, scope):
    plan = scan_iterations(test, body, scope)
    if not plan or plan[2] != 1 or not match_byte_scan(plan, scope):
        return None
    bound = jump_test(body[0], "break", 0)
    test = replace(bound, args=("<", *bound.args[1:]))
    steps = []
    for statement in plan[1]:
        if statement.kind == "if":
            condition, (jump,), no = statement.args
            statement = replace(statement, args=(condition, (replace(jump, args=(0,)),), no))
        steps.append(statement)
    return test, tuple(steps)
