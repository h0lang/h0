"""Import Rust integer and borrowed byte kernels using the Rust tree-sitter grammar."""
from dataclasses import replace
from contextlib import contextmanager
from functools import lru_cache
import re

from h0_opt import (BLOCK_FIELDS, added_value, elide_rust_buffer_allocations, nodes, range_byte_fill, range_index_accumulator,
                    scalar_upper_bound, substitute_scalar, total_index_bound)
from h0_rust_const import Constants, LIMITS, WIDTHS as UNSIGNED, unsigned_literal
from h0_rust_runtime import recover_bindings
from h0_rust_types import abstract_bounds, alias_text, expand_local_aliases, spelling, type_components
from h0_syntax import (ARRAY_RANGE, H0Error, INTRINSICS, MAX, NAME, OPTION_PAYLOADS as H0_OPTION_TAGS, PREC,
                       Node, Parser, always_returns, decode_bytes, pack, validate)

COMMENTS = {"line_comment", "block_comment"}
SIGNED = {"i" + ty[1:]: bits for ty, bits in UNSIGNED.items()}
WIDTHS = UNSIGNED | SIGNED
NUMERIC = (*WIDTHS, "usize")
USIZE_LIMITS = {"usize::MIN", "usize::MAX", "usize::BITS"}
RUNTIME_LIMITS = LIMITS | {f"{ty}::{edge}": (ty, (1 << (bits - 1)) - (edge == "MAX"))
                           for ty, bits in SIGNED.items() for edge in ("MIN", "MAX")}
SCALARS = {*WIDTHS, "bool"}
NARROW = {ty: bits for ty, bits in WIDTHS.items() if bits < 64}
INTEGER_FROM = {f"{ty}::from": ty for ty in WIDTHS}
ENDIAN_FROM = {f"u{bits}::from_{order}_bytes": (bits, order == "be")
               for bits in (16, 32, 64) for order in ("be", "le")}
SHIFTS = {"<<", ">>"}
BITWISE = {"&", "|", "^"}
COMPARE = {"==", "!=", "<", "<=", ">", ">="}
EXTREMA = {"min": "<", "max": ">"}
EXTREMA_FUNCTIONS = {f"{prefix}{library}::cmp::{method}": method
                     for prefix in ("", "::") for library in ("core", "std") for method in EXTREMA}
ROTATES = {"rotate_left", "rotate_right"}
VALUE_FLOW = {"if_expression", "match_expression", "block"}
DEFERRED_EXPRESSIONS = {"_try", "_value_flow"}
READ_VIEWS = {"&[u8]", "&mut[u8]", "Vec<u8>"}
BYTE_ARRAY = "[u8;_]"
TYPED_SLICES = {f"&{qualifier}[{element}]": mode + element
                for element in SCALARS - {"u8"}
                for qualifier, mode in (("", "a"), ("mut", "m"))}
VIEW_ELEMENTS = dict.fromkeys(READ_VIEWS | {BYTE_ARRAY}, "u8") | {
    kind: tag[1:] for kind, tag in TYPED_SLICES.items()
}
SHARED_SLICES = {ty for ty in VIEW_ELEMENTS if ty.startswith("&[")}
TYPED_SLICE_RESULTS = {ty: TYPED_SLICES[ty] for ty in SHARED_SLICES & TYPED_SLICES.keys()}
ITEM_REFS = {f"&{ty}": ty for ty in SCALARS} | {f"&&{ty}": f"&{ty}" for ty in SCALARS}
BYTE_LITERAL_NODES = {"string_literal", "raw_string_literal", "call_expression",
                      "identifier", "scoped_identifier", "reference_expression",
                      "array_expression", "unary_expression", "type_cast_expression"}
BORROWED_SELF = {"shared": "&[u8]", "mutable": "&mut[u8]"}
SLICE_OPTIONS = {"Option<&[u8]>": "qV"} | {
    f"Option<{ty}>": H0_OPTION_TAGS[payload] for ty, payload in TYPED_SLICE_RESULTS.items()
}
OPTION_PAYLOADS = {"Option<u64>": "u64", "Option<usize>": "usize"} | {f"Option<{ty}>": ty for ty in SHARED_SLICES}
OPTION_TYPES = set(OPTION_PAYLOADS)
RUST_SUM_TYPES = {"Result<u64,u64>": "result", "Option<u64>": "option", "Option<usize>": "option"} | SLICE_OPTIONS
BORROW_LIFETIME = re.compile(r"&\s*'[A-Za-z_][A-Za-z_0-9]*\s*(?=(?:mut\s*)?\[\s*[A-Za-z_]\w*\s*\])")


def lossless_integer_conversion(source, target):
    return source == "bool" or (source in WIDTHS and
                               ((source in SIGNED) == (target in SIGNED) and WIDTHS[source] <= WIDTHS[target]
                                or source in UNSIGNED and target in SIGNED and WIDTHS[source] < WIDTHS[target]))


def sum_family(ty):
    return "option" if ty in OPTION_TYPES else RUST_SUM_TYPES.get(ty)
RUST_VARIANTS = {"Ok": "I", "Err": "F", "Some": "H", "None": "J",
                 "Result::Ok": "I", "Result::Err": "F", "Option::Some": "H", "Option::None": "J"}
WRAPPING = {"wrapping_add": "+", "wrapping_sub": "-", "wrapping_mul": "*",
            "wrapping_shl": "<<", "wrapping_shr": ">>", "wrapping_div": "/", "wrapping_rem": "%"}
UNSAFE_EXTERN = re.compile(rb'unsafe\s+extern\s+"C"\s*\{')


def rust_parser():
    try:
        from tree_sitter import Language, Parser
        import tree_sitter_rust
    except ImportError as exc:
        raise H0Error("Rust import needs tree-sitter and tree-sitter-rust; see README.md") from exc
    return Parser(Language(tree_sitter_rust.language()))


def parse_rust(parser, raw):
    tree = parser.parse(raw)
    # Macro token trees do not expose the repeat count as a Rust expression. Parse
    # the same bracketed repeat as an array expression, keeping original offsets.
    repeats = set()
    stack = [tree.root_node]
    rewritten = bytearray(raw)
    changed = False
    while stack:
        node = stack.pop()
        if node.type in {"ERROR", "function_modifiers"}:
            # The pinned grammar predates 2024 unsafe extern blocks. Retain
            # offsets and normalize the block spelling only on actual tokens.
            for child in node.children:
                if child.type == "unsafe" and UNSAFE_EXTERN.match(raw, child.start_byte):
                    rewritten[child.start_byte:child.end_byte] = b" " * 6
                    changed = True
        if node.type == "macro_invocation":
            macro = node.child_by_field_name("macro")
            children = node.named_children
            bracket = children[-1] if children else None
            if (macro is not None and macro.text == b"vec" and bracket is not None
                    and bracket.type == "token_tree" and bracket.text.startswith(b"[")):
                repeats.add(bracket.start_byte)
                for i in range(node.start_byte, bracket.start_byte):
                    if rewritten[i] not in (10, 13):
                        rewritten[i] = 32
        stack.extend(node.named_children)
    if repeats or changed:
        tree = parser.parse(bytes(rewritten))
    return tree, repeats


def foreign_declarations(block, fail, *, resolve_type=None):
    def compact(node):
        return re.sub(r"\s+", "", node.text.decode("utf-8")) if node is not None else ""

    def annotation(node):
        if resolve_type is not None and node is not None:
            return re.sub(r"\s+", "", resolve_type(node))
        return compact(node)

    abi = next((child for child in block.named_children if child.type == "extern_modifier"), None)
    if compact(abi) != 'extern"C"':
        fail(block, 'expected an extern "C" block')
    declarations = block.child_by_field_name("body")
    for fn in declarations.named_children:
        if fn.type in COMMENTS:
            continue
        if (fn.type != "function_signature_item" or annotation(fn.child_by_field_name("return_type")) != "u64"
                or fn.child_by_field_name("type_parameters") or any(
                    child.type in {"where_clause", "function_modifiers"} for child in fn.named_children)):
            fail(fn, "expected a fixed-arity C function returning u64")
        symbol = compact(fn.child_by_field_name("name"))
        if not symbol.startswith("h0_") or not NAME.fullmatch(symbol[3:]):
            fail(fn, "foreign symbols must have the h0_ prefix")
        if len(symbol) <= 3 or symbol[3:] in INTRINSICS.keys() | {"main"}:
            fail(fn, "reserved H0 foreign name")
        physical = []
        for param in fn.child_by_field_name("parameters").named_children:
            if param.type in COMMENTS:
                continue
            if param.type != "parameter":
                fail(param, "expected a named scalar or pointer parameter")
            name = compact(param.child_by_field_name("pattern"))
            ty = annotation(param.child_by_field_name("type"))
            if not NAME.fullmatch(name) or ty not in {"u64", "*constu8", "*mutu8"}:
                fail(param, "foreign parameters use u64 or a byte pointer followed by its u64 length")
            physical.append((name, ty))
        if len({name for name, _ in physical}) != len(physical):
            fail(fn, "duplicate ABI parameter name")
        names, types = [], []
        index = 0
        while index < len(physical):
            name, ty = physical[index]
            names.append(name)
            index += 1
            if ty != "u64":
                if index == len(physical) or physical[index][1] != "u64":
                    fail(fn, "a foreign byte pointer needs a following u64 length")
                index += 1
                ty = "&mut[u8]" if ty == "*mutu8" else "&[u8]"
            types.append(ty)
        yield fn, symbol, tuple(names), tuple(types)


def convert(source, path, *, constant_aliases=None, trait_body_aliases=None, private_functions=()):
    parser = rust_parser()
    raw = recover_bindings(source).encode("utf-8")
    tree, repeats = parse_rust(parser, raw)
    local_types = {}
    signatures = {}
    results = {}
    external = {}
    current_result = "u64"
    in_iterator_closure = False
    current_function = ""
    const_scope = {}
    type_scope = {}
    templates = {}
    anonymous_types = {}
    anonymous_templates = set()
    traits = {}
    trait_constants = {}
    trait_types = {}
    trait_declarations = {}
    implementations = {}
    associated_constants = {}
    associated_contexts = {}
    associated_types = {}
    resolved_types = {}
    resolving_types = set()
    trait_bounds = {}
    trait_equalities = {}
    receiver_bounds = {}
    specializations = {}
    resolved_calls = {}
    declarations = []
    opaque_returns = {}
    opaque_bodies = {}
    resolving_returns = set()
    return_witness = None
    division_helpers = {}
    extrema_helpers = {}
    fold_helpers = {}
    inclusive_helper = None
    loop_labels = []

    def fail(node, message):
        row, col = node.start_point
        raise H0Error(f"{path}:{row + 1}:{col + 1}: {message}")

    if not tree.root_node.has_error:
        normalized = expand_local_aliases(raw, tree.root_node, fail)
        if normalized != raw:
            tree, repeats = parse_rust(parser, normalized)

    def text(node):
        return node.text.decode("utf-8") if node is not None else ""

    def field(node, name):
        return node.child_by_field_name(name)

    def items(node):
        return [child for child in node.named_children if child.type not in COMMENTS]

    def make(node, kind, *args):
        return Node(kind, args, (node.start_point.row << 32) | node.start_point.column)

    def name(node, owner):
        value = text(node)
        if node is None or node.type not in {"identifier", "self"} or not NAME.fullmatch(value):
            fail(owner, "expected an ASCII identifier")
        return value

    def token(node, left, right):
        return "".join(text(child) for child in node.children
                       if not child.is_named and left.end_byte <= child.start_byte
                       and child.end_byte <= right.start_byte)

    def type_name(node, substitutions=None, *, bounds=None):
        bindings = type_scope if substitutions is None else substitutions
        if bounds is None:
            bounds = trait_bounds.get(current_function, {}) if substitutions is None else {}
            if substitutions is None and current_function in associated_contexts:
                bounds = bounds | {"Self": (associated_contexts[current_function][0],)}
        if ((bindings or associated_types or anonymous_types) and node is not None
                and node.type in {"type_identifier", "scoped_type_identifier", "generic_type", "reference_type", "array_type",
                                  "abstract_type", "bounded_type"}):
            def lookup(at, **_):
                if at in anonymous_types:
                    label = anonymous_types[at]
                    return bindings.get(label, label)
                if at.type in {"abstract_type", "bounded_type"}:
                    return None
                if at.type == "scoped_type_identifier":
                    key = trait_projection(at, trait_types, bindings, bounds, "type")
                    return resolve_associated_type(key, at) if key else None
                return bindings.get(spelling(at))

            raw = alias_text(node, lookup)
        else:
            raw = text(node)
        return re.sub(r"\s+", "", BORROW_LIFETIME.sub("&", raw))

    def signature(node, substitutions=None, *, receiver=None, bounds=None, opaque=False):
        annotation = field(node, "return_type")
        result = None if opaque else type_name(annotation, substitutions, bounds=bounds)
        if not opaque and result not in {"", "()", "Vec<u8>", *SCALARS, *RUST_SUM_TYPES, *TYPED_SLICE_RESULTS}:
            fail(node, "expected a Rust function with a supported return")
        params, types = [], []
        for param in items(field(node, "parameters")):
            if param.type == "self_parameter" and not params and receiver is not None:
                params.append("self")
                mode = receiver_mode(node)
                if mode is None:
                    fail(param, "expected self, &self or &mut self")
                if mode == "value" and receiver == "[u8]":
                    fail(param, "an unsized byte slice receiver must be borrowed")
                if mode != "value" and receiver not in {"Vec<u8>", "[u8]"}:
                    fail(param, "borrowed Rust trait receivers require Vec<u8> or [u8]")
                types.append(BORROWED_SELF.get(mode, receiver))
                continue
            ty = type_name(field(param, "type"), substitutions, bounds=bounds)
            if param.type != "parameter" or ty not in READ_VIEWS | TYPED_SLICES.keys() | SCALARS | RUST_SUM_TYPES.keys():
                fail(param, "expected a supported scalar, slice, byte buffer or tagged parameter")
            params.append(name(field(param, "pattern"), param))
            types.append(ty)
        return tuple(params), tuple(types), result if opaque else result or "()"

    def receiver_mode(method):
        params = items(field(method, "parameters"))
        if params and params[0].type == "self_parameter":
            return {"self": "value", "mutself": "value", "&self": "shared", "&mutself": "mutable"}.get(type_name(params[0]))
        return None

    def borrowed_receiver(operand, mode):
        actual = width(operand)
        if actual != "&mut[u8]" and (mode != "shared" or actual != "&[u8]"):
            return None
        operand = unwrap(operand)
        target = mutable_operand(operand) or reference_operand(operand)
        if (target is not None and width(target) == "Vec<u8>"
                or operand.type == "self" and type_scope.get("Self") == "Vec<u8>"):
            return "Vec<u8>"
        return "[u8]"

    def qualified_receiver(path):
        if path is not None and path.type == "bracketed_type" and len(items(path)) == 1:
            detail = items(path)[0]
            if detail.type == "qualified_type":
                return field(detail, "type"), text(field(detail, "alias"))
        return None

    def trait_projection(node, members, bindings, bounds, kind):
        path = field(node, "path")
        item = text(field(node, "name"))
        if qualified := qualified_receiver(path):
            receiver_node, trait = qualified
            if item not in members.get(trait, {}):
                return None
            receiver = type_name(receiver_node, bindings, bounds=bounds)
            if receiver not in {*NUMERIC, "bool", "[u8]", *READ_VIEWS, *RUST_SUM_TYPES}:
                return None  # A generic receiver may still be awaiting specialization.
        else:
            parameter = text(path)
            receiver = bindings.get(parameter)
            candidates = [trait for trait in bounds.get(parameter, ()) if item in members[trait]]
            if not candidates or receiver is None:
                return None
            if len(candidates) != 1:
                fail(node, f"ambiguous Rust associated {kind} {item!r}; qualify the trait explicitly")
            trait = candidates[0]
        return trait, receiver, item

    def resolve_associated_type(key, at):
        if key in resolving_types:
            fail(at, f"cyclic Rust associated type {key[2]!r}")
        if key not in resolved_types:
            trait, receiver, item = key
            if key not in associated_types:
                fail(at, f"no Rust associated type {trait}::{item} for {receiver!r}")
            resolving_types.add(key)
            try:
                resolved_types[key] = type_name(associated_types[key], {"Self": receiver}, bounds={"Self": (trait,)})
            finally:
                resolving_types.remove(key)
        return resolved_types[key]

    def associated_reference(owner, node):
        if owner in associated_contexts:
            trait, receiver = associated_contexts[owner]
            bounds, bindings = {"Self": (trait,)}, {"Self": receiver}
        elif owner == current_function:
            bounds, bindings = trait_bounds.get(owner, {}), type_scope
        else:
            bounds, bindings = {}, {}
        projection = trait_projection(node, trait_constants, bindings, bounds, "constant")
        if projection is None:
            return None
        if projection not in associated_constants:
            trait, receiver, item = projection
            fail(node, f"no Rust associated constant {trait}::{item} for {receiver!r}")
        return associated_constants[projection]

    constants = Constants(fail, constant_aliases, associated=associated_reference)
    # Tape does not carry the Rust target width, so imported const values must agree.
    portable_constants = constants.for_usize(32)

    def portable_expression(node, expected, owner, *, scope=None):
        value = constants.expression(node, expected, owner, scope=scope)
        if value != portable_constants.expression(node, expected, owner, scope=scope):
            fail(node, "Rust const expression differs between 32-bit and 64-bit usize")
        return value

    def portable_constant(symbol, node):
        value = constants.evaluate(symbol, node)
        if value != portable_constants.evaluate(symbol, node):
            fail(node, "Rust constant differs between 32-bit and 64-bit usize")
        return value

    byte_items = {}
    static_byte_items = []
    active_byte_items = set()

    def constant(node):
        spelling = type_name(node)
        if node.type == "identifier" and spelling in local_types:
            return None
        if spelling in const_scope:
            return const_scope[spelling]
        key = constants.reference(current_function, spelling, node)
        if key in constants.declarations:
            return constants.declarations[key][0], portable_constant(key, node)
        if spelling in USIZE_LIMITS:
            return portable_expression(node, None, current_function)
        return RUNTIME_LIMITS.get(spelling)

    def infer_types(declaration, operands, expected, holes, bindings, callee, equalities):
        def bind(pattern, actual, at):
            if actual is None:
                return
            if pattern in holes:
                if bindings.setdefault(pattern, actual) != actual:
                    fail(at, f"conflicting Rust types for {pattern!r}")
                return
            shape, parts = type_components(pattern)
            actual_shape, actual_parts = type_components(actual)
            compatible = shape == actual_shape or (shape == "&" and actual_shape == "&mut")
            if shape is not None and compatible and len(parts) == len(actual_parts):
                for part, actual_part in zip(parts, actual_parts):
                    bind(part, actual_part, at)

        bind(type_name(field(declaration, "return_type"), {}), expected, callee)

        def infer_equalities():
            previous = -1
            while previous != len(bindings):
                previous = len(bindings)
                for parameter, trait, item, target in equalities:
                    receiver = bindings.get(parameter)
                    if (trait, receiver, item) in associated_types:
                        actual = resolve_associated_type((trait, receiver, item), target)
                        bind(type_name(target, {}), actual, callee)

        infer_equalities()
        for param, operand in zip(items(field(declaration, "parameters")), operands):
            annotation = field(param, "type")
            pattern = type_name(annotation, {})
            _, parts = type_components(pattern)
            variables = holes.intersection((pattern, *parts))
            if variables:
                hint = type_name(annotation, bindings) if variables <= bindings.keys() else None
                bind(pattern, width(operand, hint), operand)
                infer_equalities()
        if missing := holes - bindings.keys():
            fail(callee, f"Rust generic call needs an explicit type argument for {min(missing)!r}")

    def call_target(callee, operands, expected=None):
        if callee in resolved_calls:
            return resolved_calls[callee]
        specialized_types, specialized_consts = {}, {}
        if callee.type == "identifier":
            symbol = name(callee, callee)
            if symbol not in templates:
                return symbol
            declaration, generics = templates[symbol]
            if any(ty is not None for _, ty in generics):
                kind = "constant" if all(ty is not None for _, ty in generics) else "generic"
                fail(callee, f"Rust generic calls need explicit {kind} arguments")
        else:
            base = field(callee, "function")
            if base is None or base.type != "identifier" or text(base) not in templates:
                fail(callee, "expected a Rust function with supported generic parameters")
            symbol = text(base)
            if symbol in anonymous_templates:
                fail(callee, "Rust functions with impl Trait parameters require inferred generic arguments")
            declaration, generics = templates[symbol]
            arguments = items(field(callee, "type_arguments"))
            kind = "constant" if all(ty is not None for _, ty in generics) else "generic"
            if len(arguments) != len(generics):
                fail(callee, f"{symbol!r} expects {len(generics)} {kind} arguments")
            for (parameter, ty), arg in zip(generics, arguments):
                if ty is None:
                    value = type_name(arg)
                    if value != "_":
                        specialized_types[parameter] = value
                else:
                    value = portable_expression(arg, ty, current_function, scope=const_scope)[1]
                    specialized_consts[parameter] = ty, value
        holes = {label for label, ty in generics if ty is None and label not in specialized_types}
        equalities = trait_equalities.get(symbol, ())
        if holes:
            infer_types(declaration, operands, expected, holes, specialized_types, callee, equalities)
        types = tuple((label, specialized_types[label]) for label, ty in generics if ty is None)
        for _, value in types:
            if value not in {*NUMERIC, "bool", *READ_VIEWS, *TYPED_SLICES, *RUST_SUM_TYPES}:
                fail(callee, f"unsupported Rust type argument {value!r}")
        for parameter, bounds in trait_bounds.get(symbol, {}).items():
            receiver = specialized_types[parameter]
            for trait in bounds:
                if (trait, receiver) not in implementations:
                    fail(callee, f"Rust type {receiver!r} does not implement {trait}")
        for parameter, trait, item, target in equalities:
            receiver = specialized_types[parameter]
            actual = resolve_associated_type((trait, receiver, item), callee)
            expected_type = type_name(target, specialized_types, bounds=trait_bounds[symbol])
            if actual != expected_type:
                fail(callee, f"Rust associated type {trait}::{item} is {actual}; expected {expected_type}")
        argument_origins = {}
        for param, operand in zip(items(field(declaration, "parameters")), operands):
            origin = opaque_origin(operand)
            parameter = type_name(field(param, "type"), {})
            if parameter not in specialized_types:
                if origin is not None:
                    fail(operand, "a Rust opaque argument needs an inferred type parameter")
                continue
            if argument_origins.setdefault(parameter, origin) != origin:
                fail(operand, "Rust generic arguments need the same hidden type")
            if origin is not None and not set(trait_bounds[symbol].get(parameter, ())).issubset(opaque_returns[origin][1]):
                fail(operand, "Rust opaque argument does not expose all required trait bounds")
        hidden = tuple((parameter, origin) for parameter, origin in argument_origins.items() if origin is not None)
        key = symbol, types, tuple(specialized_consts.items()), hidden
        if key not in specializations:
            if len(specializations) >= 256:
                fail(callee, "Rust generic specialization limit exceeded")
            index = len(specializations)
            concrete = f"_h0g{index}"
            while concrete in signatures or concrete in templates or concrete in external or concrete in constants.declarations:
                index += 1
                concrete = f"_h0g{index}"
            register_function(declaration, concrete, True, symbol, specialized_consts, specialized_types)
            specializations[key] = concrete
        resolved_calls[callee] = specializations[key]
        return resolved_calls[callee]

    def opaque_origin(node):
        node = unwrap(node)
        if node.type == "identifier":
            return local_types.get("@" + text(node))
        if node.type != "call_expression":
            return None
        callee = field(node, "function")
        symbol = resolved_calls.get(callee, text(callee))
        if symbol not in opaque_returns:
            base = field(callee, "function") if callee.type == "generic_function" else callee
            template = templates.get(text(base))
            if template is not None and opaque_annotation(template[0]) is not None:
                symbol = call_target(callee, items(field(node, "arguments")))
        return symbol if symbol in opaque_returns else None

    def trait_call(callee, operands):
        if callee.type == "field_expression":
            receiver = field(callee, "value")
            method = text(field(callee, "field"))
            origin = opaque_origin(receiver)
            bounds = opaque_returns[origin][1] if origin else receiver_bounds.get(text(receiver), ())
            candidates = [trait for trait in bounds if method in traits[trait]]
            if not candidates:
                return None
            if len(candidates) > 1:
                fail(callee, f"ambiguous Rust trait method {method!r}; qualify the trait explicitly")
            trait = candidates[0]
            operands = [receiver, *operands]
            receiver_type = type_scope["Self"] if receiver.type == "self" else width(receiver)
        elif callee.type == "scoped_identifier":
            path = field(callee, "path")
            method = text(field(callee, "name"))
            if path is None:
                return None
            if qualified := qualified_receiver(path):
                receiver_node, trait = qualified
                receiver_type = type_name(receiver_node)
            else:
                trait = text(path)
                bounds = trait_bounds.get(current_function, {}).get(trait, ())
                if bounds:
                    candidates = [label for label in bounds if method in traits[label]]
                    if len(candidates) != 1:
                        fail(callee, f"expected exactly one Rust trait method {method!r}")
                    receiver_type, trait = type_scope[trait], candidates[0]
                elif trait not in traits:
                    return None
                else:
                    declaration = traits[trait].get(method)
                    mode = receiver_mode(declaration) if declaration is not None else None
                    receiver_type = None
                    if operands and mode:
                        receiver_type = (width(operands[0]) if mode == "value"
                                         else borrowed_receiver(operands[0], mode))
            if trait not in traits:
                return None
            if operands and (origin := opaque_origin(operands[0])) and trait not in opaque_returns[origin][1]:
                fail(callee, f"Rust opaque receiver does not expose {trait}")
        else:
            return None
        impl = implementations.get((trait, receiver_type))
        if impl is None or method not in impl:
            fail(callee, f"no Rust implementation of {trait}::{method} for {receiver_type!r}")
        mode = receiver_mode(traits[trait][method])
        if callee.type == "scoped_identifier" and mode in BORROWED_SELF and operands:
            actual = borrowed_receiver(operands[0], mode)
            if actual != receiver_type and not (actual == "Vec<u8>" and receiver_type == "[u8]"):
                fail(operands[0], f"expected a {mode} Rust borrow of {receiver_type}")
        return impl[method], operands

    def variant(node):
        if typed_option(node) is not None:
            node = field(node, "function")
        spelling = type_name(node)
        if spelling in signatures or spelling in templates or spelling in local_types:
            return None
        return RUST_VARIANTS.get(spelling)

    def typed_option(node):
        if node.type == "generic_function" and variant(field(node, "function")) in {"H", "J"}:
            args = items(field(node, "type_arguments"))
            if len(args) == 1:
                ty = f"Option<{type_name(args[0])}>"
                if ty in OPTION_TYPES:
                    return ty
        return None

    def index_conversion(receiver, method, args):
        if method == "unwrap" and not args and receiver.type == "call_expression":
            if type_name(field(receiver, "function")) == "usize::try_from":
                operands = items(field(receiver, "arguments"))
                if len(operands) == 1:
                    return operands[0]
        return None

    def reference_operand(node):
        if node.type == "reference_expression" and not any(c.type == "mutable_specifier" for c in items(node)):
            return field(node, "value")
        return None

    def mutable_operand(node):
        if node.type == "reference_expression" and any(c.type == "mutable_specifier" for c in items(node)):
            return field(node, "value")
        return None

    def mutable_byte_binding(node):
        node = unwrap(node)
        return local_types.get("*" + text(node)) if node.type == "identifier" else None

    def mutable_byte_place(node):
        node = unwrap(node)
        if node.type == "unary_expression" and node.children[0].type == "*":
            return mutable_byte_binding(items(node)[0])
        return None

    def load_byte_place(node, place):
        target, index = place
        return make(node, "load", make(node, "var", target), index)

    def range_limits(bounds):
        # The grammar can parse an omitted start as an assignment to `..`.
        if bounds.type == "assignment_expression" and bounds.text.startswith(b"..="):
            start, end = field(bounds, "left"), field(bounds, "right")
            if start is not None and start.type == "range_expression" and start.text == b".." and end is not None:
                return None, end, True
        if bounds.type != "range_expression":
            return None
        dots = next((child for child in bounds.children if child.type in {"..", "..="}), None)
        if dots is not None:
            start = next((child for child in items(bounds) if child.end_byte <= dots.start_byte), None)
            end = next((child for child in items(bounds) if child.start_byte >= dots.end_byte), None)
            inclusive = dots.type == "..="
            if inclusive and end is None:
                fail(bounds, "an inclusive slice needs an end index")
            return start, end, inclusive
        return None

    def index_range(node):
        node = unwrap(node)
        if node.type == "index_expression" and len(parts := items(node)) == 2:
            view, bounds = parts
            if limits := range_limits(bounds):
                return view, *limits
        return None

    def checked_array_get(callee, args):
        if callee.type == "field_expression" and text(field(callee, "field")) == "get" and len(args) == 1:
            receiver = field(callee, "value")
            if (ty := width(receiver)) in TYPED_SLICE_RESULTS and (limits := range_limits(args[0])):
                start, end, inclusive = limits
                if start is not None and end is not None and not inclusive:
                    require_range(receiver, start, end, False)
                    return ty, receiver, start, end
        return None

    def endian_array(callee, args):
        if (form := ENDIAN_FROM.get(type_name(callee))) is not None and len(args) == 1:
            array = unwrap(args[0])
            if array.type == "array_expression" and field(array, "length") is None:
                elements = items(array)
                if len(elements) == form[0] // 8:
                    for element in elements:
                        require(element, "u8")
                    return *form, elements
        return None

    def repeat_count(node):
        size = field(node, "length")
        children = items(node)
        if size is None or len(children) != 2 or text(children[0]).replace("_", "") != "0u8":
            fail(node, "expected vec![0u8; size] for an owned byte buffer")
        return size

    def require_view(node, *, place=True, byte_only=False):
        if place and (parts := index_range(node)):
            return require_range(*parts, byte_only=byte_only)
        ty = width(node)
        if ty not in VIEW_ELEMENTS or byte_only and VIEW_ELEMENTS[ty] != "u8":
            fail(node, "expected a byte slice, array or vector" if byte_only else "expected an integer or bool slice")
        return ty

    def require_range(view, start, end, _inclusive, *, byte_only=False):
        ty = require_view(view, byte_only=byte_only)
        for bound in (start, end):
            if bound is not None:
                require(bound, "usize")
        return ty

    def view_expr(node):
        if parts := index_range(node):
            return range_expr(node, *parts)
        return expr(node)

    def inclusive_end(node, end):
        nonlocal inclusive_helper
        if end.kind == "num" and end.args[0] < MAX:
            return make(node, "num", end.args[0] + 1)
        if scalar_upper_bound(end) < MAX:
            return make(node, "bin", "+", make(node, "num", 1), end)
        if inclusive_helper is None:
            symbol = "_h0_inclusive_end"
            while symbol in occupied or symbol in signatures:
                symbol += "_"
            occupied.add(symbol)
            fn, = Parser(f"{symbol}(a){{a+=1;?!a{{^1/a}}^a}}", path).parse()
            inclusive_helper = replace(fn, pos=end.pos, internal=True)
        return make(node, "call", inclusive_helper.args[0], (end,))

    def range_expr(node, view, start, end, inclusive):
        value = view_expr(view)
        lower = make(node, "num", 0) if start is None else expr(start)
        if end is None:
            return make(node, "tail", value, lower)
        upper = expr(end)
        return make(node, "slice", value, lower, inclusive_end(end, upper) if inclusive else upper)

    def unwrap(node):
        while node.type == "parenthesized_expression":
            node, = items(node)
        return node

    def method_receiver(node, spelling):
        node = unwrap(node)
        if node.type == "call_expression":
            callee = field(node, "function")
            if callee.type == "field_expression" and text(field(callee, "field")) == spelling:
                if not items(field(node, "arguments")):
                    return unwrap(field(callee, "value"))
        return None

    def byte_string(node):
        if node.type not in {"string_literal", "raw_string_literal"}:
            return None
        raw = text(node).replace("\r\n", "\n")
        if node.type == "string_literal" and raw.startswith('b"'):
            try:
                return decode_bytes(raw[2:-1], rust=True)
            except ValueError as error:
                fail(node, str(error))
        if node.type == "raw_string_literal" and (prefix := re.match(r'br(#*)"', raw)):
            end = len(raw) - len(prefix[1]) - 1
            try:
                return raw[prefix.end():end].encode("ascii")
            except UnicodeEncodeError:
                fail(node, "Rust byte strings require ASCII or byte escapes")
        return None

    def array_size(node, owner, scope=None):
        return portable_expression(node, "usize", owner, scope=scope)[1]

    def array_bytes(node, owner, scope=None):
        length = field(node, "length")
        operands = items(node)
        if length is None:
            return bytes(portable_expression(item, "u8", owner, scope=scope)[1] for item in operands)
        count = array_size(length, owner, scope)
        if count > 1 << 20:
            fail(length, "byte array repeat exceeds 1 MiB of literal data")
        return bytes((portable_expression(operands[0], "u8", owner, scope=scope)[1],)) * count

    def byte_literal(node, expected=None, *, owner=None):
        node = unwrap(node)
        if (data := byte_string(node)) is not None:
            return "&[u8]", data
        if node.type == "unary_expression" and text(node.children[0]) == "*":
            if (data := byte_string(unwrap(items(node)[0]))) is not None:
                return BYTE_ARRAY, data
        if node.type == "type_cast_expression" and type_name(field(node, "type")) == "&[u8]":
            parsed = byte_literal(field(node, "value"), "&[u8]", owner=owner)
            if parsed is not None and parsed[0] == "&[u8]":
                return parsed
        if byte_items and node.type in {"identifier", "scoped_identifier"}:
            spelling = type_name(node)
            if owner is not None or spelling not in local_types and spelling not in const_scope:
                key = constants.reference(current_function if owner is None else owner, spelling, node)
                if key in byte_items:
                    return evaluate_byte_item(key)
        receiver = method_receiver(node, "as_slice")
        operand = reference_operand(node) if receiver is None else receiver
        if operand is not None:
            parsed = byte_literal(operand, BYTE_ARRAY if expected == "&[u8]" else None, owner=owner)
            if parsed is not None and (parsed[0] == BYTE_ARRAY or receiver is not None
                                       and operand.type in {"string_literal", "raw_string_literal"}):
                return "&[u8]", parsed[1]
        if node.type != "array_expression" or node.start_byte in repeats:
            return None
        if owner is None:
            length = field(node, "length")
            if length is not None and identifiers(length, include_scoped=False) & local_types.keys():
                fail(length, "byte array length requires a Rust const expression")
            operands = [unwrap(item) for item in items(node) if item != length]
            if any(item.type not in {"integer_literal", "char_literal"} for item in operands):
                return None
            if expected != BYTE_ARRAY and not any(
                    text(item).startswith("b'") or text(item).endswith("u8") for item in operands):
                return None
        return BYTE_ARRAY, array_bytes(node, current_function if owner is None else owner,
                                       const_scope if owner is None else None)

    @lru_cache(maxsize=None)
    def evaluate_byte_item(symbol):
        ty, length, initializer = byte_items[symbol]
        if symbol in active_byte_items:
            fail(initializer, f"cyclic Rust byte item {symbol!r}")
        active_byte_items.add(symbol)
        try:
            parsed = byte_literal(initializer, ty, owner=symbol)
            if parsed is None or parsed[0] != ty:
                fail(initializer, "expected a constant Rust byte array or byte slice initializer")
            data = parsed[1]
            if length is not None and array_size(length, symbol) != len(data):
                fail(initializer, "Rust byte array length does not match its declaration")
            return ty, data
        finally:
            active_byte_items.remove(symbol)

    def slice_iterator(iterator):
        copied = method_receiver(iterator, "copied")
        view = method_receiver(copied if copied is not None else iterator, "iter")
        if view is None:
            return None
        if opaque_origin(view):
            fail(view, "Rust opaque receiver does not expose slice iteration")
        element = VIEW_ELEMENTS[require_view(view)]
        return view, element if copied is not None else "&" + element

    def closure_value(node):
        value = field(node, "body")
        if value.type == "block" and len(items(value)) == 1:
            item, = items(value)
            if item.type != "expression_statement":
                return item
            if not text(item).rstrip().endswith(";"):
                return items(item)[0]
        return value

    def iterator_parameter(item, ty):
        if item.type == "parameter":
            if type_name(field(item, "type")) != ty:
                fail(item, f"Rust iterator parameter needs type {ty}")
            item = field(item, "pattern")
        while item.type == "reference_pattern" and ty in ITEM_REFS and len(items(item)) == 1:
            item, = items(item)
            ty = ITEM_REFS[ty]
        return name(item, item), ty

    @contextmanager
    def closure_scope(bindings):
        nonlocal local_types, receiver_bounds, in_iterator_closure
        caller, caller_bounds = local_types, receiver_bounds
        enclosing_closure = in_iterator_closure
        in_iterator_closure = True
        local_types = caller | bindings
        for label in bindings:
            local_types.pop("@" + label, None)
            local_types.pop("*" + label, None)
        receiver_bounds = {name: bounds for name, bounds in caller_bounds.items() if name not in bindings}
        try:
            yield
        finally:
            local_types, receiver_bounds = caller, caller_bounds
            in_iterator_closure = enclosing_closure

    def iterator_fold(node, expected):
        if node.type != "call_expression":
            return None
        callee = field(node, "function")
        if callee.type != "field_expression" or text(field(callee, "field")) != "fold":
            return None
        stream = slice_iterator(field(callee, "value"))
        if stream is None:
            return None
        view, item_type = stream
        arguments = items(field(node, "arguments"))
        if len(arguments) != 2 or arguments[1].type != "closure_expression":
            fail(node, "Rust slice fold needs an initial value and a two-parameter closure")
        seed, closure = arguments
        params = items(field(closure, "parameters"))
        if len(params) != 2:
            fail(closure, "Rust slice fold needs two closure parameters")
        accumulator, item = params
        ty = type_name(field(accumulator, "type")) if accumulator.type == "parameter" else None
        ty = ty or type_name(field(closure, "return_type")) or width(seed, expected)
        if ty not in SCALARS:
            fail(seed, "Rust slice fold needs a fixed-width scalar accumulator")
        require(seed, ty)
        annotation = type_name(field(closure, "return_type"))
        if annotation and annotation != ty:
            fail(closure, "Rust fold return type must match the accumulator")
        if accumulator.type == "parameter":
            accumulator = field(accumulator, "pattern")
        byte_name, item_type = iterator_parameter(item, item_type)
        acc_name = name(accumulator, closure)
        if acc_name == byte_name:
            fail(closure, "Rust fold parameters must have distinct names")
        return ty, view, seed, closure_value(closure), acc_name, byte_name, item_type

    def iterator_sum(node, expected):
        if node.type != "call_expression":
            return None
        callee = field(node, "function")
        types = field(callee, "type_arguments")
        method = field(callee, "function") if callee.type == "generic_function" else callee
        if method.type != "field_expression" or text(field(method, "field")) != "sum":
            return None
        receiver = unwrap(field(method, "value"))
        mapper = None
        if receiver.type == "call_expression":
            mapping = field(receiver, "function")
            if mapping.type == "field_expression" and text(field(mapping, "field")) == "map":
                args = items(field(receiver, "arguments"))
                if len(args) != 1:
                    fail(receiver, "Rust iterator map needs one function")
                mapper, = args
                receiver = unwrap(field(mapping, "value"))
        predicate = None
        if receiver.type == "call_expression":
            filter_call = field(receiver, "function")
            if filter_call.type == "field_expression" and text(field(filter_call, "field")) == "filter":
                args = items(field(receiver, "arguments"))
                if len(args) != 1 or args[0].type != "closure_expression":
                    fail(receiver, "Rust iterator filter needs a one-parameter expression closure")
                predicate, = args
                receiver = field(filter_call, "value")
        stream = slice_iterator(receiver)
        if stream is None:
            return None
        if items(field(node, "arguments")) or types is not None and len(items(types)) != 1:
            fail(node, "Rust iterator sum takes zero arguments and at most one result type")
        declared = type_name(items(types)[0]) if types is not None else ""
        if declared == "_":
            declared = ""
        view, byte_type = stream
        element = ITEM_REFS.get(byte_type, byte_type)
        guard = None
        if predicate is not None:
            params = items(field(predicate, "parameters"))
            if len(params) != 1 or type_name(field(predicate, "return_type")) not in {"", "bool"}:
                fail(predicate, "Rust iterator filter needs one parameter and a bool result")
            param, param_type = iterator_parameter(params[0], "&" + byte_type)
            condition = closure_value(predicate)
            with closure_scope({param: param_type}):
                require(condition, "bool")
            guard = param, param_type, condition
        byte = flow_name(node, "sum_byte")
        value = None
        if mapper is None:
            ty = element
        elif mapper.type == "closure_expression":
            parameters = items(field(mapper, "parameters"))
            if len(parameters) != 1:
                fail(mapper, "Rust iterator map needs a one-parameter expression closure")
            byte, byte_type = iterator_parameter(parameters[0], byte_type)
            value = closure_value(mapper)
            annotation = type_name(field(mapper, "return_type"))
            with closure_scope({byte: byte_type}):
                ty = width(value, annotation or declared or expected)
            if annotation and annotation != ty:
                fail(mapper, "Rust map return type does not match its expression")
        else:
            ty = INTEGER_FROM.get(type_name(mapper))
            if ty not in WIDTHS or not lossless_integer_conversion(byte_type, ty):
                fail(mapper, "Rust iterator sum expects an expression closure or a lossless integer conversion")
        if ty not in WIDTHS or declared and ty != declared:
            fail(node, "Rust iterator sum needs a fixed-width integer matching its element type")
        return ty, view, byte, byte_type, value, guard

    def iterator_predicate(node):
        if node.type != "call_expression":
            return None
        callee = field(node, "function")
        method = text(field(callee, "field")) if callee.type == "field_expression" else ""
        if method not in {"any", "all", "position", "rposition"}:
            return None
        stream = slice_iterator(field(callee, "value"))
        if stream is None:
            return None
        view, byte_type = stream
        args = items(field(node, "arguments"))
        if len(args) != 1 or args[0].type != "closure_expression":
            fail(node, "Rust slice search needs a one-parameter expression closure")
        closure, = args
        params = items(field(closure, "parameters"))
        annotation = type_name(field(closure, "return_type"))
        if len(params) != 1 or annotation and annotation != "bool":
            fail(closure, "Rust slice search needs one parameter and a bool result")
        byte, byte_type = iterator_parameter(params[0], byte_type)
        return view, byte, byte_type, closure_value(closure), method

    def iterator_captures(node, value, parameters):
        variables = {part.args[0] for part in nodes(value) if part.kind == "var"}
        captures = sorted(variables - parameters)
        if any(local_types.get(var) not in SCALARS | {"usize"} for var in captures):
            fail(node, "Rust iterator closures may only capture scalar locals")
        return captures

    def contains_byte(node):
        if node.type != "call_expression":
            return None
        callee = field(node, "function")
        if callee.type != "field_expression" or text(field(callee, "field")) != "contains":
            return None
        view = field(callee, "value")
        if width(view) not in READ_VIEWS or opaque_origin(view):
            return None
        args = items(field(node, "arguments"))
        needle = reference_operand(unwrap(args[0])) if len(args) == 1 else None
        if needle is None:
            fail(node, "Rust byte contains needs a shared reference to a u8")
        require(needle, "u8")
        return view, needle

    def lower_contains(node, plan):
        view, needle = plan
        argument = view_expr(view)
        value = checked(needle, "u8")
        byte, key = (flow_name(node, label) for label in ("contains_byte", "contains_key"))
        predicate = make(node, "bin", "==", make(node, "var", byte), make(node, "var", key))
        return lower_slice_predicate(node, argument, predicate, byte, "u8", "any", False, ((key, "u8", value),))

    def iterator_view(element):
        return {"byte_params": (0,)} if element == "u8" else {"tag_params": ((0, "a" + element),)}

    def lower_predicate(node, plan, *, tail=False):
        view, byte, byte_type, closure, method = plan
        argument = view_expr(view)
        with closure_scope({byte: byte_type}):
            predicate = checked(closure, "bool")
        captures = tuple((name, local_types[name], make(node, "var", name))
                         for name in iterator_captures(node, predicate, {byte}))
        return lower_slice_predicate(node, argument, predicate, byte, ITEM_REFS.get(byte_type, byte_type),
                                     method, tail, captures)

    def lower_slice_predicate(node, argument, predicate, byte, element_type, method, tail, captures):
        data = argument if tail else make(node, "var", flow_name(node, "data"))
        index = make(node, "var", flow_name(node, "index"))
        element = slice_element(node, data, index, element_type)
        prefix = ()
        if sum(part.kind == "var" and part.args == (byte,) for part in nodes(predicate)) > 1:
            saved = make(node, "var", flow_name(node, "byte"))
            prefix = (make(node, "set", saved.args[0], "=", element),)
            element = saved
        names = {label: make(node, "var", label) for label, _, _ in captures}
        predicate = substitute_scalar(predicate, names | {byte: element})
        if method == "all":
            if predicate.kind == "bin" and predicate.args[0] in {"==", "!="}:
                op, left, right = predicate.args
                predicate = make(node, "bin", "!=" if op == "==" else "==", left, right)
            else:
                predicate = make(node, "un", "!", predicate)
        if method in {"position", "rposition"}:
            ty = "Option<usize>"
            early = make(node, "ret", make(node, "variant", "H", (index,)))
            otherwise = make(node, "ret", make(node, "variant", "J", ()))
        else:
            ty = "bool"
            early = make(node, "ret", make(node, "num", int(method == "any")))
            otherwise = make(node, "ret", make(node, "num", int(method == "all")))
        end = make(node, "len", data)
        counter = index
        if method == "rposition":
            counter = make(node, "var", flow_name(node, "ordinal"))
            last = make(node, "bin", "-", end, make(node, "num", 1))
            absolute = make(node, "bin", "-", last, counter)
            prefix = (make(node, "set", index.args[0], "=", absolute), *prefix)
        body = (*prefix, make(node, "if", truth(predicate), (early,), ()))
        loop = make(node, "for", counter.args[0], end, body)
        if tail:
            return loop, otherwise
        params = (data.args[0], *names)
        key = element_type, params, loop, otherwise
        if key not in fold_helpers:
            symbol = flow_name(node, f"byte_predicate_{len(fold_helpers)}")
            fold_helpers[key] = Node("fn", (symbol, params, (loop, otherwise)), loop.pos,
                                     internal=True, tag_result=RUST_SUM_TYPES.get(ty, ""), **iterator_view(element_type))
            signatures[symbol] = (f"&[{element_type}]", *(ty for _, ty, _ in captures))
            results[symbol] = ty
        return make(node, "call", fold_helpers[key].args[0], (argument, *(value for _, _, value in captures)))

    def lower_fold(node, plan, *, tail=False):
        ty, view, seed, closure, accumulator, byte, byte_type = plan
        argument = view_expr(view)
        initial = checked(seed, ty)
        with closure_scope({accumulator: ty, byte: byte_type}):
            update = checked(closure, ty)
        return lower_slice_loop(node, argument, initial, ty, update, accumulator, byte,
                                ITEM_REFS.get(byte_type, byte_type), tail=tail)

    def lower_sum(node, plan, *, tail=False):
        ty, view, byte, byte_type, value, guard = plan
        accumulator = flow_name(node, "sum_accumulator")
        element = ITEM_REFS.get(byte_type, byte_type)
        if value is None:
            mapped = integer_cast(node, make(node, "var", byte), element, ty)
        else:
            with closure_scope({byte: byte_type}):
                mapped = checked(value, ty)
        test = None
        if guard is not None:
            # Mapper and filter have separate scopes. A captured scalar can
            # have the same name as the other closure's parameter.
            item = flow_name(node, "filtered_item")
            item_value = make(node, "var", item)

            def bind_element(value, label):
                names = {name: make(node, "var", name) for name in iterator_captures(node, value, {label})}
                return substitute_scalar(value, names | {label: item_value})

            mapped = bind_element(mapped, byte)
            param, param_type, condition = guard
            with closure_scope({param: param_type}):
                predicate = truth(checked(condition, "bool"))
            test = bind_element(predicate, param)
            byte = item
        update = make(node, "bin", "+", make(node, "var", accumulator), mapped)
        if test is not None:
            update = make(node, "call", "select", (test, update, make(node, "var", accumulator)))
        return lower_slice_loop(node, view_expr(view), make(node, "num", 0), ty, update, accumulator, byte,
                                element, tail=tail, sum_result=True)

    def lower_slice_loop(node, argument, initial, ty, update, accumulator, byte, element_type, *,
                         tail=False, sum_result=False):
        caller = local_types
        captures = iterator_captures(node, update, {accumulator, byte})

        def var(label):
            return make(node, "var", label)

        data_arg = argument if tail else var(flow_name(node, "data"))
        state = var(flow_name(node, "fold"))
        index = var(flow_name(node, "index"))
        element = slice_element(node, data_arg, index, element_type)
        reads = sum(value.kind == "var" and value.args == (byte,) for value in nodes(update))
        prefix = ()
        if reads > 1:
            saved = var(flow_name(node, "byte"))
            prefix = (make(node, "set", saved.args[0], "=", element),)
            element = saved
        rename = {label: var(label) for label in captures}
        rename.update({accumulator: state, byte: element})
        update = substitute_scalar(update, rename)
        statement = make(node, "set", state.args[0], "=", update)
        if ty == "u64" and update.kind == "call" and update.args[0] == "select":
            test, yes, no = update.args[1]
            addition = added_value(make(node, "set", state.args[0], "=", yes), state.args[0])
            if no.kind == "var" and no.args == state.args and addition is not None:
                change = make(node, "set", state.args[0], "+=", addition)
                statement = make(node, "if", test, (change,), ())
        steps = (*prefix, statement)
        loop = make(node, "for", index.args[0], make(node, "len", data_arg), steps)
        # Narrow sums reduce in u64 and truncate once; addition commutes with this projection.
        ret = make(node, "ret", truncate(node, state, ty) if sum_result else state)
        if tail:
            return make(node, "set", state.args[0], "=", initial), loop, ret
        params = (data_arg.args[0], *(() if sum_result else state.args), *captures)
        prefix = (make(node, "set", state.args[0], "=", initial),) if sum_result else ()
        key = element_type, params, loop, ret
        if key not in fold_helpers:
            symbol = flow_name(node, f"byte_fold_{len(fold_helpers)}")
            fold_helpers[key] = Node("fn", (symbol, params, (*prefix, loop, ret)), loop.pos,
                                     internal=True, **iterator_view(element_type))
            signatures[symbol] = (f"&[{element_type}]", *(() if sum_result else (ty,)), *(caller[name] for name in captures))
            results[symbol] = ty
        symbol = fold_helpers[key].args[0]
        args = (argument, *(() if sum_result else (initial,)), *(var(name) for name in captures))
        return make(node, "call", symbol, args)

    def foreign_call(node, discard=False):
        block, = items(node)
        statements = items(block)
        call = statements[-1] if statements else None
        if discard and call is not None and call.type == "expression_statement":
            call, = items(call)
        if call is None or call.type != "call_expression":
            fail(node, "unsafe block must end in a supported foreign call")
        symbol = text(field(call, "function"))
        if symbol not in external:
            fail(call, "unsafe blocks support declared H0 foreign calls")
        names, types = external[symbol]
        actual = items(field(call, "arguments"))
        staged = statements[:-1]
        if len(actual) != sum(1 if ty == "u64" else 2 for ty in types):
            fail(call, "foreign call has the wrong number of ABI arguments")
        if staged and len(staged) != len(names):
            fail(node, "expected one staged binding for each foreign argument")
        inputs = []
        prior = set()
        i = 0
        for j, ty in enumerate(types):
            arg = unwrap(actual[i])
            i += 1
            if ty != "u64":
                pointer = method_receiver(arg, "as_mut_ptr" if ty == "&mut[u8]" else "as_ptr")
                size = unwrap(actual[i])
                receiver = method_receiver(field(size, "value"), "len") if (
                    size.type == "type_cast_expression" and type_name(field(size, "type")) == "u64"
                ) else None
                i += 1
                if (pointer is None or receiver is None or pointer.type != "identifier"
                        or receiver.type != "identifier" or text(pointer) != text(receiver)):
                    fail(arg, "pass a view pointer and its own length as u64")
                arg = pointer
            if staged:
                binding = staged[j]
                if (binding.type != "let_declaration" or text(field(binding, "pattern")) != f"nb_arg_{j}"
                        or arg.type != "identifier" or text(arg) != f"nb_arg_{j}"
                        or field(binding, "type") is not None or field(binding, "value") is None):
                    fail(binding, "expected a canonical staged H0 argument")
                arg = field(binding, "value")
                if identifiers(arg) & prior & local_types.keys():
                    fail(arg, "staged foreign arguments must use caller bindings")
                prior.add(f"nb_arg_{j}")
            if ty == "&[u8]":
                require_view(arg, place=False, byte_only=True)
            elif ty == "&mut[u8]":
                if width(arg) not in {"&mut[u8]", "Vec<u8>"}:
                    fail(arg, "foreign write requires a mutable byte view")
            else:
                require(arg, ty)
            inputs.append(arg)
        return symbol[3:], inputs

    def shift_count_type(node, receiver):
        ty = width(node) or "u64"
        if ty not in NUMERIC:
            fail(node, "shift requires an integer count")
        raw = unwrap(node)
        if raw.type == "unary_expression" and text(raw.children[0]) == "-" and unwrap(items(raw)[0]).type == "integer_literal":
            if literal(unwrap(items(raw)[0]), ty, negative=True)[1]:
                fail(node, "shift count cannot be a negative literal")
        if (receiver in WIDTHS and raw.type == "integer_literal"
                and expr(raw).args[0] >= WIDTHS[receiver]):
            fail(node, f"shift count exceeds the width of {receiver}")
        return ty

    def simple_if(node):
        if node.type != "if_expression" or (alternative := field(node, "alternative")) is None:
            return None

        def arm(block):
            if block.type != "block":
                return block
            children = items(block)
            if len(children) != 1:
                return None
            value = children[0]
            if value.type == "expression_statement":
                if text(value).rstrip().endswith(";"):
                    return None
                value = items(value)[0]
            return value if value.type not in {"return_expression", "break_expression", "continue_expression"} else None

        yes = arm(field(node, "consequence"))
        no = arm(items(alternative)[0])
        return (field(node, "condition"), yes, no) if yes is not None and no is not None else None

    def extrema_operands(callee, args, expected):
        explicit = ()
        if callee.type == "generic_function":
            explicit = items(field(callee, "type_arguments"))
            callee = field(callee, "function")
        if callee.type == "field_expression" and (method := text(field(callee, "field"))) in EXTREMA:
            if explicit:
                fail(callee, f"{method} has no method type arguments")
            operands = (field(callee, "value"), *args)
        elif callee.type == "scoped_identifier" and (method := EXTREMA_FUNCTIONS.get("".join(text(callee).split()))):
            operands = tuple(args)
        else:
            return None
        if len(operands) != 2:
            fail(callee, f"{method} needs two integer operands")
        left, right = operands
        if any(opaque_origin(operand) for operand in operands):
            fail(callee, f"{method} needs concrete integer operands")
        requested = None
        if explicit:
            requested = type_name(explicit[0]) if len(explicit) == 1 else None
            if requested not in (*NUMERIC, "_"):
                fail(callee, f"{method} needs one supported integer type argument")
            if requested == "_":
                requested = None
        expected = requested or expected
        ty = width(left, expected) or width(right, expected) or "i32"
        if ty not in NUMERIC or (requested is not None and ty != requested):
            fail(callee, f"{method} needs a supported integer type")
        require(left, ty)
        require(right, ty)
        return method, ty, left, right

    def literal(node, expected=None, *, negative=False):
        token = text(node)
        signed = next((ty for ty in SIGNED if token.endswith(ty)), None)
        parsed = unsigned_literal(token[:-len(signed)] if signed else token)
        if parsed is None:
            fail(node, "expected a fixed-width integer literal")
        suffix, value = parsed
        ty = signed or suffix or expected
        if negative and ty is not None and ty not in SIGNED:
            fail(node, "negation requires a signed integer")
        bits = WIDTHS.get(ty, 64)
        bound = 1 << (bits - (ty in SIGNED))
        if value >= bound + (negative and ty in SIGNED):
            fail(node, f"integer literal exceeds {ty or 'u64'}")
        return ty, value

    def slice_literal(node, expected):
        if node.type == "type_cast_expression":
            expected = type_name(field(node, "type"))
            node = unwrap(field(node, "value"))
        if expected not in TYPED_SLICES or expected not in SHARED_SLICES:
            return None
        source = reference_operand(node)
        if source is None:
            return None
        array = unwrap(source)
        if array.type != "array_expression" or field(array, "length") is not None:
            return None
        element = VIEW_ELEMENTS[expected]
        data = bytearray()
        for entry in items(array):
            entry = unwrap(entry)
            if element == "bool":
                if entry.type != "boolean_literal":
                    fail(entry, "expected a bool slice literal element")
                data.append(int(text(entry) == "true"))
                continue
            negative = entry.type == "unary_expression" and entry.children[0].type == "-"
            value = unwrap(items(entry)[0]) if negative else entry
            if value.type != "integer_literal":
                fail(entry, f"expected a literal {element} slice element")
            ty, bits = literal(value, element, negative=negative)
            if ty != element:
                fail(entry, f"expected a literal {element} slice element")
            data.extend((-bits if negative else bits).to_bytes(WIDTHS[element] // 8, "little", signed=element in SIGNED))
        return expected, element, data.hex()

    @lru_cache(maxsize=None)
    def width(node, expected=None):
        kind = node.type
        children = items(node)
        if kind in {"type_cast_expression", "reference_expression"} and (literal_view := slice_literal(node, expected)):
            return literal_view[0]
        if kind in BYTE_LITERAL_NODES and (item := byte_literal(node, expected)) is not None:
            return item[0]
        if kind == "unsafe_block":
            foreign_call(node)
            return "u64"
        if kind == "parenthesized_expression":
            return width(children[0], expected)
        if kind == "match_expression" and integer_match_type(field(node, "value")) is not None:
            return expected or infer_flow_type(defer_flow(node, local_types.copy())[1])
        if arms := simple_if(node):
            condition, yes, no = arms
            ty = width(no) if expected is None and variant(unwrap(yes)) == "J" else None
            ty = ty or width(yes, expected) or width(no, expected)
            if ty in SCALARS | {"usize"} | RUST_SUM_TYPES.keys():
                require(condition, "bool")
                require(yes, ty)
                require(no, ty)
                return ty
            return None
        if kind in {"identifier", "scoped_identifier"} and (scalar := constant(node)) is not None:
            return scalar[0]
        if kind in {"identifier", "scoped_identifier", "generic_function"} and variant(node) == "J":
            return typed_option(node) or (expected if expected in OPTION_TYPES else "Option<u64>")
        if kind in {"identifier", "self"}:
            return local_types.get(text(node), "u64")
        if kind == "scoped_identifier":
            return "u64"
        if kind == "integer_literal":
            return literal(node, expected)[0]
        if kind == "char_literal" and text(node).startswith("b'"):
            return "u8"
        if kind == "index_expression" and len(children) == 2:
            view_type = require_view(children[0])
            require(children[1], "usize")
            return VIEW_ELEMENTS[view_type]
        if kind == "array_expression" and node.start_byte in repeats:
            require(repeat_count(node), "usize")
            return "Vec<u8>"
        if kind == "reference_expression":
            operand = reference_operand(node)
            if operand is not None:
                if parts := index_range(operand):
                    return f"&[{VIEW_ELEMENTS[require_range(*parts)]}]"
                if (view_type := width(operand)) in VIEW_ELEMENTS:
                    return f"&[{VIEW_ELEMENTS[view_type]}]"
            operand = mutable_operand(node)
            if operand is not None and operand.type in {"identifier", "self", "parenthesized_expression"}:
                view_type = width(operand)
                if view_type == "Vec<u8>":
                    return "&mut[u8]"
                if view_type in VIEW_ELEMENTS and view_type.startswith("&mut["):
                    return view_type
        if kind == "boolean_literal":
            return "bool"
        if kind == "unary_expression":
            target = unwrap(children[0])
            if text(node.children[0]) == "*":
                return "u8" if mutable_byte_place(node) is not None else ITEM_REFS.get(width(target))
            negative = text(node.children[0]) == "-"
            if negative and target.type == "integer_literal":
                return literal(target, expected, negative=True)[0]
            ty = width(children[0], expected)
            if negative and ty is not None and ty not in SIGNED:
                fail(node, "negation requires a signed integer")
            return ty
        if kind == "call_expression":
            callee = field(node, "function")
            args = items(field(node, "arguments"))
            if contains_byte(node) is not None:
                return "bool"
            if plan := iterator_predicate(node):
                return "Option<usize>" if plan[-1] in {"position", "rposition"} else "bool"
            if plan := iterator_sum(node, expected) or iterator_fold(node, expected):
                return plan[0]
            if view := checked_array_get(callee, args):
                return f"Option<{view[0]}>"
            form = variant(callee)
            if form in {"I", "F", "H"} and len(args) == 1:
                if form == "H":
                    option = typed_option(callee) or expected
                    if option in OPTION_TYPES:
                        payload = OPTION_PAYLOADS[option]
                    else:
                        actual = width(args[0])
                        payload = actual if actual in SHARED_SLICES | {"usize"} else "u64"
                    require(args[0], payload)
                    return f"Option<{payload}>"
                require(args[0], "u64")
                return "Result<u64,u64>"
            dispatch = trait_call(callee, args)
            if not dispatch and (extremum := extrema_operands(callee, args, expected)):
                return extremum[1]
            if dispatch or callee.type in {"identifier", "generic_function"}:
                symbol, args = dispatch if dispatch else (call_target(callee, args, expected), args)
                types = signatures.get(symbol, ("u64",) * len(args))
                for i, (arg, arg_type) in enumerate(zip(args, types)):
                    if not dispatch and callee not in resolved_calls and opaque_origin(arg):
                        fail(arg, "a Rust opaque argument needs an inferred type parameter")
                    if (not i and dispatch and callee.type == "field_expression"
                            and arg_type in BORROWED_SELF.values() and width(arg) == "Vec<u8>"):
                        continue
                    require(arg, arg_type)
                return resolve_return(symbol, callee)
            if word := endian_array(callee, args):
                return f"u{word[0]}"
            if (target := INTEGER_FROM.get(type_name(callee))) and len(args) == 1:
                if opaque_origin(args[0]):
                    fail(args[0], "cannot convert a Rust opaque value as a concrete integer")
                source = width(args[0])
                if not lossless_integer_conversion(source, target):
                    fail(node, f"{target}::from needs a lossless integer conversion")
                return target
            if callee.type == "field_expression":
                method = text(field(callee, "field"))
                receiver = field(callee, "value")
                if opaque_origin(receiver):
                    fail(callee, f"Rust opaque receiver does not expose method {method!r}")
                converted = index_conversion(receiver, method, args)
                if converted is not None:
                    require(converted, "u64")
                    return "usize"
                if method == "len" and not args:
                    require_view(receiver)
                    return "usize"
                actual = width(receiver)
                actual = ITEM_REFS.get(actual, "u8" if actual == "&mut u8" else actual)
                if actual not in WIDTHS:
                    fail(receiver, "integer methods need a fixed-width receiver")
                if method in {"wrapping_shl", "wrapping_shr"} | ROTATES:
                    if len(args) == 1:
                        require(args[0], "u32")
                elif method in WRAPPING:
                    for arg in args:
                        require(arg, actual)
                return "u32" if method in {"count_ones", "count_zeros", "leading_zeros", "trailing_zeros"} else actual
        if kind == "type_cast_expression" and (target := type_name(field(node, "type"))) in NUMERIC:
            value = field(node, "value")
            if opaque_origin(value):
                fail(value, "cannot cast a Rust opaque value as a concrete integer")
            source = width(value)
            if (source == "usize" and target in SIGNED) or (source in SIGNED and target == "usize"):
                fail(node, "cast signed values through a fixed-width integer for H0")
            if source in {"bool", *NUMERIC}:
                return target
            fail(node, "cast requires a typed integer or boolean value")
        if kind == "try_expression":
            return OPTION_PAYLOADS.get(try_type(children[0]), "u64")
        if kind == "binary_expression":
            left, right = field(node, "left"), field(node, "right")
            if opaque_origin(left) or opaque_origin(right):
                fail(node, "Rust opaque operands require a method from their declared traits")
            op = token(node, left, right)
            if op in {"&&", "||"}:
                require(left, "bool")
                require(right, "bool")
                return "bool"
            if op in SHIFTS:
                actual = width(left, expected)
                if actual is not None and actual not in WIDTHS:
                    fail(node, "shift requires a fixed-width integer left operand")
                require(right, shift_count_type(right, actual))
                return actual
            compare = op in COMPARE
            actual = width(left) or width(right) or (None if compare else expected)
            if actual is None and compare:
                fail(node, "comparison needs an explicitly typed integer or boolean operand")
            if actual is not None:
                require(left, actual)
                require(right, actual)
                if actual == "usize" and not compare:
                    fail(node, "arithmetic requires a fixed-width Rust integer")
                if actual in VIEW_ELEMENTS:
                    fail(node, "slice comparison is outside the H0 subset")
                if actual == "bool" and not compare and op not in BITWISE:
                    fail(node, "unsupported Rust boolean operator")
            return "bool" if compare else actual
        return None

    def require(node, expected):
        actual = width(node, expected)
        if actual != expected and not (expected in SHARED_SLICES and actual == "&mut" + expected[1:]):
            fail(node, f"expected a Rust {expected} expression")

    def checked(node, expected):
        require(node, expected)
        return expr(node, expected)

    def owned_value(node, lowered):
        if lowered.kind == "var":
            return make(node, "move", lowered.args[0])
        return lowered

    def return_value(node):
        nonlocal current_result
        if return_witness is not None:
            origin = opaque_origin(node)
            if return_witness and return_witness[0] != origin:
                fail(node, "Rust impl Trait branches must return one hidden type")
            if not return_witness:
                return_witness.append(origin)
        if current_result is None:
            inferred = width(node)
            if inferred not in {"Vec<u8>", *SCALARS, *RUST_SUM_TYPES}:
                fail(node, "Rust impl Trait return needs an explicitly typed concrete value")
            current_result = inferred
        value = checked(node, current_result)
        if value.kind == "typed_variant" and value.args[0] == RUST_SUM_TYPES.get(current_result):
            value = make(node, "variant", *value.args[1:])
        return owned_value(node, value) if current_result == "Vec<u8>" else value

    def try_type(node):
        family = sum_family(current_result)
        if family is None:
            fail(node, "? requires a matching Result or Option return")
        if unwrap(node).type in VALUE_FLOW:
            inferred = width(node) if simple_if(unwrap(node)) else None
            actual = ((inferred or current_result)
                      if SLICE_OPTIONS.keys() & {inferred, current_result} else current_result)
        else:
            actual = width(node, current_result)
        if sum_family(actual) != family:
            fail(node, "? requires a matching Result or Option return")
        return actual

    def return_statements(node):
        value = unwrap(node)
        if return_witness is None and current_result in {"bool", "Option<usize>"}:
            predicate = iterator_predicate(value)
            if predicate is not None and predicate[0].type in {"identifier", "self"}:
                if (predicate[-1] in {"position", "rposition"}) != (current_result == "Option<usize>"):
                    fail(value, f"expected a Rust {current_result} expression")
                return lower_predicate(value, predicate, tail=True)
        if return_witness is None and current_result in SCALARS:
            sum_plan = iterator_sum(value, current_result)
            plan = sum_plan or iterator_fold(value, current_result)
            if plan is not None:
                if plan[0] != current_result:
                    fail(value, f"expected a Rust {current_result} expression")
                if plan[1].type in {"identifier", "self"}:
                    lower = lower_sum if sum_plan else lower_fold
                    return lower(value, plan, tail=True)
        return make(node, "ret", return_value(node))

    def truth(value):
        if value.kind == "bin" and value.args[0] in {"==", "!="}:
            op, left, right = value.args
            if left.kind == "num" and left.args == (0,):
                left, right = right, left
            if right.kind == "num" and right.args == (0,):
                return left if op == "!=" else Node("un", ("!", left), value.pos)
        return value

    def low_bits(value, mask):
        # Removing masks is safe only along operands that cannot move high bits down.
        if value.kind == "un" and value.args[0] in {"-", "~"}:
            op, operand = value.args
            return Node("un", (op, low_bits(operand, mask)), value.pos)
        if value.kind != "bin":
            return value
        op, left, right = value.args
        if op == "&" and right.kind == "num" and right.args[0] & mask == mask:
            return low_bits(left, mask)
        if op in BITWISE | {"+", "-", "*", "<<"}:
            return Node("bin", (op, low_bits(left, mask), right if op == "<<" else low_bits(right, mask)), value.pos)
        return value

    def truncate(node, value, ty):
        if ty not in NARROW:
            return value
        mask = (1 << NARROW[ty]) - 1
        if value.kind == "bin" and value.args[0] == ">>":
            amount = value.args[2]
            if amount.kind == "num" and (amount.args[0] & 63) >= 64 - NARROW[ty]:
                return value
        return make(node, "bin", "&", low_bits(value, mask), make(node, "num", mask))

    def sign_extend(node, value, ty):
        if ty not in SIGNED or ty == "i64":
            return value
        shift = make(node, "num", 64 - SIGNED[ty])
        return make(node, "call", "sar", (make(node, "bin", "<<", value, shift), shift))

    def integer_cast(node, value, source, target):
        source_bits = 1 if source == "bool" else WIDTHS.get(source, 64)
        target_bits = WIDTHS.get(target, 64)
        if source_bits < target_bits and source in SIGNED:
            return truncate(node, sign_extend(node, value, source), target)
        return truncate(node, value, target) if source_bits > target_bits else value

    def slice_element(node, view, index, element):
        # Imported scalar calculations carry bits in u64. Typed H0 views
        # enforce the element type at each load and store.
        value = make(node, "load", view, index)
        if element in {"u8", "u64"}:
            return value
        if element == "bool":
            return make(node, "call", "bool_to_u64", (value,))
        if element in SIGNED:
            if element != "i64":
                value = make(node, "call", "signed_widen", (value,))
            return truncate(node, make(node, "call", "unsigned_bits", (value,)), element)
        return make(node, "call", "widen", (value,))

    def lower_endian_array(node, plan):
        bits, big_endian, elements = plan
        values = [expr(element, "u8") for element in elements]
        if all(value.kind == "load" and value.args[0].kind == "var" for value in values):
            view, start = values[0].args

            def adjacent(value, distance):
                source, index = value.args
                if source.args != view.args:
                    return False
                if start.kind == "num":
                    return index.kind == "num" and index.args[0] == start.args[0] + distance
                if start.kind == "var" and index.kind == "bin" and index.args[0] == "+":
                    left, right = index.args[1:]
                    if left.kind == "num":
                        left, right = right, left
                    return left.kind == "var" and left.args == start.args and right.kind == "num" and right.args == (distance,)
                return False

            if all(adjacent(value, i) for i, value in enumerate(values[1:], start=1)):
                result = make(node, "call", f"load{bits}{'be' if big_endian else ''}", (view, start))
                return make(node, "call", "widen", (result,)) if bits < 64 else result
        shifts = range(0, bits, 8)
        lanes = [make(node, "bin", "<<", value, make(node, "num", shift)) if shift else value
                 for value, shift in zip(values, reversed(shifts) if big_endian else shifts)]
        result = lanes[0]
        for lane in lanes[1:]:
            result = make(node, "bin", "|", result, lane)
        return result

    def store_slice_element(node, place, right, target, index, element):
        op = token(node, place, right)
        update = op[:-1]
        expected = shift_count_type(right, element) if update in SHIFTS else element
        value = checked(right, expected)
        if op != "=" and element == "bool" and update not in BITWISE:
            fail(node, "unsupported compound update for a bool slice element")
        prefix = []
        if total_index_bound(value) is None:
            saved = flow_name(right, "slice_rhs")
            prefix.append(make(right, "set", saved, "=", value))
            value = make(right, "var", saved)
        position = checked(index, "usize")
        if op != "=":
            if position.kind not in {"num", "var"}:
                saved = flow_name(index, "slice_index")
                prefix.append(make(index, "set", saved, "=", position))
                position = make(index, "var", saved)
            current = slice_element(place, make(place, "var", target), position, element)
            value = scalar_binary(node, element, update, current, value)
        if element != "u64":
            value = make(node, "call", "signed_bits" if element == "i64" else element, (value,))
        return (*prefix, make(node, "store", target, position, value))

    def signed_division(node, ty, op, left, right, wrapping):
        bits = SIGNED[ty]
        mask, sign = (1 << bits) - 1, 1 << (bits - 1)
        intrinsic = "sdiv" if op == "/" else "srem"
        if wrapping or (right.kind == "num" and right.args != (mask,)):
            value = make(node, "call", intrinsic, (sign_extend(node, left, ty), sign_extend(node, right, ty)))
            return truncate(node, value, ty)
        key = ty, op
        if key not in division_helpers:
            target = f"_h0_{ty}_{intrinsic}"
            while target in occupied or target in signatures:
                target += "_"
            occupied.add(target)
            trap = f"?a=={sign}&&b=={mask}{{^0/0}}"
            narrow = f"&{mask}" if bits < 64 else ""
            a, b = (f"sar({x}<<{64 - bits},{64 - bits})" for x in "ab") if narrow else ("a", "b")
            body = f"{trap}^{intrinsic}({a},{b}){narrow}"
            fn, = Parser(f"{target}(a,b){{{body}}}", path).parse()
            division_helpers[key] = Node(fn.kind, fn.args, make(node, "num", 0).pos, internal=True)
        return make(node, "call", division_helpers[key].args[0], (left, right))

    def scalar_binary(node, ty, op, left, right, *, wrapping=False):
        if ty in SIGNED and op in {"/", "%"}:
            return signed_division(node, ty, op, left, right, wrapping)
        if ty in NARROW and op in SHIFTS:
            right = make(node, "bin", "&", right, make(node, "num", NARROW[ty] - 1))
        if ty in SIGNED and op == ">>":
            return truncate(node, make(node, "call", "sar", (sign_extend(node, left, ty), right)), ty)
        if ty in SIGNED and op in COMPARE - {"==", "!="}:
            sign = make(node, "num", 1 << (SIGNED[ty] - 1))
            if right.kind == "num" and right.args == (0,) and op in {"<", ">="}:
                return make(node, "bin", ">=" if op == "<" else "<", left, sign)
            left, right = make(node, "bin", "^", left, sign), make(node, "bin", "^", right, sign)
        value = make(node, "bin", op, left, right)
        return truncate(node, value, ty) if op in {"+", "-", "*", "<<"} else value

    def scalar_extremum(node, method, ty, left, right):
        def selection(a, b):
            test = scalar_binary(node, ty, EXTREMA[method], a, b)
            return make(node, "call", "select", (test, a, b))

        def cheap(value):
            return value.kind in {"num", "var"} or value.kind == "len" and value.args[0].kind == "var"

        if cheap(left) and cheap(right):
            return selection(left, right)
        key = method, ty
        if key not in extrema_helpers:
            symbol = flow_name(node, f"{ty}_{method}")
            params = ("a", "b")
            a, b = (make(node, "var", param) for param in params)
            body = (make(node, "ret", selection(a, b)),)
            extrema_helpers[key] = Node("fn", (symbol, params, body), body[0].pos, internal=True)
        return make(node, "call", extrema_helpers[key].args[0], (left, right))

    def expr(node, expected=None):
        nonlocal local_types
        kind = node.type
        a = items(node)
        if kind in {"type_cast_expression", "reference_expression"} and (literal_view := slice_literal(node, expected)):
            return make(node, "array_literal", *literal_view[1:])
        if kind in BYTE_LITERAL_NODES and (item := byte_literal(node, expected)) is not None:
            return make(node, "bytes", item[1].hex())
        if kind == "match_expression" and integer_match_type(field(node, "value")) is not None:
            label = flow_name(node, "expression")
            caller = local_types
            try:
                prefix = flow_assignment(node, caller.copy(), label, expected, fresh=True)
            finally:
                local_types = caller
            return make(node, "_value_flow", make(node, "var", label), prefix)
        if arms := simple_if(node):
            test, yes, no = arms
            ty = width(node, expected)
            if ty in SCALARS | {"usize"} | RUST_SUM_TYPES.keys():
                operands = truth(checked(test, "bool")), checked(yes, ty), checked(no, ty)
                selection = make(node, "call", "select", operands)
                if ty in RUST_SUM_TYPES and has_deferred(selection):
                    selection = replace(selection, element_type=ty)
                return selection
        if kind == "unsafe_block":
            target, args = foreign_call(node)
            return make(node, "call", target, tuple(expr(arg) for arg in args))
        if kind in {"identifier", "scoped_identifier"} and (scalar := constant(node)) is not None:
            return make(node, "num", scalar[1])
        if kind in {"identifier", "scoped_identifier", "generic_function"} and variant(node) == "J":
            if tag := SLICE_OPTIONS.get(width(node, expected)):
                return make(node, "typed_variant", tag, "J", ())
            return make(node, "variant", "J", ())
        if kind in {"identifier", "self"}:
            if "*" + text(node) in local_types:
                fail(node, "a mutable byte iteration binding must be dereferenced")
            return make(node, "var", text(node) if kind == "self" else name(node, node))
        if kind == "integer_literal":
            return make(node, "num", literal(node, expected)[1])
        if kind == "char_literal" and text(node).startswith("b'"):
            return make(node, "num", constants.expression(node, "u8", current_function)[1])
        if kind == "boolean_literal":
            return make(node, "num", int(text(node) == "true"))
        if kind == "parenthesized_expression":
            return expr(a[0], expected)
        if kind == "try_expression":
            if in_iterator_closure:
                fail(node, "? inside an iterator closure needs a separate tagged closure return")
            operand = unwrap(a[0])
            ty = try_type(operand)
            if operand.type in VALUE_FLOW:
                label = flow_name(node, "operand")
                caller = local_types
                try:
                    prefix = flow_assignment(operand, caller.copy(), label, ty, fresh=True)
                finally:
                    local_types = caller
                return make(node, "_try", make(node, "var", label), prefix)
            return make(node, "_try", checked(operand, ty), ())
        if kind == "index_expression" and len(a) == 2:
            element = VIEW_ELEMENTS[require_view(a[0])]
            return slice_element(node, view_expr(a[0]), expr(a[1]), element)
        if kind == "array_expression" and node.start_byte in repeats:
            return make(node, "alloc", expr(repeat_count(node)))
        if kind == "reference_expression":
            operand = reference_operand(node)
            if operand is not None:
                if parts := index_range(operand):
                    return range_expr(node, *parts)
                if width(operand) in VIEW_ELEMENTS:
                    return expr(operand)
            operand = mutable_operand(node)
            if operand is not None and operand.type in {"identifier", "self", "parenthesized_expression"}:
                if width(node) is not None:
                    return expr(operand)
        if kind == "binary_expression":
            left, right = field(node, "left"), field(node, "right")
            op = token(node, left, right)
            if op in PREC:
                ty = width(node, expected)
                left_type = (width(left) or width(right)) if op in COMPARE else ty
                operands = expr(left, left_type), expr(right, None if op in SHIFTS else left_type)
                if op in {"&&", "||"}:
                    operands = tuple(map(truth, operands))
                return scalar_binary(node, left_type, op, *operands)
        if kind == "type_cast_expression":
            target = type_name(field(node, "type"))
            if target in NUMERIC:
                value = field(node, "value")
                return integer_cast(node, expr(value), width(value), target)
        if kind == "call_expression":
            callee = field(node, "function")
            args = items(field(node, "arguments"))
            if plan := contains_byte(node):
                return lower_contains(node, plan)
            if plan := iterator_predicate(node):
                return lower_predicate(node, plan)
            if plan := iterator_sum(node, expected):
                return lower_sum(node, plan)
            if plan := iterator_fold(node, expected):
                return lower_fold(node, plan)
            if view := checked_array_get(callee, args):
                _, receiver, start, end = view
                return make(node, "call", ARRAY_RANGE, (expr(receiver), checked(start, "usize"), checked(end, "usize")))
            form = variant(callee)
            if form in {"I", "F", "H"} and len(args) == 1:
                payload = OPTION_PAYLOADS.get(width(node, expected)) if form == "H" else None
                return make(node, "variant", form, (expr(args[0], payload),))
            dispatch = trait_call(callee, args)
            if not dispatch and (extremum := extrema_operands(callee, args, expected)):
                method, ty, left, right = extremum
                return scalar_extremum(node, method, ty, expr(left, ty), expr(right, ty))
            if dispatch or callee.type in {"identifier", "generic_function"}:
                fn_name, args = dispatch if dispatch else (call_target(callee, args), args)
                if fn_name in external:
                    fail(node, "foreign call requires an unsafe block")
                types = signatures.get(fn_name, ())
                operands = []
                for i, arg in enumerate(args):
                    value = expr(arg, types[i] if i < len(types) else None)
                    if i < len(types) and types[i] == "Vec<u8>":
                        value = owned_value(arg, value)
                    operands.append(value)
                return make(node, "call", fn_name, tuple(operands))
            if word := endian_array(callee, args):
                return lower_endian_array(node, word)
            if (target := INTEGER_FROM.get(type_name(callee))) and len(args) == 1:
                return integer_cast(node, expr(args[0]), width(args[0]), target)
            if callee.type == "field_expression":
                method = text(field(callee, "field"))
                receiver = field(callee, "value")
                converted = index_conversion(receiver, method, args)
                if converted is not None:
                    return expr(converted)
                if method == "len" and not args:
                    return make(node, "len", view_expr(receiver))
                receiver_type = width(receiver)
                place = mutable_byte_binding(receiver)
                value = load_byte_place(receiver, place) if place is not None else expr(receiver)
                receiver_type = ITEM_REFS.get(receiver_type, "u8" if receiver_type == "&mut u8" else receiver_type)
                if method in WRAPPING and len(args) == 1:
                    shift = WRAPPING[method] in SHIFTS
                    raw = args[0]
                    if (shift and raw.type == "type_cast_expression"
                            and type_name(field(raw, "type")) == "u32"):
                        raw = field(raw, "value")
                    return scalar_binary(node, receiver_type, WRAPPING[method], value,
                                         expr(raw, "u32" if shift else receiver_type), wrapping=True)
                if method == "wrapping_neg" and not args:
                    return truncate(node, make(node, "un", "-", value), receiver_type)
                if method in {"count_ones", "count_zeros"} and not args:
                    ones = make(node, "call", "pop", (value,))
                    if method == "count_ones":
                        return ones
                    return make(node, "bin", "-", make(node, "num", WIDTHS[receiver_type]), ones)
                if method == "leading_zeros" and not args:
                    value = truncate(node, value, receiver_type)
                    count = make(node, "call", "clz64", (value,))
                    bias = 64 - WIDTHS[receiver_type]
                    return make(node, "bin", "-", count, make(node, "num", bias)) if bias else count
                if method == "trailing_zeros" and not args:
                    value = truncate(node, value, receiver_type)
                    bits = WIDTHS[receiver_type]
                    if bits < 64:
                        value = make(node, "bin", "|", value, make(node, "num", 1 << bits))
                    return make(node, "call", "ctz64", (value,))
                if method in ROTATES and len(args) == 1:
                    raw = args[0]
                    if raw.type == "type_cast_expression" and type_name(field(raw, "type")) == "u32":
                        raw = field(raw, "value")
                    if receiver_type in NARROW:
                        # Repeat the narrow bits across the word so native rotate also wraps each lane.
                        lanes = ((1 << 64) - 1) // ((1 << NARROW[receiver_type]) - 1)
                        value = make(node, "bin", "*", value, make(node, "num", lanes))
                    count = expr(raw)
                    if method == "rotate_right":
                        count = make(node, "un", "-", count)
                    return truncate(node, make(node, "call", "rol", (value, count)), receiver_type)
        if kind == "unary_expression" and text(node.children[0]) == "*":
            if (place := mutable_byte_place(node)) is not None:
                return load_byte_place(node, place)
            if width(a[0]) in ITEM_REFS:
                return expr(a[0])
        if kind == "unary_expression" and text(node.children[0]) == "-":
            target = unwrap(a[0])
            if target.type == "integer_literal":
                ty, value = literal(target, expected, negative=True)
                return make(node, "num", (-value) & ((1 << SIGNED[ty]) - 1))
            ty = width(a[0], expected)
            return truncate(node, make(node, "un", "-", expr(a[0], ty)), ty)
        if kind == "unary_expression" and text(node.children[0]) == "!":
            operand_width = width(a[0], expected)
            if operand_width not in SCALARS:
                fail(node, "complement requires a fixed-width Rust integer or bool")
            operand = expr(a[0], operand_width)
            if operand_width in NARROW:
                return make(node, "bin", "^", operand, make(node, "num", (1 << NARROW[operand_width]) - 1))
            return make(node, "un", "!" if operand_width == "bool" else "~", operand)
        fail(node, f"unsupported Rust expression {kind}")

    def error_at_offset(message, pos):
        raise H0Error(f"{path}:{(pos >> 32) + 1}:{(pos & 0xFFFFFFFF) + 1}: {message}")

    propagation_index = 0

    def temporary(node):
        nonlocal propagation_index
        while True:
            label = f"_propagate_{propagation_index}"
            propagation_index += 1
            if label not in source:
                return Node("var", (label,), node.pos)

    def assign(target, value):
        return Node("set", (target.args[0], "=", value), target.pos)

    def needs_sequence(value, updates=()):
        return any(part.kind == "var" and part.args[0] in updates
                   or part.kind in {"load", "slice", "tail", "array_load", "array_slice", "array_tail", "record_load",
                                    "alloc", "array_alloc", "array_clone", "record_new", "move"}
                   or part.kind == "bin" and part.args[0] in {"/", "%"}
                   or part.kind == "call" and part.args[0] not in {"pop", "rol", "sar", "select"}
                   for part in nodes(value))

    def reassigned(statements):
        return {part.args[0] for part in nodes(tuple(statements)) if part.kind == "set"}

    def save_operand(operand, prefix, updates=()):
        # Pure scalar arithmetic can stay inline across a propagation boundary.
        if not needs_sequence(operand, updates):
            return operand
        if (operand.kind in {"alloc", "array_alloc", "array_clone", "record_new", "move"}
                or operand.kind == "call" and results.get(operand.args[0]) == "Vec<u8>"):
            error_at_offset("bind owned arguments separately before a later control-flow operand", operand.pos)
        saved = temporary(operand)
        prefix.append(assign(saved, operand))
        return saved

    def ordered(args):
        """Emit propagation before the enclosing instruction, preserving eager operand order."""
        prefix = []
        values = []
        for arg in args:
            if isinstance(arg, tuple):
                before, value = ordered(arg)
            elif isinstance(arg, Node):
                before, value = propagation_expression(arg)
            else:
                before, value = (), arg
            if before or isinstance(value, Node) and needs_sequence(value):
                updates = reassigned(before)
                for i, earlier in enumerate(values):
                    if isinstance(earlier, Node):
                        values[i] = save_operand(earlier, prefix, updates)
                prefix.extend(before)
            values.append(value)
        return prefix, tuple(values)

    def propagation_expression(node):
        kind, args, pos = node.kind, node.args, node.pos
        if kind == "_value_flow":
            value, body = args
            return tuple(propagation_block(body)), value
        if kind == "_try":
            operand, body = args
            prefix, operand = propagation_expression(operand)
            value = temporary(node)
            return (*propagation_block(body), *prefix, Node("trybind", (value.args[0], operand), pos)), value
        if kind == "bin" and args[0] in {"&&", "||"}:
            op, left, right = args
            before, test = propagation_expression(left)
            branch, value = propagation_expression(right)
            if not branch:
                return before, replace(node, args=(op, test, value))
            result = temporary(node)
            zero = Node("num", (0,), pos)
            if op == "||":
                test = Node("un", ("!", test), pos)
            update = assign(result, Node("bin", ("!=", value, zero), pos))
            return (*before, assign(result, Node("num", (int(op == "||"),), pos)),
                    Node("if", (test, (*branch, update), ()), pos)), result
        if kind == "call" and args[0] == "select":
            test, yes, no = args[1]
            before, test = propagation_expression(test)
            left, yes = propagation_expression(yes)
            right, no = propagation_expression(no)
            if not (left or right):
                return before, replace(node, args=("select", (test, yes, no)), element_type="")
            result = temporary(node)
            return (*before, assign(result, flow_initial(node.element_type, pos)),
                    Node("if", (test, (*left, assign(result, yes)), (*right, assign(result, no))), pos)), result
        prefix, values = ordered(args)
        return prefix, replace(node, args=values)

    def propagation_loop_guard(test):
        pos = test.pos
        if test.kind == "bin" and test.args[0] in {"&&", "||"}:
            op, left, right = test.args
            if op == "&&":
                yield from propagation_loop_guard(left)
                yield from propagation_loop_guard(right)
            else:
                prefix, first = propagation_expression(left)
                yield from prefix
                yield Node("if", (Node("un", ("!", first), pos), tuple(propagation_loop_guard(right)), ()), pos)
        else:
            prefix, test = propagation_expression(test)
            yield from prefix
            yield Node("if", (Node("un", ("!", test), pos), (Node("break", (0,), pos),), ()), pos)

    def has_deferred(node):
        return any(part.kind in DEFERRED_EXPRESSIONS for part in nodes(node))

    def propagation_block(statements):
        for node in statements:
            kind, args, pos = node.kind, node.args, node.pos
            if kind == "_try_discard":
                prefix, _ = propagation_expression(args[0])
                yield from prefix
                continue
            if not has_deferred(node):
                yield node
                continue
            if kind == "while":
                test, body = args
                body = tuple(propagation_block(body))
                if has_deferred(test):
                    body = (*propagation_loop_guard(test), *body)
                    test = Node("num", (1,), pos)
                yield replace(node, args=(test, body))
                continue
            fields = BLOCK_FIELDS.get(kind, ())
            if kind == "store":
                # Rust evaluates the assigned value before the index (and its bounds check).
                target, index, value = args
                before, value = propagation_expression(value)
                indexing, index = propagation_expression(index)
                prefix = list(before)
                value = save_operand(value, prefix, reassigned(indexing))
                prefix.extend(indexing)
                values = (target, index, value)
            else:
                prefix, values = ordered(tuple(arg for i, arg in enumerate(args) if i not in fields))
                values = iter(values)
                values = tuple(tuple(propagation_block(arg)) if i in fields else next(values)
                               for i, arg in enumerate(args))
            yield from prefix
            yield replace(node, args=values)

    @lru_cache(maxsize=None)
    def split_binding(node):
        if node.type != "let_declaration":
            return None
        pattern, value = field(node, "pattern"), field(node, "value")
        if pattern.type != "tuple_pattern" or value is None or value.type != "call_expression":
            return None
        method = field(value, "function")
        if method.type != "field_expression" or text(field(method, "field")) != "split_at_mut":
            return None
        variables = [x for x in pattern.children if (x.is_named and x.type not in COMMENTS) or x.type == "_"]
        args = items(field(value, "arguments"))
        if len(variables) != 2 or len(args) != 1 or field(node, "type") is not None:
            fail(node, "expected two local split_at_mut bindings and one pivot")
        bindings = [items(x)[-1] if x.type == "mut_pattern" else x for x in variables]
        return name(field(method, "value"), node), args[0], *(
            f"_split{item.start_byte}" if text(item) == "_" else name(item, node) for item in bindings)

    @lru_cache(maxsize=None)
    def identifiers(node, *, include_scoped=True):
        found = set()
        pending = [node]
        while pending:
            child = pending.pop()
            if child.type == "identifier":
                found.add(text(child))
            elif include_scoped or child.type != "scoped_identifier":
                pending.extend(items(child))
        return frozenset(found)

    def sequence(children, scope, tail):
        nonlocal local_types
        output = []
        index = 0
        last_use = {name: i + 1 for i, child in enumerate(children) for name in identifiers(child)}
        while index < len(children):
            child = children[index]
            split = split_binding(child)
            if split is None:
                output.extend(lower_statement(child, scope, tail if index == len(children) - 1 else False))
                index += 1
                continue
            source, pivot, left, right = split
            if scope.get(source) not in {"Vec<u8>", "&mut[u8]"} or left == right or left in scope or right in scope:
                fail(child, "split_at_mut needs a writable buffer and two fresh bindings")
            local_types = scope
            pivot = checked(pivot, "usize")
            aliases = {left, right}
            end = max(index + 1, last_use.get(left, 0), last_use.get(right, 0))
            j = index + 1
            while j < end:
                nested = split_binding(children[j])
                if nested is not None and nested[0] in aliases:
                    aliases.update(nested[2:])
                    end = max(end, *(last_use.get(name, 0) for name in nested[2:]))
                j += 1
            inner = scope | {left: "&mut[u8]", right: "&mut[u8]"}
            body_nodes = sequence(children[index + 1:end], inner, tail if end == len(children) else False)
            for var, ty in inner.items():
                if var not in scope and last_use.get(var, 0) > end and var not in {left, right}:
                    if ty not in SCALARS | {"usize"}:
                        fail(child, "only scalar locals may cross the end of an imported split block")
                    scope[var] = ty
                    output.append(make(child, "set", var, "=", make(child, "num", 0)))
            output.append(make(child, "split", source, pivot, left, right, body_nodes))
            index = end
        return tuple(output)

    def body(node, inherited, tail=False):
        nonlocal local_types
        previous = local_types
        scope = inherited.copy()
        children = items(node)
        try:
            if callable(tail) and not children:
                fail(node, "expected a value at the end of the Rust branch")
            return sequence(children, scope, tail)
        finally:
            local_types = previous

    def lower_statement(node, scope, tail=False):
        lowered = stmt(node, scope, tail)
        return lowered if isinstance(lowered, tuple) else (lowered,)

    def flow_name(node, purpose):
        name = f"_flow_{purpose}_{node.start_byte}"
        while name in source:
            name += "_"
        return name

    def select_safe(value):
        for part in nodes(value):
            if part.kind in {"alloc", "move"} | DEFERRED_EXPRESSIONS:
                return False
            if part.kind == "call":
                symbol = part.args[0]
                _, foreign_types = external.get("h0_" + symbol, ((), ()))
                if {"&mut[u8]", "Vec<u8>"}.intersection(signatures.get(symbol, foreign_types)):
                    return False
        return True

    def defer_flow(value, scope):
        nonlocal local_types
        caller = local_types
        leaves = []

        def defer(node, arm_scope):
            index = len(leaves)
            leaves.append((node, arm_scope.copy()))
            return make(node, "_flow_value", index)

        try:
            return lower_statement(value, scope, defer), leaves
        finally:
            local_types = caller

    def infer_flow_type(leaves):
        nonlocal local_types
        caller = local_types
        try:
            for node, arm_scope in leaves:
                local_types = arm_scope
                if (ty := width(node)) is not None:
                    return ty
        finally:
            local_types = caller
        return None

    def flow_initial(ty, pos):
        zero = Node("num", (0,), pos)
        if ty in SLICE_OPTIONS:
            return Node("typed_variant", (SLICE_OPTIONS[ty], "J", ()), pos)
        if ty in RUST_SUM_TYPES:
            return Node("variant", ("F", (zero,)) if ty.startswith("Result") else ("J", ()), pos)
        return zero

    def flow_assignment(value, scope, target, expected, *, fresh=False):
        """Lower control flow into one outer binding with branch-local computations."""
        nonlocal local_types
        annotated = fresh and expected is not None
        join = flow_name(value, "join") if fresh and target in identifiers(value) else target
        lowered, leaves = defer_flow(value, scope)
        if expected is None:
            expected = infer_flow_type(leaves) or "i32"
        if expected not in SCALARS | {"usize"} | RUST_SUM_TYPES.keys():
            fail(value, "branch assignment supports scalar, Result and Option values")

        def finalized_block(body):
            return tuple(item for stmt in body for item in finished_statement(stmt))

        def finished_statement(node):
            nonlocal local_types
            if node.kind != "_flow_value":
                fields = BLOCK_FIELDS.get(node.kind, ())
                return (replace(node, args=tuple(finalized_block(arg) if i in fields else arg
                                                 for i, arg in enumerate(node.args))),)
            operand, local_types = leaves[node.args[0]]
            return (make(operand, "set", join, "=", checked(operand, expected)),)

        def selection(body):
            if len(body) != 1:
                return None
            stmt, = body
            if stmt.kind == "set" and stmt.args[:2] == (join, "="):
                value = stmt.args[2]
                return value if select_safe(value) else None
            if stmt.kind == "if":
                condition, yes, no = stmt.args
                left, right = selection(yes), selection(no)
                if left is not None and right is not None:
                    return Node("call", ("select", (condition, left, right)), stmt.pos)
            return None

        try:
            result = finalized_block(lowered)
            origins = set()
            for operand, local_types in leaves:
                origins.add(opaque_origin(operand))
        finally:
            local_types = scope
        if any(origins):
            if annotated:
                fail(value, "bind a Rust opaque value without a concrete type annotation")
            if len(origins) != 1 or not fresh and scope.get("@" + target) not in origins:
                fail(value, "Rust opaque branches must produce values from the same defining function")
            scope["@" + target] = next(iter(origins))
        elif "@" + target in scope:
            fail(value, "Rust opaque assignment needs a value from the same defining function")
        if expected in SCALARS | {"usize"} and (chosen := selection(result)) is not None:
            if fresh:
                scope[target] = expected
            return (make(value, "set", target, "=", chosen),)
        if not fresh:
            return result
        scope[target] = expected
        initial = flow_initial(expected, make(value, "num", 0).pos)
        if join != target:
            result = (*result, make(value, "set", target, "=", make(value, "var", join)))
        return (make(value, "set", join, "=", initial), *result)

    def integer_match_type(value, ty=None):
        ty = ty or width(value)
        if ty in NUMERIC:
            return ty
        if ty is None and unwrap(value).type == "integer_literal":
            return "i32"
        return None

    def integer_pattern_value(node, ty):
        negative = node.type == "negative_literal"
        item = items(node)[0] if negative else node
        if item.type == "integer_literal":
            kind, value = literal(item, ty, negative=negative)
            value = -value if negative else value
        elif item.type == "char_literal" and text(item).startswith("b'"):
            kind, value = "u8", constants.expression(item, "u8", current_function)[1]
        elif item.type in {"identifier", "scoped_identifier"} and (resolved := constant(item)) is not None:
            kind, value = resolved
        else:
            fail(node, "expected an integer literal or constant pattern")
        if kind != ty:
            fail(node, f"expected a Rust {ty} pattern")
        return make(node, "num", value & ((1 << WIDTHS.get(ty, 64)) - 1))

    def integer_pattern(node, ty, selector):
        kind = node.type
        bits = WIDTHS.get(ty, 64)
        if kind == "_":
            return make(node, "num", 1), ((0, (1 << bits) - 1),)
        if kind == "or_pattern":
            patterns = [child for child in node.children
                        if child.type == "_" or child.is_named and child.type not in COMMENTS]
            if not patterns:
                fail(node, "expected integer alternatives in an or-pattern")
            condition, coverage = integer_pattern(patterns[0], ty, selector)
            ranges = list(coverage)
            for alternative in patterns[1:]:
                test, coverage = integer_pattern(alternative, ty, selector)
                condition = make(node, "bin", "||", condition, test)
                ranges.extend(coverage)
            return condition, tuple(ranges)
        if kind == "tuple_pattern" and not any(child.type == "," for child in node.children):
            grouped = [child for child in node.children
                       if child.type == "_" or child.is_named and child.type not in COMMENTS]
            if len(grouped) == 1:
                return integer_pattern(grouped[0], ty, selector)
        sign = 1 << (SIGNED[ty] - 1) if ty in SIGNED else 0
        if kind == "range_pattern":
            left, right = field(node, "left"), field(node, "right")
            if left is None and right is None:
                fail(node, "expected an endpoint for the integer range pattern")
            inclusive = any(child.type == "..=" for child in node.children)
            low, high = (integer_pattern_value(endpoint, ty) if endpoint is not None else None
                         for endpoint in (left, right))
            start = (low.args[0] ^ sign) if low is not None else 0
            end = ((high.args[0] ^ sign) - int(not inclusive) if high is not None
                   else (1 << bits) - 1)
            if start > end:
                fail(node, "empty integer range pattern")
            tests = tuple(scalar_binary(node, ty, op, selector, endpoint)
                          for op, endpoint in ((">=", low), ("<=" if inclusive else "<", high)) if endpoint is not None)
            condition = tests[0] if len(tests) == 1 else make(node, "bin", "&&", *tests)
            return condition, ((start, end),)
        value = integer_pattern_value(node, ty)
        key = value.args[0] ^ sign
        return scalar_binary(node, ty, "==", selector, value), ((key, key),)

    def integer_match(node, scope, tail, value, ty):
        nonlocal local_types
        selector = checked(value, ty)
        prefix = ()
        if selector.kind not in {"var", "num"}:
            saved = flow_name(node, "scrutinee")
            prefix = (make(value, "set", saved, "=", selector),)
            selector = make(value, "var", saved)

        arms = items(field(node, "body"))
        branches = []
        coverage = []
        fallback = None
        for index, arm in enumerate(arms):
            local_types = scope
            pattern = field(arm, "pattern")
            guard = field(pattern, "condition")
            candidates = [child for child in pattern.children
                          if child != guard and (child.type == "_" or child.is_named and child.type not in COMMENTS)]
            if len(candidates) != 1:
                fail(pattern, "expected an integer pattern or _")
            item, = candidates
            condition, intervals = (None, ()) if item.type == "_" else integer_pattern(item, ty, selector)
            if guard is not None:
                test = truth(checked(guard, "bool"))
                condition = test if condition is None else make(guard, "bin", "&&", condition, test)
            else:
                coverage.extend(intervals)
            value_node = field(arm, "value")
            result = (body(value_node, scope, tail) if value_node.type == "block"
                      else lower_statement(value_node, scope.copy(), tail))
            if condition is None:
                if index + 1 != len(arms):
                    fail(pattern, "the unguarded _ arm must be last")
                fallback = result
            else:
                branches.append((arm, condition, result))
        local_types = scope
        if fallback is None:
            end = -1
            for start, stop in sorted(coverage):
                if start > end + 1:
                    break
                end = max(end, stop)
            if end != (1 << WIDTHS.get(ty, 64)) - 1:
                fail(node, "integer match requires exhaustive patterns or a final unguarded _ arm")
            # If the preceding patterns all miss, coverage proves the last
            # arm wins. A guarded last arm is unreachable in that situation.
            fallback = branches.pop()[2]

        if tail is True and always_returns(fallback) and all(always_returns(code) for _, _, code in branches):
            keys = [test.args[2].args[0] for _, test, _ in branches
                    if test.kind == "bin" and test.args[:2] == ("==", selector) and test.args[2].kind == "num"]
            if len(keys) == len(branches) and set(keys) == set(range(len(keys))):
                branches = [branch for _, branch in sorted(zip(keys, branches), key=lambda pair: pair[0])]
            return (*prefix, *(make(arm, "if", test, result, ()) for arm, test, result in branches), *fallback)
        if not branches:
            return (*prefix, make(node, "if", make(node, "num", 1), fallback, ()))
        result = fallback
        for arm, test, selected in reversed(branches):
            result = (make(arm, "if", test, selected, result),)
        return (*prefix, *result)

    def stmt(node, scope, tail=False):
        nonlocal local_types
        local_types = scope
        kind = node.type
        if kind == "empty_statement" and not tail:
            return ()
        if kind == "expression_statement":
            if callable(tail) and text(node).rstrip().endswith(";"):
                code = lower_statement(items(node)[0], scope)
                if not always_returns(code):
                    fail(node, "expected a value at the end of the Rust branch")
                return code
            return stmt(items(node)[0], scope, False if text(node).rstrip().endswith(";") else tail)
        if kind == "parenthesized_expression" and tail and unwrap(node).type in VALUE_FLOW:
            return stmt(unwrap(node), scope, tail)
        if callable(tail) and kind not in VALUE_FLOW | {"return_expression", "break_expression", "continue_expression"}:
            return tail(node, scope)
        if kind == "unsafe_block" and not tail:
            target, args = foreign_call(node, discard=True)
            return make(node, "do", make(node, "call", target, tuple(expr(arg) for arg in args)))
        if kind == "try_expression" and not tail:
            return make(node, "_try_discard", expr(node))
        if kind == "block":
            scoped = body(node, scope, tail)
            if tail:
                one = make(node, "num", 1)
                # Keep the lexical scope and give a block in return position
                # a terminating fallback for H0's syntactic return check.
                fallback = (make(node, "while", one, ()),) if tail is True else ()
                return make(node, "if", one, scoped, fallback)
            if len(scoped) == 1 and scoped[0].kind == "split":
                return scoped[0]
            fail(node, "a standalone block must contain a single split_at_mut scope")
        if kind == "let_declaration":
            var = name(field(node, "pattern"), node)
            annotation, value = field(node, "type"), field(node, "value")
            if value is not None:
                value = unwrap(value)
            if value is not None and value.type in VALUE_FLOW:
                if var in scope:
                    fail(node, "let requires a fresh binding")
                declared = type_name(annotation) if annotation is not None else None
                return flow_assignment(value, scope, var, declared, fresh=True)
            attempt = unwrap(items(value)[0]) if value is not None and value.type == "try_expression" else None
            flow_try = attempt is not None and attempt.type in VALUE_FLOW
            flow_type = try_type(attempt) if flow_try else None
            payload_type = OPTION_PAYLOADS.get(flow_type, "u64")
            declared = (type_name(annotation) if annotation is not None else
                        payload_type if flow_try else width(value) if value is not None else None)
            if (var in scope or declared not in SCALARS | {"usize", "Vec<u8>"} | SHARED_SLICES | RUST_SUM_TYPES.keys()
                    or value is None):
                fail(node, "let requires a fresh supported binding with an explicitly typed initializer")
            if attempt is not None:
                if flow_try:
                    if declared != payload_type or current_result not in RUST_SUM_TYPES:
                        fail(value, "? requires a matching Result or Option return")
                    temporary = flow_name(value, "try")
                    prefix = flow_assignment(attempt, scope, temporary, flow_type, fresh=True)
                    del scope[temporary]
                    scope[var] = payload_type
                    return (*prefix, make(node, "trybind", var, make(value, "var", temporary)))
                require(value, declared)
                operand = checked(attempt, try_type(attempt))
                scope[var] = declared
                return make(node, "trybind", var, operand)
            rhs = checked(value, declared)
            origin = opaque_origin(value)
            if origin is not None and annotation is not None:
                fail(value, "bind a Rust opaque value without a concrete type annotation")
            if declared == "Vec<u8>":
                rhs = owned_value(value, rhs)
            result = make(node, "set", var, "=", rhs)
            scope[var] = declared
            if origin is not None:
                scope["@" + var] = origin
            return result
        if kind in {"assignment_expression", "compound_assignment_expr"}:
            left, right = field(node, "left"), field(node, "right")
            if (place := mutable_byte_place(left)) is not None:
                target, index = place
                op = token(node, left, right)
                if op == "=":
                    return make(node, "store", target, index, checked(right, "u8"))
                operator = op[:-1]
                ty = shift_count_type(right, "u8") if operator in SHIFTS else "u8"
                value = checked(right, ty)
                prefix = ()
                if total_index_bound(value) is None:
                    # Rust evaluates the RHS of a primitive compound update first.
                    saved = flow_name(right, "byte_update")
                    prefix = (make(right, "set", saved, "=", value),)
                    value = make(right, "var", saved)
                current = load_byte_place(left, place)
                return (*prefix, make(node, "store", target, index, scalar_binary(node, "u8", operator, current, value)))
            if left.type == "index_expression":
                target, index = items(left)
                var = name(target, left)
                if (ty := scope.get(var)) in TYPED_SLICES:
                    if not ty.startswith("&mut["):
                        fail(left, "slice writes require a mutable slice parameter")
                    return store_slice_element(node, left, right, var, index, VIEW_ELEMENTS[ty])
            if left.type == "index_expression" and kind == "assignment_expression":
                target, index = items(left)
                var = name(target, left)
                if scope.get(var) not in {"Vec<u8>", "&mut[u8]"}:
                    fail(left, "byte writes require a local Vec<u8> or &mut [u8]")
                require(right, "u8")
                source = field(right, "value") if right.type == "type_cast_expression" else right
                return make(node, "store", var, checked(index, "usize"), expr(source, "u8"))
            var = name(left, node)
            if var not in scope:
                fail(node, f"unknown Rust local {var!r}")
            op = token(node, left, right)
            ty = scope[var]
            if op == "=" and unwrap(right).type in VALUE_FLOW:
                return flow_assignment(unwrap(right), scope, var, ty)
            if (origin := opaque_origin(right)) or "@" + var in scope:
                if op != "=" or origin != scope.get("@" + var):
                    fail(right, "Rust opaque assignment needs a value from the same defining function")
            update = op[:-1]
            if op != "=" and ty not in WIDTHS and not (ty == "bool" and update in BITWISE):
                fail(node, "unsupported compound update for this Rust type")
            expected = shift_count_type(right, ty) if update in SHIFTS else ty
            value = checked(right, expected)
            if op != "=" and (ty in NARROW or ty in SIGNED and update in {">>", "/", "%"}):
                if has_deferred(value):
                    # A primitive compound assignment evaluates the RHS
                    # before reading the old value of the destination.
                    saved = flow_name(right, "update")
                    prefix = make(right, "set", saved, "=", value)
                    result = scalar_binary(node, ty, update, make(left, "var", var), make(right, "var", saved))
                    return prefix, make(node, "set", var, "=", result)
                value = scalar_binary(node, ty, update, make(left, "var", var), value)
                op = "="
            return make(node, "set", var, op, value)
        if kind == "return_expression":
            values = items(node)
            if values:
                if unwrap(values[0]).type in VALUE_FLOW:
                    return stmt(unwrap(values[0]), scope, True)
                return return_statements(values[0])
            if current_result == "()":
                return make(node, "ret", make(node, "num", 0))
        if kind in {"break_expression", "continue_expression"}:
            operands = items(node)
            label = text(operands.pop(0)) if operands and operands[0].type == "label" else ""
            if operands:
                fail(node, "break values are outside the H0 subset")
            if not loop_labels:
                fail(node, "loop transfer outside a loop")
            distance = 0
            if label:
                try:
                    distance = list(reversed(loop_labels)).index(label)
                except ValueError:
                    fail(node, "unknown loop label")
            return make(node, kind.removesuffix("_expression"), distance)
        if kind == "call_expression" and not tail:
            callee = field(node, "function")
            if plan := contains_byte(node):
                return make(node, "do", lower_contains(node, plan))
            if plan := iterator_predicate(node):
                return make(node, "do", lower_predicate(node, plan))
            if plan := iterator_sum(node, None):
                return make(node, "do", lower_sum(node, plan))
            if plan := iterator_fold(node, None):
                return make(node, "do", lower_fold(node, plan))
            if trait_call(callee, items(field(node, "arguments"))):
                width(node)
                return make(node, "do", expr(node))
            if callee.type == "field_expression":
                method = text(field(callee, "field"))
                if method in {"fill", "copy_from_slice", "copy_within"}:
                    receiver = field(callee, "value")
                    target = name(receiver, node)
                    if scope.get(target) not in {"Vec<u8>", "&mut[u8]"}:
                        fail(receiver, "bulk operations require a writable byte buffer")
                    args = items(field(node, "arguments"))
                    if method == "fill" and len(args) == 1:
                        value = args[0]
                        require(value, "u8")
                        if value.type == "type_cast_expression":
                            value = field(value, "value")
                        return make(node, "fill", target, expr(value, "u8"))
                    if method == "copy_from_slice" and len(args) == 1:
                        return make(node, "copy", target, checked(args[0], "&[u8]"))
                    if method == "copy_within" and len(args) == 2 and args[0].type == "range_expression":
                        range_node, dest = args
                        limits = items(range_node)
                        if len(limits) == 2 and token(range_node, *limits) == "..":
                            return make(node, "slide", target,
                                        *(checked(value, "usize") for value in (*limits, dest)))
                        if any(child.type == ".." for child in range_node.children):
                            zero = make(range_node, "num", 0)
                            end = make(receiver, "len", expr(receiver))
                            if limits:
                                bound = checked(limits[0], "usize")
                                if range_node.start_byte == limits[0].start_byte:
                                    zero = bound
                                else:
                                    end = bound
                            return make(node, "slide", target, zero, end, checked(dest, "usize"))
                    fail(node, "expected fill(value), copy_from_slice(source) or copy_within(start..end, dest)")
            if (callee.type == "identifier" and variant(callee) is None
                    and width(node) in SCALARS | {"()", "Vec<u8>"} | RUST_SUM_TYPES.keys()):
                return make(node, "do", expr(node))
        if kind == "match_expression":
            value = field(node, "value")
            value_type = width(value)
            if ty := integer_match_type(value, value_type):
                return integer_match(node, scope, tail, value, ty)
            family = sum_family(value_type)
            if not family:
                fail(node, "expected a supported Result or Option match")
            rhs = checked(value, value_type)
            payload_type = OPTION_PAYLOADS.get(value_type, "u64")
            arms = {}
            for arm in items(field(node, "body")):
                pattern = field(arm, "pattern")
                nodes = items(pattern)
                if len(nodes) != 1 or field(pattern, "condition"):
                    fail(arm, "expected an unguarded tagged variant")
                item = nodes[0]
                if item.type == "tuple_struct_pattern":
                    constructor = variant(field(item, "type"))
                    binders = [x for x in item.children if (x.is_named and x.type not in COMMENTS) or x.type == "_"][1:]
                    if len(binders) != 1:
                        fail(item, "expected one payload binding")
                    binder = binders[0]
                    if binder.type == "mut_pattern":
                        binder = items(binder)[-1]
                    payload = f"_match{binder.start_byte}" if text(binder) == "_" else name(binder, item)
                else:
                    constructor = variant(item)
                    payload = ""
                if constructor in arms or constructor not in ({"I", "F"} if family == "result" else {"H", "J"}):
                    fail(arm, "wrong or duplicate match variant")
                if bool(payload) != (constructor != "J"):
                    fail(arm, "wrong kind of payload binding")
                if payload in scope:
                    fail(arm, "match payload binding must be fresh")
                local = scope | ({payload: payload_type} if payload else {})
                code = field(arm, "value")
                lowered = body(code, local, tail) if code.type == "block" else lower_statement(code, local, tail)
                arms[constructor] = payload, lowered
                local_types = scope
            good, bad = ("I", "F") if family == "result" else ("H", "J")
            if good not in arms or bad not in arms:
                fail(node, "both tagged variants must be matched")
            return make(node, "match", family, rhs, *arms[good], *arms[bad])
        if kind == "if_expression":
            alt = field(node, "alternative")
            no = ()
            if alt is None and callable(tail):
                fail(node, "an if used as a value needs an else branch")
            if alt is not None:
                clause = items(alt)[0]
                no = body(clause, scope, tail) if clause.type == "block" else lower_statement(clause, scope.copy(), tail)
                local_types = scope
            condition = truth(checked(field(node, "condition"), "bool"))
            yes = body(field(node, "consequence"), scope, tail)
            if (tail is True and current_result in SCALARS and len(yes) == len(no) == 1
                    and all(branch[0].kind == "ret" and select_safe(branch[0].args[0]) for branch in (yes, no))):
                return make(node, "ret", make(node, "call", "select", (condition, yes[0].args[0], no[0].args[0])))
            return make(node, "if", condition, yes, no)
        if kind in {"while_expression", "loop_expression"}:
            test = truth(checked(field(node, "condition"), "bool")) if kind == "while_expression" else make(node, "num", 1)
            return make(node, "while", test, loop_body(node, scope))
        if kind == "for_expression":
            seq = unwrap(field(node, "value"))
            enumerated = method_receiver(seq, "enumerate")
            iterator = enumerated if enumerated is not None else seq
            if pair := slice_zip(iterator):
                return slice_for(node, scope, pair, enumerated=enumerated is not None)
            if stream := for_slice_iterator(iterator, direct=enumerated is None):
                return slice_for(node, scope, (stream,), enumerated=enumerated is not None)
            return range_loop(node, scope)
        if tail:
            return return_statements(node)
        fail(node, f"unsupported Rust statement {kind}")

    def for_slice_iterator(seq, *, direct=False):
        seq = unwrap(seq)
        if (mutable := method_receiver(seq, "iter_mut")) is not None:
            if mutable.type != "identifier" or width(mutable) not in {"&mut[u8]", "Vec<u8>"} or opaque_origin(mutable):
                fail(mutable, "Rust iter_mut needs a named mutable byte slice or vector")
            return mutable, "&mut u8"
        stream = slice_iterator(seq)
        if stream is None and direct and seq.type != "range_expression" and method_receiver(seq, "rev") is None:
            source_type = width(seq)
            if source_type in SHARED_SLICES | {BYTE_ARRAY} and not opaque_origin(seq):
                return seq, "u8" if source_type == BYTE_ARRAY else "&" + VIEW_ELEMENTS[source_type]
        return stream

    def slice_zip(node):
        if node.type != "call_expression":
            return None
        callee = field(node, "function")
        if callee.type != "field_expression" or text(field(callee, "field")) != "zip":
            return None
        arguments = items(field(node, "arguments"))
        left = for_slice_iterator(field(callee, "value"))
        right = for_slice_iterator(arguments[0], direct=True) if len(arguments) == 1 else None
        if left is None or right is None:
            fail(node, "Rust slice zip needs two supported iterables")
        return left, right

    def iterator_pair_pattern(pattern, construct):
        parts = [child for child in pattern.children
                 if (child.is_named and child.type not in COMMENTS) or child.type == "_"]
        if pattern.type != "tuple_pattern" or len(parts) != 2:
            fail(pattern, f"Rust {construct} needs a two-element tuple pattern")
        return parts

    def slice_for(node, scope, streams, *, enumerated):
        pattern = field(node, "pattern")
        index = flow_name(node, "byte_index")
        locals_ = {}
        if enumerated and pattern.type != "_":
            counter, pattern = iterator_pair_pattern(pattern, "enumeration")
            if counter.type != "_":
                index = name(counter, node)
                locals_[index] = "usize"
        parts = (iterator_pair_pattern(pattern, "zip") if len(streams) == 2 and pattern.type != "_"
                 else (pattern,) * len(streams))
        if index in scope:
            fail(pattern, "Rust slice iteration needs fresh bindings")
        position = make(node, "var", index)
        bindings = []
        mut_views = set()
        roots = set()
        for part, (view, item_type) in zip(parts, streams):
            if part.type == "mut_pattern":
                part = items(part)[-1]
            argument = view_expr(view)
            mutable = item_type == "&mut u8"
            root_view = argument
            while root_view.kind in {"slice", "tail"}:
                root_view = root_view.args[0]
            if root_view.kind == "var":
                root, = root_view.args
                if root in mut_views or mutable and root in roots:
                    fail(view, "Rust slice zip needs disjoint mutable views")
                roots.add(root)
                if mutable:
                    mut_views.add(root)
                    if root in identifiers(field(node, "body"), include_scoped=False):
                        fail(view, "the mutable byte iterator already borrows this view")
            byte = None
            if part.type != "_":
                byte, item_type = iterator_parameter(part, item_type)
                if byte in locals_ or byte in scope:
                    fail(part, "Rust slice iteration needs fresh, distinct bindings")
                locals_[byte] = item_type
                if mutable:
                    locals_["*" + byte] = (argument.args[0], position)
            bindings.append((argument, byte, mutable, ITEM_REFS.get(item_type, item_type)))
        steps = loop_body(node, scope | locals_)
        reassigned = {part.args[0] for part in nodes(steps) if part.kind == "set"}
        prefix, loads, lengths = [], [], []
        for i, (argument, byte, mutable, element_type) in enumerate(bindings):
            if mutable and byte in reassigned:
                fail(node, "a mutable byte iterator cannot rebind its item")
            if argument.kind != "var" or argument.args[0] in reassigned:
                data = flow_name(node, f"byte_view_{i}")
                prefix.append(make(node, "set", data, "=", argument))
                argument = make(node, "var", data)
            lengths.append(make(node, "len", argument))
            if not mutable and byte is not None:
                value = slice_element(node, argument, position, element_type)
                acc = range_index_accumulator(steps[0], byte) if len(bindings) == len(steps) == 1 else None
                if acc is not None:
                    steps = (make(node, "set", acc, "+=", value),)
                else:
                    loads.append(make(node, "set", byte, "=", value))
        limit = lengths[0]
        if len(lengths) == 2:
            left, right = lengths
            limit = make(node, "call", "select", (make(node, "bin", "<", left, right), left, right))
            if len(loads) == len(steps) == 1 and steps[0].kind == "store":
                target, offset, value = steps[0].args
                picked, _, incoming = loads[0].args
                if target in mut_views and offset == position and value.kind == "var" and value.args == (picked,):
                    head, tail = (flow_name(node, label) for label in ("copy_prefix", "copy_rest"))
                    size = make(node, "len", make(node, "var", head))
                    source = make(node, "slice", incoming.args[0], make(node, "num", 0), size)
                    copy = make(node, "copy", head, source)
                    return (*prefix, make(node, "split", target, limit, head, tail, (copy,)))
            if len(loads) == 2 and len(steps) == 1 and steps[0].kind == "set":
                target, op, value = steps[0].args
                pieces = tuple(nodes(value))
                if all(part.kind in {"var", "num", "bin", "un", "load", "len"} for part in pieces):
                    names = {part.args[0]: part for part in pieces if part.kind == "var"}
                    retained = []
                    for binding in loads:
                        label, _, incoming = binding.args
                        uses = sum(part.kind == "var" and part.args == (label,) for part in pieces)
                        if label == target or uses > 1:
                            retained.append(binding)
                        elif uses == 1:
                            names[label] = incoming
                    loads = retained
                    steps = (make(node, "set", target, op, substitute_scalar(value, names)),)
        loop = make(node, "for", index, limit, (*loads, *steps))
        return (*prefix, range_byte_fill(loop) or loop)

    def range_loop(node, scope):
        pattern, seq = field(node, "pattern"), unwrap(field(node, "value"))
        receiver = method_receiver(seq, "rev")
        reverse = receiver is not None
        if reverse:
            seq = receiver
        limits = items(seq)
        operation = token(seq, *limits) if seq.type == "range_expression" and len(limits) == 2 else None
        if operation not in {"..", "..="}:
            fail(node, "expected a range with two endpoints")
        bound_type = width(limits[0]) or width(limits[1])
        if bound_type not in NUMERIC:
            fail(node, "range needs a typed integer endpoint")
        start, end = (checked(limit, bound_type) for limit in limits)
        mutable = pattern is not None and pattern.type == "mut_pattern"
        if mutable:
            pattern = items(pattern)[-1]
        discard = text(pattern) in {"", "_"}
        var = flow_name(node, "range_value") if discard else name(pattern, node)
        if var in scope:
            fail(node, "range index must be a fresh binding")
        statements = loop_body(node, scope | {var: bound_type})
        inclusive = operation == "..="
        one = make(node, "num", 1)
        cursor = flow_name(node, "range_cursor")
        sign_bit = 1 << (SIGNED[bound_type] - 1) if bound_type in SIGNED else 0
        mask = (1 << WIDTHS.get(bound_type, 64)) - 1
        if reverse and not discard and start.kind == "num" and start.args == (0,) and len(statements) == 1:
            # A wrapping addition of only the index is independent of iteration order.
            if range_index_accumulator(statements[0], var) is not None:
                reverse = False
        count_limit = sign_bit or (MAX if inclusive else MAX + 1)
        count = None
        origin = start
        if start.kind == end.kind == "num":
            length = max(0, (end.args[0] ^ sign_bit) - (start.args[0] ^ sign_bit) + inclusive)
            if length <= MAX:
                count = make(node, "num", length)
                if reverse:
                    origin = make(node, "num", (end.args[0] - (not inclusive)) & mask)
        elif not reverse and start.kind == "num" and start.args == (0,) and min(scalar_upper_bound(end), mask) < count_limit:
            count = make(node, "bin", "+", one, end) if inclusive else end
        if count is not None:
            rebound = mutable and any(part.kind == "set" and part.args[0] == var for part in nodes(statements))
            if not discard and (rebound or origin.args != (0,) or reverse):
                index = make(node, "var", cursor)
                op = "-" if reverse else "+"
                value = make(node, "bin", op, origin, index) if reverse or origin.args != (0,) else index
                value = truncate(node, value, bound_type)
                bind = make(node, "set", var, "=", value)
                return make(node, "for", cursor, count, (bind, *statements))
            return make(node, "for", var, count, statements)

        stop = flow_name(node, "range_end")
        current, last = (make(node, "var", name) for name in (cursor, stop))
        descending = reverse and (not inclusive or mask < MAX)
        order_mask = mask ^ sign_bit if reverse and not descending else sign_bit

        def ordered(value):
            if value.kind == "num":
                return make(node, "num", value.args[0] ^ order_mask)
            if order_mask == MAX:
                return make(node, "un", "~", value)
            return make(node, "bin", "^", value, make(node, "num", order_mask)) if order_mask else value

        # In reverse the right boundary is the cursor, but the left expression still runs first.
        begin, limit = (end, start) if reverse else (start, end)
        limit_bound = min(scalar_upper_bound(limit), mask)
        if order_mask:
            limit_bound = (1 << (limit_bound | order_mask).bit_length()) - 1
        begin, limit = ordered(begin), ordered(limit)
        if descending and inclusive:
            # A narrow upper bound fits in the widened cursor even after adding one.
            begin = make(node, "bin", "+", one, begin)
            inclusive = False
        elif inclusive and limit_bound < MAX:
            limit = (make(node, "num", limit.args[0] + 1) if limit.kind == "num"
                     else make(node, "bin", "+", one, limit))
            inclusive = False
        init_cursor, init_stop = make(node, "set", cursor, "=", begin), make(node, "set", stop, "=", limit)
        prefix = [init_stop, init_cursor] if reverse else [init_cursor, init_stop]
        if limit.kind == "num":
            prefix, last = [init_cursor], limit
        comparison = ">" if descending else "<=" if inclusive else "<"
        enter = current if descending and last.args == (0,) else make(node, "bin", comparison, current, last)
        advance = [] if discard else [make(node, "set", var, "=", ordered(current))]
        if inclusive:
            live = flow_name(node, "range_active")
            prefix.append(make(node, "set", live, "=", enter))
            enter = make(node, "var", live)
            advance.append(make(node, "set", live, "=", make(node, "bin", "!=", current, last)))
        # Advance the hidden iterator before the body so continue can jump normally.
        advance.insert(0 if descending else len(advance), make(node, "set", cursor, "-=" if descending else "+=", one))
        return (*prefix, make(node, "while", enter, (*advance, *statements)))

    def loop_body(node, scope):
        label = next((text(child) for child in items(node) if child.type == "label"), "")
        loop_labels.append(label)
        try:
            return body(field(node, "body"), scope)
        finally:
            loop_labels.pop()

    root = tree.root_node
    if root.has_error:
        def erroneous(node):
            if node.is_error or node.is_missing:
                return node
            return next((erroneous(child) for child in node.children if child.has_error or child.is_missing), node)
        fail(erroneous(root), "invalid Rust syntax")

    functions = []
    for node in items(root):
        if node.type != "trait_item":
            continue
        label = text(field(node, "name"))
        if (not NAME.fullmatch(label) or label in traits or any(
                child.type not in {"visibility_modifier", "type_identifier", "declaration_list"} for child in items(node))
                or any(child.type == "unsafe" for child in node.children)):
            fail(node, "expected a non-generic local Rust trait without supertraits")
        methods, values, types = {}, {}, set()
        for method in items(field(node, "body")):
            if method.type == "associated_type":
                item = field(method, "name")
                item_name = text(item)
                if not NAME.fullmatch(item_name) or items(method) != [item] or item_name in types:
                    fail(method, "expected a unique Rust associated type without parameters or bounds")
                types.add(item_name)
                continue
            label_method = name(field(method, "name"), method)
            if label_method in methods or label_method in values:
                fail(method, "duplicate Rust trait item")
            if method.type == "const_item":
                if type_name(field(method, "type")) not in {*UNSIGNED, "bool"}:
                    fail(method, "Rust associated const needs a fixed-width unsigned integer or bool")
                values[label_method] = method
                continue
            if (method.type not in {"function_signature_item", "function_item"} or any(child.type in {
                    "type_parameters", "where_clause", "function_modifiers"} for child in items(method))):
                fail(method, "Rust trait requires a method without generic parameters")
            methods[label_method] = method
        traits[label] = methods
        trait_constants[label] = values
        trait_types[label] = types
        trait_declarations[label] = node

    impl_headers = {}
    impl_keys = set()
    for node in items(root):
        if node.type != "impl_item":
            continue
        label = text(field(node, "trait"))
        receiver = type_name(field(node, "type"), {})
        if (label not in traits or receiver not in READ_VIEWS | SCALARS | {"[u8]", *RUST_SUM_TYPES}
                or any(child.type in {"type_parameters", "where_clause"} for child in items(node))
                or any(child.type in {"unsafe", "!"} for child in node.children)):
            fail(node, "expected a concrete implementation of a local Rust trait")
        if (label, receiver) in impl_keys:
            fail(node, f"duplicate Rust implementation of {label} for {receiver}")
        impl_keys.add((label, receiver))
        impl_headers[node] = label, receiver
        defined = set()
        for child in items(field(node, "body")):
            if child.type != "type_item":
                continue
            item, target = field(child, "name"), field(child, "type")
            item_name = text(item)
            if (item_name not in trait_types[label] or item_name in defined or target is None
                    or items(child) != [item, target]):
                fail(child, f"unsupported or duplicate Rust associated type {item_name!r}")
            defined.add(item_name)
            associated_types[label, receiver, item_name] = target
        if missing := trait_types[label] - defined:
            fail(node, f"missing Rust associated type {min(missing)!r}")
    for key, target in associated_types.items():
        resolve_associated_type(key, target)

    occupied = {text(field(node, "name")) for node in items(root)}
    occupied.update(text(field(declaration, "name")).removeprefix("h0_")
                    for block in items(root) if block.type == "foreign_mod_item"
                    for declaration in items(field(block, "body")))

    def bound_names(bounds, parameter, equalities):
        labels = []
        for bound in bounds:
            generic = bound.type == "generic_type"
            label = text(field(bound, "type") if generic else bound)
            if label not in traits:
                fail(bound, "expected an unbounded Rust type parameter or bounds on local traits")
            labels.append(label)
            if generic:
                used = set()
                for binding in items(field(bound, "type_arguments")):
                    item, target = text(field(binding, "name")), field(binding, "type")
                    if binding.type != "type_binding" or item not in trait_types[label] or target is None or item in used:
                        fail(binding, "expected a unique Rust associated type equality")
                    used.add(item)
                    equalities.append((parameter, label, item, target))
        return tuple(labels)

    def parameter_impl_traits(declaration):
        pending = [field(param, "type") for param in reversed(items(field(declaration, "parameters")))]
        while pending:
            node = pending.pop()
            if node is None:
                continue
            if (bounds := abstract_bounds(node)) is not None:
                yield node, bounds
            else:
                pending.extend(reversed(items(node)))

    def set_trait_context(symbol, label, receiver, origin):
        associated_contexts[symbol] = label, receiver
        if trait_body_aliases is not None:
            constants.aliases[symbol] = trait_body_aliases.get(origin.start_point.row + 1, {})

    def opaque_annotation(node):
        annotation = field(node, "return_type")
        return abstract_bounds(annotation) if annotation is not None else None

    def register_function(node, symbol, internal, origin, consts, bindings):
        abstract = opaque_annotation(node)
        params, types, result = signature(node, bindings, bounds=trait_bounds.get(origin, {}),
                                          opaque=abstract is not None)
        entry = node, symbol, params, types, internal, origin, consts, bindings
        signatures[symbol], results[symbol] = types, result
        declarations.append(entry)
        if abstract is not None:
            annotation = field(node, "return_type")
            if any(bound is None for bound in abstract):
                fail(annotation, "Rust impl Trait needs at least one bound")
            equalities = []
            bounds = bound_names(abstract, "", equalities)
            opaque_returns[symbol] = entry, tuple(dict.fromkeys(bounds)), equalities
        return params, types, result

    def parameter_bounds(node, params, origin):
        bounds = trait_bounds.get(origin, {})
        receivers = {param: bounds.get(type_name(field(decl, "type"), {}), ())
                     for param, decl in zip(params, items(field(node, "parameters"))) if bounds}
        if "Self" in bounds:
            receivers["self"] = bounds["Self"]
        return receivers

    def resolve_return(symbol, at):
        nonlocal current_function, current_result, const_scope, type_scope, local_types
        nonlocal receiver_bounds, loop_labels, resolved_calls, return_witness
        result = results.get(symbol, "u64")
        if result is not None:
            return result
        if symbol in resolving_returns:
            fail(at, "cannot infer a recursive Rust impl Trait return")
        entry, bounds, equalities = opaque_returns[symbol]
        node, _, params, types, _, origin, consts, bindings = entry
        saved = (current_function, current_result, const_scope, type_scope, local_types,
                 receiver_bounds, loop_labels, resolved_calls, return_witness)
        resolving_returns.add(symbol)
        try:
            width.cache_clear()
            current_function, current_result, const_scope, type_scope = origin, None, consts, bindings
            local_types, loop_labels, resolved_calls, return_witness = {}, [], {}, []
            receiver_bounds = parameter_bounds(node, params, origin)
            statements = body(field(node, "body"), dict(zip(params, types)), tail=True)
            result = current_result
            annotation = field(node, "return_type")
            if result is None:
                fail(annotation, "cannot find a concrete Rust impl Trait return")
            for trait in bounds:
                if (trait, result) not in implementations:
                    fail(annotation, f"Rust return type {result!r} does not implement {trait}")
            for _, trait, item, target in equalities:
                actual = resolve_associated_type((trait, result, item), annotation)
                expected = type_name(target)
                if actual != expected:
                    fail(annotation, f"Rust associated type {trait}::{item} is {actual}; expected {expected}")
            results[symbol], opaque_bodies[symbol] = result, statements
        finally:
            (current_function, current_result, const_scope, type_scope, local_types,
             receiver_bounds, loop_labels, resolved_calls, return_witness) = saved
            resolving_returns.remove(symbol)
            width.cache_clear()
        return result

    unmangled = False
    for node in items(root):
        if node.type in {"attribute_item", "inner_attribute_item"} and re.sub(r"\s+", "", text(node)) in {
                "#[no_mangle]", "#[unsafe(no_mangle)]", "#![no_std]", "#![allow(unused_mut,unused_parens)]"}:
            unmangled |= type_name(node) in {"#[no_mangle]", "#[unsafe(no_mangle)]"}
            continue
        exported, unmangled = unmangled, False
        if node.type == "trait_item":
            continue
        if node.type == "impl_item":
            label, receiver = impl_headers[node]
            overrides = {}
            values = {}
            methods = {}
            substitutions = {"Self": receiver}
            for method in items(field(node, "body")):
                if method.type == "type_item":
                    continue
                method_name = name(field(method, "name"), method)
                if method.type == "const_item":
                    if method_name not in trait_constants[label] or method_name in values:
                        fail(method, f"unknown or duplicate Rust associated constant {method_name!r}")
                    values[method_name] = method
                    continue
                if (method.type != "function_item" or any(child.type in {
                        "type_parameters", "where_clause", "function_modifiers"} for child in items(method))):
                    fail(method, "Rust trait implementation requires a concrete method body")
                if method_name not in traits[label] or method_name in overrides:
                    fail(method, f"unknown or duplicate Rust trait method {method_name!r}")
                overrides[method_name] = method
            for method_name, declared in traits[label].items():
                method = overrides.get(method_name, declared)
                inherited = method == declared
                if inherited and method.type != "function_item":
                    fail(node, f"missing Rust trait method {method_name!r}")
                bounds = {"Self": (label,)}
                params, types, result = signature(method, substitutions, receiver=receiver, bounds=bounds)
                declared_params, declared_types, declared_result = signature(
                    declared, substitutions, receiver=receiver, bounds=bounds)
                if (not params or params[0] != "self" or not declared_params or declared_params[0] != "self"
                        or receiver_mode(method) != receiver_mode(declared)
                        or (types, result) != (declared_types, declared_result)):
                    fail(method, "Rust trait method needs a receiver and the declared signature")
                index = len(signatures)
                symbol = f"_h0t{index}"
                while symbol in occupied or symbol in signatures or symbol in external:
                    index += 1
                    symbol = f"_h0t{index}"
                methods[method_name] = symbol
                signatures[symbol], results[symbol] = types, result
                if inherited:
                    trait_bounds[symbol] = {"Self": (label,)}
                set_trait_context(symbol, label, receiver, trait_declarations[label] if inherited else node)
                declarations.append((method, symbol, params, types, True, symbol, {}, substitutions))
            for item, declared in trait_constants[label].items():
                definition = values.get(item, declared)
                ty = type_name(field(declared, "type"), substitutions)
                if type_name(field(definition, "type"), substitutions) != ty:
                    fail(definition, f"Rust associated constant {item!r} must have type {ty}")
                initializer = field(definition, "value")
                if initializer is None:
                    fail(node, f"missing Rust associated constant {item!r}")
                index = len(associated_constants)
                symbol = f"_h0c{index}"
                while symbol in occupied or symbol in constants.declarations:
                    index += 1
                    symbol = f"_h0c{index}"
                constants.declare(symbol, ty, initializer)
                associated_constants[label, receiver, item] = symbol
                set_trait_context(symbol, label, receiver, trait_declarations[label] if definition == declared else node)
            implementations[label, receiver] = methods
            continue
        if node.type in {"const_item", "static_item"}:
            symbol = name(field(node, "name"), node)
            if (symbol in signatures or symbol in templates or symbol in external
                    or symbol in constants.declarations or symbol in byte_items):
                fail(node, "duplicate or conflicting Rust value declaration")
            annotation, initializer = field(node, "type"), field(node, "value")
            is_ref = annotation.type == "reference_type"
            array = field(annotation, "type") if is_ref else annotation
            if (array is not None and array.type == "array_type"
                    and type_name(field(array, "element")) == "u8"
                    and (is_ref or field(array, "length") is not None)
                    and not any(item.type == "mutable_specifier" for item in items(annotation))):
                if initializer is None or any(item.type == "mutable_specifier" for item in items(node)):
                    fail(node, "Rust byte item requires an immutable definition")
                if exported:
                    fail(node, "Rust byte items cannot export a storage symbol")
                byte_items[symbol] = "&[u8]" if is_ref else BYTE_ARRAY, field(array, "length"), initializer
                if node.type == "static_item":
                    static_byte_items.append(node)
            elif node.type == "const_item":
                constants.declare(symbol, type_name(annotation), initializer)
            else:
                fail(node, "Rust static requires an immutable byte array or byte slice")
            continue
        if node.type == "foreign_mod_item":
            for fn, symbol, params, types in foreign_declarations(node, fail):
                if (symbol in external or symbol in signatures or symbol in templates
                        or symbol in constants.declarations or symbol in byte_items):
                    fail(fn, "duplicate Rust foreign declaration")
                external[symbol] = params, types
                spans = tuple(i for i, ty in enumerate(types) if ty != "u64")
                mutable = tuple(i for i, ty in enumerate(types) if ty == "&mut[u8]")
                functions.append(Node("extern", (symbol[3:], params, ()), make(fn, "extern").pos, spans, mutable))
            continue
        if node.type != "function_item":
            fail(node, "expected a Rust function with a supported return")
        modifiers = next((type_name(child) for child in items(node) if child.type == "function_modifiers"), "")
        if modifiers not in {"", 'extern"C"', "const"}:
            fail(node, "unsupported Rust function signature")
        where = next((child for child in items(node) if child.type == "where_clause"), None)
        fn_name = name(field(node, "name"), node)
        if (fn_name in signatures or fn_name in templates or fn_name in external
                or fn_name in constants.declarations or fn_name in byte_items):
            fail(node, "duplicate or conflicting Rust value declaration")
        internal = (fn_name in private_functions or
                    (modifiers == "const" and fn_name != "main" and not exported
                     and not any(child.type == "visibility_modifier" and type_name(child) == "pub"
                                 for child in items(node))))
        generic = field(node, "type_parameters")
        parameters = []
        for parameter in items(generic) if generic is not None else ():
            lifetime = field(parameter, "name")
            if parameter.type == "lifetime_parameter" and items(parameter) == [lifetime]:
                continue
            parameters.append(parameter)
        anonymous = tuple(parameter_impl_traits(node))
        if opaque_annotation(node) is not None and (modifiers or exported or fn_name == "main"):
            fail(node, "Rust impl Trait returns require an ordinary Rust function")
        if parameters or anonymous:
            if modifiers or exported or fn_name == "main":
                fail(node, "Rust generic templates cannot be const fn or fixed ABI entries")
            generics = []
            bounds_by_type = {}
            equalities = []
            bindings = {text(field(param, "pattern")) for param in items(field(node, "parameters"))}
            for param in parameters:
                parameter, annotation = field(param, "name"), field(param, "type")
                bounds = field(param, "bounds")
                if param.type == "type_parameter" and items(param) == ([parameter, bounds] if bounds else [parameter]):
                    binding, ty = text(parameter), None
                    if bounds:
                        bounds_by_type[binding] = bound_names(items(bounds), binding, equalities)
                elif (param.type == "const_parameter" and items(param) == [parameter, annotation]
                      and type_name(annotation) in {*UNSIGNED, "bool", "usize"}):
                    binding, ty = name(parameter, param), type_name(annotation)
                else:
                    fail(param, "expected an unbounded Rust type parameter or a supported const generic parameter")
                if not NAME.fullmatch(binding):
                    fail(param, "expected an ASCII identifier")
                if (ty is not None and binding in bindings) or any(existing == binding for existing, _ in generics):
                    fail(param, f"duplicate Rust parameter {binding!r}")
                generics.append((binding, ty))
            type_parameters = {binding for binding, ty in generics if ty is None}
            if anonymous:
                anonymous_templates.add(fn_name)
                used = {binding for binding, _ in generics}
                for index, (annotation, bounds) in enumerate(anonymous):
                    label = f"_h0a{index}"
                    while label in used:
                        label += "_"
                    used.add(label)
                    if not bounds or any(bound is None for bound in bounds):
                        fail(annotation, "Rust impl Trait needs at least one bound")
                    anonymous_types[annotation] = label
                    bounds_by_type[label] = bound_names(bounds, label, equalities)
                    generics.append((label, None))
            if where is not None:
                for predicate in items(where):
                    target, bounds = field(predicate, "left"), field(predicate, "bounds")
                    label = text(target)
                    if predicate.type != "where_predicate" or label not in type_parameters or bounds is None:
                        fail(predicate, "Rust where predicates must constrain a type parameter to local traits")
                    bounds_by_type[label] = (*bounds_by_type.get(label, ()), *bound_names(items(bounds), label, equalities))
            templates[fn_name] = node, tuple(generics)
            trait_bounds[fn_name] = {label: tuple(dict.fromkeys(bounds)) for label, bounds in bounds_by_type.items()}
            trait_equalities[fn_name] = tuple(equalities)
            continue
        if where is not None:
            fail(where, "unsupported Rust function signature")
        params, types, result = register_function(node, fn_name, internal, fn_name, {}, {})
        if modifiers == 'extern"C"' and any(ty in NARROW or ty == "bool" for ty in (*types, result)):
            fail(node, "the H0 C ABI needs 64-bit parameters and return for fixed-width scalars")
        if modifiers == 'extern"C"' and SLICE_OPTIONS.keys() & {*types, result}:
            fail(node, "a Rust optional slice requires a Rust ABI function")
        if modifiers == 'extern"C"' and any(ty in TYPED_SLICES for ty in (*types, result)):
            fail(node, "typed Rust slices require a Rust ABI function")
        if modifiers == "const":
            if result != "u64" or any(ty != "u64" for ty in types):
                fail(node, "Rust const fn needs u64 parameters and result")
            constants.define_function(fn_name, params, field(node, "body"))

    if static_byte_items and any("&[u8]" in types for _, types in external.values()):
        fail(static_byte_items[0], "Rust static byte addresses may be observed through a foreign byte slice")
    for symbol in byte_items:
        evaluate_byte_item(symbol)
    constants.validate_functions()
    for const_name, (_, initializer) in constants.declarations.items():
        if const_name not in associated_contexts:
            portable_constant(const_name, initializer)

    for node, fn_name, params, types, internal, current_function, const_scope, type_scope in declarations:
        resolved_calls.clear()
        width.cache_clear()
        receiver_bounds = parameter_bounds(node, params, current_function)
        current_result = resolve_return(fn_name, node)
        returns_unit = current_result == "()"
        statements = opaque_bodies.get(fn_name)
        if statements is None:
            statements = body(field(node, "body"), dict(zip(params, types)), tail=not returns_unit)
        if not internal:
            boundary = []
            for param, ty in zip(params, types):
                arg = make(node, "var", param)
                normalized = (make(node, "bin", "!=", arg, make(node, "num", 0)) if ty == "bool"
                              else truncate(node, arg, ty))
                if normalized is not arg:
                    boundary.append(make(node, "set", param, "=", normalized))
            statements = (*boundary, *statements)
        if returns_unit and not always_returns(statements):
            statements += (make(node, "ret", make(node, "num", 0)),)
        fn = make(node, "fn", fn_name, params, statements)
        spans = tuple(i for i, t in enumerate(types) if t in {"&[u8]", "&mut[u8]"})
        mutable = tuple(i for i, t in enumerate(types) if t == "&mut[u8]")
        owners = tuple(i for i, t in enumerate(types) if t == "Vec<u8>")
        tags = tuple((i, RUST_SUM_TYPES.get(t) or TYPED_SLICES[t])
                     for i, t in enumerate(types) if t in RUST_SUM_TYPES or t in TYPED_SLICES)
        result_tag = RUST_SUM_TYPES.get(current_result) or TYPED_SLICE_RESULTS.get(current_result, "")
        functions.append(Node(fn.kind, fn.args, fn.pos, spans, mutable, owners, current_result == "Vec<u8>", internal,
                              tag_result=result_tag, tag_params=tags))
    functions.extend(division_helpers.values())
    functions.extend(extrema_helpers.values())
    functions.extend(fold_helpers.values())
    if inclusive_helper is not None:
        functions.append(inclusive_helper)
    if not functions:
        fail(root, "expected a Rust function")
    functions = [replace(fn, args=(*fn.args[:2], tuple(propagation_block(fn.args[2]))))
                 if fn.kind == "fn" else fn for fn in functions]
    validate(functions, error_at_offset)
    lowered = elide_rust_buffer_allocations(functions)
    if lowered != tuple(functions):
        validate(lowered, error_at_offset)
    return pack(lowered)
