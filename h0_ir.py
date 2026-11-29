"""Lossless interchange between H0 syntax trees and versioned JSON."""
import json
import re

from h0_float import FLOAT_CASTS, FLOAT_OPERATIONS, FLOAT_WIDTHS

from h0_syntax import (ALLOCATIONS, ARRAY_OWNERS, ARRAY_PARAMS, ARRAY_RANGE, ARRAY_SPLICE_COPY, ARRAY_VIEW_OPTIONS, ARRAY_VIEWS, ARRAY_WIDTHS, ASSIGN, BULK, H0Error, JUMPS, MAX, NAME, NARROW_OPERATIONS, NARROW_SIGNED_OPERATIONS,
                       NARROW_SIGNED_WIDTHS, NARROW_WIDTHS, PREC,
                       SHARED_ARRAYS, SIGNED_OPERATIONS, STRING_OPERATIONS, SUM_TYPES, TYPED_TAGS, UTF8_DECODERS,
                       TEXT_PREDICATES, TEXT_VIEW_OPTIONS, VARIANTS, WORD_LOADS, WORD_STORES, Node, Parser, check_array_payload, check_record_payload, pack,
                       VECTOR_CALLS, VECTOR_EXTEND, VECTOR_NEW, VECTOR_PUSH, VECTOR_TYPES, owned_record, record_layout, replaces_owner, validate)

TEXT_OPERATIONS = TEXT_PREDICATES | {"str_byte_len"}
TYPED_TAG_CALLS = {"try_char"} | UTF8_DECODERS.keys() | TEXT_VIEW_OPTIONS.keys()
ARRAY_RANGES = {"array_slice", "array_tail", "array_split"}
RECORD_ACCESS = {"record_load", "record_store", "record_literal"}

SCHEMAS = {
    "function": {"fn": ("name", ("name",), ("stmt",)), "extern": ("name", ("name",), ("stmt",))},
    "stmt": {
        "set": ("name", "assign", "expr"), "ret": ("expr",),
        "if": ("expr", ("stmt",), ("stmt",)),
        "for": ("name", "expr", ("stmt",)), "while": ("expr", ("stmt",)),
        "repeat": ("expr", ("stmt",)),
        "store": ("name", "expr", "expr"), "array_store": ("name", "expr", "expr"), "do": ("expr",),
        "record_store": ("name", "expr", "expr"),
        "split": ("name", "expr", "name", "name", ("stmt",)),
        "array_split": ("name", "expr", "name", "name", ("stmt",)),
        "record_edit": ("name", "writable_shape", "expr", "name", ("stmt",)),
        "trybind": ("name", "expr"),
        "match": ("sum_type", "expr", "name", ("stmt",), "optional_name", ("stmt",)),
        **{kind: ("name", *("expr",) * count) for kind, count in BULK.items()},
        **{kind: ("depth",) for kind in JUMPS},
    },
    "expr": {
        "num": ("u64",), "bytes": ("hex",), "var": ("name",), "call": ("name", ("expr",)),
        "un": ("unary", "expr"), "bin": ("binary", "expr", "expr"),
        "len": ("expr",), "load": ("expr", "expr"), "slice": ("expr", "expr", "expr"), "tail": ("expr", "expr"),
        "array_len": ("expr",), "array_load": ("expr", "expr"),
        "record_load": ("expr", "expr"),
        "record_literal": ("record_shape", "hex"),
        "record_new": ("owned_shape", "hex"),
        "record_at": ("record_shape", "expr", "expr"),
        "record_bytes": ("expr",),
        "array_slice": ("expr", "expr", "expr"), "array_tail": ("expr", "expr"),
        "array_literal": ("element_type", "hex"),
        "array_alloc": ("element_type", "expr"), "array_clone": ("element_type", "expr"),
        "alloc": ("expr",), "move": ("name",),
        "variant": ("variant", ("expr",)),
        "typed_variant": ("typed_tag", "variant", ("expr",)),
    },
}
OPS = {"assign": ASSIGN, "unary": {"-", "!", "~"}, "binary": PREC}
OWNERSHIP = ALLOCATIONS | {"move", "store"}
TYPED_BUFFER_OWNERS = ARRAY_OWNERS.keys() | VECTOR_TYPES.keys()


def typed_record_owner(value):
    return (value.kind == "record_new" or owned_record(value.tag_result)
            or any(owned_record(ty) for _, ty in value.tag_params))


def typed_owner(value):
    return (value.kind in {"array_alloc", "array_clone"} or value.tag_result in TYPED_BUFFER_OWNERS
            or value.kind == "call" and value.args[0] in {ARRAY_SPLICE_COPY, VECTOR_NEW, VECTOR_PUSH, VECTOR_EXTEND}
            or any(ty in TYPED_BUFFER_OWNERS for _, ty in value.tag_params) or typed_record_owner(value))


def uses_ownership(value):
    if isinstance(value, Node):
        return value.kind in OWNERSHIP or value.owns_signature or typed_owner(value) or uses_ownership(value.args)
    return isinstance(value, tuple) and any(map(uses_ownership, value))


def version_of(value):
    if isinstance(value, Node):
        character = (value.tag_result == "char" or any(ty == "char" for _, ty in value.tag_params)
                     or value.kind == "call" and value.args[0] in {"char", "ord"})
        text = (value.tag_result == "str" or any(ty == "str" for _, ty in value.tag_params)
                or value.kind == "call" and value.args[0] in {"str", "bytes_of"})
        boolean = (value.tag_result == "bool" or any(ty == "bool" for _, ty in value.tag_params)
                   or value.kind == "call" and value.args[0] in {"bool", "bool_to_u64"})
        text_operation = value.kind == "call" and value.args[0] in TEXT_OPERATIONS
        owned_text = (value.tag_result == "String" or any(ty == "String" for _, ty in value.tag_params)
                      or value.kind == "call" and value.args[0] in STRING_OPERATIONS)
        signed = (value.tag_result == "i64" or any(ty == "i64" for _, ty in value.tag_params)
                  or value.kind == "call" and value.args[0] in SIGNED_OPERATIONS)
        narrow = (value.tag_result in NARROW_WIDTHS or any(ty in NARROW_WIDTHS for _, ty in value.tag_params)
                  or value.kind == "call" and value.args[0] in NARROW_OPERATIONS)
        floating = (value.tag_result == "f32" or any(ty == "f32" for _, ty in value.tag_params)
                    or value.kind == "call" and FLOAT_WIDTHS.get(value.args[0]) == 32)
        double = (value.tag_result == "f64" or any(ty == "f64" for _, ty in value.tag_params)
                  or value.kind == "call" and FLOAT_WIDTHS.get(value.args[0]) == 64)
        conversion = value.kind == "call" and value.args[0] in FLOAT_CASTS
        narrow_signed = (value.tag_result in NARROW_SIGNED_WIDTHS or any(ty in NARROW_SIGNED_WIDTHS for _, ty in value.tag_params)
                         or value.kind == "call" and value.args[0] in NARROW_SIGNED_OPERATIONS)
        word_access = value.kind in WORD_STORES or value.kind == "call" and value.args[0] in WORD_LOADS
        arrays = value.kind.startswith("array_") or any(ty in ARRAY_PARAMS for _, ty in value.tag_params)
        record = value.kind in RECORD_ACCESS or any(record_layout(ty) for _, ty in value.tag_params)
        typed_tags = (value.tag_result in TYPED_TAGS or any(ty in TYPED_TAGS for _, ty in value.tag_params)
                      or value.kind == "call" and value.args[0] in TYPED_TAG_CALLS
                      or value.kind == "typed_variant" or value.kind == "variant" and value.element_type in TYPED_TAGS)
        optional_array = (value.tag_result in ARRAY_VIEW_OPTIONS or any(ty in ARRAY_VIEW_OPTIONS for _, ty in value.tag_params)
                          or value.kind == "typed_variant" and value.args[0] in ARRAY_VIEW_OPTIONS
                          or value.kind == "variant" and value.element_type in ARRAY_VIEW_OPTIONS
                          or value.kind == "call" and value.args[0] == ARRAY_RANGE)
        vector = (value.tag_result in VECTOR_TYPES or any(ty in VECTOR_TYPES for _, ty in value.tag_params)
                  or value.kind == "call" and value.args[0] in VECTOR_CALLS)
        batch_vector = (value.kind in {"slice", "tail"} and value.element_type in VECTOR_TYPES
                        or value.kind == "call" and value.args[0] == VECTOR_EXTEND)
        splice_vector = value.kind == "call" and value.args[0] == "array_splice" and value.element_type in VECTOR_TYPES
        local = (44 if splice_vector else 43 if batch_vector else 42 if vector else 41 if optional_array else 40 if value.tag_result in SHARED_ARRAYS else
                 39 if value.kind == "call" and value.args[0] == ARRAY_SPLICE_COPY else
                 38 if value.kind == "call" and value.args[0] == "array_splice" else
                 37 if value.kind == "record_bytes" else 36 if value.kind == "record_edit" else 35 if value.kind == "record_at" else 34 if typed_tags else 33 if typed_record_owner(value) else 32 if record else 31 if value.kind in ARRAY_RANGES else 30 if value.kind == "call" and value.args[0] == "array_resize" else 29 if typed_owner(value) else 28 if value.kind == "array_literal" else 27 if arrays else 26 if word_access else 25 if narrow_signed else 24 if replaces_owner(value) else 23 if conversion else 22 if double else 21 if value.kind == "repeat" else 20 if floating else 19 if narrow else 18 if signed else 17 if owned_text else 16 if text_operation else 15 if boolean else 14 if text else 13 if character else 12 if value.kind == "tail" else 11 if value.kind == "bytes" else 10 if value.kind in JUMPS else 9 if value.kind in BULK else
                 8 if value.tagged_signature or value.kind in {"variant", "match", "trybind"} else
                 7 if value.internal else 6 if value.kind == "split" else 5 if value.owns_signature else
                 4 if value.mut_params or value.kind == "do" else 3 if value.kind in OWNERSHIP
                 else 2 if value.byte_params else 1)
        return max(local, version_of(value.args))
    if isinstance(value, tuple):
        return max(map(version_of, value), default=1)
    return 1


def read(source, path):
    data = json.loads(source)

    def fail(message):
        raise H0Error(f"{path}: IR {message}")

    if (not isinstance(data, dict) or set(data) != {"version", "functions"}
            or type(data["version"]) is not int or data["version"] not in range(1, 45)):
        fail("expects a supported version 1 through 44 object with functions")

    def layout(raw, params):
        if (not isinstance(raw, list) or not isinstance(params, list)
                or any(type(i) is not int or not 0 <= i < len(params) for i in raw)
                or sorted(set(raw)) != raw):
            fail("invalid byte slice parameter layout")
        return tuple(raw)

    def decode(value, spec):
        if isinstance(spec, tuple):
            if not isinstance(value, list):
                fail(f"expects a list of {spec[0]}")
            return tuple(decode(item, spec[0]) for item in value)
        if spec in SCHEMAS:
            if not isinstance(value, list) or not value or not isinstance(value[0], str):
                fail(f"expects a {spec} node")
            tag, *args = value
            internal = tag == "local" and spec == "function" and data["version"] >= 7
            if internal:
                tag = "fn"
            shape = SCHEMAS[spec].get(tag)
            indices = ()
            mutable = ()
            owners = ()
            owner_result = False
            tagged = ""
            tag_params = ()
            if spec == "function" and len(args) == 8 and data["version"] >= 8:
                signature = args.pop()
                if not isinstance(signature, list) or len(signature) != 2:
                    fail("expected a tagged signature")
                tagged, raw = signature
                types = SUM_TYPES | ({"char"} if data["version"] >= 13 else set())
                if data["version"] >= 14:
                    types |= {"str"}
                if data["version"] >= 15:
                    types |= {"bool"}
                if data["version"] >= 17:
                    types |= {"String"}
                if data["version"] >= 18:
                    types |= {"i64"}
                if data["version"] >= 19:
                    types |= NARROW_WIDTHS.keys()
                if data["version"] >= 20:
                    types |= {"f32"}
                if data["version"] >= 22:
                    types |= {"f64"}
                if data["version"] >= 25:
                    types |= NARROW_SIGNED_WIDTHS.keys()
                if data["version"] >= 29:
                    types |= ARRAY_OWNERS.keys()
                if data["version"] >= 34:
                    types |= TYPED_TAGS if data["version"] >= 41 else TYPED_TAGS - ARRAY_VIEW_OPTIONS.keys()
                if data["version"] >= 40:
                    types |= SHARED_ARRAYS
                if data["version"] >= 42:
                    types |= VECTOR_TYPES.keys()
                if not isinstance(tagged, str) or (tagged not in types | {""}
                        and not (data["version"] >= 33 and owned_record(tagged))):
                    fail("unknown tagged return type")
                if not isinstance(raw, list) or any(
                        not isinstance(item, list) or len(item) != 2 or not isinstance(item[1], str)
                        or (item[1] not in types and not (data["version"] >= 27 and item[1] in ARRAY_VIEWS)
                            and not (record_layout(item[1])
                                     and data["version"] >= (33 if owned_record(item[1]) else 32)))
                        for item in raw):
                    fail("invalid tagged parameters")
                layout([item[0] for item in raw], args[1])
                tag_params = tuple(map(tuple, raw))
            if spec == "function" and len(args) == 7 and data["version"] >= 5:
                owner_result = args.pop()
                if type(owner_result) is not bool:
                    fail("owning result must be a boolean")
                if owner_result and tagged:
                    fail("a return cannot be both owned and tagged")
                owners = layout(args.pop(), args[1])
            if spec == "function" and len(args) == 5 and data["version"] >= 4:
                mutable = layout(args.pop(), args[1])
            if spec == "function" and len(args) == 4 and data["version"] >= 2:
                indices = layout(args.pop(), args[1])
                if not set(mutable).issubset(indices):
                    fail("mutable parameters must be byte slices")
                if set(owners).intersection(indices):
                    fail("owned parameters cannot also be borrowed")
                if set(i for i, _ in tag_params).intersection((*indices, *owners)):
                    fail("tagged parameters cannot also be byte buffers")
            if shape is None or len(args) != len(shape):
                fail(f"invalid {spec} node {tag!r}")
            if data["version"] < 27 and tag.startswith("array_"):
                fail("array views require version 27")
            if data["version"] < 28 and tag == "array_literal":
                fail("array literals require version 28")
            if data["version"] < 29 and tag in {"array_alloc", "array_clone"}:
                fail("owned arrays require version 29")
            if data["version"] < 30 and tag == "call" and args[0] == "array_resize":
                fail("typed array resize requires version 30")
            if data["version"] < 31 and tag in ARRAY_RANGES:
                fail("typed array ranges require version 31")
            if data["version"] < 32 and tag in RECORD_ACCESS:
                fail("record field access requires version 32")
            if data["version"] < 33 and tag == "record_new":
                fail("owned records require version 33")
            if data["version"] < 34 and (tag == "typed_variant" or
                    tag == "call" and args[0] in TYPED_TAG_CALLS):
                fail("typed tagged constructors require version 34")
            if data["version"] < 35 and tag == "record_at":
                fail("record selection requires version 35")
            if data["version"] < 36 and tag == "record_edit":
                fail("record editing requires version 36")
            if data["version"] < 37 and tag == "record_bytes":
                fail("record bytes require version 37")
            if data["version"] < 38 and tag == "call" and args[0] == "array_splice":
                fail("typed array splice requires version 38")
            if data["version"] < 39 and tag == "call" and args[0] == ARRAY_SPLICE_COPY:
                fail("typed array splice copy requires version 39")
            if data["version"] < 41 and tag == "call" and args[0] == ARRAY_RANGE:
                fail("optional array range requires version 41")
            if data["version"] < 42 and tag == "call" and args[0] in VECTOR_CALLS:
                fail("typed vectors require version 42")
            if data["version"] < 43 and tag == "call" and args[0] == VECTOR_EXTEND:
                fail("batch vector append requires version 43")
            if data["version"] == 1 and tag in {"len", "load", "slice"}:
                fail("byte slice expressions require version 2")
            if data["version"] < 3 and tag in OWNERSHIP:
                fail("owned buffer instructions require version 3")
            if data["version"] < 4 and tag == "do":
                fail("discard calls require version 4")
            if data["version"] < 6 and tag == "split":
                fail("split views require version 6")
            if data["version"] < 8 and tag in {"variant", "match", "trybind"}:
                fail("tagged values require version 8")
            if data["version"] < 9 and tag in BULK:
                fail("bulk byte operations require version 9")
            if data["version"] < 10 and tag in JUMPS:
                fail("loop transfers require version 10")
            if data["version"] < 11 and tag == "bytes":
                fail("byte literals require version 11")
            if data["version"] < 12 and tag == "tail":
                fail("open-ended byte slices require version 12")
            if data["version"] < 13 and tag == "call" and args[0] in ("char", "ord"):
                fail("character operations require version 13")
            if data["version"] < 14 and tag == "call" and args[0] in ("str", "bytes_of"):
                fail("text views require version 14")
            if data["version"] < 15 and tag == "call" and args[0] in ("bool", "bool_to_u64"):
                fail("boolean operations require version 15")
            if data["version"] < 16 and tag == "call" and args[0] in TEXT_OPERATIONS:
                fail("string operations require version 16")
            if data["version"] < 17 and tag == "call" and args[0] in STRING_OPERATIONS:
                fail("owned string operations require version 17")
            if data["version"] < 18 and tag == "call" and args[0] in SIGNED_OPERATIONS:
                fail("signed integer operations require version 18")
            if data["version"] < 19 and tag == "call" and args[0] in NARROW_OPERATIONS:
                fail("narrow unsigned integer operations require version 19")
            if data["version"] < 20 and tag == "call" and args[0] in FLOAT_OPERATIONS:
                fail("floating-point operations require version 20")
            if data["version"] < 21 and tag == "repeat":
                fail("post-test loops require version 21")
            if data["version"] < 22 and tag == "call" and FLOAT_WIDTHS.get(args[0]) == 64:
                fail("f64 operations require version 22")
            if data["version"] < 23 and tag == "call" and args[0] in FLOAT_CASTS:
                fail("numeric float conversions require version 23")
            if data["version"] < 25 and tag == "call" and args[0] in NARROW_SIGNED_OPERATIONS:
                fail("narrow signed integer operations require version 25")
            if data["version"] < 26 and (tag in WORD_STORES or tag == "call" and args[0] in WORD_LOADS):
                fail("multi-byte access requires version 26")
            if tag in {"variant", "typed_variant"} and (
                    not isinstance(args[-1], list) or len(args[-1]) != (0 if args[-2] == "J" else 1)):
                fail("wrong number of tagged payload fields")
            if tag == "match" and bool(args[4]) != (args[0] == "result"):
                fail("invalid failure-payload binding")
            if tag == "extern" and args[2] != []:
                fail("extern body must be empty")
            node = Node(tag, tuple(map(decode, args, shape)), 0, indices, mutable, owners, owner_result,
                        internal, tagged, tag_params)
            if tag == "array_literal":
                element, payload = node.args
                try:
                    check_array_payload(element, bytes.fromhex(payload))
                except ValueError as error:
                    fail(str(error))
            if tag == "record_literal" or (tag == "record_new" and node.args[1]):
                shape, payload = node.args
                try:
                    check_record_payload(shape, bytes.fromhex(payload))
                except ValueError as error:
                    fail(str(error))
            if data["version"] < 24 and replaces_owner(node):
                fail("owner replacement requires version 24")
            return node
        if spec == "depth":
            if type(value) is not int or not 0 <= value <= 65535:
                fail("loop depth must be an integer from 0 to 65535")
            return value
        if not isinstance(value, str):
            fail(f"expected a string for {spec}")
        if spec == "u64":
            if not re.fullmatch(r"0|[1-9][0-9]{0,19}", value) or int(value) > MAX:
                fail("invalid unsigned 64-bit literal")
            return int(value)
        if spec == "hex":
            if len(value) % 2 or not re.fullmatch(r"[0-9a-fA-F]*", value):
                fail("invalid byte literal encoding")
            return value.lower()
        if spec == "element_type":
            if value not in ARRAY_WIDTHS:
                fail("unknown array element type")
            return value
        if spec == "record_shape":
            if not value.startswith("p") or not record_layout(value):
                fail("unknown record literal layout")
            return value
        if spec == "writable_shape":
            if not value.startswith("w") or not record_layout(value):
                fail("unknown writable record layout")
            return value
        if spec == "owned_shape":
            if not owned_record(value):
                fail("unknown owned record layout")
            return value
        if spec == "optional_name" and value == "":
            return value
        if spec in {"name", "optional_name"}:
            if not NAME.fullmatch(value):
                fail(f"invalid identifier {value!r}")
        elif spec == "sum_type":
            if value not in SUM_TYPES:
                fail("unknown tagged family")
        elif spec == "typed_tag":
            if value not in TYPED_TAGS:
                fail("unknown typed tag layout")
            if data["version"] < 41 and value in ARRAY_VIEW_OPTIONS:
                fail("optional array views require version 41")
        elif spec == "variant":
            if value not in VARIANTS:
                fail("unknown tagged constructor")
        elif value not in OPS[spec]:
            fail(f"invalid {spec} operator {value!r}")
        return value

    tree = decode(data["functions"], ("function",))
    if data["version"] >= 32:
        tree = validate(tree, lambda message, _pos: fail(message))
    result = pack(tree)
    checked = Parser(result, path).parse()
    if data["version"] < 34 and version_of(checked) >= 34:
        fail("scalar tagged payloads require version 34")
    if data["version"] < 37 and version_of(checked) == 37:
        fail("record bytes require version 37")
    if data["version"] < 41 and version_of(checked) == 41:
        fail("optional array views require version 41")
    if data["version"] < 43 and version_of(checked) == 43:
        fail("vector ranges require version 43")
    if data["version"] < 44 and version_of(checked) == 44:
        fail("vector splice requires version 44")
    return result
