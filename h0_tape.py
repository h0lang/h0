"""H0 Tape: positional registers, prefix expressions and scoped blocks."""
import re
from base64 import b64encode
from dataclasses import dataclass, replace
from itertools import chain, combinations, groupby, permutations

from h0_float import FIXED_DECIMAL, FLOAT_BINARY, FLOAT_WIDTHS, decimal_bits, short_decimal
from h0_glyphs import (BYTE_FRAGMENTS, BYTES_OPENER, CHAR_OPENER, GLYPHS, HEADER_BODY_GLYPHS, HEADER_GLYPHS, MASK_PREFIXES, WORD_OPENER,
                       STR_OPENER, expand, strip_comment, word_parts)
from h0_opt import added_value, callback_targets, flatten_byte_scan, nodes as walk_nodes, population_parity, return_table, reverse_index, sign_extension

from h0_syntax import (ARRAY_CODES, ARRAY_OWNERS, ARRAY_RANGE, ARRAY_SPLICE_COPY, BULK, BYTE_BODY, BYTE_SPELLINGS, H0Error, INTEGER_WIDTHS, INTRINSICS, JUMPS, MAX, NARROW_OPERATORS, RECORD_MODES, Node,
                       SHARED_ARRAYS, SIGNED_OPERATORS, SourceError, TYPED_TAGS, VARIANTS, VECTOR_EXTEND, VECTOR_NEW, VECTOR_PUSH, VECTOR_TRUNCATE, VECTOR_TYPES, array_literal_items, check_array_payload, check_record_payload,
                       decode_bytes, encode_array_literal, encode_record_literal, fits_i64_literal, fits_narrow_literal,
                       owned_record, quote_bytes, record_layout, record_literal_items, validate)

BIN = dict(zip("+-*/%&^|<>EDLGSTAO",
               ("+", "-", "*", "/", "%", "&", "^", "|", "<", ">", "==", "!=",
                "<=", ">=", "<<", ">>", "&&", "||")))
UN = {"N": "-", "!": "!", "~": "~"}
INTR = {"P": "pop", "\\l": "clz64", "\\t": "ctz64", "R": "rol", "_": "sar", "\\d": "sdiv", "\\r": "srem",
        "\\i": "select", "\\c": "char", "\\K": "try_char", "\\o": "ord", "\\z": "str", "\\u": "bytes_of",
        "\\a0": "utf8_char", "\\a1": "utf8_packed_char", "\\a2": "str_range", "\\a3": "try_str", "\\a4": "str_has_suffix",
        "\\a5": "str_strip_prefix", "\\a6": "str_strip_suffix",
        "\\h": "bool", "\\q": "bool_to_u64", "\\w": "str_has_prefix", "\\C": "string_copy",
        "\\J": "string_join", "\\F": "string_freeze", "\\U": "string_into_bytes",
        "\\I": "signed_bits", "\\N": "unsigned_bits", "\\8": "u8", "\\6": "u16", "\\2": "u32", "\\W": "widen",
        "\\V": "f32_from_bits", "\\X": "f32_bits", "\\E": "f64_from_bits", "\\O": "f64_bits",
        "\\Z8": "i8", "\\Z6": "i16", "\\Z2": "i32", "\\Zw": "signed_widen",
        "\\B2": "load16", "\\B4": "load32", "\\B8": "load64", "\\R": "array_resize", "\\P": "array_splice",
        "\\BH": "load16be", "\\BW": "load32be", "\\BD": "load64be",
        "\\:": ARRAY_SPLICE_COPY, "\\?": ARRAY_RANGE, "\\[": VECTOR_NEW, "\\+": VECTOR_PUSH, "\\-": VECTOR_TRUNCATE,
        "\\>": VECTOR_EXTEND}
RELATIVE_CALL = {"<": -1, ":": 0, ">": 1}
COMPOUND = {char: op + "=" for char, op in BIN.items() if op not in
            {"<", ">", "<=", ">=", "==", "!=", "&&", "||"}}
REG_GROUP = r"(?:[a-z]|\$[0-9]+)+"
PARAM_REGS = "(" + REG_GROUP + ")"
ARRAY_TYPES = "[" + "".join(ARRAY_CODES) + "]"
ARRAY_HEADER = re.compile(rf"%([amov])({ARRAY_TYPES}){PARAM_REGS}")
RECORD_HEADER = re.compile(rf"%([{RECORD_MODES}]{ARRAY_TYPES}+){PARAM_REGS}")
TAG_SHAPE = rf"(?:q(?:a{ARRAY_TYPES}|{ARRAY_TYPES}|[VW])|r{ARRAY_TYPES}{{2}})"
TAG_HEADER = re.compile(rf"%({TAG_SHAPE}){PARAM_REGS}")
ARRAY_LITERAL = "\\G"
RECORD_LITERAL = "\\H"
RECORD_EDIT = RECORD_LITERAL + "@!"
RECORD_CODES = re.compile(ARRAY_TYPES + "+")
ARRAY_SPELLINGS = {element: ARRAY_LITERAL + code for code, element in ARRAY_CODES.items()}
ARRAY_ALLOC = "\\M"
ARRAY_ALLOC_SPELLINGS = {element: ARRAY_ALLOC + code for code, element in ARRAY_CODES.items()}
ARRAY_RESULT = {"%" + mode + code: mode + element for mode in "aov" for code, element in ARRAY_CODES.items()}
HEADER = re.compile(r"([0-9]+)([+-]?[A-Za-z_][A-Za-z_0-9]*|-)?(?:'" + PARAM_REGS
                    + r')?(?:"' + PARAM_REGS + r")?(?:`" + PARAM_REGS
                    + r")?(?:\[" + PARAM_REGS + r")?(?:\]" + PARAM_REGS + r")?(?:%C" + PARAM_REGS
                    + r")?(?:%W" + PARAM_REGS + r")?(?:%B" + PARAM_REGS + r")?(?:%S" + PARAM_REGS
                    + r")?(?:%I" + PARAM_REGS + r")?(?:%Y" + PARAM_REGS + r")?(?:%K" + PARAM_REGS
                    + r")?(?:%Q" + PARAM_REGS + r")?(?:%F" + PARAM_REGS + r")?(?:%D" + PARAM_REGS
                    + r")?(?:%E" + PARAM_REGS + r")?(?:%H" + PARAM_REGS + r")?(?:%J" + PARAM_REGS
                    + rf")?((?:%(?:[amov]{ARRAY_TYPES}|[{RECORD_MODES}]{ARRAY_TYPES}+|{TAG_SHAPE}){REG_GROUP})*)"
                    + rf"([,;~]|%R|%T|%B|%S|%I|%Y|%K|%Q|%F|%D|%E|%H|%J|%[aov]{ARRAY_TYPES}|%g{ARRAY_TYPES}+|%{TAG_SHAPE})?\Z")
REPEATED_VIEW_MARKER = re.compile(rf"[0-9]+(?:[+-]?[A-Za-z_][A-Za-z_0-9]*|-)?'{REG_GROUP}(?P<extra>')")
DIGITS = re.compile(r"[0-9]+")
REGISTER = re.compile(r"[a-z]|\$[0-9]+")
CONTROL = {"@": "for", "?": "if", "W": "while", "K": "split", RECORD_EDIT: "record_edit"}
REPEAT = "\\D"
DISPATCH = "\\x"
FLOAT_CAST_PREFIX = "\\Y"
FLOAT_CAST_CODES = dict(zip("uiUIfF", ("f64_from_u64", "f64_from_i64", "f64_to_u64", "f64_to_i64",
                                       "f64_from_f32", "f64_to_f32")))
TAPE_BULK = {'"': "fill", "]": "copy", ",": "slide", "\\Q2": "store16", "\\Q4": "store32", "\\Q8": "store64",
             "\\QH": "store16be", "\\QW": "store32be", "\\QD": "store64be"}
TAPE_JUMPS = {"'": "break", "`": "continue"}
UINT = re.compile(r"[0-9]{1,20}\Z")
MODULE_PART = r"[A-Za-z_][A-Za-z_0-9]*(?:-[A-Za-z_0-9]+)*"
MODULE = re.compile(rf"{MODULE_PART}(?:/{MODULE_PART})*\Z")
BUNDLED_MODULES = ("std/net", "std/io", "std/http", "std/bytes", "std/fs", "std/num", "std/words", "std/gui",
                   "std/text", "std/vec")
BUNDLED_IDS = dict(zip(BUNDLED_MODULES, "0123456789"))
BUNDLED_PATHS = {i: name for name, i in BUNDLED_IDS.items()}
# Each row is a local import slot, each column is a section in that module.
# Slots 4–9 use syllables with one o200k token and two cl100k tokens in isolation.
MODULE_CALL_ROWS = (
    "태면져해정문임으름의터용열오색을택붙찾폭칸",
    "생튼장째를여재션습식주트아목적스선",
    "신복분호야에와화메할은본형패온말차",
    "소킨닉길삼움베집레런접키관특겨닫행",
    "안방발변않파합학단업역항점실달울유",
    "질심양법절영월약데속매천현승청별답",
    "응송육카익불언워및박독센엔타애백알",
    "병악액올잡될북링외범코표슬밀잘판볼",
    "벌많축손얼침무두테철협친욕통혼윤엄",
    "못따완듯웃충홈팀암홍줄싶탄취참압창",
)
MODULE_CALLS = {glyph: (index, ordinal)
                for index, row in enumerate(MODULE_CALL_ROWS) for ordinal, glyph in enumerate(row)}
EXPORT = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
MODULE_CALL = re.compile(rf":([0-9]+)\.([0-9]+|{EXPORT.pattern})|[{''.join(MODULE_CALLS)}]")
BYTE_LITERAL = re.compile(BYTE_BODY + '"')
FLAT_HEADER = "#!f"
SECTION_SEPARATOR = ";;"
INLINE_SECTION = re.compile(SECTION_SEPARATOR + r"(?!;)")
FLAT_OPERAND_SPACE = str.maketrans({" ": "\t", "\n": " "})
TAPE_LINE_STARTS = frozenset(">.대0123456789").union(HEADER_GLYPHS, HEADER_BODY_GLYPHS)


def flatten_section(section):
    if not any(opener in section for opener in (WORD_OPENER, BYTES_OPENER, CHAR_OPENER, STR_OPENER)):
        return section.translate(FLAT_OPERAND_SPACE)
    return "".join(part if quoted else part.translate(FLAT_OPERAND_SPACE)
                   for quoted, part in word_parts(section))


def flatten(source, *, render_section=flatten_section):
    """Write packed Tape with one source line per section."""
    sections = source.split("\n\n")
    imports = sections.pop(0).splitlines() if source.startswith(">") else []
    return "\n".join((*imports, *map(render_section, sections)))


def pack_section_boundaries(source, measure=None):
    """Join packed sections on one line or choose boundaries by measured cost."""
    sections = source.splitlines()
    if len(sections) < 2:
        return source
    ending = "\n" if source.endswith("\n") else ""
    inline = SECTION_SEPARATOR.join(sections) + ending
    if measure is None:
        return inline

    parts = [sections[0]]
    for left, right in zip(sections, sections[1:]):
        separator = min((SECTION_SEPARATOR, "\n"), key=lambda sep: measure(left + sep + right)[0])
        parts.extend((separator, right))
    mixed = "".join(parts) + ending

    def rank(text):
        tokens, size = measure(text)
        return tokens, text.count("\n"), size

    # The tokenizer can merge across boundaries, so score the entire result.
    return min((source, inline, mixed), key=rank)


def import_preamble(targets):
    rows = []
    for numeric, run in groupby(targets, key=str.isdecimal):
        if numeric:
            rows.append(">" + "".join(run))
        else:
            rows.extend(">" + target for target in run)
    return "\n".join(rows)


def compact_import_slots(source, measure, *, flat, allow_local=False):
    """Find a cheaper slot layout without changing the destinations of calls."""
    targets = []
    body = source
    while body.startswith(">"):
        line, _, body = body.partition("\n")
        target = line[1:]
        if target and all(digit in BUNDLED_PATHS for digit in target):
            targets.extend(target)
        elif MODULE.fullmatch(target):
            targets.append(target)
        else:
            return source
    if len(targets) < 2 or len(set(targets)) != len(targets):
        return source
    if not allow_local and not any(t in BUNDLED_PATHS for t in targets):
        return source
    order = tuple(targets)
    rows = []
    for line in body.split("\n"):
        code = strip_comment(line)
        rows.append((tuple(word_parts(code)), line[len(code):]))
    separator = "\t" if flat else " "

    def render(layout):
        indices = {target: index for index, target in enumerate(layout)}
        slots = tuple(indices[target] for target in targets)

        def rewrite(match):
            old, member = (MODULE_CALLS[match[0]] if match[1] is None
                           else (int(match[1]), match[2]))
            slot = slots[old]
            if slot == old:
                return match[0]
            if isinstance(member, str):
                if not member.isdecimal():
                    return f":{slot}.{member}"
                member = int(member)
            if slot < len(MODULE_CALL_ROWS) and member < len(MODULE_CALL_ROWS[slot]):
                return MODULE_CALL_ROWS[slot][member]
            following = match.string[match.end():match.end() + 1]
            expanded = GLYPHS.get(following, following)
            gap = separator if expanded and expanded[0] in "0123456789" else ""
            return f":{slot}.{member}{gap}"

        return import_preamble(layout) + "\n" + "\n".join(
            "".join(part if literal else MODULE_CALL.sub(rewrite, part)
                    for literal, part in pieces) + comment for pieces, comment in rows)

    # At most 120 layouts. A three-way move can win even when no pair does.
    if len(order) <= 5:
        candidates = (render(layout) for layout in permutations(order) if layout != order)
        return min(chain((source,), candidates), key=measure)

    best = source
    best_cost = measure(source)
    costs = {order: best_cost}
    for _ in range(min(len(order), len(MODULE_CALL_ROWS))):
        next_order = order
        for left, right in combinations(range(len(order)), 2):
            if left >= len(MODULE_CALL_ROWS):
                break
            swapped = list(order)
            swapped[left], swapped[right] = swapped[right], swapped[left]
            candidate = tuple(swapped)
            if candidate not in costs:
                text = render(candidate)
                costs[candidate] = measure(text)
                if costs[candidate] < best_cost:
                    best, best_cost, next_order = text, costs[candidate], candidate
        if next_order == order:
            break
        order = next_order
    return best


def packed_word(value):
    if value < 1 << 24:
        return None
    data = value.to_bytes(8, "little").rstrip(b"\0")
    if all(byte in BYTE_SPELLINGS or 32 <= byte < 127 for byte in data):
        return WORD_OPENER[:-1] + quote_bytes(data)
    return None


def number_forms(value):
    """Equivalent Tape spellings for scalar words."""
    bits = value.bit_length()
    if bits and value == 1 << (bits - 1):
        yield rf"\m{bits - 1}"
    if bits and value == (1 << bits) - 1:
        yield rf"\m{bits + 63}"
    low = (value ^ MAX).bit_length()
    if 0 < low < 64 and value == MAX ^ ((1 << low) - 1):
        yield rf"\m{low + 127}"
    if value and value % 0x0101010101010101 == 0:
        yield rf"\m{value // 0x0101010101010101 + 191}"
    if value > 1 << 63:
        yield rf"\k{-value & MAX}"
    if value >= 10000 and value % 10000 == 0:
        mantissa, exponent = value // 10000, 4
        while mantissa % 10 == 0:
            mantissa //= 10
            exponent += 1
        if mantissa <= 9:
            yield rf"\j{(mantissa - 1) * 20 + exponent}"
    if value >= 10**12 - 999:
        # The offset fits one BPE decimal token; the anchor needs only its scale index.
        exponent = len(str(value)) - 1
        unit = 10**exponent
        leading, remainder = divmod(value, unit)
        for mantissa, offset in ((leading, remainder), (leading + 1, remainder - unit)):
            if not 0 < abs(offset) <= 999 or mantissa * unit > MAX:
                continue
            code = exponent + 1 if mantissa == 10 else (mantissa - 1) * 20 + exponent
            op = "+" if offset > 0 else "-"
            yield rf"{op}\j{code} {abs(offset)}"
    if bits >= 32:
        # The nearest power of two is either at or just beyond this word's top bit.
        for exponent in range(bits - 1, min(bits + 1, 64)):
            anchor = 1 << exponent
            offset = value - anchor
            if 0 < abs(offset) <= 999:
                op = "+" if offset > 0 else "-"
                yield rf"{op}\m{exponent} {abs(offset)}"
                # The decimal anchor can itself have a shorter Hangul spelling.
                yield f"{op}{anchor} {abs(offset)}"
                if offset == -1:
                    yield f"~{MAX ^ value}"


def mask_word(code):
    if code < 64:
        return 1 << code
    if code < 128:
        return (1 << (code - 63)) - 1
    if code < 191:
        return (MAX << (code - 127)) & MAX
    return (code - 191) * 0x0101010101010101


def compact_word(operation, value):
    if operation == "j":
        mantissa, exponent = divmod(value, 20)
        if mantissa > 8 or (mantissa and exponent == 19):
            raise ValueError("decimal scale index is out of range")
        return (mantissa + 1) * 10**exponent
    if operation == "m":
        if value > 446:
            raise ValueError("mask literal index exceeds 446")
        return mask_word(value)
    return -value & MAX


@dataclass(frozen=True)
class Header:
    name: str
    arity: int
    external: bool
    pos: int
    lines: tuple
    spans: tuple
    mutable: tuple
    owners: tuple
    result: bool
    private: bool
    symbol: str = ""
    tag_result: str = ""
    tag_params: tuple = ()


def slot(n):
    return chr(ord("a") + n) if n < 26 else "r" + str(n)


def spelling(n):
    return slot(n) if n < 26 else "$" + str(n)


def fresh(used):
    i = 0
    while i in used:
        i += 1
    return i


def element_fold_load(value):
    widened = value.kind == "call" and value.args[0] == "widen"
    if widened:
        value, = value.args[1]
    if value.kind in {"load", "array_load"}:
        return value, widened
    return None


REGISTER_PAIR_EXPR = r"[a-z][+\-*/%&|^<>][a-z]"
SCALAR_ATOM = r"(?:[a-z]|[0-9]{1,20})"
SCALAR_ARITHMETIC = rf"{SCALAR_ATOM}(?:[+\-*/%]{SCALAR_ATOM}){{1,31}}"
SCALAR_OPERAND = rf"(?:{REGISTER_PAIR_EXPR}|{SCALAR_ATOM})"


def scalar_infix(raw, pos, fail):
    def atom(term):
        if not term.isdecimal():
            return Node("var", (slot(ord(term) - ord("a")),), pos)
        value = int(term)
        if value > MAX:
            fail("unsigned integer is out of range", pos)
        return Node("num", (value,), pos)

    tokens = re.findall(r"[a-z]|[0-9]+|[+\-*/%&|^<>]", raw)
    left = None
    pending = None
    group = atom(tokens[0])
    for operator, operand in zip(tokens[1::2], tokens[2::2]):
        right = atom(operand)
        if operator in "+-":
            left = group if left is None else Node("bin", (pending, left, group), pos)
            pending, group = operator, right
        else:
            group = Node("bin", (operator, group, right), pos)
    return group if left is None else Node("bin", (pending, left, group), pos)


def tape_source(source):
    for line in source.splitlines():
        line = line.partition("#")[0].strip()
        if line:
            return line[0] in TAPE_LINE_STARTS
    return False


def compact_candidate(source):
    rows = [line for raw in source.splitlines() if (line := raw.strip()) and not line.startswith("#")]
    return bool(rows and all(line[0] in TAPE_LINE_STARTS for line in rows))


class TapeError(SourceError):
    pass


def layout_error(first, second):
    if isinstance(first, TapeError) and isinstance(second, TapeError):
        if first.path == second.path and (second.location > first.location or
                (second.location == first.location and second.code and not first.code)):
            return second
    return first


class Tape:
    def __init__(self, source, path, unit=0, *, flat=False):
        self.path = path
        self.unit = unit
        self.imports = []
        self.sections = []
        self.columns = {}
        section = []
        rows = source.splitlines()
        marked = bool(rows and rows[0] == FLAT_HEADER)
        rows = rows[1:] if marked else rows
        stripped = [strip_comment(raw) for raw in rows]
        sections = ["".join(part if quoted else INLINE_SECTION.sub("\n\n", part)
                            for quoted, part in word_parts(line))
                    if ";;" in line else line for line in stripped]
        self.flat = flat or marked or sections != stripped
        self.source = source
        for n, (raw, line) in enumerate(zip(rows, sections), 2 if marked else 1):
            line, mapping = expand(line, flat=self.flat)
            if mapping is not None:
                self.columns[n] = mapping
            offset = 0
            lines = line.split("\n")
            for i, logical in enumerate(lines):
                code = logical.strip()
                if code:
                    col = offset + len(logical) - len(logical.lstrip())
                    if code.startswith(">") and not self.sections and not section:
                        target = code[1:]
                        if target.isascii() and target.isdigit():
                            for i, digit in enumerate(target, col + 1):
                                pos = self.position(n, i)
                                if digit not in BUNDLED_PATHS:
                                    self.fail("unknown bundled module index", pos)
                                self.imports.append((BUNDLED_PATHS[digit], pos))
                        elif MODULE.fullmatch(target):
                            self.imports.append((target, self.position(n, col)))
                        else:
                            self.fail("expected a root-relative module name after >", self.position(n, col))
                    else:
                        section.append((n, col, code))
                elif (i < len(lines) - 1 or not raw.strip()) and section:
                    self.sections.append(section)
                    section = []
                offset += len(logical) + 1
            if self.flat and section:
                self.sections.append(section)
                section = []
        if section:
            self.sections.append(section)

    def position(self, row, col):
        return (self.unit << 64) | (row << 32) | col

    def fail(self, message, pos, *, code=None, replacement=None, width=0, edit_at=None, expected_text=()):
        row, col = divmod(pos & ((1 << 64) - 1), 1 << 32)
        start = col if edit_at is None else edit_at & ((1 << 32) - 1)
        end = start + width
        if row in self.columns:
            columns = self.columns[row]
            col, start, end = (min(index, len(columns) - 1) for index in (col, start, end))
            if (start and columns[start - 1] == columns[start]) or (end and columns[end - 1] == columns[end]):
                replacement = None  # A source edit cannot split the expansion of a glyph.
            col, start, end = columns[col], columns[start], columns[end]
        if expected_text and self.source.splitlines()[row - 1][start:end] not in expected_text:
            replacement = None
        edit = (start + 1, end + 1, replacement) if replacement is not None else None
        raise TapeError(message, self.path, row, col + 1, code=code, edit=edit)

    def redundant_widen(self, message, pos, opcode):
        if pos >> 32 == opcode >> 32:
            self.fail(message, pos, code="redundant_widen", replacement="", width=2,
                      edit_at=opcode, expected_text=(r"\W", "왕"))
        self.fail(message, pos, code="redundant_widen")

    def headers(self):
        headers = []
        for header, *lines in self.sections:
            row, col, text = header
            pos = self.position(row, col)
            if not headers and text.startswith("."):
                lines.insert(0, header)
                text = "0"
            match = HEADER.fullmatch(text)
            prefix = DIGITS.match(text)
            if not match and (repeated := REPEATED_VIEW_MARKER.match(text)):
                self.fail("group read-only byte registers after one apostrophe, e.g. 'ab",
                          pos + repeated.start("extra"), code="view_group", replacement="", width=1)
            if not self.flat and not lines and not match:
                header, separator, body = text.partition(" ")
                typed = HEADER.fullmatch(header) if separator and body.strip() else None
                if typed and any(typed.groups()[1:]):
                    self.fail("named or typed function with an inline body uses compact layout", pos)
            external_header = match and (match[2] or "").startswith("+")
            typed_header = match and any(match.groups()[2:])
            anonymous = match and match[2] == "-"
            if not lines and prefix and prefix.end() < len(text) and not (external_header or typed_header or anonymous):
                suffix = text[prefix.end():]
                inline = suffix.lstrip()
                lines = [(row, col + len(text) - len(inline), inline)]
                match = HEADER.fullmatch(prefix[0])
            if not match:
                self.fail("expected arity followed by an optional function name", pos)
            (count, name, layout, writable, owning, err_args, opt_args, char_args, str_args,
             bool_args, string_args, signed_args, byte_args, half_args, word_args, float_args, double_args,
             signed_byte_args, signed_half_args, signed_word_args, array_args, result) = match.groups()
            arity = self.small_int(count, pos)
            if arity > 65535:
                self.fail("function arity exceeds 65535", pos)
            def indices(spec):
                return tuple(self.small_int(reg[1:], pos) if reg.startswith("$") else ord(reg) - ord("a")
                             for reg in REGISTER.findall(spec or ""))

            mutable = indices(writable)
            spans = indices(layout) + mutable
            owners = indices(owning)
            tagged = tuple(sorted([(i, "result") for i in indices(err_args)]
                                  + [(i, "option") for i in indices(opt_args)] + [(i, "char") for i in indices(char_args)]
                                  + [(i, "str") for i in indices(str_args)] + [(i, "bool") for i in indices(bool_args)]
                                  + [(i, "String") for i in indices(string_args)]
                                  + [(i, "i64") for i in indices(signed_args)]
                                  + [(i, "u8") for i in indices(byte_args)]
                                  + [(i, "u16") for i in indices(half_args)]
                                  + [(i, "u32") for i in indices(word_args)]
                                  + [(i, "f32") for i in indices(float_args)]
                                  + [(i, "f64") for i in indices(double_args)]
                                  + [(i, "i8") for i in indices(signed_byte_args)]
                                  + [(i, "i16") for i in indices(signed_half_args)]
                                  + [(i, "i32") for i in indices(signed_word_args)]
                                  + [(i, mode + ARRAY_CODES[code]) for mode, code, regs in ARRAY_HEADER.findall(array_args)
                                     for i in indices(regs)]
                                  + [(i, shape) for shape, regs in RECORD_HEADER.findall(array_args)
                                     for i in indices(regs)]
                                  + [(i, shape) for shape, regs in TAG_HEADER.findall(array_args)
                                     for i in indices(regs)]))
            if (any(shape not in TYPED_TAGS for shape, _ in TAG_HEADER.findall(array_args))
                    or result and result.startswith(("%q", "%r")) and result[1:] not in TYPED_TAGS):
                self.fail("invalid scalar tag layout", pos)
            typed = spans + owners + tuple(i for i, _ in tagged)
            if len(set(typed)) != len(typed) or any(i >= arity for i in typed):
                self.fail("invalid byte slice parameter layout", pos)
            name = name or "main"
            external = name.startswith("+")
            private = name.startswith("-")
            if external:
                name = name[1:]
                if lines:
                    self.fail("external declaration must have an empty body", pos)
            if private:
                name = name[1:]
            headers.append(Header(name, arity, external, pos, tuple(lines), tuple(sorted(spans)),
                                  tuple(sorted(mutable)), tuple(sorted(owners)), result == ",", private, name,
                                  {";": "result", "~": "option", "%R": "char", "%T": "str",
                                   "%B": "bool", "%S": "String", "%I": "i64", "%Y": "u8",
                                   "%K": "u16", "%Q": "u32", "%F": "f32", "%D": "f64",
                                   "%E": "i8", "%H": "i16", "%J": "i32"}.get(
                                       result, result[1:] if result and result.startswith(("%g", "%q", "%r"))
                                       else ARRAY_RESULT.get(result, "")),
                                  tagged))
        if not headers and not self.imports:
            self.fail("expected a function", self.position(1, 0))
        names = set()
        for h in headers:
            if not h.name:
                continue
            if h.name in names:
                self.fail(f"duplicate function {h.name!r}", h.pos)
            names.add(h.name)
        for i, h in enumerate(headers):
            if not h.name:
                name = f"_h0p{i}"
                while name in names:
                    name += "_"
                names.add(name)
                headers[i] = replace(h, name=name, symbol=name)
        return tuple(headers)

    def parse(self, headers=None, modules=()):
        if headers is not None or self.flat:
            return self.parse_layout(headers, modules)
        try:
            return self.parse_layout()
        except H0Error as original:
            if compact_candidate(self.source):
                try:
                    return Tape(self.source, self.path, self.unit, flat=True).parse_layout()
                except H0Error as compact:
                    raise layout_error(original, compact) from None
            raise original

    def parse_layout(self, headers=None, modules=()):
        standalone = headers is None
        if standalone:
            if self.imports:
                self.fail("load Tape imports through a file entry point", self.imports[0][1])
            headers = self.headers()
        functions = []
        for section, header in enumerate(headers):
            pos, lines = header.pos, header.lines
            used = set(range(header.arity))
            params = tuple(slot(i) for i in range(header.arity))
            index = 0

            def instruction(scope, tail=False, owner=pos):
                nonlocal index
                if index == len(lines):
                    self.fail("block count exceeds available lines", owner)
                row, col, line = lines[index]
                index += 1
                if line in {"W", "?", "@", REPEAT} and index < len(lines):
                    line += " " + lines[index][2]
                    index += 1
                if line.startswith(("W", "?", "@", REPEAT)) and "(" not in line:
                    opener = index
                    scalar_parts = r"[a-z0-9$+\-*/%&|^<>LGEDSTAOR_B!N~PZ\\]"
                    while opener < len(lines) and re.fullmatch(scalar_parts + r"+", lines[opener][2]):
                        opener += 1
                    if opener < len(lines) and re.match(scalar_parts + r"*\(", lines[opener][2]):
                        line += " " + " ".join(line for _, _, line in lines[index:opener + 1])
                        index = opener + 1
                return Line(self, headers, modules, line, self.position(row, col), section).statement(scope, tail, nested)

            def nested(count, scope, owner):
                nonlocal index
                if count is None:
                    result = []
                    while index < len(lines):
                        if lines[index][2] == ")":
                            index += 1
                            return tuple(result)
                        result.extend(instruction(scope, owner=owner))
                    self.fail("expected ) to close loop body", owner)
                if count > len(lines) - index:
                    self.fail("block count exceeds available lines", owner)
                result = []
                for _ in range(count):
                    result.extend(instruction(scope, owner=owner))
                return tuple(result)

            body = []
            while index < len(lines):
                body.extend(instruction(used, index == len(lines) - 1))
            functions.append(Node("extern" if header.external else "fn", (header.symbol, params, tuple(body)), pos,
                                  header.spans, header.mutable, header.owners, header.result,
                                  header.private or header.symbol != header.name, header.tag_result, header.tag_params))
        if standalone:
            return validate(functions, self.fail, redundant_widen=self.redundant_widen)
        return tuple(functions)

    def small_int(self, digits, pos):
        # Counts cannot exceed this source-addressable range.
        raw = digits.lstrip("0") or "0"
        if len(raw) > 9:
            self.fail("index or count is too large", pos)
        return int(raw)


class Line:
    def __init__(self, tape, headers, modules, text, pos, section):
        self.tape = tape
        self.headers = headers
        self.modules = modules
        self.text = text
        self.pos = pos
        self.section = section
        self.index = 0

    def fail(self, message, **details):
        self.tape.fail(message, self.pos + self.index, **details)

    def skip(self):
        while self.index < len(self.text) and self.text[self.index].isspace():
            self.index += 1

    def peek(self):
        self.skip()
        return self.text[self.index:self.index + 1]

    def take(self):
        char = self.peek()
        if not char:
            self.fail("expected an instruction operand")
        self.index += 1
        return char

    def digits(self):
        self.skip()
        match = DIGITS.match(self.text, self.index)
        if not match:
            self.fail("expected decimal digits")
        self.index = match.end()
        return match[0]

    def unsigned_word(self, pos):
        raw = self.digits().lstrip("0") or "0"
        if not UINT.fullmatch(raw) or int(raw) > MAX:
            self.tape.fail("literal exceeds u64", pos)
        return int(raw)

    def reg(self):
        self.skip()
        match = REGISTER.match(self.text, self.index)
        if not match:
            self.fail("expected a register")
        self.index = match.end()
        text = match[0]
        return self.tape.small_int(text[1:], self.pos + match.start()) if text.startswith("$") else ord(text) - ord("a")

    def expr(self):
        char = self.peek()
        pos = self.pos + self.index
        if self.text.startswith(ARRAY_ALLOC, self.index):
            self.index += len(ARRAY_ALLOC)
            element = ARRAY_CODES.get(self.take())
            if element is None:
                self.fail("expected an owned array type")
            return Node("array_alloc", (element, self.expr()), pos)
        if self.text.startswith(RECORD_LITERAL, self.index):
            self.index += len(RECORD_LITERAL)
            owned, selection = self.peek() == "!", self.peek() == "@"
            if owned or selection:
                self.index += 1
            match = RECORD_CODES.match(self.text, self.index)
            if match is None:
                self.fail("expected field types after record literal opcode")
            shape = ("g" if owned else "p") + match[0]
            self.index = match.end()
            if selection:
                if self.take() != ";":
                    self.fail("expected ; after the selected record shape")
                return Node("record_at", (shape, self.expr(), self.expr()), pos)
            try:
                if self.text.startswith(BYTES_OPENER, self.index):
                    data = self.byte_literal(BYTES_OPENER)
                    check_record_payload(shape, data)
                    payload = data.hex()
                else:
                    items = self.literal_list("record")
                    payload = "" if owned and not items else encode_record_literal(shape, items)
            except ValueError as error:
                self.tape.fail(str(error), pos)
            return Node("record_new" if owned else "record_literal", (shape, payload), pos)
        if self.text.startswith(ARRAY_LITERAL, self.index):
            self.index += len(ARRAY_LITERAL)
            element = ARRAY_CODES.get(self.take())
            if element is None:
                self.fail("expected an array literal type")
            if self.text.startswith(BYTES_OPENER, self.index):
                data = self.byte_literal(BYTES_OPENER)
                try:
                    check_array_payload(element, data)
                except ValueError as error:
                    self.tape.fail(str(error), pos)
                return Node("array_literal", (element, data.hex()), pos)
            try:
                data = encode_array_literal(element, self.literal_list("array"))
            except ValueError as error:
                self.tape.fail(str(error), pos)
            return Node("array_literal", (element, data), pos)
        if self.text.startswith((r"\L", r"\A"), self.index):
            width = 32 if self.text[self.index + 1] == "L" else 64
            decimal = FIXED_DECIMAL.match(self.text, self.index + 2)
            if decimal is None:
                self.tape.fail(f"expected an f{width} decimal with a point", pos)
            try:
                bits = decimal_bits(decimal[0], width)
            except ValueError as error:
                self.tape.fail(str(error), pos)
            self.index = decimal.end()
            return Node("call", (f"f{width}_literal", (Node("num", (bits,), pos),)), pos)
        if self.text.startswith(STR_OPENER, self.index):
            data = Node("bytes", (self.byte_literal(STR_OPENER).hex(),), pos)
            return Node("call", ("str", (data,)), pos)
        if self.text.startswith(CHAR_OPENER, self.index):
            data = self.byte_literal(CHAR_OPENER)
            try:
                scalar = data.decode("utf-8")
            except UnicodeDecodeError:
                self.tape.fail("character literal must contain one Unicode scalar", pos)
            if len(scalar) != 1:
                self.tape.fail("character literal must contain one Unicode scalar", pos)
            return Node("call", ("char", (Node("num", (ord(scalar),), pos),)), pos)
        if self.text.startswith(WORD_OPENER, self.index):
            data = self.byte_literal(WORD_OPENER)
            if len(data) > 8:
                self.fail("packed byte literal exceeds eight bytes")
            return Node("num", (int.from_bytes(data, "little"),), pos)
        if self.text.startswith(BYTES_OPENER, self.index):
            return Node("bytes", (self.byte_literal(BYTES_OPENER).hex(),), pos)
        if self.text.startswith(r"\v", self.index):
            self.index += 2
            return Node("tail", (self.expr(), self.expr()), pos)
        if self.text.startswith((r"\m", r"\k", r"\j"), self.index):
            operation = self.text[self.index + 1]
            self.index += 2
            if operation == "m" and not "0" <= self.peek() <= "9":
                self.fail("expected an unsigned mask index from 0 to 446", code="mask_index")
            value = self.unsigned_word(pos)
            try:
                value = compact_word(operation, value)
            except ValueError as error:
                self.tape.fail(str(error), pos)
            return Node("num", (value,), pos)
        if char and ("a" <= char <= "z" or char == "$"):
            return Node("var", (slot(self.reg()),), pos)
        if char and "0" <= char <= "9":
            return Node("num", (self.unsigned_word(pos),), pos)
        char = self.take()
        if char in BIN:
            left, right = self.expr(), self.expr()
            if char == "&" and left.kind == "num" and left.args[0] in MASK_PREFIXES and right.kind != "num":
                left, right = right, left
            return Node("bin", (BIN[char], left, right), pos)
        if char in UN:
            return Node("un", (UN[char], self.expr()), pos)
        if char in VARIANTS:
            return Node("variant", (char, () if char == "J" else (self.expr(),)), pos)
        if char == "Z":
            return Node("len", (self.expr(),), pos)
        if char == "B":
            return Node("load", (self.expr(), self.expr()), pos)
        if char == "V":
            return Node("slice", (self.expr(), self.expr(), self.expr()), pos)
        if char == "M":
            return Node("alloc", (self.expr(),), pos)
        if char == "U":
            return Node("move", (slot(self.reg()),), pos)
        if char == "\\":
            char += self.take()
        if char == "\\T":
            family = self.take()
            if family not in {"q", "r"}:
                self.fail("expected a tag layout")
            code = self.take()
            tag = family + code + (self.take() if family == "r" or code == "a" else "")
            ctor = self.take()
            if tag not in TYPED_TAGS or ctor not in VARIANTS:
                self.fail("invalid typed constructor")
            return Node("typed_variant", (tag, ctor, () if ctor == "J" else (self.expr(),)), pos)
        if char in {"\\Z", "\\B", "\\a"}:
            char += self.take()
        if char == FLOAT_CAST_PREFIX:
            name = FLOAT_CAST_CODES.get(self.take())
            if name is None:
                self.tape.fail("unknown numeric conversion", pos)
            return Node("call", (name, (self.expr(),)), pos)
        if char == "\\y":
            value = Node("call", ("pop", (self.expr(),)), pos)
            return Node("bin", ("&", value, Node("num", (1,), pos)), pos)
        if char == "\\e":
            value = self.expr()
            shift = self.tape.small_int(self.digits(), pos)
            if shift > 63:
                self.tape.fail("sign extension shift exceeds 63", pos)
            count = Node("num", (shift,), pos)
            return Node("call", ("sar", (Node("bin", ("<<", value, count), pos), count)), pos)
        if char in INTR:
            name = INTR[char]
            arity = INTRINSICS[name]
        elif char == ":" and (relative := self.text[self.index:self.index + 1]) in RELATIVE_CALL:
            self.index += 1
            index = self.section + RELATIVE_CALL[relative]
            if not 0 <= index < len(self.headers):
                self.tape.fail("relative call leaves the local function sections", pos)
            header = self.headers[index]
            name, arity = header.symbol, header.arity
        elif char in MODULE_CALLS:
            index, ordinal = MODULE_CALLS[char]
            header = self.module_header(index, ordinal, pos)
            name, arity = header.symbol, header.arity
        elif char == ":" and (match := EXPORT.match(self.text, self.index)):
            self.index = match.end()
            header = next((h for h in self.headers if h.name == match[0]), None)
            if header is None:
                self.tape.fail(f"unknown function {match[0]!r}", pos)
            name, arity = header.symbol, header.arity
        elif char == ":":
            index = self.tape.small_int(self.digits(), pos)
            if self.text[self.index:self.index + 1] == ".":
                self.index += 1
                match = EXPORT.match(self.text, self.index)
                if match:
                    self.index = match.end()
                    member = match[0]
                else:
                    member = self.tape.small_int(self.digits(), pos)
                header = self.module_header(index, member, pos)
            else:
                if index >= len(self.headers):
                    self.tape.fail(f"unknown function index {index}", pos)
                header = self.headers[index]
            name, arity = header.symbol, header.arity
        else:
            self.tape.fail(f"unknown expression opcode {char!r}", pos)
        operands = (self.arguments(arity) if char == ":" or char in MODULE_CALLS
                    else tuple(self.expr() for _ in range(arity)))
        return Node("call", (name, operands), pos)

    def module_header(self, index, member, pos):
        if index >= len(self.modules):
            self.tape.fail(f"unknown module index {index}", pos)
        module = self.modules[index]
        if isinstance(member, int):
            header = module[member] if member < len(module) else None
        else:
            header = next((h for h in module if h.name == member), None)
        if not header or header.private or header.external:
            self.tape.fail("unknown or private module function", pos)
        return header

    def byte_literal(self, opener):
        start = self.index + len(opener)
        match = BYTE_LITERAL.match(self.text, start)
        if not match:
            self.fail("unterminated packed byte literal" if opener == WORD_OPENER else "unterminated byte literal")
        self.index = match.end()
        try:
            is_bytes = opener == BYTES_OPENER
            return decode_bytes(self.text[start:self.index - 1], repeat=is_bytes,
                                fragments=BYTE_FRAGMENTS if is_bytes else None, dense=is_bytes)
        except ValueError as error:
            self.fail(str(error))

    def literal_list(self, kind):
        end = self.text.find(";", self.index)
        if end < 0:
            self.fail(f"expected ; after {kind} literal")
        body = self.text[self.index:end]
        self.index = end + 1
        return body.split(",") if body else ()

    def arguments(self, arity):
        args = []
        while len(args) < arity:
            marker = self.peek()
            if marker not in ("'", "`", '"'):
                args.append(self.expr())
                continue
            pos = self.pos + self.index
            self.take()
            remaining = arity - len(args)
            count = remaining if marker == "'" else 2 if marker == '"' else self.tape.small_int(self.digits(), pos)
            if not 1 <= count <= remaining:
                self.tape.fail("forwarding count exceeds the remaining call arguments or is zero", pos)
            args.extend(Node("var", (slot(i),), pos) for i in range(len(args), len(args) + count))
        return tuple(args)

    def end(self):
        if self.peek():
            self.fail("extra input after instruction")

    def leaf(self, used, tail):
        pos = self.pos + self.index
        code = self.peek()
        parallel = re.fullmatch(
            rf"([a-z]),([a-z])=({SCALAR_OPERAND}),({SCALAR_OPERAND})[ \t\r]*",
            self.text[self.index:],
        )
        if parallel:
            left, right, first, second = parallel.groups()
            registers = tuple(ord(reg) - ord("a") for reg in (left, right))
            if registers[0] == registers[1] or any(reg not in used for reg in registers):
                self.fail("parallel assignments require two distinct existing registers")
            self.index += parallel.end()
            return Node("set_pair", (*map(slot, registers), scalar_infix(first, pos, self.tape.fail),
                                     scalar_infix(second, pos, self.tape.fail)), pos)
        assignment = re.fullmatch(
            rf"([a-z])=({SCALAR_ARITHMETIC}|{SCALAR_OPERAND})[ \t\r]*",
            self.text[self.index:],
        )
        if assignment and not tail:
            destination, value = assignment.groups()
            register = ord(destination) - ord("a")
            used.add(register)
            self.index += assignment.end()
            return Node("set", (slot(register), "=", scalar_infix(value, pos, self.tape.fail)), pos)
        prefixed = re.match(r"([a-z])=(?=[^a-z0-9])", self.text[self.index:])
        if prefixed and not tail:
            register = ord(prefixed[1]) - ord("a")
            self.index += prefixed.end()
            value = self.expr()
            used.add(register)
            return Node("set", (slot(register), "=", value), pos)
        if self.text.startswith(r"\=", self.index):
            self.index += 2
            left, right = self.reg(), self.reg()
            if left == right or left not in used or right not in used:
                self.fail("parallel assignments require two distinct existing registers")
            return Node("set_pair", (slot(left), slot(right), self.expr(), self.expr()), pos)
        if self.text.startswith(r"\Q", self.index):
            code = self.text[self.index:self.index + 3]
            if code not in TAPE_BULK:
                self.tape.fail("expected a word store width of 2, 4 or 8 bytes", pos)
        if code == "X":
            self.take()
            return Node("store", (slot(self.reg()), self.expr(), self.expr()), pos)
        if code in TAPE_BULK:
            operation = TAPE_BULK[code]
            self.index += len(code)
            target = slot(self.reg())
            return Node(operation, (target, *(self.expr() for _ in range(BULK[operation]))), pos)
        if code == "Y":
            self.take()
            return Node("do", (self.expr(),), pos)
        if code in TAPE_JUMPS:
            self.take()
            suffix = self.peek()
            depth = self.tape.small_int(self.digits(), pos) if suffix and suffix.isascii() and suffix.isdigit() else 0
            if depth > 65535:
                self.tape.fail("expected a loop depth from 0 to 65535", pos)
            return Node(TAPE_JUMPS[code], (depth,), pos)
        if code == ";":
            self.take()
            value = self.expr()
            reg = fresh(used)
            used.add(reg)
            return Node("trybind", (slot(reg), value), pos)
        if code == "." or tail:
            if code == ".":
                self.take()
            self.skip()
            infix = re.fullmatch(
                rf"({REGISTER_PAIR_EXPR}|{SCALAR_ARITHMETIC})[ \t\r]*",
                self.text[self.index:],
            )
            if infix:
                self.index += infix.end()
                return Node("ret", (scalar_infix(infix[1], pos, self.tape.fail),), pos)
            return Node("ret", (self.expr(),), pos)
        if code == ":" or code in MODULE_CALLS:
            return Node("do", (self.expr(),), pos)
        if code in COMPOUND:
            op = COMPOUND[self.take()]
            reg = self.reg()
        else:
            op = "="
            reg = self.reg()
        rt = self.expr()
        if op == "=":
            used.add(reg)
        return Node("set", (slot(reg), op, rt), pos)

    def statement(self, used, tail, nested):
        code = self.peek()
        pos = self.pos + self.index
        if self.text.startswith(RECORD_EDIT, self.index):
            code = RECORD_EDIT
        if self.text.startswith(REPEAT, self.index):
            code = REPEAT
        if self.text.startswith(DISPATCH, self.index):
            self.index += len(DISPATCH)
            selector = Node("var", (slot(self.reg()),), pos)
            branches = []
            while self.peek() not in ("", ";"):
                test = Node("bin", ("==", selector, Node("num", (len(branches),), pos)), pos)
                result = Node("ret", (self.expr(),), pos)
                branches.append(Node("if", (test, (result,), ()), pos))
            if not branches or self.peek() != ";":
                self.fail("expected dispatch arms followed by ; and a default")
            self.take()
            fallback = Node("ret", (self.expr(),), pos)
            self.end()
            return (*branches, fallback)
        if code in {"C", "["}:
            self.take()
            value = self.expr()
            counts = (1, 1) if not self.peek() else (
                self.tape.small_int(self.digits(), pos), self.tape.small_int(self.digits(), pos))
            self.end()
            bind = fresh(used)
            ok = nested(counts[0], used | {bind}, pos)
            is_result = code == "C"
            error = nested(counts[1], used | {bind} if is_result else used.copy(), pos)
            return (Node("match", ("result" if is_result else "option", value, slot(bind), ok,
                                   slot(bind) if is_result else "", error), pos),)
        if code == "Q":
            self.take()
            view = None
            widened = False
            if self.peek() == "@":
                self.take()
                if self.peek() == "+":
                    self.take()
                    widened = True
                view = Node("var", (slot(self.reg()),), pos)
            if self.peek() == ";":
                self.take()
                initial = self.expr()
            else:
                initial = Node("num", (0,), pos)
            index_slot = fresh(used)
            index = slot(index_slot)
            prefix = ()
            test = None
            if view is not None:
                limit = Node("len", (view,), pos)
                element = slot(fresh(used | {index_slot}))
                load = Node("load", (view, Node("var", (index,), pos)), pos)
                if widened:
                    load = Node("call", ("widen", (load,)), pos)
                prefix = (Node("set", (element, "=", load), pos),)
                if self.peek() == "?":
                    self.take()
                    test = self.expr()
                value = self.expr()
            elif self.peek() == "'":
                self.take()
                view = Node("var", (slot(self.reg()),), pos)
                limit = Node("len", (view,), pos)
                value = Node("load", (view, Node("var", (index,), pos)), pos)
            else:
                limit, value = self.expr(), self.expr()
            acc = "_q"
            result = Node("var", (acc,), pos)
            if (next_char := self.peek()) and "0" <= next_char <= "9":
                result = Node("bin", ("&", result, self.expr()), pos)
            self.end()
            update = Node("set", (acc, "+=", value), pos)
            if test is not None:
                update = Node("if", (test, (update,), ()), pos)
            return (
                Node("set", (acc, "=", initial), pos),
                Node("for", (index, limit, (*prefix, update)), pos),
                Node("ret", (result,), pos),
            )
        if self.text.startswith(("\\f", "\\g"), self.index):
            returns = self.text[self.index + 1] == "f"
            self.index += 2
            initial, limit, step = self.expr(), self.expr(), self.expr()
            self.end()
            accumulator = fresh(used)
            acc, index = slot(accumulator), slot(fresh(used | {accumulator}))
            loop = (
                Node("set", (acc, "=", initial), pos),
                Node("for", (index, limit, (Node("set", (acc, "=", step), pos),)), pos),
            )
            if returns:
                return (*loop, Node("ret", (Node("var", (acc,), pos),), pos))
            used.add(accumulator)
            return loop
        if self.text.startswith("\\p", self.index):
            self.index += 2
            decision = self.take()
            if decision not in ("0", "1", "2", "3"):
                self.fail("expected a predicate mode from 0 through 3")
            end, test = self.expr(), self.expr()
            self.end()
            counter = fresh(used)
            index = slot(counter)
            prefix = ()
            if decision == "3":
                if end.kind != "len" or end.args[0].kind != "var":
                    self.fail("reverse predicate needs the length of a named byte view")
                index = slot(fresh(used | {counter}))
                last = Node("bin", ("-", end, Node("num", (1,), pos)), pos)
                absolute = Node("bin", ("-", last, Node("var", (slot(counter),), pos)), pos)
                prefix = (Node("set", (index, "=", absolute), pos),)
            if decision in ("2", "3"):
                matched = Node("variant", ("H", (Node("var", (index,), pos),)), pos)
                exhausted = Node("variant", ("J", ()), pos)
            else:
                matched = Node("num", (int(decision),), pos)
                exhausted = Node("num", (1 - int(decision),), pos)
            yes = Node("ret", (matched,), pos)
            no = Node("ret", (exhausted,), pos)
            return Node("for", (slot(counter), end, (*prefix, Node("if", (test, (yes,), ()), pos))), pos), no
        if code not in CONTROL and code != REPEAT:
            leaf = self.leaf(used, tail)
            self.end()
            return (leaf,)
        self.index += len(code)
        if code == RECORD_EDIT:
            layout = RECORD_CODES.match(self.text, self.index)
            if layout is None:
                self.fail("expected field types after record edit opcode")
            shape = "w" + layout[0]
            self.index = layout.end()
            if self.take() != ";":
                self.fail("expected ; after the editable record shape")
        source = self.reg() if code in {"K", RECORD_EDIT} else None
        test = self.expr()
        scope = used.copy()
        if code == "@":
            index = fresh(used)
            scope.add(index)
        if code == "K":
            left = fresh(scope)
            scope.add(left)
            right = fresh(scope)
            scope.add(right)
        if code == RECORD_EDIT:
            row = fresh(scope)
            scope.add(row)
        rest = self.peek()
        if rest == "(" and code in {"W", "?", "@", REPEAT}:
            self.index += 1
            first = ()
            if self.text[self.index:].strip():
                line = Line(self.tape, self.headers, self.modules, self.text[self.index:],
                            self.pos + self.index, self.section)
                first = line.statement(scope, False, nested)
            body = first + nested(None, scope, pos)
            kind = "repeat" if code == REPEAT else CONTROL[code]
            if code == "@":
                args = slot(index), test, body
            elif code == "?":
                args = test, body, ()
            else:
                args = test, body
            return (Node(kind, args, pos),)
        counts = []
        maximum = 2 if code == "?" else 1
        while rest and rest.isascii() and rest.isdigit() and len(counts) < maximum:
            counts.append(self.tape.small_int(self.digits(), self.pos + self.index))
            rest = self.peek()
        if rest:
            if counts:
                if self.tape.flat:
                    self.fail("expected SP after block count", code="block_space", replacement=" ")
                self.fail("expected end of line after block count")
            if rest in CONTROL or rest == "Q" or self.text.startswith(("\\f", "\\g", "\\p", REPEAT, DISPATCH, RECORD_EDIT), self.index):
                self.fail("expected a line count or an inline update or return")
            yes = (self.leaf(scope, False),)
            self.end()
        else:
            yes = nested(counts[0] if counts else 1, scope, pos)
        kind = "repeat" if code == REPEAT else CONTROL[code]
        if code == "@":
            args = slot(index), test, yes
        elif code == "K":
            args = slot(source), test, slot(left), slot(right), yes
        elif code == RECORD_EDIT:
            args = slot(source), shape, test, slot(row), yes
        elif code == "?":
            no = nested(counts[1], used.copy(), pos) if len(counts) == 2 else ()
            args = test, yes, no
        else:
            args = test, yes
        return (Node(kind, args, pos),)


def array_forms(element, payload, *, ascii_only=False):
    if record_layout(element):
        prefix = RECORD_LITERAL + ("!" if owned_record(element) else "") + element[1:]
        items = record_literal_items(element, payload) if payload else ()
    else:
        prefix = ARRAY_SPELLINGS[element]
        items = array_literal_items(element, payload)
    yield prefix + ",".join(items) + ";"
    if not payload:
        return
    data = bytes.fromhex(payload)
    yield prefix + BYTES_OPENER[:-1] + quote_bytes(data, ascii_only=ascii_only, compact_runs=True)
    encoded = b64encode(data).decode("ascii").rstrip("=")
    yield prefix + BYTES_OPENER + r"\z" + encoded + ';"'


def has_return_table(statements):
    return any(node.kind in {"if", "ret"} and return_table(statements, i)
               for i, node in enumerate(statements))


SECTION_OPTIONS = {name: 1 << i for i, name in enumerate((
    "fold", "inline", "compact_loops", "compact_folds", "compact_extensions", "compact_updates",
    "relative_calls", "forward_calls", "compact_words", "compact_runs", "compact_parity", "implicit_effects",
    "prefix_masks",
))}


def section_dependencies(fn, imports, intrinsic):
    """Identify the layout choices an unchanged function can observe."""
    kinds, callees, constants = set(), {}, {}
    updates = parity = masks = False
    for node in walk_nodes(fn.args[2]):
        kind, args = node.kind, node.args
        kinds.add(kind)
        if kind == "call":
            callees[args[0]] = None
        elif kind == "num":
            constants[args[0]] = None
        elif kind == "set":
            updates |= args[1] == "=" and args[2].kind == "bin"
            masks |= args[1] == "&="
        elif kind == "bin":
            parity |= args[1].kind == "call" and population_parity(node) is not None
            masks |= args[0] == "&"
    local = tuple(name for name in callees if name not in imports and name not in intrinsic)
    imported = any(name in imports for name in callees)
    counted = "for" in kinds
    dispatch = has_return_table(fn.args[2])
    choices = (
        counted or dispatch, fn.kind != "extern", counted or "while" in kinds, counted or dispatch,
        "sar" in callees, updates,
        bool(local), bool(local) or imported, any(map(packed_word, constants)), "bytes" in kinds, parity,
        "do" in kinds, masks,
    )
    flags = sum(bit for bit, used in zip(SECTION_OPTIONS.values(), choices) if used)
    return flags, local, tuple(constants), imported


def pack(functions, *, fold=True, inline=True, compact_loops=False, compact_folds=False, compact_extensions=True,
         compact_updates=False, relative_calls=False, forward_calls=False, compact_words=False, imports=None,
         ascii_only=False, compact_runs=True, compact_parity=True, number_spellings=None, implicit_effects=False,
         section_cache=None, prefix_masks=False, choose_array=None):
    """Emit Tape with deterministic positional names and optional compact instructions."""
    calls = {fn.args[0]: i for i, fn in enumerate(functions)}
    callbacks = callback_targets(functions)
    used_modules = {}
    imports = imports or {}
    binary = {op: code for code, op in BIN.items()}
    unary = {op: code for code, op in UN.items()}
    intrinsic = {name: code for code, name in INTR.items()}
    signed = {name: binary[op] for op, name in SIGNED_OPERATORS.items()}
    narrow = {name: key for key, name in NARROW_OPERATORS.items()}

    def signed_literal(node):
        if node.kind == "call" and node.args[0] == "signed_bits":
            literal, = node.args[1]
            if fits_i64_literal(literal):
                return literal
        return None

    def narrow_literal(node, width):
        if node.kind == "call" and node.args[0] == width:
            literal, = node.args[1]
            if fits_narrow_literal(literal, width):
                return literal
        return None
    updates = {op: code for code, op in COMPOUND.items()}
    relative_code = {delta: ":" + suffix for suffix, delta in RELATIVE_CALL.items()}

    def join(*parts):
        result = ""
        for part in parts:
            # A decimal may follow another decimal (a literal, call index or extended register).
            if result and result[-1].isdigit() and part and part[0].isdigit():
                result += " "
            result += part
        return result

    float_cast_codes = {name: FLOAT_CAST_PREFIX + code for code, name in FLOAT_CAST_CODES.items()}

    def expr(node, scope):
        kind, a = node.kind, node.args
        if kind == "num":
            if number_spellings and a[0] in number_spellings:
                return number_spellings[a[0]]
            if compact_words and (word := packed_word(a[0])):
                return word
            return str(a[0])
        if kind == "bytes":
            return BYTES_OPENER[:-1] + quote_bytes(bytes.fromhex(a[0]), ascii_only=ascii_only,
                                                   compact_runs=compact_runs)
        if kind in {"array_literal", "record_literal", "record_new"}:
            return choose_array(*a) if choose_array is not None else next(array_forms(*a))
        if kind == "record_at":
            return join(RECORD_LITERAL + "@" + a[0][1:] + ";", expr(a[1], scope), expr(a[2], scope))
        if kind == "record_bytes":
            return join("\\u", expr(a[0], scope))
        if kind in {"array_alloc", "array_clone"}:
            return join(ARRAY_ALLOC_SPELLINGS[a[0]], expr(a[1], scope))
        if kind == "var":
            return spelling(scope[a[0]])
        if kind == "un":
            return unary[a[0]] + expr(a[1], scope)
        if kind == "bin":
            if compact_parity and a[1].kind == "call" and (operand := population_parity(node)):
                return r"\y" + expr(operand, scope)
            if prefix_masks and a[0] == "&" and a[1].kind != "num" and a[2].kind == "num" and a[2].args[0] in MASK_PREFIXES:
                return join(f"&{a[2].args[0]}", expr(a[1], scope))
            return join(binary[a[0]], expr(a[1], scope), expr(a[2], scope))
        if kind in {"len", "load", "slice", "tail", "array_len", "array_load", "array_slice", "array_tail", "record_load"}:
            access = kind.removeprefix("array_").removeprefix("record_")
            code = {"len": "Z", "load": "B", "slice": "V", "tail": r"\v"}[access]
            return join(code, *(expr(arg, scope) for arg in a))
        if kind == "alloc":
            return "M" + expr(a[0], scope)
        if kind == "move":
            return "U" + spelling(scope[a[0]])
        if kind == "variant":
            return a[0] + (expr(a[1][0], scope) if a[1] else "")
        if kind == "typed_variant":
            tag, ctor, payload = a
            return "\\T" + tag + ctor + (expr(payload[0], scope) if payload else "")
        name = a[0]
        if name in float_cast_codes:
            return float_cast_codes[name] + expr(a[1][0], scope)
        if name in FLOAT_BINARY:
            return join(binary[FLOAT_BINARY[name]], *(expr(arg, scope) for arg in a[1]))
        if name in {"f32_neg", "f64_neg"}:
            return "N" + expr(a[1][0], scope)
        if name in {"f32_literal", "f64_literal"}:
            bits = a[1][0]
            width = FLOAT_WIDTHS[name]
            if decimal := short_decimal(bits.args[0], width):
                return (r"\L" if width == 32 else r"\A") + decimal
            return (r"\V" if width == 32 else r"\E") + expr(bits, scope)
        if name in narrow:
            width, operator, count = narrow[name]
            operands = a[1]
            if count == 1:
                return unary[operator] + expr(operands[0], scope)
            left, right = operands
            if operator not in {"<<", ">>"}:
                if literal := narrow_literal(right, width):
                    right = literal
                elif literal := narrow_literal(left, width):
                    left = literal
            return join(binary[operator], expr(left, scope), expr(right, scope))
        if name in signed:
            left, right = a[1]
            if name != "i64_sar":
                if literal := signed_literal(right):
                    right = literal
                elif literal := signed_literal(left):
                    left = literal
            return join(signed[name], expr(left, scope), expr(right, scope))
        if name in {"str_equal", "str_different", "str_byte_len"}:
            code = {"str_equal": "E", "str_different": "D", "str_byte_len": "Z"}[name]
            return join(code, *(expr(arg, scope) for arg in a[1]))
        if name == "str" and a[1][0].kind == "bytes":
            return STR_OPENER[:-1] + quote_bytes(bytes.fromhex(a[1][0].args[0]), ascii_only=ascii_only,
                                                 compact_runs=compact_runs)
        if compact_extensions and name == "sar" and (extension := sign_extension(a[1])):
            value, bits = extension
            return join("\\e", expr(value, scope), str(64 - bits))
        if name in imports:
            module, export = imports[name]
            index = used_modules.setdefault(module, len(used_modules))
            if not ascii_only and isinstance(export, int) and index < len(MODULE_CALL_ROWS):
                row = MODULE_CALL_ROWS[index]
                if export < len(row):
                    return join(row[export], *arguments(a[1], scope))
            separator = "" if isinstance(export, int) else " "
            return join(f":{index}.{export}{separator}", *arguments(a[1], scope))
        if name in intrinsic:
            code = intrinsic[name]
        else:
            target = calls[name]
            code = relative_code.get(target - section) if relative_calls else None
            code = code or ":" + str(target)
        operands = (arguments(a[1], scope) if name not in intrinsic else (expr(arg, scope) for arg in a[1]))
        return join(code, *operands)

    def arguments(args, scope):
        index = 0
        while index < len(args):
            end = index
            if forward_calls:
                while end < len(args) and args[end].kind == "var" and scope[args[end].args[0]] == end:
                    end += 1
                if end == len(args):
                    yield "'"
                    break
                if end - index >= 3:
                    yield "`" + str(end - index)
                    index = end
                    continue
                if end - index == 2:
                    yield '"'
                    index = end
                    continue
            yield expr(args[index], scope)
            index += 1

    def mentions(node, name):
        return any(value.kind in {"var", "move"} and value.args == (name,) for value in walk_nodes(node))

    def fold_parts(first, loop, scope):
        if (first.kind, loop.kind) != ("set", "for"):
            return None
        name, op, initial = first.args
        var, end, steps = loop.args
        if op != "=" or name in scope or len(steps) != 1 or steps[0].kind != "set":
            return None
        target, update, value = steps[0].args
        if target != name:
            return None
        return name, initial, var, end, update, value

    def fold_instruction(code, parts, scope):
        name, initial, var, end, update, value = parts
        with_acc = scope | {name: fresh(set(scope.values()))}
        with_index = with_acc | {var: fresh(set(with_acc.values()))}
        if update != "=":
            value = Node("bin", (update[:-1], Node("var", (name,), value.pos), value), value.pos)
        return join(code, expr(initial, scope), expr(end, with_acc), expr(value, with_index))

    def element_reduction(nodes, scope):
        match nodes:
            case (Node("set", (acc, "=", initial)), Node("for", (index, bound, (
                    Node("set", (element, "=", read)), update))), Node("ret", (result,))):
                pass
            case _:
                return None
        if {acc, index, element} & scope.keys() or len({acc, index, element}) != 3:
            return None
        if bound.kind not in {"len", "array_len"} or not (load := element_fold_load(read)):
            return None
        view, = bound.args
        read, widened = load
        source, offset = read.args
        if (view.kind != "var" or view.args[0] not in scope
                or source.kind != "var" or source.args != view.args
                or offset.kind != "var" or offset.args != (index,)):
            return None
        mask = ()
        if result.kind == "bin" and result.args[0] == "&" and result.args[2].kind == "num":
            result, constant = result.args[1:]
            mask = (str(constant.args[0]),)
        if result.kind != "var" or result.args != (acc,):
            return None

        guard = None
        if update.kind == "if":
            guard, yes, no = update.args
            if no or len(yes) != 1 or mentions(guard, acc):
                return None
            update, = yes
        term = added_value(update, acc)
        if term is None or mentions(term, acc):
            return None
        with_index = scope | {index: fresh(set(scope.values()))}
        inner = with_index | {element: fresh(set(with_index.values()))}
        seed = () if initial.kind == "num" and initial.args == (0,) else (";", expr(initial, scope))
        predicate = ("?", expr(guard, inner)) if guard is not None else ()
        return join("Q@+" if widened else "Q@", expr(view, scope), *seed, *predicate, expr(term, inner), *mask)

    def reduction(nodes, scope):
        first, loop, ret = nodes
        if ret.kind != "ret" or (parts := fold_parts(first, loop, scope)) is None:
            return None
        name, initial, var, end, update, value = parts
        out = ret.args[0]
        mask = ()
        if out.kind == "bin" and out.args[0] == "&" and out.args[2].kind == "num":
            out, constant = out.args[1:]
            mask = (str(constant.args[0]),)
        if out.kind != "var" or out.args != (name,):
            return None
        if update == "=" and value.kind == "bin" and value.args[0] == "+":
            left, right = value.args[1:]
            if left.kind == "var" and left.args == (name,):
                update, value = "+=", right
        if update != "+=" or mentions(end, name) or mentions(value, name):
            return fold_instruction("\\f", parts, scope) if compact_folds and not mask else None
        scope_with_index = dict(scope)
        scope_with_index[var] = fresh(set(scope.values()))
        prefix = ("Q",) if initial.kind == "num" and initial.args == (0,) else ("Q;", expr(initial, scope))
        if (compact_loops and end.kind == "len" and end.args[0].kind == "var" and value.kind == "load"
                and value.args[0].kind == "var" and value.args[0].args == end.args[0].args
                and value.args[1].kind == "var" and value.args[1].args == (var,)):
            return join(*prefix, "'" + expr(end.args[0], scope), *mask)
        return join(*prefix, expr(end, scope), expr(value, scope_with_index), *mask)

    def block(nodes, inherited, root=False):
        scope = inherited.copy()
        instructions = []
        skip_loop = False
        for i, node in enumerate(nodes):
            if skip_loop:
                skip_loop = False
                continue
            if root and fold and compact_folds and node.kind in {"if", "ret"}:
                if table := return_table(nodes, i):
                    selector, arms, fallback = table
                    instructions.append([join(DISPATCH, spelling(scope[selector]),
                                              *(expr(arm, scope) for arm in arms), ";", expr(fallback, scope))])
                    break
            if fold and len(nodes) - i == 2 and node.kind == "for":
                var, end, steps = node.args
                following = nodes[i + 1]
                reverse = reverse_index(steps[0], end, var) if len(steps) == 2 else None
                reverse = reverse if reverse not in scope else None
                match (steps[1:] if reverse else steps), following:
                    case ((Node("if", (test, (Node("ret", (Node("num", (yes,)),)),), ())),),
                          Node("ret", (Node("num", (no,)),))) if not reverse and (yes, no) in {(0, 1), (1, 0)}:
                        loop_scope = scope | {var: fresh(set(scope.values()))}
                        instructions.append([join("\\p" + str(yes), expr(end, scope), expr(test, loop_scope))])
                        break
                    case ((Node("if", (test, (Node("ret", (Node("variant", ("H", (Node("var", (index,)),))),)),), ())),),
                          Node("ret", (Node("variant", ("J", ())),))) if index == (reverse or var):
                        loop_scope = scope | {var: fresh(set(scope.values()))}
                        if reverse:
                            loop_scope[reverse] = fresh(set(loop_scope.values()))
                        instructions.append([join("\\p3" if reverse else "\\p2", expr(end, scope), expr(test, loop_scope))])
                        break
            if fold and len(nodes) - i == 3:
                folded = (element_reduction(nodes[i:], scope) if compact_folds else None) or reduction(nodes[i:], scope)
                if folded:
                    instructions.append([folded])
                    break
            if fold and compact_folds and i + 1 < len(nodes) and (parts := fold_parts(node, nodes[i + 1], scope)):
                instructions.append([fold_instruction("\\g", parts, scope)])
                scope[parts[0]] = fresh(set(scope.values()))
                skip_loop = True
                continue
            kind, a = node.kind, node.args
            if kind == "ret":
                prefix = "" if root and i == len(nodes) - 1 else "."
                instructions.append([prefix + expr(a[0], scope)])
            elif kind == "set":
                name, op, value = a
                if compact_updates and op == "=" and name in scope and value.kind == "bin":
                    binary_op, left, right = value.args
                    update = binary_op + "="
                    if update in updates and left.kind == "var" and left.args == (name,):
                        op, value = update, right
                rhs = expr(value, scope)
                if name not in scope:
                    scope[name] = fresh(set(scope.values()))
                register = spelling(scope[name])
                instructions.append([join(updates.get(op, ""), register, rhs)])
            elif kind == "set_pair":
                left, right, first, second = a
                instructions.append([join(r"\=", spelling(scope[left]), spelling(scope[right]),
                                          expr(first, scope), expr(second, scope))])
            elif kind in {"store", "array_store", "record_store"}:
                view, index, value = a
                if kind in {"array_store", "record_store"}:
                    element = node.element_type
                    literal = (signed_literal(value) if element == "i64" else
                               narrow_literal(value, element) if element in INTEGER_WIDTHS else None)
                    if literal is not None:
                        value = literal
                instructions.append([join("X", spelling(scope[view]), expr(index, scope), expr(value, scope))])
            elif kind in BULK:
                opcode = next(code for code, operation in TAPE_BULK.items() if operation == kind)
                instructions.append([join(opcode, spelling(scope[a[0]]), *(expr(x, scope) for x in a[1:]))])
            elif kind == "do":
                operand = expr(a[0], scope)
                local = operand.startswith(":") and a[0].args[0] in calls
                implicit = (implicit_effects and (local or operand[:1] in MODULE_CALLS)
                            and (not root or i + 1 < len(nodes)))
                instructions.append([operand if implicit else "Y" + operand])
            elif kind in JUMPS:
                instructions.append([("'" if kind == "break" else "`") + (str(a[0]) if a[0] else "")])
            elif kind == "trybind":
                name, value = a
                operand = expr(value, scope)
                scope[name] = fresh(set(scope.values()))
                instructions.append([";" + operand])
            elif kind == "match":
                match_type, value, yes_name, yes_body, no_name, no_body = a
                bind = fresh(set(scope.values()))
                yes = block(yes_body, scope | {yes_name: bind})
                no = block(no_body, (scope | {no_name: bind}) if no_name else scope)
                head = ("C" if match_type == "result" else "[") + expr(value, scope)
                if len(yes) != 1 or len(no) != 1:
                    head = f"{head.rstrip()} {len(yes)} {len(no)}"
                instructions.append([head, *(line for instr in yes + no for line in instr)])
            else:
                yes_scope = scope.copy()
                if kind == "for":
                    var, test, body = a
                    code = "@"
                    no = []
                    yes_scope[var] = fresh(set(scope.values()))
                elif kind in {"split", "array_split"}:
                    source, test, left, right, body = a
                    code = "K" + spelling(scope[source])
                    no = []
                    yes_scope[left] = fresh(set(yes_scope.values()))
                    yes_scope[right] = fresh(set(yes_scope.values()))
                elif kind == "record_edit":
                    source, shape, test, row, body = a
                    code = RECORD_EDIT + shape[1:] + ";" + spelling(scope[source])
                    no = []
                    yes_scope[row] = fresh(set(scope.values()))
                elif kind == "if":
                    test, body, otherwise = a
                    code = "?"
                    no = block(otherwise, scope)
                else:
                    test, body = a
                    if compact_loops and kind == "while":
                        test, body = flatten_byte_scan(test, body, scope) or (test, body)
                    code = REPEAT if kind == "repeat" else "W"
                    no = []
                yes = block(body, yes_scope)
                head = join(code, expr(test, scope))
                if (inline and not no and len(yes) == 1 and len(yes[0]) == 1
                        and yes[0][0][0] not in "@?WQKC[" and not yes[0][0].startswith(("\\f", "\\g", "\\p", REPEAT, RECORD_EDIT))):
                    instructions.append([head + yes[0][0]])
                else:
                    if no:
                        head = f"{head.rstrip()} {len(yes)} {len(no)}"
                    elif len(yes) != 1:
                        head = f"{head.rstrip()} {len(yes)}"
                    instructions.append([head, *(line for instr in yes + no for line in instr)])
        return instructions

    if section_cache is not None:
        cached_sections, section_ids, dependencies = section_cache
        choices = (fold, inline, compact_loops, compact_folds, compact_extensions, compact_updates,
                   relative_calls, forward_calls, compact_words, compact_runs, compact_parity, implicit_effects,
                   prefix_masks)
        layout = sum(bit for bit, enabled in zip(SECTION_OPTIONS.values(), choices) if enabled)

    sections = []
    for section, fn in enumerate(functions):
        if section_cache is not None:
            identity = section_ids[section]
            if identity not in dependencies:
                dependencies[identity] = section_dependencies(fn, imports, intrinsic)
            flags, callees, constants, imported = dependencies[identity]
            previous_imports = tuple(used_modules) if imported else ()
            # Only referenced local targets, used number spellings and reachable
            # import slots can affect this section. The format is fixed per run.
            positions = tuple(map(calls.get, callees))
            literals = tuple(number_spellings.get(n) for n in constants) if number_spellings else ()
            if not any(literals):
                literals = ()
            key = identity, section, layout & flags, positions, literals, previous_imports
            if (saved := cached_sections.get(key)) is not None:
                text, added_imports = saved
                for module in added_imports:
                    used_modules[module] = len(used_modules)
                sections.append(text)
                continue
        name, params, body = fn.args
        is_external = fn.kind == "extern"
        if is_external:
            label = "+" + name
        elif fn.internal:
            label = "-" + (name if name in callbacks else "")
        else:
            label = "" if name == "main" else name
        shared = [i for i in fn.byte_params if i not in fn.mut_params]
        if shared:
            label += "'" + "".join(map(spelling, shared))
        if fn.mut_params:
            label += '"' + "".join(map(spelling, fn.mut_params))
        if fn.owner_params:
            label += "`" + "".join(map(spelling, fn.owner_params))
        for symbol, family in (("[", "result"), ("]", "option"), ("%C", "char"), ("%W", "str"), ("%B", "bool"),
                               ("%S", "String"), ("%I", "i64"), ("%Y", "u8"), ("%K", "u16"), ("%Q", "u32"),
                               ("%F", "f32"), ("%D", "f64"), ("%E", "i8"), ("%H", "i16"), ("%J", "i32")):
            selected = "".join(spelling(i) for i, ty in fn.tag_params if ty == family)
            if selected:
                label += symbol + selected
        for mode in "amov":
            for code, element in ARRAY_CODES.items():
                selected = "".join(spelling(i) for i, ty in fn.tag_params if ty == mode + element)
                if selected:
                    label += "%" + mode + code + selected
        records = {}
        for i, shape in fn.tag_params:
            if record_layout(shape) or shape in TYPED_TAGS:
                records.setdefault(shape, []).append(spelling(i))
        label += "".join("%" + shape + "".join(regs) for shape, regs in records.items())
        if fn.owner_result:
            label += ","
        elif fn.tag_result in ARRAY_OWNERS or fn.tag_result in SHARED_ARRAYS or fn.tag_result in VECTOR_TYPES:
            label += next(marker for marker, ty in ARRAY_RESULT.items() if ty == fn.tag_result)
        elif owned_record(fn.tag_result) or fn.tag_result in TYPED_TAGS:
            label += "%" + fn.tag_result
        elif fn.tag_result:
            label += {"result": ";", "option": "~", "char": "%R", "str": "%T", "bool": "%B",
                      "String": "%S", "i64": "%I", "u8": "%Y", "u16": "%K", "u32": "%Q",
                      "f32": "%F", "f64": "%D", "i8": "%E", "i16": "%H", "i32": "%J"}[fn.tag_result]
        lines = [str(len(params)) + label]
        if not is_external:
            lines.extend(line for instruction in block(body, dict(zip(params, range(len(params)))), True)
                         for line in instruction)
        if inline and not label and len(lines) == 2:
            combined = join(*lines)
            match = HEADER.fullmatch(combined)
            if section or match and (match[2] or "").startswith("+"):
                combined = lines[0] + "." + lines[1]
            lines = [combined]
        text = "\n".join(line.rstrip(" ") for line in lines)
        if section_cache is not None and len(cached_sections) < 16384 and len(text) <= 65536:
            cached_sections[key] = text, tuple(used_modules)[len(previous_imports):] if imported else ()
        sections.append(text)
    numbered = {module for module, export in imports.values() if isinstance(export, int)}
    targets = (BUNDLED_IDS.get(module, module) if module in numbered else module
               for module in used_modules)
    preamble = import_preamble(targets)
    return "\n\n".join((preamble, *sections) if preamble else sections)
