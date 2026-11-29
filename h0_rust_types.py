"""Resolve Rust type aliases before scalar and buffer lowering."""

import re


def field(node, name):
    return node.child_by_field_name(name)


def spelling(node):
    return re.sub(r"\s+", "", node.text.decode("utf-8"))


def abstract_bounds(node):
    """Return the bounds of an impl Trait type, including a chain of `+` bounds."""
    trailing = []
    while node.type == "bounded_type":
        children = [child for child in node.named_children if child.type not in {"line_comment", "block_comment"}]
        if not children:
            return None
        node, *rest = children
        trailing[:0] = rest
    return (field(node, "trait"), *trailing) if node.type == "abstract_type" else None


def type_components(annotation):
    if match := re.fullmatch(r"(Vec|Option|Result)<([^<>]+)>", annotation):
        return match[1], tuple(match[2].split(","))
    if match := re.fullmatch(r"(&|&mut)\[([^\[\];]+)\]", annotation):
        return match[1], (match[2],)
    return None, ()


def alias_definition(node, fail):
    target = field(node, "type")
    if target is None or any(child.type in {"where_clause", "trait_bounds"} for child in node.named_children):
        fail(node, "Rust type alias needs a type and cannot have bounds")
    parameters = field(node, "type_parameters")
    params = []
    if parameters is not None:
        for param in parameters.named_children:
            if param.type in {"line_comment", "block_comment"}:
                continue
            name = field(param, "name")
            if param.type != "type_parameter" or param.named_children != [name]:
                fail(param, "Rust type alias supports only unbounded type parameters without defaults")
            label = spelling(name)
            if label in params:
                fail(param, f"duplicate Rust type parameter {label!r}")
            params.append(label)
    pending = [target]
    used = set()
    while pending:
        child = pending.pop()
        if child.type == "type_identifier":
            used.add(spelling(child))
        if child.type == "reference_type" and not any(part.type == "lifetime" for part in child.named_children):
            fail(child, "Rust reference type alias requires an explicit lifetime")
        pending.extend(child.named_children)
    if unused := set(params) - used:
        fail(node, f"unused Rust type parameter {min(unused)!r}")
    return spelling(field(node, "name")), tuple(params), target


def edit_bytes(raw, changes, *, start=0):
    for node, replacement in sorted(changes, key=lambda edit: edit[0].start_byte, reverse=True):
        i, j = node.start_byte - start, node.end_byte - start
        padding = b"\n" * raw[i:j].count(b"\n")
        raw = raw[:i] + replacement.encode("utf-8") + padding + raw[j:]
    return raw


def type_edits(root, lookup, *, strict=False, rewrites=None):
    rewrites = {} if rewrites is None else rewrites
    params = field(root, "type_parameters") if root.type == "function_item" else None
    if params is not None:
        shadowed = {spelling(field(param, "name")) for param in params.named_children
                    if param.type == "type_parameter" and field(param, "name") is not None}
        outer = lookup

        def lookup(node, **options):
            path = field(node, "path") if node.type == "scoped_type_identifier" else None
            if spelling(node) in shadowed or (path is not None and spelling(path) in shadowed):
                return None
            return outer(node, **options)

    changes = []
    pending = [root]
    while pending:
        node = pending.pop()
        if node in rewrites:
            if rewrites[node] is not None:
                changes.append((node, rewrites[node]))
            continue
        if node.type in {"abstract_type", "bounded_type"}:
            resolved = lookup(node, must_resolve=False)
            if resolved is not None:
                changes.append((node, resolved))
                continue
        if node.type == "generic_type":
            base = field(node, "type")
            arguments = [child for child in field(node, "type_arguments").named_children
                         if child.type not in {"line_comment", "block_comment"}]
            if base in rewrites:
                pending.extend((base, *arguments))
                continue
            rendered = tuple(alias_text(arg, lookup, strict=strict, rewrites=rewrites) for arg in arguments)
            required = base.type == "scoped_type_identifier" or strict and spelling(base) not in {"Vec", "Option", "Result"}
            resolved = lookup(base, must_resolve=required, arguments=rendered)
            if resolved is not None:
                changes.append((node, resolved))
            else:
                changes.extend((arg, value) for arg, value in zip(arguments, rendered)
                               if value != arg.text.decode("utf-8"))
            continue
        if node.type in {"type_identifier", "scoped_type_identifier"}:
            path = field(node, "path") if node.type == "scoped_type_identifier" else None
            projection = path is not None and (path.type == "bracketed_type" or spelling(path) == "Self")
            required = not projection and (node.type == "scoped_type_identifier"
                                           or strict and spelling(node) not in {"Vec", "Option", "Result"})
            resolved = lookup(node, must_resolve=required)
            if resolved is not None:
                changes.append((node, resolved))
            elif projection and path.type == "bracketed_type":
                pending.append(path)
            continue
        if node.type == "scoped_identifier" and spelling(field(node, "name")) in {"MIN", "MAX", "from", "try_from"}:
            path = field(node, "path")
            resolved = lookup(path, must_resolve=False) if path is not None else None
            if resolved in {"u8", "u16", "u32", "u64", "usize", "i8", "i16", "i32", "i64"}:
                changes.append((path, resolved))
                continue
        if node.type in {"associated_type", "type_item", "type_binding"}:
            name = field(node, "name")
            pending.extend(child for child in node.named_children if child != name)
        else:
            pending.extend(node.named_children)
    return changes


def alias_text(target, lookup, *, strict=False, rewrites=None):
    changes = type_edits(target, lookup, strict=strict, rewrites=rewrites)
    pending = [target]
    while pending:
        node = pending.pop()
        for child in node.named_children:
            if child.type in {"line_comment", "block_comment"}:
                changes.append((child, " "))
            else:
                pending.append(child)
    # An edited parent path already contains any comments inside it.
    ordered = sorted(changes, key=lambda edit: (edit[0].start_byte, -edit[0].end_byte))
    spans = []
    for node, replacement in ordered:
        if not spans or node.start_byte >= spans[-1][0].end_byte:
            spans.append((node, replacement))
    raw = edit_bytes(target.text, spans, start=target.start_byte)
    return re.sub(r"\s+", " ", raw.decode("utf-8")).strip()


class AliasExpansion:
    def __init__(self):
        self.resolved = {}
        self.active = set()

    def expand(self, key, params, target, arguments, lookup, at, fail):
        label = key[-1]
        if len(params) != len(arguments):
            fail(at, f"Rust type alias {label!r} expects {len(params)} type arguments")
        if key in self.active:
            fail(at, f"cyclic Rust type alias {label!r}")
        specialization = key, arguments
        if specialization not in self.resolved:
            replacements = dict(zip(params, arguments))

            def scoped(node, *, must_resolve, arguments=()):
                label = spelling(node)
                if label in replacements:
                    if arguments:
                        fail(node, f"Rust type parameter {label!r} cannot take type arguments")
                    return replacements[label]
                return lookup(node, must_resolve=must_resolve, arguments=arguments)

            self.active.add(key)
            try:
                self.resolved[specialization] = alias_text(target, scoped, strict=True)
            finally:
                self.active.remove(key)
        return self.resolved[specialization]


def expand_local_aliases(raw, root, fail):
    items = root.named_children
    aliases = {}
    for node in items:
        if node.type == "type_item":
            name, params, target = alias_definition(node, fail)
            if name in aliases:
                fail(node, f"duplicate Rust type alias {name!r}")
            aliases[name] = params, target
    if not aliases:
        return raw
    expansion = AliasExpansion()

    def lookup(node, *, must_resolve, arguments=()):
        if node.type in {"abstract_type", "bounded_type"}:
            return None
        name = spelling(node)
        for prefix in ("self::", "crate::"):
            name = name.removeprefix(prefix)
        if name not in aliases:
            if must_resolve:
                fail(node, f"unresolved Rust type alias {name!r}")
            return None
        params, target = aliases[name]
        return expansion.expand((name,), params, target, arguments, lookup, node, fail)

    changes = []
    for node in items:
        if node.type == "type_item":
            name = field(node, "name")
            lookup(name, must_resolve=True, arguments=aliases[spelling(name)][0])
            changes.append((node, " "))
        else:
            changes.extend(type_edits(node, lookup))
    return edit_bytes(raw, changes)
