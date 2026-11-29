"""Pack a Tape project for an agent using measured source and reference costs."""
from functools import lru_cache
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from h0_glyphs import BYTES_OPENER, BYTE_FRAGMENTS, NUMBER_GLYPHS, refine_glyphs, strip_comment, word_parts
from h0_guide import (GLYPH_SPELLINGS, LITERAL_NOTATION, glyph_inventory, glyph_reference,
                      render_glyph_reference, render_guide)
from h0_link import STANDARD
from h0_syntax import H0Error, MAX, quote_bytes, to_ir
from h0_tape import MODULE_CALL, MODULE_CALLS, compact_import_slots, compact_word, flatten_section, tape_source
from h0_tokens import token_scorer, tokenizer


ORDINAL_GLYPHS = {f":{slot}.{section}": glyph for glyph, (slot, section) in MODULE_CALLS.items()}
COMPACT_WORD = re.compile(rf"({LITERAL_NOTATION.pattern})([0-9]+)")
BYTE_ESCAPE = re.compile(r"\\(.)")
BYTE_SPELLINGS = {glyph: quote_bytes(data, ascii_only=True)[1:-1] for glyph, data in BYTE_FRAGMENTS.items()}


def write_files(directory, sources):
    for name, source in sources.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8", newline="\n")


def tape_regions(source):
    for line in source.split("\n"):
        code = strip_comment(line)
        yield word_parts(code), line[len(code):]


def rewrite_tape(source, rewrite):
    return "\n".join("".join(part if literal else rewrite(part) for literal, part in regions) + comment
                     for regions, comment in tape_regions(source))


def expand_glyphs(source, symbols=(), byte_escapes=()):
    if len(symbols) == 1 and not byte_escapes:
        glyph, = symbols
        spelling = flatten_section(GLYPH_SPELLINGS[glyph])
        return rewrite_tape(source, lambda part: part.replace(glyph, spelling))

    code_spellings = {ord(glyph): flatten_section(GLYPH_SPELLINGS[glyph]) for glyph in symbols}
    byte_spellings = {glyph: BYTE_SPELLINGS[glyph] for glyph in byte_escapes}

    def expand(part, literal):
        if not literal:
            return part.translate(code_spellings)
        if part.startswith(BYTES_OPENER):
            return BYTES_OPENER + BYTE_ESCAPE.sub(
                lambda match: byte_spellings.get(match[1], match[0]), part[len(BYTES_OPENER):])
        return part

    return "\n".join("".join(expand(part, literal) for literal, part in regions) + comment
                     for regions, comment in tape_regions(source))


def pack_source_glyphs(source, score):
    lines = source.split("\n")
    code = list(map(strip_comment, lines))
    packed = refine_glyphs("\n".join(code), score, flatten_section).split("\n")
    return "\n".join(new + old[len(prefix):] for new, old, prefix in zip(packed, lines, code, strict=True))


def alias_module_calls(sources, codes):
    def rewrite(part):
        return MODULE_CALL.sub(lambda match: ORDINAL_GLYPHS[match[0]] if match[0] in codes else match[0], part)

    return {name: rewrite_tape(source, rewrite) for name, source in sources.items()}


def numeric_module_calls(sources):
    return {match[0] for source in sources.values() for regions, _ in tape_regions(source)
            for literal, part in regions if not literal
            for match in MODULE_CALL.finditer(part) if match[0] in ORDINAL_GLYPHS}


def expand_compact_words(source, operations):
    def rewrite(part):
        def replace(match):
            spelling, digits = match.groups()
            operation = NUMBER_GLYPHS.get(spelling, spelling)[-1]
            if operation not in operations:
                return match[0]
            digits = digits.lstrip("0") or "0"
            if len(digits) > 20 or (value := int(digits)) > MAX:
                return match[0]
            try:
                decimal = str(compact_word(operation, value))
            except ValueError:
                return match[0]
            # A compact opcode can separate two operands that both end in digits.
            start = match.start()
            previous = part[start - 1] if start else ""
            if GLYPH_SPELLINGS.get(previous, previous)[-1:].isdigit():
                return "\t" + decimal
            return decimal

        return COMPACT_WORD.sub(replace, part)

    return rewrite_tape(source, rewrite)


def linked_ir(functions, paths):
    """Compare module bodies in path order, retaining section order within each module."""
    def key(fn):
        if fn.kind == "extern":
            return 2, fn.args[0]
        path = paths[fn.pos >> 64]
        if path.parent == STANDARD and path != paths[0]:
            return 1, path.name
        return 0, path.relative_to(paths[0].parent).as_posix()

    return to_ir(tuple(sorted(functions, key=key)))


def choose_minimum_input(seeds, inspect, encoding):
    encode = tokenizer(encoding).encode_ordinary

    @lru_cache(maxsize=128)
    def file_cost(text):
        return len(encode(text)), *glyph_inventory(text)

    @lru_cache(maxsize=128)
    def guide_cost(reference, symbols, escapes):
        glyphs = render_glyph_reference(symbols, escapes, encode=encode, prefix=reference)
        return len(encode(reference + glyphs))

    def cost(sources, reference):
        source_tokens = 0
        symbols, escapes = set(), set()
        for text in sources.values():
            tokens, file_symbols, file_escapes = file_cost(text)
            source_tokens += tokens
            symbols.update(file_symbols)
            escapes.update(file_escapes)
        return source_tokens + guide_cost(reference, tuple(sorted(symbols)), tuple(sorted(escapes)))

    def improve(current, guide, *, grouped=False):
        while True:
            current_cost = cost(current, guide)
            symbols, escapes = glyph_inventory("\n".join(current.values()))
            variants = [((symbol,), ()) for symbol in symbols]
            if grouped:
                variants.extend(((), (escape,)) for escape in escapes)
                variants.extend(((symbols, ()), ((), escapes), (symbols, escapes)))
            candidates = [{name: expand_glyphs(text, code, literal) for name, text in current.items()}
                          for code, literal in dict.fromkeys(variants) if code or literal]
            codes = sorted(numeric_module_calls(current))
            if codes:
                groups = {frozenset((code,)) for code in codes}
                groups.add(frozenset(codes))
                groups.update(frozenset(code for code in codes if code.startswith(slot + "."))
                              for slot in {code.partition(".")[0] for code in codes})
                candidates.extend(alias_module_calls(current, group) for group in sorted(groups, key=lambda group: sorted(group)))
            scored = [(cost(candidate, guide), candidate) for candidate in candidates]
            next_step = None
            for estimated, candidate in sorted(scored, key=lambda item: item[0]):
                if estimated >= current_cost:
                    break
                proposed_guide = inspect(candidate)
                if proposed_guide is not None and cost(candidate, proposed_guide) < current_cost:
                    next_step = candidate, proposed_guide
                    break
            if next_step is None:
                # Removing an opcode family can remove its rule from the reference.
                # Check the regenerated guide even when the source alone grows.
                used = {NUMBER_GLYPHS.get(spelling, spelling)[-1] for text in current.values()
                        for spelling, _ in COMPACT_WORD.findall(text)}
                groups = sorted(used | {"".join(sorted(used))}) if used else ()
                for operations in groups:
                    candidate = {name: expand_compact_words(text, operations) for name, text in current.items()}
                    if candidate == current:
                        continue
                    proposed_guide = inspect(candidate)
                    if proposed_guide is not None and (score := cost(candidate, proposed_guide)) < current_cost:
                        next_step = candidate, proposed_guide
                        current_cost = score
                if next_step is None:
                    return current, guide
            current, guide = next_step

    current, guide = min((improve(*seed) for seed in seeds), key=lambda pair: cost(*pair))
    # Search layouts once for each file in the lowest-cost spelling found above.
    for name in current:
        text = current[name]
        packed = compact_import_slots(
            text, lambda source: cost(current | {name: source}, guide), flat=True, allow_local=True)
        if packed != text:
            candidate = current | {name: packed}
            proposed_guide = inspect(candidate)
            if proposed_guide is not None and cost(candidate, proposed_guide) < cost(current, guide):
                current, guide = improve(candidate, proposed_guide)
    # Try eliminating entire alias tables after the per-symbol search. This
    # preserves the incumbent even when a group would lead to a local minimum.
    return improve(current, guide, grouped=True)


def agent_files(path, notation, encoding, full_guide, *, parse_file, format_source, work, reference):
    path = (path / "main.h0" if path.is_dir() else path).resolve()
    if not tape_source(path.read_text(encoding="utf-8-sig")):
        raise H0Error("agent bundles require Tape source")
    reference = reference.read_text(encoding="utf-8")
    encode = tokenizer(encoding).encode_ordinary

    def read_trial(entry):
        paths = []
        functions = parse_file(entry, source_paths=paths)
        guide = render_guide(reference, functions, paths, full=full_guide, include_glyphs=False, encode=encode)
        return functions, paths, guide

    functions, source_paths, guide = read_trial(path)
    paths = [item for item in source_paths if item == path or item.parent != STANDARD]
    sources = {item.relative_to(path.parent).as_posix(): item.read_text(encoding="utf-8-sig") for item in paths}
    if notation in {"ascii", "min-input"}:
        expected = linked_ir(functions, source_paths)
        annotated = {name for name, text in sources.items() if notation == "min-input" and
                     any(strip_comment(line) != line and line != "#!f" for line in text.splitlines())}
        work.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="agent-pack-", dir=work) as folder:
            staging = Path(folder)

            def inspect(candidate):
                write_files(staging, candidate)
                try:
                    unit, candidate_paths, candidate_guide = read_trial(staging / path.name)
                except H0Error:
                    return None
                return candidate_guide if linked_ir(unit, candidate_paths) == expected else None

            units = {}

            def encode_files(target, *, ascii_only):
                files = {}
                for item in paths:
                    name = item.relative_to(path.parent).as_posix()
                    if name in annotated or (not ascii_only and not sources[name].isascii()):
                        files[name] = sources[name]
                        continue
                    if name not in units:
                        imports = {}
                        units[name] = parse_file(item, imports=imports, import_ordinals=True), imports
                    unit, imports = units[name]
                    files[name] = format_source(unit, "tape", target, ascii_only=ascii_only, imports=imports)
                return files

            ascii_seed = None
            for target in (encoding, None):
                try:
                    ascii_sources = encode_files(target, ascii_only=True)
                except H0Error:
                    continue
                if all(name in annotated or text.isascii() for name, text in ascii_sources.items()) and (
                        ascii_guide := inspect(ascii_sources)):
                    ascii_seed = ascii_sources, ascii_guide
                    break
            if notation == "ascii":
                if ascii_seed is None:
                    raise H0Error("ASCII comparison fixture must preserve the Hangul fixture's linked IR")
                sources, guide = ascii_seed
            else:
                seeds = [(sources, guide)]
                if ascii_seed is not None and ascii_seed[0] != sources:
                    seeds.append(ascii_seed)
                if any(name not in annotated and text.isascii() for name, text in sources.items()):
                    try:
                        packed_sources = encode_files(encoding, ascii_only=False)
                    except H0Error:
                        packed_sources = sources
                    if all(packed_sources != seed for seed, _ in seeds) and (packed_guide := inspect(packed_sources)):
                        seeds.append((packed_sources, packed_guide))
                score = token_scorer(tokenizer(encoding))
                packed_lines = {name: pack_source_glyphs(text, score) for name, text in sources.items()}
                if all(packed_lines != seed for seed, _ in seeds) and (line_guide := inspect(packed_lines)):
                    seeds.append((packed_lines, line_guide))
                sources, guide = choose_minimum_input(seeds, inspect, encoding)
    return {**sources, "AGENTS.md": guide + glyph_reference("\n".join(sources.values()), encode=encode, prefix=guide)}
