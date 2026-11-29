"""Source-scoped Tape references for agent editing sessions."""
import json
import re
from collections import defaultdict

from h0_float import FLOAT_OPERATIONS, FLOAT_TYPES
from h0_glyphs import BYTE_FRAGMENTS, BYTES_OPENER, GLYPHS, NUMBER_GLYPHS, strip_comment, word_parts
from h0_link import STANDARD, STANDARD_ABI
from h0_opt import nodes
from h0_syntax import (ARRAY_EDITS, ARRAY_PARAMS, ARRAY_RANGE, ARRAY_SPLICE_COPY, BIG_ENDIAN_LOADS, BIG_ENDIAN_STORES, BULK, NARROW_OPERATIONS, NARROW_SIGNED_OPERATIONS, NARROW_SIGNED_WIDTHS,
                       NARROW_WIDTHS, SIGNED_OPERATIONS, STRING_OPERATIONS, TAG_LAYOUTS,
                       TEXT_PREDICATES, TEXT_VIEW_OPTIONS, UTF8_DECODERS, VECTOR_CALLS, VECTOR_TYPES, quote_bytes, record_layout)
from h0_tape import BUNDLED_IDS, MODULE_CALL, MODULE_CALLS, Tape, tape_source

GLYPH_SPELLINGS = GLYPHS | {glyph: f":{slot}.{section}" for glyph, (slot, section) in MODULE_CALLS.items()}
CORE = {"Grammar", "Bytes", "Recipes", "Toolchain"}
AUTHOR_SECTIONS = {"Grammar", "Numbers", "Literals", "Bytes", "Mutation", "Examples"}
LITERAL_NOTATION = re.compile(r"\\[mkj]|[" + "".join(NUMBER_GLYPHS) + "]")


def source_glyphs(source):
    return sorted({char for line in source.splitlines()
                   for literal, span in word_parts(strip_comment(line)) if not literal
                   for char in span if char in GLYPH_SPELLINGS})


def glyph_table(symbols, label, expansions):
    if not symbols:
        return ""
    values = json.dumps([expansions[symbol] for symbol in symbols], ensure_ascii=False, separators=(",", ":"))
    return f"\n{label}\n{''.join(symbols)}\n{values}\n"


def glyph_inventory(source):
    byte_escapes = {symbol for line in source.splitlines()
                    for literal, span in word_parts(strip_comment(line))
                    if literal and span.startswith(BYTES_OPENER)
                    for symbol in re.findall(r"\\(.)", span[len(BYTES_OPENER):-1])
                    if symbol in BYTE_FRAGMENTS}
    return tuple(source_glyphs(source)), tuple(sorted(byte_escapes))


def glyph_reference(source, *, encode=None, prefix=""):
    return render_glyph_reference(*glyph_inventory(source), encode=encode, prefix=prefix)


def render_glyph_reference(symbols, byte_escapes, *, encode=None, prefix=""):
    label = "Match glyphs to JSON strings by position. Expand once outside literals."
    escapes = glyph_table(byte_escapes, "Escaped glyphs in `\\b` map to these Tape literal spellings by position.",
                          {symbol: quote_bytes(BYTE_FRAGMENTS[symbol], ascii_only=True)[1:-1] for symbol in byte_escapes})
    if not symbols:
        return escapes

    def inline(keys):
        atoms = [symbol for symbol in keys if not any(char.isspace() for char in GLYPH_SPELLINGS[symbol])]
        remainder = [symbol for symbol in keys if symbol not in atoms]
        pairs = " ".join(f"{symbol}={GLYPH_SPELLINGS[symbol]}" for symbol in atoms)
        entries = f"\nExpand aliases once outside literals.\n{pairs}\n" if pairs else ""
        return entries + glyph_table(remainder, label, GLYPH_SPELLINGS)

    candidates = [glyph_table(symbols, label, GLYPH_SPELLINGS), inline(symbols)]
    rows = defaultdict(dict)
    for glyph in symbols:
        if glyph in MODULE_CALLS:
            slot, section = MODULE_CALLS[glyph]
            rows[slot][section] = glyph
    if rows:
        calls = "\nCall glyph rows give the slot and glyphs. Expand as `:slot.section` using the zero-based character index. Dots occupy unused indices.\n"
        calls += "".join(f"{slot} " + "".join(glyphs.get(i, ".") for i in range(max(glyphs) + 1)) + "\n"
                         for slot, glyphs in sorted(rows.items()))
        candidates.append(inline([glyph for glyph in symbols if glyph not in MODULE_CALLS]) + calls)

    candidates = [candidate + escapes for candidate in candidates]
    if encode is None:
        return min(candidates, key=lambda text: len(text.encode("utf-8")))
    return min(candidates, key=lambda text: len(encode(prefix + text)))


def features(local, linked):
    items = tuple(node for fn in local for node in nodes(fn.args[2]))
    calls = {node.args[0] for node in items if node.kind == "call"}
    kinds = {node.kind for node in items}
    names = calls | {fn.args[0] for fn in local}
    signatures = [fn for fn in linked if fn.args[0] in names]
    types = {kind for fn in signatures for _, kind in fn.tag_params}
    types.update(fn.tag_result for fn in signatures if fn.tag_result)
    types.update(node.args[0] for node in items if node.kind in {
        "typed_variant", "array_literal", "array_alloc", "array_clone", "record_literal", "record_new", "record_at",
    })
    types.update(node.args[1] for node in items if node.kind == "record_edit")
    tags = TAG_LAYOUTS.keys() & types
    for tag in tags:
        types.update(TAG_LAYOUTS[tag][1:])
    types.update(ARRAY_PARAMS[kind][0] for kind in ARRAY_PARAMS.keys() & types)
    types.update(field for kind in tuple(types) for field, _ in record_layout(kind))

    selected = set(CORE)
    if types & NARROW_WIDTHS.keys() or calls & (NARROW_OPERATIONS.keys() - NARROW_SIGNED_OPERATIONS):
        selected.add("Numbers")
    if (types & (NARROW_SIGNED_WIDTHS.keys() | {"i64"}) or
            calls & (NARROW_SIGNED_OPERATIONS | SIGNED_OPERATIONS.keys() | {"sdiv", "srem", "sar"})):
        selected.update(("Numbers", "Signed"))
    if "bool" in types or calls & {"bool", "bool_to_u64"}:
        selected.add("Boolean")
    if types & FLOAT_TYPES.keys() or calls & FLOAT_OPERATIONS.keys():
        selected.add("Floats")
    if (types & {"str", "String", "char"} or
            calls & (TEXT_PREDICATES | STRING_OPERATIONS.keys() | TEXT_VIEW_OPTIONS.keys() | UTF8_DECODERS.keys()
                     | {"char", "try_char", "ord", "str", "str_byte_len", "bytes_of"})):
        selected.add("Text")
    if (tags or kinds & {"match", "trybind", "variant", "typed_variant"} or
            calls & (TEXT_VIEW_OPTIONS.keys() | UTF8_DECODERS.keys() | {"try_char", ARRAY_RANGE})):
        selected.add("Tags")
    if any(fn.owns_signature for fn in signatures) or kinds & {"alloc", "move"}:
        selected.add("Owners")
    if (any(fn.mut_params for fn in signatures) or
            kinds & (BULK.keys() | {"store", "split", "array_store", "array_split", "record_store", "record_edit"})):
        selected.add("Mutation")
    if (types & ARRAY_PARAMS.keys() or any(kind.startswith("array_") for kind in kinds)
            or calls & (ARRAY_EDITS.keys() | {ARRAY_SPLICE_COPY, ARRAY_RANGE})):
        selected.add("Arrays")
    if types & VECTOR_TYPES.keys() or calls & VECTOR_CALLS.keys():
        selected.update(("Arrays", "Owners", "Vectors"))
    if any(record_layout(kind) for kind in types) or any(kind.startswith("record_") for kind in kinds):
        selected.add("Records")
    omitted = set()
    if not calls & BIG_ENDIAN_LOADS.keys():
        omitted.add("핑/윈/짐 ")
    if not kinds & BIG_ENDIAN_STORES.keys():
        omitted.add("욱/물/픽 ")
    return selected, tuple(sorted(omitted))


def reference_sections(reference):
    title, *parts = re.split(r"(?m)^## ", reference)
    return title.rstrip(), [(heading, body.strip()) for heading, _, body in (part.partition("\n") for part in parts)]


def render_author_guide(reference):
    title, parts = reference_sections(reference)
    sections = [title]
    for heading, body in parts:
        if heading in AUTHOR_SECTIONS:
            sections.append(f"## {heading}\n\n{body}")
    sections.append("## Toolchain\n\nCheck with `python -B h0.py check FILE --json`. Full reference in AGENTS.md at the compiler root.")
    return "\n\n".join(sections) + "\n"


def render_guide(reference, functions, paths, *, full=False, include_glyphs=True, encode=None):
    local_ids = {number for number, path in enumerate(paths) if number == 0 or path.parent != STANDARD}
    local = tuple(fn for fn in functions if fn.pos >> 64 in local_ids)
    wanted, omitted = features(local, functions)
    sources = {path: path.read_text(encoding="utf-8-sig") for number, path in enumerate(paths) if number in local_ids}
    imports = []
    module_ids = set()
    numeral_ops = set()
    called = {}
    for path, source in sources.items():
        if not tape_source(source):
            continue
        tape = Tape(source, path)
        names = [name for name, _ in tape.imports]
        if names:
            wanted.add("Modules")
            if any(name in BUNDLED_IDS for name in names):
                imports.append(f"{path.relative_to(paths[0].parent).as_posix()} " + " ".join(names))
            module_ids.update(BUNDLED_IDS[name] for name in names if name in BUNDLED_IDS)
        for line in source.splitlines():
            for literal, part in word_parts(strip_comment(line)):
                if literal:
                    continue
                numeral_ops.update(NUMBER_GLYPHS.get(match[0], match[0]) for match in LITERAL_NOTATION.finditer(part))
                if not names:
                    continue
                for match in MODULE_CALL.finditer(part):
                    if match[1] is None:
                        slot, member = MODULE_CALLS[match[0]]
                    elif match[2].isdecimal():
                        slot, member = int(match[1]), int(match[2])
                    else:
                        continue
                    if slot < len(names) and (module := names[slot]) in BUNDLED_IDS:
                        if name := STANDARD_ABI.get(module[4:], {}).get(member):
                            called.setdefault(module, {})[member] = name
    if numeral_ops:
        wanted.add("Literals")
    title, parts = reference_sections(reference)
    sections = [title]
    for heading, body in parts:
        if not full and heading not in wanted:
            continue
        if not full and heading == "Recipes":
            body = "\n".join(line for line in body.splitlines() if line.strip()
                             and (not (ids := set(re.findall(r">([0-9])\b", line))) or ids & module_ids))
        if not full and heading == "Modules":
            scoped = ">path local import. 0-based slots in import order. :0.2ab ordinal, :0.name<TAB>ab named."
            if module_ids:
                entries = " ".join(f"{number}={module.removeprefix('std/')}" for module, number in BUNDLED_IDS.items()
                                   if number in module_ids)
                scoped += f" >digits imports std IDs {entries}. Recipes use slot 0."
            cost = len if encode is None else lambda text: len(encode(text))
            body = min((scoped, body), key=cost) if module_ids else scoped
        if not full and heading == "Literals":
            body = "\n".join(line for line in body.splitlines() if line and NUMBER_GLYPHS.get(line[0]) in numeral_ops)
        if not full and heading in {"Bytes", "Mutation"}:
            body = "\n".join(line for line in body.splitlines() if not line.startswith(omitted))
        sections.append(f"## {heading}\n\n{body.strip()}")
    if imports:
        sections.append("## Imports by slot from 0\n\n" + "\n".join(imports))
    if called:
        sections.append("## Called standard sections\n\n" + "\n".join(
            module + " " + " ".join(f"{index}={members[index]}" for index in sorted(members))
            for module, members in sorted(called.items())))
    text = "\n\n".join(sections) + "\n"
    return text + glyph_reference("\n".join(sources.values()), encode=encode, prefix=text) if include_glyphs else text
