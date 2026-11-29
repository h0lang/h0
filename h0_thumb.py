"""Direct Armv7E-M Thumb-2 code generation."""
from bisect import bisect_left
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from itertools import accumulate
from struct import pack

from h0_opt import (alternating_byte_pair, argument_selection, ascii_prefix_entry, balance_dense_returns, bit_field, bitwise_divmod_return,
                    borrowed_byte_index, borrowed_byte_store, borrowed_byte_update, borrowed_length_result, borrowed_length_selection, borrowed_prefix_copy,
                    borrowed_prefix_sum, byte_extremum_reduction, byte_update_loop, byte_predicate_loop,
                    byte_prefix_entry, byte_reduction, byte_xor_reduction,
                    byte_rotate_xor_pattern, byte_scan, checked_byte_view, checked_countdown, checked_decimal_formatter, checked_decimal_parser, checked_word_read, checked_word_store,
                    condition_upper_bounds,
                    counted_index_sum, fold_constants, fuse_affix_strips, fuse_scalar_temporaries,
                    immediate_on_right, indexed_byte_product, inline_candidates, inline_loop_calls, invariant_scalar_update,
                    little_endian_word_read,
                    literal_read, loop_length_views, masked_element_reduction, nodes, or_variables, pack_static_bytes,
                    payload_update, population_parity, prefix_xor_argument, prefix_xor_count, prepare_anchored_byte_searches, prepare_word_lower_bounds, project_checked_word_reads, returns_option_or_zero, total_index_bound,
                    lower_tail_recursion, paired_byte_reduction, paired_reduction_entry, reachable_functions, reflected_crc32, scalar_bitwise_fold,
                    scalar_forwarder, scalar_upper_bound, sign_extension, signed_comparison_operands, square_sum_accumulator, square_sum_entry,
                    stored_remainder_and_quotient, substitute_scalar, unsigned_division_operands, unsigned_or_width, utf8_tail_table)
from h0_syntax import ARRAY_SHIFTS, BIG_ENDIAN_LOADS, BIG_ENDIAN_STORES, ELEMENT_LOADS, ELEMENT_STORES, H0Error, JUMPS, LOOPS, MAX, MEMORY_LOADS, MEMORY_STORES, Node, VARIANTS, VIEW_OPTIONS, always_returns

EQ, NE, HS, LO, MI, PL, HI, LS = 0, 1, 2, 3, 4, 5, 8, 9
GE, LT = 10, 11
COMPARE = {"==": EQ, "!=": NE, "<": LO, ">=": HS, "<=": LS, ">": HI}
BITWISE = {"&": 0, "^": 1, "|": 12}
BITWISE_REGISTER = {"&": 0xea00, "^": 0xea80, "|": 0xea40}
BITWISE_IMMEDIATE = {"&": 0xf000, "^": 0xf080, "|": 0xf040}
BITWISE_COMPLEMENT = {"&": 0xf020, "|": 0xf060}  # BIC, ORN
WORD_MASK = 0xffffffff
SMALL_DIVISOR_MAX = 1 << 16
BYTE_OPS = {"+", "-", "*", "&", "^", "|", "<<"}
SCALAR, VIEW, TAGGED, OWNER, OPTIONAL_VIEW = range(5)
ALLOC = "__h0_thumb_alloc_zeroed"
FREE = "__h0_thumb_free"


def parameter_kinds(fn):
    kinds = dict.fromkeys(fn.byte_params, VIEW)
    kinds.update(dict.fromkeys(fn.owner_params, OWNER))
    kinds.update((i, OPTIONAL_VIEW if ty in VIEW_OPTIONS else TAGGED) for i, ty in fn.tag_params)
    return tuple(kinds.get(i, SCALAR) for i in range(len(fn.args[1])))


def literal_return(node):
    if node.kind == "ret" and node.args[0].kind == "num":
        return node.args[0].args[0]
    return None


def layout(fn):
    """AAPCS32 for exports, with paired 32-bit pointer and length for internal owners."""
    slots = []
    index = 0
    for i, kind in enumerate(parameter_kinds(fn)):
        if kind == VIEW:
            slots.append((i, 0, index))
            index += 1
            index = (index + 1) & -2
            slots.extend(((i, 1, index), (i, 2, index + 1)))
        else:
            index = (index + 1) & -2
            slots.extend(((i, 0, index), (i, 1, index + 1)))
        index += 2
        if kind == TAGGED:
            slots.append((i, 2, index))
            index += 1
    return slots


def modified_immediate(value):
    """Encode a 32-bit constant in the Thumb-2 modified immediate format."""
    byte = value & 255
    if value == byte:
        return byte
    if value == byte * 0x00010001:
        return 0x100 | byte
    if value == byte * 0x01010101:
        return 0x300 | byte
    odd_byte = (value >> 8) & 255
    if value == odd_byte * 0x01000100:
        return 0x200 | odd_byte
    shift = value.bit_length() - 8
    if value == (value >> shift) << shift:
        return (32 - shift) << 7 | ((value >> shift) & 127)
    return None


def long_branch(delta, call=False):
    if not -(1 << 24) <= delta < (1 << 24):
        raise H0Error("Thumb branch displacement exceeds 16 MiB")
    sign = delta >> 24 & 1
    j1 = 1 ^ sign ^ (delta >> 23 & 1)
    j2 = 1 ^ sign ^ (delta >> 22 & 1)
    return pack("<HH", 0xf000 | sign << 10 | (delta >> 12 & 1023),
                (0xd000 if call else 0x9000) | j1 << 13 | j2 << 11 | (delta >> 1 & 2047))


def wide_conditional_branch(delta, condition):
    return pack("<HH", 0xf000 | (delta >> 20 & 1) << 10 | condition << 6 | (delta >> 12 & 63),
                0x8000 | (delta >> 18 & 1) << 13 | (delta >> 19 & 1) << 11 | (delta >> 1 & 2047))


def word_bit_field(value):
    """Recognize a field whose result fits a single word."""
    if field := bit_field(value):
        _, offset, width = field
        if width <= 32 and (offset or width >= 8):
            return field
    return None


def word_division(node, bound=scalar_upper_bound):
    if node.kind == "bin" and node.args[0] in {"/", "%"}:
        op, numerator, denominator = node.args
        if denominator.kind == "num" and not denominator.args[0]:
            return None
        if numerator.kind == "load" or bound(numerator) <= WORD_MASK:
            nonzero = (denominator.kind == "num"
                       or denominator.kind == "bin" and denominator.args[0] == "|"
                       and any(part.kind == "num" and part.args[0] for part in denominator.args[1:]))
            wide = denominator.kind != "load" and bound(denominator) > WORD_MASK
            return op, numerator, denominator, not nonzero, wide
    return None


def single_subtraction_divisor(node):
    if node.kind == "bin" and node.args[0] in {"/", "%"}:
        denominator = node.args[2]
        if denominator.kind == "num" and denominator.args[0] >= 1 << 63:
            return denominator.args[0]
    return None


def signed_power_parameters(name, args):
    if name in {"sdiv", "srem"} and args[1].kind == "num":
        dividend, divisor = args
        value, = divisor.args
        negative = value >= 1 << 63
        magnitude = (1 << 64) - value if negative else value
        if magnitude and magnitude & (magnitude - 1) == 0:
            return dividend, name == "srem", magnitude.bit_length() - 1, negative
    return None


def signed_word_operand(node):
    if node.kind == "call" and node.args[0] == "sar":
        if (extension := sign_extension(node.args[1])) and extension[1] <= 32:
            return extension
    if node.kind == "num" and node.args[0] >= (1 << 64) - (1 << 31):
        return node, 32
    if scalar_upper_bound(node) < 1 << 31:
        return node, 32
    return None


def signed_word_parameters(name, args):
    if name not in {"sdiv", "srem"}:
        return None
    left, right = args
    a, b = signed_word_operand(left), signed_word_operand(right)
    if not a or not b:
        return None
    remainder = name == "srem"
    can_overflow = (not remainder and a[1] == 32 and scalar_upper_bound(left) >= 1 << 31
                    and (right.args[0] == MAX if right.kind == "num" else scalar_upper_bound(right) >= 1 << 31))
    check_zero = right.kind != "num" or not right.args[0]
    return a, b, remainder, can_overflow, check_zero


class Code:
    def __init__(self):
        self.data = bytearray()
        self.labels = {}
        self.edges = []
        self.addresses = []
        self.literals = {}
        self.calls = []
        self.stack_pair_store = None
        self.sp_cur = 0
        self.sp_max = 0

    def reset_sp_track(self):
        self.sp_cur = 0
        self.sp_max = 0

    def _track_sp(self, words):
        i = 0
        n = len(words)
        while i < n:
            w = words[i]
            if (w & 0xfe00) == 0xb400:  # push {regs, lr?}
                self.sp_cur += (w & 0x1ff).bit_count() * 4
                if self.sp_cur > self.sp_max:
                    self.sp_max = self.sp_cur
            elif (w & 0xfe00) == 0xbc00:  # pop {regs, pc?}
                self.sp_cur = max(0, self.sp_cur - (w & 0x1ff).bit_count() * 4)
            elif (w & 0xff80) == 0xb080:  # sub sp, #imm
                self.sp_cur += (w & 0x7f) * 4
                if self.sp_cur > self.sp_max:
                    self.sp_max = self.sp_cur
            elif (w & 0xff80) == 0xb000:  # add sp, #imm
                self.sp_cur = max(0, self.sp_cur - (w & 0x7f) * 4)
            elif w == 0xe92d and i + 1 < n:  # push.w {regs}
                self.sp_cur += (words[i + 1] & 0xffff).bit_count() * 4
                if self.sp_cur > self.sp_max:
                    self.sp_max = self.sp_cur
                i += 1
            elif w == 0xe8bd and i + 1 < n:  # pop.w {regs}
                self.sp_cur = max(0, self.sp_cur - (words[i + 1] & 0xffff).bit_count() * 4)
                i += 1
            elif w == 0xe96d and i + 1 < n:  # strd ..., [sp, #-size]!
                self.sp_cur += (words[i + 1] & 0xff) * 4
                if self.sp_cur > self.sp_max:
                    self.sp_max = self.sp_cur
                i += 1
            i += 1

    def emit(self, *words):
        self._track_sp(words)
        self.data.extend(pack(f"<{len(words)}H", *words))

    def mark(self, label):
        self.labels[label] = len(self.data)
        self.stack_pair_store = None

    def extend(self, other):
        add = len(self.data)
        self.labels.update({label: at + add for label, at in other.labels.items()})
        self.edges.extend((at + add, label, condition, call, zero)
                          for at, label, condition, call, zero in other.edges)
        self.calls.extend((at + add, name, tail) for at, name, tail in other.calls)
        self.addresses.extend((at + add, label, dest) for at, label, dest in other.addresses)
        self.literals.update(other.literals)
        self.sp_max = max(self.sp_max, self.sp_cur + other.sp_max)
        self.data.extend(other.data)
        self.stack_pair_store = None

    def external_call(self, name, *, tail=False):
        self.calls.append((len(self.data), name, tail))
        # ELF REL encodes the -4 PC bias as the instruction's initial addend.
        self.data.extend(long_branch(-4, call=not tail))

    def edge(self, label, condition=None, *, call=False):
        self.edges.append((len(self.data), label, condition, call, None))
        self.emit(0, 0) if condition is None else self.emit(0, 0, 0)

    def zero_edge(self, reg, label, *, nonzero=False):
        """Branch on a low register when neither path needs the comparison flags."""
        self.edges.append((len(self.data), label, NE if nonzero else EQ, False, reg))
        self.emit(0, 0, 0, 0)

    def byte_address(self, label, dest=0):
        self.literals[label] = None
        self.addresses.append((len(self.data), label, dest))
        self.emit(0, 0, 0, 0, 0)

    def literal_lookup(self, label, index, literal, guard):
        length, byte, safe = literal
        base = 2 if index == 0 else 0
        if not safe:
            self.cmpi(index + 1, 0)
            guard(NE)
            if length < 256:
                self.cmpi(index, length)
            else:
                self.literal(base, length)
                self.cmp(index, base)
            guard(HS)
        if byte is None:
            self.byte_address(label, base)
            self.emit(0x5c00 | index << 6 | base << 3)  # ldrb r0, [base, index]
        else:
            self.literal(0, byte)
        self.literal(1, 0)

    def finish(self):
        data, offsets = pack_static_bytes(self.literals)
        start = len(self.data)
        # A far address can take an additional instruction on Cortex-M4.
        # Keep the separate layout when sharing would make a near address far.
        far = [(at, label) for at, label, _ in self.addresses
               if start + offsets[label] - at - 12 >= 65536]
        if far and len(self.literals) > 1:
            separate, separate_offsets = pack_static_bytes(self.literals, share=False)
            if any(start + separate_offsets[label] - at - 12 < 65536 for at, label in far):
                data, offsets = separate, separate_offsets
        self.labels.update((literal, start + at) for literal, at in offsets.items())
        self.data.extend(data)
        # The literals follow the functions. Shrinking the intervening code
        # only decreases these forward displacements.
        reduced = {}
        for at, label, _ in self.addresses:
            delta = self.labels[label] - at - 12
            if 0 <= delta < 65536:
                reduced[at] = 6 if delta < 256 else 4
        pending = [edge for edge in self.edges if not edge[3]]

        def remap():
            sites = sorted(reduced)
            sums = [0, *accumulate(reduced[at] for at in sites)]
            return lambda offset: offset - sums[bisect_left(sites, offset)]

        while pending:
            address = remap()
            keep = []
            changed = False
            for edge in pending:
                at, label, condition, _, zero = edge
                target = self.labels[label]
                span = address(target) - address(at)
                current = reduced.get(at, 0)
                if zero is not None and target > at + 8:
                    # At least one intervening instruction remains after relaxation.
                    delta = span - 4 - (6 - current)
                    if 0 <= delta <= 126:
                        reduced[at] = 6
                        changed = True
                        continue
                reduction = 2 if condition is None else 4
                delta = span - (6 if zero is not None else 4)
                if target > at:
                    delta -= reduction - current
                limit = 2048 if condition is None else 256
                if current < reduction and -limit <= delta < limit:
                    reduced[at] = reduction
                    changed = True
                    if zero is None:
                        continue
                elif condition is not None and not current:
                    wide_delta = span - (6 if zero is not None else 4) - (2 if target > at else 0)
                    if -(1 << 20) <= wide_delta < (1 << 20):
                        reduced[at] = 2
                        changed = True
                keep.append(edge)
            if not changed:
                break
            pending = keep

        address = remap()
        patches = []
        for at, label, condition, call, zero in self.edges:
            delta = address(self.labels[label]) - address(at) - 4
            reduction = reduced.get(at, 0)
            if zero is not None and reduction == 6:
                word = 0xb100 | int(condition == NE) << 11 | (delta & 64) << 3 | (delta & 62) << 2 | zero
                patches.append((at, 8, pack("<H", word)))
                continue

            prefix = b""
            if zero is not None:
                prefix = pack("<H", 0x2800 | zero << 8)  # cmp reg, #0
                delta -= 2
            if reduction and (condition is None or reduction == 4):
                word = (0xe000 | (delta >> 1 & 2047) if condition is None else
                        0xd000 | condition << 8 | (delta >> 1 & 255))
                data = pack("<H", word)
            elif condition is None:
                data = long_branch(delta, call)
            elif reduction == 2:
                data = wide_conditional_branch(delta, condition)
            else:
                data = pack("<H", 0xd000 | (condition ^ 1) << 8 | 1) + long_branch(delta - 2)
            patches.append((at, (4 if condition is None else 6) + len(prefix), prefix + data))
        for at, label, dest in self.addresses:
            width = 10 - reduced.get(at, 0)
            # High-register ADD reads the unaligned instruction address + 4.
            delta = address(self.labels[label]) - address(at) - width - 2
            if width == 4:
                halfwords = (0x2000 | dest << 8 | delta,)
            else:
                halfwords = self.wide_literal(0xf240, dest, delta & 65535)
                if width == 10:
                    halfwords += self.wide_literal(0xf2c0, dest, delta >> 16 & 65535)
            patches.append((at, 10, pack(f"<{len(halfwords) + 1}H", *halfwords, 0x4478 | dest)))
        code = bytearray()
        previous = 0
        for at, width, data in sorted(patches):
            code.extend(self.data[previous:at])
            code.extend(data)
            previous = at + width
        code.extend(self.data[previous:])
        self.labels = {label: address(at) for label, at in self.labels.items()}
        self.calls = [(address(at), name, tail) for at, name, tail in self.calls]
        return bytes(code)

    def mov(self, dst, src):
        if dst != src:
            self.emit(0x4600 | (dst & 8) << 4 | src << 3 | (dst & 7))

    def literal(self, reg, value):
        value &= WORD_MASK
        if value < 256:
            self.emit(0x2000 | reg << 8 | value)
            return
        if value >> 16:
            opcode = 0xf04f  # mov.w
            immediate = modified_immediate(value)
            if immediate is None:
                opcode = 0xf06f  # mvn.w
                immediate = modified_immediate(value ^ WORD_MASK)
            if immediate is not None:
                self.emit(opcode | ((immediate >> 11) << 10),
                          ((immediate >> 8) & 7) << 12 | reg << 8 | (immediate & 255))
                return
        for opcode, immediate in ((0xf240, value & 65535), (0xf2c0, value >> 16)):
            if opcode == 0xf240 or immediate:
                self.emit(*self.wide_literal(opcode, reg, immediate))

    @staticmethod
    def wide_literal(opcode, reg, immediate):
        return (opcode | (immediate >> 1 & 0x400) | (immediate >> 12),
                (immediate >> 8 & 7) << 12 | reg << 8 | (immediate & 255))

    def alu(self, op, dst, reg):
        self.emit(0x4000 | op << 6 | reg << 3 | dst)

    def cmp(self, a, b):
        if max(a, b) < 8:
            self.alu(10, a, b)
        else:
            self.emit(0x4500 | (a & 8) << 4 | b << 3 | (a & 7))

    def cmpi(self, reg, value):
        self.emit(0x2800 | reg << 8 | value)

    def boolean(self, *, invert=False, word=False, source=0):
        if word:
            self.mov(0, source)
        elif source:
            self.emit(0xea40 | source, source + 1)  # orr.w r0, low, high
        else:
            self.alu(12, 0, 1)
        self.cmpi(0, 1)
        self.carry_boolean(invert=invert)

    def carry_boolean(self, *, invert=False):
        self.alu(6, 0, 0)  # 0 if carry is set, -1 otherwise.
        if invert:
            self.alu(9, 0, 0)
        else:
            self.inc(0, 1)
        self.literal(1, 0)

    def compare_pairs(self, a, b):
        self.cmp(a, b)
        self.emit(0xeb70 | (a + 1), 0x0c00 | (b + 1))  # sbcs.w r12, high_a, high_b

    def compare_value(self, cond, *, reverse=False):
        if cond in {EQ, NE}:
            self.alu(1, 0, 2)
            self.alu(1, 1, 3)
            self.boolean(invert=cond == EQ)
        else:
            a, b = (2, 0) if reverse != (cond in {HI, LS}) else (0, 2)
            self.compare_pairs(a, b)
            self.carry_boolean(invert=cond in {LO, HI})

    def add(self, dst, a, b, sub=False):
        if max(dst, a, b) < 8:
            self.emit((0x1a00 if sub else 0x1800) | b << 6 | a << 3 | dst)
        else:
            self.emit((0xebb0 if sub else 0xeb10) | a, dst << 8 | b)

    def add_word_operand(self, dst, left, right, *, sub, both_words):
        high = dst + 1
        if both_words and not sub:
            self.literal(high, 0)
        self.add(dst, left, right, sub=sub)
        if both_words:
            # A word subtraction sign-extends the borrow. A word addition
            # carries into the zeroed high register.
            self.alu(6 if sub else 5, high, high)
        else:
            self.emit((0xf160 if sub else 0xf140) | (left + 1), high << 8)

    def inc(self, reg, value):
        self.emit((0x3800 if value < 0 else 0x3000) | reg << 8 | abs(value))

    def shift_word(self, operation, dst, src, amount):
        opcode = {"lsl": 0, "lsr": 0x0800, "asr": 0x1000}[operation]
        self.emit(opcode | amount << 6 | src << 3 | dst)

    def prefix_xor(self):
        self.shift_word("lsr", 2, 0, 1)  # Carry gets the low bit.
        self.alu(6, 3, 3)  # sbcs r3, r3: all ones for even counts.
        self.alu(14, 0, 3)  # bics r0, r3
        self.alu(14, 1, 3)  # bics r1, r3
        self.insert(0, 2, 0, 1)

    def shift_pair(self, dst, src, op, amount):
        amount &= 63
        if not amount:
            self.mov(dst, src)
            self.mov(dst + 1, src + 1)
            return
        left = op == "<<"
        source, other = (src, src + 1) if left else (src + 1, src)
        first, second = (dst, dst + 1) if left else (dst + 1, dst)
        direction = "lsl" if left else "lsr"
        if amount >= 32:
            if amount != 32:
                self.shift_word(direction, second, source, amount - 32)
            else:
                self.mov(second, source)
            self.literal(first, 0)
            return
        self.shift_word(direction, second, other, amount)
        cross = 32 - amount
        self.or_shifted(second, source, cross, right=left)
        self.shift_word(direction, first, source, amount)

    def or_shifted(self, dest, source, distance, *, right):
        self.emit(0xea40 | dest, (distance >> 2) << 12 | dest << 8 | (distance & 3) << 6 |
                  (0x10 if right else 0) | source)

    def rotate_pair(self, dest, source, distance):
        distance &= 63
        if not distance:
            self.mov(dest, source)
            self.mov(dest + 1, source + 1)
            return
        low, high = source, source + 1
        if dest == source:
            self.mov(12, low)
            low = 12
        if distance == 32:
            self.mov(dest, high)
            self.mov(dest + 1, low)
            return
        left = distance < 32
        amount = distance if left else 64 - distance
        direction = "lsl" if left else "lsr"
        self.shift_word(direction, dest, source, amount)
        self.or_shifted(dest, high, 32 - amount, right=left)
        self.shift_word(direction, dest + 1, high, amount)
        self.or_shifted(dest + 1, low, 32 - amount, right=left)

    def rotate_register(self, upper=MAX):
        # AAPCS places the value in r0:r1 and the low word of the count in r2.
        if upper >= 64:
            self.emit(0xf002, 0x023f)  # and.w r2, r2, #63
        if upper >= 32:
            small = object()
            self.cmpi(2, 32)
            self.edge(small, LO)
            self.mov(12, 0)
            self.mov(0, 1)
            self.mov(1, 12)
            self.inc(2, -32)
            self.mark(small)
        self.emit(0xf1c2, 0x0320,  # rsb.w r3, r2, #32
                  0xfa20, 0xfc03,  # lsr.w r12, r0, r3
                  0xfa21, 0xf303)  # lsr.w r3, r1, r3
        self.alu(2, 0, 2)
        self.alu(2, 1, 2)
        self.alu(12, 0, 3)
        self.emit(0xea41, 0x010c)  # orr.w r1, r1, r12

    def count_leading_zeros(self, low, *, word=False):
        if not word:
            high = low + 1
            lower, done = object(), object()
            self.zero_edge(high, lower)
            self.emit(0xfab0 | high, 0xf080 | high)  # clz r0, high
            self.edge(done)
            self.mark(lower)
        self.emit(0xfab0 | low, 0xf080 | low)  # clz r0, low
        self.inc(0, 32)
        if not word:
            self.mark(done)
        self.literal(1, 0)

    def xor_shift_pair(self, low, op, amount):
        """Update a u64 pair with itself XORed with a constant shift."""
        high = low + 1
        amount &= 63
        if amount == 0:
            self.alu(1, low, low)
            self.alu(1, high, high)
            return
        left = op == "<<"
        source, cross = (low, high) if left else (high, low)

        def xor_shift(dest, src, count, right):
            self.emit(0xea80 | dest, (count >> 2) << 12 | dest << 8 |
                      (count & 3) << 6 | (0x10 if right else 0) | src)

        if amount == 32:
            self.alu(1, cross, source)
        elif amount > 32:
            xor_shift(cross, source, amount - 32, not left)
        else:
            xor_shift(cross, cross, amount, not left)
            xor_shift(cross, source, 32 - amount, left)
            xor_shift(source, source, amount, not left)

    def count_trailing_zeros(self, low, *, word=False):
        high, done = object(), object()
        self.zero_edge(low, high)
        self.emit(0xfa90 | low, 0xf0a0 | low)  # rbit r0, low
        self.emit(0xfab0, 0xf080)              # clz r0, r0
        self.edge(done)
        self.mark(high)
        if word:
            self.literal(0, 64)
        else:
            self.emit(0xfa90 | (low + 1), 0xf0a0 | (low + 1))
            self.emit(0xfab0, 0xf080)
            self.inc(0, 32)
        self.mark(done)
        self.literal(1, 0)

    def population_parity(self, source, width):
        self.mov(0, source)
        if width > 32:
            self.alu(1, 0, source + 1)
        for shift in (16, 8, 4, 2, 1):
            if width > shift:
                self.emit(0xea80, (shift >> 2) << 12 | (shift & 3) << 6 | 0x10)
        self.extract(0, 0, 0, 1)
        self.literal(1, 0)

    def population_count(self, low, *, word=False, source=None):
        scratch = 2 if low == 0 else 0
        for half in range(1 if word else 2):
            register = low + half
            if source is None:
                self.shift_word("lsr", scratch, register, 1)
            else:
                self.emit(0xea4f, 0x0050 | scratch << 8 | (source + half))  # lsr.w scratch, source, #1
            self.emit(0xf000 | scratch, 0x3055 | scratch << 8)  # and #0x55555555
            if source is None:
                self.add(register, register, scratch, sub=True)
            else:
                self.emit(0xeba0 | (source + half), register << 8 | scratch)  # sub.w register, source, scratch
            self.shift_word("lsr", scratch, register, 2)
            self.emit(0xf000 | scratch, 0x3033 | scratch << 8,
                      0xf000 | register, 0x3033 | register << 8)  # and #0x33333333
            self.add(register, register, scratch)
        if not word:
            # Each nibble contains at most four, so adding the halves cannot carry across lanes.
            self.add(low, low, low + 1)
            self.shift_word("lsr", scratch, low, 4)
            self.emit(0xf000 | scratch, 0x300f | scratch << 8,
                      0xf000 | low, 0x300f | low << 8)  # and #0x0f0f0f0f
            self.add(low, low, scratch)
        else:
            self.emit(0xeb00 | low, 0x1010 | low << 8 | low,  # add.w low, low, low, lsr #4
                      0xf000 | low, 0x300f | low << 8)        # and #0x0f0f0f0f
        self.literal(1, 0)
        self.emit(0xfb70 | low, 0xf001)  # usad8 r0, low, r1

    def negate_pair(self, low=0):
        high = low + 1
        self.alu(15, high, high)  # mvns high, high
        self.alu(9, low, low)  # rsbs low, low, #0 sets carry when low was zero
        self.emit(0xf140 | high, high << 8)  # adc.w high, high, #0

    def extract(self, dest, source, offset, width):
        if width == 32:
            self.mov(dest, source)
        elif offset and offset + width == 32 and dest < 8 and source < 8:
            self.shift_word("lsr", dest, source, offset)
        elif offset == 0 and width in {8, 16}:
            self.emit((0xb2c0 if width == 8 else 0xb280) | source << 3 | dest)
        else:
            self.emit(0xf3c0 | source, (offset >> 2) << 12 | dest << 8 | (offset & 3) << 6 | (width - 1))

    def insert(self, dest, source, offset, width):
        self.emit(0xf360 | source, (offset >> 2) << 12 | dest << 8 | (offset & 3) << 6 | (offset + width - 1))

    def extract_field(self, dest, source, offset, width):
        """Extract up to 32 bits from the pair starting at source."""
        if offset < 32 < offset + width:
            low_bits = 32 - offset
            self.shift_word("lsr", dest, source, offset)
            self.insert(dest, source + 1, low_bits, width - low_bits)
        else:
            self.extract(dest, source + offset // 32, offset % 32, width)

    def sign_extend_word(self, register, width):
        if width in {8, 16}:
            self.emit((0xb240 if width == 8 else 0xb200) | register << 3 | register)
        elif width != 32:
            self.emit(0xf340 | register, register << 8 | (width - 1))  # sbfx reg, reg, #0, #width

    def signed_divide_word(self, left, right, remainder, can_overflow):
        if remainder:
            self.emit(0xfb90 | left, 0xf3f0 | right)  # sdiv r3, left, right
            self.emit(0xfb03, left << 12 | 0x0010 | right)  # mls r0, r3, right, left
            self.shift_word("asr", 1, 0, 31)
        elif can_overflow:
            # The quotient's sign comes from the operands even for INT32_MIN / -1.
            self.emit(0xea80 | left, 0x0100 | right)  # eor.w r1, left, right
            self.emit(0xfb90 | left, 0xf0f0 | right)  # sdiv r0, left, right
            self.shift_word("asr", 1, 1, 31)
            nonzero = object()
            self.zero_edge(0, nonzero, nonzero=True)
            self.literal(1, 0)
            self.mark(nonzero)
        else:
            self.emit(0xfb90 | left, 0xf0f0 | right)  # sdiv r0, left, right
            self.shift_word("asr", 1, 0, 31)

    def signed_power_division(self, remainder, shift, negative):
        if not shift:
            if remainder:
                self.literal(0, 0)
                self.literal(1, 0)
            elif negative:
                self.negate_pair()
            return

        # Bias negative dividends by (2**shift - 1) before rounding down.
        self.shift_word("asr", 2, 1, 31)
        if shift < 32:
            self.shift_word("lsr", 2, 2, 32 - shift)
        elif shift > 32:
            self.shift_word("lsr", 3, 2, 64 - shift)
        self.add(0, 0, 2)
        if shift > 32:
            self.alu(5, 1, 3)
        elif not remainder:
            self.emit(0xf141, 0x0100)  # adc.w r1, r1, #0

        if remainder:
            # Mask the biased dividend, then subtract the same bias.
            if shift < 32:
                self.extract(0, 0, 0, shift)
                self.add(0, 0, 2, sub=True)
                self.shift_word("asr", 1, 0, 31)
            else:
                if shift == 32:
                    self.literal(1, 0)
                    self.literal(3, 0)
                else:
                    self.extract(1, 1, 0, shift - 32)
                self.add(0, 0, 2, sub=True)
                self.alu(6, 1, 3)
            return

        if shift < 32:
            self.shift_word("lsl", 2, 1, 32 - shift)
            self.shift_word("lsr", 0, 0, shift)
            self.alu(12, 0, 2)
            self.shift_word("asr", 1, 1, shift)
        elif shift == 32:
            self.mov(0, 1)
            self.shift_word("asr", 1, 1, 31)
        else:
            self.shift_word("asr", 0, 1, shift - 32)
            if negative:
                self.alu(9, 0, 0)
            self.shift_word("asr", 1, 0, 31)
            return
        if negative:
            self.negate_pair()

    def divide_word(self, numerator, divisor, remainder):
        if divisor > WORD_MASK:
            self.wide_divisor_result(numerator, remainder)
            self.literal(1, 0)
            return
        temp = 2 if numerator == 0 else 0
        self.literal(temp, divisor)
        self.unsigned_divide_word(numerator, temp, remainder)

    def wide_divisor_result(self, numerator, remainder):
        # A nonzero high word makes the divisor larger than the numerator.
        if remainder:
            self.mov(0, numerator)
        else:
            self.literal(0, 0)

    def divide_high_constant(self, divisor, remainder):
        # The divisor cannot fit twice. Carry indicates a quotient of one.
        if divisor == MAX:
            # Both halves must be all ones for the single possible subtraction.
            test = 2 if remainder else 0
            self.mov(test, 0)
            self.alu(0, test, 1)  # ands
            self.alu(15, test, test)  # mvns
            if remainder:
                done = object()
                self.edge(done, NE)
                self.literal(0, 0)
                self.literal(1, 0)
                self.mark(done)
            else:
                self.boolean(invert=True, word=True)
            return
        low, high = divisor & WORD_MASK, divisor >> 32
        self.literal(3, high)
        if low:
            self.literal(2, low)
            self.compare_pairs(0, 2)
        else:
            self.cmp(1, 3)
        if not remainder:
            self.carry_boolean()
            return
        done = object()
        self.edge(done, LO)
        if low:
            self.add(0, 0, 2, sub=True)
            self.alu(6, 1, 3)
        else:
            self.add(1, 1, 3, sub=True)
        self.mark(done)

    def unsigned_divide_word(self, numerator, divisor, remainder, *, wide=False, trap=None):
        if wide:
            larger, done = object(), object()
            self.zero_edge(divisor + 1, larger, nonzero=True)
        if trap is not None:
            self.zero_edge(divisor, trap)
        self.emit(0xfbb0 | numerator, (0xf1f0 if remainder else 0xf0f0) | divisor)  # udiv
        if remainder:
            self.emit(0xfb01, numerator << 12 | 0x0010 | divisor)  # mls r0, r1, divisor, numerator
        if wide:
            self.edge(done)
            self.mark(larger)
            self.wide_divisor_result(numerator, remainder)
            self.mark(done)
        self.literal(1, 0)

    def divmod_word(self, *, wide=False, trap=None):
        if wide:
            larger, done = object(), object()
            self.zero_edge(3, larger, nonzero=True)
        if trap is not None:
            self.zero_edge(2, trap)
        self.mov(4, 0)
        self.emit(0xfbb0, 0xf0f2)  # udiv r0, r0, r2
        self.emit(0xfb00, 0x4412)  # mls r4, r0, r2, r4
        if wide:
            self.edge(done)
            self.mark(larger)
            self.mov(4, 0)
            self.literal(0, 0)
            self.mark(done)
        self.literal(5, 0)

    def load(self, reg, offset, *, store=False):
        if offset % 4 or not 0 <= offset <= 1020:
            raise H0Error("Thumb stack offset exceeds 1020 bytes")
        if not store and self.stack_pair_store is not None:
            # The adjacent pair store leaves either source word available.
            end, at, low, high = self.stack_pair_store
            if end == len(self.data) and (offset, reg) in ((at, low), (at + 4, high)):
                return
        self.emit((0x9000 if store else 0x9800) | reg << 8 | offset // 4)

    def save(self, reg, offset):
        self.load(reg, offset, store=True)

    def stack_pair(self, lo, hi, offset, *, store=False):
        if offset % 4 or not 0 <= offset <= 1020:
            raise H0Error("Thumb stack offset exceeds 1020 bytes")
        # An adjacent store leaves both source registers intact.
        if not store and self.stack_pair_store == (len(self.data), offset, lo, hi):
            return
        self.emit(0xe9cd if store else 0xe9dd, lo << 12 | hi << 8 | offset // 4)
        if store:
            self.stack_pair_store = (len(self.data), offset, lo, hi)

    def allocate_view_frame(self, size, offset):
        if offset == 0:
            # strd r0,r2,[sp,#-size]! reserves the frame and saves the view.
            self.emit(0xe96d, 0x0200 | size // 4)
        else:
            self.stack(-size)
            self.stack_pair(0, 2, offset, store=True)

    def stack(self, amount):
        for n in range(abs(amount), 0, -508):
            self.emit(0xb000 | (0x80 if amount < 0 else 0) | min(n, 508) // 4)

    def multiply(self, dst, left, right, right_is_word):
        self.emit(0xfb00 | (left + 1), 0xfc00 | right)  # mul ip, lhs_hi, rhs_lo
        if not right_is_word:
            self.emit(0xfb00 | left, 0xcc00 | (right + 1))  # mla ip, lhs_lo, rhs_hi, ip
        self.emit(0xfba0 | left, dst << 12 | (dst + 1) << 8 | right)
        self.emit(0x4400 | 12 << 3 | (dst + 1))  # add result_hi, ip

    def index_sum_product(self):
        self.emit(0xf042, 0x0201)  # orr.w r2, r2, #1
        self.shift_pair(0, 0, ">>", 1)
        self.multiply(0, 0, 2, False)

    def index_sum(self):
        self.emit(0x1e42, 0xf161, 0x0300)  # subs r2, r0, #1; sbc.w r3, r1, #0
        self.index_sum_product()

    def square_sum(self):
        # floor(n/2) * ((n-1)|1) * (2*n-1) / 3, modulo 2**64.
        self.emit(0x1e42, 0xf161, 0x0300)  # subs r2, r0, #1; sbc.w r3, r1, #0
        self.shift_word("lsl", 4, 2, 1)
        self.emit(0xeb43, 0x0503)  # adc.w r5, r3, r3
        self.inc(4, 1)
        self.index_sum_product()
        self.multiply(0, 0, 4, False)
        self.emit(0xf04f, 0x33aa, 0x1c5a)  # mov.w r3, #0xaaaaaaaa; adds r2, r3, #1
        self.multiply(0, 0, 2, False)

    def add_literal(self, dst, op, amount):
        if op in {"+", "-"} and amount and amount > MAX - 255:
            amount = -amount & MAX
            op = "-" if op == "+" else "+"
        if op in {"+", "-"} and amount < 256:
            if amount:
                self.inc(dst, amount if op == "+" else -amount)
                self.emit((0xf140 if op == "+" else 0xf160) | (dst + 1), (dst + 1) << 8)
            return True
        if op == "+" and 0xffffff00 < amount < 0x100000000:
            # Adding 2**32 - k is a low-word subtraction and a carry into the high word.
            self.inc(dst, amount - (1 << 32))
            self.emit(0xf140 | (dst + 1), (dst + 1) << 8)
            return True
        return False

    def compare(self, cond, target, *, immediate=None):
        """Compare r1:r0 against r3:r2."""
        if cond not in {EQ, NE}:
            if immediate is None:
                a, b = (2, 0) if cond in {HI, LS} else (0, 2)
                self.compare_pairs(a, b)
                self.edge(target, LO if cond in {LO, HI} else HS)
                return
            if immediate < 255 or cond in {LO, HS}:
                self.cmpi(0, immediate + int(cond in {HI, LS}))
                self.emit(0xf171, 0x0c00)  # sbcs.w r12, r1, #0
                self.edge(target, LO if cond in {LO, LS} else HS)
                return
        elif immediate == 0:
            self.emit(0xea50, 0x0c01)  # orrs.w r12, r0, r1
            self.edge(target, cond)
            return
        mismatch = object()
        if immediate is not None:
            self.cmpi(1, 0)
            self.edge(target if cond in {NE, HI, HS} else mismatch, NE)
            self.cmpi(0, immediate)
        else:
            self.cmp(1, 3)
            self.edge(target if cond == NE else mismatch, NE)
            self.cmp(0, 2)
        self.edge(target, cond)
        self.mark(mismatch)


class RegisterLeaf:
    """Lower a scalar return using caller-saved registers when the pairs fit."""

    def __init__(self, params, expression):
        self.code = Code()
        self.params = dict(zip(params, (0, 2)))
        self.live = Counter(self.params[node.args[0]] for node in nodes(expression) if node.kind == "var")

    def available(self, held, *preferred):
        return next((reg for reg in (*preferred, 0, 2) if not self.live[reg] and reg not in held), None)

    def copy(self, destination, source, *, word=False):
        self.code.mov(destination, source)
        if not word:
            self.code.mov(destination + 1, source + 1)

    def bitwise_literal(self, dst, src, op, value, word):
        c = self.code
        constants = (value & WORD_MASK,) if word else (value & WORD_MASK, value >> 32)
        operations = []
        for constant in constants:
            opcode = BITWISE_IMMEDIATE[op]
            imm = modified_immediate(constant)
            if imm is None and op in BITWISE_COMPLEMENT:
                opcode = BITWISE_COMPLEMENT[op]
                imm = modified_immediate(constant ^ WORD_MASK)
            if imm is None:
                return False
            operations.append((constant, opcode, imm))
        for i, (constant, opcode, imm) in enumerate(operations):
            target, source = dst + i, src + i
            if (op == "&" and constant == WORD_MASK) or (op != "&" and not constant):
                c.mov(target, source)
            elif op == "&" and not constant:
                c.literal(target, 0)
            elif op == "^" and constant == WORD_MASK:
                c.alu(15, target, source)
            else:
                c.emit(opcode | source | ((imm >> 11) << 10),
                       (((imm >> 8) & 7) << 12) | (target << 8) | (imm & 255))
        return True

    def expression(self, node, held=(), *, word=False):
        c = self.code
        if not word:
            match node:
                case Node("bin", ("^", Node("var", (name,)),
                                   Node("bin", (("<<" | ">>") as shift, Node("var", (source,)),
                                                Node("num", (amount,)))))) if name == source:
                    reg = self.params[name]
                    if self.live[reg] == 2 and reg not in held:
                        self.live[reg] = 0
                        c.xor_shift_pair(reg, shift, amount)
                        return reg
        if field := word_bit_field(node):
            source, offset, width = field
            source_reg = self.expression(source, held, word=offset + width <= 32)
            if source_reg is None:
                return None
            dest = self.available(held, 0, source_reg)
            if dest is not None:
                c.extract_field(dest, source_reg, offset, width)
                if not word:
                    c.literal(dest + 1, 0)
            return dest
        if node.kind == "var":
            reg = self.params[node.args[0]]
            self.live[reg] -= 1
            return reg
        if node.kind == "num":
            dst = self.available(held)
            if dst is not None:
                c.literal(dst, node.args[0])
                if not word:
                    c.literal(dst + 1, node.args[0] >> 32)
            return dst
        if node.kind == "call":
            value, count = node.args[1]
            source = self.expression(value, held)
            if source is None:
                return None
            dest = self.available(held, source)
            if dest is not None:
                c.rotate_pair(dest, source, count.args[0])
            return dest
        op, lhs, *rest = node.args
        if rest and op in {"+", "*", *BITWISE} and lhs.kind == "num":
            lhs, rest = rest[0], [lhs]
        narrow_op = not word and bool(rest) and rest[0].kind != "num" and op in {"+", "-", "|", "^"}
        narrow_right = narrow_op and scalar_upper_bound(rest[0]) <= WORD_MASK
        narrow_left = narrow_op and (op != "-" or narrow_right) and scalar_upper_bound(lhs) <= WORD_MASK
        low_input = narrow_left or (word and (op != ">>" or scalar_upper_bound(lhs) <= WORD_MASK))
        left = self.expression(lhs, held, word=low_input)
        if left is None:
            return None
        if not rest or op in {"<<", ">>"}:
            dst = self.available(held, left)
            if dst is None:
                return None
            if word and not low_input and op == ">>" and (amount := rest[0].args[0] & 63) >= 32:
                if amount == 32:
                    c.mov(dst, left + 1)
                else:
                    c.emit(0x0800 | (amount - 32) << 6 | (left + 1) << 3 | dst)  # lsrs
                return dst
            if low_input:
                if op in {"<<", ">>"}:
                    amount = rest[0].args[0] & 63
                    if amount == 0:
                        c.mov(dst, left)
                    elif amount < 32:
                        c.emit((0x0800 if op == ">>" else 0) | amount << 6 | left << 3 | dst)
                    else:
                        c.literal(dst, 0)
                else:
                    c.alu(15 if op == "~" else 9, dst, left)
                return dst
            if op in {"<<", ">>"}:
                c.shift_pair(dst, left, op, rest[0].args[0])
                return dst
            self.copy(dst, left)
            if op == "~":
                c.alu(15, dst, dst)
                c.alu(15, dst + 1, dst + 1)
            else:
                c.negate_pair(dst)
            return dst
        rhs, = rest
        amount = rhs.args[0] if rhs.kind == "num" else None
        if amount is not None:
            dst = self.available(held, left)
            if dst is not None and op in BITWISE and self.bitwise_literal(dst, left, op, amount, word):
                return dst
            if word and dst is not None:
                if op in {"+", "-"} and amount < 256:
                    self.copy(dst, left, word=True)
                    if amount:
                        c.inc(dst, amount if op == "+" else -amount)
                    return dst
            elif dst == left and c.add_literal(left, op, amount):
                return left
        right_is_word = op == "*" and amount is not None and amount < 1 << 32
        if right_is_word:
            right = self.available((*held, left))
            if right is not None:
                c.literal(right, amount)
        else:
            right = self.expression(rhs, (*held, left), word=word or narrow_right)
        if right is None:
            return None
        dst = self.available(held, 0, left, right) if narrow_left or narrow_right else self.available(held, left, right)
        if dst is None:
            return None
        if op == "*":
            if word:
                if dst == right:
                    left, right = right, left
                c.mov(dst, left)
                c.alu(13, dst, right)  # muls
            else:
                c.multiply(dst, left, right, right_is_word)
        elif op in BITWISE:
            if dst == right:
                left, right = right, left
                narrow_left, narrow_right = narrow_right, narrow_left
            self.copy(dst, left, word=word or narrow_left or narrow_right)
            c.alu(BITWISE[op], dst, right)
            if not word:
                if narrow_left and narrow_right:
                    c.literal(dst + 1, 0)
                elif narrow_left or narrow_right:
                    c.mov(dst + 1, (right if narrow_left else left) + 1)
                else:
                    c.alu(BITWISE[op], dst + 1, right + 1)
        else:
            if narrow_left and not narrow_right:
                left, right = right, left
                narrow_left, narrow_right = False, True
            if narrow_right:
                c.add_word_operand(dst, left, right, sub=op == "-", both_words=narrow_left)
                return dst
            c.add(dst, left, right, sub=op == "-")
            if word:
                return dst
            if dst == left:
                c.alu(5 if op == "+" else 6, dst + 1, right + 1)
            else:
                c.emit((0xeb40 if op == "+" else 0xeb60) | (left + 1), (dst + 1) << 8 | (right + 1))
        return dst


def argument_selection_leaf(op, swap, invert):
    cond = COMPARE[op]
    if swap:
        cond = {LO: HI, LS: HS, HI: LO, HS: LS}.get(cond, cond)
    cond ^= invert
    c = Code()
    keep_first = object()
    if cond in {EQ, NE}:
        c.compare(cond, keep_first)
    else:
        a, b = (2, 0) if cond in {HI, LS} else (0, 2)
        c.compare_pairs(a, b)
        c.edge(keep_first, LO if cond in {LO, HI} else HS)
    c.mov(0, 2)
    c.mov(1, 3)
    c.mark(keep_first)
    c.emit(0x4770)  # bx lr
    return c


def guard_view_words(c, pointer, length, scratch, trap, *, pointer_slot=None, nonempty=False,
                     length_checked=False):
    empty = object()
    if length_checked:
        if not nonempty:
            c.zero_edge(length, empty)
    else:
        c.cmpi(length, 0)
        c.edge(trap, MI)
        if not nonempty:
            c.edge(empty, EQ)
    if pointer_slot is not None:
        c.load(pointer, pointer_slot)
    # An unsigned end address at or below the length means a null base or wrap.
    c.add(scratch, pointer, length)
    c.cmp(scratch, length)
    c.edge(trap, LS)
    c.mark(empty)


def crc32_entry(code, polynomial, seeded, trap):
    head, bits, done = object(), object(), object()
    code.cmpi(3, 0)
    code.edge(trap, NE)
    guard_view_words(code, 0, 2, 3, trap)
    if seeded:
        code.load(1, 0)  # Seed follows the view in the incoming argument area.
    else:
        code.literal(1, 0)
    code.alu(15, 1, 1)
    code.zero_edge(2, done)
    code.literal(3, polynomial)
    code.mov(12, 3)
    code.mark(head)
    code.emit(0xf810, 0x3b01)  # ldrb r3, [r0], #1
    code.alu(1, 1, 3)
    code.literal(3, 2)
    code.mark(bits)
    for _ in range(4):
        code.shift_word("lsr", 1, 1, 1)
        code.emit(0xbf08 | HS << 4, 0xea81, 0x010c)  # it hs; eor.w r1, r1, ip
    code.inc(3, -1)
    code.edge(bits, NE)
    code.inc(2, -1)
    code.edge(head, NE)
    code.mark(done)
    code.alu(15, 0, 1)
    code.literal(1, 0)
    code.emit(0x4770)


def borrowed_length_leaf(op, swap, invert):
    c = Code()
    trap, first = object(), object()
    c.cmpi(3, 0)
    c.edge(trap, NE)
    c.load(1, 12)  # High word of the second length, passed on the stack.
    c.cmpi(1, 0)
    c.edge(trap, NE)
    guard_view_words(c, 0, 2, 1, trap)
    c.load(3, 8)
    guard_view_words(c, 0, 3, 1, trap, pointer_slot=0)
    left, right = (3, 2) if swap else (2, 3)
    c.cmp(left, right)
    c.mov(0, 2)
    c.edge(first, COMPARE[op] ^ invert)
    c.mov(0, 3)
    c.mark(first)
    c.literal(1, 0)
    c.emit(0x4770)  # bx lr
    c.mark(trap)
    c.emit(0xde00)  # udf #0
    return c


def borrowed_length_result_leaf(result):
    c = Code()
    trap = object()
    c.cmpi(3, 0)
    c.edge(trap, NE)
    guard_view_words(c, 0, 2, 1, trap)
    c.mov(0, 2)
    if result == "len":
        c.literal(1, 0)
    else:
        c.boolean(invert=result == "==", word=True)
    c.emit(0x4770)  # bx lr
    c.mark(trap)
    c.emit(0xde00)  # udf #0
    return c


def utf8_tail_leaf(table):
    c = Code()
    loop, consume, advance, success, exhausted, invalid, trap = (object() for _ in range(7))
    multibyte, ascii_next, words = (object() for _ in range(3))

    def take_byte():
        c.emit(0xf810, 0x1b01)  # ldrb r1, [r0], #1
        c.inc(2, -1)
        c.inc(4, 1)
        c.emit(0xf145, 0x0500)  # adc.w r5, r5, #0
        c.cmpi(1, 128)

    c.cmpi(3, 0)
    c.edge(trap, NE)
    guard_view_words(c, 0, 2, 1, trap)
    c.load(1, 4)
    c.cmpi(1, 0)
    c.edge(exhausted, NE)
    c.load(1, 0)
    c.cmp(1, 2)
    c.edge(exhausted, HS)
    c.emit(0xb570)  # push {r4-r6, lr}
    c.load(4, 24)
    c.load(5, 28)
    c.add(0, 0, 1)
    c.add(2, 2, 1, sub=True)
    c.byte_address(table, dest=6)
    c.mark(loop)
    take_byte()
    c.edge(ascii_next, LO)
    c.mark(multibyte)
    c.cmpi(1, 194)
    c.edge(invalid, LO)
    c.emit(0xf001, 0x013f, 0x5c73)  # and.w r1, r1, #63; ldrb r3, [r6, r1]
    c.mov(12, 3)
    c.emit(0xf003, 0x0303)  # and.w r3, r3, #3
    c.cmpi(3, 0)
    c.edge(invalid, EQ)
    c.cmp(2, 3)
    c.edge(invalid, LO)
    c.emit(0x7801)  # ldrb r1, [r0]
    c.shift_word("lsr", 1, 1, 4)
    c.inc(1, -8)
    c.cmpi(1, 3)
    c.edge(invalid, HI)
    c.emit(0xfa2c, 0xf101)  # lsr.w r1, ip, r1
    c.shift_word("lsl", 1, 1, 27)  # test descriptor bit 4 after shifting by the group
    c.edge(invalid, PL)

    for offset in (1, 2):
        c.cmpi(3, offset)
        c.edge(consume, EQ)
        c.emit(0x7801 | offset << 6)  # ldrb r1, [r0, #offset]
        c.shift_word("lsr", 1, 1, 6)
        c.cmpi(1, 2)
        c.edge(invalid, NE)
    c.mark(consume)
    c.add(0, 0, 3)
    c.add(2, 2, 3, sub=True)
    c.mark(advance)
    c.cmpi(2, 0)
    c.edge(loop, NE)
    c.mark(success)
    c.mov(0, 4)
    c.mov(1, 5)
    c.literal(2, 1)
    c.emit(0xbd70)  # pop {r4-r6, pc}
    c.mark(ascii_next)
    c.cmpi(2, 0)
    c.edge(success, EQ)
    take_byte()
    c.edge(multibyte, HS)
    c.cmpi(2, 4)
    c.edge(advance, LO)
    c.shift_word("lsl", 1, 0, 30)
    c.edge(ascii_next, NE)
    c.mark(words)
    c.emit(0x6801, 0xf011, 0x3f80)  # ldr r1, [r0]; tst.w r1, #0x80808080
    c.edge(advance, NE)
    c.inc(0, 4)
    c.inc(2, -4)
    c.inc(4, 4)
    c.emit(0xf145, 0x0500)  # adc.w r5, r5, #0
    c.cmpi(2, 4)
    c.edge(words, HS)
    c.edge(advance)
    c.mark(invalid)
    for reg in (0, 1, 2):
        c.literal(reg, 0)
    c.emit(0xbd70)
    c.mark(exhausted)
    c.load(0, 8)
    c.load(1, 12)
    c.literal(2, 1)
    c.emit(0x4770)
    c.mark(trap)
    c.emit(0xde00)
    return c


def borrowed_ascii_run_leaf(*, reject_nul=False):
    c = Code()
    word, tail, byte, done, trap = (object() for _ in range(5))

    def check_byte():
        c.emit(0x7801)  # ldrb r1, [r0]
        if reject_nul:
            c.inc(1, -1)
            c.cmpi(1, 126)
            c.edge(done, HI)
        else:
            c.shift_word("lsl", 1, 1, 24)
            c.edge(done, MI)

    c.cmpi(3, 0)
    c.edge(trap, NE)
    guard_view_words(c, 0, 2, 1, trap)
    c.mov(3, 0)
    c.cmpi(2, 4)
    c.edge(tail, LO)
    c.shift_word("lsl", 1, 0, 30)
    if reject_nul:
        peel, aligned = object(), object()
        c.edge(aligned, EQ)
        c.mark(peel)
        check_byte()
        c.inc(0, 1)
        c.inc(2, -1)
        c.cmpi(2, 4)
        c.edge(tail, LO)
        c.shift_word("lsl", 1, 0, 30)
        c.edge(peel, NE)
        c.mark(aligned)
    else:
        c.edge(tail, NE)
    c.mark(word)
    c.emit(0x6801)  # ldr r1, [r0]
    if reject_nul:
        c.emit(0xf1a1, 0x3c01, 0xea41, 0x010c)  # sub.w ip, r1, #0x01010101; orr.w r1, r1, ip
    c.emit(0xf011, 0x3f80)  # tst.w r1, #0x80808080
    c.edge(tail, NE)
    c.inc(0, 4)
    c.inc(2, -4)
    c.cmpi(2, 4)
    c.edge(word, HS)
    c.mark(tail)
    c.cmpi(2, 0)
    c.edge(done, EQ)
    c.mark(byte)
    check_byte()
    c.inc(0, 1)
    c.inc(2, -1)
    c.edge(byte, NE)
    c.mark(done)
    c.add(0, 0, 3, sub=True)
    c.literal(1, 0)
    c.emit(0x4770)
    c.mark(trap)
    c.emit(0xde00)
    return c


def borrowed_ascii_prefix_leaf(swap):
    c = Code()
    peel, wide, words, next_word, wide_mismatch, each, equal, different, done, trap = (
        object() for _ in range(10)
    )
    skewed, skew_start, skew_peel, skew_words, merged, merged_next, skew_mismatch = (
        object() for _ in range(7)
    )
    c.load(1, 12)
    c.alu(12, 3, 1)
    c.edge(trap, NE)
    guard_view_words(c, 0, 2, 1, trap)
    c.load(1, 8)
    guard_view_words(c, 3, 1, 12, trap, pointer_slot=0)
    c.cmp(2, 1)
    c.edge(different, HI if swap else LO)
    if swap:
        c.cmpi(2, 0)
    else:
        c.shift_word("lsl", 2, 1, 0)  # movs r2, r1
    c.edge(equal, EQ)
    if swap:
        c.mov(1, 0)
        c.mov(0, 3)
        c.mov(3, 1)

    def byte_step(mismatch=different):
        advance = object()
        c.emit(0xf810, 0x1b01, 0xf813, 0xcb01)  # ldrb post-index, r1 and ip
        c.emit(0xea91, 0x010c)  # eors.w r1, r1, ip
        c.edge(advance, EQ)
        c.cmpi(1, 32)
        c.edge(mismatch, NE)
        c.emit(0xf04c, 0x0120)  # orr.w r1, ip, #32
        c.inc(1, -97)
        c.cmpi(1, 25)
        c.edge(mismatch, HI)
        c.mark(advance)
        c.inc(2, -1)

    def case_constants():
        c.emit(0xf04f, 0x3461, 0xf04f, 0x3519)  # mov.w r4, #0x61616161; mov.w r5, #0x19191919
        c.literal(6, 0)

    def compare_word(advance, mismatch):
        c.emit(0xea91, 0x010c)  # eors.w r1, r1, ip
        c.edge(advance, EQ)
        c.emit(0xf011, 0x3fdf)  # tst.w r1, #0xdfdfdfdf
        c.edge(mismatch, NE)
        c.emit(0xf04c, 0x3c20)  # orr.w ip, ip, #0x20202020
        # In each lane, a wrapped (folded - 97) fits in 0..25 only for letters.
        c.emit(0xfacc, 0xfc44, 0xfac5, 0xfc4c)  # usub8 ip, ip, r4; usub8 ip, r5, ip
        c.emit(0xfaa6, 0xf181)  # sel r1, r6, r1: clear XOR bytes where GE is set.
        c.cmpi(1, 0)
        c.edge(mismatch, NE)

    c.cmpi(2, 16)
    c.edge(each, LO)
    c.emit(0xea80, 0x0103)  # eor.w r1, r0, r3
    c.shift_word("lsl", 1, 1, 30)
    c.edge(skewed, NE)
    c.mark(peel)
    c.shift_word("lsl", 1, 0, 30)
    c.edge(wide, EQ)
    byte_step()
    c.edge(peel)

    c.mark(wide)
    c.emit(0xb470)  # push {r4-r6}
    case_constants()
    c.inc(2, -4)
    c.mark(words)
    c.emit(0xf850, 0x1b04, 0xf853, 0xcb04)  # ldr post-index, r1 and ip
    compare_word(next_word, wide_mismatch)
    c.mark(next_word)
    c.inc(2, -4)
    c.edge(words, PL)
    c.inc(2, 4)
    c.emit(0xbc70)  # pop {r4-r6}
    c.edge(equal, EQ)
    c.edge(each)
    c.mark(wide_mismatch)
    c.emit(0xbc70)
    c.edge(different)

    c.mark(each)
    byte_step()
    c.edge(each, NE)
    c.mark(equal)
    c.literal(0, 1)
    c.edge(done)
    c.mark(different)
    c.literal(0, 0)
    c.mark(done)
    c.literal(1, 0)
    c.emit(0x4770)  # bx lr
    c.mark(trap)
    c.emit(0xde00)

    c.mark(skewed)
    c.cmpi(2, 24)
    c.edge(each, LO)
    byte_step()
    c.emit(0xe92d, 0x03f0)  # push.w {r4-r9}
    c.alu(9, 4, 0)  # rsbs r4, r0, #0
    c.emit(0xf1c3, 0x0101)  # rsb.w r1, r3, #1
    c.literal(5, 3)
    c.alu(0, 4, 5)
    c.alu(0, 1, 5)
    # Count the checked byte toward reaching the first aligned word on the right.
    c.inc(4, 1)
    c.cmp(4, 1)
    c.edge(skew_start, HS)
    c.inc(4, 4)
    c.mark(skew_start)
    c.inc(4, -1)
    c.edge(skew_words, EQ)
    c.mark(skew_peel)
    byte_step(skew_mismatch)
    c.inc(4, -1)
    c.edge(skew_peel, NE)
    c.mark(skew_words)
    c.emit(0xf003, 0x0703)  # and.w r7, r3, #3
    c.add(3, 3, 7, sub=True)
    c.shift_word("lsl", 7, 7, 3)
    c.emit(0xf1c7, 0x0820)  # rsb.w r8, r7, #32
    c.emit(0xf8d3, 0x9000)  # ldr.w r9, [r3]
    case_constants()
    # At least eight bytes remain before each iteration, so both loads stay in the view.
    c.inc(2, -8)
    c.mark(merged)
    c.emit(0xf853, 0xcf04)  # ldr ip, [r3, #4]!
    c.emit(0xfa29, 0xf107)  # lsr.w r1, r9, r7
    c.mov(9, 12)
    c.emit(0xfa0c, 0xfc08, 0xea4c, 0x0c01)  # lsl.w ip, ip, r8; orr.w ip, ip, r1
    c.emit(0xf850, 0x1b04)  # ldr r1, [r0], #4
    compare_word(merged_next, skew_mismatch)
    c.mark(merged_next)
    c.inc(2, -4)
    c.edge(merged, PL)
    c.inc(2, 8)
    c.shift_word("lsr", 7, 7, 3)
    c.add(3, 3, 7)
    c.emit(0xe8bd, 0x03f0)  # pop.w {r4-r9}
    c.edge(each)
    c.mark(skew_mismatch)
    c.emit(0xe8bd, 0x03f0)
    c.edge(different)
    return c


def borrowed_prefix_compare_leaf(swap, exact, suffix, *, affix=False):
    c = Code()
    peel, wide, words, remainder, tail, octets, equal, different, done, trap = (object() for _ in range(10))
    skewed, skew_peel, merged, skew_different = (object() for _ in range(4))
    # AAPCS places the second view's pointer and length at sp and sp+8.
    c.load(1, 12)
    c.alu(12, 3, 1)  # OR the high words of both lengths.
    c.edge(trap, NE)
    guard_view_words(c, 0, 2, 1, trap)
    c.load(1, 8)
    guard_view_words(c, 3, 1, 3, trap, pointer_slot=0)
    if affix:
        c.emit(0xb430)  # push {r4, r5}
        if suffix:
            c.mov(4, 0)
        else:
            c.add(4, 0, 1)
        c.add(5, 2, 1, sub=True)
    c.cmp(2, 1)
    c.edge(different, NE if exact else HI if swap else LO)
    if suffix and swap:
        c.add(1, 1, 2, sub=True)
    elif suffix:
        c.add(2, 2, 1, sub=True)
        c.add(0, 0, 2)
    if not swap:
        c.mov(2, 1)
    c.cmpi(2, 0)
    c.edge(equal, EQ)
    c.load(3, 8 if affix else 0)
    if suffix and swap:
        c.add(3, 3, 1)

    def step(width, mismatch=different):
        opcode = 0xf850 if width == 4 else 0xf810
        c.emit(opcode, 0x1b00 | width, opcode | 3, 0xcb00 | width)  # post-increment both pointers
        c.emit(0x4561)  # cmp r1, ip
        c.edge(mismatch, NE)
        c.inc(2, -width)

    c.mov(1, 0)
    c.alu(1, 1, 3)
    c.shift_word("lsl", 1, 1, 30)
    c.edge(skewed, NE)
    c.mark(peel)
    c.shift_word("lsl", 1, 0, 30)
    c.edge(wide, EQ)
    step(1)
    c.edge(peel, NE)
    c.edge(equal)
    c.mark(wide)
    c.inc(2, -4)
    c.edge(remainder, MI)
    c.mark(words)
    step(4)
    c.edge(words, PL)
    c.mark(remainder)
    c.inc(2, 4)
    c.mark(tail)
    c.cmpi(2, 0)
    c.edge(equal, EQ)
    c.mark(octets)
    step(1)
    c.edge(octets, NE)
    c.mark(equal)
    if affix:
        c.mov(0, 4)
        c.mov(1, 5)
        c.emit(0xbc30, 0x4770)  # pop {r4, r5}; bx lr
    else:
        c.literal(0, 1)
        c.edge(done)
    c.mark(different)
    c.literal(0, 0)
    c.mark(done)
    c.literal(1, WORD_MASK if affix else 0)
    if affix:
        c.emit(0xbc30)
    c.emit(0x4770)  # bx lr
    c.mark(trap)
    c.emit(0xde00)

    c.mark(skewed)
    c.cmpi(2, 24)
    c.edge(tail, LO)
    c.emit(0xb470)  # push {r4-r6}
    c.alu(9, 4, 0)  # rsbs r4, r0, #0
    c.literal(5, 3)
    c.alu(0, 4, 5)
    # Pass at least four bytes before rounding down the second pointer.
    c.inc(4, 4)
    c.mark(skew_peel)
    step(1, skew_different)
    c.inc(4, -1)
    c.edge(skew_peel, NE)
    c.mov(4, 3)
    c.alu(0, 4, 5)
    c.add(3, 3, 4, sub=True)
    c.shift_word("lsl", 4, 4, 3)
    c.literal(5, 32)
    c.add(5, 5, 4, sub=True)
    c.emit(0x681e)  # ldr r6, [r3]
    # Require two words of remaining input for the aligned pair of loads.
    c.inc(2, -8)
    c.mark(merged)
    c.emit(0xf853, 0xcf04)  # ldr ip, [r3, #4]!
    c.alu(3, 6, 4)  # lsrs r6, r4
    c.emit(0xfa0c, 0xf105)  # lsl.w r1, ip, r5
    c.alu(12, 1, 6)
    c.mov(6, 12)
    c.emit(0xf850, 0xcb04)  # ldr ip, [r0], #4
    c.emit(0x4561)  # cmp r1, ip
    c.edge(skew_different, NE)
    c.inc(2, -4)
    c.edge(merged, PL)
    c.inc(2, 8)
    c.shift_word("lsr", 4, 4, 3)
    c.add(3, 3, 4)
    c.emit(0xbc70)  # pop {r4-r6}
    c.edge(tail)
    c.mark(skew_different)
    c.emit(0xbc70)
    c.edge(different)
    return c


def checked_byte_view_leaf(kind):
    c = Code()
    miss, trap = object(), object()
    c.cmpi(3, 0)
    c.edge(trap, NE)
    guard_view_words(c, 0, 2, 1, trap)
    c.load(1, 4)
    c.zero_edge(1, miss, nonzero=True)
    c.load(1, 0)
    end = 2
    if kind == "slice":
        c.load(3, 12)
        c.zero_edge(3, miss, nonzero=True)
        c.load(3, 8)
        c.cmp(2, 3)
        c.edge(miss, LO)
        end = 3
    c.cmp(end, 1)
    c.edge(miss, LO)
    c.add(0, 0, 1)
    c.add(1, end, 1, sub=True)
    c.emit(0x4770)
    c.mark(miss)
    c.literal(0, 0)
    c.literal(1, WORD_MASK)
    c.emit(0x4770)
    c.mark(trap)
    c.emit(0xde00)
    return c


def borrowed_index_leaf(view, index):
    c = Code()
    trap = object()
    if index is not None and index >= 1 << 31:
        c.emit(0xde00)  # No valid view can be this long.
        return c
    if view == 0:
        pointer, length, offset = 0, 2, 3
        if index is None:
            c.load(1, 4)
            c.emit(0x430b)  # orrs r3, r1: high words of length and index.
        else:
            c.cmpi(3, 0)
        c.edge(trap, NE)
        if index is None:
            c.load(offset, 0)
        elif index:
            c.literal(offset, index)
    else:
        pointer, length, offset = 2, 3, 0
        c.load(3, 4)
        c.emit(0x430b)  # orrs r3, r1: high words of length and index.
        c.edge(trap, NE)
        c.load(length, 0)
    if index == 0:
        c.cmpi(length, 0)
        c.edge(trap, EQ)
    else:
        c.cmp(offset, length)
        c.edge(trap, HS)
    guard_view_words(c, pointer, length, 1, trap, nonempty=True)
    if index is not None and index < 32:
        c.emit(0x7800 | index << 6 | pointer << 3)  # ldrb r0, [pointer, #index]
    else:
        c.emit(0x5c00 | offset << 6 | pointer << 3)  # ldrb r0, [pointer, offset]
    c.literal(1, 0)
    c.emit(0x4770)  # bx lr
    c.mark(trap)
    c.emit(0xde00)  # udf #0
    return c


def unsigned_word_leaf(params, value, plan):
    op, numerator, denominator, check_zero, wide = plan
    if not all(register_expression(operand, params) for operand in (numerator, denominator)):
        return None
    leaf = RegisterLeaf(params, value)
    left = leaf.expression(numerator, word=True)
    if left is None:
        return None
    right = leaf.expression(denominator, (left,), word=not wide)
    if right is None:
        return None

    c = leaf.code
    trap = object() if check_zero else None
    c.unsigned_divide_word(left, right, op == "%", wide=wide, trap=trap)
    c.emit(0x4770)  # bx lr
    if check_zero:
        c.mark(trap)
        c.emit(0xde00)  # udf #0
    return c


def signed_word_leaf(params, plan):
    (left, left_bits), (right, right_bits), remainder, risk, check_zero = plan
    if any(node.kind not in {"var", "num"} for node in (left, right)):
        return None
    c = Code()
    a = params.index(left.args[0]) * 2 if left.kind == "var" else None
    b = params.index(right.args[0]) * 2 if right.kind == "var" else None
    if a is None:
        a = 2 if b == 0 else 0
        c.literal(a, left.args[0])
    if b is None:
        b = 2 if a == 0 else 0
        c.literal(b, right.args[0])
    if a == b and left_bits != right_bits:
        b = 2 if a == 0 else 0
        c.mov(b, a)
    c.sign_extend_word(a, left_bits)
    if a != b:
        c.sign_extend_word(b, right_bits)
    if check_zero:
        trap = object()
        c.zero_edge(b, trap)
    c.signed_divide_word(a, b, remainder, risk)
    c.emit(0x4770)  # bx lr
    if check_zero:
        c.mark(trap)
        c.emit(0xde00)  # udf #0
    return c


def zero_test(value):
    match value:
        case Node("un", ("!", operand)):
            return operand, True
        case Node("bin", (("==" | "!=") as op, operand, Node("num", (0,)))):
            return operand, op == "=="
        case Node("bin", (("==" | "!=") as op, Node("num", (0,)), operand)):
            return operand, op == "=="
    return None


def scalar_bitwise_fold_leaf(initial, op, bound_first):
    # A sum of total terms may traverse the same indices in reverse modulo 2**64.
    remaining = 0 if bound_first else 2
    key_register = 2 - remaining
    high = remaining + 1
    opcode = BITWISE_REGISTER[op]
    c = Code()
    narrow, by_bit, done = object(), object(), object()
    c.emit(0xb4f0)  # push {r4-r7}
    c.literal(4, initial)
    c.literal(5, initial >> 32)
    c.cmpi(high, 0)
    c.edge(by_bit, NE)
    c.shift_word("lsr", 6, remaining, 8)
    c.edge(by_bit, NE)
    c.inc(remaining, -1)
    c.edge(done, LO)
    c.mark(narrow)
    c.emit(opcode | remaining, 0x0600 | key_register)
    c.add(4, 4, 6)
    c.alu(5, 5, high if op == "&" else key_register + 1)
    c.inc(remaining, -1)
    c.edge(narrow, HS)
    c.mark(done)
    c.mov(0, 4)
    c.mov(1, 5)
    c.emit(0xbcf0, 0x4770)  # pop {r4-r7}; bx lr
    c.mark(by_bit)
    scalar_bitwise_fold_by_bit(c, remaining, key_register, op)
    c.edge(done)
    return c


def scalar_bitwise_fold_by_bit(c, count, key, op):
    # Low/high pairs: r4-r5 result, r6-r7 weight, r8-r9 half the bound, r10-r11 bit count.
    count_high, key_high = count + 1, key + 1
    head, tail, full, done = (object() for _ in range(4))
    c.emit(0xe92d, 0x4f00)  # push.w {r8-r11,lr}
    c.mov(6, count)
    c.mov(7, count_high)
    c.shift_word("lsr", 7, 7, 1)
    c.emit(0xea4f, 0x0636)  # rrx r6, r6
    c.mov(8, 6)
    c.mov(9, 7)
    if op != "&":
        c.mov(6, count)
        c.mov(7, count_high)
        c.inc(6, -1)
        c.emit(0xf167, 0x0700)  # sbc.w r7, r7, #0
        c.emit(0xf046, 0x0601)  # orr.w r6, r6, #1
        c.multiply(6, 6, 8, False)
        c.add(4, 4, 6)
        c.alu(5, 5, 7)
        c.multiply(6, count, key, False)
        c.add(4, 4, 6)
        c.alu(5, 5, 7)
    c.emit(0xea50 | key, 0x0c00 | key_high)  # orrs.w ip, key, key_high
    c.edge(done, EQ)
    c.mark(head)
    c.mov(6, key)
    c.mov(7, key_high)
    c.negate_pair(6)
    c.alu(0, 6, key)
    c.alu(0, 7, key_high)  # lowest set bit in the key
    c.compare_pairs(6, count)
    c.edge(done, HS)
    c.emit(0xea6f, 0x0b07)  # mvn.w r11, r7
    c.emit(0xf1d6, 0x0a00)  # rsbs.w r10, r6, #0
    c.emit(0xf14b, 0x0b00)  # adc.w r11, r11, #0
    c.emit(0xea0a, 0x0a08, 0xea0b, 0x0b09)  # (count >> 1) & -weight
    c.alu(8, count, 6)
    c.edge(tail, NE)
    c.alu(8, count_high, 7)
    c.edge(full, EQ)
    c.mark(tail)
    c.emit(0xf1b6, 0x0c01, 0xf167, 0x0e00)  # weight - 1 in lr:ip
    c.emit(0xea0c, 0x0c00 | count, 0xea0e, 0x0e00 | count_high)
    c.emit(0xeb1a, 0x0a0c, 0xeb4b, 0x0b0e)  # add the final partial cycle
    c.mark(full)
    c.multiply(6, 10, 6, False)
    if op == "^":
        c.add(6, 6, 6)
        c.alu(5, 7, 7)
    c.add(4, 4, 6, sub=op != "&")
    c.alu(5 if op == "&" else 6, 5, 7)
    c.emit(0xf1b0 | key, 0x0c01, 0xf160 | key_high, 0x0e00)  # key - 1 in lr:ip
    c.emit(0xea00 | key, key << 8 | 12, 0xea00 | key_high, key_high << 8 | 14)
    c.emit(0xea50 | key, 0x0c00 | key_high)
    c.edge(head, NE)
    c.mark(done)
    c.emit(0xe8bd, 0x4f00)  # pop.w {r8-r11,lr}


def borrowed_store_leaf(op, kind, result):
    c = Code()
    trap = object()
    c.load(1, 4)  # Index high word. r3 holds the length high word.
    c.alu(12, 3, 1)  # orrs r3, r1
    c.edge(trap, NE)
    c.load(3, 0)
    c.cmp(3, 2)
    c.edge(trap, HS)
    guard_view_words(c, 0, 2, 1, trap, nonempty=True)
    c.load(1, 8)
    value = 1
    if op is not None:
        c.emit(0x5cc2)  # ldrb r2, [r0, r3]
        if op in {"+", "-"}:
            c.add(2, 2, 1, sub=op == "-")
        else:
            c.alu({"&": 0, "^": 1, "|": 12}[op], 2, 1)
        value = 2
    c.emit(0x54c0 | value)  # strb value, [r0, r3]
    if kind == "literal":
        c.literal(0, result)
        c.literal(1, result >> 32)
    elif kind == "byte":
        c.extract(0, value, 0, 8)
        c.literal(1, 0)
    elif result == 1:
        c.mov(0, 3)
        c.literal(1, 0)
    else:
        c.mov(0, 1)
        c.load(1, 12)
    c.emit(0x4770)  # bx lr
    c.mark(trap)
    c.emit(0xde00)  # udf #0
    return c


def register_expression(value, variables):
    for node in nodes(value):
        if node.kind == "un" and node.args[0] in {"~", "-"}:
            continue
        if node.kind == "call" and node.args[0] == "rol" and node.args[1][1].kind == "num":
            continue
        if node.kind == "bin":
            op, _, rhs = node.args
            if op in {"+", "-", "*", *BITWISE} or (op in {"<<", ">>"} and rhs.kind == "num"):
                continue
        if node.kind != "num" and (node.kind != "var" or node.args[0] not in variables):
            return False
    return True


def register_population_fold(params, body):
    match body:
        case (Node("set", (total, "=", Node("num", (seed,)))),
              Node("for", (index, limit, (Node("set", (target, op, update)),))),
              Node("ret", (Node("var", (result,)),))) if total == target == result and total not in (*params, index):
            pass
        case _:
            return None
    match op, update:
        case "+=", Node("call", ("pop", (value,))):
            pass
        case "=", Node("bin", ("+", Node("var", (name,)), Node("call", ("pop", (value,))))) if name == total:
            pass
        case "=", Node("bin", ("+", Node("call", ("pop", (value,))), Node("var", (name,)))) if name == total:
            pass
        case _:
            return None
    origin, stride = 0, 1
    if value.kind == "bin" and value.args[0] in {"+", "-"}:
        op, term, constant = immediate_on_right(value.args)
        if constant.kind == "num":
            origin = (constant.args[0] if op == "+" else -constant.args[0]) & MAX
            value = term
    if value.kind == "bin" and value.args[0] == "*":
        _, term, constant = immediate_on_right(value.args)
        if constant.kind == "num":
            stride = constant.args[0]
            value = term
    if value.kind != "var" or value.args != (index,) or not register_expression(limit, params):
        return None
    word_bound = scalar_upper_bound(limit) <= WORD_MASK
    leaf = RegisterLeaf(params, limit)
    count = leaf.expression(limit, word=word_bound)
    if count is None:
        return None

    c = leaf.code
    # r5:r4 holds the sum, r7:r6 the trip count, r9:r8 the term and r11:r10 its stride.
    c.emit(0xe92d, 0x0ff0)  # push.w {r4-r11}
    c.mov(6, count)
    if not word_bound:
        c.mov(7, count + 1)
    c.literal(4, seed)
    c.literal(5, seed >> 32)
    head, next_chunk, done = object(), object(), object()
    if word_bound:
        c.cmpi(6, 0)
    else:
        c.emit(0xea56, 0x0c07)  # orrs.w ip, r6, r7
    c.edge(done, EQ)
    for reg, initial in ((8, origin), (9, origin >> 32), (10, stride), (11, stride >> 32)):
        c.literal(0, initial)
        c.mov(reg, 0)
    if not word_bound:
        c.cmpi(6, 0)
        c.edge(next_chunk, EQ)
    c.mark(head)
    c.population_count(0, source=8)
    c.add(4, 4, 0)
    c.alu(5, 5, 1)  # adcs r5, r1 (the high word of pop is zero)
    c.emit(0xeb18, 0x080a, 0xeb49, 0x090b)  # adds.w r8, r8, r10; adc.w r9, r9, r11
    c.inc(6, -1)
    c.edge(head, NE)
    if not word_bound:
        # Each remaining high-word unit adds a full chunk starting with r6 = 0.
        c.cmpi(7, 0)
        c.edge(done, EQ)
        c.mark(next_chunk)
        c.inc(7, -1)
        c.edge(head)
    c.mark(done)
    c.mov(0, 4)
    c.mov(1, 5)
    c.emit(0xe8bd, 0x0ff0, 0x4770)  # pop.w {r4-r11}; bx lr
    return c


def register_square_sum(params, body):
    limit = square_sum_entry(params, body)
    if limit is None or not register_expression(limit, params):
        return None
    leaf = RegisterLeaf(params, limit)
    reg = leaf.expression(limit)
    if reg is None:
        return None
    c = leaf.code
    leaf.copy(0, reg)
    c.emit(0xb430)  # push {r4,r5}
    c.square_sum()
    c.emit(0xbc30, 0x4770)  # pop {r4,r5}; bx lr
    return c


def register_recurrence(params, body):
    match body:
        case (Node("set", (state, "=", seed)), Node("for", (index, limit, updates)),
              Node("ret", (Node("var", (result,)),))) if state == result and state not in (*params, index):
            pass
        case _:
            return None
    if seed.kind != "num" and (seed.kind != "var" or seed.args[0] not in params):
        return None
    if not updates or not register_expression(limit, params):
        return None

    # Keep the value in r1:r0 and the remaining iterations in r5:r4.
    loop = Code()
    for update in updates:
        if update.kind != "set" or update.args[0] != state:
            return None
        _, op, value = update.args
        if op != "=":
            value = Node("bin", (op[:-1], Node("var", (state,), update.pos), value), update.pos)
        if not register_expression(value, (state,)):
            return None
        leaf = RegisterLeaf((state,), value)
        reg = leaf.expression(value)
        if reg is None:
            return None
        leaf.copy(0, reg)
        loop.extend(leaf.code)

    seed_reg = params.index(seed.args[0]) * 2 if seed.kind == "var" else None
    word = scalar_upper_bound(limit) < 1 << 32
    leaf = RegisterLeaf(params, limit)
    reg = leaf.expression(limit, () if seed_reg is None else (seed_reg,), word=word)
    if reg is None:
        return None
    c = Code()
    saved = 0x10 if word else 0x30
    c.emit(0xb400 | saved)  # push the counter registers
    c.extend(leaf.code)
    c.mov(4, reg)
    if not word:
        c.mov(5, reg + 1)
    if seed_reg is None:
        c.literal(0, seed.args[0])
        c.literal(1, seed.args[0] >> 32)
    else:
        c.mov(0, seed_reg)
        c.mov(1, seed_reg + 1)
    head, done = object(), object()
    if word:
        c.cmpi(4, 0)
    else:
        c.emit(0xea54, 0x0c05)  # orrs.w ip, r4, r5
    c.edge(done, EQ)
    c.mark(head)
    c.extend(loop)
    c.inc(4, -1)
    if not word:
        c.emit(0xf165, 0x0500, 0xea54, 0x0c05)  # sbc.w r5, r5, #0; orrs.w ip, r4, r5
    c.edge(head, NE)
    c.mark(done)
    c.emit(0xbc00 | saved, 0x4770)  # pop; bx lr
    return c


def scalar_leaf_return(params, body):
    if not body or body[-1].kind != "ret" or len(body) > 16:
        return None
    value, = body[-1].args
    if len(body) == 1:
        return value
    if any(statement.kind != "set" for statement in body[:-1]):
        return None
    variables = set(params) | {statement.args[0] for statement in body[:-1]}
    for statement in reversed(body[:-1]):
        name, op, rhs = statement.args
        if op != "=":
            target = Node("var", (name,), statement.pos)
            rhs = Node("bin", (op[:-1], target, rhs), statement.pos)
        # Only move or discard total scalar operations, and never copy work.
        if not register_expression(rhs, variables):
            return None
        uses = [node for node in nodes(value) if node.kind == "var"]
        if sum(node.args == (name,) for node in uses) > 1:
            return None
        names = {node.args[0]: node for node in uses}
        if name in names:
            names[name] = rhs
            value = substitute_scalar(value, names)
    return value


def word_divmod_leaf(params, body, bound):
    """Return a bitwise combination of a quotient and remainder in registers."""
    if not (pair := bitwise_divmod_return(params, body)):
        return None
    value, operands = pair
    op = value.args[0]
    if any(node.kind != "var" or node.args[0] not in params or bound(node) > WORD_MASK for node in operands):
        return None
    numerator, divisor = (2 * params.index(node.args[0]) for node in operands)
    c = Code()
    trap = object()
    c.zero_edge(divisor, trap)
    c.emit(0xfbb0 | numerator, 0xf1f0 | divisor)  # udiv r1, numerator, divisor
    c.emit(0xfb01, numerator << 12 | 0x0010 | divisor)  # mls r0, r1, divisor, numerator
    c.alu(BITWISE[op], 0, 1)
    c.literal(1, 0)
    c.emit(0x4770)  # bx lr
    c.mark(trap)
    c.emit(0xde00)  # udf #0
    return c


def guarded_register_leaf(fn, bound):
    name, params, body = fn.args
    if len(params) != 2:
        return None
    match body:
        case (Node("if", (test, yes, ())), *rest):
            no = tuple(rest)
        case (Node("if", (test, yes, no)),):
            pass
        case (Node("ret", (Node("call", ("select", (test, yes_value, no_value))),)) as ret,):
            yes, no = (replace(ret, args=(yes_value,)),), (replace(ret, args=(no_value,)),)
        case _:
            return None
    width = unsigned_or_width(test)
    if not width or width[1] != 32 or set(or_variables(width[0])) != set(params):
        return None
    if not always_returns(yes) or not always_returns(no):
        return None
    _, _, overflow = width
    outside, inside = (yes, no) if overflow else (no, yes)

    def word_bound(value):
        return scalar_upper_bound(value, lambda _: WORD_MASK)

    fit = register_leaf(replace(fn, args=(name, params, inside)), word_bound)
    if fit is None:
        return None
    fail = register_leaf(replace(fn, args=(name, params, outside)), bound)
    if fail is None:
        return None
    c = Code()
    large = object()
    c.emit(0xea51, 0x0c03)  # orrs.w ip, r1, r3
    c.edge(large, NE)
    c.extend(fit)
    c.mark(large)
    c.extend(fail)
    return c


def swap_word_bytes(code, width):
    if width == 2:
        code.emit(0xba40)  # rev16 r0, r0
    elif width == 4:
        code.emit(0xba00)  # rev r0, r0
    else:
        code.emit(0xba02, 0xba08)  # rev r2, r0; rev r0, r1
        code.mov(1, 2)


def emit_little_endian_word(code, *, store, width=8, return_to_caller=False):
    unaligned, done = object(), object()
    code.shift_word("lsl", 2, 3, 31 if width == 2 else 30)
    code.edge(unaligned, NE)
    if width == 2:
        code.emit(0x8018 if store else 0x8818)  # strh/ldrh r0, [r3]
    elif width == 4:
        code.emit(0x6018 if store else 0x6818)
    else:
        code.emit(0xe9c3 if store else 0xe9d3, 0x0100)  # strd/ldrd r0,r1,[r3]
    if return_to_caller:
        code.emit(0x4770)  # bx lr
    else:
        code.edge(done)
    code.mark(unaligned)
    if return_to_caller:
        emit_unaligned_word_loop(code, store=store, width=width)
        code.emit(0x4770)  # bx lr
    else:
        emit_unaligned_word(code, store=store, width=width)
        code.mark(done)


def emit_unaligned_word(code, *, store, width):
    for register in range((width + 3) // 4):
        first = (4 * register) << 6
        count = min(width, 4)
        if store:
            code.emit(0x7018 | first | register)
            for i in range(1, count):
                code.shift_word("lsr", register, register, 8)
                code.emit(0x7018 | first | i << 6 | register)
        else:
            code.emit(0x7818 | first | register)
            for i in range(1, count):
                code.emit(0x781a | first | i << 6)
                code.emit(0xea40 | register, i << 13 | register << 8 | 2)  # orr.w reg, reg, r2, lsl #(8*i)


def emit_unaligned_word_loop(code, *, store, width):
    loop = object()
    code.literal(2, 0 if store else width)
    code.mark(loop)
    if store:
        code.emit(0x5498)  # strb r0, [r3, r2]
        code.shift_word("lsr", 0, 0, 8)
        if width == 8:
            code.emit(0xea40, 0x6001)  # orr.w r0, r0, r1, lsl #24
            code.shift_word("lsr", 1, 1, 8)
        code.inc(2, 1)
        code.cmpi(2, width)
    else:
        # All incoming accumulator bits are shifted out before returning.
        if width == 8:
            code.shift_word("lsl", 1, 1, 8)
            code.emit(0xea41, 0x6110)  # orr.w r1, r1, r0, lsr #24
        code.shift_word("lsl", 0, 0, 8)
        code.inc(2, -1)
        code.emit(0xf813, 0xc002)  # ldrb.w ip, [r3, r2]
        code.emit(0xea40, 0x000c)  # orr.w r0, r0, ip (preserves flags)
    code.edge(loop, NE)


def checked_word_access_leaf(fallback=None, *, index_shift=3):
    code = Code()
    store = fallback is None
    tagged = not store and fallback.kind == "variant"
    missing, trap = object(), object()
    code.cmpi(3, 0)
    code.edge(trap, NE)
    guard_view_words(code, 0, 2, 1, trap)
    code.load(1, 4)
    code.zero_edge(1, missing, nonzero=True)
    code.load(3, 0)
    if index_shift:
        code.shift_word("lsr", 2, 2, 3)
        code.cmp(3, 2)
        code.edge(missing, HS)
        code.shift_word("lsl", 3, 3, 3)
    else:
        code.cmpi(2, 8)
        code.edge(missing, LO)
        code.inc(2, -8)
        code.cmp(3, 2)
        code.edge(missing, HI)
    code.add(3, 0, 3)
    if store:
        code.load(0, 8)
        code.load(1, 12)
    emit_little_endian_word(code, store=store)
    if store:
        code.literal(0, 1)
        code.literal(1, 0)
    elif tagged:
        code.literal(2, 1)
    code.emit(0x4770)  # bx lr
    code.mark(missing)
    if not store and fallback.kind == "var":
        code.load(0, 8)
        code.load(1, 12)
    else:
        value = fallback.args[0] if not store and fallback.kind == "num" else 0
        code.literal(0, value)
        code.literal(1, value >> 32)
    if tagged:
        code.literal(2, 0)
    code.emit(0x4770)
    code.mark(trap)
    code.emit(0xde00)  # udf #0
    return code


def word_lower_bound_leaf():
    c = Code()
    head, narrow_high, step, empty, trap = (object() for _ in range(5))
    c.cmpi(3, 0)
    c.edge(trap, NE)
    guard_view_words(c, 0, 2, 1, trap)
    c.shift_word("lsr", 2, 2, 3)
    c.edge(empty, EQ)
    c.emit(0xb5f0)  # push {r4-r7, lr}
    c.load(1, 20)
    c.mov(12, 1)
    c.load(1, 24)
    c.mov(14, 1)
    c.mov(4, 0)
    c.literal(5, 0)
    c.mov(6, 2)
    c.mark(head)
    c.add(7, 5, 6)
    c.shift_word("lsr", 7, 7, 1)
    c.shift_word("lsl", 3, 7, 3)
    c.add(3, 4, 3)
    emit_little_endian_word(c, store=False)
    c.emit(0x4560, 0xeb71, 0x020e)  # cmp r0, r12; sbcs.w r2, r1, lr
    c.edge(narrow_high, HS)
    c.mov(5, 7)
    c.inc(5, 1)
    c.edge(step)
    c.mark(narrow_high)
    c.mov(6, 7)
    c.mark(step)
    c.cmp(5, 6)
    c.edge(head, LO)
    c.mov(0, 5)
    c.literal(1, 0)
    c.emit(0xbdf0)  # pop {r4-r7, pc}
    c.mark(empty)
    c.literal(0, 0)
    c.literal(1, 0)
    c.emit(0x4770)  # bx lr
    c.mark(trap)
    c.emit(0xde00)  # udf #0
    return c


def borrowed_prefix_sum_leaf(cap):
    c = Code()
    empty, trap = object(), object()
    c.cmpi(3, 0)
    c.edge(trap, NE)
    c.cmpi(2, 0)
    c.edge(empty, EQ)
    guard_view_words(c, 0, 2, 3, trap, nonempty=True)
    done = object()
    total = 0 if cap == 1 else 1
    if cap <= 4:
        c.emit(0x7800 | total)  # ldrb total, [r0]
        for offset in range(1, cap):
            c.cmpi(2, offset)
            c.edge(done, EQ)
            c.emit(0x7803 | offset << 6)  # ldrb r3, [r0, #offset]
            c.add(1, 1, 3)
    else:
        each = object()
        c.literal(1, 0)
        c.cmpi(2, cap)
        c.edge(each, LO)
        c.literal(2, cap)
        if cap % 4 == 0:
            c.shift_word("lsl", 3, 0, 30)
            c.edge(each, NE)
            for offset in range(0, cap, 4):
                c.emit(0x6802 | (offset // 4) << 6)  # ldr r2, [r0, #offset]
                c.emit(0xfb72, 0x1103)  # usada8 r1, r2, r3, r1
            c.edge(done)
        c.mark(each)
        c.inc(2, -1)
        c.emit(0x5c83)  # ldrb r3, [r0, r2]
        c.emit(0x4419)  # add r1, r3, preserving the countdown flags.
        c.edge(each, NE)
    c.mark(done)
    c.mov(0, total)
    c.literal(1, 0)
    c.emit(0x4770)  # bx lr
    c.mark(empty)
    c.literal(0, 0)
    c.literal(1, 0)
    c.emit(0x4770)
    c.mark(trap)
    c.emit(0xde00)  # udf #0
    return c


def register_constant_equality(params, value, bound):
    op, operand, limit = immediate_on_right(value.args)
    if limit.kind != "num" or not limit.args[0] or not register_expression(operand, params):
        return None
    constant, = limit.args
    word = max(constant, bound(operand)) <= WORD_MASK
    leaf = RegisterLeaf(params, operand)
    result = leaf.expression(operand, word=word)
    if result is None and word:
        word = False
        leaf = RegisterLeaf(params, operand)
        result = leaf.expression(operand)
    if result is None:
        return None

    c = leaf.code
    words = (constant & WORD_MASK,) if word else (constant & WORD_MASK, constant >> 32)
    for half, bits in enumerate(words):
        if not bits:
            continue
        reg = result + half
        if bits < 256:
            c.inc(reg, -bits)
        elif not leaf.bitwise_literal(reg, reg, "^", bits, word=True):
            scratch = result ^ 2
            c.literal(scratch, bits)
            c.alu(1, reg, scratch)
    c.boolean(invert=op == "==", word=word, source=result)
    c.emit(0x4770)  # bx lr
    return c


def register_leaf(fn, bound=scalar_upper_bound):
    _, params, body = fn.args
    if table := utf8_tail_table(fn):
        return utf8_tail_leaf(table)
    if word_store := checked_word_store(fn):
        return checked_word_access_leaf(index_shift=word_store[4])
    if word_read := checked_word_read(fn):
        fallback, index_shift = word_read
        return checked_word_access_leaf(fallback, index_shift=index_shift)
    if view := checked_byte_view(fn):
        return checked_byte_view_leaf(view)
    if run := ascii_prefix_entry(fn):
        return borrowed_ascii_run_leaf(reject_nul=run == "text")
    if pair := byte_prefix_entry(fn, affix=fn.tag_result == "qV"):
        return borrowed_prefix_compare_leaf(pair[0] != params[0], pair[2], pair[3], affix=fn.tag_result == "qV")
    if pair := byte_prefix_entry(fn, ascii_case=True):
        return borrowed_ascii_prefix_leaf(pair[0] != params[0])
    if read := borrowed_byte_index(fn):
        return borrowed_index_leaf(*read)
    if store := borrowed_byte_store(fn):
        return borrowed_store_leaf(*store)
    if cap := borrowed_prefix_sum(fn):
        return borrowed_prefix_sum_leaf(cap)
    if selection := borrowed_length_selection(fn):
        return borrowed_length_leaf(*selection)
    if result := borrowed_length_result(fn):
        return borrowed_length_result_leaf(result)
    if fn.byte_params or fn.tagged_signature or fn.owns_signature or len(params) > 2:
        return None
    if guard := guarded_register_leaf(fn, bound):
        return guard
    if divmod := word_divmod_leaf(params, body, bound):
        return divmod
    if fold := scalar_bitwise_fold(fn):
        return scalar_bitwise_fold_leaf(*fold)
    if square := register_square_sum(params, body):
        return square
    if pop_fold := register_population_fold(params, body):
        return pop_fold
    if recurrence := register_recurrence(params, body):
        return recurrence
    value = scalar_leaf_return(params, body)
    if value is None:
        return None
    if value.kind == "call" and value.args[0] == "select":
        test, yes, no = value.args[1]
        operand, inverted = zero_test(test) or (test, False)
        if operand.kind == "var" and operand.args[0] in params:
            ret = Node("ret", (yes,), value.pos)
            when_true = register_leaf(replace(fn, args=(fn.args[0], params, (ret,))), bound)
            ret = replace(ret, args=(no,))
            when_false = register_leaf(replace(fn, args=(fn.args[0], params, (ret,))), bound)
            if when_true is not None and when_false is not None:
                c = Code()
                other = object()
                reg = 2 * params.index(operand.args[0])
                c.emit(0xea50 | reg, 0x0c00 | (reg + 1))  # orrs.w ip, low, high
                c.edge(other, NE if inverted else EQ)
                c.extend(when_true)
                c.mark(other)
                c.extend(when_false)
                return c
    if (index := prefix_xor_argument(value, params)) is not None:
        c = Code()
        c.mov(0, 2 * index)
        c.mov(1, 2 * index + 1)
        c.prefix_xor()
        c.emit(0x4770)  # bx lr
        return c
    if selection := argument_selection(value, params):
        return argument_selection_leaf(*selection)
    match value:
        case Node("call", ("rol", (Node("var", (left,)), Node("var", (right,))))):
            c = Code()
            if left != params[0]:
                if right == params[0]:
                    c.mov(12, 0)
                c.mov(0, 2)
                c.mov(1, 3)
                if right == params[0]:
                    c.mov(2, 12)
            elif left == right:
                c.mov(2, 0)
            c.rotate_register()
            c.emit(0x4770)  # bx lr
            return c
        case Node("bin", (op, Node("var", (left,)), Node("var", (right,)))) if op in COMPARE:
            if (left, right) in (params, params[::-1]):
                c = Code()
                c.compare_value(COMPARE[op], reverse=left != params[0])
                c.emit(0x4770)  # bx lr
                return c
    if value.kind == "bin" and value.args[0] in {"==", "!="}:
        if equality := register_constant_equality(params, value, bound):
            return equality
    division = word_division(value, bound)
    if division and division[2].kind != "num":
        return unsigned_word_leaf(params, value, division)
    large_divisor = single_subtraction_divisor(value) if division is None else None
    remainder = large_divisor is not None and value.args[0] == "%"
    parity = population_parity(value)
    bit_count = value.args[0] if value.kind == "call" and value.args[0] in {"clz64", "ctz64", "pop"} else None
    signed = signed_power_parameters(*value.args) if value.kind == "call" else None
    if not signed and value.kind == "call" and (plan := signed_word_parameters(*value.args)):
        if leaf := signed_word_leaf(params, plan):
            return leaf
    literal = literal_read(*value.args) if value.kind == "load" else None
    if literal:
        view, value = value.args
    elif division:
        value = division[1]
    elif large_divisor is not None:
        value = value.args[1]
    elif signed:
        value = signed[0]
    elif bit_count:
        value = value.args[1][0]
    elif parity:
        value = parity
    predicate = zero_test(value) if not (literal or division or large_divisor or signed or bit_count or parity) else None
    if predicate:
        value, invert = predicate
    if not register_expression(value, params):
        return None
    word = literal[2] if literal else bool(division) or (not signed and scalar_upper_bound(value) < 1 << 32)
    leaf = RegisterLeaf(params, value)
    trap = object()
    if literal and literal[1] is not None and literal[2]:
        result = 0  # The known byte needs no index evaluation.
    else:
        result = leaf.expression(value, word=word)
    if result is None and word:
        word = False
        leaf = RegisterLeaf(params, value)
        result = leaf.expression(value)
    if result is None:
        return None
    c = leaf.code
    if literal:
        c.literal_lookup(view.args[0], result, literal, lambda cond: c.edge(trap, cond))
    elif division:
        op, _, divisor, _, _ = division
        c.divide_word(result, divisor.args[0], op == "%")
    elif large_divisor is not None:
        leaf.copy(0, result)
        c.divide_high_constant(large_divisor, remainder)
    elif signed:
        leaf.copy(0, result)
        c.signed_power_division(*signed[1:])
    elif bit_count:
        lower = {"clz64": c.count_leading_zeros, "ctz64": c.count_trailing_zeros, "pop": c.population_count}[bit_count]
        lower(result, word=word)
    elif parity:
        c.population_parity(result, scalar_upper_bound(parity).bit_length())
    elif predicate:
        c.boolean(invert=invert, word=word, source=result)
    else:
        leaf.copy(0, result, word=word)
        if word:
            c.literal(1, 0)
    c.emit(0x4770)  # bx lr
    if literal and not literal[2]:
        c.mark(trap)
        c.emit(0xde00)  # udf #0
    return c


def byte_expression(value, index, scope):
    """Lower a pure expression whose low byte depends only on operand low bytes."""
    variables = set()
    for node in nodes(value):
        if node.kind == "var":
            variables.add(node.args[0])
        elif node.kind == "bin":
            op, _, right = node.args
            if op not in BYTE_OPS or (op == "<<" and right.kind != "num"):
                return None
        elif node.kind == "un":
            if node.args[0] not in {"-", "~"}:
                return None
        elif node.kind != "num":
            return None

    captures = sorted(variables - {index}, key=lambda name: scope[name][0])
    if len(captures) > 3:
        return None
    bindings = dict(zip(captures, range(3, 0, -1)))
    operands = bindings | {index: 6}
    scratch = set(range(4)) - set(bindings.values())
    spare = scratch.copy()
    c = Code()

    def destination(*sources):
        for source in sources:
            if source in scratch:
                spare.update(other for other in sources if other in scratch and other != source)
                return source
        return spare.pop() if spare else None

    def shift(dst, src, amount):
        if amount >= 8:
            c.literal(dst, 0)
        else:
            c.emit(amount << 6 | src << 3 | dst)  # lsls (including movs for #0)

    def emit(node):
        if node.kind == "var":
            return operands[node.args[0]]
        if node.kind == "num":
            dst = destination()
            if dst is not None:
                c.literal(dst, node.args[0] & 255)
            return dst
        op, left, *rest = node.args
        if op == "*" and left.kind == "num":
            left, rest = rest[0], [left]
        reg = emit(left)
        if reg is None:
            return None
        if not rest:
            dst = destination(reg)
            if dst is not None:
                c.alu(15 if op == "~" else 9, dst, reg)
            return dst
        right, = rest
        if op == "<<":
            dst = destination(reg)
            if dst is not None:
                shift(dst, reg, right.args[0] & 63)
            return dst
        if op == "*" and right.kind == "num":
            factor = right.args[0] & 255
            if factor > 0 and not factor & (factor - 1):
                dst = destination(reg)
                if dst is not None:
                    shift(dst, reg, factor.bit_length() - 1)
                return dst
            if factor > 1 and factor.bit_count() == 2 and factor & 1:
                dst = destination(reg)
                if dst is not None:
                    amount = factor.bit_length() - 1
                    # add.w dst, reg, reg, lsl #amount
                    c.emit(0xeb00 | reg, (amount >> 2) << 12 | dst << 8 | (amount & 3) << 6 | reg)
                return dst
        other = emit(right)
        if other is None:
            return None
        dst = destination(reg, other)
        if dst is None:
            return None
        if op in {"+", "-"}:
            c.add(dst, reg, other, sub=op == "-")
        else:
            if dst == other:
                reg, other = other, reg
            c.mov(dst, reg)
            c.alu(13 if op == "*" else BITWISE[op], dst, other)
        return dst

    result = emit(value)
    if result is None:
        return None
    return c, result, bindings, index in variables


class Lower:
    def __init__(self, fn, labels, functions, inlined, divide, trap, transfers, *, opt="speed"):
        self.fn, self.labels, self.functions = fn, labels, functions
        self.opt = opt
        self.inlined = inlined
        self.code = Code()
        self.exit = object()
        body = fn.args[2]
        self.return_literal = literal_return(body[-1]) if body else None
        self.literal_exit = None
        if self.return_literal is not None and any(
                literal_return(node) == self.return_literal for node in nodes(body[:-1])):
            self.literal_exit = object()
        self.divide, self.trap = divide, trap
        self.transfers = transfers
        self.called_transfers = set()
        self.needs_divide = self.needs_trap = False
        self.frame_bytes = 0
        self.loops = []
        self.owners = []
        self.bounds = set()
        self.scalar_bounds = {}
        self.stable_views = set()
        self.view_extents = {}
        self.checked_word_load = None
        self.word_sites = Counter()
        self.depth = 0
        for node in nodes(fn.args[2]):
            if node.kind == "call" and (width := MEMORY_LOADS.get(node.args[0])):
                self.word_sites[False, width] += 1
            elif width := MEMORY_STORES.get(node.kind):
                self.word_sites[True, width] += 1
            if node.kind == "call" and node.args[0] in functions and node.args[0] not in inlined:
                abi = layout(functions[node.args[0]])
                if abi:
                    self.depth = max(self.depth, (abi[-1][2] - 3) * 4)
        self.peak = self.depth

    def slot(self, kind=SCALAR):
        at = self.depth
        self.depth += 12 if kind == TAGGED else 8
        self.peak = max(self.peak, self.depth)
        return at

    def save(self, at, kind=SCALAR):
        self.code.stack_pair(0, 1, at, store=True)
        if kind == TAGGED:
            self.code.save(2, at + 8)

    def read(self, at, low=0, high=1):
        self.code.stack_pair(low, high, at)

    def guard(self, cond):
        self.needs_trap = True
        self.code.edge(self.trap, cond)

    def memory_word(self, *, store, width):
        if width >= 4 and self.word_sites[store, width] > 1:
            entry = self.transfers.setdefault(("memory_word", store, width), object())
            self.code.edge(entry, call=True)
        else:
            emit_little_endian_word(self.code, store=store, width=width)

    def upper_bound(self, value, scope):
        if value.kind == "load":
            return 255
        return scalar_upper_bound(value, lambda name: self.scalar_bounds.get(scope[name][0], MAX))

    def lower_bound(self, value, scope):
        if value.kind == "num":
            return value.args[0]
        # Saturation of the upper bound cannot prove the addition stays in u64.
        if value.kind == "bin" and value.args[0] == "+" and self.upper_bound(value, scope) < MAX:
            _, left, right = value.args
            return self.lower_bound(left, scope) + self.lower_bound(right, scope)
        return 0

    def refine_scalar_bounds(self, test, scope, truth):
        for name, limit in condition_upper_bounds(test, truth).items():
            at, _ = scope[name]
            self.remember_scalar_bound(at, min(self.scalar_bounds.get(at, MAX), limit))

    @contextmanager
    def condition_scope(self, test, scope, truth):
        previous = self.scalar_bounds
        self.scalar_bounds = previous.copy()
        try:
            self.refine_scalar_bounds(test, scope, truth)
            yield
        finally:
            self.scalar_bounds = previous

    def remember_scalar_bound(self, at, upper):
        if upper < MAX:
            self.scalar_bounds[at] = upper
        else:
            self.scalar_bounds.pop(at, None)

    def expression(self, node, scope):
        mark = self.depth
        kind = self.value(node, scope)
        self.depth = mark
        return kind

    def pair(self, a, b, scope, *, low_right=False):
        if not low_right and self.emit_divmod(a, b, scope):
            c = self.code
            if a.args[0] == "/":
                c.mov(2, 4)
                c.mov(3, 5)
            else:
                c.mov(2, 0)
                c.mov(3, 1)
                c.mov(0, 4)
                c.mov(1, 5)
            return
        if low_right and a.kind in {"num", "var"} and b.kind not in {"var", "num", "len"}:
            # A scalar register read cannot observe the evaluation of the count.
            self.word_expression(b, scope)
            self.code.mov(2, 0)
            self.expression(a, scope)
            return
        self.expression(a, scope)
        if b.kind == "var":
            at = scope[b.args[0]][0]
            if low_right:
                self.code.load(2, at)
            else:
                self.read(at, 2, 3)
            return
        if b.kind == "num":
            self.code.literal(2, b.args[0])
            if not low_right:
                self.code.literal(3, b.args[0] >> 32)
            return
        if b.kind == "len" and b.args[0].kind == "var":
            self.code.load(2, scope[b.args[0].args[0]][0] + 4)
            if not low_right:
                self.code.literal(3, 0)
            return
        if adjustment := self.narrow_adjustment(b, scope):
            slot, amount = adjustment
            self.code.load(2, slot)
            if amount:
                self.code.inc(2, amount)
            if not low_right:
                self.code.literal(3, 0)
            return
        slot = self.slot()
        self.save(slot)
        if low_right:
            self.word_expression(b, scope)
        else:
            self.expression(b, scope)
        self.code.mov(2, 0)
        if not low_right:
            self.code.mov(3, 1)
        self.read(slot)

    def word_expression(self, node, scope):
        if node.kind == "var":
            self.code.load(0, scope[node.args[0]][0])
            return
        if field := word_bit_field(node):
            self.field_expression(*field, scope)
            return
        if node.kind == "bin" and node.args[0] in BYTE_OPS:
            op, left, right = immediate_on_right(node.args)
            if right.kind == "num":
                self.word_expression(left, scope)
                c = self.code
                value = right.args[0] & WORD_MASK
                if op == "<<":
                    shift = value & 63
                    if shift >= 32:
                        c.literal(0, 0)
                    elif shift:
                        c.shift_word("lsl", 0, 0, shift)
                elif op in {"+", "-"}:
                    if 0 < value <= 255:
                        c.inc(0, -value if op == "-" else value)
                    elif value:
                        c.literal(2, value)
                        c.add(0, 0, 2, sub=op == "-")
                else:
                    c.literal(2, value)
                    c.alu(13 if op == "*" else BITWISE[op], 0, 2)
                return
        self.expression(node, scope)

    def field_expression(self, source, offset, width, scope):
        c = self.code
        if offset >= 32 and source.kind == "var":
            c.load(0, scope[source.args[0]][0] + 4)
            c.extract(0, 0, offset - 32, width)
            return
        if offset < 32 < offset + width and self.upper_bound(source, scope) <= WORD_MASK:
            width = 32 - offset
        if offset + width <= 32:
            self.word_expression(source, scope)
        else:
            self.expression(source, scope)
        c.extract_field(0, 0, offset, width)

    def word_pair(self, left, right, scope):
        c = self.code
        self.word_expression(left, scope)
        if right.kind == "var":
            c.load(2, scope[right.args[0]][0])
        elif right.kind == "num":
            c.literal(2, right.args[0])
        else:
            slot = self.slot()
            c.save(0, slot)
            self.word_expression(right, scope)
            c.mov(2, 0)
            c.load(0, slot)

    def divide_call(self, constant=None):
        if constant is not None and 0 < constant <= SMALL_DIVISOR_MAX:
            target = self.transfers.setdefault("divide_small", object())
        else:
            self.needs_divide = True
            target = self.divide
        self.code.edge(target, call=True)

    def arithmetic(self, op, *, divisor=None):
        c = self.code
        if op in {"+", "-"}:
            c.add(0, 0, 2, sub=op == "-")
            c.alu(5 if op == "+" else 6, 1, 3)
        elif op in BITWISE:
            c.alu(BITWISE[op], 0, 2)
            c.alu(BITWISE[op], 1, 3)
        elif op == "*":
            c.multiply(0, 0, 2, False)
        elif op in {"/", "%"}:
            self.divide_call(divisor)
            if op == "%":
                c.mov(0, 4)
                c.mov(1, 5)
        elif op in {"<<", ">>", "sar"}:
            self.shift(op)
        elif op in COMPARE:
            c.compare_value(COMPARE[op])
        else:
            raise H0Error(f"Thumb backend cannot lower operator {op!r}")

    def shift(self, op, upper=MAX):
        c = self.code
        large, done = object(), object()
        if upper >= 64:
            c.literal(3, 63)
            c.alu(0, 2, 3)
        elif op in {"<<", ">>"}:
            c.zero_edge(2, done)
        if upper < 32:
            self.shift_small(op)
            c.mark(done)
            return
        c.cmpi(2, 32)
        c.edge(large, HS)
        self.shift_small(op)
        c.edge(done)
        c.mark(large)
        c.inc(2, -32)
        if op == "<<":
            c.mov(1, 0)
            c.alu(2, 1, 2)
            c.literal(0, 0)
        else:
            c.mov(0, 1)
            c.alu(4 if op == "sar" else 3, 0, 2)
            if op == "sar":
                c.literal(3, 31)
                c.alu(4, 1, 3)
            else:
                c.literal(1, 0)
        c.mark(done)

    def shift_small(self, op):
        c = self.code
        c.emit(0xf1c2, 0x0320)  # rsb.w r3, r2, #32
        if op in {">>", "sar"}:
            c.emit(0xfa01, 0xf403)  # lsl.w r4, r1, r3
            c.alu(3, 0, 2)
            c.alu(4 if op == "sar" else 3, 1, 2)
            c.alu(12, 0, 4)
        else:
            c.emit(0xfa20, 0xf403)  # lsr.w r4, r0, r3
            c.alu(2, 0, 2)
            c.alu(2, 1, 2)
            c.alu(12, 1, 4)

    def value(self, node, scope):
        c = self.code
        kind, args = node.kind, node.args
        if kind == "num":
            c.literal(0, args[0])
            c.literal(1, args[0] >> 32)
        elif kind == "bytes":
            c.byte_address(args[0])
            c.literal(1, len(args[0]) // 2)
            return VIEW
        elif kind == "var":
            at, ty = scope[args[0]]
            self.read(at)
            if ty == TAGGED:
                c.load(2, at + 8)
            return ty
        elif kind == "un":
            op, operand = args
            self.expression(operand, scope)
            if op == "!":
                c.boolean(invert=True)
            elif op == "~":
                c.alu(15, 0, 0)
                c.alu(15, 1, 1)
            else:
                c.negate_pair()
        elif kind == "bin":
            op, a, b = args
            if op in {"&&", "||"}:
                stop = object()
                self.expression(a, scope)
                c.alu(12, 0, 1)
                c.edge(stop, EQ if op == "&&" else NE)
                with self.condition_scope(a, scope, op == "&&"):
                    self.expression(b, scope)
                c.mark(stop)
                c.boolean()
            elif operand := population_parity(node):
                width = self.upper_bound(operand, scope).bit_length()
                if width <= 32:
                    self.word_expression(operand, scope)
                else:
                    self.expression(operand, scope)
                c.population_parity(0, width)
            elif field := word_bit_field(node):
                self.field_expression(*field, scope)
                c.literal(1, 0)
            elif op == "|" and (count := prefix_xor_count(node)) is not None:
                self.expression(count, scope)
                c.prefix_xor()
            elif op == "*" and all(self.upper_bound(operand, scope) <= WORD_MASK for operand in (a, b)):
                self.word_pair(a, b, scope)
                c.emit(0xfba0, 0x0102)  # umull r0, r1, r0, r2
            elif predicate := zero_test(node):
                operand, invert = predicate
                word = self.upper_bound(operand, scope) <= WORD_MASK
                if word:
                    self.word_expression(operand, scope)
                else:
                    self.expression(operand, scope)
                c.boolean(invert=invert, word=word)
            elif (op in {"+", "-", "<<"} and immediate_on_right(args)[2].kind == "num"
                  and self.upper_bound(node, scope) <= WORD_MASK):
                self.word_expression(node, scope)
                c.literal(1, 0)
            elif op in {"<<", ">>"} and b.kind == "num":
                self.expression(a, scope)
                c.shift_pair(0, 0, op, b.args[0])
            elif op in {"<<", ">>"}:
                self.pair(a, b, scope, low_right=True)
                self.shift(op, self.upper_bound(b, scope))
            elif op in {"/", "%"} and b.kind == "num" and not b.args[0]:
                self.expression(a, scope)
                self.guard(None)
            elif op in {"/", "%"} and (division := word_division(node, lambda value: self.upper_bound(value, scope))):
                if b.kind == "num":
                    self.word_expression(a, scope)
                    c.divide_word(0, b.args[0], op == "%")
                else:
                    _, _, _, check_zero, wide = division
                    if wide:
                        self.pair(a, b, scope)
                    else:
                        self.word_pair(a, b, scope)
                    if check_zero:
                        self.needs_trap = True
                    c.unsigned_divide_word(0, 2, op == "%", wide=wide, trap=self.trap if check_zero else None)
            elif divisor := single_subtraction_divisor(node):
                self.expression(a, scope)
                c.divide_high_constant(divisor, op == "%")
            elif op in {"/", "%"} and b.kind == "num" and 0 < b.args[0] <= SMALL_DIVISOR_MAX:
                self.expression(a, scope)
                c.literal(2, b.args[0])
                self.arithmetic(op, divisor=b.args[0])
            elif b.kind == "num" and op in {"+", "-", "*", *BITWISE}:
                self.expression(a, scope)
                value = b.args[0]
                if op in BITWISE:
                    for reg, word in enumerate((value & 0xffffffff, value >> 32)):
                        if op == "&" and word == WORD_MASK:
                            continue
                        if word:
                            c.literal(2, word)
                            c.alu(BITWISE[op], reg, 2)
                        elif op == "&":
                            c.literal(reg, 0)
                elif op == "*" and value < 1 << 32:
                    c.literal(2, value)
                    c.multiply(0, 0, 2, True)
                elif not c.add_literal(0, op, value):
                    c.literal(2, value)
                    c.literal(3, value >> 32)
                    self.arithmetic(op)
            else:
                if (op in {"+", "*", "==", "!=", *BITWISE} and a.kind in {"var", "num"}
                        and b.kind not in {"var", "num", "len"}):
                    # Keep the computed operand in r0/r1 and load the simple one straight into r2/r3.
                    a, b = b, a
                self.pair(a, b, scope)
                self.arithmetic(op)
        elif kind in {"select_view", "select_tag"}:
            self.call("select", args, scope)
            return VIEW if kind == "select_view" else TAGGED
        elif kind == "call":
            self.call(*args, scope)
            fn = self.functions.get(args[0])
            if fn:
                if fn.owner_result:
                    return OWNER
                if fn.tag_result in {"str", "bytes"}:
                    return VIEW
                if fn.tag_result in VIEW_OPTIONS:
                    return OPTIONAL_VIEW
                if fn.tag_result:
                    return TAGGED
        elif kind == "alloc":
            self.expression(args[0], scope)
            c.edge(self.transfers.setdefault("alloc", object()), call=True)
            return OWNER
        elif kind == "move":
            at = scope[args[0]][0]
            self.read(at)
            c.literal(2, 0)
            c.save(2, at)  # A moved slot cannot be used again or freed.
            return OWNER
        elif kind == "option_view":
            if args:
                self.expression(args[0], scope)
            else:
                c.literal(0, 0)
                c.literal(1, WORD_MASK)
            return OPTIONAL_VIEW
        elif kind == "variant":
            wrapper, payload = args
            if payload:
                self.expression(payload[0], scope)
            else:
                c.literal(0, 0)
                c.literal(1, 0)
            c.literal(2, int(VARIANTS[wrapper][1]))
            return TAGGED
        elif kind == "len":
            view, = args
            if view.kind == "var":
                c.load(0, scope[view.args[0]][0] + 4)
            else:
                self.expression(view, scope)
                c.mov(0, 1)
            c.literal(1, 0)
        elif kind == "load" and (literal := literal_read(*args)):
            _, byte, safe = literal
            if byte is None or not safe:
                self.expression(args[1], scope)
            c.literal_lookup(args[0].args[0], 0, literal, self.guard)
        elif kind in {"load", "slice", "tail", "array_slice", "array_tail", "array_range"}:
            shift = ARRAY_SHIFTS[node.element_type] if kind.startswith("array_") else 0
            target = args[0]
            if target.kind == "var":
                view = scope[target.args[0]][0]
            else:
                self.expression(target, scope)
                view = self.slot()
                self.save(view)
            index = args[1]
            in_bounds = kind == "load" and index.kind == "var" and (view, scope[index.args[0]][0]) in self.bounds
            if in_bounds:
                c.load(0, scope[index.args[0]][0])
            else:
                self.expression(index, scope)
            if kind == "load":
                if not in_bounds:
                    c.cmpi(1, 0)
                    self.guard(NE)
                    c.load(3, view + 4)
                    c.cmp(0, 3)
                    self.guard(HS)
                c.load(2, view)
                c.emit(0x5c10)  # ldrb r0, [r2, r0]
                c.literal(1, 0)
            elif kind in {"tail", "array_tail"}:
                c.cmpi(1, 0)
                self.guard(NE)
                self.read(view, 2, 3)
                if shift:
                    c.shift_word("lsr", 1, 3, shift)
                c.cmp(0, 1 if shift else 3)
                self.guard(HI)
                if shift:
                    c.shift_word("lsl", 0, 0, shift)
                c.add(1, 3, 0, sub=True)
                c.add(0, 2, 0)
                return VIEW
            else:
                absent = object() if kind == "array_range" else None
                if absent is None:
                    c.cmpi(1, 0)
                    self.guard(NE)
                start = self.slot()
                c.save(0, start)
                if absent is not None:
                    c.save(1, start + 4)
                self.expression(args[2], scope)
                c.cmpi(1, 0)
                if absent is None:
                    self.guard(NE)
                else:
                    c.edge(absent, NE)
                    c.load(3, start + 4)
                    c.cmpi(3, 0)
                    c.edge(absent, NE)
                self.read(view, 2, 3)
                if shift:
                    c.shift_word("lsr", 3, 3, shift)
                c.cmp(0, 3)
                if absent is None:
                    self.guard(HI)
                else:
                    c.edge(absent, HI)
                c.load(3, start)
                c.cmp(0, 3)
                if absent is None:
                    self.guard(LO)
                else:
                    c.edge(absent, LO)
                if shift:
                    c.shift_word("lsl", 0, 0, shift)
                    c.shift_word("lsl", 3, 3, shift)
                c.add(1, 0, 3, sub=True)
                c.add(0, 2, 3)
                if absent is not None:
                    done = object()
                    c.edge(done)
                    c.mark(absent)
                    c.literal(0, 0)
                    c.literal(1, WORD_MASK)
                    c.mark(done)
                    return OPTIONAL_VIEW
                return VIEW
        else:
            raise H0Error(f"Thumb backend cannot lower expression {kind!r}")
        return SCALAR

    def call(self, name, args, scope):
        c = self.code
        if name in self.inlined:
            self.inline(self.inlined[name], args, scope)
        elif name in MEMORY_LOADS:
            view, index = args
            width = MEMORY_LOADS[name]
            if view.kind == "bytes" and name in ELEMENT_LOADS:
                payload, = view.args
                count = len(payload) // (2 * width)
                self.expression(index, scope)
                bound = total_index_bound(index)
                if bound is None or bound >= count:
                    c.cmpi(1, 0)
                    self.guard(NE)
                    if count < 256:
                        c.cmpi(0, count)
                    else:
                        c.literal(2, count)
                        c.cmp(0, 2)
                    self.guard(HS)
                c.shift_word("lsl", 0, 0, width.bit_length() - 1)
                c.byte_address(payload, dest=2)
                c.add(3, 2, 0)
            elif (self.checked_word_load is not None and args is self.checked_word_load[0]
                  and scope is self.checked_word_load[1]):
                c.load(3, self.checked_word_load[2])
            else:
                if view.kind == "var":
                    location = scope[view.args[0]][0]
                else:
                    self.expression(view, scope)
                    location = self.slot()
                    self.save(location)
                self.word_address(location, index, scope, width, scaled=name in ELEMENT_LOADS)
            self.memory_word(store=False, width=width)
            if name in BIG_ENDIAN_LOADS:
                swap_word_bytes(c, width)
            if width < 8:
                c.literal(1, 0)
        elif name == "select":
            test, yes, no = args
            other, done = object(), object()
            self.branch(test, other, scope)
            with self.condition_scope(test, scope, True):
                self.expression(yes, scope)
            c.edge(done)
            c.mark(other)
            with self.condition_scope(test, scope, False):
                self.expression(no, scope)
            c.mark(done)
        elif name == "rol":
            value, count = args
            if count.kind == "num":
                self.expression(value, scope)
                c.rotate_pair(0, 0, count.args[0])
            else:
                self.pair(value, count, scope, low_right=True)
                c.rotate_register(self.upper_bound(count, scope))
        elif name == "sar":
            self.pair(*args, scope, low_right=True)
            self.shift(name, self.upper_bound(args[1], scope))
        elif name in {"sdiv", "srem"}:
            if args[1].kind == "num" and not args[1].args[0]:
                self.expression(args[0], scope)
                self.guard(None)
            elif plan := signed_power_parameters(name, args):
                dividend, remainder, shift, negative = plan
                self.expression(dividend, scope)
                c.signed_power_division(remainder, shift, negative)
            elif plan := signed_word_parameters(name, args):
                (left, left_bits), (right, right_bits), remainder, risk, check_zero = plan
                self.pair(left, right, scope)
                c.sign_extend_word(0, left_bits)
                c.sign_extend_word(2, right_bits)
                if check_zero:
                    c.cmpi(2, 0)
                    self.guard(EQ)
                c.signed_divide_word(0, 2, remainder, risk)
            else:
                self.pair(*args, scope)
                self.signed_division(name)
        elif name == "clz64":
            self.expression(args[0], scope)
            c.count_leading_zeros(0, word=scalar_upper_bound(args[0]) < 1 << 32)
        elif name == "ctz64":
            self.expression(args[0], scope)
            c.count_trailing_zeros(0, word=scalar_upper_bound(args[0]) < 1 << 32)
        elif name == "pop":
            self.expression(args[0], scope)
            c.population_count(0, word=scalar_upper_bound(args[0]) < 1 << 32)
        else:
            fn = self.functions[name]
            kinds = parameter_kinds(fn)
            direct = all(arg.kind in {"var", "num"} for arg in args)
            operands = []
            if not direct:
                for arg in args:
                    ty = self.expression(arg, scope)
                    at = self.slot(ty)
                    self.save(at, ty)
                    operands.append(at)
            for index, component, word in layout(fn):
                reg = word if word < 4 else 4
                if kinds[index] == VIEW and component == 2:
                    c.literal(reg, 0)
                elif direct:
                    arg = args[index]
                    if arg.kind == "var":
                        c.load(reg, scope[arg.args[0]][0] + component * 4)
                    else:
                        c.literal(reg, arg.args[0] >> (component * 32))
                else:
                    c.load(reg, operands[index] + component * 4)
                if word >= 4:
                    c.save(reg, (word - 4) * 4)
            if fn.kind == "extern":
                c.external_call("h0_" + name)
            else:
                c.edge(self.labels[name], call=True)

    def signed_division(self, name):
        c = self.code
        sign = self.slot()
        c.mov(4, 1)
        if name == "sdiv":
            c.alu(1, 4, 3)
        c.save(4, sign)

        def negate_if_negative(low, high, sign_register):
            done = object()
            c.cmpi(sign_register, 0)
            c.edge(done, PL)
            c.alu(15, low, low)
            c.alu(15, high, high)
            c.literal(6, 0)
            c.inc(low, 1)
            c.alu(5, high, 6)
            c.mark(done)

        negate_if_negative(0, 1, 1)
        negate_if_negative(2, 3, 3)
        self.arithmetic("/" if name == "sdiv" else "%")
        c.load(4, sign)
        negate_if_negative(0, 1, 4)

    def inline(self, fn, args, scope):
        _, params, body = fn.args
        depth = self.depth
        frame = {}
        changed = {node.args[0] for node in nodes(body) if node.kind == "set"}
        for name, arg in zip(params, args):
            if arg.kind == "var" and name not in changed:
                frame[name] = scope[arg.args[0]]
            else:
                kind = self.expression(arg, scope)
                at = self.slot(kind)
                self.save(at, kind)
                frame[name] = at, kind
        exit_label, bounds, owners = self.exit, self.bounds, self.owners
        self.exit, self.bounds, self.owners = object(), set(), []
        self.block(body, frame, tail=True)
        self.code.mark(self.exit)
        self.exit, self.bounds, self.owners = exit_label, bounds, owners
        self.depth = depth

    def branch(self, test, target, scope, truth=False):
        c = self.code
        if test.kind == "un" and test.args[0] == "!":
            self.branch(test.args[1], target, scope, not truth)
        elif (width := unsigned_or_width(test)) and width[1] >= 32 and (names := or_variables(width[0])):
            _, bits, overflow = width
            c.load(0, scope[names[0]][0] + 4)
            for name in names[1:]:
                c.load(1, scope[name][0] + 4)
                c.alu(BITWISE["|"], 0, 1)
            if bits > 32:
                c.shift_word("lsr", 0, 0, bits - 32)
            c.edge(target, NE if truth == overflow else EQ)
        elif test.kind == "bin" and test.args[0] in {"&&", "||"}:
            op, left, right = test.args
            right_if = op == "&&"
            skip = object() if truth == right_if else target
            self.branch(left, skip, scope, not right_if)
            with self.condition_scope(left, scope, right_if):
                self.branch(right, target, scope, truth)
            if skip is not target:
                c.mark(skip)
        elif (predicate := zero_test(test)) and self.upper_bound(predicate[0], scope) <= WORD_MASK:
            operand, invert = predicate
            self.word_expression(operand, scope)
            c.zero_edge(0, target, nonzero=truth != invert)
        elif test.kind == "bin" and test.args[0] in COMPARE:
            op, a, b = test.args
            mark = self.depth
            if signed := signed_comparison_operands(op, a, b):
                self.pair(*signed, scope)
                first, second = (2, 0) if op in {">", "<="} else (0, 2)
                c.compare_pairs(first, second)
                c.edge(target, (LT if op in {"<", ">"} else GE) ^ int(not truth))
                self.depth = mark
                return
            immediate = b.args[0] if b.kind == "num" and b.args[0] < 256 else None
            cond = COMPARE[op] ^ int(not truth)
            if b.kind == "num" and op in {"<", ">=", ">", "<="}:
                limit = b.args[0] + (op in {">", "<="})
                if 0 < limit <= 1 << 63 and not limit & (limit - 1) and self.upper_bound(a, scope) > WORD_MASK:
                    self.expression(a, scope)
                    shift = limit.bit_length() - 1
                    if shift > 32:
                        c.shift_word("lsr", 1, 1, shift - 32)
                    elif shift == 32:
                        c.cmpi(1, 0)
                    elif shift:
                        c.emit(0xea51, (shift >> 2) << 12 | (shift & 3) << 6 | 0x10)  # orrs.w r0,r1,r0,lsr #shift
                    else:
                        c.alu(12, 0, 1)
                    c.edge(target, NE if truth == (op in {">=", ">"}) else EQ)
                    self.depth = mark
                    return
            if all(self.upper_bound(operand, scope) <= WORD_MASK for operand in (a, b)):
                if immediate is None:
                    self.word_pair(a, b, scope)
                    c.cmp(0, 2)
                else:
                    self.word_expression(a, scope)
                    c.cmpi(0, immediate)
                c.edge(target, cond)
            else:
                if immediate is None:
                    self.pair(a, b, scope)
                else:
                    self.expression(a, scope)
                c.compare(cond, target, immediate=immediate)
            self.depth = mark
        elif self.upper_bound(test, scope) <= WORD_MASK:
            self.word_expression(test, scope)
            c.zero_edge(0, target, nonzero=truth)
        else:
            self.expression(test, scope)
            c.alu(12, 0, 1)
            c.edge(target, NE if truth else EQ)

    def jump_target(self, kind, depth):
        stop, step, _ = self.loops[-1 - depth]
        return stop if kind == "break" else step

    def dispose(self):
        self.code.edge(self.transfers.setdefault("free", object()), call=True)

    def release(self, base):
        for at in reversed(self.owners[base:]):
            self.read(at)
            self.dispose()

    def return_value(self, kind, tail=False):
        if self.owners:
            depth = self.depth
            at = self.slot(kind)
            self.save(at, kind)
            self.release(0)
            self.read(at)
            if kind == TAGGED:
                self.code.load(2, at + 8)
            self.depth = depth
        if not tail:
            self.code.edge(self.exit)

    def split(self, args, scope, *, shift=0):
        source, pivot, left, right, body = args
        mark = self.depth
        c = self.code
        self.expression(pivot, scope)
        c.cmpi(1, 0)
        self.guard(NE)
        ptr = scope[source][0]
        self.read(ptr, 2, 3)
        if shift:
            c.shift_word("lsr", 1, 3, shift)
        c.cmp(0, 1 if shift else 3)
        self.guard(HI)
        if shift:
            c.shift_word("lsl", 0, 0, shift)
        lo, hi = self.slot(), self.slot()
        c.save(2, lo)
        c.save(0, lo + 4)
        c.add(2, 2, 0)
        c.add(3, 3, 0, sub=True)
        c.save(2, hi)
        c.save(3, hi + 4)
        self.block(body, scope | {left: (lo, VIEW), right: (hi, VIEW)})
        self.depth = mark
        self.bounds.clear()

    def store_offset(self, index, scope):
        if index.kind == "var":
            return scope[index.args[0]][0]
        self.expression(index, scope)
        offset = self.slot()
        self.save(offset)
        return offset

    def store_register(self, name, index, scope, offset, value, low, high):
        c = self.code
        at = scope[name][0]
        if index.kind == "var" and (at, offset) in self.bounds:
            c.load(low, offset)
        else:
            self.read(offset, low, high)
            c.cmpi(high, 0)
            self.guard(NE)
            c.load(3, at + 4)
            c.cmp(low, 3)
            self.guard(HS)
        c.load(3, at)
        c.emit(0x5418 | low << 6 | value)  # strb value, [r3, low]

    def store(self, args, scope):
        name, index, value = args
        mark = self.depth
        offset = self.store_offset(index, scope)
        self.expression(value, scope)
        self.code.mov(2, 0)
        self.store_register(name, index, scope, offset, 2, 0, 1)
        self.depth = mark

    def word_address(self, location, index, scope, width, *, scaled):
        c = self.code
        extent = self.view_extents.get(location, 0)
        if not scaled and index.kind == "num" and index.args[0] <= 255 - width:
            offset, = index.args
            if extent >= offset + width:
                c.load(3, location)
            else:
                self.read(location, 2, 3)
                c.cmpi(3, offset + width)
                self.guard(LO)
                c.mov(3, 2)
            if offset:
                c.inc(3, offset)
            return
        upper = self.upper_bound(index, scope)
        if upper <= WORD_MASK:
            self.word_expression(index, scope)
        else:
            self.expression(index, scope)
            c.cmpi(1, 0)
            self.guard(NE)
        if (upper * width if scaled else upper) + width <= extent:
            if scaled:
                c.shift_word("lsl", 0, 0, width.bit_length() - 1)
            c.load(3, location)
            c.add(3, 3, 0)
            return
        self.read(location, 2, 3)
        if scaled:
            shift = width.bit_length() - 1
            c.shift_word("lsr", 3, 3, shift)
            c.cmp(0, 3)
            self.guard(HS)
            c.shift_word("lsl", 0, 0, shift)
        else:
            if extent < width:
                c.cmpi(3, width)
                self.guard(LO)
            c.inc(3, -width)
            c.cmp(0, 3)
            self.guard(HI)
        c.add(3, 2, 0)

    def remember_view_access(self, location, index, scope, width, *, scaled):
        # Record only accesses that completed as statements on this block's path.
        if location in self.stable_views:
            offset = self.lower_bound(index, scope) * (width if scaled else 1)
            self.view_extents[location] = max(self.view_extents.get(location, 0), offset + width)

    def narrow_adjustment(self, value, scope):
        if value.kind == "bin" and value.args[0] in {"+", "-"}:
            op, left, right = immediate_on_right(value.args)
            if (left.kind == "var" and right.kind == "num" and right.args[0] <= 255
                    and self.upper_bound(value, scope) <= WORD_MASK):
                return scope[left.args[0]][0], right.args[0] if op == "+" else -right.args[0]
        return None

    def matching_word_load(self, name, index, value, scope, width, scaled):
        if value.kind == "call" and index.kind in {"var", "num"} and scope[name][1] == VIEW:
            kind, args = value.args
            if MEMORY_LOADS.get(kind) == width and (kind in ELEMENT_LOADS) == scaled:
                view, offset = args
                if (view.kind == "var" and view.args == (name,)
                        and offset.kind == index.kind and offset.args == index.args):
                    return kind, args
        return None

    def word_store_value(self, name, index, value, scope, width, scaled):
        # Both operations use the same stable descriptor and the same index.
        # Match the actual load occurrence so other loads still check bounds.
        load = value.args[1] if value.kind == "bin" else value
        match = self.matching_word_load(name, index, load, scope, width, scaled)
        c = self.code
        if match and width == 8 and value.kind == "bin" and value.args[0] == "+":
            rhs = value.args[2]
            if match[0] not in BIG_ENDIAN_LOADS and self.upper_bound(rhs, scope) <= WORD_MASK:
                adjustment = self.narrow_adjustment(rhs, scope)
                if rhs.kind in {"var", "num"} or adjustment:
                    # Word transfers preserve r3, so the checked address survives the add.
                    self.memory_word(store=False, width=width)
                    if rhs.kind == "num":
                        c.literal(2, rhs.args[0])
                    else:
                        slot, amount = adjustment if adjustment else (scope[rhs.args[0]][0], 0)
                        c.load(2, slot)
                        if amount:
                            c.inc(2, amount)
                    c.add_word_operand(0, 0, 2, sub=False, both_words=False)
                    return

        address = self.slot()
        c.save(3, address)
        checked = self.checked_word_load
        if match:
            self.checked_word_load = (match[1], scope, address)
        try:
            self.expression(value, scope)
        finally:
            self.checked_word_load = checked
        c.load(3, address)

    def store_divmod(self, args, following, scope):
        name, index, value = args
        if not (pair := stored_remainder_and_quotient(value, following)):
            return False
        numerator, constant, bias, target, quotient = pair
        if constant > SMALL_DIVISOR_MAX:
            return False

        c = self.code
        mark = self.depth
        offset = self.store_offset(index, scope)
        self.read(scope[numerator.args[0]][0])
        c.literal(2, constant)
        if self.upper_bound(numerator, scope) <= WORD_MASK:
            c.divmod_word()
        else:
            self.divide_call(constant)
        if bias:
            c.inc(4, bias)
        self.store_register(name, index, scope, offset, 4, 2, 3)
        self.depth = mark
        if target not in scope:
            scope[target] = self.slot(), SCALAR
        at = scope[target][0]
        self.bounds = {proof for proof in self.bounds if at not in proof}
        self.remember_scalar_bound(at, self.upper_bound(quotient, scope))
        self.save(at)
        return True

    def bulk(self, kind, args, scope):
        c = self.code
        mark = self.depth
        name, *operands = args
        target = scope[name][0]
        if kind == "fill":
            self.expression(operands[0], scope)
            c.emit(0xb2c2)  # uxtb r2, r0
            self.read(target)
        elif kind == "copy":
            self.expression(operands[0], scope)
            c.load(2, target + 4)
            c.cmp(1, 2)
            self.guard(NE)
            c.mov(1, 0)
            c.load(0, target)
        else:
            start, end = self.slot(), self.slot()
            for operand, slot in zip(operands[:2], (start, end)):
                self.expression(operand, scope)
                c.cmpi(1, 0)
                self.guard(NE)
                c.save(0, slot)
            self.expression(operands[2], scope)
            c.cmpi(1, 0)
            self.guard(NE)
            c.load(2, end)
            c.load(3, start)
            c.load(4, target + 4)
            c.cmp(3, 2)
            self.guard(HI)
            c.cmp(2, 4)
            self.guard(HI)
            c.cmp(0, 4)
            self.guard(HI)
            c.add(2, 2, 3, sub=True)
            c.add(4, 4, 0, sub=True)
            c.cmp(2, 4)
            self.guard(HI)
            c.load(1, target)
            c.add(0, 1, 0)
            c.add(1, 1, 3)
        c.edge(self.transfers.setdefault(kind, object()), call=True)
        self.depth = mark

    def forget_scalar_assignments(self, node, scope):
        if self.scalar_bounds:
            for stmt in nodes(node):
                if stmt.kind == "set" and stmt.args[0] in scope:
                    self.scalar_bounds.pop(scope[stmt.args[0]][0], None)

    def emit_divmod(self, first, second, scope, excluded=()):
        if not (operands := unsigned_division_operands(first, second, excluded)):
            return False
        numerator, denominator = operands
        if denominator.kind == "num":
            divisor, = denominator.args
            if not divisor or not divisor & (divisor - 1) or divisor >= 1 << 63:
                return False
        word = word_division(first, lambda value: self.upper_bound(value, scope))
        if word and word[4] and denominator.kind == "num":
            return False
        c = self.code
        depth = self.depth
        if word:
            _, _, _, check_zero, wide = word
            if wide:
                self.pair(numerator, denominator, scope)
            else:
                self.word_pair(numerator, denominator, scope)
            if check_zero:
                self.needs_trap = True
            c.divmod_word(wide=wide, trap=self.trap if check_zero else None)
            c.literal(1, 0)
        else:
            constant = denominator.args[0] if denominator.kind == "num" else None
            if constant is not None and 0 < constant <= SMALL_DIVISOR_MAX:
                self.expression(numerator, scope)
                c.literal(2, constant)
            else:
                self.pair(numerator, denominator, scope)
            self.divide_call(constant)
        self.depth = depth
        return True

    def assign_divmod(self, first, second, scope):
        if first.args[1] != "=" or second.kind != "set" or second.args[1] != "=":
            return False
        left, right = first.args[2], second.args[2]
        if not self.emit_divmod(left, right, scope, (first.args[0],)):
            return False
        upper = self.upper_bound(left, scope), self.upper_bound(right, scope)
        c = self.code
        for statement, bound in zip((first, second), upper):
            name, _, value = statement.args
            if name not in scope:
                scope[name] = self.slot(), SCALAR
            at, _ = scope[name]
            self.bounds = {proof for proof in self.bounds if at not in proof}
            low = 0 if value.args[0] == "/" else 4
            c.save(low, at)
            c.save(low + 1, at + 4)
            self.remember_scalar_bound(at, bound)
        return True

    def block(self, body, inherited, tail=False, repeated=False, proven=()):
        prefix_copy = borrowed_prefix_copy(self.fn) if body is self.fn.args[2] else None
        c = self.code
        base = self.depth
        owner_base = len(self.owners)
        before = self.bounds
        self.bounds = set(proven) if repeated else before.copy()
        scalar_before = self.scalar_bounds
        self.scalar_bounds = scalar_before.copy()
        extents_before = self.view_extents
        self.view_extents = extents_before.copy()
        scope = inherited.copy()
        skip = False
        for index, node in enumerate(body):
            if skip:
                skip = False
                continue
            kind, args = node.kind, node.args
            if prefix_copy and node is prefix_copy[0]:
                _, dest, source, limit = prefix_copy
                self.expression(limit, scope)
                c.mov(2, 0)
                c.load(0, scope[dest][0])
                c.load(1, scope[source][0])
                c.edge(self.transfers.setdefault("copy", object()), call=True)
                continue
            if kind == "set":
                if index + 1 < len(body) and self.assign_divmod(node, body[index + 1], scope):
                    skip = True
                    continue
                name, op, value = args
                if op == "=" and name in scope and value.kind == "bin":
                    operator, left, right = value.args
                    if operator in {"+", "-"} and left.kind == "var" and left.args == (name,):
                        op, value = operator + "=", right
                result = value
                if op != "=":
                    target = Node("var", (name,), node.pos)
                    result = Node("bin", (op[:-1], target, value), node.pos)
                upper = self.upper_bound(result, scope)
                if name in scope:
                    at = scope[name][0]
                    self.bounds = {proof for proof in self.bounds if at not in proof}
                    if op[:-1] in BITWISE and value.kind == "num":
                        mask = value.args[0]
                        for offset, word in ((0, mask & WORD_MASK), (4, mask >> 32)):
                            if word == (WORD_MASK if op == "&=" else 0):
                                continue
                            if not word:
                                c.literal(0, 0)
                            else:
                                c.load(0, at + offset)
                                c.literal(2, word)
                                c.alu(BITWISE[op[:-1]], 0, 2)
                            c.save(0, at + offset)
                        self.remember_scalar_bound(at, upper)
                        continue
                    if op in {"<<=", ">>="} and value.kind == "num":
                        if value.args[0] & 63:
                            self.read(at)
                            c.shift_pair(0, 0, op[:-1], value.args[0])
                            self.save(at)
                        self.remember_scalar_bound(at, upper)
                        continue
                    if op in {"+=", "-="} and value.kind == "num" and value.args[0] < 256:
                        if not value.args[0]:
                            continue
                        self.read(at)
                        c.literal(2, 0)
                        c.inc(0, value.args[0] * (1 if op == "+=" else -1))
                        c.alu(5 if op == "+=" else 6, 1, 2)
                        self.save(at)
                        self.remember_scalar_bound(at, upper)
                        continue
                shift = op in {"<<=", ">>="}
                if shift:
                    self.word_expression(value, scope)
                    ty = SCALAR
                elif (op == "=" and upper <= WORD_MASK and value.kind == "bin"
                      and value.args[0] in BYTE_OPS and immediate_on_right(value.args)[2].kind == "num"):
                    self.word_expression(value, scope)
                    c.literal(1, 0)
                    ty = SCALAR
                else:
                    ty = self.expression(value, scope)
                fresh = name not in scope
                if fresh:
                    scope[name] = self.slot(ty), ty
                at, _ = scope[name]
                if op != "=":
                    c.mov(2, 0)
                    if not shift:
                        c.mov(3, 1)
                    self.read(at)
                    if shift:
                        self.shift(op[:-1], self.upper_bound(value, scope))
                    else:
                        self.arithmetic(op[:-1], divisor=value.args[0] if value.kind == "num" else None)
                self.save(at, ty)
                if op == "=" and value.kind == "call" and (width := MEMORY_LOADS.get(value.args[0])):
                    view, offset = value.args[1]
                    if view.kind == "var":
                        self.remember_view_access(scope[view.args[0]][0], offset, scope, width,
                                                  scaled=value.args[0] in ELEMENT_LOADS)
                self.remember_scalar_bound(at, upper if ty == SCALAR else MAX)
                if fresh and ty == OWNER:
                    self.owners.append(at)
            elif kind == "ret":
                if self.literal_exit is not None and literal_return(node) == self.return_literal:
                    # Only the result is shared. Each path still releases its live owners.
                    self.release(0)
                    if body is not self.fn.args[2] or index + 1 != len(body):
                        c.edge(self.literal_exit)
                else:
                    ty = self.expression(args[0], scope)
                    self.return_value(ty, tail and index + 1 == len(body))
            elif kind == "do":
                if self.expression(args[0], scope) == OWNER:
                    self.dispose()
            elif kind in {"store", "_set_element8"}:
                if index + 1 < len(body) and self.store_divmod(args, body[index + 1], scope):
                    skip = True
                else:
                    self.store(args, scope)
            elif kind in {"split", "array_split"}:
                self.split(args, scope, shift=ARRAY_SHIFTS[node.element_type] if kind == "array_split" else 0)
                self.forget_scalar_assignments(node, scope)
            elif kind == "record_window":
                source, offset, width, row, body, checked = args
                mark = self.depth
                self.expression(offset, scope)
                if checked:
                    c.cmpi(1, 0)
                    self.guard(NE)
                self.read(scope[source][0], 2, 3)
                c.literal(1, width)
                if checked:
                    c.cmp(3, 1)
                    self.guard(LO)
                    c.add(3, 3, 1, sub=True)
                    c.cmp(0, 3)
                    self.guard(HI)
                c.add(2, 2, 0)
                slot = self.slot()
                c.save(2, slot)
                c.save(1, slot + 4)
                self.block(body, scope | {row: (slot, VIEW)})
                self.depth = mark
                self.bounds.clear()
                self.forget_scalar_assignments(node, scope)
            elif kind == "trybind":
                name, value, *failure = args
                self.expression(value, scope)
                view = node.element_type in VIEW_OPTIONS
                absent = MI if view else EQ
                c.cmpi(1 if view else 2, 0)
                if self.owners or failure:
                    success = object()
                    c.edge(success, absent ^ 1)
                    returned = self.expression(failure[0], scope) if failure else OPTIONAL_VIEW if view else TAGGED
                    self.return_value(returned)
                    c.mark(success)
                else:
                    c.edge(self.exit, absent)
                ty = VIEW if view else SCALAR
                at = self.slot(ty)
                self.save(at)
                scope[name] = (at, ty)
            elif kind == "match":
                self.match(args, scope, view=node.element_type in VIEW_OPTIONS)
                self.forget_scalar_assignments(node, scope)
            elif kind in MEMORY_STORES:
                name, index, value = args
                width = MEMORY_STORES[kind]
                scaled = kind in ELEMENT_STORES
                mark = self.depth
                location = scope[name][0]
                self.word_address(location, index, scope, width, scaled=scaled)
                if value.kind in {"var", "num"}:
                    self.expression(value, scope)
                elif adjustment := self.narrow_adjustment(value, scope):
                    slot, amount = adjustment
                    c.load(0, slot)
                    if amount:
                        c.inc(0, amount)
                    c.literal(1, 0)
                else:
                    self.word_store_value(name, index, value, scope, width, scaled)
                if kind in BIG_ENDIAN_STORES:
                    swap_word_bytes(c, width)
                self.memory_word(store=True, width=width)
                self.remember_view_access(location, index, scope, width, scaled=scaled)
                self.depth = mark
            elif kind in {"fill", "copy", "slide"}:
                self.bulk(kind, args, scope)
            elif kind in JUMPS:
                self.release(self.loops[-1 - args[0]][2])
                c.edge(self.jump_target(kind, args[0]))
            elif kind == "if":
                test, yes, no = args
                if (not no and len(yes) == 1 and yes[0].kind in JUMPS
                        and len(self.owners) == self.loops[-1 - yes[0].args[0]][2]):
                    transfer = yes[0]
                    self.branch(test, self.jump_target(transfer.kind, transfer.args[0]), scope, True)
                elif (self.literal_exit is not None and not no and len(yes) == 1
                      and not self.owners and literal_return(yes[0]) == self.return_literal):
                    self.branch(test, self.literal_exit, scope, True)
                else:
                    other, done = object(), object()
                    self.branch(test, other, scope)
                    with self.condition_scope(test, scope, True):
                        self.block(yes, scope)
                    if no and not always_returns(yes):
                        c.edge(done)
                    c.mark(other)
                    with self.condition_scope(test, scope, False):
                        self.block(no, scope, tail=tail and index + 1 == len(body))
                    c.mark(done)
                if not no and always_returns(yes) and test.kind == "bin" and test.args[0] == ">=":
                    _, index, bound = test.args
                    if index.kind == "var" and bound.kind == "len" and bound.args[0].kind == "var":
                        self.bounds.add((scope[bound.args[0].args[0]][0], scope[index.args[0]][0]))
                else:
                    self.bounds.clear()
                self.forget_scalar_assignments(node, scope)
                if always_returns(yes):
                    self.refine_scalar_bounds(test, scope, False)
                    self.forget_scalar_assignments(no, scope)
                elif always_returns(no):
                    self.refine_scalar_bounds(test, scope, True)
                    self.forget_scalar_assignments(yes, scope)
            elif kind in LOOPS:
                # A while condition may see values changed by a previous iteration.
                self.forget_scalar_assignments(node, scope)
                self.loop(kind, args, scope, body, index)
                self.bounds.clear()
            else:
                raise H0Error(f"Thumb backend cannot lower instruction {kind!r}")
        if len(self.owners) > owner_base and not always_returns(body):
            self.release(owner_base)
        del self.owners[owner_base:]
        self.depth = base
        self.bounds = before
        self.scalar_bounds = scalar_before
        self.view_extents = extents_before

    def match(self, args, scope, *, view=False):
        family, value, left, yes, right, no = args
        c = self.code
        mark = self.depth
        self.expression(value, scope)
        if family == "result":
            update = payload_update(yes, left)
            if update and update[0] in scope and update == payload_update(no, right):
                name, operator = update
                at = scope[name][0]
                if operator != "=":
                    c.mov(2, 0)
                    c.mov(3, 1)
                    self.read(at)
                    self.arithmetic(operator[:-1])
                self.save(at)
                self.bounds.clear()
                return
        elif not view and returns_option_or_zero(yes, no, left):
            # None already carries a zero payload in r0:r1.
            self.return_value(SCALAR)
            return
        otherwise, done = object(), object()
        c.cmpi(1 if view else 2, 0)
        c.edge(otherwise, MI if view else EQ)
        for success, name, body in ((True, left, yes), (False, right, no)):
            arm = scope
            if name:
                ty = VIEW if view else SCALAR
                local = self.slot(ty)
                self.save(local)
                arm = scope | {name: (local, ty)}
            self.block(body, arm)
            self.depth = mark
            if success:
                if not always_returns(yes):
                    c.edge(done)
                c.mark(otherwise)
        c.mark(done)
        self.bounds.clear()

    def repeat_invariant_update(self, end, update, scope):
        target, op, value = update
        c = self.code
        mark = self.depth
        done = object()
        word_count = self.upper_bound(end, scope) <= WORD_MASK
        word_value = self.upper_bound(value, scope) <= WORD_MASK

        if end.kind == "num":
            if not end.args[0]:
                return
        else:
            if end.kind == "var":
                count = scope[end.args[0]][0]
                if word_count:
                    c.load(0, count)
                else:
                    self.read(count)
            else:
                self.expression(end, scope)
                count = self.slot()
                if word_count:
                    c.save(0, count)
                else:
                    self.save(count)
            if word_count:
                c.zero_edge(0, done)
            else:
                c.alu(12, 0, 1)
                c.edge(done, EQ)

        self.expression(value, scope)
        if op == "^":
            if end.kind != "num":
                c.load(2, count)
                c.shift_word("lsl", 2, 2, 31)
                c.edge(done, EQ)
        else:
            if end.kind == "num":
                c.literal(2, end.args[0])
                if not word_count:
                    c.literal(3, end.args[0] >> 32)
            elif word_count:
                c.load(2, count)
            else:
                self.read(count, 2, 3)
            if word_count and word_value:
                c.emit(0xfba0, 0x0102)  # umull r0, r1, r0, r2
            elif word_value:
                c.multiply(0, 2, 0, True)
            else:
                c.multiply(0, 0, 2, word_count)

        if op != "^" or end.kind != "num" or end.args[0] & 1:
            slot = scope[target][0]
            self.read(slot, 2, 3)
            if op == "^":
                self.arithmetic(op)
            else:
                c.add(0, 2, 0, sub=op == "-")
                c.emit(0xeb43 if op == "+" else 0xeb63, 0x0101)  # adc/sbc r1, r3, r1
            self.save(slot)
        c.mark(done)
        self.depth = mark

    def loop(self, kind, args, scope, block, position):
        c = self.code
        if kind == "for" and (word := little_endian_word_read(args)):
            target, view, start = word
            self.read(scope[start][0])
            c.cmpi(1, 0)
            self.guard(NE)
            pointer = scope[view][0]
            c.load(2, pointer + 4)
            c.cmpi(2, 8)
            self.guard(LO)
            c.inc(2, -8)
            c.cmp(0, 2)
            self.guard(HI)
            c.load(3, pointer)
            c.add(3, 3, 0)
            emit_little_endian_word(c, store=False)
            at = scope[target][0]
            self.read(at, 2, 3)
            c.alu(12, 0, 2)
            c.alu(12, 1, 3)
            self.save(at)
            return
        if kind == "for" and (pair := paired_byte_reduction(args)) is not None:
            op, accum, left, right = pair
            self.expression(args[1], scope)
            c.mov(2, 0)
            c.load(0, scope[left][0])
            c.load(1, scope[right][0])
            c.edge(self.transfers.setdefault("pair_" + op, object()), call=True)
            at = scope[accum][0]
            self.read(at, 2, 3)
            self.arithmetic("+")
            self.save(at)
            return
        if kind == "for" and (update := byte_update_loop(args)) is not None:
            view, op, key = update
            mark = self.depth
            pointer = scope[view][0]
            length = pointer + 4
            if args[1].kind != "len":
                self.expression(args[1], scope)
                length = self.slot()
                c.save(0, length)
            self.expression(key, scope)
            c.emit(0xb2c2)  # uxtb r2, r0
            c.load(0, pointer)
            c.load(1, length)
            self.depth = mark
            c.edge(self.transfers.setdefault(op, object()), call=True)
            return
        reduction = byte_reduction(args) if kind == "for" else None
        if reduction:
            accumulator, view = reduction
            self.read(scope[view][0])
            c.edge(self.transfers.setdefault("sum", object()), call=True)
            at = scope[accumulator][0]
            self.read(at, 2, 3)
            self.arithmetic("+")
            self.save(at)
            return
        if kind == "for" and self.opt != "size":
            scalars = {name for name, (_, ty) in scope.items() if ty == SCALAR}
            if reduction := byte_xor_reduction(args, scope, scalars, block, position, minimum=4):
                target, view = reduction
                self.reduce_byte_xor(scope[target][0], scope[view][0], args[1], scope)
                return
            if extremum := byte_extremum_reduction(args, scalars, block, position):
                target, view, maximum, cap = extremum
                self.reduce_byte_extremum(scope[target][0], scope[view][0], maximum, args[1], scope, cap)
                return
            for width in (8, 16, 32):
                if filtered := masked_element_reduction(args, scalars, width, block, position):
                    target, view, predicate, key, count, _, _ = filtered
                    self.reduce_masked_elements(scope[target][0], scope[view][0], predicate, key, count, args[1], scope, width // 8)
                    return
        if kind == "for" and self.square_sum(args, scope):
            return
        if kind == "for" and self.opt != "size" and (weighted := indexed_byte_product(args, scope)) is not None:
            target, view = weighted
            self.sum_indexed_bytes(scope[target][0], scope[view][0])
            return
        if kind == "for" and self.opt != "size" and self.map_bytes(args, scope):
            return
        if kind == "for":
            index, end, body = args
            scalars = {local for local, (_, ty) in scope.items() if ty == SCALAR}
            if target := counted_index_sum(index, body, scalars):
                self.expression(end, scope)
                c.index_sum()
                slot = scope[target][0]
                self.read(slot, 2, 3)
                self.arithmetic("+")
                self.save(slot)
                return
            if update := invariant_scalar_update(index, body, scalars):
                self.repeat_invariant_update(end, update, scope)
                return
            if self.opt != "size" and (search := byte_predicate_loop(args, scope, scalar_keys=scalars)):
                view, predicate, reverse = search
                value, equal, result = predicate
                key = scope[value][0] if isinstance(value, str) else None
                self.byte_predicate(scope[view][0], value, equal, result, reverse=reverse, key=key)
                return
            if self.opt != "size" and end.kind == "len" and end.args[0].kind == "var" and len(body) == 1:
                view, = end.args[0].args
                pattern = byte_rotate_xor_pattern(body[0], view, index, scalars)
                if pattern is not None:
                    target, count, key = pattern
                    self.byte_rotate_xor(scope[view][0], scope[target][0], count, key, scope)
                    return
        scan = byte_scan(*args, scope) if kind == "while" else None
        if scan:
            self.scan_bytes(scan, scope)
            return
        mark = self.depth
        head, step, stop = object(), object(), object()
        self.loops.append((stop, step, len(self.owners)))
        if kind == "for":
            name, limit, body = args
            loop_nodes = tuple(nodes(body))
            writes = {node.args[0] for node in loop_nodes if node.kind == "set"}
            views = loop_length_views(limit)
            upper = self.upper_bound(limit, scope)
            if limit.kind == "len" or views:
                upper = min(upper, WORD_MASK)
            word = upper <= WORD_MASK
            may_be_empty = limit.kind != "num" or not limit.args[0]
            if name not in writes and not any(node.kind == "var" and node.args == (name,) for node in loop_nodes):
                counter = self.slot()
                self.expression(limit, scope)
                c.save(0, counter)
                if not word:
                    c.save(1, counter + 4)
                if may_be_empty:
                    if word:
                        c.zero_edge(0, stop)
                    else:
                        c.alu(12, 0, 1)  # orrs: test both halves of remaining count
                        c.edge(stop, EQ)
                c.mark(head)
                self.block(body, scope, repeated=True)
                c.mark(step)
                c.load(0, counter)
                if word:
                    c.inc(0, -1)
                    c.save(0, counter)
                else:
                    c.load(1, counter + 4)
                    c.add_literal(0, "-", 1)
                    self.save(counter)
                    c.alu(12, 0, 1)
                c.edge(head, NE)
            else:
                bound, counter = self.slot(), self.slot()
                local = self.slot() if name in writes else counter
                self.expression(limit, scope)
                if word:
                    c.save(0, bound)
                    if may_be_empty:
                        c.zero_edge(0, stop)
                else:
                    self.save(bound)
                    if may_be_empty:
                        c.alu(12, 0, 1)
                        c.edge(stop, EQ)
                c.literal(0, 0)
                c.literal(1, 0)
                self.save(counter)
                c.mark(head)
                if local != counter:
                    if word:
                        c.literal(1, 0)
                    self.save(local)
                proven = () if local != counter else tuple(
                    (scope[view][0], local) for view in views if view not in writes)
                if word:
                    self.remember_scalar_bound(local, max(0, upper - 1))
                self.block(body, scope | {name: (local, SCALAR)}, repeated=True, proven=proven)
                if word:
                    self.scalar_bounds.pop(local, None)
                c.mark(step)
                if word:
                    c.load(0, counter)
                    c.inc(0, 1)
                    c.save(0, counter)
                    c.load(2, bound)
                    c.cmp(0, 2)
                    c.edge(head, LO)
                else:
                    self.read(counter)
                    c.add_literal(0, "+", 1)
                    self.save(counter)
                    self.read(bound, 2, 3)
                    c.compare(LO, head)
        elif kind == "repeat":
            test, body = args
            c.mark(head)
            self.block(body, scope, repeated=True)
            c.mark(step)
            self.branch(test, head, scope, True)
        else:
            test, body = args
            if proof := checked_countdown(block[position - 1] if position else None, test, body):
                view, count = proof
                counter = scope[count][0]
                bound = (scope[view][0], counter)
                # The accepted guard bounds the counter by the 32-bit view length.
                c.load(0, counter)
                c.zero_edge(0, stop)
                c.mark(head)
                c.inc(0, -1)
                c.save(0, counter)
                self.block(body[1:], scope, repeated=True, proven=(bound,))
                c.mark(step)
                c.load(0, counter)
                c.zero_edge(0, head, nonzero=True)
            else:
                c.mark(head)
                c.mark(step)
                if test.kind != "num" or not test.args[0]:
                    self.branch(test, stop, scope)
                with self.condition_scope(test, scope, True):
                    self.block(body, scope, repeated=True)
                c.edge(head)
        c.mark(stop)
        self.loops.pop()
        self.depth = mark

    def byte_predicate(self, view, value, equal, result, *, reverse=False, key=None):
        """Use packed saturating subtraction to detect matching bytes."""
        c = self.code
        peel, aligned, group, remainder, word, tail, step, found, done, word_hit = (object() for _ in range(10))
        position = result is None
        nonzero_key = key is not None or value != 0
        direction = -1 if reverse else 1

        def load_byte():
            if reverse:
                c.emit(0xf812, 0x0c01)  # ldrb r0, [r2, #-1]
            else:
                c.emit(0x7810)  # ldrb r0, [r2]

        def compare_key():
            if key is not None:
                c.cmp(0, 6)
            else:
                c.cmpi(0, value)
            c.edge(found, EQ if equal else NE)

        def test_byte():
            if position:
                load_byte()
            else:
                c.emit(0xf812, 0x0b01)  # ldrb r0, [r2], #1
            compare_key()
            if position:
                c.inc(2, direction)
            c.inc(3, -1)

        def load_matches(offset, register):
            if reverse:
                c.emit(0xf852, register << 12 | 0x0c00 | (offset + 4))
            else:
                c.emit(0x6810 | (offset // 4) << 6 | register)  # ldr register, [r2, #offset]
            if nonzero_key:
                c.alu(1, register, 4)
            if equal:
                # Saturating 1 - x is 1 only for a zero lane after XOR.
                c.emit(0xfac5, 0xf050 | register << 8 | register)  # uqsub8 register, r5, register

        self.read(view, 2, 3)
        if reverse:
            c.add(2, 2, 3)
        if key is not None:
            c.cmpi(3, 0)
            c.edge(done, EQ)
            self.read(key, 6, 0)
            c.shift_word("lsr", 1, 6, 8)
            c.alu(12, 1, 0)  # either word contains bits above the low byte
            c.edge(done if equal else found, NE)
        c.cmpi(3, 4)
        c.edge(tail, LO)
        c.mark(peel)
        c.emit(30 << 6 | 2 << 3)  # lsls r0, r2, #30
        c.edge(aligned, EQ)
        test_byte()
        c.edge(peel, NE)
        c.edge(done)
        c.mark(aligned)
        c.cmpi(3, 4)
        c.edge(tail, LO)
        load_byte()
        compare_key()
        if key is not None:
            c.emit(0xf04f, 0x3401)  # mov.w r4, #0x01010101
            c.alu(13, 4, 6)  # repeat the low byte in each lane
        elif value:
            c.emit(0xf04f, 0x3400 | value)  # mov.w r4, #byte repeated in all lanes
        if equal:
            c.emit(0xf04f, 0x3501)  # mov.w r5, #0x01010101
        c.inc(3, -16)
        c.edge(remainder, MI)
        c.mark(group)
        load_matches(0, 1)
        for offset in (4, 8, 12):
            load_matches(offset, 0)
            c.alu(12, 1, 0)
        c.edge(remainder if position else found, NE)
        c.inc(2, direction * 16)
        c.inc(3, -16)
        c.edge(group, PL)
        c.mark(remainder)
        c.inc(3, 16)
        c.cmpi(3, 4)
        c.edge(tail, LO)
        c.mark(word)
        load_matches(0, 0)
        c.cmpi(0, 0)
        c.edge(word_hit if position else found, NE)
        c.inc(2, direction * 4)
        c.inc(3, -4)
        c.cmpi(3, 4)
        c.edge(word, HS)
        c.mark(tail)
        c.cmpi(3, 0)
        c.edge(done, EQ)
        c.mark(step)
        test_byte()
        c.edge(step, NE)
        c.edge(done)
        if position:
            c.mark(word_hit)
            if not reverse:
                c.emit(0xfa90, 0xf0a0)  # rbit r0, r0
            c.emit(0xfab0, 0xf080, 0x08c0)  # clz r0, r0; lsrs r0, #3
            c.add(2, 2, 0, sub=reverse)
        c.mark(found)
        if position:
            c.load(0, view)
            c.add(0, 2, 0, sub=True)
            if reverse:
                c.inc(0, -1)
            c.literal(1, 0)
            c.literal(2, 1)
            self.return_value(TAGGED)
        else:
            c.literal(0, result)
            c.literal(1, 0)
            self.return_value(SCALAR)
        c.mark(done)

    def byte_rotate_xor(self, view, target, count, key, scope):
        """Reduce each eight-byte group with shifted XORs on the two state words."""
        c = self.code
        batch, tail, step, done = (object() for _ in range(4))

        def bitwise(op, dest, source, distance, *, right=False):
            if not distance:
                c.alu(1 if op == 0xea80 else 12, dest, source)
                return
            c.emit(op | dest, (distance >> 2) << 12 | dest << 8 | (distance & 3) << 6 |
                   (0x10 if right else 0) | source)

        def rotate(distance):
            distance &= 63
            if distance >= 32:
                c.mov(4, 0)
                c.mov(0, 1)
                c.mov(1, 4)
                distance -= 32
            if distance:
                c.mov(4, 0)
                c.emit(distance << 6)  # lsls r0, r0, #distance
                bitwise(0xea40, 0, 1, 32 - distance, right=True)
                c.emit(distance << 6 | 9)  # lsls r1, r1, #distance
                bitwise(0xea40, 1, 4, 32 - distance, right=True)

        def load_key():
            if key.kind == "num":
                value, = key.args
                c.literal(5, value)
                c.literal(6, value >> 32)
            else:
                self.read(scope[key.args[0]][0], 5, 6)

        self.read(view, 2, 3)
        self.read(target)
        c.inc(3, -8)
        c.edge(tail, MI)
        batch_key = key is not None and count % 16 != 0
        if batch_key:
            load_key()
            for stride in (1, 2, 4):
                c.mov(0, 5)
                c.mov(1, 6)
                rotate(count * stride)
                c.alu(1, 5, 0)
                c.alu(1, 6, 1)
            self.read(target)
        c.mark(batch)
        rotate(count * 8)
        if batch_key:
            c.alu(1, 0, 5)
            c.alu(1, 1, 6)
        for offset in range(8):
            c.emit(0x7814 | offset << 6)  # ldrb r4, [r2, #offset]
            distance = ((7 - offset) * count) & 63
            word, bit = divmod(distance, 32)
            bitwise(0xea80, word, 4, bit)
            if bit > 24:
                bitwise(0xea80, word ^ 1, 4, 32 - bit, right=True)
        c.inc(2, 8)
        c.inc(3, -8)
        c.edge(batch, PL)
        c.mark(tail)
        c.inc(3, 8)
        c.edge(done, EQ)
        if key is not None:
            load_key()
        c.mark(step)
        rotate(count)
        c.emit(0xf812, 0x4b01)  # ldrb r4, [r2], #1
        c.alu(1, 0, 4)
        if key is not None:
            c.alu(1, 0, 5)
            c.alu(1, 1, 6)
        c.inc(3, -1)
        c.edge(step, NE)
        c.mark(done)
        self.save(target)

    def scan_bytes(self, scan, scope):
        index, view, total, limit, guards = scan
        index, view, total, limit = (scope[name][0] for name in (index, view, total, limit))
        c = self.code
        head, finish, done = object(), object(), object()
        self.read(index, 4, 5)
        c.cmpi(5, 0)
        c.edge(done, NE)
        self.read(view, 2, 3)
        c.cmp(4, 3)
        c.edge(done, HS)
        c.add(3, 2, 3)
        c.add(2, 2, 4)
        self.read(total)
        self.read(limit, 5, 6)
        c.mark(head)
        c.cmp(2, 3)
        c.edge(finish, HS)
        c.emit(0xf812, 0x4b01)  # ldrb r4, [r2], #1
        for jump, value in guards:
            c.cmpi(4, value)
            c.edge(finish if jump == "break" else head, EQ)
        c.add(0, 0, 4)
        c.emit(0xf141, 0x0100)  # adc r1, r1, #0
        c.cmp(1, 6)
        c.edge(head, LO)
        c.edge(finish, HI)
        c.cmp(0, 5)
        c.edge(head, LO)
        c.mark(finish)
        self.save(total)
        c.load(4, view)
        c.add(2, 2, 4, sub=True)
        c.save(2, index)
        c.literal(3, 0)
        c.save(3, index + 4)
        c.mark(done)

    def map_bytes(self, args, scope):
        index, limit, body = args
        if len(body) != 1 or body[0].kind != "store" or limit.kind != "len" or limit.args[0].kind != "var":
            return False
        name, offset, value = body[0].args
        if limit.args[0].args != (name,) or offset.kind != "var" or offset.args != (index,):
            return False
        plan = byte_expression(value, index, scope)
        if plan is None:
            return False
        instructions, result, captures, varying = plan
        c = self.code
        at = scope[name][0]
        for captured, register in captures.items():
            c.load(register, scope[captured][0])
        if not varying:
            c.extend(instructions)
            c.emit(0xb2c2 | result << 3)  # uxtb r2, result
            self.read(at)
            c.edge(self.transfers.setdefault("fill", object()), call=True)
            return True
        head, done = object(), object()
        self.read(at, 4, 5)
        c.cmpi(5, 0)
        c.edge(done, EQ)
        c.literal(6, 0)
        c.mark(head)
        c.extend(instructions)
        c.emit(0x5400 | 6 << 6 | 4 << 3 | result)  # strb result, [r4, r6]
        c.inc(6, 1)
        c.cmp(6, 5)
        c.edge(head, NE)
        c.mark(done)
        return True

    def square_sum(self, args, scope):
        index, limit, body = args
        name = square_sum_accumulator(index, body)
        if name not in scope:
            return False
        self.expression(limit, scope)
        self.code.square_sum()
        at, _ = scope[name]
        self.read(at, 2, 3)
        self.arithmetic("+")
        self.save(at)
        return True

    def reduce_byte_xor(self, at, view, end, scope):
        c = self.code
        peel, aligned, words, tail, scalar, done = (object() for _ in range(6))
        self.expression(end, scope)
        c.mov(1, 0)
        c.load(0, view)
        c.literal(2, 0)
        c.cmpi(1, 4)
        c.edge(tail, LO)
        c.mark(peel)
        c.literal(3, 3)
        c.alu(8, 0, 3)  # tst r0, r3
        c.edge(aligned, EQ)
        c.emit(0xf810, 0x3b01)  # ldrb r3, [r0], #1
        c.alu(1, 2, 3)
        c.inc(1, -1)
        c.edge(peel)
        c.mark(aligned)
        c.cmpi(1, 4)
        c.edge(tail, LO)
        c.mark(words)
        c.emit(0xf850, 0x3b04)  # ldr r3, [r0], #4
        c.alu(1, 2, 3)
        c.inc(1, -4)
        c.cmpi(1, 4)
        c.edge(words, HS)
        for shift in (16, 8):
            c.shift_word("lsr", 3, 2, shift)
            c.alu(1, 2, 3)
        c.emit(0xb2d2)  # uxtb r2, r2
        c.mark(tail)
        c.zero_edge(1, done)
        c.mark(scalar)
        c.emit(0xf810, 0x3b01)
        c.alu(1, 2, 3)
        c.inc(1, -1)
        c.edge(scalar, NE)
        c.mark(done)
        self.read(at)
        c.alu(1, 0, 2)
        self.save(at)

    def reduce_byte_extremum(self, at, view, maximum, end, scope, cap):
        c = self.code
        head, advance, update, store, done = (object() for _ in range(5))
        if end.kind == "len":
            c.load(3, view + 4)
        else:
            self.expression(end, scope)
            c.mov(3, 0)
        c.zero_edge(3, done)
        self.read(at)
        terminal = 255 if maximum else 0
        if maximum:
            c.zero_edge(1, done, nonzero=True)
            c.cmpi(0, 255)
            c.edge(done, HS)
        else:
            # A nonempty byte prefix can only yield a minimum <= 255.
            c.cmpi(1, 0)
            c.emit(0xbf08 | NE << 4)  # IT NE
            c.literal(0, 255)
            c.zero_edge(0, done)
            c.literal(1, 0)
        c.load(2, view)
        if cap >= 16:
            scalar, peel, aligned, vector, saturated = (object() for _ in range(5))
            c.cmpi(3, 16)
            c.edge(scalar, LO)
            c.shift_word("lsl", 4, 2, 30)
            c.edge(aligned, EQ)
            c.mark(peel)
            c.emit(0xf812, 0x4b01)  # ldrb r4, [r2], #1
            c.cmp(4, 0)
            c.emit(0xbf08 | (HI if maximum else LO) << 4)
            c.mov(0, 4)
            c.cmpi(4, terminal)
            c.edge(store, EQ)
            c.inc(3, -1)
            c.shift_word("lsl", 4, 2, 30)
            c.edge(peel, NE)
            c.mark(aligned)
            if not maximum:
                c.cmpi(0, 255)
                c.emit(0xbf08 | HI << 4)
                c.literal(0, 255)
            c.add(3, 2, 3)
            c.shift_word("lsr", 1, 3, 2)
            c.shift_word("lsl", 1, 1, 2)  # End of full words.
            c.emit(0xea40, 0x2500, 0xea45, 0x4505)  # Broadcast r0 into byte lanes.
            c.literal(6, 0xfefefefe if maximum else 0x01010101)

            def merge_word():
                c.emit(0xfac5, 0xfc44)  # usub8 ip, r5, r4
                left, right = (5, 4) if maximum else (4, 5)
                c.emit(0xfaa0 | left, 0xf580 | right)  # sel r5, left, right

            c.mark(vector)
            c.emit(0xf852, 0x4b04)  # ldr r4, [r2], #4
            merge_word()
            # A nonzero saturated difference identifies a 255 or 0 lane.
            left, right = (5, 6) if maximum else (6, 5)
            c.emit(0xfac0 | left, 0xf450 | right)  # uqsub8 r4, left, right
            c.zero_edge(4, saturated, nonzero=True)
            c.cmp(2, 1)
            c.edge(vector, NE)
            for shift in (16, 8):
                c.shift_word("lsr", 4, 5, shift)
                merge_word()
            c.emit(0xb2e8)  # uxtb r0, r5
            c.literal(1, 0)
            c.cmp(2, 3)
            c.edge(store, EQ)
            c.edge(head)
            c.mark(saturated)
            c.literal(0, terminal)
            c.literal(1, 0)
            c.edge(store)
            c.mark(scalar)
        c.add(3, 2, 3)
        c.mark(head)
        c.emit(0xf812, 0x4b01)  # ldrb r4, [r2], #1
        c.cmp(4, 0)
        c.edge(update, HI if maximum else LO)
        c.mark(advance)
        c.cmp(2, 3)
        c.edge(head, NE)
        c.mark(store)
        self.save(at)
        c.edge(done)
        c.mark(update)
        c.mov(0, 4)
        c.cmpi(4, terminal)
        c.edge(store, EQ)
        c.edge(advance)
        c.mark(done)

    def reduce_masked_elements(self, at, view, predicate, key, count, end, scope, step):
        c = self.code
        store, done = object(), object()
        if end.kind == "len":
            c.load(3, view + 4)
        else:
            self.expression(end, scope)
            c.mov(3, 0)
        c.zero_edge(3, done)
        c.load(2, view)
        if key.kind == "var":
            self.read(scope[key.args[0]][0], 4, 5)
            if step < 4:
                c.literal(6, 1 << (step * 8))
                c.cmpi(5, 0)
                c.emit(0xbf08 | NE << 4)  # IT NE
                c.mov(4, 6)
        elif step < 4:
            c.literal(4, min(key.args[0], 1 << (step * 8)))
        else:
            c.literal(4, key.args[0] & WORD_MASK)
            c.literal(5, key.args[0] >> 32)
        c.literal(6, 0)
        self.read(at)
        condition = COMPARE[predicate]
        all_if_wide = step == 4 and predicate in {"<", "<=", "!="}
        if step == 4:
            if not all_if_wide:
                c.cmpi(5, 0)
                c.edge(done, NE)
            elif count:
                in_range = object()
                c.zero_edge(5, in_range)
                c.add(0, 0, 3)
                c.alu(5, 1, 6)
                c.edge(store)
                c.mark(in_range)
            else:
                # For a key above u32, a failed low-word comparison must
                # preserve the lane for <, <= and !=.
                c.mov(12, 6)
                c.literal(6, WORD_MASK)
                c.cmpi(5, 0)
                c.emit(0xbf08 | NE << 4)
                c.mov(12, 6)
                c.literal(6, 0)

        def loop(head, *, unaligned=False):
            c.mark(head)
            if step == 1 or unaligned:
                c.emit(0x7815)  # ldrb r5, [r2]
                if unaligned:
                    for offset in range(1, step):
                        c.emit(0x7816 | offset << 6)  # ldrb r6, [r2, #offset]
                        c.emit(0xea45, offset << 13 | 0x0506)  # orr.w r5, r5, r6, lsl #(8*offset)
                    c.literal(6, 0)
            else:
                c.emit(0x8815 if step == 2 else 0x6815)  # ldrh / ldr r5, [r2]
            c.cmp(5, 4)
            if count:
                c.emit(0xbf04 | (condition << 4) | (((condition ^ 1) & 1) << 3))  # ITE condition
                c.literal(5, 1)
                c.mov(5, 6)
            else:
                c.emit(0xbf08 | ((condition ^ 1) << 4))
                if all_if_wide:
                    c.emit(0xea05, 0x050c)  # and.w r5, r5, r12
                else:
                    c.mov(5, 6)
            c.add(0, 0, 5)
            c.alu(5, 1, 6)
            c.inc(2, step)
            c.inc(3, -1)
            c.edge(head, NE)

        if step > 1:
            unaligned = object()
            c.shift_word("lsl", 5, 2, 32 - (step.bit_length() - 1))
            c.edge(unaligned, NE)
            loop(object())
            c.edge(store)
            loop(unaligned, unaligned=True)
        else:
            loop(object())
        c.mark(store)
        self.save(at)
        c.mark(done)

    def sum_indexed_bytes(self, at, view):
        c = self.code
        head, done = object(), object()
        c.load(3, view + 4)
        c.zero_edge(3, done)
        c.load(2, view)
        self.read(at)
        c.literal(4, 0)
        c.mark(head)
        c.emit(0x5d15)          # ldrb r5, [r2, r4]
        c.emit(0xfbe4, 0x0105)  # umlal r0, r1, r4, r5
        c.inc(4, 1)
        c.cmp(4, 3)
        c.edge(head, LO)
        self.save(at)
        c.mark(done)

    def compile(self, output):
        name, params, body = self.fn.args
        kinds = parameter_kinds(self.fn)
        scope = {param: (self.slot(ty), ty) for param, ty in zip(params, kinds)}
        reassigned = {node.args[0] for node in nodes(body) if node.kind == "set"}
        self.stable_views = {at for param, (at, kind) in scope.items() if kind == VIEW and param not in reassigned}
        self.owners = [scope[params[i]][0] for i in self.fn.owner_params]
        self.block(body, scope, tail=True)
        frame = (self.peak + 7) & -8
        saved = 16
        if frame + saved > 1024:
            raise H0Error(f"Thumb stack frame for {name!r} exceeds 1024 bytes")
        self.frame_bytes = frame + saved + self.code.sp_max
        output.mark(self.labels[name])
        output.emit(0xb570)  # push {r4-r6, lr}
        single_view = kinds == (VIEW,)
        if single_view:
            output.emit(0xea53, 0x71d2)  # orrs.w r1, r3, r2, lsr #31
            output.edge(self.trap, NE)
            guard_view_words(output, 0, 2, 1, self.trap, length_checked=True)
            self.needs_trap = True
            output.allocate_view_frame(frame, scope[params[0]][0])
        else:
            output.stack(-frame)
        for i, part, word in (() if single_view else layout(self.fn)):
            reg = word if word < 4 else 4
            if word >= 4:
                output.load(reg, frame + saved + (word - 4) * 4)
            if kinds[i] == VIEW and part == 2:
                output.cmpi(reg, 0)
                output.edge(self.trap, NE)
                self.needs_trap = True
            else:
                output.save(reg, scope[params[i]][0] + part * 4)
        for at, ty in scope.values():
            if not single_view and ty in {VIEW, OPTIONAL_VIEW}:
                output.load(1, at + 4)
                if ty == OPTIONAL_VIEW:
                    absent = object()
                    output.literal(2, WORD_MASK)
                    output.cmp(1, 2)
                    output.edge(absent, EQ)
                guard_view_words(output, 0, 1, 2, self.trap, pointer_slot=at)
                if ty == OPTIONAL_VIEW:
                    output.mark(absent)
        views = [i for i, kind in enumerate(kinds) if kind in {VIEW, OPTIONAL_VIEW}]
        for at, i in enumerate(views):
            for j in views[at + 1:]:
                if i not in self.fn.mut_params and j not in self.fn.mut_params:
                    continue
                skip = object()
                first, _ = scope[params[i]]
                second, _ = scope[params[j]]
                output.load(1, first + 4)
                output.cmpi(1, 0)
                output.edge(skip, EQ)
                if kinds[i] == OPTIONAL_VIEW:
                    output.edge(skip, MI)
                output.load(3, second + 4)
                output.cmpi(3, 0)
                output.edge(skip, EQ)
                if kinds[j] == OPTIONAL_VIEW:
                    output.edge(skip, MI)
                output.load(0, first)
                output.load(2, second)
                output.add(1, 0, 1)
                output.add(3, 2, 3)
                output.cmp(2, 1)
                output.edge(skip, HS)
                output.cmp(0, 3)
                output.edge(self.trap, LO)
                output.mark(skip)
        output.extend(self.code)
        if self.literal_exit is not None:
            output.mark(self.literal_exit)
            output.literal(0, self.return_literal & WORD_MASK)
            output.literal(1, self.return_literal >> 32)
        output.mark(self.exit)
        output.stack(frame)
        output.emit(0xbd70)  # pop {r4-r6, pc}


def divide_u64(c, entry, trap):
    """Unsigned quotient in r0:r1 and remainder in r4:r5."""
    c.mark(entry)
    word_divisor = object()
    software, small, head, subtract, step, last = (object() for _ in range(6))
    c.mov(4, 2)
    c.alu(12, 4, 3)
    c.edge(trap, EQ)
    c.mov(4, 1)
    c.alu(12, 4, 3)
    c.edge(software, NE)
    c.divmod_word()
    c.emit(0x4770)  # bx lr
    c.mark(software)
    c.cmpi(3, 0)
    c.edge(word_divisor, EQ)

    # A two-word divisor yields at most one word of quotient.
    c.compare(LO, small)
    c.emit(0xfab3, 0xf683, 0xfab1, 0xf481)  # clz r6,r3; clz r4,r1
    c.add(6, 6, 4, sub=True)  # Difference in leading zeros.
    c.mov(4, 2)
    c.literal(5, 32)
    c.add(5, 5, 6, sub=True)
    c.alu(3, 4, 5)
    c.alu(2, 3, 6)
    c.alu(12, 3, 4)
    c.alu(2, 2, 6)
    c.literal(4, 0)
    c.mark(head)
    c.emit(0x0064)  # lsls r4, r4, #1
    c.cmp(1, 3)
    c.edge(subtract, HI)
    c.edge(step, LO)
    c.cmp(0, 2)
    c.edge(step, LO)
    c.mark(subtract)
    c.add(0, 0, 2, sub=True)
    c.alu(6, 1, 3)
    c.inc(4, 1)
    c.mark(step)
    c.inc(6, -1)
    c.edge(last, LO)
    c.emit(0x0852, 0xea42, 0x72c3, 0x085b)  # lsrs r2,#1; orr.w r2,r2,r3,lsl #31; lsrs r3,#1
    c.edge(head)
    c.mark(last)
    c.mov(5, 1)
    c.mov(2, 4)
    c.mov(4, 0)
    c.mov(0, 2)
    c.literal(1, 0)
    c.emit(0x4770)
    c.mark(small)
    c.mov(4, 0)
    c.mov(5, 1)
    c.literal(0, 0)
    c.literal(1, 0)
    c.emit(0x4770)
    divide_by_word(c, word_divisor)


def divide_by_small_constant(c, entry):
    """Divide by r2 (1..65536), preserving it. Return quotient r0:r1 and remainder r4:r5."""
    c.mark(entry)
    narrow = object()
    c.zero_edge(1, narrow)
    c.emit(0xfbb1, 0xf5f2)  # udiv r5, r1, r2
    c.emit(0xfb05, 0x1412)  # mls r4, r5, r2, r1
    # The previous remainder fits in 16 bits, so both remaining limbs
    # can use a single hardware word division.
    c.shift_word("lsr", 3, 0, 16)
    c.emit(0xea43, 0x4304)  # orr.w r3, r3, r4, lsl #16
    c.emit(0xfbb3, 0xf6f2)  # udiv r6, r3, r2
    c.emit(0xfb06, 0x3412)  # mls r4, r6, r2, r3
    c.emit(0xb280)          # uxth r0, r0
    c.emit(0xea40, 0x4304)  # orr.w r3, r0, r4, lsl #16
    c.emit(0xfbb3, 0xf0f2)  # udiv r0, r3, r2
    c.emit(0xfb00, 0x3412)  # mls r4, r0, r2, r3
    c.emit(0xea40, 0x4006)  # orr.w r0, r0, r6, lsl #16
    c.mov(1, 5)
    c.literal(5, 0)
    c.emit(0x4770)          # bx lr
    c.mark(narrow)
    c.divmod_word()
    c.emit(0x4770)          # bx lr


def divide_by_word(c, entry):
    """Divide a two-word dividend by a nonzero 32-bit divisor."""
    digit, check, adjust, accept = (object() for _ in range(4))
    c.mark(entry)
    c.emit(0xe92d, 0x0780)  # push.w {r7-r10}
    c.emit(0xfbb1, 0xf5f2)  # udiv r5, r1, r2
    c.emit(0xfb05, 0x1412)  # mls r4, r5, r2, r1
    c.mov(1, 5)             # High quotient word.
    # Normalize so the high 16-bit digit of the divisor is at least 2**15.
    # r4:r0 = shifted dividend remainder, r2 = shifted divisor, r3 = shift.
    c.emit(0xfab2, 0xf382)  # clz r3, r2
    c.emit(0xf1c3, 0x0520)  # rsb.w r5, r3, #32
    c.emit(0xfa20, 0xf505)  # lsr.w r5, r0, r5 (including shift by 32)
    c.alu(2, 4, 3)
    c.alu(12, 4, 5)
    c.alu(2, 0, 3)
    c.alu(2, 2, 3)
    c.emit(0x0c15, 0xb296)  # lsrs r5, r2, #16; uxth r6, r2
    c.emit(0xf04f, 0x0a02)  # mov.w r10, #2
    c.mark(digit)
    c.emit(0xea4f, 0x4910)  # lsr.w r9, r0, #16 (next input digit)
    c.emit(0xfbb4, 0xf7f5)  # udiv r7, r4, r5 (estimated quotient digit)
    c.emit(0xfb07, 0x4815)  # mls r8, r7, r5, r4 (estimated remainder)
    c.mark(check)
    # Fit the estimate in one digit and ensure qhat*v_low <= rhat*2**16 + input_digit.
    c.emit(0xf5b7, 0x3f80)  # cmp.w r7, #65536
    c.edge(adjust, HS)
    c.emit(0xfb07, 0xfc06)  # mul.w r12, r7, r6
    c.emit(0xea49, 0x4808)  # orr.w r8, r9, r8, lsl #16
    c.emit(0x45c4)          # cmp r12, r8
    c.edge(accept, LS)
    c.emit(0xea4f, 0x4818)  # lsr.w r8, r8, #16
    c.mark(adjust)
    c.inc(7, -1)
    c.emit(0x44a8)          # add r8, r5
    c.emit(0xf5b8, 0x3f80)  # cmp.w r8, #65536 (larger remainder always passes)
    c.edge(check, LO)
    c.mark(accept)
    # The corrected remainder fits in one word. The low word of the
    # subtraction is sufficient even when the shifted input needs 48 bits.
    c.emit(0xea49, 0x4404)  # orr.w r4, r9, r4, lsl #16
    c.emit(0xfb07, 0x4412)  # mls r4, r7, r2, r4
    c.emit(0x0400)          # lsls r0, r0, #16
    c.alu(12, 0, 7)
    c.emit(0xf1ba, 0x0a01)  # subs.w r10, r10, #1
    c.edge(digit, NE)
    c.alu(3, 4, 3)          # Undo normalization.
    c.literal(5, 0)
    c.emit(0xe8bd, 0x0780, 0x4770)  # pop.w {r7-r10}; bx lr


def update_byte_register(c, op, register, *, word=False):
    if op == "+":
        if word:
            c.emit(0xfa80 | register, 0xf042 | register << 8)  # uadd8 reg, reg, r2
        else:
            c.add(register, register, 2)
    else:
        c.alu(BITWISE[op], register, 2)


def fill_bytes(c, entry, op=None, *, compact=False):
    c.mark(entry)
    peel, wide, chunk, tail, done = (object() for _ in range(5))

    def item(*, word=False):
        source = 2
        if op is not None:
            source = 3
            c.emit(0x6803 if word else 0x7803)  # ldr/ldrb r3, [r0]
            update_byte_register(c, op, source, word=word)
        c.emit((0x6000 if word else 0x7000) | source)

    if compact:
        c.cmpi(1, 0)
        c.edge(done, EQ)
        each = object()
        c.mark(each)
        item()
        c.inc(0, 1)
        c.inc(1, -1)
        c.edge(each, NE)
        c.mark(done)
        c.emit(0x4770)
        return

    if op is not None:
        c.cmpi(1, 4)
        c.edge(tail, LO)
    else:
        c.cmpi(1, 0)
        c.edge(done, EQ)
        c.literal(4, 3)
    c.mark(peel)
    if op is not None:
        c.emit(0x0783)  # lsls r3, r0, #30: test alignment without a mask register.
    else:
        c.alu(8, 0, 4)
    c.edge(wide, EQ)
    item()
    c.inc(0, 1)
    c.inc(1, -1)
    c.edge(peel, NE)
    c.edge(done)
    c.mark(wide)
    c.cmpi(1, 4)
    c.edge(tail, LO)
    c.emit(0x0213)  # lsls r3, r2, #8
    c.alu(12, 2, 3)
    c.emit(0x0413)  # lsls r3, r2, #16
    c.alu(12, 2, 3)
    batch = object()
    width = 24 if op is None else 16
    c.cmpi(1, width)
    c.edge(chunk, LO)
    if op is None:
        c.mov(3, 2)
        c.mov(4, 2)
        c.mark(batch)
        c.emit(0xc01c, 0xc01c)  # stmia r0!, {r2-r4}, twice
    else:
        c.mark(batch)
        for _ in range(2):
            c.emit(0xe890, 0x0018)  # ldmia.w r0, {r3,r4}, without writeback
            update_byte_register(c, op, 3, word=True)
            update_byte_register(c, op, 4, word=True)
            c.emit(0xc018)  # stmia r0!, {r3,r4}
    c.inc(1, -width)
    c.cmpi(1, width)
    c.edge(batch, HS)
    c.cmpi(1, 4)
    c.edge(tail, LO)
    c.mark(chunk)
    item(word=True)
    c.inc(0, 4)
    c.inc(1, -4)
    c.cmpi(1, 4)
    c.edge(chunk, HS)
    c.mark(tail)
    c.cmpi(1, 0)
    c.edge(done, EQ)
    each = object()
    c.mark(each)
    item()
    c.inc(0, 1)
    c.inc(1, -1)
    c.edge(each, NE)
    c.mark(done)
    c.emit(0x4770)


def transfer_bytes(c, entry, backward=False, *, compact=False):
    c.mark(entry)
    peel, wide, chunk, unaligned, batch, tail, loop, done = (object() for _ in range(8))
    step = -1 if backward else 1
    c.cmpi(2, 0)
    c.edge(done, EQ)
    if backward:
        c.add(0, 0, 2)
        c.add(1, 1, 2)

    def item(width, offset=0):
        if width == 4:
            c.emit(0x680b, 0x6003)  # ldr r3, [r1]; str r3, [r0]
        else:
            c.emit(0x780b | offset << 6, 0x7003 | offset << 6)

    def advance(width):
        c.inc(0, step * width)
        c.inc(1, step * width)

    if compact:
        c.mark(loop)
        if backward:
            advance(1)
        item(1)
        if not backward:
            advance(1)
        c.inc(2, -1)
        c.edge(loop, NE)
        c.mark(done)
        c.emit(0x4770)
        return

    c.mov(3, 0)
    c.alu(1, 3, 1)
    c.literal(4, 3)
    c.alu(8, 3, 4)
    c.edge(unaligned, NE)
    c.mark(peel)
    c.alu(8, 0, 4)
    c.edge(wide, EQ)
    if backward:
        advance(1)
    item(1)
    if not backward:
        advance(1)
    c.inc(2, -1)
    c.edge(peel, NE)
    c.edge(done)
    c.mark(wide)
    c.cmpi(2, 4)
    c.edge(tail, LO)
    if not backward:
        words, short = object(), object()
        c.cmpi(2, 16)
        c.edge(short, LO)
        c.mark(words)
        for _ in range(2):
            c.emit(0xc918, 0xc018)  # ldmia r1!, {r3,r4}; stmia r0!, {r3,r4}
        c.inc(2, -16)
        c.cmpi(2, 16)
        c.edge(words, HS)
        c.mark(short)
        c.cmpi(2, 4)
        c.edge(tail, LO)
    c.mark(chunk)
    if backward:
        advance(4)
    item(4)
    if not backward:
        advance(4)
    c.inc(2, -4)
    c.cmpi(2, 4)
    c.edge(chunk, HS)
    c.edge(tail)
    c.mark(unaligned)
    c.cmpi(2, 4)
    c.edge(tail, LO)
    c.mark(batch)
    if backward:
        advance(4)
    for index in (range(3, -1, -1) if backward else range(4)):
        item(1, index)
    if not backward:
        advance(4)
    c.inc(2, -4)
    c.cmpi(2, 4)
    c.edge(batch, HS)
    c.mark(tail)
    c.cmpi(2, 0)
    c.edge(done, EQ)
    c.mark(loop)
    if backward:
        advance(1)
    item(1)
    if not backward:
        advance(1)
    c.inc(2, -1)
    c.edge(loop, NE)
    c.mark(done)
    c.emit(0x4770)


def sum_bytes(c, entry, *, compact=False):
    """Sum r1 bytes at r0, keeping the exact total in a 64-bit pair."""
    c.mark(entry)
    peel, wide, words, tail, done = (object() for _ in range(5))
    c.literal(2, 0)
    c.literal(3, 0)
    c.literal(6, 0)
    if compact:
        c.cmpi(1, 0)
        c.edge(done, EQ)
        c.mark(tail)
        c.emit(0xf810, 0x4b01)  # ldrb r4, [r0], #1
        c.add(2, 2, 4)
        c.alu(5, 3, 6)
        c.inc(1, -1)
        c.edge(tail, NE)
        c.mark(done)
        c.mov(0, 2)
        c.mov(1, 3)
        c.emit(0x4770)  # bx lr
        return
    c.literal(5, 3)
    c.mark(peel)
    c.cmpi(1, 0)
    c.edge(done, EQ)
    c.alu(8, 0, 5)  # tst r0, r5
    c.edge(wide, EQ)
    c.emit(0xf810, 0x4b01)  # ldrb r4, [r0], #1
    c.add(2, 2, 4)
    c.alu(5, 3, 6)
    c.inc(1, -1)
    c.edge(peel)
    c.mark(wide)
    c.mov(4, 1)
    c.alu(0, 1, 5)  # Keep the trailing byte count in r1.
    c.emit(0x08a5)   # lsrs r5, r4, #2
    c.edge(tail, EQ)
    c.mark(words)
    c.emit(0xf850, 0x4b04)  # ldr r4, [r0], #4
    c.emit(0xfb74, 0xf406)  # usad8 r4, r4, r6
    c.add(2, 2, 4)
    c.alu(5, 3, 6)
    c.inc(5, -1)
    c.edge(words, NE)
    c.mark(tail)
    c.cmpi(1, 0)
    c.edge(done, EQ)
    c.emit(0xf810, 0x4b01)  # ldrb r4, [r0], #1
    c.add(2, 2, 4)
    c.alu(5, 3, 6)
    c.inc(1, -1)
    c.edge(tail, NE)
    c.mark(done)
    c.mov(0, 2)
    c.mov(1, 3)
    c.emit(0x4770)  # bx lr


def sum_paired_bytes(c, entry, *, difference=False, compact=False):
    c.mark(entry)
    peel, bulk, words, word_check, tail, each, done = (object() for _ in range(7))
    prefix, shifted, merged = (object() for _ in range(3))
    ready = object()
    c.cmpi(2, 0)
    c.edge(ready, NE)
    c.literal(0, 0)
    c.literal(1, 0)
    c.emit(0x4770)  # bx lr
    c.mark(ready)
    c.emit(0xb5f0)  # push {r4-r7, lr}
    c.literal(3, 0)
    c.literal(4, 0)
    other = 6 if difference else 12
    c.emit(0xf240, 0x0c00)  # movw ip, #0

    def load_pair(width):
        opcode = 0xf850 if width == 4 else 0xf810
        c.emit(opcode, 0x5b00 | width, opcode | 1, 0x6b00 | width)
        if not difference:
            c.alu(1, 5, 6)

    def accumulate(source):
        c.add(3, 3, source)
        c.emit(0xeb44, 0x040c)  # adc.w r4, r4, ip

    def pair(width):
        load_pair(width)
        if difference or width == 4:
            c.emit(0xfb75, 0xf500 | other)
        accumulate(5)

    if compact:
        c.mark(each)
        pair(1)
        c.inc(2, -1)
        c.edge(each, NE)
        c.mov(0, 3)
        c.mov(1, 4)
        c.emit(0xbdf0)  # pop {r4-r7, pc}
        return

    c.mov(5, 0)
    c.alu(1, 5, 1)
    c.literal(6, 3)
    c.alu(8, 5, 6)
    c.edge(peel, EQ)
    c.cmpi(2, 12)
    c.edge(tail, LO)
    # Consume one word before rounding the right cursor down.
    c.literal(7, 4)
    c.mark(prefix)
    pair(1)
    c.inc(2, -1)
    c.inc(7, -1)
    c.edge(prefix, NE)
    c.mark(peel)
    c.literal(6, 3)
    c.alu(8, 0, 6)
    c.edge(bulk, EQ)
    pair(1)
    c.inc(2, -1)
    c.edge(peel, NE)
    c.edge(done)
    c.mark(bulk)
    c.literal(5, 3)
    c.alu(0, 5, 1)
    c.edge(shifted, NE)
    c.cmpi(2, 16)
    c.edge(word_check, LO)
    c.mark(words)
    c.literal(7, 0)
    for _ in range(4):
        load_pair(4)
        c.emit(0xfb75, 0x7700 | other)  # usada8 r7, r5, other, r7
    accumulate(7)
    c.inc(2, -16)
    c.cmpi(2, 16)
    c.edge(words, HS)
    c.mark(word_check)
    c.cmpi(2, 4)
    c.edge(tail, LO)
    last_word = object()
    c.mark(last_word)
    pair(4)
    c.inc(2, -4)
    c.cmpi(2, 4)
    c.edge(last_word, HS)
    c.edge(tail)
    c.mark(shifted)
    # Both aligned loads fit within the remaining right view when at least eight bytes remain.
    c.cmpi(2, 8)
    c.edge(tail, LO)
    c.emit(0xe92d, 0x0300)  # push.w {r8,r9}
    c.add(1, 1, 5, sub=True)
    c.emit(0x00ed)  # lsls r5,r5,#3
    c.mov(8, 5)
    c.literal(6, 32)
    c.add(6, 6, 5, sub=True)
    c.mov(9, 6)
    c.mark(merged)
    c.emit(0x680d, 0x684e)  # ldr r5,[r1]; ldr r6,[r1,#4]
    c.emit(0xfa25, 0xf508, 0xfa06, 0xf609)  # lsr.w r5,r5,r8; lsl.w r6,r6,r9
    c.alu(12, 5, 6)
    c.emit(0xf850, 0x6b04)  # ldr r6,[r0],#4
    if not difference:
        c.alu(1, 5, 6)
    c.emit(0xfb75, 0xf500 | other)
    accumulate(5)
    c.inc(1, 4)
    c.inc(2, -4)
    c.cmpi(2, 8)
    c.edge(merged, HS)
    c.mov(5, 8)
    c.emit(0x08ed)  # lsrs r5,r5,#3
    c.add(1, 1, 5)
    c.emit(0xe8bd, 0x0300)  # pop.w {r8,r9}
    c.mark(tail)
    c.cmpi(2, 0)
    c.edge(done, EQ)
    c.mark(each)
    pair(1)
    c.inc(2, -1)
    c.edge(each, NE)
    c.mark(done)
    c.mov(0, 3)
    c.mov(1, 4)
    c.emit(0xbdf0)  # pop {r4-r7, pc}


def allocate_buffer(c, entry, trap):
    """Accept a u64 length and return an internal pointer/length pair."""
    c.mark(entry)
    empty = object()
    c.cmpi(1, 0)
    c.edge(trap, NE)
    c.cmpi(0, 0)
    c.edge(trap, MI)
    c.edge(empty, EQ)
    c.emit(0xb510)  # push {r4, lr}
    c.mov(4, 0)
    c.external_call(ALLOC)
    c.cmpi(0, 0)
    c.edge(trap, EQ)
    c.add(2, 0, 4)
    c.edge(trap, HS)
    c.mov(1, 4)
    c.emit(0xbd10)  # pop {r4, pc}
    c.mark(empty)
    c.emit(0x4770)  # bx lr


def free_buffer(c, entry):
    """Translate a live internal pointer/length pair to the free hook ABI."""
    c.mark(entry)
    empty = object()
    c.cmpi(0, 0)
    c.edge(empty, EQ)
    c.mov(2, 1)
    c.literal(3, 0)
    c.external_call(FREE, tail=True)
    c.mark(empty)
    c.emit(0x4770)  # bx lr


def paired_entry(code, target, trap):
    # The second pointer and its 64-bit length arrive on the caller's stack.
    code.cmpi(3, 0)
    code.edge(trap, NE)
    code.load(3, 12)
    code.cmpi(3, 0)
    code.edge(trap, NE)
    code.load(1, 0)
    code.load(3, 8)
    for ptr, size in ((0, 2), (1, 3)):
        empty = object()
        code.cmpi(size, 0)
        code.edge(trap, MI)
        code.edge(empty, EQ)
        code.cmpi(ptr, 0)
        code.edge(trap, EQ)
        code.alu(11, ptr, size)  # cmn: set carry if the end address wrapped
        code.edge(trap, HS)
        code.mark(empty)
    minimum = object()
    code.cmp(2, 3)
    code.edge(minimum, LO)
    code.mov(2, 3)
    code.mark(minimum)
    code.edge(target)


def anchored_byte_search_entry(code, minimum, anchor, checks, trap):
    ready, dispatch, group, scalar, advance, hit, restore, done, missing = (object() for _ in range(9))
    preceding = next((value for distance, value in checks if distance == 1 and value != anchor), None)
    repeated = preceding is not None and (2, anchor) in checks and (3, preceding) in checks
    exact_pairs = alternating_byte_pair(anchor, checks) is not None
    found = object()
    saved = 0xb0 if preceding is not None else 0x70  # r4, r5 and either r7 or r6

    def zero_lanes(dest, value):
        code.emit(0xfac4, 0xf050 | dest << 8 | value)  # uqsub8 dest, r4, value

    code.cmpi(3, 0)  # View length high word.
    code.edge(trap, NE)
    code.cmpi(2, 0)
    code.edge(trap, MI)
    code.edge(missing, EQ)
    code.cmpi(0, 0)
    code.edge(trap, EQ)
    code.alu(11, 0, 2)  # cmn: check whether the view endpoint wraps.
    code.edge(trap, HS)
    code.load(3, 4)  # Start index high word.
    code.cmpi(3, 0)
    code.edge(missing, NE)
    code.load(1, 0)
    code.cmpi(1, minimum)
    code.edge(ready, HS)
    code.literal(1, minimum)
    code.mark(ready)
    code.cmp(1, 2)
    code.edge(missing, HS)
    code.add(3, 2, 1, sub=True)  # Remaining candidate bytes.
    code.add(2, 0, 1)
    # Generic candidates can fall back to single-byte checks mid-group.
    # Exact pairs only spill registers for the grouped scan.
    if not exact_pairs:
        code.emit(0xb500 | saved)  # push callee-saved registers and lr
        code.emit(0xf04f, 0x3401)  # mov.w r4, #0x01010101
        if anchor and preceding is None:
            code.emit(0xf04f, 0x3600 | anchor)
    code.mark(dispatch)
    code.shift_word("lsl", 1, 2, 30)  # ldmia needs only four-byte alignment.
    code.edge(scalar, NE)
    code.cmpi(3, 8)
    code.edge(scalar, LO)
    if exact_pairs:
        code.emit(0xb500 | saved)
        code.emit(0xf04f, 0x3401)  # mov.w r4, #0x01010101
    code.inc(3, -8)
    code.mark(group)
    code.emit(0xca22)  # ldmia r2!, {r1, r5}
    masks = (12, 14) if preceding is not None else (1, 5)
    for register, mask in zip((1, 5), masks):
        if anchor and preceding is not None:
            code.emit(*code.wide_literal(0xf080 | register, mask, 0x300 | anchor))
            register = mask
        elif anchor:
            code.alu(1, register, 6)
        zero_lanes(mask, register)
    if preceding is not None:
        code.emit(0xea5c, 0x070e)  # orrs.w r7, ip, lr
    else:
        code.alu(12, 1, 5)
    code.edge(hit, NE)
    skip = object()
    code.mark(skip)
    code.inc(3, -8)
    code.edge(group, PL)
    code.edge(restore)
    code.mark(hit)
    if preceding is not None:
        # Shift the input bytes one lane across both words. The byte
        # preceding the group is valid because the start was clamped above.
        code.shift_word("lsl", 5, 5, 8)
        code.emit(0xea45, 0x6511)  # orr.w r5, r5, r1, lsr #24
        code.emit(0xf812, 0x7c09)  # ldrb r7, [r2, #-9]
        code.emit(0xea47, 0x2101)  # orr.w r1, r7, r1, lsl #8
        for register, mask in zip((1, 5), masks):
            if preceding:
                code.emit(*code.wide_literal(0xf080 | register, register, 0x300 | preceding))
            zero_lanes(register, register)
            code.emit(0xea00 | register, register << 8 | mask)  # and.w with the anchor mask
        if exact_pairs:
            code.emit(0xea51, 0x0705)  # orrs.w r7, r1, r5
            code.edge(skip, EQ)
        if repeated:
            # Match two consecutive pairs across the two loaded words.
            code.shift_word("lsl", 7, 5, 16)
            code.emit(0xea47, 0x4711)  # orr.w r7, r7, r1, lsr #16
            code.alu(0, 5, 7)
            code.emit(0xb28f)  # uxth r7, r1
            if exact_pairs:
                history_ready = object()
                code.zero_edge(7, history_ready)
                # r2 already points past both words. The halfword is aligned
                # and the three-byte lookbehind fits the clamped view.
                code.emit(0xf832, 0x7c0a, 0xf812, 0xcc0b)  # ldrh r7, [r2, #-10]; ldrb ip, [r2, #-11]
                code.emit(0xea4c, 0x2c07)  # orr.w ip, ip, r7, lsl #8
                if preceding:
                    code.emit(*code.wide_literal(0xf08c, 12, 0x300 | preceding))
                if anchor:
                    code.emit(*code.wide_literal(0xf087, 7, 0x300 | anchor))
                code.emit(0xea47, 0x070c)  # orr.w r7, r7, ip
                zero_lanes(7, 7)
                code.emit(0xb2bf)  # uxth r7, r7
                code.mark(history_ready)
            code.emit(0xea47, 0x4701)  # orr.w r7, r7, r1, lsl #16
            code.alu(0, 1, 7)
        if exact_pairs:
            low = object()
            code.zero_edge(1, low, nonzero=True)
            code.cmpi(5, 0)
            code.edge(skip, EQ)
            code.mov(1, 5)
            code.inc(2, 4)
            code.mark(low)
            code.emit(0xfa91, 0xf1a1, 0xfab1, 0xf181)  # rbit r1, r1; clz r1, r1
            code.shift_word("lsr", 1, 1, 3)
            code.inc(2, -8)
            code.add(2, 2, 1)
            code.emit(0xe8bd, 0x4000 | saved)  # pop.w {..., lr}
            code.edge(found)
        else:
            code.alu(12, 1, 5)
            code.edge(skip, EQ)
    code.inc(2, -8)
    code.mark(restore)
    code.inc(3, 8)
    if exact_pairs:
        code.emit(0xe8bd, 0x4000 | saved)
    code.edge(done, EQ)

    code.mark(scalar)
    code.emit(0x7811)  # ldrb r1, [r2]
    code.cmpi(1, anchor)
    code.edge(advance, NE)
    for distance, value in checks:
        code.emit(0xf812, 0x1c00 | distance)  # ldrb r1, [r2, #-distance]
        code.cmpi(1, value)
        code.edge(advance, NE)
    code.mark(found)
    code.add(0, 2, 0, sub=True)
    code.inc(0, 1)
    code.literal(1, 0)
    code.literal(2, 1)
    code.emit(0x4770 if exact_pairs else 0xbd00 | saved)

    code.mark(advance)
    code.inc(2, 1)
    code.inc(3, -1)
    code.edge(dispatch, NE)
    code.mark(done)
    if not exact_pairs:
        code.literal(0, 0)
        code.literal(1, 0)
        code.literal(2, 0)
        code.emit(0xbd00 | saved)
    code.mark(missing)
    code.literal(0, 0)
    code.literal(1, 0)
    code.literal(2, 0)
    code.emit(0x4770)


def decimal_formatter_entry(c, divide, trap):
    multi, count, advance, most_significant, count_ready = (object() for _ in range(5))
    pair, restore, result, insufficient, missing = (object() for _ in range(5))
    c.cmpi(3, 0)
    c.edge(trap, NE)
    c.cmpi(2, 0)
    c.edge(missing, EQ)
    guard_view_words(c, 0, 2, 1, trap, nonempty=True)
    c.load(1, 4)
    c.zero_edge(1, multi, nonzero=True)
    c.load(3, 0)
    c.cmpi(3, 10)
    c.edge(multi, HS)
    c.inc(3, 48)
    c.emit(0x7003)  # strb r3, [r0]
    c.literal(0, 1)
    c.literal(1, 0)
    c.emit(0x4770)  # bx lr

    c.mark(multi)
    c.emit(0xe92d, 0x47f0)  # push.w {r4-r10,lr}
    c.mov(8, 0)
    c.mov(9, 2)
    c.literal(7, 1)
    c.load(0, 32)
    c.literal(2, 100)  # The shared divider preserves the radix in r2.
    c.mark(count)
    c.zero_edge(1, advance, nonzero=True)
    c.cmpi(0, 100)
    c.edge(most_significant, LO)
    c.mark(advance)
    c.edge(divide, call=True)
    c.inc(7, 2)
    c.edge(count)
    c.mark(most_significant)
    c.cmpi(0, 10)
    c.edge(count_ready, LO)
    c.inc(7, 1)
    c.mark(count_ready)
    c.emit(0x454f)  # cmp r7, r9: check all capacity before writing.
    c.edge(insufficient, HI)

    c.mov(3, 8)
    c.mov(8, 7)  # Preserve the result length across division calls.
    c.add(7, 3, 7)
    c.inc(3, 1)
    c.mov(9, 3)  # Stop pair writes with zero or one byte left.
    c.literal(6, 10)
    c.mov(10, 6)
    c.load(0, 32)
    c.load(1, 36)
    c.mark(pair)
    c.edge(divide, call=True)
    c.emit(0xfbb4, 0xf5fa, 0xfb05, 0x441a)  # udiv r5, r4, r10; mls r4, r5, r10, r4
    c.inc(4, 48)
    c.inc(5, 48)
    c.inc(7, -2)
    c.emit(0x703d, 0x707c)  # strb r5, [r7]; strb r4, [r7, #1]
    c.emit(0x454f)  # cmp r7, r9
    c.edge(pair, HI)
    c.edge(restore, LO)
    c.inc(0, 48)
    c.emit(0x1e7f, 0x7038)  # subs r7, r7, #1; strb r0, [r7]
    c.mark(restore)
    c.mov(0, 8)
    c.mark(result)
    c.literal(1, 0)
    c.emit(0xe8bd, 0x87f0)  # pop.w {r4-r10,pc}
    c.mark(insufficient)
    c.literal(0, 0)
    c.edge(result)
    c.mark(missing)
    c.literal(0, 0)
    c.literal(1, 0)
    c.emit(0x4770)


def decimal_parser_entry(code, trap):
    short_digit, wide, prefix, digits, digit, success, missing, wide_missing = (object() for _ in range(8))
    align, words, word = (object() for _ in range(3))
    peel_digits, groups_setup, group, overflow = (object() for _ in range(4))

    def read_digit(failure):
        code.emit(0xf810, 0x1b01)  # ldrb r1, [r0], #1
        code.inc(1, -48)
        code.cmpi(1, 9)
        code.edge(failure, HI)

    def read_zero():
        code.emit(0xf810, 0x1b01)  # ldrb r1, [r0], #1
        code.cmpi(1, 48)
        code.edge(wide_missing, NE)

    code.cmpi(3, 0)
    code.edge(trap, NE)
    code.cmpi(2, 0)
    code.edge(trap, MI)
    code.edge(missing, EQ)
    code.cmpi(0, 0)
    code.edge(trap, EQ)
    code.add(3, 0, 2)
    code.edge(trap, HS)  # The view endpoint may not wrap.
    code.emit(0xf04f, 0x0c0a)  # mov.w ip, #10
    code.cmpi(2, 10)
    code.edge(wide, HS)

    code.mov(2, 3)
    code.literal(3, 0)
    code.mark(short_digit)
    read_digit(missing)
    code.emit(0xfb03, 0x130c)  # mla r3, r3, ip, r1
    code.cmp(0, 2)
    code.edge(short_digit, NE)
    code.mov(0, 3)
    code.literal(1, 0)
    code.literal(2, 1)
    code.emit(0x4770)

    code.mark(wide)
    code.emit(0xb570)  # push {r4-r6, lr}
    code.mov(5, 3)
    code.cmpi(2, 20)
    code.mov(2, 3)
    code.edge(digits, LO)
    code.inc(5, -1)
    code.mov(6, 2)
    code.inc(6, -20)
    code.cmp(0, 6)
    code.edge(digits, EQ)
    code.add(3, 6, 0, sub=True)
    code.cmpi(3, 16)
    code.edge(align, HS)
    # Only ASCII zero may precede a twenty-digit unsigned integer.
    code.mark(prefix)
    read_zero()
    code.cmp(0, 6)
    code.edge(prefix, NE)

    def accumulate_digit():
        read_digit(wide_missing)
        code.emit(0xfba3, 0x360c)  # umull r3, r6, r3, ip
        code.emit(0xfb04, 0x640c)  # mla r4, r4, ip, r6
        code.add(3, 3, 1)
        code.emit(0xf144, 0x0400)  # adc.w r4, r4, #0

    code.mark(digits)
    code.literal(3, 0)
    code.literal(4, 0)
    code.add(1, 5, 0, sub=True)
    code.cmpi(1, 12)
    code.edge(digit, LO)
    code.mark(peel_digits)
    code.shift_word("lsl", 1, 0, 30)
    code.edge(groups_setup, EQ)
    read_digit(wide_missing)
    code.emit(0xfb03, 0x130c)  # At most three peeled digits fit in r3.
    code.edge(peel_digits)

    code.mark(groups_setup)
    code.emit(0xf240, 0x0e64, 0xf2c0, 0x0e01)  # movw/movt lr, #0x00010064
    code.emit(*code.wide_literal(0xf240, 12, 10000))
    code.mark(group)
    code.emit(0xf850, 0x1b04)  # ldr.w r1, [r0], #4; the address was aligned above.
    # The first invalid byte has no carry or borrow from its lower lanes.
    code.emit(0xf1a1, 0x3630)  # sub.w r6, r1, #0x30303030
    code.emit(0xf101, 0x3146)  # add.w r1, r1, #0x46464646
    code.emit(0xea41, 0x0106, 0xf011, 0x3f80)  # orr.w r1, r1, r6; tst.w r1, #0x80808080
    code.edge(wide_missing, NE)
    code.emit(0xfa3f, 0xf186, 0xfa3f, 0xf696)  # uxtb16 r1, r6; uxtb16 r6, r6, ror #8
    code.emit(0xeb01, 0x0181, 0xeb06, 0x0141)  # Add twice the even digits scaled by five to the odd digits.
    code.emit(0xfb21, 0xf10e)  # smuad r1, r1, lr: first pair * 100 + second pair
    code.emit(0xfba3, 0x360c, 0xfb04, 0x640c)  # Scale the 64-bit accumulator by 10000.
    code.add(3, 3, 1)
    code.emit(0xf144, 0x0400)
    code.add(1, 5, 0, sub=True)
    code.cmpi(1, 4)
    code.edge(group, HS)
    code.emit(0xf04f, 0x0c0a)  # Restore the scalar radix in ip.
    code.zero_edge(1, overflow)
    code.mark(digit)
    accumulate_digit()
    code.cmp(0, 5)
    code.edge(digit, NE)
    code.mark(overflow)
    code.cmp(0, 2)
    code.edge(success, EQ)

    # The final digit in a twenty-digit span can overflow the high word.
    read_digit(wide_missing)
    code.emit(0xfba3, 0x360c)
    code.emit(0xfba4, 0x420c)  # umull r4, r2, r4, ip
    code.cmpi(2, 0)
    code.edge(wide_missing, NE)
    code.add(4, 4, 6)
    code.edge(wide_missing, HS)
    code.add(3, 3, 1)
    code.emit(0xf154, 0x0400)  # adcs.w r4, r4, #0
    code.edge(wide_missing, HS)
    code.mark(success)
    code.mov(0, 3)
    code.mov(1, 4)
    code.literal(2, 1)
    code.emit(0xbd70)
    code.mark(wide_missing)
    code.emit(0xe8bd, 0x4070)  # pop.w {r4-r6, lr}
    code.mark(missing)
    for register in (0, 1, 2):
        code.literal(register, 0)
    code.emit(0x4770)

    # Align before loading a group. A prefix of at least sixteen bytes
    # has a full group left after peeling at most seven of its bytes.
    code.mark(align)
    code.shift_word("lsl", 1, 0, 29)
    code.edge(words, EQ)
    read_zero()
    code.edge(align)
    code.mark(words)
    code.shift_word("lsr", 3, 6, 3)
    code.shift_word("lsl", 3, 3, 3)
    code.mov(14, 3)
    code.emit(0xf04f, 0x3430)  # mov.w r4, #0x30303030
    code.mark(word)
    code.emit(0xc80a)  # ldmia r0!, {r1, r3}
    code.cmp(1, 4)
    code.edge(wide_missing, NE)
    code.cmp(3, 4)
    code.edge(wide_missing, NE)
    code.emit(0x4570)  # cmp r0, lr
    code.edge(word, LO)
    code.cmp(0, 6)
    code.edge(digits, EQ)
    code.edge(prefix)


def borrowed_update_entry(code, op, limit, key, result, target, trap):
    result_label = object()
    code.cmpi(3, 0)
    code.edge(trap, NE)
    if result in {"len", "count"}:
        code.mov(12, 2)
    code.cmpi(2, 0)
    code.edge(trap, MI)
    code.edge(result_label, EQ)
    code.cmpi(0, 0)
    code.edge(trap, EQ)
    code.alu(11, 0, 2)  # cmn: set carry if the end address wraps.
    code.edge(trap, HS)
    code.mov(1, 2)
    if limit is not None:
        enough = object()
        if isinstance(limit, int):
            code.cmpi(1, limit)
        else:
            bound = (limit[1] - 1) * 8
            code.load(3, bound + 4)
            code.cmpi(3, 0)
            code.edge(enough, NE)  # Any nonzero high word exceeds the view length.
            code.load(3, bound)
            code.cmp(1, 3)
        code.edge(enough, LS)
        if isinstance(limit, int):
            code.literal(1, limit)
        else:
            code.mov(1, 3)
        code.mark(enough)
        if result == "count":
            code.mov(12, 1)
        if not isinstance(limit, int):
            code.cmpi(1, 0)
            code.edge(result_label, EQ)
    if isinstance(key, tuple):
        mode, index = key
        code.load(2, (index - 1) * 8)
        if mode == "neg":
            code.alu(9, 2, 2)  # rsbs r2, r2, #0
        code.extract(2, 2, 0, 8)
    else:
        code.literal(2, key)
    if target is not None:
        code.emit(0xb510)  # push {r4, lr}
        code.edge(target, call=True)
        code.emit(0xe8bd, 0x4010)  # pop.w {r4, lr}
    else:
        each = object()

        def byte():
            code.emit(0x7803)  # ldrb r3, [r0]
            update_byte_register(code, op, 3)
            code.emit(0x7003)  # strb r3, [r0]
            code.inc(0, 1)
            code.inc(1, -1)

        if limit >= 8:
            words = object()
            code.cmpi(1, 4)
            code.edge(each, LO)
            if limit >= 12:
                align, setup = object(), object()
                code.mark(align)
                code.emit(0x0783)  # lsls r3, r0, #30: test word alignment.
                code.edge(setup, EQ)
                byte()
                code.cmpi(1, 4)
                code.edge(align, HS)
                code.edge(each)
                code.mark(setup)
            else:
                code.emit(0x0783)
                code.edge(each, NE)
            code.emit(0x0213)  # lsls r3, r2, #8
            code.alu(12, 2, 3)
            code.emit(0x0413)  # lsls r3, r2, #16
            code.alu(12, 2, 3)
            code.mark(words)
            code.emit(0x6803)  # ldr r3, [r0]
            update_byte_register(code, op, 3, word=True)
            code.emit(0x6003)  # str r3, [r0]
            code.inc(0, 4)
            code.inc(1, -4)
            code.cmpi(1, 4)
            code.edge(words, HS)
            code.cmpi(1, 0)
            code.edge(result_label, EQ)
        code.mark(each)
        byte()
        code.edge(each, NE)
    code.mark(result_label)
    if result in {"len", "count"}:
        code.mov(0, 12)
        code.literal(1, 0)
    elif isinstance(result, tuple):
        at = (result[1] - 1) * 8
        code.load(0, at)
        code.load(1, at + 4)
    else:
        code.literal(0, result)
        code.literal(1, result >> 32)
    code.emit(0x4770)  # bx lr


def compile_unit(functions, *, opt="speed", stats=None):
    from h0_syntax import lower_builtin_types

    compact = opt == "size"
    functions = lower_builtin_types(reachable_functions(functions), float_abi=True, native_array_ranges=True,
                                    share_utf8=True)
    definitions = {}
    functions = fuse_scalar_temporaries(lower_tail_recursion(functions))
    functions = fold_constants(inline_loop_calls(functions, max_nodes=24, collapse_only=True))
    functions = fuse_affix_strips(project_checked_word_reads(functions))
    functions = balance_dense_returns(functions)
    functions, searches = prepare_anchored_byte_searches(functions)
    functions, word_searches = prepare_word_lower_bounds(functions)
    for fn in functions:
        name = fn.args[0]
        if fn.kind == "extern" and (fn.owns_signature or fn.tagged_signature):
            raise H0Error(f"Thumb backend cannot lower the signature of {name!r}")
        definitions[name] = fn
    code, divide, trap = Code(), object(), object()
    labels = {name: object() for name in definitions}
    scalar_externals = {name for name, fn in definitions.items() if fn.kind == "extern" and not fn.byte_params}
    inlined = inline_candidates(definitions.values())
    ends, transfers = {}, {}
    frames, callees_map, fn_helpers = {}, {}, {}
    need_divide = need_trap = False
    for name in sorted(definitions, key=lambda value: value != "main"):
        fn = definitions[name]
        if fn.kind == "extern" or name in inlined:
            continue
        code.reset_sp_track()
        before_transfers = set(transfers.keys())
        used_helpers = set()
        fn_callees = sorted({node.args[0] for node in nodes(fn.args[2])
                             if node.kind == "call" and node.args[0] in definitions
                             and definitions[node.args[0]].kind == "fn" and node.args[0] not in inlined})
        forward = scalar_forwarder(fn, scalar_externals)
        if forward:
            code.mark(labels[name])
            code.external_call("h0_" + forward, tail=True)
            fn_callees = []
        elif polynomial := reflected_crc32(fn):
            code.mark(labels[name])
            crc32_entry(code, polynomial, len(fn.args[1]) == 2, trap)
            need_trap = True
        elif name in searches:
            code.mark(labels[name])
            anchored_byte_search_entry(code, *searches[name][1:], trap)
            need_trap = True
        elif name in word_searches:
            code.mark(labels[name])
            code.extend(word_lower_bound_leaf())
        elif checked_decimal_parser(fn):
            code.mark(labels[name])
            decimal_parser_entry(code, trap)
            need_trap = True
        elif checked_decimal_formatter(fn):
            code.mark(labels[name])
            used_helpers.add("divide_small")
            decimal_formatter_entry(code, transfers.setdefault("divide_small", object()), trap)
            need_trap = True
        elif (leaf := register_leaf(fn)) is not None:
            code.mark(labels[name])
            code.extend(leaf)
        elif update := borrowed_byte_update(fn):
            code.mark(labels[name])
            op, limit, key, result = update
            target = None if isinstance(limit, int) else transfers.setdefault(op, object())
            if not isinstance(limit, int):
                used_helpers.add(op)
            borrowed_update_entry(code, op, limit, key, result, target, trap)
            need_trap = True
        elif operation := paired_reduction_entry(fn):
            code.mark(labels[name])
            used_helpers.add("pair_" + operation)
            paired_entry(code, transfers.setdefault("pair_" + operation, object()), trap)
            need_trap = True
        else:
            lower = Lower(fn, labels, definitions, inlined, divide, trap, transfers, opt=opt)
            lower.compile(code)
            need_divide |= lower.needs_divide
            need_trap |= lower.needs_trap
            if lower.needs_divide:
                used_helpers.add("divide")
            used_helpers.update(transfers.keys() - before_transfers)
            # Also detect reuse of already-registered helpers by scanning edges in lower.code.
            transfer_by_label = {label: key for key, label in transfers.items()}
            for _, target_label, _, is_call, _ in lower.code.edges:
                if is_call and target_label in transfer_by_label:
                    used_helpers.add(transfer_by_label[target_label])
            frames[name] = lower.frame_bytes
        frames.setdefault(name, code.sp_max)
        callees_map[name] = tuple(fn_callees)
        fn_helpers[name] = used_helpers
        ends[name] = object()
        code.mark(ends[name])
    helper_frames = {}
    if need_divide:
        code.reset_sp_track()
        divide_u64(code, divide, trap)
        helper_frames["divide"] = code.sp_max
    if "divide_small" in transfers:
        code.reset_sp_track()
        divide_by_small_constant(code, transfers["divide_small"])
        helper_frames["divide_small"] = code.sp_max
    if need_divide or need_trap or "alloc" in transfers:
        code.mark(trap)
        code.emit(0xde00)  # udf #0
    if "fill" in transfers:
        code.reset_sp_track()
        fill_bytes(code, transfers["fill"], compact=compact)
        helper_frames["fill"] = code.sp_max
    for op in (*BITWISE, "+"):
        if op in transfers:
            code.reset_sp_track()
            fill_bytes(code, transfers[op], op, compact=compact)
            helper_frames[op] = code.sp_max
    if "slide" in transfers:
        code.reset_sp_track()
        forward = transfers.setdefault("copy", object())
        done, backward = object(), object()
        code.mark(transfers["slide"])
        code.cmp(0, 1)
        code.edge(done, EQ)
        code.edge(forward, LO)
        transfer_bytes(code, backward, backward=True, compact=compact)
        code.mark(done)
        code.emit(0x4770)
        helper_frames["slide"] = code.sp_max
    if "copy" in transfers:
        code.reset_sp_track()
        transfer_bytes(code, transfers["copy"], compact=compact)
        helper_frames["copy"] = code.sp_max
    if "sum" in transfers:
        code.reset_sp_track()
        sum_bytes(code, transfers["sum"], compact=compact)
        helper_frames["sum"] = code.sp_max
    for name, difference in (("pair_xor", False), ("pair_difference", True)):
        if name in transfers:
            code.reset_sp_track()
            sum_paired_bytes(code, transfers[name], difference=difference, compact=compact)
            helper_frames[name] = code.sp_max
    if "alloc" in transfers:
        code.reset_sp_track()
        allocate_buffer(code, transfers["alloc"], trap)
        helper_frames["alloc"] = code.sp_max
    if "free" in transfers:
        code.reset_sp_track()
        free_buffer(code, transfers["free"])
        helper_frames["free"] = code.sp_max
    for key, label in transfers.items():
        if isinstance(key, tuple) and key[0] == "memory_word":
            _, store, width = key
            code.reset_sp_track()
            code.mark(label)
            emit_little_endian_word(code, store=store, width=width, return_to_caller=True)
            helper_frames[key] = code.sp_max
    text = code.finish()
    symbols = {"h0_" + name: (code.labels[labels[name]], code.labels[ends[name]] - code.labels[labels[name]])
               for name, fn in definitions.items()
               if fn.kind == "fn" and not (fn.internal or fn.tagged_signature or fn.owns_signature)}
    if stats is not None:
        sizes = {name: code.labels[ends[name]] - code.labels[labels[name]] for name in frames}
        stats.update(
            frames=frames,
            sizes=sizes,
            helpers={name: max((helper_frames.get(h, 0) for h in hs), default=0) for name, hs in fn_helpers.items()},
            callees=callees_map,
            exported=tuple(name for name in frames
                           if not (definitions[name].internal or definitions[name].tagged_signature
                                   or definitions[name].owns_signature)),
            total_code_bytes=len(text),
        )
    return text, symbols, tuple(code.calls)


def compile_text(functions, *, opt="speed", stats=None):
    text, symbols, calls = compile_unit(functions, opt=opt, stats=stats)
    if calls:
        foreign = sorted({name for _, name, _ in calls} - {ALLOC, FREE})
        if foreign:
            raise H0Error("Thumb foreign calls require a linked ELF object: " + ", ".join(foreign))
        raise H0Error("Thumb ownership requires an ELF object linked with allocator hooks")
    return text, symbols
