"""Binary floating-point operations and exact conversion of source decimals."""
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from math import isnan
import re
from struct import pack, unpack

FLOAT_TYPES = {"f32": 32, "f64": 64}
OPERATOR_NAMES = {"+": "add", "-": "sub", "*": "mul", "/": "div", "==": "eq", "!=": "ne",
                  "<": "lt", "<=": "le", ">": "gt", ">=": "ge"}
FLOAT_OPERATORS = {kind: {op: f"{kind}_{name}" for op, name in OPERATOR_NAMES.items()} for kind in FLOAT_TYPES}
FLOAT_COMPARE = {"==", "!=", "<", "<=", ">", ">="}
FLOAT_BINARY = {name: op for operators in FLOAT_OPERATORS.values() for op, name in operators.items()}
FLOAT_CASTS = {
    "f64_from_u64": ("u64", "f64"), "f64_from_i64": ("i64", "f64"),
    "f64_to_u64": ("f64", "u64"), "f64_to_i64": ("f64", "i64"),
    "f64_from_f32": ("f32", "f64"), "f64_to_f32": ("f64", "f32"),
}
FLOAT_OPERATIONS = dict.fromkeys(FLOAT_BINARY, 2) | {
    f"{kind}_{op}": 1 for kind in FLOAT_TYPES for op in ("literal", "from_bits", "bits", "neg")
} | dict.fromkeys(FLOAT_CASTS, 1)
FLOAT_WIDTHS = {name: FLOAT_TYPES[name[:3]] for name in FLOAT_OPERATIONS}
FIXED_DECIMAL = re.compile(r"[0-9]+\.[0-9]+")
DECIMAL = re.compile(FIXED_DECIMAL.pattern + r"(?:[eE][+-]?[0-9]+)?")


def constant_cast(name, bits):
    source, target = FLOAT_CASTS[name]
    sign = 1 << 63
    mask = (1 << 64) - 1
    if source == "f64":
        value, = unpack("<d", pack("<Q", bits))
    elif source == "f32":
        value, = unpack("<f", pack("<I", bits & 0xffffffff))
    else:
        value = float((bits ^ sign) - sign if source == "i64" else bits)
    if target == "f64":
        return unpack("<Q", pack("<d", value))[0]
    if target == "f32":
        try:
            return unpack("<I", pack("<f", value))[0]
        except OverflowError:
            return 0xff800000 if value < 0 else 0x7f800000
    lower, upper = (-sign, sign - 1) if target == "i64" else (0, mask)
    if isnan(value):
        return 0
    if value <= lower:
        return lower & mask
    return (upper if value >= upper else int(value)) & mask


def decimal_bits(text, width=32):
    """Round a nonnegative decimal directly to the requested format, ties to even."""
    fraction, bias, low, high = (23, 127, -46, 38) if width == 32 else (52, 1023, -324, 308)
    infinity = (2 * bias + 1) << fraction
    if len(text) > 256:
        raise ValueError(f"f{width} decimal literal exceeds 256 characters")
    try:
        value = Decimal(text)
    except InvalidOperation as error:
        raise ValueError(f"invalid f{width} decimal literal") from error
    if not value or value.adjusted() < low:
        return 0
    if value.adjusted() > high:
        return infinity
    numerator, denominator = value.as_integer_ratio()
    exponent = numerator.bit_length() - denominator.bit_length()
    if (numerator < denominator << exponent if exponent >= 0 else numerator << -exponent < denominator):
        exponent -= 1
    minimum = 1 - bias
    shift = fraction - max(minimum, exponent)
    if shift >= 0:
        numerator <<= shift
    else:
        denominator <<= -shift
    coefficient, remainder = divmod(numerator, denominator)
    if remainder * 2 > denominator or remainder * 2 == denominator and coefficient & 1:
        coefficient += 1
    if exponent < minimum:
        return coefficient
    if coefficient == 1 << (fraction + 1):
        exponent += 1
        coefficient >>= 1
    if exponent > bias:
        return infinity
    return ((exponent + bias) << fraction) | (coefficient & ((1 << fraction) - 1))


@lru_cache(maxsize=2048)
def short_decimal(bits, width=32):
    """Return an exact round-trip fixed-point spelling when it is compact."""
    unsigned, value_type, infinity, precision = (("<I", "<f", 0x7f800000, 9) if width == 32
                                                 else ("<Q", "<d", 0x7ff0000000000000, 17))
    if bits >= infinity:
        return None
    value, = unpack(value_type, pack(unsigned, bits))
    for digits in range(1, precision + 1):
        text = format(value, f".{digits}g")
        if "e" in text:
            continue
        if "." not in text:
            text += ".0"
        if decimal_bits(text, width) == bits:
            return text
    return None
