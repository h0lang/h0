"""Lower checked Tape directly to little-endian RV64IMC."""
from bisect import bisect_left
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from itertools import accumulate
from struct import pack

from h0_opt import (COMPARISON_COMPLEMENTS, alternating_byte_pair, argument_selection, ascii_prefix_entry, balance_dense_returns, bit_field, bitwise_divmod_return,
                    borrowed_byte_index, borrowed_byte_store, borrowed_byte_update, borrowed_length_result, borrowed_length_selection, borrowed_prefix_copy,
                    borrowed_prefix_copy_leaf, borrowed_prefix_sum, byte_extremum_reduction, byte_update_loop, byte_predicate_loop,
                    byte_prefix_entry, byte_reduction, byte_xor_reduction,
                    byte_rotate_xor_pattern, byte_scan, combine_unsigned_width_checks, counted_index_sum, fold_constants, fuse_affix_strips, immediate_on_right,
                    indexed_byte_product, inline_candidates, inline_loop_calls, invariant_scalar_update,
                    checked_byte_view, checked_countdown, checked_decimal_formatter, checked_decimal_parser, checked_word_read, checked_word_store, little_endian_word_read, literal_read,
                    loop_length_views, lower_tail_recursion, masked_element_reduction, min_selection_operands, nodes, pack_static_bytes, paired_byte_reduction, paired_reduction_entry, payload_update, population_parity,
                    prepare_anchored_byte_searches, prepare_word_lower_bounds, project_checked_word_reads, reachable_functions,
                    reflected_crc32, reflected_crc_table, total_index_bound,
                    returns_option_or_zero, scalar_bitwise_fold, scalar_forwarder, scalar_upper_bound,
                    signed_comparison_operands, square_sum_accumulator, stored_remainder_and_quotient, unsigned_division_operands, unsigned_or_width, utf8_tail_table)
from h0_syntax import ARRAY_SHIFTS, BIG_ENDIAN_LOADS, BIG_ENDIAN_STORES, ELEMENT_LOADS, ELEMENT_STORES, H0Error, JUMPS, LOOPS, MAX, MEMORY_LOADS, MEMORY_STORES, Node, VARIANTS, VIEW_OPTIONS, always_returns

ZERO, RA, SP, T0, T1, T2, A0, A1 = 0, 1, 2, 5, 6, 7, 10, 11
ARGS = tuple(range(A0, A0 + 8))
PREFIX_COPY_REGS = ARGS[4:7]
VOLATILE = (*ARGS, T0, T1, T2, *range(28, 32))
SAVED = (8, 9, *range(18, 28))
ALLOC = "__h0_rv64_alloc_zeroed"
FREE = "__h0_rv64_free"
OPS = {"+": (0, 0), "-": (0, 32), "*": (0, 1), "/": (5, 1), "%": (7, 1),
       "&": (7, 0), "|": (6, 0), "^": (4, 0), "<<": (1, 0), ">>": (5, 0)}
IMMEDIATE = {"+": 0, "-": 0, "&": 7, "|": 6, "^": 4, "<<": 1, ">>": 5}
COMPRESSED_ALU = {(0, 32): 0, (4, 0): 1, (6, 0): 2, (7, 0): 3}
JCC = {"==": (0, False), "!=": (1, False), "<": (6, False), ">=": (7, False),
       ">": (6, True), "<=": (7, True)}


def simple(value):
    return value.kind in {"var", "num"} or (value.kind == "len" and value.args[0].kind == "var")


def nonzero_on_path(test, truth):
    match test:
        case Node("var", (name,)) if truth:
            return {name}
        case Node("un", ("!", operand)):
            return nonzero_on_path(operand, not truth)
        case Node("bin", (("&&" | "||") as op, left, right)):
            a, b = nonzero_on_path(left, truth), nonzero_on_path(right, truth)
            return a | b if truth == (op == "&&") else a & b
        case Node("bin", (op, left, right)) if op in JCC:
            if left.kind == "num":
                left, right = right, left
                op = {">": "<", ">=": "<=", "<": ">", "<=": ">="}.get(op, op)
            if left.kind == "var" and right.kind == "num":
                op = op if truth else COMPARISON_COMPLEMENTS[op]
                number, = right.args
                if op == ">" or (op in {">=", "=="} and number) or (op == "!=" and not number):
                    return {left.args[0]}
    return set()


def definitely_nonzero(value, known_variable):
    if value.kind == "num":
        return value.args[0] != 0
    if value.kind == "var":
        return known_variable(value.args[0])
    if value.kind == "bin" and value.args[0] == "|":
        return any(definitely_nonzero(operand, known_variable) for operand in value.args[1:])
    return False


def scalar_immediate(op, value):
    if op in {"<<", ">>"}:
        return value & 63
    if op in {"==", "!="} and value == 0:
        return 0
    if op in IMMEDIATE:
        value = -value & MAX if op == "-" else value
        signed = (value ^ (1 << 63)) - (1 << 63)
        if -2048 <= signed < 2048:
            return signed
    return None


def field_truth(value):
    """Observe a low-position field in place when only zero matters."""
    if field := bit_field(value):
        source, offset, width = field
        if offset and offset + width <= 11:
            mask = ((1 << width) - 1) << offset
            return Node("bin", ("&", source, Node("num", (mask,), value.pos)), value.pos)
    return value


def field_boolean(value):
    if value.kind == "un" and value.args[0] == "!":
        op, tested = value.args
        field = field_truth(tested)
        if field is not tested:
            return replace(value, args=(op, field))
    elif value.kind == "bin" and value.args[0] in {"==", "!="}:
        op, tested, bound = immediate_on_right(value.args)
        if bound.kind == "num" and bound.args[0] == 0:
            field = field_truth(tested)
            if field is not tested:
                return replace(value, args=(op, field, bound))
    return value


def jump_word(rd, distance):
    if not -0x100000 <= distance < 0x100000:
        raise H0Error("RV64 relative jump exceeds 1 MiB")
    d = distance & 0x1fffff
    return 0x6f | rd << 7 | (d >> 12 & 255) << 12 | (d >> 11 & 1) << 20 | (d >> 1 & 1023) << 21 | (d >> 20) << 31


def branch_word(op, left, right, d):
    return (0x63 | (d >> 11 & 1) << 7 | (d >> 1 & 15) << 8 | op << 12
            | left << 15 | right << 20 | (d >> 5 & 63) << 25 | (d >> 12 & 1) << 31)


def compressed_jump(d):
    return (0xa001 | (d >> 11 & 1) << 12 | (d >> 4 & 1) << 11 | (d >> 8 & 3) << 9
            | (d >> 10 & 1) << 8 | (d >> 6 & 1) << 7 | (d >> 7 & 1) << 6
            | (d >> 1 & 7) << 3 | (d >> 5 & 1) << 2)


def compressed_branch(op, register, d):
    return (0xc001 | op << 13 | (d >> 8 & 1) << 12 | (d >> 3 & 3) << 10
            | (register - 8) << 7 | (d >> 6 & 3) << 5 | (d >> 1 & 3) << 3 | (d >> 5 & 1) << 2)


def edge_widths(registers):
    if len(registers) == 1:
        return ((2, 2048),) if registers[0] == ZERO else ()
    op, left, right = registers
    if op in {0, 1} and (left == ZERO or right == ZERO) and 8 <= (left or right) < 16:
        return (2, 256), (4, 4096)
    return ((4, 4096),)


class Code:
    def __init__(self):
        self.data = bytearray()
        self.labels = {}
        self.edges = []
        self.addresses = []
        self.literals = {}
        self.halfword_literals = {}
        self.calls = []
        self.sp_alloc = 0

    def reset_sp_track(self):
        self.sp_alloc = 0

    def mark(self, label):
        self.labels[label] = len(self.data)

    def word(self, value):
        self.data.extend(pack("<I", value))

    def half(self, value):
        self.data.extend(pack("<H", value))

    def extend(self, other):
        offset = len(self.data)
        self.labels.update((label, at + offset) for label, at in other.labels.items())
        self.edges.extend((at + offset, target, registers) for at, target, registers in other.edges)
        self.calls.extend((at + offset, name) for at, name in other.calls)
        self.addresses.extend((at + offset, lo + offset, label, rd) for at, lo, label, rd in other.addresses)
        self.literals.update(other.literals)
        self.halfword_literals.update(other.halfword_literals)
        self.sp_alloc = max(self.sp_alloc, other.sp_alloc)
        self.data.extend(other.data)

    def reg(self, op, rd, left, right, extra=0):
        if op == extra == 0:
            if rd == right and rd and left:
                left, right = right, left
            if rd == left and rd and right:
                self.half(0x9002 | rd << 7 | right << 2)
                return
        elif (encoding := COMPRESSED_ALU.get((op, extra))) is not None and 8 <= rd < 16:
            if op and rd == right and 8 <= left < 16:  # XOR, OR and AND commute. SUB does not.
                left, right = right, left
            if rd == left and 8 <= right < 16:
                self.half(0x8c01 | (rd - 8) << 7 | encoding << 5 | (right - 8) << 2)
                return
        self.word(0x33 | rd << 7 | op << 12 | left << 15 | right << 20 | extra << 25)

    def imm(self, op, rd, src, value):
        if op == 1 and rd == src and rd and 0 < value < 64:
            self.half(2 | rd << 7 | (value & 31) << 2 | (value & 32) << 7)
        elif rd == src and 8 <= rd < 16 and (op == 7 and -32 <= value < 32 or op == 5 and 0 < value < 64):
            base = 0x8801 if op == 7 else 0x8001  # c.andi or c.srli
            self.half(base | (rd - 8) << 7 | (value & 31) << 2 | (value & 32) << 7)
        else:
            self.word(0x13 | rd << 7 | op << 12 | src << 15 | (value & 4095) << 20)

    def addi(self, rd, src, value):
        if rd == SP and src == SP and value < 0:
            self.sp_alloc = max(self.sp_alloc, -value)
        if not value and rd == src:
            return
        if -32 <= value < 32 and rd and (src == ZERO or src == rd):
            self.half((0x4001 if src == ZERO else 1) | rd << 7 | (value & 31) << 2 | (value & 32) << 7)
        elif not value and rd and src:
            self.half(0x8002 | rd << 7 | src << 2)
        else:
            self.imm(0, rd, src, value)

    def move(self, rd, src):
        self.addi(rd, src, 0)

    def rotate_left(self, dest, source, distance, scratch, *, constant=False):
        if constant:
            distance &= 63
            if not distance:
                self.move(dest, source)
                return
            self.imm(5, scratch, source, 64 - distance)
            self.imm(1, dest, source, distance)
        else:
            self.reg(0, scratch, ZERO, distance, 32)
            self.reg(5, scratch, source, scratch)
            self.reg(1, dest, source, distance)
        self.reg(6, dest, dest, scratch)

    def population_parity(self, dest, source, scratch, width, distance):
        self.move(dest, source)
        levels = (max(1, width) - 1).bit_length()
        if width > 16:
            loop, done = object(), object()
            self.edge(done, 0, dest, ZERO)
            self.addi(distance, ZERO, 1 << (levels - 1))
            self.mark(loop)
            self.reg(5, scratch, dest, distance)
            self.reg(4, dest, dest, scratch)
            self.imm(5, distance, distance, 1)
            self.edge(loop, 1, distance, ZERO)
            self.imm(7, dest, dest, 1)
            self.mark(done)
        else:
            for bit in reversed(range(levels)):
                self.imm(5, scratch, dest, 1 << bit)
                self.reg(4, dest, dest, scratch)
            self.imm(7, dest, dest, 1)

    def count_leading_zeros(self, scratch=T0):
        empty, done = object(), object()
        self.edge(empty, 0, A0, ZERO)
        self.literal(A1, 63)
        for step in (32, 16, 8, 4, 2):
            next_step = object()
            self.imm(5, scratch, A0, step)
            self.edge(next_step, 0, scratch, ZERO)
            self.move(A0, scratch)
            self.addi(A1, A1, -step)
            self.mark(next_step)
        # After the five coarse steps the remaining value is 1, 2, or 3.
        self.imm(5, scratch, A0, 1)
        self.reg(0, A0, A1, scratch, 32)
        self.edge(done, ZERO)
        self.mark(empty)
        self.literal(A0, 64)
        self.mark(done)

    def count_trailing_zeros(self, scratch=T0):
        empty, done = object(), object()
        self.edge(empty, 0, A0, ZERO)
        self.addi(A1, ZERO, 1)
        for step in (32, 16, 8, 4, 2):
            next_step = object()
            self.imm(1, scratch, A0, 64 - step)
            self.edge(next_step, 1, scratch, ZERO)
            self.imm(5, A0, A0, step)
            self.addi(A1, A1, step)
            self.mark(next_step)
        self.imm(7, A0, A0, 1)
        self.reg(0, A0, A1, A0, 32)
        self.edge(done, ZERO)
        self.mark(empty)
        self.literal(A0, 64)
        self.mark(done)

    def binary_immediate(self, op, rd, src, value):
        if op == "==":
            self.imm(3, rd, src, 1)
        elif op == "!=":
            self.reg(3, rd, ZERO, src)
        elif IMMEDIATE[op] == 0 or op in {"<<", ">>"} and not value:
            self.addi(rd, src, value)
        else:
            self.imm(IMMEDIATE[op], rd, src, value)

    def extract(self, dest, src, offset, width):
        if offset + width == 64:
            self.binary_immediate(">>", dest, src, offset)
        elif not offset and width <= 11:
            self.imm(7, dest, src, (1 << width) - 1)
        else:
            self.imm(1, dest, src, 64 - offset - width)
            self.imm(5, dest, dest, 64 - width)

    def literal(self, rd, value):
        value &= MAX
        if value >= 1 << 63:
            value -= 1 << 64
        if -2048 <= value < 2048:
            self.addi(rd, ZERO, value)
            return
        if value > 0 and not value & (value + 1):
            self.addi(rd, ZERO, -1)
            self.imm(5, rd, rd, 64 - value.bit_length())
            return
        lo = (value + 2048) % 4096 - 2048
        upper = (value - lo) >> 12
        if -(1 << 31) <= value < (1 << 31):
            if rd not in (ZERO, SP) and -32 <= upper < 32:
                self.half(0x6001 | rd << 7 | (upper & 31) << 2 | (upper & 32) << 7)  # c.lui
            else:
                self.word(0x37 | rd << 7 | (upper & 0xfffff) << 12)
            if lo and rd and -32 <= lo < 32:
                self.half(0x2001 | rd << 7 | (lo & 31) << 2 | (lo & 32) << 7)  # c.addiw
            elif lo:
                self.word(0x1b | rd << 7 | rd << 15 | (lo & 4095) << 20)  # addiw
        else:
            # Merge zero digits. Use a partial digit when the new seed fits one
            # instruction and costs no more than the seed before shifting.
            zeros = (upper & -upper).bit_length() - 1
            seed = upper >> zeros
            shift = 12
            if -32 <= seed < 32 or -2048 <= seed < 2048 and not -(1 << 31) <= upper < (1 << 31):
                upper = seed
                shift += zeros
            self.literal(rd, upper)
            self.imm(1, rd, rd, shift)
            self.addi(rd, rd, lo)

    def compressed_doubleword(self, opcode, reg, base, offset):
        # c.ld and c.sd use the same split unsigned offset and register fields.
        if 8 <= reg < 16 and 8 <= base < 16 and 0 <= offset <= 248 and offset % 8 == 0:
            self.half(opcode | (offset >> 3 & 7) << 10 | (base - 8) << 7
                      | (offset >> 6) << 5 | (reg - 8) << 2)
            return True
        return False

    def load(self, rd, offset, base=SP, byte=False):
        if not -2048 <= offset < 2048 or base == SP and offset < 0:
            raise H0Error("RV64 load offset exceeds the signed 12-bit range")
        if base == SP and not byte and rd and 0 <= offset <= 504:
            self.half(0x6002 | rd << 7 | (offset & 32) << 7 | (offset >> 3 & 3) << 5 | (offset >> 6) << 2)
        elif byte or not self.compressed_doubleword(0x6000, rd, base, offset):
            self.word(3 | rd << 7 | (4 if byte else 3) << 12 | base << 15 | (offset & 4095) << 20)

    def load_halfword(self, rd, base, offset=0):
        self.word(0x5003 | rd << 7 | base << 15 | (offset & 4095) << 20)

    def save(self, src, offset):
        if not 0 <= offset < 2048:
            raise H0Error("RV64 stack offset exceeds 2047 bytes")
        if offset <= 504:
            self.half(0xe002 | (offset >> 3 & 7) << 10 | (offset >> 6) << 7 | src << 2)
        else:
            self.store(src, SP, offset)

    def store(self, src, base, offset=0, *, byte=False):
        if byte or not self.compressed_doubleword(0xe000, src, base, offset):
            self.word((0x23 if byte else 0x3023) | (offset & 31) << 7 | base << 15 | src << 20 | (offset >> 5) << 25)

    def store_halfword(self, src, base, offset=0):
        self.word(0x1023 | (offset & 31) << 7 | base << 15 | src << 20 | (offset >> 5 & 127) << 25)

    def edge(self, label, *registers):
        self.edges.append((len(self.data), label, registers))
        self.word(0)
        if len(registers) == 3:
            self.word(0)

    def external_call(self, name, *, tail=False):
        self.calls.append((len(self.data), name))
        base, link = (T1, ZERO) if tail else (RA, RA)
        self.word(0x17 | base << 7)  # auipc base, 0
        self.word(0x67 | link << 7 | base << 15)  # jalr link, base, 0

    def byte_address(self, rd, label, *, halfword_aligned=False):
        at = len(self.data)
        self.addresses.append((at, at + 4, label, rd))
        self.word(0)
        self.imm(0, rd, rd, 0)
        literals = self.halfword_literals if halfword_aligned else self.literals
        literals[label] = None

    def indexed_byte(self, dest, base, index, label):
        at = len(self.data)
        self.word(0)
        first, second = (index, base) if dest == index else (base, index)
        self.reg(0, dest, first, second)
        lo = len(self.data)
        self.load(dest, 0, base=dest, byte=True)
        self.addresses.append((at, lo, label, base))
        self.literals[label] = None

    def finish(self):
        data, offsets = pack_static_bytes(label for label in self.literals if label not in self.halfword_literals)
        self.labels.update((literal, len(self.data) + at) for literal, at in offsets.items())
        self.data.extend(data)
        candidates = [(at, self.labels[target], 4 if len(r) == 1 else 8, choices)
                      for at, target, r in self.edges if (choices := edge_widths(r))]
        # Start with the narrowest legal form. Widening can only increase the absolute distance.
        shrink = {at: original - choices[0][0] for at, _, original, choices in candidates}
        positions = sorted(shrink)
        while True:
            removed = (0, *accumulate(shrink[at] for at in positions))

            def address(at):
                return at - removed[bisect_left(positions, at)]

            updates = {}
            for at, end, original, choices in candidates:
                current = original - shrink[at]
                if current == original:
                    continue
                delta = address(end) - address(at)
                selected = original
                for width, span in choices:
                    if width < current:
                        continue
                    # A forward target also moves when this instruction widens.
                    trial = delta + (width - current) if end > at else delta
                    if -span <= trial < span and trial % 2 == 0:
                        selected = width
                        break
                if selected != current:
                    updates[at] = original - selected
            if not updates:
                break
            shrink.update(updates)

        code = bytearray()
        start = 0
        for at, target, r in self.edges:
            code.extend(self.data[start:at])
            delta = address(self.labels[target]) - address(at)
            if len(r) == 1:
                if shrink.get(at):
                    code.extend(pack("<H", compressed_jump(delta)))
                else:
                    code.extend(pack("<I", jump_word(r[0], delta)))
                start = at + 4
            else:
                op, left, right = r
                saved = shrink.get(at, 0)
                if saved == 6:
                    code.extend(pack("<H", compressed_branch(op, left or right, delta)))
                elif saved == 4:
                    code.extend(pack("<I", branch_word(op, left, right, delta)))
                else:
                    code.extend(pack("<II", branch_word(op ^ 1, left, right, 8), jump_word(ZERO, delta - 4)))
                start = at + 8
        code.extend(self.data[start:])
        aligned = {}
        for label in self.halfword_literals:
            code.extend(bytes(len(code) & 1))
            aligned[label] = len(code)
            code.extend(bytes.fromhex(label))
        self.labels = {label: address(at) for label, at in self.labels.items()} | aligned
        for at, lo, label, rd in self.addresses:
            offset = address(at)
            delta = self.labels[label] - offset
            upper = (delta + 2048) >> 12
            if not -(1 << 19) <= upper < (1 << 19):
                raise H0Error("RV64 byte literal is outside PC-relative range")
            auipc = (upper & 0xfffff) << 12 | rd << 7 | 0x17
            low = address(lo)
            lo_word = int.from_bytes(code[low:low + 4], "little") | (delta & 4095) << 20
            code[offset:offset + 4] = pack("<I", auipc)
            code[low:low + 4] = pack("<I", lo_word)
        self.calls = [(address(at), name) for at, name in self.calls]
        return bytes(code)


def scalar_return_value(params, body):
    """Resolve a return whose range-guarded paths need no local bindings."""
    match body:
        case (Node("ret", (value,)),):
            if value.kind == "call" and value.args[0] == "select":
                test, yes, no = value.args[1]
                if combined := combine_unsigned_width_checks(test):
                    return replace(value, args=("select", (combined, yes, no)))
            return value
        case (Node("if", (test, yes, no)) as branch, *rest):
            test = combine_unsigned_width_checks(test) or test
            if unsigned_or_width(test) and (not no or not rest):
                left = scalar_return_value(params, yes)
                right = scalar_return_value(params, no or tuple(rest))
                if left is not None and right is not None:
                    return Node("call", ("select", (test, left, right)), branch.pos)
        case _:
            if pair := bitwise_divmod_return(params, body):
                return pair[0]
    return None


class ScalarLeaf:
    """Allocate temporary scalar results in caller-saved registers."""

    def __init__(self, lower, params, value):
        self.lower = lower
        self.code = lower.code
        self.params = dict(zip(params, ARGS))
        self.nonzero = set()
        self.use_only(value)

    def use_only(self, value):
        self.uses = Counter(node.args[0] for node in nodes(value) if node.kind == "var")

    def register(self, held, *preferred):
        live = {self.params[name] for name, count in self.uses.items() if count}
        return next((reg for reg in (*preferred, *VOLATILE) if reg is not None and reg not in held and reg not in live),
                    None)

    def expression(self, node, held=(), result=None):
        c = self.code
        node = field_boolean(node)
        kind, args = node.kind, node.args
        if kind == "var":
            name, = args
            self.uses[name] -= 1
            return self.params[name]
        if kind == "num":
            if (dest := self.register(held, result)) is not None:
                c.literal(dest, args[0])
            return dest
        if kind == "call":
            name, operands = args
            if name != "rol":
                return None
            value, count = operands
            source = self.expression(value, held)
            if source is None:
                return None
            constant = count.kind == "num"
            distance = count.args[0] & 63 if constant else self.expression(count, (*held, source))
            if distance is None:
                return None
            if constant and not distance:
                return source
            dest = self.register(held, result, source, None if constant else distance)
            if dest is None:
                return None
            inputs = (source,) if constant else (source, distance)
            scratch = self.register((*held, *inputs, dest))
            if scratch is None:
                return None
            c.rotate_left(dest, source, distance, scratch, constant=constant)
            return dest
        if operand := population_parity(node):
            source = self.expression(operand, held)
            if source is None or (dest := self.register(held, result, source)) is None:
                return None
            scratch = self.register((*held, dest))
            if scratch is None:
                return None
            width = scalar_upper_bound(operand).bit_length()
            distance = self.register((*held, dest, scratch)) if width > 16 else None
            if width > 16 and distance is None:
                return None
            c.population_parity(dest, source, scratch, width, distance)
            return dest
        if field := bit_field(node):
            source, offset, width = field
            src = self.expression(source, held)
            if src is not None and (dest := self.register(held, result, src)) is not None:
                c.extract(dest, src, offset, width)
                return dest
            return None
        if kind == "load":
            view, index = args
            literal = literal_read(view, index)
            _, byte, safe = literal
            if safe and byte is not None:
                self.uses.subtract(item.args[0] for item in nodes(index) if item.kind == "var")
                if (dest := self.register(held, result)) is not None:
                    c.literal(dest, byte)
                return dest
            offset = self.expression(index, held)
            if offset is None or (dest := self.register(held, result, offset)) is None:
                return None
            scratch = dest if dest != offset else self.register((*held, offset))
            if scratch is None:
                return None
            self.lower.literal_byte(view, offset, dest, scratch, literal)
            return dest
        op, left, *rest = immediate_on_right(args) if kind == "bin" else args
        signed = signed_comparison_operands(op, left, rest[0]) if rest else None
        if signed:
            left, right = signed
            rest = (right,)
        src = self.expression(left, held)
        if src is None:
            return None
        if not rest:
            if (dest := self.register(held, result, src)) is not None:
                if op == "-":
                    c.reg(0, dest, ZERO, src, 32)
                else:
                    c.imm(3 if op == "!" else 4, dest, src, 1 if op == "!" else -1)
            return dest
        right, = rest
        if not signed and right.kind == "num" and (imm := scalar_immediate(op, right.args[0])) is not None:
            if (dest := self.register(held, result, src)) is not None:
                c.binary_immediate(op, dest, src, imm)
            return dest
        rhs = self.expression(right, (*held, src))
        if rhs is not None and (dest := self.register(held, result, src, rhs)) is not None:
            proven = op in {"/", "%"} and definitely_nonzero(right, self.nonzero.__contains__)
            self.lower.arithmetic(op, src, rhs, dest, nonzero=proven, signed=bool(signed))
            return dest
        return None

    def tail(self, value):
        if value.kind == "call" and value.args[0] in {"clz64", "ctz64"}:
            result = self.expression(value.args[1][0], result=A0)
            if result is None:
                return False
            self.code.move(A0, result)
            lower = self.code.count_leading_zeros if value.args[0] == "clz64" else self.code.count_trailing_zeros
            lower(ARGS[2])
            self.code.half(0x8082)  # c.jr ra
            return True
        if value.kind == "call" and value.args[0] == "select":
            if selection := argument_selection(value, tuple(self.params)):
                op, swap, invert = selection
                pred, reversed_op = JCC[op]
                keep_first = object()
                left, right = (A1, A0) if swap != reversed_op else (A0, A1)
                self.code.edge(keep_first, pred ^ invert, left, right)
                self.code.move(A0, A1)
                self.code.mark(keep_first)
                self.code.half(0x8082)  # c.jr ra
                return True
            test, yes, no = value.args[1]
            test = field_boolean(field_truth(test))
            otherwise = object()
            if width := unsigned_or_width(test):
                source, bits, overflow = width
                operand = self.expression(source)
                if operand is None:
                    return False
                if bits:
                    dest = self.register((), operand)
                    if dest is None:
                        return False
                    self.code.imm(5, dest, operand, bits)
                    operand = dest
                self.code.edge(otherwise, int(not overflow), operand, ZERO)
            elif test.kind == "bin" and test.args[0] in JCC:
                op, left, right = test.args
                a = self.expression(left)
                if a is None or (b := self.expression(right, (a,))) is None:
                    return False
                pred, swap = JCC[op]
                self.code.edge(otherwise, pred ^ 1, *((b, a) if swap else (a, b)))
            else:
                test_register = self.expression(test)
                if test_register is None:
                    return False
                self.code.edge(otherwise, 0, test_register, ZERO)
            previous = self.nonzero
            self.nonzero = previous | nonzero_on_path(test, True)
            self.use_only(yes)
            if not self.tail(yes):
                return False
            self.code.mark(otherwise)
            self.nonzero = previous | nonzero_on_path(test, False)
            self.use_only(no)
            return self.tail(no)

        if value.kind == "bin" and value.args[0] in {"&", "|", "^"}:
            op, left, right = value.args
            operands = unsigned_division_operands(left, right)
            if operands and all(operand.kind == "var" for operand in operands):
                numerator, divisor = (self.params[operand.args[0]] for operand in operands)
                quotient = next(reg for reg in ARGS if reg not in {A0, numerator, divisor})
                if operands[1].args[0] not in self.nonzero:
                    self.lower.guard(0, divisor, ZERO)
                # Keep the operands intact between the two divide instructions.
                self.code.reg(5, quotient, numerator, divisor, 1)
                self.code.reg(7, A0, numerator, divisor, 1)
                self.code.reg(OPS[op][0], A0, A0, quotient)
                self.code.half(0x8082)  # c.jr ra
                return True

        result = self.expression(value, result=A0)
        if result is None:
            return False
        self.code.move(A0, result)
        self.code.half(0x8082)  # c.jr ra
        return True


class Lower:
    def __init__(self, fn, labels, widths, externals, paired, owned, inlined, transfers, *, opt="speed"):
        self.fn = fn
        self.opt = opt
        self.labels = labels
        self.externals = externals
        self.paired = paired
        self.owned = owned
        self.inlined = inlined
        self.transfers = transfers
        self.called_transfers = set()
        self.code = Code()
        self.exit, self.trap = object(), object()
        self.tag_exits = None
        self.loop_literals = {}
        self.needs_trap = False
        self.bounds = set()
        self.nonzero = set()
        self.loops = []
        self.owners = []
        body = tuple(nodes(fn.args[2]))
        calls = [node.args[0] for node in body
                 if node.kind == "call" and node.args[0] in widths and node.args[0] not in inlined]
        allocator = bool(fn.owner_params) or any(self.is_owner(node) for node in body)
        self.depth = max(0, max((widths[name] for name in calls), default=0) - 8) * 8
        self.peak = self.depth
        self.return_address = (self.reserve_stack()
                               if calls or allocator or borrowed_prefix_copy(fn) or any(node.kind in {"fill", "copy", "slide"}
                                  or (node.kind == "for" and (byte_reduction(node.args) or byte_update_loop(node.args)
                                                               or paired_byte_reduction(node.args)))
                                  for node in body) else None)
        self.saves_bank = (bool(calls) or allocator) and any(node.kind in LOOPS for node in body)
        if calls or allocator:
            self.bank = SAVED if self.saves_bank else ()
        elif opt == "size":
            # Prioritize RV64C compressed registers (x12..x15 / a2..a5) for 2-byte encodings.
            first_free = max(A1 + 1, A0 + widths[fn.args[0]])
            compressed = tuple(range(first_free, min(16, A0 + 8)))
            other_args = tuple(range(max(16, first_free), A0 + 8))
            self.bank = (*compressed, *other_args, *range(28, 32))
        else:
            self.bank = (*range(28, 32), *range(max(A1 + 1, A0 + widths[fn.args[0]]), A0 + 8))
        self.used = 0
        self.peak_registers = 0
        self.frame_bytes = 0

    def is_owner(self, node):
        return node.kind in {"alloc", "move"} or (node.kind == "call" and node.args[0] in self.owned)

    def reserve_stack(self):
        offset = self.depth
        self.depth += 8
        self.peak = max(self.peak, self.depth)
        return offset

    def reserve(self):
        if self.used < len(self.bank):
            reg = self.bank[self.used]
            self.used += 1
            self.peak_registers = max(self.used, self.peak_registers)
            return ~reg
        return self.reserve_stack()

    def load(self, reg, loc):
        if loc < 0:
            self.code.move(reg, ~loc)
        else:
            self.code.load(reg, loc)

    def save(self, loc, reg):
        if loc < 0:
            self.code.move(~loc, reg)
        else:
            self.code.save(reg, loc)

    def operand(self, value, scope, scratch):
        if value.kind in {"var", "len"}:
            at = scope[value.args[0]][0] if value.kind == "var" else scope[value.args[0].args[0]][1]
            if at < 0:
                return ~at
            self.load(scratch, at)
        elif value.args[0] == 0:
            return ZERO
        else:
            number, = value.args
            if number in self.loop_literals:
                return self.loop_literals[number]
            self.code.literal(scratch, number)
        return scratch

    def pair(self, left, right, scope):
        if simple(right):
            if simple(left):
                return self.operand(left, scope, A0), self.operand(right, scope, T0)
            self.expression(left, scope)
            return A0, self.operand(right, scope, T0)
        if left.kind == "num" or (left.kind == "var" and scope[left.args[0]][1] is None):
            # Scalar locals cannot be written by evaluating the right operand.
            self.expression(right, scope)
            return self.operand(left, scope, T0), A0
        self.expression(left, scope)
        saved = self.reserve()
        self.save(saved, A0)
        self.expression(right, scope)
        self.load(T0, saved)
        return T0, A0

    def guard(self, op, left, right):
        self.needs_trap = True
        self.code.edge(self.trap, op, left, right)

    def known_nonzero(self, value, scope):
        return definitely_nonzero(value, lambda name: scope[name][0] in self.nonzero)

    def nonzero_slots(self, test, scope, truth):
        return {scope[name][0] for name in nonzero_on_path(test, truth) if scope[name][1] is None}

    @contextmanager
    def condition_scope(self, test, scope, truth):
        previous = self.nonzero
        self.nonzero = previous | self.nonzero_slots(test, scope, truth)
        try:
            yield
        finally:
            self.nonzero = previous

    def arithmetic(self, op, left, right, dest=A0, *, nonzero=False, signed=False):
        c = self.code
        if op in OPS:
            if op in {"/", "%"} and not nonzero:
                self.guard(0, right, ZERO)
            subop, extra = OPS[op]
            c.reg(subop, dest, left, right, extra)
        elif op in {"==", "!="}:
            c.reg(4, dest, left, right)
            if op == "==":
                c.imm(3, dest, dest, 1)
            else:
                c.reg(3, dest, ZERO, dest)
        else:
            if op in {">", "<="}:
                left, right = right, left
            c.reg(2 if signed else 3, dest, left, right)
            if op in {">=", "<="}:
                c.imm(4, dest, dest, 1)

    def literal_byte(self, view, index, dest, scratch, literal):
        c = self.code
        length, byte, safe = literal
        if not safe:
            c.literal(scratch, length)
            self.guard(7, index, scratch)
        if byte is None:
            c.indexed_byte(dest, scratch, index, view.args[0])
        else:
            c.literal(dest, byte)

    def expression(self, node, scope):
        mark = self.depth, self.used
        pair = self.value(node, scope)
        self.depth, self.used = mark
        return pair

    def value(self, node, scope):
        node = field_boolean(node)
        c = self.code
        kind, args = node.kind, node.args
        if kind == "num":
            c.move(A0, self.operand(node, scope, A0))
        elif kind == "bytes":
            c.byte_address(A0, args[0])
            c.literal(A1, len(args[0]) // 2)
            return True
        elif kind == "var":
            at, size = scope[args[0]]
            self.load(A0, at)
            if size is not None:
                self.load(A1, size)
            return size is not None
        elif kind == "un":
            op, child = args
            self.expression(child, scope)
            if op == "-":
                c.reg(0, A0, ZERO, A0, 32)
            else:
                c.imm(3 if op == "!" else 4, A0, A0, 1 if op == "!" else -1)
        elif kind == "bin":
            op, left, right = immediate_on_right(args)
            if signed := signed_comparison_operands(op, left, right):
                self.arithmetic(op, *self.pair(*signed, scope), signed=True)
            elif operand := population_parity(node):
                self.expression(operand, scope)
                c.population_parity(A0, A0, A1, scalar_upper_bound(operand).bit_length(), T2)
            elif field := bit_field(node):
                source, offset, width = field
                if simple(source):
                    src = self.operand(source, scope, A0)
                else:
                    self.expression(source, scope)
                    src = A0
                c.extract(A0, src, offset, width)
            elif op in {"&&", "||"}:
                done = object()
                self.expression(left, scope)
                c.edge(done, 0 if op == "&&" else 1, A0, ZERO)
                with self.condition_scope(left, scope, op == "&&"):
                    self.expression(right, scope)
                c.mark(done)
                c.reg(3, A0, ZERO, A0)
            elif right.kind == "num" and (imm := scalar_immediate(op, right.args[0])) is not None:
                if simple(left):
                    src = self.operand(left, scope, A0)
                else:
                    self.expression(left, scope)
                    src = A0
                c.binary_immediate(op, A0, src, imm)
            else:
                self.arithmetic(op, *self.pair(left, right, scope), nonzero=self.known_nonzero(right, scope))
        elif kind in {"select_view", "select_tag"}:
            self.call("select", args, scope)
            return True
        elif kind == "call":
            self.call(args[0], args[1], scope)
            return args[0] in self.paired
        elif kind == "alloc":
            self.allocate(args[0], scope)
            return True
        elif kind == "move":
            ptr, size = scope[args[0]]
            self.load(A0, ptr)
            self.load(A1, size)
            self.save(ptr, ZERO)
            self.save(size, ZERO)
            return True
        elif kind == "option_view":
            if args:
                self.expression(args[0], scope)
            else:
                c.move(A0, ZERO)
                c.literal(A1, MAX)
            return True
        elif kind == "variant":
            self.variant_payload(args[1], scope)
            c.literal(A0, int(VARIANTS[args[0]][1]))
            return True
        elif kind == "len":
            if args[0].kind == "var":
                self.load(A0, scope[args[0].args[0]][1])
            else:
                self.expression(args[0], scope)
                c.move(A0, A1)
        elif kind == "load" and (literal := literal_read(*args)):
            _, byte, safe = literal
            if byte is None or not safe:
                self.expression(args[1], scope)
            self.literal_byte(args[0], A0, A0, T0, literal)
        elif kind in {"load", "slice", "tail", "array_slice", "array_tail", "array_range"}:
            shift = ARRAY_SHIFTS[node.element_type] if kind.startswith("array_") else 0
            if args[0].kind == "var":
                at, size = scope[args[0].args[0]]
            else:
                self.expression(args[0], scope)
                at, size = self.reserve(), self.reserve()
                self.save(at, A0)
                self.save(size, A1)
            if kind == "load":
                index = args[1]
                if simple(index):
                    offset = self.operand(index, scope, A0)
                else:
                    self.expression(index, scope)
                    offset = A0
                if index.kind != "var" or (at, size, scope[index.args[0]][0]) not in self.bounds:
                    if size >= 0:
                        self.load(T0, size)
                    self.guard(7, offset, ~size if size < 0 else T0)
                if at >= 0:
                    self.load(T0, at)
                c.reg(0, A0, ~at if at < 0 else T0, offset)
                c.load(A0, 0, base=A0, byte=True)
            elif kind in {"tail", "array_tail"}:
                self.expression(args[1], scope)
                self.load(T0, size)
                if shift:
                    c.imm(5, T1, T0, shift)
                self.guard(6, T1 if shift else T0, A0)
                if shift:
                    c.imm(1, A0, A0, shift)
                c.reg(0, A1, T0, A0, 32)
                self.load(T0, at)
                c.reg(0, A0, T0, A0)
                return True
            else:
                absent = object() if kind == "array_range" else None
                self.expression(args[1], scope)
                start = self.reserve()
                self.save(start, A0)
                self.expression(args[2], scope)
                self.load(T0, size)
                if shift:
                    c.imm(5, T0, T0, shift)
                if absent is None:
                    self.guard(6, T0, A0)
                else:
                    c.edge(absent, 6, T0, A0)
                self.load(T0, start)
                if absent is None:
                    self.guard(6, A0, T0)
                else:
                    c.edge(absent, 6, A0, T0)
                if shift:
                    c.imm(1, A0, A0, shift)
                    c.imm(1, T0, T0, shift)
                c.reg(0, A1, A0, T0, 32)
                self.load(A0, at)
                c.reg(0, A0, A0, T0)
                if absent is not None:
                    done = object()
                    c.edge(done, ZERO)
                    c.mark(absent)
                    c.move(A0, ZERO)
                    c.literal(A1, MAX)
                    c.mark(done)
                return True
        else:
            raise H0Error(f"RV64 backend cannot lower expression {kind!r}")
        return False

    def allocate(self, size, scope):
        c = self.code
        self.expression(size, scope)
        bound = self.reserve()
        empty, done = object(), object()
        self.guard(4, A0, ZERO)
        c.edge(empty, 0, A0, ZERO)
        self.save(bound, A0)
        c.external_call(ALLOC)
        self.guard(0, A0, ZERO)
        self.load(A1, bound)
        c.reg(0, T0, A0, A1)
        self.guard(6, T0, A0)
        c.edge(done, ZERO)
        c.mark(empty)
        c.move(A1, ZERO)
        c.mark(done)

    def dispose(self, owner=None):
        c = self.code
        done = object()
        if owner is not None:
            self.load(A0, owner[0])
        c.edge(done, 0, A0, ZERO)
        if owner is not None:
            self.load(A1, owner[1])
        c.external_call(FREE)
        c.mark(done)

    def release(self, base):
        for owner in reversed(self.owners[base:]):
            self.dispose(owner)

    def return_value(self, pair, tail=False):
        if self.owners:
            marking = self.depth, self.used
            first, second = self.reserve(), self.reserve() if pair else None
            self.save(first, A0)
            if second is not None:
                self.save(second, A1)
            self.release(0)
            self.load(A0, first)
            if second is not None:
                self.load(A1, second)
            self.depth, self.used = marking
        if not tail:
            self.code.edge(self.exit, ZERO)

    def call(self, name, args, scope):
        c = self.code
        if name in self.inlined:
            self.inline(self.inlined[name], args, scope)
        elif name in MEMORY_LOADS:
            view, index = args
            width = MEMORY_LOADS[name]
            if view.kind == "bytes" and name in ELEMENT_LOADS:
                payload, = view.args
                self.expression(index, scope)
                count = len(payload) // (2 * width)
                bound = total_index_bound(index)
                if bound is None or bound >= count:
                    c.literal(T0, count)
                    self.guard(7, A0, T0)
                c.imm(1, A0, A0, width.bit_length() - 1)
                c.byte_address(T0, payload)
                c.reg(0, T0, T0, A0)
                self.word_transfer(width, store=False)
                return
            if view.kind == "var":
                pointer, length = scope[view.args[0]]
            else:
                self.expression(view, scope)
                pointer, length = self.reserve(), self.reserve()
                self.save(pointer, A0)
                self.save(length, A1)
            self.word_address(pointer, length, index, scope, width, scaled=name in ELEMENT_LOADS)
            self.word_transfer(width, store=False, big_endian=name in BIG_ENDIAN_LOADS)
        elif name == "select":
            test, yes, no = args
            other, done = object(), object()
            self.branch(test, scope, other)
            with self.condition_scope(test, scope, True):
                self.expression(yes, scope)
            c.edge(done, ZERO)
            c.mark(other)
            with self.condition_scope(test, scope, False):
                self.expression(no, scope)
            c.mark(done)
        elif name == "rol":
            value, count = args
            if count.kind == "num":
                self.expression(value, scope)
                c.rotate_left(A0, A0, count.args[0], T1, constant=True)
            else:
                left, right = self.pair(value, count, scope)
                c.rotate_left(A0, left, right, T1)
        elif name == "sar":
            left, right = self.pair(*args, scope)
            c.reg(5, A0, left, right, 32)
        elif name in {"sdiv", "srem"}:
            dividend, divisor = args
            if divisor.kind == "num" and divisor.args[0] in {1, MAX}:
                if name == "srem":
                    if not simple(dividend):
                        self.expression(dividend, scope)
                    c.move(A0, ZERO)
                else:
                    if simple(dividend):
                        source = self.operand(dividend, scope, A0)
                    else:
                        self.expression(dividend, scope)
                        source = A0
                    if divisor.args[0] == 1:
                        c.move(A0, source)
                    else:
                        c.reg(0, A0, ZERO, source, 32)
            else:
                left, right = self.pair(dividend, divisor, scope)
                if not self.known_nonzero(divisor, scope):
                    self.guard(0, right, ZERO)
                c.reg(4 if name == "sdiv" else 6, A0, left, right, 1)
        elif name == "clz64":
            self.expression(args[0], scope)
            c.count_leading_zeros()
        elif name == "ctz64":
            self.expression(args[0], scope)
            c.count_trailing_zeros()
        elif name == "pop":
            self.expression(args[0], scope)
            head, done = object(), object()
            c.move(T0, ZERO)
            c.mark(head)
            c.edge(done, 0, A0, ZERO)
            c.addi(T1, A0, -1)
            c.reg(7, A0, A0, T1)
            c.addi(T0, T0, 1)
            c.edge(head, ZERO)
            c.mark(done)
            c.move(A0, T0)
        elif all(arg.kind in {"var", "num"} for arg in args):
            # Nonleaf locals live on the stack or in preserved registers.
            index = 0
            for arg in args:
                low, high = scope[arg.args[0]] if arg.kind == "var" else (None, None)
                for at in (low,) if high is None else (low, high):
                    dest = ARGS[index] if index < len(ARGS) else T0
                    if at is None:
                        c.literal(dest, arg.args[0])
                    else:
                        self.load(dest, at)
                    if index >= len(ARGS):
                        c.save(dest, (index - len(ARGS)) * 8)
                    index += 1
            self.invoke(name)
        else:
            values = []
            for arg in args:
                pair = self.expression(arg, scope)
                for reg in (A0, A1) if pair else (A0,):
                    at = self.reserve()
                    self.save(at, reg)
                    values.append(at)
            for i, at in enumerate(values):
                self.load(ARGS[i] if i < 8 else T0, at)
                if i >= 8:
                    c.save(T0, (i - 8) * 8)
            self.invoke(name)

    def invoke(self, name):
        if name in self.externals:
            self.code.external_call("h0_" + name)
        else:
            self.code.edge(self.labels[name], RA)

    def variant_payload(self, payload, scope):
        c = self.code
        if not payload:
            c.move(A1, ZERO)
            return
        value, = payload
        if simple(value):
            c.move(A1, self.operand(value, scope, A1))
            return
        if (field := bit_field(value)) and simple(field[0]):
            source, offset, width = field
            c.extract(A1, self.operand(source, scope, A1), offset, width)
            return
        if value.kind == "bin":
            op, left, right = immediate_on_right(value.args)
            if op in OPS and simple(left) and simple(right):
                if right.kind == "num" and (imm := scalar_immediate(op, right.args[0])) is not None:
                    c.binary_immediate(op, A1, self.operand(left, scope, A1), imm)
                else:
                    self.arithmetic(op, *self.pair(left, right, scope), dest=A1,
                                    nonzero=self.known_nonzero(right, scope))
                return
        self.expression(value, scope)
        c.move(A1, A0)

    def projected_call(self, value, scope, exits):
        """Route inlined tagged returns to consumers that read the payload in A1."""
        if (value.kind == "call" and (fn := self.inlined.get(value.args[0]))
                and fn.tag_result and fn.tag_result not in VIEW_OPTIONS):
            self.inline(fn, value.args[1], scope, tag_exits=exits)
            return True
        return False

    def tagged_return(self, value, scope, tail):
        c = self.code
        success, failure = self.tag_exits
        fallthrough = self.exit if tail else None
        if value.kind == "variant":
            variant, payload = value.args
            self.variant_payload(payload, scope)
            target = success if VARIANTS[variant][1] else failure
            if target is not fallthrough:
                c.edge(target, ZERO)
        elif not self.projected_call(value, scope, self.tag_exits):
            self.expression(value, scope)
            if success is failure:
                if success is not fallthrough:
                    c.edge(success, ZERO)
            elif failure is fallthrough:
                c.edge(success, 1, A0, ZERO)
            else:
                c.edge(failure, 0, A0, ZERO)
                if success is not fallthrough:
                    c.edge(success, ZERO)

    def inline(self, fn, args, scope, *, tag_exits=None):
        _, params, body = fn.args
        depth, used = self.depth, self.used
        frame = {}
        changed = {node.args[0] for node in nodes(body) if node.kind == "set"}
        for name, arg in zip(params, args):
            if arg.kind == "var" and name not in changed:
                frame[name] = scope[arg.args[0]]
                continue
            pair = self.expression(arg, scope)
            low, high = self.reserve(), self.reserve() if pair else None
            self.save(low, A0)
            if high is not None:
                self.save(high, A1)
            frame[name] = low, high
        exit_label, bounds, owners, previous_tags = self.exit, self.bounds, self.owners, self.tag_exits
        nonzero = self.nonzero
        self.exit = object()
        self.tag_exits = tuple(self.exit if label is None else label for label in tag_exits) if tag_exits else None
        self.bounds = set()
        self.nonzero = set()
        self.owners = []
        self.block(body, frame, tail=True)
        self.code.mark(self.exit)
        self.exit, self.bounds, self.owners, self.tag_exits = exit_label, bounds, owners, previous_tags
        self.nonzero = nonzero
        self.depth, self.used = depth, used

    def branch(self, test, scope, target, truth=False):
        c = self.code
        test = field_boolean(field_truth(test))
        if test.kind == "un" and test.args[0] == "!":
            self.branch(test.args[1], scope, target, not truth)
        elif width := unsigned_or_width(test):
            value, bits, overflow = width
            self.expression(value, scope)
            if bits:
                c.imm(5, A0, A0, bits)
            c.edge(target, int(truth == overflow), A0, ZERO)
        elif test.kind == "bin" and test.args[0] in {"&&", "||"}:
            op, left, right = test.args
            right_if = op == "&&"
            skip = object() if truth == right_if else target
            self.branch(left, scope, skip, not right_if)
            with self.condition_scope(left, scope, right_if):
                self.branch(right, scope, target, truth)
            if skip is not target:
                c.mark(skip)
        elif test.kind == "bin" and test.args[0] in JCC:
            op, left, right = test.args
            mark = self.depth, self.used
            signed = signed_comparison_operands(op, left, right)
            a, b = self.pair(*(signed or (left, right)), scope)
            self.depth, self.used = mark
            pred, swap = JCC[op]
            if signed:
                pred -= 2
            c.edge(target, pred ^ int(not truth), *((b, a) if swap else (a, b)))
        elif simple(test):
            c.edge(target, int(truth), self.operand(test, scope, A0), ZERO)
        else:
            self.expression(test, scope)
            c.edge(target, int(truth), A0, ZERO)

    def jump_target(self, kind, depth):
        stop, step, _ = self.loops[-1 - depth]
        return stop if kind == "break" else step

    def split(self, args, scope, *, shift=0):
        name, pivot, left, right, body = args
        code = self.code
        saved = self.depth, self.used
        ptr, size = scope[name]
        self.expression(pivot, scope)
        self.load(T0, size)
        if shift:
            code.imm(5, T1, T0, shift)
        self.guard(6, T1 if shift else T0, A0)
        if shift:
            code.imm(1, A0, A0, shift)
        self.load(T1, ptr)
        code.reg(0, T2, T1, A0)
        code.reg(0, T0, T0, A0, 32)
        lptr, llen, rptr, rlen = (self.reserve() for _ in range(4))
        for binding, register in ((lptr, T1), (llen, A0), (rptr, T2), (rlen, T0)):
            self.save(binding, register)
        self.block(body, scope | {left: (lptr, llen), right: (rptr, rlen)})
        self.depth, self.used = saved
        self.bounds.clear()
        self.forget_nonzero_assignments(body, scope)

    def byte_store_offset(self, index, scope):
        if index.kind == "var":
            return scope[index.args[0]][0]
        self.expression(index, scope)
        slot = self.reserve()
        self.save(slot, A0)
        return slot

    def byte_store_register(self, name, index, slot, value, scope):
        code = self.code
        offset = ~slot if slot < 0 else T0
        self.load(offset, slot)
        ptr, size = scope[name]
        if index.kind != "var" or (ptr, size, slot) not in self.bounds:
            limit = ~size if size < 0 else T1
            self.load(limit, size)
            self.guard(7, offset, limit)
        base = ~ptr if ptr < 0 else T1
        self.load(base, ptr)
        code.reg(0, T0, offset, base)
        code.store(value, T0, byte=True)

    def byte_store(self, args, scope):
        name, index, value = args
        saved = self.depth, self.used
        slot = self.byte_store_offset(index, scope)
        self.expression(value, scope)
        self.byte_store_register(name, index, slot, A0, scope)
        self.depth, self.used = saved

    def word_address(self, pointer, length, index, scope, width, *, scaled):
        c = self.code
        if not scaled and index.kind == "num" and index.args[0] <= 2047:
            offset, = index.args
            self.load(T0, length)
            c.literal(T1, offset + width)
            self.guard(6, T0, T1)
            self.load(T0, pointer)
            if offset:
                c.addi(T0, T0, offset)
            return
        self.expression(index, scope)
        self.load(T0, length)
        if scaled:
            shift = width.bit_length() - 1
            c.imm(5, T0, T0, shift)
            self.guard(7, A0, T0)
            c.imm(1, A0, A0, shift)
        else:
            c.literal(T1, width)
            self.guard(6, T0, T1)
            c.addi(T0, T0, -width)
            self.guard(6, T0, A0)
        self.load(T0, pointer)
        c.reg(0, T0, T0, A0)

    def word_transfer(self, width, *, store, big_endian=False):
        c = self.code
        if big_endian:
            if store:
                for offset in reversed(range(width)):
                    c.store(A0, T0, offset, byte=True)
                    if offset:
                        c.imm(5, A0, A0, 8)
            else:
                c.load(A0, 0, base=T0, byte=True)
                for offset in range(1, width):
                    c.load(T1, offset, base=T0, byte=True)
                    c.imm(1, A0, A0, 8)
                    c.reg(6, A0, A0, T1)
            return
        if width == 8 and not store:
            load_little_endian_word(c, T0, A0)
            return
        unaligned, done = object(), object()
        c.imm(7, T1, T0, width - 1)
        c.edge(unaligned, 1, T1, ZERO)
        if store:
            if width == 2:
                c.store_halfword(A0, T0)
            elif width == 4:
                c.word(0x2023 | T0 << 15 | A0 << 20)  # sw a0, 0(t0)
            else:
                c.store(A0, T0)
        elif width == 2:
            c.load_halfword(A0, T0)
        else:
            c.word(0x6003 | A0 << 7 | T0 << 15)  # lwu a0, 0(t0)
        c.edge(done, ZERO)
        c.mark(unaligned)
        if store:
            for offset in range(width):
                c.store(A0, T0, offset, byte=True)
                if offset + 1 < width:
                    c.imm(5, A0, A0, 8)
        else:
            c.load(A0, 0, base=T0, byte=True)
            for offset in range(1, width):
                c.load(T1, offset, base=T0, byte=True)
                c.imm(1, T1, T1, 8 * offset)
                c.reg(6, A0, A0, T1)
        c.mark(done)

    def store_divmod(self, args, following, scope):
        name, index, value = args
        if not (pair := stored_remainder_and_quotient(value, following)):
            return False
        numerator, _, bias, target, quotient = pair
        c = self.code
        saved = self.depth, self.used
        slot = self.byte_store_offset(index, scope)
        dividend = self.operand(numerator, scope, A0)
        divisor = self.operand(quotient.args[2], scope, T0)
        c.reg(5, T2, dividend, divisor, 1)  # divu
        c.reg(7, A0, dividend, divisor, 1)  # remu
        c.addi(A0, A0, bias)
        self.byte_store_register(name, index, slot, A0, scope)
        self.depth, self.used = saved
        if target not in scope:
            scope[target] = self.reserve(), None
        at = scope[target][0]
        self.bounds = {proof for proof in self.bounds if at not in proof}
        self.nonzero.discard(at)
        self.save(at, T2)
        return True

    def bulk(self, kind, args, scope):
        code = self.code
        saved = self.depth, self.used
        name, *operands = args
        ptr, size = scope[name]
        done = object()
        if kind == "fill":
            self.expression(operands[0], scope)
            code.imm(7, A0, A0, 255)
            self.load(T0, ptr)
            self.load(T2, size)
            self.call_transfer("fill")
        elif kind == "copy":
            self.expression(operands[0], scope)
            self.load(T2, size)
            self.guard(1, A1, T2)
            code.move(T1, A0)
            self.load(T0, ptr)
            self.call_transfer("copy")
        else:
            start, end, dest = (self.reserve() for _ in operands)
            for operand, location in zip(operands, (start, end, dest)):
                self.expression(operand, scope)
                self.save(location, A0)
            self.load(T1, start)
            self.load(T2, end)
            self.load(A1, size)
            self.guard(6, T2, T1)
            self.guard(6, A1, T2)
            self.guard(6, A1, A0)
            code.reg(0, T2, T2, T1, 32)
            code.reg(0, A1, A1, A0, 32)
            self.guard(6, A1, T2)
            self.load(T0, ptr)
            code.reg(0, T1, T0, T1)
            code.reg(0, T0, T0, A0)
            forward = object()
            code.edge(done, 0, T0, T1)
            code.edge(forward, 6, T0, T1)
            code.reg(0, T0, T0, T2)
            code.reg(0, T1, T1, T2)
            self.call_transfer("backward")
            code.edge(done, ZERO)
            code.mark(forward)
            self.call_transfer("copy")
        code.mark(done)
        self.depth, self.used = saved

    def call_transfer(self, kind):
        self.called_transfers.add(kind)
        self.code.edge(self.transfers.setdefault(kind, object()), RA)

    @staticmethod
    def transfer(code, done, *, fill=False, backward=False, bitwise=None, leaf_copy=False, compact=False):
        """Emit a bulk loop using aligned doublewords and a byte fallback."""
        dst, src, count = PREFIX_COPY_REGS if leaf_copy else (T0, T1, T2)
        fill = fill or bitwise is not None
        peel, wide, tail, chunk = (object() for _ in range(4))
        direction = -1 if backward else 1

        def write(offset=0, *, byte=False):
            source = A0
            if bitwise is not None:
                source = A1
                code.load(source, offset, base=dst, byte=byte)
                code.reg(OPS[bitwise][0], source, source, A0)
            code.store(source, dst, offset, byte=byte)

        def item(width):
            byte = width == 1
            offset = direction * width
            if backward:
                code.addi(dst, dst, offset)
                code.addi(src, src, offset)
            if not fill:
                code.load(A0, 0, base=src, byte=byte)
            write(byte=byte)
            if not backward:
                code.addi(dst, dst, offset)
                if not fill:
                    code.addi(src, src, offset)
            code.addi(count, count, -width)

        if compact:
            if not leaf_copy:
                code.edge(done, 0, count, ZERO)
            each = object()
            code.mark(each)
            item(1)
            code.edge(each, 1, count, ZERO)
            return

        if not leaf_copy:
            code.edge(done, 0, count, ZERO)
        if not fill:
            unaligned = object()
            code.reg(4, A1, dst, src)
            code.imm(7, A1, A1, 7)
            code.edge(unaligned, 1, A1, ZERO)
        code.mark(peel)
        code.imm(7, A1, dst, 7)
        code.edge(wide, 0, A1, ZERO)
        item(1)
        code.edge(peel, 1, count, ZERO)
        code.edge(done, ZERO)
        code.mark(wide)
        word_width = src if bitwise is not None else A1
        code.literal(word_width, 8)
        code.edge(tail, 6, count, word_width)
        if fill:
            for shift in (8, 16, 32):
                code.imm(1, src, A0, shift)
                code.reg(6, A0, A0, src)
            batch, short = object(), object()
            code.literal(src, 32)
            code.edge(short if bitwise is not None else chunk, 6, count, src)
            code.mark(batch)
            for offset in range(0, 32, 8):
                write(offset)
            code.addi(dst, dst, 32)
            code.addi(count, count, -32)
            code.edge(batch, 7, count, src)
            if bitwise is not None:
                code.mark(short)
                code.literal(word_width, 8)
            code.edge(tail, 6, count, word_width)
        elif not backward:
            batch, short = object(), object()
            batch_width = ARGS[7] if leaf_copy else A1
            code.literal(batch_width, 32)
            code.edge(short, 6, count, batch_width)
            code.mark(batch)
            for offset in range(0, 32, 8):
                code.load(A0, offset, base=src)
                code.store(A0, dst, offset)
            code.addi(dst, dst, 32)
            code.addi(src, src, 32)
            code.addi(count, count, -32)
            code.edge(batch, 7, count, batch_width)
            if leaf_copy:
                code.edge(tail, 6, count, A1)
                code.mark(short)
            else:
                code.mark(short)
                code.literal(A1, 8)
                code.edge(tail, 6, count, A1)
        code.mark(chunk)
        item(8)
        code.edge(chunk, 7, count, word_width)
        if not fill:
            code.edge(tail, ZERO)
            code.mark(unaligned)
            if leaf_copy:
                Lower.shifted_copy(code, item, dst, src, count)
            code.literal(A1, 8)
            code.edge(tail, 6, count, A1)
            next_bytes = object()
            code.mark(next_bytes)
            # Mismatched cursor alignment can fault on a doubleword access.
            # Batch bytes while retaining their direction within each block.
            if backward:
                code.addi(dst, dst, -8)
                code.addi(src, src, -8)
            for offset in (range(7, -1, -1) if backward else range(8)):
                code.load(A0, offset, base=src, byte=True)
                code.store(A0, dst, offset, byte=True)
            if not backward:
                code.addi(dst, dst, 8)
                code.addi(src, src, 8)
            code.addi(count, count, -8)
            code.edge(next_bytes, 7, count, A1)
        code.mark(tail)
        code.edge(done, 0, count, ZERO)
        tail_item = object()
        code.mark(tail_item)
        item(1)
        code.edge(tail_item, 1, count, ZERO)

    @staticmethod
    def shifted_copy(code, item, dst, src, count):
        """Copy between differently aligned views using only aligned word accesses."""
        shift, inverse, needed, previous = ARGS[3], T0, T1, ARGS[7]
        fallback, peel, batch = (object() for _ in range(3))
        # Small transfers cannot amortize the byte peel and the two-word setup.
        code.imm(3, A1, count, 96)  # sltiu
        code.edge(fallback, 1, A1, ZERO)

        # Align the destination and keep the first aligned load inside the view.
        code.reg(0, shift, ZERO, dst, 32)
        code.imm(7, shift, shift, 7)
        code.addi(shift, shift, 8)
        code.mark(peel)
        item(1)
        code.addi(shift, shift, -1)
        code.edge(peel, 1, shift, ZERO)

        code.imm(7, shift, src, 7)
        code.literal(needed, 16)
        code.reg(0, needed, needed, shift, 32)
        code.imm(7, src, src, -8)
        code.imm(1, shift, shift, 3)
        code.reg(0, inverse, ZERO, shift, 32)  # RV64 masks shift counts to six bits.
        code.load(previous, 0, base=src)
        code.reg(5, previous, previous, shift)
        code.mark(batch)
        code.load(A0, 8, base=src)
        code.reg(1, A1, A0, inverse)
        code.reg(6, A1, A1, previous)
        code.store(A1, dst)
        code.reg(5, previous, A0, shift)
        code.addi(dst, dst, 8)
        code.addi(src, src, 8)
        code.addi(count, count, -8)
        code.edge(batch, 7, count, needed)
        code.imm(5, shift, shift, 3)
        code.reg(0, src, src, shift)
        code.mark(fallback)

    @staticmethod
    def prepare_byte_add(code, high_mask, key_high):
        code.literal(A1, 0x0101010101010101)
        code.imm(1, high_mask, A1, 7)
        code.reg(0, A0, A0, A1, 1)
        code.reg(7, key_high, A0, high_mask)
        code.reg(4, A0, A0, key_high)

    @staticmethod
    def add_byte_word(code, high_mask, key_high, high):
        code.load(A1, 0, base=T0)
        code.reg(7, high, A1, high_mask)
        code.reg(4, A1, A1, high)
        code.reg(0, A1, A1, A0)  # The sum of two 7-bit lanes cannot carry across a byte.
        code.reg(4, high, high, key_high)
        code.reg(4, A1, A1, high)
        code.store(A1, T0)

    @staticmethod
    def add_bytes(code, done, *, preserve, compact=False):
        """Add a byte key to each lane of an aligned doubleword."""
        peel, wide, words, tail, each = (object() for _ in range(5))
        high_mask, key_high, high = 28, 29, 30

        def byte():
            code.load(A1, 0, base=T0, byte=True)
            code.reg(0, A1, A1, A0)
            code.store(A1, T0, byte=True)
            code.addi(T0, T0, 1)
            code.addi(T2, T2, -1)

        code.edge(done, 0, T2, ZERO)
        if compact:
            code.mark(each)
            byte()
            code.edge(each, 1, T2, ZERO)
            return
        code.literal(T1, 8)
        code.edge(tail, 6, T2, T1)
        code.mark(peel)
        code.imm(7, A1, T0, 7)
        code.edge(wide, 0, A1, ZERO)
        byte()
        code.edge(peel, 7, T2, T1)
        code.edge(tail, ZERO)
        code.mark(wide)
        # Ordinary callers can have loop locals in these registers.
        if preserve:
            code.addi(SP, SP, -32)
            for i, register in enumerate((high_mask, key_high, high)):
                code.save(register, i * 8)
        Lower.prepare_byte_add(code, high_mask, key_high)
        code.mark(words)
        Lower.add_byte_word(code, high_mask, key_high, high)
        code.addi(T0, T0, 8)
        code.addi(T2, T2, -8)
        code.edge(words, 7, T2, T1)
        code.reg(6, A0, A0, key_high)
        if preserve:
            for i, register in enumerate((high_mask, key_high, high)):
                code.load(register, i * 8)
            code.addi(SP, SP, 32)
        code.mark(tail)
        code.edge(done, 0, T2, ZERO)
        code.mark(each)
        byte()
        code.edge(each, 1, T2, ZERO)

    @staticmethod
    def sum_frame(*, pair, difference):
        return 80 if difference else 32 if pair else 16

    @staticmethod
    def sum_bytes(code, done, *, pair=False, difference=False, compact=False):
        """Accumulate four independent 16-bit lanes per aligned load."""
        if compact:
            each = object()
            code.move(A0, ZERO)
            code.edge(done, 0, T2, ZERO)
            code.mark(each)
            code.load(A1, 0, base=T0, byte=True)
            if pair:
                code.load(28, 0, base=T1, byte=True)
                if difference:
                    code.reg(0, A1, A1, 28, 32)
                    code.imm(5, 28, A1, 0x400 | 63)  # srai t3, a1, 63
                    code.reg(4, A1, A1, 28)
                    code.reg(0, A1, A1, 28, 32)
                else:
                    code.reg(4, A1, A1, 28)
                code.addi(T1, T1, 1)
            code.reg(0, A0, A0, A1)
            code.addi(T0, T0, 1)
            code.addi(T2, T2, -1)
            code.edge(each, 1, T2, ZERO)
            return
        factor, word = 28, 29
        peel, setup, chunk, tail, each = (object() for _ in range(5))
        mask = 30 if pair else T1
        lo, hi, carry, even, lane_bit = ARGS[3:]
        frame = Lower.sum_frame(pair=pair, difference=difference)
        remainder = frame - 8
        if pair:
            ready = object()
            code.move(A0, ZERO)
            code.edge(ready, 1, T2, ZERO)
            code.half(0x8082)  # c.jr ra
            code.mark(ready)
        code.addi(SP, SP, -frame)
        code.save(factor, 0)
        code.save(word, 8)
        if pair:
            code.save(mask, 16)
        if difference:
            for register, offset in zip(ARGS[3:], range(24, 64, 8)):
                code.save(register, offset)
        if not pair:
            code.move(A0, ZERO)
            code.edge(done, 0, T2, ZERO)

        def next_byte():
            code.load(A1, 0, base=T0, byte=True)
            if pair:
                code.load(word, 0, base=T1, byte=True)
                if difference:
                    code.reg(0, A1, A1, word, 32)
                    code.imm(5, word, A1, 0x400 | 63)  # srai word, a1, 63
                    code.reg(4, A1, A1, word)
                    code.reg(0, A1, A1, word, 32)
                else:
                    code.reg(4, A1, A1, word)
                code.addi(T1, T1, 1)
            code.reg(0, A0, A0, A1)
            code.addi(T0, T0, 1)
            code.addi(T2, T2, -1)

        def distance_lanes(dest, *, odd):
            if odd:
                code.imm(5, lo, word, 8)
                code.imm(5, hi, A1, 8)
            code.reg(7, lo, lo if odd else word, mask)
            code.reg(7, hi, hi if odd else A1, mask)
            # Bias each 16-bit lane by 256 so subtraction cannot borrow into its neighbor.
            code.reg(6, lo, lo, lane_bit)
            code.reg(0, lo, lo, hi, 32)
            code.reg(7, hi, lo, lane_bit)
            code.reg(4, hi, hi, lane_bit)
            code.imm(5, carry, hi, 8)
            code.reg(0, hi, hi, carry, 32)  # 255 in each lane that borrowed
            code.reg(4, lo, lo, hi)
            code.reg(7, lo, lo, mask)
            code.reg(0, dest, lo, carry)

        def add_word():
            if difference:
                distance_lanes(even, odd=False)
                distance_lanes(word, odd=True)
                code.reg(0, word, word, even)
            else:
                if pair:
                    code.reg(4, word, word, A1)
                code.imm(5, A1, word, 8)
                code.reg(7, word, word, mask)
                code.reg(7, A1, A1, mask)
                code.reg(0, word, word, A1)
            code.reg(0, word, word, factor, 1)
            code.imm(5, word, word, 48)
            code.reg(0, A0, A0, word)
            code.addi(T0, T0, 8)

        def count_words(lookahead, tail_slot):
            # The shifted load needs one full word beyond each block.
            code.imm(7, A1, T2, 7)
            code.addi(A1, A1, lookahead)
            code.save(A1, tail_slot)
            code.addi(T2, T2, -lookahead)
            code.imm(5, T2, T2, 3)

        if pair:
            prefix, shifted, merged = (object() for _ in range(3))
            code.reg(4, A1, T0, T1)
            code.imm(7, A1, A1, 7)
            code.edge(peel, 0, A1, ZERO)
            code.literal(A1, 24)
            code.edge(tail, 6, T2, A1)
            # Consume a word before rounding the right cursor down to an aligned address.
            code.literal(mask, 8)
            code.mark(prefix)
            next_byte()
            code.addi(mask, mask, -1)
            code.edge(prefix, 1, mask, ZERO)
        code.mark(peel)
        code.imm(7, A1, T0, 7)
        code.edge(setup, 0, A1, ZERO)
        next_byte()
        code.edge(peel, 1, T2, ZERO)
        code.edge(done, ZERO)
        code.mark(setup)
        code.literal(A1, 8)
        code.edge(tail, 6, T2, A1)
        for register, seed in ((mask, 255), (factor, 1)):
            code.literal(register, seed)
            for shift in (16, 32):
                code.imm(1, word, register, shift)
                code.reg(6, register, register, word)
        if difference:
            code.imm(1, lane_bit, factor, 8)
        if pair:
            code.imm(7, A1, T1, 7)
            code.edge(shifted, 1, A1, ZERO)
            count_words(0, remainder)
        code.mark(chunk)
        code.load(word, 0, base=T0)
        if pair:
            code.load(A1, 0, base=T1)
            code.addi(T1, T1, 8)
        add_word()
        if pair:
            code.addi(T2, T2, -1)
            code.edge(chunk, 1, T2, ZERO)
            code.load(T2, remainder)
            code.edge(tail, ZERO)
            code.mark(shifted)
            # The right word spans two aligned loads. Both fit when 16 bytes remain.
            code.imm(3, word, T2, 16)
            code.edge(tail, 1, word, ZERO)
            shift, inverse = 31, ARGS[2]
            code.addi(SP, SP, -16)
            code.save(shift, 0)
            code.save(inverse, 8)
            code.imm(1, shift, A1, 3)
            code.reg(0, inverse, ZERO, shift, 32)
            code.imm(7, T1, T1, -8)
            count_words(8, remainder + 16)
            code.mark(merged)
            code.load(A1, 0, base=T1)
            code.load(word, 8, base=T1)
            code.reg(5, A1, A1, shift)
            code.reg(1, word, word, inverse)
            code.reg(6, A1, A1, word)
            code.load(word, 0, base=T0)
            code.addi(T1, T1, 8)
            add_word()
            code.addi(T2, T2, -1)
            code.edge(merged, 1, T2, ZERO)
            code.imm(5, A1, shift, 3)
            code.reg(0, T1, T1, A1)
            code.load(inverse, 8)
            code.load(shift, 0)
            code.addi(SP, SP, 16)
            code.load(T2, remainder)
        else:
            code.addi(T2, T2, -8)
            code.literal(A1, 8)
            code.edge(chunk, 7, T2, A1)
        code.mark(tail)
        code.edge(done, 0, T2, ZERO)
        code.mark(each)
        next_byte()
        code.edge(each, 1, T2, ZERO)

    def forget_nonzero_assignments(self, code, scope):
        if self.nonzero:
            for node in nodes(code):
                if node.kind == "set" and node.args[0] in scope:
                    self.nonzero.discard(scope[node.args[0]][0])

    def block(self, statements, inherited, tail=False, repeated=False, proven=(), proven_nonzero=()):
        prefix_copy = borrowed_prefix_copy(self.fn) if statements is self.fn.args[2] else None
        c = self.code
        mark = self.depth, self.used
        owner_base = len(self.owners)
        previous = self.bounds
        previous_nonzero = self.nonzero
        self.bounds = set(proven) if repeated else previous.copy()
        self.nonzero = previous_nonzero.union(proven_nonzero)
        scope = inherited.copy()
        combined = False
        for i, node in enumerate(statements):
            if combined:
                combined = False
                continue
            kind, args = node.kind, node.args
            if prefix_copy and node is prefix_copy[0]:
                _, dest, source, limit = prefix_copy
                self.expression(limit, scope)
                c.move(T2, A0)
                self.load(T0, scope[dest][0])
                self.load(T1, scope[source][0])
                self.call_transfer("copy")
                continue
            if kind == "set":
                name, op, value = args
                if op == "=" and name in scope and value.kind == "bin":
                    operator, left, right = value.args
                    if operator in OPS and left.kind == "var" and left.args[0] == name:
                        op, value = operator + "=", right
                if name in scope:
                    loc = scope[name][0]
                    self.bounds = {proof for proof in self.bounds if loc not in proof}
                    if loc < 0 and op in {"+=", "-="} and value.kind == "num" and value.args[0] <= 31:
                        c.addi(~loc, ~loc, value.args[0] * (1 if op == "+=" else -1))
                        if value.args[0]:
                            self.nonzero.discard(loc)
                        continue
                if op == "=" and (value.kind == "num" or value.kind == "var" and scope[value.args[0]][1] is None):
                    known = self.known_nonzero(value, scope)
                    if name not in scope:
                        scope[name] = self.reserve(), None
                    at = scope[name][0]
                    register = ~at if at < 0 else A0
                    if value.kind == "num":
                        if value.args[0]:
                            c.literal(register, value.args[0])
                        else:
                            register = ZERO
                    else:
                        source = scope[value.args[0]][0]
                        if source < 0:
                            register = ~source
                        else:
                            self.load(register, source)
                    self.save(at, register)
                    if known:
                        self.nonzero.add(at)
                    else:
                        self.nonzero.discard(at)
                    continue
                pair = self.expression(value, scope)
                known = op in {"=", "|=", "/=", "%="} and self.known_nonzero(value, scope)
                fresh = name not in scope
                if fresh:
                    scope[name] = self.reserve(), self.reserve() if pair else None
                at, second = scope[name]
                if op != "=":
                    left = ~at if at < 0 else T0
                    if at >= 0:
                        self.load(left, at)
                    self.arithmetic(op[:-1], left, A0, left if at < 0 else A0, nonzero=known)
                if op == "=" or at >= 0:
                    self.save(at, A0)
                if pair:
                    self.save(second, A1)
                if not pair and (op in {"=", "|="} and known or op == "|=" and at in self.nonzero):
                    self.nonzero.add(at)
                else:
                    self.nonzero.discard(at)
                if fresh and self.is_owner(value):
                    self.owners.append((at, second))
            elif kind == "ret":
                last = tail and i + 1 == len(statements)
                if self.tag_exits:
                    self.tagged_return(args[0], scope, last)
                else:
                    pair = self.expression(args[0], scope)
                    self.return_value(pair, last)
            elif kind == "do":
                self.expression(args[0], scope)
                if self.is_owner(args[0]):
                    self.dispose()
            elif kind in {"store", "_set_element8"}:
                if i + 1 < len(statements) and self.store_divmod(args, statements[i + 1], scope):
                    combined = True
                else:
                    self.byte_store(args, scope)
            elif kind in MEMORY_STORES:
                name, index, value = args
                width = MEMORY_STORES[kind]
                mark = self.depth, self.used
                self.word_address(*scope[name], index, scope, width, scaled=kind in ELEMENT_STORES)
                address = self.reserve()
                self.save(address, T0)
                self.expression(value, scope)
                self.load(T0, address)
                self.word_transfer(width, store=True, big_endian=kind in BIG_ENDIAN_STORES)
                self.depth, self.used = mark
            elif kind in {"fill", "copy", "slide"}:
                self.bulk(kind, args, scope)
            elif kind in {"split", "array_split"}:
                self.split(args, scope, shift=ARRAY_SHIFTS[node.element_type] if kind == "array_split" else 0)
            elif kind == "record_window":
                source, offset, width, row, body, checked = args
                saved = self.depth, self.used
                pointer, size = scope[source]
                self.expression(offset, scope)
                c.literal(T1, width)
                if checked:
                    self.load(T0, size)
                    self.guard(6, T0, T1)
                    c.reg(0, T0, T0, T1, 32)
                    self.guard(6, T0, A0)
                row_ptr, row_len = self.reserve(), self.reserve()
                self.save(row_len, T1)
                self.load(T0, pointer)
                c.reg(0, T0, T0, A0)
                self.save(row_ptr, T0)
                self.block(body, scope | {row: (row_ptr, row_len)})
                self.depth, self.used = saved
                self.bounds.clear()
                self.forget_nonzero_assignments(body, scope)
            elif kind == "trybind":
                name, value, *failure = args
                view = node.element_type in VIEW_OPTIONS
                absent, tested = (4, A1) if view else (0, A0)
                propagation = self.tag_exits[1] if self.tag_exits else self.exit
                if not (not view and not failure and self.tag_exits
                        and self.projected_call(value, scope, (None, propagation))):
                    self.expression(value, scope)
                    if self.owners or failure:
                        success = object()
                        c.edge(success, absent ^ 1, tested, ZERO)
                        if failure:
                            self.expression(failure[0], scope)
                        if self.tag_exits:
                            c.edge(propagation, ZERO)
                        else:
                            self.return_value(True)
                        c.mark(success)
                    else:
                        c.edge(propagation, absent, tested, ZERO)
                offset, length = scope[name] = self.reserve(), self.reserve() if view else None
                self.save(offset, A0 if view else A1)
                if view:
                    self.save(length, A1)
            elif kind == "match":
                self.match(args, scope, view=node.element_type in VIEW_OPTIONS)
                self.forget_nonzero_assignments(node, scope)
            elif kind in JUMPS:
                self.release(self.loops[-1 - args[0]][2])
                c.edge(self.jump_target(kind, args[0]), ZERO)
            elif kind == "if":
                test, yes, no = args
                nonzero_yes = self.nonzero_slots(test, scope, True)
                nonzero_no = self.nonzero_slots(test, scope, False)
                if (not no and len(yes) == 1 and yes[0].kind in JUMPS
                        and len(self.owners) == self.loops[-1 - yes[0].args[0]][2]):
                    transfer = yes[0]
                    self.branch(test, scope, self.jump_target(transfer.kind, transfer.args[0]), True)
                else:
                    other, done = object(), object()
                    self.branch(test, scope, other)
                    self.block(yes, scope, proven_nonzero=nonzero_yes)
                    if no:
                        c.edge(done, ZERO)
                    c.mark(other)
                    self.block(no, scope, proven_nonzero=nonzero_no)
                    c.mark(done)
                self.forget_nonzero_assignments(node, scope)
                if always_returns(yes):
                    self.nonzero.update(nonzero_no)
                    self.forget_nonzero_assignments(no, scope)
                elif always_returns(no):
                    self.nonzero.update(nonzero_yes)
                    self.forget_nonzero_assignments(yes, scope)
                if not no and always_returns(yes) and test.kind == "bin" and test.args[0] == ">=":
                    _, index, bound = test.args
                    if index.kind == "var" and bound.kind == "len" and bound.args[0].kind == "var":
                        at, size = scope[bound.args[0].args[0]]
                        self.bounds.add((at, size, scope[index.args[0]][0]))
                else:
                    self.bounds.clear()
            elif kind in LOOPS:
                self.forget_nonzero_assignments(node, scope)
                self.loop(kind, args, scope, statements, i)
                self.bounds.clear()
            else:
                raise H0Error(f"RV64 backend cannot lower instruction {kind!r}")
        if len(self.owners) > owner_base and not always_returns(statements):
            self.release(owner_base)
        del self.owners[owner_base:]
        self.depth, self.used = mark
        self.bounds = previous
        self.nonzero = previous_nonzero

    def match(self, args, scope, *, view=False):
        family, value, left, yes, right, no = args
        c = self.code
        if family == "result":
            update = payload_update(yes, left)
            if update and update[0] in scope and update == payload_update(no, right):
                if not self.projected_call(value, scope, (None, None)):
                    self.expression(value, scope)
                target, operator = update
                at = scope[target][0]
                if operator == "=":
                    self.save(at, A1)
                else:
                    register = ~at if at < 0 else T0
                    self.load(register, at)
                    self.arithmetic(operator[:-1], register, A1, register)
                    self.save(at, register)
                self.bounds.clear()
                return
        elif not view and returns_option_or_zero(yes, no, left):
            # Every None has a zero payload internally.
            if not self.projected_call(value, scope, (None, None)):
                self.expression(value, scope)
            c.move(A0, A1)
            self.return_value(False)
            return
        self.expression(value, scope)
        otherwise, done = object(), object()
        mark = self.depth, self.used
        c.edge(otherwise, 4 if view else 0, A1 if view else A0, ZERO)
        for successful, name, body in ((True, left, yes), (False, right, no)):
            arm = scope
            if name:
                local = self.reserve()
                length = self.reserve() if view else None
                self.save(local, A0 if view else A1)
                if view:
                    self.save(length, A1)
                arm = scope | {name: (local, length)}
            self.block(body, arm)
            self.depth, self.used = mark
            if successful:
                if not always_returns(yes):
                    c.edge(done, ZERO)
                c.mark(otherwise)
        c.mark(done)
        self.bounds.clear()

    def repeat_invariant_update(self, end, update, scope):
        target, op, value = update
        c = self.code
        mark = self.depth, self.used
        done = object()
        count_slot = None
        if end.kind == "num":
            if not end.args[0]:
                return
        elif simple(end):
            c.edge(done, 0, self.operand(end, scope, T1), ZERO)
        else:
            self.expression(end, scope)
            c.edge(done, 0, A0, ZERO)
            count_slot = self.reserve()
            self.save(count_slot, A0)

        # Even XOR counts still evaluate the mask when the range is nonempty.
        self.expression(value, scope)
        if op != "^" or end.kind != "num":
            if count_slot is None:
                count = self.operand(end, scope, T1)
            else:
                count = ~count_slot if count_slot < 0 else T1
                self.load(count, count_slot)
            if op == "^":
                c.imm(7, T1, count, 1)
                c.edge(done, 0, T1, ZERO)
            else:
                self.arithmetic("*", A0, count)
        if op != "^" or end.kind != "num" or end.args[0] & 1:
            slot = scope[target][0]
            previous = ~slot if slot < 0 else T0
            self.load(previous, slot)
            self.arithmetic(op, previous, A0, previous)
            self.save(slot, previous)
        c.mark(done)
        self.depth, self.used = mark

    def loop(self, kind, args, scope, block, position):
        c = self.code
        if kind == "while" and (scan := byte_scan(*args, scope)) and self.scan_bytes(scan, scope):
            return
        if kind == "for" and (word := little_endian_word_read(args)):
            target, view, start = word
            pointer, size = scope[view]
            self.load(A0, scope[start][0])
            self.load(T1, size)
            c.literal(T2, 8)
            self.guard(6, T1, T2)
            c.addi(T1, T1, -8)
            self.guard(6, T1, A0)
            self.load(T0, pointer)
            c.reg(0, T0, T0, A0)
            load_little_endian_word(c, T0, A0)
            at = scope[target][0]
            self.load(T1, at)
            c.reg(6, A0, A0, T1)
            self.save(at, A0)
            return
        if kind == "for" and (pair := paired_byte_reduction(args)) is not None:
            op, accum, left, right = pair
            self.expression(args[1], scope)
            c.move(T2, A0)
            self.load(T0, scope[left][0])
            self.load(T1, scope[right][0])
            self.call_transfer("pair_" + op)
            at = scope[accum][0]
            self.load(T0, at)
            c.reg(0, A0, A0, T0)
            self.save(at, A0)
            return
        if kind == "for" and (update := byte_update_loop(args)) is not None:
            view, op, key = update
            ptr, size = scope[view]
            saved = self.depth, self.used
            if args[1].kind != "len":
                self.expression(args[1], scope)
                size = self.reserve()
                self.save(size, A0)
            self.expression(key, scope)
            c.imm(7, A0, A0, 255)
            self.load(T0, ptr)
            self.load(T2, size)
            self.depth, self.used = saved
            self.call_transfer(op)
            return
        reduction = byte_reduction(args) if kind == "for" else None
        if reduction:
            accum, view = reduction
            ptr, size = scope[view]
            self.load(T0, ptr)
            self.load(T2, size)
            self.call_transfer("sum")
            at = scope[accum][0]
            register = ~at if at < 0 else T0
            self.load(register, at)
            c.reg(0, register, register, A0)
            self.save(at, register)
            return
        if kind == "for" and self.opt != "size":
            scalars = {name for name, (_, size) in scope.items() if size is None}
            if reduction := byte_xor_reduction(args, scope, scalars, block, position, minimum=8):
                target, view = reduction
                self.reduce_byte_xor(scope[target][0], scope[view], args[1], scope)
                return
            if extremum := byte_extremum_reduction(args, scalars, block, position):
                target, view, maximum, _ = extremum
                self.reduce_byte_extremum(scope[target][0], scope[view], maximum, args[1], scope)
                return
            for width in (8, 16, 32):
                if filtered := masked_element_reduction(args, scalars, width, block, position):
                    target, view, predicate, key, count, proof, _ = filtered
                    cap = min(map(scalar_upper_bound, min_selection_operands(proof) or (proof,)))
                    self.reduce_masked_elements(scope[target][0], scope[view], predicate, key, count, args[1], scope, width // 8, cap)
                    return
        if kind == "for" and self.opt != "size" and (weighted := indexed_byte_product(args, scope)) is not None:
            target, view = weighted
            self.sum_indexed_bytes(scope[target][0], scope[view])
            return
        if kind == "for" and self.square_sum(args, scope):
            return
        if kind == "for":
            index, end, body = args
            scalars = {local for local, (_, size) in scope.items() if size is None}
            if target := counted_index_sum(index, body, scalars):
                self.expression(end, scope)
                c.addi(T0, A0, -1)
                c.imm(6, T0, T0, 1)  # (n - 1) | 1
                c.imm(5, A0, A0, 1)  # floor(n / 2)
                c.reg(0, A0, A0, T0, 1)
                slot = scope[target][0]
                dest = ~slot if slot < 0 else T0
                self.load(dest, slot)
                c.reg(0, dest, dest, A0)
                self.save(slot, dest)
                return
            if update := invariant_scalar_update(index, body, scalars):
                self.repeat_invariant_update(end, update, scope)
                return
            if self.opt != "size" and (search := byte_predicate_loop(args, scope, scalar_keys=scalars)):
                view, predicate, reverse = search
                value, equal, result = predicate
                key = scope[value][0] if isinstance(value, str) else None
                self.byte_predicate(scope[view], value, equal, result, reverse=reverse, key=key)
                return
            if self.opt != "size" and end.kind == "len" and end.args[0].kind == "var" and len(body) == 1:
                view, = end.args[0].args
                pattern = byte_rotate_xor_pattern(body[0], view, index, scalars)
                if pattern is not None:
                    target, count, key = pattern
                    self.byte_rotate_xor(scope[view], scope[target][0], count, key, scope)
                    return
        mark = self.depth, self.used
        head, step, stop = object(), object(), object()
        self.loops.append((stop, step, len(self.owners)))
        if kind == "for":
            name, end, body = args
            loop_nodes = tuple(nodes(body))
            changes = {n.args[0] for n in loop_nodes if n.kind == "set"}
            changes_index = name in changes
            countdown = not changes_index and not any(n.kind == "var" and n.args == (name,) for n in loop_nodes)
            self.expression(end, scope)
            if end.kind != "num" or not end.args[0]:
                c.edge(stop, 0, A0, ZERO)
            bound = None if countdown else self.reserve()
            counter = self.reserve()
            if countdown:
                self.save(counter, A0)
            else:
                self.save(bound, A0)
                self.save(counter, ZERO)
            left = ~counter if counter < 0 else T0
            local = self.reserve() if changes_index else counter
            literals = self.loop_literals
            if len(self.bank) - self.used >= 4:
                # A wide literal costs several instructions each time it is used.
                counts = Counter(n.args[0] for n in loop_nodes if n.kind == "num"
                                 and 1 << 31 <= n.args[0] < (1 << 64) - (1 << 31)
                                 and n.args[0] not in literals)
                if counts:
                    number, _ = counts.most_common(1)[0]
                    register = ~self.reserve()
                    c.literal(register, number)
                    self.loop_literals = literals | {number: register}
            c.mark(head)
            if changes_index:
                if counter >= 0:
                    self.load(left, counter)
                self.save(local, left)
            proven = () if countdown or changes_index else tuple(
                (*scope[view], local) for view in loop_length_views(end) if view not in changes)
            inner_scope = scope if countdown else scope | {name: (local, None)}
            self.block(body, inner_scope, repeated=True, proven=proven)
            self.loop_literals = literals
            c.mark(step)
            if counter >= 0:
                self.load(left, counter)
            c.addi(left, left, -1 if countdown else 1)
            if counter >= 0:
                self.save(counter, left)
            if countdown:
                c.edge(head, 1, left, ZERO)
            else:
                right = ~bound if bound < 0 else T1
                if bound >= 0:
                    self.load(right, bound)
                c.edge(head, 6, left, right)
        elif kind == "repeat":
            test, body = args
            c.mark(head)
            self.block(body, scope, repeated=True)
            c.mark(step)
            self.branch(test, scope, head, True)
        else:
            test, body = args
            if proof := checked_countdown(block[position - 1] if position else None, test, body):
                view, count = proof
                bound = (*scope[view], scope[count][0])
                self.branch(test, scope, stop)
                literals = self.loop_literals
                if self.used + 2 <= len(self.bank):
                    for store, update in zip(body, body[1:]):
                        if store.kind == "store" and (pair := stored_remainder_and_quotient(store.args[2], update)):
                            divisor = pair[1]
                            if divisor not in literals:
                                register = ~self.reserve()
                                c.literal(register, divisor)
                                self.loop_literals = literals | {divisor: register}
                            break
                c.mark(head)
                self.block(body[:1], scope, repeated=True)
                self.block(body[1:], scope, repeated=True, proven=(bound,))
                self.loop_literals = literals
                c.mark(step)
                self.branch(test, scope, head, True)
            else:
                c.mark(head)
                c.mark(step)
                if test.kind != "num" or not test.args[0]:
                    self.branch(test, scope, stop)
                self.block(body, scope, repeated=True, proven_nonzero=self.nonzero_slots(test, scope, True))
                c.edge(head, ZERO)
        c.mark(stop)
        self.loops.pop()
        self.depth, self.used = mark

    def reduce_byte_xor(self, accumulator, view, end, scope):
        c = self.code
        peel, aligned, words, tail, scalar, done = (object() for _ in range(6))
        self.expression(end, scope)
        c.move(T2, A0)
        self.load(T0, view[0])
        c.move(A0, ZERO)
        c.literal(A1, 8)
        c.edge(tail, 6, T2, A1)
        c.mark(peel)
        c.imm(7, T1, T0, 7)
        c.edge(aligned, 0, T1, ZERO)
        c.load(T1, 0, base=T0, byte=True)
        c.reg(4, A0, A0, T1)
        c.addi(T0, T0, 1)
        c.addi(T2, T2, -1)
        c.edge(peel, ZERO)
        c.mark(aligned)
        c.edge(tail, 6, T2, A1)
        c.mark(words)
        c.load(T1, 0, base=T0)
        c.reg(4, A0, A0, T1)
        c.addi(T0, T0, 8)
        c.addi(T2, T2, -8)
        c.edge(words, 7, T2, A1)
        for shift in (32, 16, 8):
            c.imm(5, T1, A0, shift)
            c.reg(4, A0, A0, T1)
        c.imm(7, A0, A0, 255)
        c.mark(tail)
        c.edge(done, 0, T2, ZERO)
        c.mark(scalar)
        c.load(T1, 0, base=T0, byte=True)
        c.reg(4, A0, A0, T1)
        c.addi(T0, T0, 1)
        c.addi(T2, T2, -1)
        c.edge(scalar, 1, T2, ZERO)
        c.mark(done)
        self.load(T1, accumulator)
        c.reg(4, A0, A0, T1)
        self.save(accumulator, A0)

    def reduce_byte_extremum(self, accumulator, view, maximum, end, scope):
        c = self.code
        head, advance, update, store, done = (object() for _ in range(5))
        cursor, limit = T0, T2
        if end.kind == "len":
            self.load(limit, view[1])
        else:
            self.expression(end, scope)
            c.move(limit, A0)
        c.edge(done, 0, limit, ZERO)
        self.load(A0, accumulator)
        terminal = T1 if maximum else ZERO
        if maximum:
            c.literal(terminal, 255)
        c.edge(done, 7 if maximum else 0, A0, terminal)
        self.load(cursor, view[0])
        c.reg(0, limit, cursor, limit)
        c.mark(head)
        c.load(A1, 0, base=cursor, byte=True)
        left, right = (A0, A1) if maximum else (A1, A0)
        c.edge(update, 6, left, right)
        c.mark(advance)
        c.addi(cursor, cursor, 1)
        c.edge(head, 1, cursor, limit)
        c.mark(store)
        self.save(accumulator, A0)
        c.edge(done, ZERO)
        c.mark(update)
        c.move(A0, A1)
        c.edge(store, 0, A0, terminal)
        c.edge(advance, ZERO)
        c.mark(done)

    def reduce_masked_elements(self, accumulator, view, predicate, key, count, end, scope, step, cap):
        c = self.code
        store, done = object(), object()
        cursor, threshold, remaining = T0, T1, T2
        scratch, limit = ARGS[2:4]
        if end.kind == "len":
            self.load(remaining, view[1])
        else:
            self.expression(end, scope)
            c.move(remaining, A0)
        c.edge(done, 0, remaining, ZERO)
        self.load(cursor, view[0])
        self.load(A0, accumulator)
        if key.kind == "num":
            c.literal(threshold, key.args[0])
        else:
            self.load(threshold, scope[key.args[0]][0])
        if step > 1 and (count or predicate in {"==", ">", ">="}):
            c.imm(5, A1, threshold, step * 8)
            if predicate in {"==", ">", ">="}:
                c.edge(done, 1, A1, ZERO)
            else:
                in_range = object()
                c.edge(in_range, 0, A1, ZERO)
                c.reg(0, A0, A0, remaining)
                self.save(accumulator, A0)
                c.edge(done, ZERO)
                c.mark(in_range)

        mark = self.depth
        masked = predicate not in {"==", "!="}
        lanes = 4 if step <= 2 else 2
        short = cap <= lanes
        clobbered = [scratch] if masked and not count else []
        if not short or step > 1:
            clobbered.append(limit)
        saved = [(reg, self.reserve_stack()) for reg in clobbered
                 if reg in self.bank[:self.used] and accumulator != ~reg]
        for reg, slot in saved:
            self.save(slot, reg)

        def accumulate():
            if count:
                if not masked:
                    c.reg(4, A1, A1, threshold)
                    if predicate == "==":
                        c.imm(3, A1, A1, 1)
                    else:
                        c.reg(3, A1, ZERO, A1)
                else:
                    a, b = (threshold, A1) if predicate in {">", "<="} else (A1, threshold)
                    c.reg(3, A1, a, b)
                    if predicate in {"<=", ">="}:
                        c.imm(4, A1, A1, 1)
                c.reg(0, A0, A0, A1)
                return
            if not masked:
                skip = object()
                c.edge(skip, int(predicate == "=="), A1, threshold)
                c.reg(0, A0, A0, A1)
                c.mark(skip)
                return
            a, b = (threshold, A1) if predicate in {">", "<="} else (A1, threshold)
            c.reg(3, scratch, a, b)
            if predicate in {"<=", ">="}:
                c.addi(scratch, scratch, -1)
            else:
                c.reg(0, scratch, ZERO, scratch, 32)
            c.reg(7, A1, A1, scratch)
            c.reg(0, A0, A0, A1)

        def read(offset):
            if step == 1:
                c.load(A1, offset, base=cursor, byte=True)
            else:
                opcode = 0x5003 if step == 2 else 0x6003  # lhu / lwu
                c.word(opcode | A1 << 7 | cursor << 15 | offset << 20)
            accumulate()

        if step > 1:
            unaligned = object()
            c.imm(7, limit, cursor, step - 1)
            c.edge(unaligned, 1, limit, ZERO)
        if short:
            each = object()
            c.mark(each)
            read(0)
            c.addi(cursor, cursor, step)
            c.addi(remaining, remaining, -1)
            c.edge(each, 1, remaining, ZERO)
        else:
            shift = step.bit_length() - 1
            entries = tuple(object() for _ in range(lanes))
            c.imm(7, A1, remaining, lanes - 1)
            if shift:
                c.imm(1, remaining, remaining, shift)
            c.reg(0, limit, cursor, remaining)
            c.edge(entries[0], 0, A1, ZERO)
            # Skip the leading lanes of a partial block. Only loads whose
            # offsets reach the input view are executed.
            c.addi(A1, A1, -lanes)
            offset = A1
            if shift:
                c.imm(1, remaining, A1, shift)
                offset = remaining
            c.reg(0, cursor, cursor, offset)
            for entry in entries[1:-1]:
                c.addi(A1, A1, 1)
                c.edge(entry, 0, A1, ZERO)
            c.edge(entries[-1], ZERO)
            for offset, entry in enumerate(entries):
                c.mark(entry)
                read(offset * step)
            c.addi(cursor, cursor, lanes * step)
            c.edge(entries[0], 1, cursor, limit)
        if step > 1:
            c.edge(store, ZERO)
            c.mark(unaligned)
            c.load(A1, 0, base=cursor, byte=True)
            for offset in range(1, step):
                c.load(limit, offset, base=cursor, byte=True)
                c.imm(1, limit, limit, offset * 8)
                c.reg(6, A1, A1, limit)
            accumulate()
            c.addi(cursor, cursor, step)
            c.addi(remaining, remaining, -1)
            c.edge(unaligned, 1, remaining, ZERO)
        c.mark(store)
        self.save(accumulator, A0)
        for reg, slot in saved:
            self.load(reg, slot)
        self.depth = mark
        c.mark(done)

    def sum_indexed_bytes(self, accumulator, view):
        c = self.code
        cursor, index, remaining = T0, T1, T2
        mask, ones, weights, word, odd, blocks = ARGS[2:]
        peel, aligned, chunk, tail, each, store, done = (object() for _ in range(7))
        self.load(remaining, view[1])
        c.edge(done, 0, remaining, ZERO)
        self.load(cursor, view[0])
        self.load(A0, accumulator)
        c.move(index, ZERO)

        def byte():
            c.load(A1, 0, base=cursor, byte=True)
            c.reg(0, A1, A1, index, 1)
            c.reg(0, A0, A0, A1)
            c.addi(cursor, cursor, 1)
            c.addi(index, index, 1)

        c.mark(peel)
        c.imm(5, A1, remaining, 3)
        c.edge(tail, 0, A1, ZERO)
        c.imm(7, A1, cursor, 7)
        c.edge(aligned, 0, A1, ZERO)
        byte()
        c.addi(remaining, remaining, -1)
        c.edge(peel, ZERO)

        c.mark(aligned)
        saved = [reg for reg in ARGS[2:] if reg in self.bank[:self.used]]
        frame = (len(saved) * 8 + 15) & -16
        if saved:
            c.addi(SP, SP, -frame)
            for i, reg in enumerate(saved):
                c.save(reg, i * 8)
        c.imm(5, blocks, remaining, 3)
        c.imm(7, remaining, remaining, 7)
        c.literal(ones, 0x00010001)
        c.imm(1, A1, ones, 32)
        c.reg(6, ones, ones, A1)
        c.literal(mask, 255)
        c.reg(0, mask, mask, ones, 1)
        c.literal(weights, 0x0000000100020003)
        c.mark(chunk)
        c.load(word, 0, base=cursor)
        c.imm(5, odd, word, 8)
        c.reg(7, odd, odd, mask)
        c.reg(7, word, word, mask)
        c.reg(0, word, word, odd)
        # Lane j contains byte[2*j] + byte[2*j+1]. The top lane of
        # the coefficient product sums j * lane[j] without a carry.
        c.reg(0, A1, word, weights, 1)
        c.imm(5, A1, A1, 48)
        c.imm(1, A1, A1, 1)
        c.reg(0, odd, odd, ones, 1)
        c.imm(5, odd, odd, 48)
        c.reg(0, A1, A1, odd)  # 2*j plus the extra weight of each odd byte
        c.reg(0, word, word, ones, 1)
        c.imm(5, word, word, 48)
        c.reg(0, word, word, index, 1)
        c.reg(0, A1, A1, word)
        c.reg(0, A0, A0, A1)
        c.addi(cursor, cursor, 8)
        c.addi(index, index, 8)
        c.addi(blocks, blocks, -1)
        c.edge(chunk, 1, blocks, ZERO)
        if saved:
            for i, reg in enumerate(saved):
                c.load(reg, i * 8)
            c.addi(SP, SP, frame)

        c.edge(store, 0, remaining, ZERO)
        c.mark(tail)
        c.reg(0, remaining, cursor, remaining)
        c.mark(each)
        byte()
        c.edge(each, 6, cursor, remaining)
        c.mark(store)
        self.save(accumulator, A0)
        c.mark(done)

    def scan_bytes(self, scan, scope):
        index, view, total, limit, guards = scan
        constants = dict.fromkeys(value for _, value in guards if value)
        if self.used + len(constants) > len(self.bank):
            return False
        used = self.used
        for value in constants:
            constants[value] = ~self.reserve()

        index, total, limit = (scope[name][0] for name in (index, total, limit))
        ptr, size = scope[view]
        cursor, end, accum, bound, byte = A0, A1, T0, T1, T2
        c = self.code
        head, step, finish, done = (object() for _ in range(4))
        self.load(cursor, index)
        self.load(end, size)
        c.edge(done, 7, cursor, end)
        self.load(byte, ptr)
        # A valid view has a nonwrapping end. Advance only while the cursor is below it.
        c.reg(0, end, end, byte)
        c.reg(0, cursor, cursor, byte)
        self.load(accum, total)
        self.load(bound, limit)
        for value, register in constants.items():
            c.literal(register, value)

        c.mark(head)
        c.load(byte, 0, cursor, byte=True)
        c.addi(cursor, cursor, 1)
        for action, value in guards:
            c.edge(finish if action == "break" else step, 0, byte, constants.get(value, ZERO))
        c.reg(0, accum, accum, byte)
        c.edge(finish, 7, accum, bound)
        c.mark(step)
        c.edge(head, 6, cursor, end)
        c.mark(finish)
        self.save(total, accum)
        self.load(byte, ptr)
        c.reg(0, cursor, cursor, byte, 32)
        self.save(index, cursor)
        c.mark(done)
        self.used = used
        return True

    def byte_predicate(self, view, value, equal, result, *, reverse=False, key=None):
        """Test aligned words and stop at the first block containing a decisive byte."""
        c = self.code
        peel, wide, group, tail, step, found, done = (object() for _ in range(7))
        mark = self.depth, self.used
        position = result is None
        nonzero_key = key is not None or value != 0
        direction = -1 if reverse else 1
        byte_offset = -1 if reverse else 0

        def stash(value):
            if value == 0:
                return ~ZERO
            loc = self.reserve()
            register = ~loc if loc < 0 else T2
            c.literal(register, value)
            self.save(loc, register)
            return loc

        def register(loc):
            if loc < 0:
                return ~loc
            self.load(T2, loc)
            return T2

        def test_byte():
            c.load(A0, byte_offset, base=T0, byte=True)
            c.edge(found, 0 if equal else 1, A0, T2 if nonzero_key else ZERO)
            c.addi(T0, T0, direction)
            c.addi(T1, T1, -1)

        def load_key():
            if key is not None:
                self.load(T2, key)
            elif value:
                c.literal(T2, value)

        self.load(T0, view[0])
        self.load(T1, view[1])
        if reverse:
            c.reg(0, T0, T0, T1)
        c.edge(done, 0, T1, ZERO)
        load_key()
        if key is not None:
            c.literal(A0, 255)
            c.edge(done if equal else found, 6, A0, T2)  # unsigned key > 255
        c.mark(peel)
        c.imm(7, A0, T0, 7)
        c.edge(wide, 0, A0, ZERO)
        test_byte()
        c.edge(peel, 1, T1, ZERO)
        c.edge(done, ZERO)
        c.mark(wide)
        c.addi(T1, T1, -8)
        c.edge(tail, 4, T1, ZERO)
        c.load(A0, byte_offset, base=T0, byte=True)
        c.edge(found, 0 if equal else 1, A0, T2 if nonzero_key else ZERO)
        if equal:
            ones, highs = self.reserve(), self.reserve()
            c.literal(A1, 0x01010101)
            c.imm(1, T2, A1, 32)
            c.reg(6, A1, A1, T2)
            self.save(ones, A1)
            c.imm(1, T2, A1, 7)
            self.save(highs, T2)
        if key is not None or equal and 0 < value < 255:
            needle = self.reserve()
            if key is not None:
                self.load(A0, key)
            else:
                c.literal(A0, value)
            if equal:
                lanes = register(ones)
            else:
                lanes = T2
                c.literal(lanes, 0x0101010101010101)
            c.reg(0, A0, A0, lanes, 1)
            self.save(needle, A0)
        else:
            needle = stash(value * 0x0101010101010101)
        c.mark(group)
        c.load(A0, -8 if reverse else 0, base=T0)
        # The match mask only proves presence. For position, revisit this word in order.
        matched = tail if position else found
        if equal:
            if nonzero_key:
                c.reg(4, A0, A0, register(needle))
            # (x - ones) & ~x & highs is nonzero if any byte in x is zero.
            c.reg(0, A1, A0, register(ones), 32)
            c.imm(4, A0, A0, -1)
            c.reg(7, A1, A1, A0)
            c.reg(7, A1, A1, register(highs))
            c.edge(matched, 1, A1, ZERO)
        else:
            c.edge(matched, 1, A0, register(needle))
        c.addi(T0, T0, direction * 8)
        c.addi(T1, T1, -8)
        c.edge(group, 5, T1, ZERO)
        c.mark(tail)
        c.addi(T1, T1, 8)
        c.edge(done, 0, T1, ZERO)
        load_key()
        c.mark(step)
        test_byte()
        c.edge(step, 1, T1, ZERO)
        c.edge(done, ZERO)
        c.mark(found)
        if position:
            c.reg(0, A1, T0, register(view[0]), 32)  # pointer difference is the index
            if reverse:
                c.addi(A1, A1, -1)  # the reverse cursor points one byte past the match
            c.literal(A0, 1)
        else:
            c.literal(A0, result)
        self.depth, self.used = mark
        self.return_value(position)
        c.mark(done)

    def byte_rotate_xor(self, view, target, count, key, scope):
        c = self.code
        batch, tail, step, done = (object() for _ in range(4))
        mark = self.depth, self.used
        key_slot = self.reserve() if key is not None else None
        batch_key = key is not None and count % 16 != 0

        def rotate(dest, source, distance):
            distance &= 63
            if distance:
                c.imm(5, T2, source, 64 - distance)
                c.imm(1, dest, source, distance)
                c.reg(6, dest, dest, T2)
            else:
                c.move(dest, source)

        self.load(T0, view[0])
        self.load(T1, view[1])
        self.load(A0, target)
        c.addi(T1, T1, -8)
        c.edge(tail, 4, T1, ZERO)
        if batch_key:
            c.move(A1, self.operand(key, scope, A1))
            # Double the number of covered rotations after each XOR.
            for stride in (1, 2, 4):
                rotate(A0, A1, count * stride)
                c.reg(4, A1, A1, A0)
            self.save(key_slot, A1)
            self.load(A0, target)
        c.mark(batch)
        rotate(A0, A0, count * 8)
        if batch_key:
            self.load(A1, key_slot)
            c.reg(4, A0, A0, A1)
        for offset in range(8):
            c.load(A1, offset, base=T0, byte=True)
            distance = ((7 - offset) * count) & 63
            if 0 < distance <= 56:
                c.imm(1, A1, A1, distance)
            elif distance:
                rotate(A1, A1, distance)
            c.reg(4, A0, A0, A1)
        c.addi(T0, T0, 8)
        c.addi(T1, T1, -8)
        c.edge(batch, 5, T1, ZERO)
        c.mark(tail)
        c.addi(T1, T1, 8)
        c.edge(done, 0, T1, ZERO)
        if key is not None:
            self.save(key_slot, self.operand(key, scope, A1))
        c.mark(step)
        rotate(A0, A0, count)
        c.load(A1, 0, base=T0, byte=True)
        if key is not None:
            self.load(T2, key_slot)
            c.reg(4, A1, A1, T2)
        c.reg(4, A0, A0, A1)
        c.addi(T0, T0, 1)
        c.addi(T1, T1, -1)
        c.edge(step, 1, T1, ZERO)
        c.mark(done)
        self.save(target, A0)
        self.depth, self.used = mark

    def square_sum(self, args, scope):
        idx, end, body = args
        target = square_sum_accumulator(idx, body)
        if target not in scope:
            return False
        c = self.code
        self.expression(end, scope)
        # Divide the even factor first. Division by 3 is multiplication by its
        # modular inverse, so the remaining products can wrap at 64 bits.
        c.addi(T0, A0, -1)
        c.imm(6, T0, T0, 1)
        c.imm(5, T1, A0, 1)
        c.imm(1, T2, A0, 1)
        c.addi(T2, T2, -1)
        c.reg(0, T1, T1, T0, 1)
        c.reg(0, T1, T1, T2, 1)
        c.literal(T2, MAX)
        c.literal(T0, 3)
        c.reg(5, T2, T2, T0, 1)
        c.imm(1, T2, T2, 1)
        c.addi(T2, T2, 1)  # 2 * (UINT64_MAX / 3) + 1
        c.reg(0, A0, T1, T2, 1)
        loc, _ = scope[target]
        if loc < 0:
            c.reg(0, ~loc, ~loc, A0)
        else:
            self.load(T0, loc)
            c.reg(0, A0, T0, A0)
            self.save(loc, A0)
        return True

    def compile(self, output):
        name, params, body = self.fn.args
        if self.compile_leaf(output, name, params, body):
            return
        pairs = {*self.fn.byte_params, *self.fn.owner_params, *(i for i, _ in self.fn.tag_params)}
        scope = {param: (self.reserve(), self.reserve() if i in pairs else None)
                 for i, param in enumerate(params)}
        self.owners = [scope[params[i]] for i in self.fn.owner_params]
        optional_views = {i for i, ty in self.fn.tag_params if ty in VIEW_OPTIONS}
        views = sorted(set(self.fn.byte_params) | optional_views)
        for i in views:
            ptr, size = scope[params[i]]
            length = ~size if size < 0 else T0
            address = ~ptr if ptr < 0 else T1
            self.load(length, size)
            ready = object()
            if i in optional_views:
                self.code.literal(T2, MAX)
                self.code.edge(ready, 0, length, T2)
            self.guard(4, length, ZERO)
            self.code.edge(ready, 0, length, ZERO)
            self.load(address, ptr)
            self.guard(0, address, ZERO)
            self.code.reg(0, T2, address, length)
            self.guard(6, T2, address)
            self.code.mark(ready)
        for pos, i in enumerate(views):
            for j in views[pos + 1:]:
                if i not in self.fn.mut_params and j not in self.fn.mut_params:
                    continue
                left, llen = scope[params[i]]
                right, rlen = scope[params[j]]
                safe = object()
                self.load(T0, llen)
                self.code.edge(safe, 0, T0, ZERO)
                if i in optional_views:
                    self.code.edge(safe, 4, T0, ZERO)
                self.load(T1, rlen)
                self.code.edge(safe, 0, T1, ZERO)
                if j in optional_views:
                    self.code.edge(safe, 4, T1, ZERO)
                self.load(T2, left)
                self.load(A0, right)
                self.code.reg(0, T0, T2, T0)
                self.code.reg(0, T1, A0, T1)
                self.code.edge(safe, 7, A0, T0)
                self.guard(6, T2, T1)
                self.code.mark(safe)
        self.block(body, scope, tail=True)
        saved = tuple((reg, self.peak + i * 8)
                      for i, reg in enumerate(self.bank[:self.peak_registers])) if self.saves_bank else ()
        frame = (self.peak + 8 * len(saved) + 15) & -16
        if frame >= 2048:
            raise H0Error(f"RV64 stack frame for {name!r} exceeds 2032 bytes")
        self.frame_bytes = frame + self.code.sp_alloc
        output.mark(self.labels[name])
        output.addi(SP, SP, -frame)
        if self.return_address is not None:
            output.save(RA, self.return_address)
        for reg, at in saved:
            output.save(reg, at)
        index = 0
        for ptr, size in scope.values():
            for at in (ptr, size) if size is not None else (ptr,):
                if index >= 8:
                    output.load(T0, frame + (index - 8) * 8)
                reg = ARGS[index] if index < 8 else T0
                if at < 0:
                    output.move(~at, reg)
                else:
                    output.save(reg, at)
                index += 1
        output.extend(self.code)
        output.mark(self.exit)
        for reg, at in reversed(saved):
            output.load(reg, at)
        if self.return_address is not None:
            output.load(RA, self.return_address)
        output.addi(SP, SP, frame)
        output.half(0x8082)  # c.jr ra
        if self.needs_trap:
            output.mark(self.trap)
            output.half(0x9002)  # c.ebreak

    def compile_leaf(self, output, name, params, body):
        if self.fn.byte_params or self.fn.owns_signature or self.fn.tagged_signature or len(params) > len(ARGS):
            return False
        value = scalar_return_value(params, body)
        if value is None:
            return False
        if value.kind == "call" and value.args[0] in {"sdiv", "srem"}:
            op, (dividend, divisor) = value.args
            if divisor.kind == "num" and divisor.args[0] in {1, MAX}:
                if op == "sdiv":
                    value = dividend if divisor.args[0] == 1 else Node("un", ("-", dividend), value.pos)
                elif dividend.kind in {"num", "var"}:
                    value = Node("num", (0,), value.pos)
        for node in nodes(value):
            if node.kind == "load" and node.args[0].kind == "bytes":
                continue
            if node.kind == "bin" and node.args[0] not in {"&&", "||"}:
                continue
            if node.kind == "call" and node.args[0] in {"select", "clz64", "ctz64", "rol", "pop"}:
                continue
            if node.kind not in {"num", "var", "un", "bytes"}:
                return False
        if not ScalarLeaf(self, params, value).tail(value):
            self.code = Code()
            self.needs_trap = False
            return False
        output.mark(self.labels[name])
        output.extend(self.code)
        if self.needs_trap:
            output.mark(self.trap)
            output.half(0x9002)  # c.ebreak
        return True


def guard_borrowed_views(code, trap, views=((A0, A1), ARGS[2:4]), *, nonempty=False, ends=None):
    for (ptr, size), end in zip(views, (T0,) * len(views) if ends is None else ends):
        empty = object()
        code.edge(trap, 4, size, ZERO)
        if not nonempty:
            code.edge(empty, 0, size, ZERO)
        code.edge(trap, 0, ptr, ZERO)
        code.reg(0, end, ptr, size)
        code.edge(trap, 6, end, ptr)
        code.mark(empty)


def crc32_entry(code, polynomial, seeded):
    head, done, trap = object(), object(), object()
    state, table, index, low = ARGS[2:6]
    guard_borrowed_views(code, trap, ((A0, A1),), ends=(T0,))
    if seeded:
        code.imm(4, state, state, -1)
        code.imm(1, state, state, 32)
        code.imm(5, state, state, 32)
    else:
        code.literal(state, 0xffffffff)
    code.edge(done, 0, A1, ZERO)
    data = pack("<16I", *reflected_crc_table(polynomial, 4)).hex()
    code.byte_address(table, data, halfword_aligned=True)
    code.mark(head)
    code.load(index, 0, base=A0, byte=True)
    code.reg(4, state, state, index)
    for _ in range(2):
        code.imm(7, index, state, 15)
        code.imm(1, index, index, 2)
        code.reg(0, index, index, table)
        # RV64IMC text sections are only guaranteed halfword alignment.
        code.load_halfword(low, index)
        code.load_halfword(index, index, 2)
        code.imm(1, index, index, 16)
        code.reg(6, index, index, low)
        code.imm(5, state, state, 4)
        code.reg(4, state, state, index)
    code.addi(A0, A0, 1)
    code.edge(head, 1, A0, T0)
    code.mark(done)
    code.imm(4, A0, state, -1)
    code.imm(1, A0, A0, 32)
    code.imm(5, A0, A0, 32)
    code.half(0x8082)
    code.mark(trap)
    code.half(0x9002)


def load_little_endian_word(code, address, result):
    unaligned, ready = object(), object()
    code.imm(7, T1, address, 7)
    code.edge(unaligned, 1, T1, ZERO)
    code.load(result, 0, base=address)
    code.edge(ready, ZERO)
    code.mark(unaligned)
    load_unaligned_little_endian_word(code, address, result)
    code.mark(ready)


def load_unaligned_little_endian_word(code, address, result):
    odd, ready = object(), object()
    # An odd address leaves one edge byte on each side of three aligned halfwords.
    code.imm(7, T2, address, 1)
    code.reg(0, address, address, T2)
    code.load_halfword(result, address)
    for offset in (2, 4):
        code.load_halfword(T1, address, offset)
        code.imm(1, T1, T1, offset * 8)
        code.reg(6, result, result, T1)
    code.edge(odd, 1, T2, ZERO)
    code.load_halfword(T1, address, 6)
    code.imm(1, T1, T1, 48)
    code.edge(ready, ZERO)
    code.mark(odd)
    code.imm(1, result, result, 8)
    code.load(T1, -1, base=address, byte=True)
    code.reg(6, result, result, T1)
    code.load(T1, 6, base=address, byte=True)
    code.imm(1, T1, T1, 56)
    code.mark(ready)
    code.reg(6, result, result, T1)


def store_unaligned_little_endian_word(code, address, value, done):
    halfwords, tail_byte = object(), object()
    code.imm(7, T0, T0, 1)
    code.edge(halfwords, 0, T0, ZERO)
    code.store(value, address, byte=True)
    code.imm(5, value, value, 8)
    code.addi(address, address, 1)
    code.mark(halfwords)
    for offset in (0, 2, 4):
        code.store_halfword(value, address, offset)
        code.imm(5, value, value, 16)
    code.edge(tail_byte, 1, T0, ZERO)
    code.store_halfword(value, address, 6)
    code.edge(done, ZERO)
    code.mark(tail_byte)
    code.store(value, address, 6, byte=True)


def checked_word_access_entry(code, word_returns, fallback=None, *, index_shift=3):
    store = fallback is None
    tagged = not store and fallback.kind == "variant"
    missing, trap = object(), object()
    address, value = ARGS[2:4]
    code.edge(missing, 0, A1, ZERO)
    guard_borrowed_views(code, trap, ((A0, A1),), nonempty=True)
    if index_shift:
        code.imm(5, T0, A1, 3)
        code.edge(missing, 7, address, T0)
        code.imm(1, address, address, 3)
    else:
        code.literal(T0, 8)
        code.edge(missing, 6, A1, T0)
        code.addi(T0, A1, -8)
        code.edge(missing, 6, T0, address)
    code.reg(0, address, address, A0)
    shape = store, tagged
    unaligned = word_returns.get(shape)
    # Keep reuse within a single B-type branch even before code layout relaxes.
    shared = unaligned is not None and len(code.data) - code.labels[unaligned] <= 4092
    if not shared:
        unaligned = word_returns[shape] = object()
    scratch = T0 if store else T1
    code.imm(7, scratch, address, 7)
    code.edge(unaligned, 1, scratch, ZERO)
    result = A1 if tagged else A0
    if store:
        code.store(value, address)
    else:
        code.load(result, 0, base=address)
    if not shared:
        done = object()
        code.edge(done, ZERO)
        code.mark(unaligned)
        if store:
            store_unaligned_little_endian_word(code, address, value, done)
        else:
            load_unaligned_little_endian_word(code, address, result)
        code.mark(done)
    if store or tagged:
        code.literal(A0, 1)
    code.half(0x8082)  # c.jr ra
    code.mark(missing)
    if not store and fallback.kind == "var":
        code.move(A0, value)
    elif not store and fallback.kind == "num":
        code.literal(A0, fallback.args[0])
    else:
        code.move(A0, ZERO)
    if tagged:
        code.move(A1, ZERO)
    code.half(0x8082)
    code.mark(trap)
    code.half(0x9002)  # c.ebreak


def word_lower_bound_entry(code):
    head, narrow_high, step, done, trap = (object() for _ in range(5))
    unaligned, boundary, compare = object(), object(), object()
    key, low, mid, address, value, last = ARGS[2:]
    right_shift, left_shift = 28, 29  # t3, t4
    guard_borrowed_views(code, trap, ((A0, A1),))
    code.imm(5, A1, A1, 3)
    code.move(low, ZERO)
    code.edge(done, 0, A1, ZERO)
    code.imm(7, right_shift, A0, 7)
    code.edge(head, 0, right_shift, ZERO)
    code.addi(last, A1, -1)
    code.imm(1, right_shift, right_shift, 3)
    # RV64 masks variable shifts to six bits, so -s represents 64 - s here.
    code.reg(0, left_shift, ZERO, right_shift, 32)
    code.mark(head)
    code.reg(0, mid, low, A1)
    code.imm(5, mid, mid, 1)
    code.imm(1, address, mid, 3)
    code.reg(0, address, address, A0)
    code.edge(unaligned, 1, right_shift, ZERO)
    code.load(value, 0, base=address)
    code.mark(compare)
    code.edge(narrow_high, 7, value, key)
    code.addi(low, mid, 1)
    code.edge(step, ZERO)
    code.mark(narrow_high)
    code.move(A1, mid)
    code.mark(step)
    code.edge(head, 6, low, A1)
    code.mark(done)
    code.move(A0, low)
    code.half(0x8082)  # c.jr ra
    code.mark(trap)
    code.half(0x9002)  # c.ebreak
    code.mark(unaligned)
    # Only interior probes can round down and read both adjacent aligned words.
    code.edge(boundary, 0, mid, ZERO)
    code.edge(boundary, 0, mid, last)
    code.imm(7, address, address, -8)
    code.load(value, 0, base=address)
    code.load(T0, 8, base=address)
    code.reg(5, value, value, right_shift)
    code.reg(1, T0, T0, left_shift)
    code.reg(6, value, value, T0)
    code.edge(compare, ZERO)
    code.mark(boundary)
    load_unaligned_little_endian_word(code, address, value)
    code.edge(compare, ZERO)


def borrowed_prefix_sum_entry(code, cap):
    empty, trap = object(), object()
    code.edge(empty, 0, A1, ZERO)
    guard_borrowed_views(code, trap, ((A0, A1),), nonempty=True)
    if cap == 1:
        code.load(A0, 0, base=A0, byte=True)
    else:
        ready, each = object(), object()
        total = ARGS[2]
        code.literal(T0, cap)
        code.edge(ready, 7, T0, A1)
        code.move(A1, T0)
        code.mark(ready)
        code.reg(0, A1, A1, A0)
        code.move(total, ZERO)
        code.mark(each)
        code.addi(A1, A1, -1)
        code.load(T0, 0, base=A1, byte=True)
        code.reg(0, total, total, T0)
        code.edge(each, 1, A1, A0)
        code.move(A0, total)
    code.half(0x8082)  # c.jr ra
    code.mark(empty)
    code.move(A0, ZERO)
    code.half(0x8082)
    code.mark(trap)
    code.half(0x9002)  # c.ebreak


def utf8_tail_entry(code, table):
    loop, advance, consume, success, invalid, trap = (object() for _ in range(6))
    multibyte, ascii_next, words = (object() for _ in range(3))
    cursor, count, classes, descriptor, width, temp = ARGS[2:]

    def take_byte():
        code.load(cursor, 0, base=A0, byte=True)
        code.addi(A0, A0, 1)
        code.addi(A1, A1, -1)
        code.addi(count, count, 1)
        code.addi(temp, cursor, -128)

    guard_borrowed_views(code, trap, ((A0, A1),))
    code.edge(success, 7, cursor, A1)
    code.reg(0, A0, A0, cursor)
    code.reg(0, A1, A1, cursor, 32)
    code.byte_address(classes, table)
    code.literal(T0, 0x8080808080808080)
    code.mark(loop)
    take_byte()
    code.edge(ascii_next, 4, temp, ZERO)
    code.mark(multibyte)
    code.addi(temp, cursor, -194)
    code.edge(invalid, 4, temp, ZERO)
    code.imm(7, cursor, cursor, 63)
    code.reg(0, cursor, classes, cursor)
    code.load(descriptor, 0, base=cursor, byte=True)
    code.imm(7, width, descriptor, 3)
    code.edge(invalid, 0, width, ZERO)
    code.edge(invalid, 6, A1, width)
    code.load(temp, 0, base=A0, byte=True)
    code.imm(5, temp, temp, 4)
    code.addi(temp, temp, -8)
    code.imm(3, cursor, temp, 4)
    code.edge(invalid, 0, cursor, ZERO)
    code.reg(5, temp, descriptor, temp)
    code.imm(7, temp, temp, 16)
    code.edge(invalid, 0, temp, ZERO)

    for offset in (1, 2):
        code.addi(temp, width, -offset)
        code.edge(consume, 0, temp, ZERO)
        code.load(temp, offset, base=A0, byte=True)
        code.imm(5, temp, temp, 6)
        code.addi(temp, temp, -2)
        code.edge(invalid, 1, temp, ZERO)
    code.mark(consume)
    code.reg(0, A0, A0, width)
    code.reg(0, A1, A1, width, 32)
    code.mark(advance)
    code.edge(loop, 1, A1, ZERO)
    code.mark(success)
    code.move(A1, count)
    code.addi(A0, ZERO, 1)
    code.half(0x8082)
    code.mark(ascii_next)
    code.edge(success, 0, A1, ZERO)
    take_byte()
    code.edge(multibyte, 5, temp, ZERO)
    code.addi(temp, A1, -8)
    code.edge(advance, 4, temp, ZERO)
    code.imm(7, temp, A0, 7)
    code.edge(ascii_next, 1, temp, ZERO)
    code.mark(words)
    code.load(temp, 0, base=A0)
    code.reg(7, temp, temp, T0)
    code.edge(advance, 1, temp, ZERO)
    code.addi(A0, A0, 8)
    code.addi(A1, A1, -8)
    code.addi(count, count, 8)
    code.addi(temp, A1, -8)
    code.edge(words, 5, temp, ZERO)
    code.edge(advance, ZERO)
    code.mark(invalid)
    code.move(A0, ZERO)
    code.move(A1, ZERO)
    code.half(0x8082)
    code.mark(trap)
    code.half(0x9002)


def borrowed_ascii_run_entry(code, *, reject_nul=False):
    word, tail, byte, done, trap = (object() for _ in range(5))
    scratch, mask, start = ARGS[2:5]
    ones, adjusted = ARGS[5:7]

    def check_byte():
        code.load(scratch, 0, base=A0, byte=True)
        if reject_nul:
            code.addi(scratch, scratch, -1)
            code.imm(3, scratch, scratch, 127)  # sltiu
            code.edge(done, 0, scratch, ZERO)
        else:
            code.imm(5, scratch, scratch, 7)
            code.edge(done, 1, scratch, ZERO)

    guard_borrowed_views(code, trap, ((A0, A1),))
    code.move(start, A0)
    code.addi(scratch, A1, -8)
    code.edge(tail, 4, scratch, ZERO)
    code.imm(7, scratch, A0, 7)
    if reject_nul:
        peel, aligned = object(), object()
        code.edge(aligned, 0, scratch, ZERO)
        code.mark(peel)
        check_byte()
        code.addi(A0, A0, 1)
        code.addi(A1, A1, -1)
        code.addi(scratch, A1, -8)
        code.edge(tail, 4, scratch, ZERO)
        code.imm(7, scratch, A0, 7)
        code.edge(peel, 1, scratch, ZERO)
        code.mark(aligned)
        code.literal(ones, 0x0101010101010101)
    else:
        code.edge(tail, 1, scratch, ZERO)
    code.literal(mask, 0x8080808080808080)
    code.mark(word)
    code.load(scratch, 0, base=A0)
    if reject_nul:
        code.reg(0, adjusted, scratch, ones, 32)
        code.reg(6, scratch, scratch, adjusted)
    code.reg(7, scratch, scratch, mask)
    code.edge(tail, 1, scratch, ZERO)
    code.addi(A0, A0, 8)
    code.addi(A1, A1, -8)
    code.addi(scratch, A1, -8)
    code.edge(word, 5, scratch, ZERO)
    code.mark(tail)
    code.edge(done, 0, A1, ZERO)
    code.mark(byte)
    check_byte()
    code.addi(A0, A0, 1)
    code.addi(A1, A1, -1)
    code.edge(byte, 1, A1, ZERO)
    code.mark(done)
    code.reg(0, A0, A0, start, 32)
    code.half(0x8082)
    code.mark(trap)
    code.half(0x9002)


def borrowed_ascii_prefix_entry(code, swap):
    scalar, each, advance, matched, peel_ready, wide, words, shifted, merged, tail, equal, different, trap = (
        object() for _ in range(13)
    )
    left, left_size, right, right_size, first, second, end, case_bit = ARGS
    size, length = (right_size, left_size) if swap else (left_size, right_size)
    mask_case, mask_low, lower_bias, upper_bias = range(28, 32)
    guard_borrowed_views(code, trap)
    code.edge(different, 6, size, length)
    code.edge(equal, 0, length, ZERO)
    code.reg(0, end, left, length)
    code.move(size, end)
    code.addi(T0, length, -16)
    code.edge(scalar, 4, T0, ZERO)
    code.reg(4, T0, left, right)
    code.imm(7, T0, T0, 7)
    code.edge(matched, 0, T0, ZERO)
    code.addi(T0, length, -32)
    code.edge(scalar, 4, T0, ZERO)
    # The first aligned left word is safe once the right cursor has crossed
    # its first alignment boundary. Otherwise compare one more word as bytes.
    code.addi(size, left, 7)
    code.imm(7, size, size, -8)
    code.reg(0, T0, size, left, 32)
    code.reg(0, T1, ZERO, right, 32)
    code.imm(7, T1, T1, 7)
    code.edge(peel_ready, 7, T0, T1)
    code.addi(size, size, 8)
    code.mark(peel_ready)
    code.edge(scalar, ZERO)
    code.mark(matched)
    code.addi(size, left, 7)
    code.imm(7, size, size, -8)
    code.edge(scalar, 1, size, left)

    code.mark(wide)
    code.literal(T0, 0x01010101)
    code.imm(1, mask_case, T0, 32)
    code.reg(6, T0, T0, mask_case)  # One in every byte.
    code.imm(1, mask_case, T0, 5)
    code.imm(1, mask_low, T0, 7)
    code.imm(4, mask_low, mask_low, -1)
    code.reg(0, lower_bias, mask_case, T0, 32)  # Add 31 to detect values at least 97.
    code.imm(1, upper_bias, T0, 2)
    code.reg(0, upper_bias, upper_bias, T0)  # Add 5 to detect values at least 123.

    def compare_word():
        next_word = object()
        code.load(first, 0, base=left)
        code.reg(4, first, first, second)
        code.edge(next_word, 0, first, ZERO)
        code.reg(6, T0, first, mask_case)
        code.edge(different, 1, T0, mask_case)
        # Only case bits differ. The additions cannot carry out of a byte because
        # the high bits were cleared. Keep the original high bits to reject non-ASCII.
        code.reg(7, T0, second, mask_low)
        code.reg(6, T0, T0, mask_case)
        code.reg(0, T1, T0, lower_bias)
        code.reg(0, T2, T0, upper_bias)
        code.imm(4, T1, T1, -1)
        code.reg(6, T1, T1, T2)
        code.reg(6, T1, T1, second)
        code.imm(1, first, first, 2)
        code.reg(7, first, first, T1)
        code.edge(different, 1, first, ZERO)
        code.mark(next_word)
        code.addi(left, left, 8)
        code.addi(right, right, 8)

    code.imm(7, size, right, 7)
    code.edge(shifted, 1, size, ZERO)
    code.addi(length, end, -8)
    code.mark(words)
    code.load(second, 0, base=right)
    compare_word()
    code.edge(words, 7, length, left)
    code.mark(tail)
    code.edge(equal, 0, left, end)
    code.move(size, end)

    code.mark(scalar)
    code.addi(case_bit, ZERO, 32)
    code.mark(each)
    code.load(first, 0, base=left, byte=True)
    code.load(second, 0, base=right, byte=True)
    code.reg(4, first, first, second)
    code.edge(advance, 0, first, ZERO)
    code.edge(different, 1, first, case_bit)
    code.imm(6, second, second, 32)
    code.addi(second, second, -97)
    code.imm(3, second, second, 26)
    code.edge(different, 0, second, ZERO)
    code.mark(advance)
    code.addi(left, left, 1)
    code.addi(right, right, 1)
    code.edge(each, 1, left, size)
    code.edge(wide, 1, left, end)
    code.mark(equal)
    code.literal(A0, 1)
    code.half(0x8082)  # c.jr ra
    code.mark(different)
    code.literal(A0, 0)
    code.half(0x8082)
    code.mark(trap)
    code.half(0x9002)

    code.mark(shifted)
    code.reg(0, right, right, size, 32)
    code.imm(1, size, size, 3)
    code.addi(length, end, -16)
    code.load(case_bit, 0, base=right)
    code.mark(merged)
    code.load(second, 8, base=right)
    code.reg(5, T1, case_bit, size)
    code.reg(0, T0, ZERO, size, 32)  # RV64 masks the complementary shift to six bits.
    code.reg(1, T0, second, T0)
    code.move(case_bit, second)
    code.reg(6, second, T1, T0)
    compare_word()
    code.edge(merged, 7, length, left)
    code.imm(5, size, size, 3)
    code.reg(0, right, right, size)
    code.edge(tail, ZERO)


def borrowed_prefix_compare_entry(code, swap, exact, suffix, *, affix=False):
    peel, peel_check, wide, words, shifted, merged, tail, octets, equal, different, trap = (
        object() for _ in range(11)
    )
    left, left_size, right, right_size, first, second, end, last = ARGS
    size, length = (right_size, left_size) if swap else (left_size, right_size)
    guard_borrowed_views(code, trap)
    code.edge(different, 1 if exact else 6, size, length)
    if affix:
        if suffix:
            code.move(T1, left)
        else:
            code.reg(0, T1, left, length)
        code.reg(0, T2, size, length, 32)
    code.edge(equal, 0, length, ZERO)
    if suffix:
        view = right if swap else left
        code.reg(0, size, size, length, 32)
        code.reg(0, view, view, size)
    code.reg(0, end, left, length)

    def step(width):
        code.load(first, 0, base=left, byte=width == 1)
        code.load(second, 0, base=right, byte=width == 1)
        code.edge(different, 1, first, second)
        code.addi(left, left, width)
        code.addi(right, right, width)

    code.addi(first, length, -8)
    code.edge(tail, 4, first, ZERO)
    code.addi(last, left, 7)
    code.imm(7, last, last, -8)
    code.reg(0, size, right, left, 32)
    code.imm(7, size, size, 7)
    code.edge(peel_check, 0, size, ZERO)
    code.addi(first, length, -24)
    code.edge(tail, 4, first, ZERO)
    # Leave a full word of already compared input behind both cursors.
    code.addi(last, last, 8)
    code.mark(peel_check)
    code.edge(wide, 0, left, last)
    code.mark(peel)
    step(1)
    code.edge(peel, 1, left, last)
    code.mark(wide)
    # Check the remaining length before forming the final valid word address.
    code.reg(0, first, end, left, 32)
    code.edge(shifted, 1, size, ZERO)
    code.addi(first, first, -8)
    code.edge(tail, 4, first, ZERO)
    code.addi(last, end, -8)
    code.mark(words)
    step(8)
    code.edge(words, 7, last, left)
    code.edge(tail, ZERO)
    code.mark(shifted)
    code.addi(first, first, -16)
    code.edge(tail, 4, first, ZERO)
    code.reg(0, right, right, size, 32)
    code.imm(1, size, size, 3)
    code.reg(0, length, ZERO, size, 32)
    code.addi(last, end, -16)
    code.load(T0, 0, base=right)
    code.mark(merged)
    # Round the right cursor down and assemble each misaligned word from two loads.
    # The previous word remains in T0 for the next iteration.
    code.load(second, 8, base=right)
    code.reg(5, T0, T0, size)
    code.reg(1, first, second, length)
    code.reg(6, first, first, T0)
    code.move(T0, second)
    code.load(second, 0, base=left)
    code.edge(different, 1, first, second)
    code.addi(left, left, 8)
    code.addi(right, right, 8)
    code.edge(merged, 7, last, left)
    code.imm(5, size, size, 3)
    code.reg(0, right, right, size)
    code.mark(tail)
    code.edge(equal, 0, left, end)
    code.mark(octets)
    step(1)
    code.edge(octets, 1, left, end)
    code.mark(equal)
    if affix:
        code.move(A0, T1)
        code.move(A1, T2)
    else:
        code.literal(A0, 1)
    code.half(0x8082)  # c.jr ra
    code.mark(different)
    code.literal(A0, 0)
    if affix:
        code.literal(A1, MAX)
    code.half(0x8082)
    code.mark(trap)
    code.half(0x9002)


def anchored_byte_search_entry(code, minimum, anchor, checks):
    cursor, end, wide_end, needle, highs, ones = ARGS[2:]
    ready, limit, word, next_word, candidate, scalar, advance, missing, trap = (object() for _ in range(9))
    preceding = next((value for distance, value in checks if distance == 1 and value != anchor), None)
    repeated = preceding is not None and (2, anchor) in checks and (3, preceding) in checks
    exact_pairs = alternating_byte_pair(anchor, checks) is not None
    found = object()
    previous_mask = 28  # t3

    def zero_bytes():
        # Borrows can mark an extra lane, but the mask is nonzero iff some lane is zero.
        code.reg(0, T0, A1, ones, 32)
        code.imm(4, T1, A1, -1)
        code.reg(7, T0, T0, T1)
        code.reg(7, T0, T0, highs)

    guard_borrowed_views(code, trap, ((A0, A1),), ends=(end,))
    code.literal(T0, minimum)
    code.edge(ready, 7, cursor, T0)
    code.move(cursor, T0)
    code.mark(ready)
    code.edge(missing, 7, cursor, A1)
    code.reg(0, cursor, cursor, A0)
    code.literal(T2, anchor)
    code.literal(wide_end, 0)
    code.literal(T0, 8)
    code.edge(limit, 6, A1, T0)
    code.addi(wide_end, end, -8)
    code.mark(limit)
    code.edge(scalar, 6, wide_end, cursor)
    code.literal(ones, 0x01010101)
    code.imm(1, highs, ones, 32)
    code.reg(6, ones, ones, highs)
    code.imm(1, highs, ones, 7)
    if anchor:
        code.reg(0, needle, ones, T2, 1)
    if preceding is not None:
        code.literal(T0, preceding ^ anchor)
        code.reg(0, previous_mask, ones, T0, 1)

    code.imm(7, A1, cursor, 7)
    code.edge(scalar, 1, A1, ZERO)
    code.mark(word)
    code.load(A1, 0, base=cursor)
    if anchor:
        code.reg(4, A1, A1, needle)
    zero_bytes()
    code.edge(candidate if preceding is not None else scalar, 1, T0, ZERO)
    code.mark(next_word)
    code.addi(cursor, cursor, 8)
    code.edge(word, 7, wide_end, cursor)
    code.edge(missing, 0, cursor, end)

    code.mark(scalar)
    code.load(T0, 0, base=cursor, byte=True)
    code.edge(advance, 1, T0, T2)
    for distance, value in checks:
        code.load(T0, -distance, base=cursor, byte=True)
        if value == anchor:
            code.edge(advance, 1, T0, T2)
        else:
            code.imm(4, T0, T0, value)
            code.edge(advance, 1, T0, ZERO)
    code.mark(found)
    code.reg(0, A1, cursor, A0, 32)
    code.addi(A1, A1, 1)
    code.literal(A0, 1)
    code.half(0x8082)  # c.jr ra

    code.mark(advance)
    code.addi(cursor, cursor, 1)
    code.edge(missing, 0, cursor, end)
    code.imm(7, A1, cursor, 7)
    code.edge(scalar, 1, A1, ZERO)
    code.edge(word, 7, wide_end, cursor)
    code.edge(scalar, ZERO)
    code.mark(missing)
    code.move(A0, ZERO)
    code.move(A1, ZERO)
    code.half(0x8082)  # c.jr ra
    code.mark(trap)
    code.half(0x9002)  # c.ebreak

    if preceding is not None:
        code.mark(candidate)
        # Keep the exact XOR values so lane-wise OR rejects mismatched pairs.
        # The minimum start guarantees one valid predecessor at the word boundary.
        code.load(T0, -1, base=cursor, byte=True)
        if anchor:
            code.imm(4, T0, T0, anchor)
        code.imm(1, T1, A1, 8)
        code.reg(6, T1, T1, T0)
        code.reg(4, T1, T1, previous_mask)
        code.reg(6, A1, A1, T1)
        if repeated:
            # The shift leaves the first two lanes as provisional pair matches.
            code.imm(1, T1, A1, 16)
            code.reg(6, A1, A1, T1)
        zero_bytes()
        code.edge(next_word, 0, T0, ZERO)
        if exact_pairs:
            # The first two lanes may need their preceding pair checked. If
            # neither can match, the lowest set bit identifies an exact hit.
            inside = object()
            code.imm(1, T1, T0, 48)
            code.edge(inside, 0, T1, ZERO)
            # The cursor is word-aligned and the clamped start guarantees
            # that all three preceding bytes are readable.
            code.load_halfword(T1, cursor, -2)
            code.load(T0, -3, base=cursor, byte=True)
            code.imm(1, T1, T1, 8)
            code.reg(6, T1, T1, T0)
            if anchor:
                code.reg(4, T1, T1, needle)
            code.imm(5, T0, T1, 8)
            code.reg(4, T1, T1, previous_mask)
            code.reg(6, T0, T0, T1)
            # Insert the two prior pair mismatches only into the boundary lanes.
            code.imm(1, T0, T0, 48)
            code.imm(5, T0, T0, 48)
            code.reg(6, A1, A1, T0)
            zero_bytes()
            code.edge(next_word, 0, T0, ZERO)
            code.mark(inside)
            for stride in (4, 2):
                lower = object()
                code.imm(1, A1, T0, 64 - 8 * stride)
                code.edge(lower, 1, A1, ZERO)
                code.addi(cursor, cursor, stride)
                code.imm(5, T0, T0, 8 * stride)
                code.mark(lower)
            code.imm(7, A1, T0, 128)
            code.edge(found, 1, A1, ZERO)
            code.addi(cursor, cursor, 1)
            code.edge(found, ZERO)
        else:
            code.edge(scalar, ZERO)


def decimal_formatter_entry(code):
    count_pairs, count_head, length_ready, digit, missing, trap = (object() for _ in range(6))
    value, length, cursor, radix, quotient, decimal = ARGS[2:]
    guard_borrowed_views(code, trap, ((A0, A1),))
    code.literal(decimal, 10)
    code.literal(radix, 100)
    code.literal(length, 1)
    code.move(cursor, value)
    code.edge(count_head, 6, cursor, radix)
    code.mark(count_pairs)
    code.reg(5, cursor, cursor, radix, 1)  # divu
    code.addi(length, length, 2)
    code.edge(count_pairs, 7, cursor, radix)
    code.mark(count_head)
    code.edge(length_ready, 6, cursor, decimal)
    code.addi(length, length, 1)
    code.mark(length_ready)
    code.edge(missing, 6, A1, length)
    code.reg(0, cursor, A0, length)
    code.mark(digit)
    code.reg(5, quotient, value, decimal, 1)  # divu
    code.reg(7, T0, value, decimal, 1)        # remu
    code.addi(T0, T0, 48)
    code.addi(cursor, cursor, -1)
    code.store(T0, cursor, byte=True)
    code.move(value, quotient)
    code.edge(digit, 1, A0, cursor)
    code.move(A0, length)
    code.half(0x8082)
    code.mark(missing)
    code.move(A0, ZERO)
    code.half(0x8082)
    code.mark(trap)
    code.half(0x9002)


def decimal_parser_entry(code):
    end, unchecked_end, radix, prefix_end = ARGS[2:6]
    prefix, digits, digit, success, missing, trap = (object() for _ in range(6))
    wide_prefix, words, block = (object() for _ in range(3))
    scalar, peel, aligned, groups, overflow = (object() for _ in range(5))
    guard_borrowed_views(code, trap, ((A0, A1),), ends=(end,))
    code.edge(missing, 0, A1, ZERO)
    code.literal(radix, 10)
    code.move(unchecked_end, end)
    code.literal(T0, 12)
    code.edge(scalar, 6, A1, T0)
    code.literal(T0, 20)
    code.edge(digits, 6, A1, T0)
    code.addi(unchecked_end, end, -1)
    code.addi(prefix_end, end, -20)
    code.edge(digits, 0, A0, prefix_end)

    # With more than twenty bytes, only ASCII zero can precede the last twenty.
    code.literal(T1, 48)
    code.literal(T2, 36)
    code.edge(wide_prefix, 7, A1, T2)

    def read_zero():
        code.load(T0, 0, base=A0, byte=True)
        code.edge(missing, 1, T0, T1)
        code.addi(A0, A0, 1)

    code.mark(prefix)
    read_zero()
    code.edge(prefix, 1, A0, prefix_end)
    def read_digit():
        code.load(T0, 0, base=A0, byte=True)
        code.addi(T0, T0, -48)
        code.edge(missing, 7, T0, radix)

    def accumulate_digit():
        read_digit()
        code.reg(0, A1, A1, radix, 1)  # mul
        code.reg(0, A1, A1, T0)
        code.addi(A0, A0, 1)

    code.mark(scalar)
    code.move(A1, ZERO)
    # Nineteen validated digits always fit in an unsigned 64-bit word.
    code.mark(digit)
    accumulate_digit()
    code.edge(digit, 1, A0, unchecked_end)
    code.mark(overflow)
    code.edge(success, 0, A0, end)

    read_digit()
    code.reg(3, T1, A1, radix, 1)  # mulhu
    code.reg(0, T2, A1, radix, 1)
    code.edge(missing, 1, T1, ZERO)
    code.reg(0, A1, T2, T0)
    code.edge(missing, 6, A1, T2)
    code.mark(success)
    code.literal(A0, 1)
    code.half(0x8082)  # c.jr ra
    code.mark(missing)
    code.move(A0, ZERO)
    code.move(A1, ZERO)
    code.half(0x8082)
    code.mark(trap)
    code.half(0x9002)

    # Sixteen excess bytes leave at least one whole word after aligning the
    # cursor. Flooring the prefix endpoint keeps the word loads in the prefix.
    code.mark(wide_prefix)
    code.imm(7, A1, A0, 7)
    code.edge(words, 0, A1, ZERO)
    read_zero()
    code.edge(wide_prefix, ZERO)
    code.mark(words)
    code.imm(7, A1, prefix_end, -8)
    code.literal(T2, 0x30303030)
    code.imm(1, T0, T2, 32)
    code.reg(6, T2, T2, T0)
    code.mark(block)
    code.load(T0, 0, base=A0)
    code.edge(missing, 1, T0, T2)
    code.addi(A0, A0, 8)
    code.edge(block, 6, A0, A1)
    code.edge(digits, 0, A0, prefix_end)
    code.edge(prefix, ZERO)

    code.mark(digits)
    code.move(A1, ZERO)
    code.mark(peel)
    code.imm(7, T0, A0, 3)
    code.edge(aligned, 0, T0, ZERO)
    accumulate_digit()
    code.edge(peel, ZERO)

    code.mark(aligned)
    # Entry to this path has at least twelve unchecked digits. Aligning
    # takes at most three, so there is room for at least one full word.
    from_ascii, to_high = ARGS[6:]
    by_ten, pair_mask, by_hundred, by_ten_thousand = 28, 29, 30, 31  # t3–t6
    code.addi(prefix_end, unchecked_end, -4)
    code.literal(from_ascii, -0x30303030)
    code.literal(to_high, 0x46464646)
    code.literal(T2, -0x7f7f7f80)  # Sign-extended mask 0x80808080.
    code.literal(by_ten, 1 + 10 * 256)
    code.literal(pair_mask, 0x00ff00ff)
    code.literal(by_hundred, 1 + 100 * 65536)
    code.literal(by_ten_thousand, 10000)

    code.mark(groups)
    code.word(0x2003 | T0 << 7 | A0 << 15)  # lw t0, 0(a0)
    code.reg(0, T1, T0, from_ascii)
    code.reg(0, T0, T0, to_high)
    # At the first invalid lane, addition and subtraction have no incoming
    # carry or borrow. One of the two then sets that lane's high bit.
    code.reg(6, T0, T0, T1)
    code.reg(7, T0, T0, T2)
    code.edge(missing, 1, T0, ZERO)
    code.reg(0, T1, T1, by_ten, 1)
    code.imm(5, T1, T1, 8)
    code.reg(7, T1, T1, pair_mask)
    code.reg(0, T1, T1, by_hundred, 1)
    code.word(0x501b | T1 << 7 | T1 << 15 | 16 << 20)  # srliw t1, t1, 16
    code.reg(0, A1, A1, by_ten_thousand, 1)
    code.reg(0, A1, A1, T1)
    code.addi(A0, A0, 4)
    code.edge(groups, 7, prefix_end, A0)
    code.edge(digit, 1, A0, unchecked_end)
    code.edge(overflow, ZERO)


def borrowed_prefix_copy_entry(code, dest, kind, result, target):
    right, right_size = ARGS[2:4]
    dst, src, count = PREFIX_COPY_REGS
    trap, minimum, disjoint, empty = (object() for _ in range(4))
    guard_borrowed_views(code, trap, ends=(T0, T1))
    code.move(count, A1)
    code.edge(minimum, 7, right_size, A1)
    code.move(count, right_size)
    code.mark(minimum)
    code.edge(empty, 0, count, ZERO)
    code.edge(disjoint, 7, right, T0)
    code.edge(trap, 6, A0, T1)
    code.mark(disjoint)
    code.move(dst, right if dest else A0)
    code.move(src, A0 if dest else right)
    value = (A1, right_size)[result] if kind == "len" else count
    if kind == "literal":
        code.literal(right, result)
    else:
        code.move(right, value)
    code.edge(target, ZERO)  # The shared copy helper returns the value in a2.
    code.mark(empty)
    if kind == "literal":
        code.literal(A0, result)
    else:
        code.move(A0, value)
    code.half(0x8082)  # c.jr ra
    code.mark(trap)
    code.half(0x9002)  # c.ebreak


def paired_entry(code, target):
    right, rsize = ARGS[2:4]
    trap, minimum = object(), object()
    guard_borrowed_views(code, trap)
    code.move(T0, A0)
    code.move(T1, right)
    code.move(T2, A1)
    code.edge(minimum, 7, rsize, A1)
    code.move(T2, rsize)
    code.mark(minimum)
    code.edge(target, ZERO)  # Tail jump preserves the caller's return address.
    code.mark(trap)
    code.half(0x9002)  # c.ebreak


def borrowed_length_entry(code, op, swap, invert):
    trap, first = object(), object()
    guard_borrowed_views(code, trap)
    right_size = ARGS[3]
    pred, reverse = JCC[op]
    left, right = (right_size, A1) if swap != reverse else (A1, right_size)
    code.move(A0, A1)
    code.edge(first, pred ^ invert, left, right)
    code.move(A0, right_size)
    code.mark(first)
    code.half(0x8082)  # c.jr ra
    code.mark(trap)
    code.half(0x9002)  # c.ebreak


def borrowed_length_result_entry(code, result):
    trap = object()
    guard_borrowed_views(code, trap, ((A0, A1),))
    if result == "len":
        code.move(A0, A1)
    else:
        code.binary_immediate(result, A0, A1, 0)
    code.half(0x8082)  # c.jr ra
    code.mark(trap)
    code.half(0x9002)  # c.ebreak


def checked_byte_view_entry(code, kind):
    miss, trap = object(), object()
    guard_borrowed_views(code, trap, ((A0, A1),))
    start = ARGS[2]
    end = ARGS[3] if kind == "slice" else A1
    if kind == "slice":
        code.edge(miss, 6, A1, end)
    code.edge(miss, 6, end, start)
    code.reg(0, A0, A0, start)
    code.reg(0, A1, end, start, 32)
    code.half(0x8082)
    code.mark(miss)
    code.move(A0, ZERO)
    code.literal(A1, MAX)
    code.half(0x8082)
    code.mark(trap)
    code.half(0x9002)


def borrowed_index_entry(code, view, index):
    trap = object()
    pointer, length, offset = (A0, A1, ARGS[2]) if view == 0 else (A1, ARGS[2], A0)
    if index == 0:
        code.edge(trap, 0, length, ZERO)
    else:
        if index is not None:
            code.literal(offset, index)
        code.edge(trap, 7, offset, length)
    guard_borrowed_views(code, trap, ((pointer, length),), nonempty=True)
    if index is not None and index < 2048:
        code.load(A0, index, base=pointer, byte=True)
    else:
        code.reg(0, A0, pointer, offset)
        code.load(A0, 0, base=A0, byte=True)
    code.half(0x8082)  # c.jr ra
    code.mark(trap)
    code.half(0x9002)  # c.ebreak


def borrowed_store_entry(code, op, kind, result):
    trap = object()
    offset, value = ARGS[2:4]
    code.edge(trap, 7, offset, A1)  # bgeu index, length, trap
    guard_borrowed_views(code, trap, ((A0, A1),), nonempty=True)
    code.reg(0, T0, A0, offset)
    if op is not None:
        code.load(A1, 0, base=T0, byte=True)
        operation, extra = OPS[op]
        code.reg(operation, A1, A1, value, extra)
        value = A1
    code.store(value, T0, byte=True)
    if kind == "literal":
        code.literal(A0, result)
    elif kind == "byte":
        code.binary_immediate("&", A0, value, 255)
    else:
        code.move(A0, ARGS[result + 1])
    code.half(0x8082)  # c.jr ra
    code.mark(trap)
    code.half(0x9002)  # c.ebreak


def borrowed_update_entry(code, op, limit, key, result, target):
    trap = object()
    result_reg = ARGS[2]
    guard_borrowed_views(code, trap, ((A0, A1),))
    code.move(T0, A0)
    code.move(T2, A1)
    if limit is not None:
        if isinstance(limit, int):
            cap = T1
            code.literal(cap, limit)
        else:
            cap = ARGS[limit[1] + 1]
        enough = object()
        code.edge(enough, 7, cap, A1)
        code.move(T2, cap)
        code.mark(enough)
    if isinstance(key, tuple):
        mode, index = key
        source = ARGS[index + 1]
        if mode == "neg":
            code.reg(0, A0, ZERO, source, 32)
            source = A0
        code.imm(7, A0, source, 255)
    else:
        code.literal(A0, key)
    if result == "len":
        code.move(result_reg, A1)
    elif result == "count":
        code.move(result_reg, T2)
    elif isinstance(result, tuple):
        code.move(result_reg, ARGS[result[1] + 1])
    else:
        code.literal(result_reg, result)
    if target is not None:
        code.edge(target, ZERO)
    else:
        each, done = object(), object()

        def byte():
            code.load(A1, 0, base=T0, byte=True)
            code.reg(OPS[op][0], A1, A1, A0)
            code.store(A1, T0, byte=True)
            code.addi(T0, T0, 1)
            code.addi(T2, T2, -1)

        code.edge(done, 0, T2, ZERO)
        if limit >= 8:
            words = object()
            high_mask, key_high, high = ARGS[3:6]
            code.literal(T1, 8)
            code.edge(each, 6, T2, T1)
            if limit > 8:
                align, setup = object(), object()
                code.mark(align)
                code.imm(7, A1, T0, 7)
                code.edge(setup, 0, A1, ZERO)
                byte()
                code.edge(align, 7, T2, T1)
                code.edge(each, ZERO)
                code.mark(setup)
            else:
                code.imm(7, A1, T0, 7)
                code.edge(each, 1, A1, ZERO)
            if op == "+":
                Lower.prepare_byte_add(code, high_mask, key_high)
            else:
                code.literal(A1, 0x0101010101010101)
                code.reg(0, A0, A0, A1, 1)
            code.mark(words)
            if op == "+":
                Lower.add_byte_word(code, high_mask, key_high, high)
            else:
                code.load(A1, 0, base=T0)
                code.reg(OPS[op][0], A1, A1, A0)
                code.store(A1, T0)
            code.addi(T0, T0, 8)
            code.addi(T2, T2, -8)
            if limit == 16:
                code.edge(words, 7, T2, T1)
            if op == "+":
                code.reg(6, A0, A0, key_high)
            code.edge(done, 0, T2, ZERO)
        code.mark(each)
        byte()
        code.edge(each, 1, T2, ZERO)
        code.mark(done)
        code.move(A0, result_reg)
        code.half(0x8082)  # c.jr ra
    code.mark(trap)
    code.half(0x9002)  # c.ebreak


def bitwise_fold_entry(code, initial, op, bound_first):
    remaining, key = (ARGS[2], A1) if bound_first else (A1, ARGS[2])
    item = ARGS[3]
    head, done, by_bit = object(), object(), object()
    code.move(ARGS[2], A0)
    code.literal(A0, initial)
    code.edge(done, 0, remaining, ZERO)
    code.imm(3, item, remaining, 256)  # sltiu
    code.edge(by_bit, 0, item, ZERO)
    code.mark(head)
    code.addi(remaining, remaining, -1)
    code.reg(OPS[op][0], item, remaining, key)
    code.reg(0, A0, A0, item)
    code.edge(head, 1, remaining, ZERO)
    code.mark(done)
    code.half(0x8082)  # c.jr ra
    code.mark(by_bit)
    bitwise_fold_by_bit(code, remaining, key, op)


def bitwise_fold_by_bit(code, count, key, op):
    half, weight, ones, tail = ARGS[3:7]
    head, no_tail, done = object(), object(), object()
    code.imm(5, half, count, 1)  # floor(count / 2)
    if op != "&":
        # Add the arithmetic series and count*key before removing the shared bits.
        code.addi(ones, count, -1)
        code.imm(6, ones, ones, 1)
        code.reg(0, ones, ones, half, 1)
        code.reg(0, A0, A0, ones)
        code.reg(0, ones, count, key, 1)
        code.reg(0, A0, A0, ones)
    code.edge(done, 0, key, ZERO)
    code.mark(head)
    code.reg(0, weight, ZERO, key, 32)
    code.reg(7, weight, weight, key)  # lowest set bit
    code.edge(done, 7, weight, count)  # larger bits never occur in the range
    code.reg(0, ones, ZERO, weight, 32)
    code.reg(7, ones, ones, half)  # complete cycles: floor(count/2) & -weight
    code.reg(7, tail, count, weight)
    code.edge(no_tail, 0, tail, ZERO)
    code.addi(tail, weight, -1)
    code.reg(7, tail, tail, count)
    code.reg(0, ones, ones, tail)
    code.mark(no_tail)
    code.reg(0, ones, ones, weight, 1)
    if op == "^":
        code.imm(1, ones, ones, 1)
    code.reg(0, A0, A0, ones, 0 if op == "&" else 32)
    code.addi(tail, key, -1)
    code.reg(7, key, key, tail)
    code.edge(head, 1, key, ZERO)
    code.mark(done)
    code.half(0x8082)  # c.jr ra


def compile_unit(functions, *, opt="speed", stats=None):
    from h0_syntax import lower_builtin_types

    compact = opt == "size"
    functions = lower_builtin_types(reachable_functions(functions), float_abi=True, native_array_ranges=True,
                                    share_utf8=True)
    functions = fold_constants(inline_loop_calls(lower_tail_recursion(functions), max_nodes=24))
    functions = fuse_affix_strips(project_checked_word_reads(functions))
    functions = balance_dense_returns(functions)
    functions, searches = prepare_anchored_byte_searches(functions)
    functions, word_searches = prepare_word_lower_bounds(functions)
    widths = {}
    for fn in functions:
        name, params, _ = fn.args
        widths[name] = len(params) + len(fn.byte_params) + len(fn.tag_params) + len(fn.owner_params)
    externals = {fn.args[0] for fn in functions if fn.kind == "extern"}
    scalar_externals = {fn.args[0] for fn in functions if fn.kind == "extern" and not fn.byte_params}
    owned = {fn.args[0] for fn in functions if fn.owner_result}
    paired = owned | {fn.args[0] for fn in functions if fn.tag_result}
    inlined = inline_candidates(functions)
    labels = {name: object() for name in widths}
    ordered = sorted((fn for fn in functions if fn.kind == "fn"), key=lambda fn: fn.args[0] != "main")
    ends, transfers, return_transfers, word_returns = {}, {}, {}, {}
    frames, callees_map, fn_helpers = {}, {}, {}
    code = Code()
    for fn in ordered:
        name = fn.args[0]
        if name in inlined:
            continue
        code.reset_sp_track()
        used_helpers = set()
        fn_callees = sorted({node.args[0] for node in nodes(fn.args[2])
                             if node.kind == "call" and node.args[0] in widths
                             and node.args[0] not in inlined and node.args[0] not in externals})
        forward = scalar_forwarder(fn, scalar_externals)
        if forward:
            code.mark(labels[name])
            code.external_call("h0_" + forward, tail=True)
            fn_callees = []
        elif polynomial := reflected_crc32(fn):
            code.mark(labels[name])
            crc32_entry(code, polynomial, len(fn.args[1]) == 2)
        elif name in searches:
            code.mark(labels[name])
            anchored_byte_search_entry(code, *searches[name][1:])
        elif name in word_searches:
            code.mark(labels[name])
            word_lower_bound_entry(code)
        elif checked_decimal_parser(fn):
            code.mark(labels[name])
            decimal_parser_entry(code)
        elif checked_decimal_formatter(fn):
            code.mark(labels[name])
            decimal_formatter_entry(code)
        elif word_store := checked_word_store(fn):
            code.mark(labels[name])
            checked_word_access_entry(code, word_returns, index_shift=word_store[4])
        elif word_read := checked_word_read(fn):
            code.mark(labels[name])
            fallback, index_shift = word_read
            checked_word_access_entry(code, word_returns, fallback, index_shift=index_shift)
        elif view := checked_byte_view(fn):
            code.mark(labels[name])
            checked_byte_view_entry(code, view)
        elif fold := scalar_bitwise_fold(fn):
            code.mark(labels[name])
            bitwise_fold_entry(code, *fold)
        elif read := borrowed_byte_index(fn):
            code.mark(labels[name])
            borrowed_index_entry(code, *read)
        elif store := borrowed_byte_store(fn):
            code.mark(labels[name])
            borrowed_store_entry(code, *store)
        elif cap := borrowed_prefix_sum(fn):
            code.mark(labels[name])
            borrowed_prefix_sum_entry(code, cap)
        elif update := borrowed_byte_update(fn):
            code.mark(labels[name])
            op, limit, key, result = update
            target = None if isinstance(limit, int) else return_transfers.setdefault(op, object())
            if not isinstance(limit, int):
                used_helpers.add(op)
            borrowed_update_entry(code, op, limit, key, result, target)
        elif copy := borrowed_prefix_copy_leaf(fn):
            code.mark(labels[name])
            used_helpers.add("copy")
            borrowed_prefix_copy_entry(code, *copy, return_transfers.setdefault("copy", object()))
        elif table := utf8_tail_table(fn):
            code.mark(labels[name])
            utf8_tail_entry(code, table)
        elif run := ascii_prefix_entry(fn):
            code.mark(labels[name])
            borrowed_ascii_run_entry(code, reject_nul=run == "text")
        elif pair := byte_prefix_entry(fn, affix=fn.tag_result == "qV"):
            code.mark(labels[name])
            borrowed_prefix_compare_entry(code, pair[0] != fn.args[1][0], pair[2], pair[3],
                                          affix=fn.tag_result == "qV")
        elif pair := byte_prefix_entry(fn, ascii_case=True):
            code.mark(labels[name])
            borrowed_ascii_prefix_entry(code, pair[0] != fn.args[1][0])
        elif selection := borrowed_length_selection(fn):
            code.mark(labels[name])
            borrowed_length_entry(code, *selection)
        elif result := borrowed_length_result(fn):
            code.mark(labels[name])
            borrowed_length_result_entry(code, result)
        elif operation := paired_reduction_entry(fn):
            code.mark(labels[name])
            used_helpers.add("pair_" + operation)
            paired_entry(code, transfers.setdefault("pair_" + operation, object()))
        else:
            lower = Lower(fn, labels, widths, externals, paired, owned, inlined, transfers, opt=opt)
            lower.compile(code)
            used_helpers.update(lower.called_transfers)
            frames[name] = lower.frame_bytes
        frames.setdefault(name, code.sp_alloc)
        callees_map[name] = tuple(fn_callees)
        fn_helpers[name] = used_helpers
        ends[name] = object()
        code.mark(ends[name])
    # Called helpers preserve all registers outside the expression scratch bank and ra.
    helper_frames = {}
    for kind in dict.fromkeys((*transfers, *return_transfers)):
        code.reset_sp_track()
        if kind in return_transfers:
            code.mark(return_transfers[kind])
            if kind == "copy" and kind in transfers:
                # A calling function may keep live values in the compressed register bank.
                for scratch, incoming in zip((T0, T1, T2), PREFIX_COPY_REGS):
                    code.move(scratch, incoming)
        if kind in transfers:
            code.mark(transfers[kind])
        done = object()
        if kind in {"sum", "pair_xor", "pair_difference"}:
            Lower.sum_bytes(code, done, pair=kind != "sum", difference=kind == "pair_difference", compact=compact)
        elif kind == "+":
            Lower.add_bytes(code, done, preserve=kind in transfers, compact=compact)
        else:
            Lower.transfer(code, done, fill=kind == "fill", backward=kind == "backward",
                           bitwise=kind if kind in {"&", "^", "|"} else None,
                           leaf_copy=kind == "copy" and kind not in transfers, compact=compact)
        code.mark(done)
        if kind in return_transfers:
            code.move(A0, ARGS[2])
        if not compact and kind in {"sum", "pair_xor", "pair_difference"}:
            code.load(29, 8)
            code.load(28, 0)
            if kind != "sum":
                code.load(30, 16)
            if kind == "pair_difference":
                for register, offset in zip(ARGS[3:], range(24, 64, 8)):
                    code.load(register, offset)
            code.addi(SP, SP, Lower.sum_frame(pair=kind != "sum", difference=kind == "pair_difference"))
        code.half(0x8082)  # c.jr ra
        helper_frames[kind] = code.sp_alloc
    data = code.finish()
    symbols = {}
    for fn in ordered:
        if not (fn.internal or fn.tagged_signature or fn.owns_signature):
            name = fn.args[0]
            offset = code.labels[labels[name]]
            symbols["h0_" + name] = (offset, code.labels[ends[name]] - offset)
    if stats is not None:
        sizes = {name: code.labels[ends[name]] - code.labels[labels[name]] for name in frames}
        stats.update(
            frames=frames,
            sizes=sizes,
            helpers={name: max((helper_frames.get(h, 0) for h in hs), default=0) for name, hs in fn_helpers.items()},
            callees=callees_map,
            exported=tuple(fn.args[0] for fn in ordered
                           if fn.args[0] in frames and not (fn.internal or fn.tagged_signature or fn.owns_signature)),
            total_code_bytes=len(data),
        )
    return data, symbols, tuple(code.calls)


def compile_text(functions, *, opt="speed", stats=None):
    data, symbols, calls = compile_unit(functions, opt=opt, stats=stats)
    if calls:
        foreign = sorted({name for _, name in calls} - {ALLOC, FREE})
        if foreign:
            raise H0Error("RV64 foreign calls require a linked ELF object: " + ", ".join(foreign))
        raise H0Error("RV64 ownership requires an ELF object linked with allocator hooks")
    return data, symbols
