"""Resolve Tape import graphs into one validated compiler unit."""
from dataclasses import replace
from pathlib import Path

from h0_guard import CALLBACK_PREFIXES
from h0_syntax import H0Error, INTRINSICS, WIN32_PROC_PREFIX, validate
from h0_tape import BUNDLED_MODULES, Tape, TapeError, compact_candidate, layout_error, tape_source

STANDARD = Path(__file__).resolve().parent / "std"
STANDARD_MODULES = frozenset(BUNDLED_MODULES) | {"std/dns", "std/fmt", "std/http-response", "std/scan", "std/stream"}

# Compatibility names live in the module ABI. Tape bodies use section positions.
STANDARD_ABI = {
    "bytes": dict(enumerate((
        "find", "rfind", "starts_with", "equal", "starts_with_ascii_case", "equal_ascii_case",
        "utf8_count", "ascii_prefix_len",
    ))) | {9: "resize", 10: "find_slice", 11: "suffix_after", 12: "get_range", 13: "get_tail", 14: "crc32", 15: "ends_with",
           16: "strip_prefix", 17: "strip_suffix"},
    "fs": {2: "read", 3: "write", 6: "recv", 7: "send", 9: "replace", 10: "_h0_host_file_replace",
           12: "seek", 13: "open", 14: "read_handle", 15: "write_handle", 16: "close"},
    "fmt": {0: "format"},
    "scan": {0: "scan"},
    "http": {0: "head_end", 1: "header_value", 3: "body_length"},
    "gui": dict(enumerate((
        "open", "rect", "text", "present", "event", "close",
        "_h0_host_gui_open", "_h0_host_gui_rect", "_h0_host_gui_text",
        "_h0_host_gui_present", "_h0_host_gui_event", "_h0_host_gui_close",
        "measure", "_h0_host_gui_measure",
    ), 1)) | {0: "grid", 15: "hit", 16: "focus", 17: "buttons", 18: "refocus",
              19: "line", 20: "field"},
    "io": dict(enumerate(("get", "put", "read", "write", "flush", "error", "flush_error", "uint"), 7)),
    "net": dict(enumerate((
        "_h0_host_tcp_listen", "_h0_host_tcp_port", "_h0_host_tcp_accept",
        "_h0_host_tcp_read", "_h0_host_tcp_write", "_h0_host_tcp_close",
        "listen", "listen_all", "port", "accept", "read", "write", "close",
        "_h0_host_tcp_write_pair", "write_pair", "_h0_host_tcp_connect", "connect",
    ))),
    "num": dict(enumerate(("parse", "format", "parse_i64", "format_i64"))),
    "text": dict(enumerate(("edit", "left", "right", "newline", "home", "end"))) | {
        8: "valid", 10: "encode_char", 11: "decode_char", 12: "char_at", 13: "get_range", 14: "try_str",
        15: "scalar_len", 16: "scalar_at",
    },
    "words": {0: "new", 1: "len", 2: "get", 3: "set", 4: "sort", 7: "lower", 8: "find",
              11: "get_at", 12: "set_at", 13: "resize"},
    "vec": dict(enumerate(("new", "len", "get", "set", "push", "pop_last", "reserve", "extend"))) | {
        9: "insert", 10: "erase", 11: "remove", 12: "splice",
        13: "rows_new", 14: "rows_len", 15: "rows_get", 16: "rows_set", 17: "rows_splice",
        18: "rows_view", 19: "rows_width",
    },
}


def bind_standard_abi(tape, headers):
    if tape.path.parent != STANDARD or tape.path.stem not in STANDARD_ABI:
        return headers
    bound = list(headers)
    for ordinal, name in STANDARD_ABI[tape.path.stem].items():
        if ordinal >= len(bound):
            tape.fail(f"missing bundled section {ordinal}", tape.position(1, 0))
        header = bound[ordinal]
        external = name.startswith("_h0_host_")
        if not header.private or header.name != f"_h0p{ordinal}" or external == bool(header.lines):
            tape.fail(f"invalid bundled section {ordinal}", header.pos)
        bound[ordinal] = replace(header, name=name, symbol=name, private=False, external=external)
    return tuple(bound)


def internal_symbol(path, occupied):
    symbol = "_h0m" + "".join(f"_{len(part)}{part}" for part in path)
    while symbol in occupied:
        symbol += "_"
    occupied.add(symbol)
    return symbol


class RetryLayout(Exception):
    def __init__(self, path, error):
        self.path = path
        self.error = error


def load(entry, source, inputs=None, *, exports=None, export_ordinals=False, entry_only=False, source_paths=None):
    compact = set()
    earlier = {}
    while True:
        symbols = {} if exports is not None else None
        try:
            unit = load_layout(entry, source, inputs, symbols, export_ordinals, compact,
                               entry_only=entry_only, source_paths=source_paths)
        except RetryLayout as retry:
            compact.add(retry.path)
            earlier[retry.path] = retry.error
        except TapeError as error:
            if error.path in earlier:
                raise layout_error(earlier[error.path], error) from None
            raise
        else:
            if exports is not None:
                exports.update(symbols)
            return unit


def load_layout(entry, source, inputs, exports, export_ordinals, compact, *, entry_only, source_paths=None):
    entry = entry.resolve()
    root = entry.parent
    units = {}
    standard_paths = {}

    def visit(path, contents=None):
        if path in units:
            return
        if inputs is not None:
            inputs.add(path)
        if contents is None:
            contents = path.read_text(encoding="utf-8-sig")
            if not tape_source(contents):
                raise H0Error(f"{path}: imported modules must use Tape")
        try:
            tape = Tape(contents, path, len(units), flat=path in compact)
            headers = tape.headers()
        except H0Error as error:
            if path in compact or not compact_candidate(contents):
                raise
            tape = Tape(contents, path, len(units), flat=True)
            try:
                headers = tape.headers()
            except H0Error as compact_error:
                raise layout_error(error, compact_error) from None
        deps = []
        headers = bind_standard_abi(tape, headers)
        units[path] = (tape, headers, deps)
        for key, pos in tape.imports:
            bundled = key in STANDARD_MODULES
            allowed_root = STANDARD if bundled else root
            candidate = (allowed_root / ((key[4:] if bundled else key) + ".h0")).resolve()
            if not candidate.is_relative_to(allowed_root) or candidate == entry:
                tape.fail("module must resolve inside the unit and cannot be the entry", pos)
            if not candidate.is_file():
                tape.fail(f"module {key!r} was not found", pos)
            if bundled:
                standard_paths[candidate] = tuple(key.split("/"))
            deps.append(candidate)
            visit(candidate)

    visit(entry, source)
    occupied = set(INTRINSICS)
    for path, (tape, headers, _) in units.items():
        for h in headers:
            if h.external or path == entry:
                occupied.add(h.name)
            if path != entry and h.name == "main":
                tape.fail("imported module cannot define a program entry", h.pos)
    for path, (tape, headers, deps) in units.items():
        if path != entry:
            prefix = standard_paths.get(path) or path.relative_to(root).with_suffix("").parts
            units[path] = (tape, tuple(h if h.external else replace(
                h, symbol=internal_symbol((*prefix, h.name), occupied)) for h in headers), deps)
            if exports is not None and (entry_only or path in standard_paths):
                exports.update({h.symbol: ("/".join(prefix), ordinal if export_ordinals else h.name)
                                for ordinal, h in enumerate(units[path][1])
                                if not h.external and not h.private})

    for path, (tape, headers, deps) in units.items():
        prefixes = (WIN32_PROC_PREFIX, *CALLBACK_PREFIXES)
        callbacks = [h for h in headers if h.external and h.name.startswith(prefixes)]
        if callbacks:
            definitions = {h.name: h.symbol for h in headers if not h.external}
            symbols = {}
            for header in callbacks:
                prefix = next(p for p in prefixes if header.name.startswith(p))
                target = header.name[len(prefix):]
                if target not in definitions:
                    kind = "Win32" if prefix == WIN32_PROC_PREFIX else "mutex"
                    tape.fail(f"unknown local {kind} callback {target!r}", header.pos)
                symbols[header.name] = prefix + definitions[target]
            units[path] = (tape, tuple(replace(h, symbol=symbols[h.name]) if h.external and h.name in symbols else h
                                       for h in headers), deps)

    functions = []
    by_id = [tape for tape, _, _ in units.values()]
    externals = {}
    for tape, headers, deps in units.values():
        bindings = tuple(units[d][1] for d in deps)
        try:
            parsed = tape.parse(headers, bindings)
        except H0Error as error:
            if not tape.flat and compact_candidate(tape.source):
                raise RetryLayout(tape.path, error) from None
            raise
        for fn in parsed:
            if fn.kind == "extern":
                key = fn.args[0]
                signature = fn.byte_params, fn.mut_params, fn.owner_params, fn.owner_result, len(fn.args[1])
                if key in externals:
                    if signature != externals[key]:
                        tape.fail(f"incompatible declarations of external {key!r}", fn.pos)
                    continue
                externals[key] = signature
            functions.append(fn)
    if not functions:
        raise H0Error(f"{entry}: expected a function in the linked unit")

    def fail(message, pos):
        by_id[pos >> 64].fail(message, pos)

    def redundant_widen(message, pos, opcode):
        by_id[pos >> 64].redundant_widen(message, pos, opcode)

    functions = validate(functions, fail, redundant_widen=redundant_widen)
    if source_paths is not None:
        source_paths.extend(units)
    return tuple(fn for fn in functions if not entry_only or fn.pos >> 64 == 0)
