"""Flatten supported Rust modules and local Cargo packages before H0 lowering."""
from bisect import bisect_right
from dataclasses import dataclass, replace
from pathlib import Path
import re

from h0_cargo import resolve as resolve_cargo
from h0_export import emit as export
from h0_host import OPTIONAL_HOST_OPERATIONS, operation_name
from h0_link import STANDARD, STANDARD_MODULES, internal_symbol, load as load_tape
from h0_opt import nodes
from h0_rust import (COMMENTS, EXTREMA_FUNCTIONS, INTEGER_FROM, RUNTIME_LIMITS, RUST_VARIANTS, USIZE_LIMITS,
                     convert, foreign_declarations, parse_rust, rust_parser)
from h0_rust_runtime import recover_bindings
from h0_rust_types import AliasExpansion, abstract_bounds, alias_definition, alias_text, edit_bytes, type_edits
from h0_syntax import H0Error, INTRINSICS, NAME, Parser, to_ir

CONSTANT_ITEMS = {"const_item", "static_item"}

PATH = re.compile(r"(?:::)?[A-Za-z_][A-Za-z_0-9]*(?:::[A-Za-z_][A-Za-z_0-9]*)*\Z")
BUILTINS = {*INTEGER_FROM, "usize::try_from"}
UNMANGLED = {"#[no_mangle]", "#[unsafe(no_mangle)]"}


def relink_standard(functions, *, ordinals=False):
    """Recover imports for private functions whose bundled bodies and callees match."""
    private = {fn.args[0] for fn in functions if fn.internal}
    direct = any(name.startswith("_h0m_3std_") for name in private)
    translated = any(name.startswith("h0__h0m_3std_") for name in private)
    if not (direct or translated):
        return functions, {}
    path = STANDARD.parent / "__h0_bundled__.h0"
    exports = {}
    unit = load_tape(path, "\n".join(">" + mod for mod in sorted(STANDARD_MODULES)), exports=exports,
                     export_ordinals=ordinals)
    unit = tuple(replace(fn, internal=False) for fn in unit)
    references = [{fn.args[0]: to_ir(fn) for fn in unit}] if direct else []
    if translated:
        # Compare both sides after the same Rust lowering. Only include bodies
        # that the importer can read back into H0.
        rust_unit = load_tape(path, "\n".join(">" + mod for mod in sorted(STANDARD_MODULES - {"std/net"})))
        # Public str parameters insert a validator with a borrowed return,
        # which the Rust importer cannot lower yet.
        unavailable = {fn.args[0] for fn in rust_unit
                       if operation_name(fn) in OPTIONAL_HOST_OPERATIONS or fn.tag_result == "qW"
                       or any(ty in {"qW", "str"} for _, ty in fn.tag_params)}
        calls = {fn.args[0]: {node.args[0] for node in nodes(fn.args[2]) if node.kind == "call"}
                 for fn in rust_unit}
        # A wrapper can still reach an unavailable operation through a callee.
        while callers := {name for name, targets in calls.items() if targets & unavailable} - unavailable:
            unavailable.update(callers)
        # An unrelated standard function may use syntax the Rust importer cannot lower.
        needed = {name for name in calls if "h0_" + name in private} - unavailable
        pending = list(needed)
        while pending:
            for target in (calls[pending.pop()] & calls.keys()) - needed:
                needed.add(target)
                pending.append(target)
        if needed:
            rust_unit = tuple(replace(fn, internal=False) for fn in rust_unit if fn.args[0] in needed)
            lowered = Parser(convert(export(rust_unit, "rs"), path), path).parse()
            references.append({fn.args[0]: to_ir(fn) for fn in lowered})
        exports.update({"h0_" + name: dest for name, dest in exports.items() if dest[0] != "std/net"})
    definitions = {fn.args[0]: fn for fn in functions}
    dependencies = {name: {node.args[0] for node in nodes(fn.args[2])
                           if node.kind == "call" and node.args[0] not in INTRINSICS}
                    for name, fn in definitions.items()}
    matching = set()
    for name, fn in definitions.items():
        if (fn.internal or fn.kind == "extern") and any(name in ref for ref in references):
            body = to_ir(replace(fn, internal=False))
            if any(ref.get(name) == body for ref in references):
                matching.add(name)
    # An unchanged wrapper may still refer to a changed implementation. Keep both.
    while True:
        closed = {name for name in matching if dependencies[name] <= matching}
        if closed == matching:
            break
        matching = closed
    imports = {name: dest for name, dest in exports.items() if name in matching}
    if not imports:
        return functions, {}
    retained = definitions.keys() - matching
    if not retained:
        return functions, {}
    pending = list(retained)
    while pending:
        for name in dependencies[pending.pop()]:
            if name not in imports and name not in retained:
                retained.add(name)
                pending.append(name)
    return tuple(fn for fn in functions if fn.args[0] in retained), imports


@dataclass
class Module:
    path: Path
    text: bytes
    visibility: tuple | None
    aliases: dict
    crate: tuple


@dataclass
class Function:
    module: tuple
    node: object
    visibility: tuple | None
    unmangled: bool = False
    symbol: str = ""
    internal: bool = True
    foreign: tuple | None = None


@dataclass(frozen=True)
class TypeAlias:
    module: tuple
    params: tuple
    target: object
    visibility: tuple | None


@dataclass
class Trait:
    module: tuple
    node: object
    visibility: tuple | None
    symbol: str = ""


def compact(node):
    return re.sub(r"\s+", "", node.text.decode("utf-8")) if node is not None else ""


def items(node):
    return [x for x in node.named_children if x.type not in COMMENTS]


def field(node, name):
    return node.child_by_field_name(name)


def load(entry, inputs=None, *, package=None, cargo=None, environment=None):
    entry = Path(entry).resolve()
    cargo_mode = entry.is_dir() or entry.name == "Cargo.toml"
    imports = {}
    if cargo_mode:
        manifest = entry if entry.name == "Cargo.toml" else entry / "Cargo.toml"
        if not manifest.is_file():
            raise H0Error(f"{manifest}: Cargo manifest not found")
        selected, packages = resolve_cargo(manifest, package=package, cargo=cargo,
                                           environment=environment, inputs=inputs)
        keys = {key: (f"_crate{i}",) for i, key in enumerate(packages)}
        entry_key = keys[selected]
        entry = packages[selected].source
        roots = [(keys[pid], crate.source) for pid, crate in packages.items()]
        imports = {keys[pid]: {alias: keys[target] for alias, target in crate.dependencies.items()}
                   for pid, crate in packages.items()}
    else:
        if package or cargo:
            raise H0Error("--package and --cargo require a Cargo manifest or directory")
        entry_key = ()
        roots = [(entry_key, entry)]

    parser = rust_parser()
    modules, functions, type_aliases = {}, {}, {}
    traits, implementations = {}, []
    foreign_blocks = []
    loaded = set()
    modular = cargo_mode

    def error(file, node, text):
        row, col = node.start_point
        raise H0Error(f"{file}:{row + 1}:{col + 1}: {text}")

    def parts(node, file):
        value = compact(node)
        if not PATH.fullmatch(value):
            error(file, node, "expected a local Rust item path")
        return tuple(value.split("::"))

    def visibility(node, parent, crate, file):
        tag = next((compact(x) for x in items(node) if x.type == "visibility_modifier"), "")
        if tag in {"", "pub(self)"}:
            return parent
        if tag == "pub":
            return None
        if tag == "pub(crate)":
            return crate
        if tag == "pub(super)":
            if parent == crate:
                error(file, node, "pub(super) goes above the crate root")
            return parent[:-1]
        if tag.startswith("pub(in") and tag.endswith(")"):
            route = tag[6:-1].split("::")
            base = parent
            if route[0] == "crate":
                base, route = crate, route[1:]
            elif route[0] == "self":
                route = route[1:]
            else:
                while route and route[0] == "super":
                    if base == crate:
                        error(file, node, "super goes above the crate root")
                    base, route = base[:-1], route[1:]
            scope = (*base, *route)
            if parent[:len(scope)] == scope:
                return scope
        error(file, node, "unsupported Rust item visibility")

    def expose_use(node, file, prefix=()):
        if node.type == "scoped_use_list":
            path = field(node, "path")
            yield from expose_use(field(node, "list"), file, prefix + (parts(path, file) if path else ()))
        elif node.type == "use_list":
            for child in items(node):
                yield from expose_use(child, file, prefix)
        elif node.type == "use_as_clause":
            route = parts(field(node, "path"), file)
            key = compact(field(node, "alias"))
            yield key, prefix if prefix and route == ("self",) else prefix + route
        elif node.type == "use_wildcard":
            error(file, node, "glob imports require an explicit item list")
        else:
            route = parts(node, file)
            destination = prefix if prefix and route == ("self",) else prefix + route
            yield destination[-1], destination

    def read_file(path, root, crate):
        path = path.resolve()
        if not path.is_relative_to(root) or (crate, path) in loaded:
            raise H0Error(f"{path}: module file must be inside the crate and loaded once")
        loaded.add((crate, path))
        if inputs is not None:
            inputs.add(path)
        source = recover_bindings(path.read_text(encoding="utf-8-sig")).encode("utf-8")
        tree, _ = parse_rust(parser, source)
        if tree.root_node.has_error:
            pending = [tree.root_node]
            while pending:
                node = pending.pop()
                if node.is_missing or node.is_error:
                    error(path, node, "invalid Rust module syntax")
                pending.extend(reversed([x for x in node.children if x.has_error or x.is_missing]))
            error(path, tree.root_node, "invalid Rust module syntax")
        return source, tree

    def visit(nodes, file, raw, key, directory, visible, crate, root):
        nonlocal modular
        mod = Module(file, raw, visible, {}, crate)
        modules[key] = mod
        attributes = []
        for node in nodes:
            if node.type in {"attribute_item", "inner_attribute_item"}:
                attributes.append(compact(node))
                continue
            flags, attributes = attributes, []
            if "#[cfg(test)]" in flags:
                continue
            if any(flag not in UNMANGLED | {"#[inline]", "#[inline(always)]", "#![no_std]",
                                           "#[inline(never)]", "#![allow(unused_mut,unused_parens)]"} for flag in flags):
                error(file, node, "unsupported attribute on Rust crate item")
            if node.type in {"function_item", *CONSTANT_ITEMS}:
                name = compact(field(node, "name"))
                if not NAME.fullmatch(name) or (*key, name) in functions:
                    error(file, node, "invalid or duplicate Rust value name")
                if node.type in CONSTANT_ITEMS and UNMANGLED.intersection(flags):
                    error(file, node, "Rust constants and statics cannot export a storage symbol")
                functions[(*key, name)] = Function(key, node, visibility(node, key, crate, file),
                                                    bool(UNMANGLED.intersection(flags)))
            elif node.type == "type_item":
                name, params, annotation = alias_definition(node, lambda at, msg: error(file, at, msg))
                target = (*key, name)
                if target in type_aliases or target in traits or target in modules:
                    error(file, node, f"duplicate Rust type alias {name!r}")
                type_aliases[target] = TypeAlias(key, params, annotation, visibility(node, key, crate, file))
            elif node.type == "trait_item":
                name = compact(field(node, "name"))
                target = (*key, name)
                if not NAME.fullmatch(name) or target in traits or target in type_aliases or target in modules:
                    error(file, node, "invalid or duplicate Rust trait name")
                traits[target] = Trait(key, node, visibility(node, key, crate, file))
            elif node.type == "impl_item":
                implementations.append((key, node))
            elif node.type == "foreign_mod_item":
                foreign_blocks.append((key, node))
            elif node.type == "mod_item":
                modular = True
                name = compact(field(node, "name"))
                target = (*key, name)
                if not NAME.fullmatch(name) or target in modules or target in type_aliases or target in traits:
                    error(file, node, "invalid or duplicate Rust module name")
                scope = visibility(node, key, crate, file)
                body = field(node, "body")
                if body is not None:
                    visit(items(body), file, raw, target, directory / name, scope, crate, root)
                else:
                    locations = (directory / (name + ".rs"), directory / name / "mod.rs")
                    matches = [candidate for candidate in locations if candidate.is_file()]
                    if len(matches) != 1:
                        error(file, node, f"module {name!r} needs exactly one source file")
                    module_raw, tree = read_file(matches[0], root, crate)
                    visit(items(tree.root_node), matches[0].resolve(), module_raw, target, directory / name,
                          scope, crate, root)
            elif node.type == "use_declaration":
                modular = True
                if any(x.type == "visibility_modifier" for x in items(node)):
                    error(file, node, "public re-exports are outside the crate import subset")
                for alias, target in expose_use(field(node, "argument"), file):
                    if not NAME.fullmatch(alias) or alias in mod.aliases:
                        error(file, node, "invalid or duplicate Rust import alias")
                    mod.aliases[alias] = target, node
            else:
                error(file, node, f"unsupported Rust crate item {node.type}")

    for crate, source in roots:
        root = source.parent
        raw, tree = read_file(source, root, crate)
        nodes = items(tree.root_node)
        # Keep standalone source behavior unchanged.
        if not cargo_mode and not any(x.type in {"mod_item", "use_declaration"} for x in nodes):
            lowered = Parser(convert(raw.decode("utf-8"), entry), entry).parse()
            if not raw.startswith(b"// Generated by H0 "):
                return lowered
            internal = {compact(field(x, "name")) for x in nodes if x.type == "function_item"
                        and not any(child.type == "visibility_modifier" for child in items(x))}
            return tuple(replace(fn, internal=fn.args[0] in internal) for fn in lowered)
        visit(nodes, source, raw, crate, root, None, crate, root)
    def resolve(route, here, node, active=(), *, namespace=None, optional=False):
        target_module = modules[here]
        file = target_module.path
        if not route:
            error(file, node, "empty Rust item path")
        first = route[0]
        crate = target_module.crate
        dependencies = imports.get(crate, {})
        base = here
        rest = route
        if first == "crate":
            base, rest = crate, route[1:]
        elif first == "self":
            rest = route[1:]
        elif first == "super":
            while rest and rest[0] == "super":
                if base == crate:
                    error(file, node, "super goes above the crate root")
                base, rest = base[:-1], rest[1:]
        elif first == "":
            if len(route) < 2 or route[1] not in dependencies:
                error(file, node, "absolute Rust paths must name a resolved dependency")
            base, rest = dependencies[route[1]], route[2:]
        elif (first in dependencies and first not in target_module.aliases
              and (*here, first) not in modules
              and (len(route) > 1 or (*here, first) not in functions)):
            base, rest = dependencies[first], route[1:]
        scope_module = modules.get(base)
        local = (*base, *rest)
        local_in_namespace = len(rest) == 1 and (namespace == "value" and local in functions
                                                or namespace == "type" and (local in type_aliases or local in traits))
        if scope_module is not None and rest and rest[0] in scope_module.aliases and not local_in_namespace:
            first = rest[0]
            if here[:len(base)] != base:
                error(file, node, f"private Rust import alias {first!r}")
            key = (base, first)
            if key in active:
                error(file, node, f"cyclic import alias {first!r}")
            path, owner = scope_module.aliases[first]
            resolved = resolve(path, base, owner, (*active, key),
                               namespace=namespace if len(rest) == 1 else None, optional=optional)
            if resolved is None:
                return None
            base, rest = resolved, rest[1:]
        target = (*base, *rest)
        item = functions.get(target) if namespace != "type" else None
        item = item or ((type_aliases.get(target) or traits.get(target)) if namespace != "value" else None) or modules.get(target)
        if item is None:
            if optional:
                return None
            error(file, node, f"unresolved local Rust path {'::'.join(route)!r}")
        if item.visibility is not None and here[:len(item.visibility)] != item.visibility:
            error(file, node, f"private Rust item {'::'.join(route)!r}")
        for i in range(1, len(target)):
            prefix = target[:i]
            if here[:i] == prefix:
                continue
            if prefix not in modules:
                error(file, node, f"Rust item {'::'.join(prefix)!r} is not a module")
            scope = modules[prefix].visibility
            if scope is not None and here[:len(scope)] != scope:
                error(file, node, f"private Rust module {'::'.join(prefix)!r}")
        return target

    trait_symbols = {key[-1] for key in functions} | set(INTRINSICS)
    trait_symbols.update(compact(field(decl, "name")).removeprefix("h0_")
                         for _, block in foreign_blocks for decl in items(field(block, "body")))
    for key, trait in traits.items():
        trait.symbol = internal_symbol(key, trait_symbols)

    expansion = AliasExpansion()

    def type_lookup(here):
        def lookup(node, *, must_resolve, arguments=()):
            if node.type in {"abstract_type", "bounded_type"}:
                return None
            route = compact(node)
            if not PATH.fullmatch(route):
                return None
            target = resolve(parts(node, modules[here].path), here, node, namespace="type",
                             optional=not must_resolve)
            if target in type_aliases:
                alias = type_aliases[target]
                return expansion.expand(target, alias.params, alias.target, arguments, type_lookup(alias.module),
                                        node, lambda at, msg: error(modules[here].path, at, msg))
            # A projected type can be the target of an alias. Keep its trait
            # identity when the alias is expanded into another module.
            parent = node.parent
            if target in traits and parent is not None and parent.type == "qualified_type" and field(parent, "alias") == node:
                return traits[target].symbol
            if must_resolve:
                error(modules[here].path, node, "Rust type path must refer to a supported type alias")
            return None
        return lookup

    for key, alias in type_aliases.items():
        expansion.expand(key, alias.params, alias.target, alias.params, type_lookup(alias.module), alias.target,
                         lambda at, msg: error(modules[alias.module].path, at, msg))

    for key, block in foreign_blocks:
        mod = modules[key]
        lookup = type_lookup(key)
        resolve_annotation = (lambda at: alias_text(at, lookup)) if type_aliases else None
        for decl, name, _, types in foreign_declarations(
                block, lambda at, msg: error(mod.path, at, msg), resolve_type=resolve_annotation):
            if (*key, name) in functions:
                error(mod.path, decl, "duplicate Rust foreign declaration")
            functions[(*key, name)] = Function(key, decl, visibility(decl, key, mod.crate, mod.path), foreign=types)
    if not functions:
        raise H0Error(f"{entry}: expected a function in the Rust crate")

    module_constants = {key: {} for key in modules}
    for key, fn in functions.items():
        if fn.node.type in CONSTANT_ITEMS:
            module_constants[fn.module][key[-1]] = key
    for key, mod in modules.items():
        for alias, (route, node) in mod.aliases.items():
            active = ((key, alias),)
            value = resolve(route, key, node, active, namespace="value", optional=True)
            annotation = resolve(route, key, node, active, namespace="type", optional=True)
            local = (*key, alias)
            if (value in functions and local in functions
                    or annotation is not None and (local in modules or local in type_aliases or local in traits)):
                error(mod.path, node, f"import alias {alias!r} conflicts with a local item")
            if value is None and annotation is None:
                resolve(route, key, node, active)
            if value in functions and functions[value].node.type in CONSTANT_ITEMS:
                module_constants[key][alias] = value

    occupied = set(INTRINSICS) | {trait.symbol for trait in traits.values()}
    externals = {}
    for key, fn in functions.items():
        if fn.foreign is not None:
            fn.symbol = key[-1]
            fn.internal = False
            if fn.symbol in externals and externals[fn.symbol] != fn.foreign:
                error(modules[fn.module].path, fn.node, f"incompatible declarations of {fn.symbol!r}")
            externals[fn.symbol] = fn.foreign
            occupied.add(fn.symbol[3:])
    for key, fn in functions.items():
        if fn.foreign is not None:
            continue
        mod = modules[fn.module]
        bare = key[-1]
        vis = next((compact(x) for x in items(fn.node) if x.type == "visibility_modifier"), "")
        fn.internal = (fn.node.type in CONSTANT_ITEMS or mod.crate != entry_key
                       or not fn.unmangled and (fn.module != entry_key or (modular and vis != "pub" and bare != "main")))
        if not fn.internal:
            if bare in occupied:
                error(mod.path, fn.node, f"public symbol {bare!r} conflicts")
            fn.symbol = bare
            occupied.add(bare)
    for key, fn in functions.items():
        if fn.internal:
            fn.symbol = internal_symbol(key, occupied)

    def trait_target(node, here):
        if node is None or not PATH.fullmatch(compact(node)):
            return None
        key = resolve(parts(node, modules[here].path), here, node, namespace="type", optional=True)
        return key if key in traits else None

    def trait_annotations(node, here):
        mod = modules[here]
        rewrites = {}
        pending = [node]
        while pending:
            child = pending.pop()
            pending.extend(items(child))
            if child.type == "trait_bounds":
                references = [field(bound, "type") if bound.type == "generic_type" else bound for bound in items(child)]
            elif child.type in {"abstract_type", "bounded_type"}:
                if child.type == "abstract_type":
                    bound = field(child, "trait")
                    bounds = [bound] if bound is not None else []
                else:
                    children = items(child)
                    bounds = children[1:] if children and abstract_bounds(child) is not None else []
                references = [field(bound, "type") if bound.type == "generic_type" else bound for bound in bounds]
            elif child.type in {"impl_item", "qualified_type"}:
                reference = field(child, "trait" if child.type == "impl_item" else "alias")
                if reference is None:
                    if child.type == "impl_item":
                        error(mod.path, child, "expected a Rust implementation of a local trait")
                    continue
                references = [reference]
            else:
                continue
            for reference in references:
                rewrites[reference] = None
                target = trait_target(reference, here)
                if target is None:
                    if child.type == "impl_item":
                        error(mod.path, reference, "expected a Rust implementation of a local trait")
                    continue
                if child.type == "impl_item" and modules[traits[target].module].crate != mod.crate:
                    error(mod.path, reference, "impl for a built-in Rust type requires a trait from this crate")
                rewrites[reference] = traits[target].symbol
        return rewrites

    chunks, provenance, emitted_externals = [], [], set()
    constant_aliases = {}
    trait_body_aliases = {}
    line = 1
    declarations = [(fn.module, fn.node, fn.symbol, fn.foreign) for fn in functions.values()]
    declarations.extend((trait.module, trait.node, trait.symbol, None) for trait in traits.values())
    declarations.extend((here, node, None, None) for here, node in implementations)
    for here, node, symbol, foreign in declarations:
        mod = modules[here]
        start = node.start_byte
        rewrites = trait_annotations(node, here) if traits or implementations else {}
        annotation_edits = type_edits(node, type_lookup(here), rewrites=rewrites) if type_aliases or rewrites else []
        if foreign is not None:
            if symbol in emitted_externals:
                continue
            emitted_externals.add(symbol)
            declaration = edit_bytes(mod.text[start:node.end_byte], annotation_edits, start=start)
            text = 'extern "C" { ' + declaration.decode("utf-8") + ' }'
            chunks.append(text)
            provenance.append((line, mod.path, node.start_point.row + 1))
            line += text.count("\n") + 2
            continue
        rewritten_paths = {at.start_byte for at, _ in annotation_edits}
        changes = annotation_edits.copy()
        if symbol is not None:
            changes.append((field(node, "name"), symbol))
        visible_constants = {name: functions[target].symbol for name, target in module_constants[here].items()}
        if node.type in {"trait_item", "impl_item"}:
            trait_body_aliases[line] = visible_constants
        else:
            constant_aliases[symbol] = visible_constants
        generics = field(node, "type_parameters")
        type_parameters = ({compact(field(param, "name")) for param in items(generics)
                            if param.type == "type_parameter"} if generics is not None else set())
        if node.type in {"trait_item", "impl_item"}:
            type_parameters.add("Self")
        body = field(node, "value" if node.type in CONSTANT_ITEMS else "body")
        pending = [body] if body is not None else []
        if node.type in CONSTANT_ITEMS:
            annotation = field(node, "type")
            if annotation.type == "reference_type":
                annotation = field(annotation, "type")
            length = field(annotation, "length")
            if length is not None:
                pending.append(length)
        while pending:
            child = pending.pop()
            if child.type == "scoped_type_identifier":
                continue
            if child.type == "call_expression":
                callee = field(child, "function")
                generic_arguments = None
                if callee.type == "generic_function":
                    generic_arguments = field(callee, "type_arguments")
                    callee = field(callee, "function")
                spelling = compact(callee) if callee.type in {"identifier", "scoped_identifier"} else ""
                builtin = spelling in BUILTINS
                if spelling in EXTREMA_FUNCTIONS:
                    head = spelling.split("::", 1)[0]
                    builtin = not head or (head not in mod.aliases and (*here, head) not in modules
                                           and head not in imports.get(mod.crate, {}))
                trait_call = False
                if callee.type == "scoped_identifier" and (spelling not in EXTREMA_FUNCTIONS or not builtin):
                    receiver = field(callee, "path")
                    if receiver is not None:
                        target = trait_target(receiver, here) if traits and compact(receiver) not in type_parameters else None
                        trait_call = (target is not None or receiver.type == "bracketed_type"
                                      or compact(receiver) in type_parameters)
                        if target is not None:
                            changes.append((receiver, traits[target].symbol))
                if (callee.type in {"identifier", "scoped_identifier"} and not builtin
                        and callee.start_byte not in rewritten_paths and not trait_call):
                    if (spelling in RUST_VARIANTS and (*here, spelling) not in functions
                            and spelling not in mod.aliases):
                        pending.extend(items(field(child, "arguments")))
                        continue
                    target = resolve(parts(callee, mod.path), here, callee, namespace="value")
                    if target not in functions or functions[target].node.type in CONSTANT_ITEMS:
                        error(mod.path, callee, "call path must refer to a Rust function")
                    changes.append((callee, functions[target].symbol))
                if callee.type in {"identifier", "scoped_identifier"}:
                    pending.extend(items(field(child, "arguments")))
                    if generic_arguments is not None:
                        pending.extend(items(generic_arguments))
                    continue
            if child.type == "scoped_identifier" and (spelling := compact(child)) not in RUNTIME_LIMITS.keys() | RUST_VARIANTS.keys() | BUILTINS | USIZE_LIMITS:
                if child.start_byte in rewritten_paths:
                    continue
                receiver = field(child, "path")
                if receiver is not None and (receiver.type == "bracketed_type" or compact(receiver) in type_parameters):
                    continue
                target = resolve(parts(child, mod.path), here, child, namespace="value")
                if target not in functions or functions[target].node.type not in CONSTANT_ITEMS:
                    error(mod.path, child, "value path must refer to a Rust constant")
                visible_constants[spelling] = functions[target].symbol
                continue
            pending.extend(items(child))
        contents = edit_bytes(mod.text[start:node.end_byte], changes, start=start)
        text = contents.decode("utf-8")
        chunks.append(text)
        provenance.append((line, mod.path, node.start_point.row + 1))
        line += text.count("\n") + 2

    joined = "\n\n".join(chunks)
    visibility_by_name = {fn.symbol: fn.internal for fn in functions.values()}
    try:
        classic = convert(joined, "<linked Rust crate>", constant_aliases=constant_aliases,
                          trait_body_aliases=trait_body_aliases,
                          private_functions={name for name, internal in visibility_by_name.items() if internal})
    except H0Error as exc:
        match = re.match(r"<linked Rust crate>:(\d+):(\d+): (.*)", str(exc), re.S)
        if match:
            row, col, reason = match.groups()
            row = int(row)
            start, source, origin = provenance[bisect_right(provenance, row, key=lambda item: item[0]) - 1]
            raise H0Error(f"{source}:{origin + row - start}:{col}: {reason}") from None
        raise
    return tuple(replace(fn, internal=visibility_by_name.get(fn.args[0], fn.internal))
                 for fn in Parser(classic, entry).parse())
