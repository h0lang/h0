"""Command-line H0 compiler."""
import argparse
from dataclasses import replace
from functools import lru_cache, partial
from itertools import product
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.dont_write_bytecode = True

from h0_c import emit
from h0_elf import object_file, thumb_object
from h0_export import emit as export
from h0_guard import uses_mutex, uses_parallel_mutex
from h0_glyphs import (GLYPHS, INLINE_GLYPHS, MASK_PREFIXES, NUMBER_GLYPHS, compact_byte_fragments,
                       compact_dense_bytes, compact_host_headers, glyph_packer, greedy_pack, refine_glyphs)
from h0_host import FILE_REPLACE, GUI_OPERATIONS, TCP_OPERATIONS, operation_name, prepare_optional_host_calls
from h0_ir import read as read_ir, uses_ownership, version_of
from h0_link import STANDARD_ABI, STANDARD_MODULES, internal_symbol, load as load_tape
from h0_opt import (adjacent_private_calls, bit_fields_as_shifts, canonical_scalar_selections, compact_boolean_tests,
                    compact_counted_guards, compact_prefix_copies, compact_private_calls,
                    compact_return_selection, compact_unsigned_ranges, complement_predicates, fold_constants,
                    fuse_scalar_temporaries, inline_loop_calls,
                    merge_exit_guards, nodes, population_parity, power_of_two_products, reachable_functions, reflected_crc32,
                    sign_extension)
from h0_python import convert
from h0_rust_modules import load as load_rust, relink_standard
from h0_rv64 import compile_text, compile_unit
from h0_syntax import BYTE_RUN, MAX_REPEAT_LITERAL, H0Error, INTRINSICS, Node, Parser, SourceError, VERSION, pack, to_ir
from h0_tape import (COMPOUND, Tape, array_forms, compact_import_slots, element_fold_load, flatten,
                     flatten_section, has_return_table, number_forms, pack as pack_tape, pack_section_boundaries,
                     packed_word, tape_source)
from h0_thumb import compile_text as compile_thumb
from h0_thumb import compile_unit as compile_thumb_unit
from h0_tokens import ENCODINGS, optimize, token_scorer, tokenizer
from h0_x64 import compile_image, linux_import, windows_import, windows_only

__author__ = "Hyeonwoo Kim (kookmin20103324@gmail.com)"

ROOT = Path(__file__).resolve().parent
WORK = ROOT / ".work"
HOSTED_TARGETS = {
    "windows-x64": "x86_64-windows-gnu",
    "linux-x64": "x86_64-linux-musl",
}
WINDOWS_SYSTEM_LIBRARIES = frozenset({
    "KERNEL32.dll", "USER32.dll", "GDI32.dll", "COMDLG32.dll", "WS2_32.dll", "WINHTTP.dll",
})
WINDOWS_DYNAMIC_LOADERS = frozenset({"GetProcAddress", "LoadPackagedLibrary"})
local_dependencies = WORK / "python"
if local_dependencies.is_dir():
    sys.path.append(str(local_dependencies))


def compiler(command, *, cross=False):
    if command:
        path = shutil.which(command) or (str(Path(command).resolve()) if Path(command).is_file() else None)
        if not path:
            raise H0Error(f"compiler not found: {command}")
    else:
        zig_name = "zig.exe" if os.name == "nt" else "zig"
        bundled = sorted(WORK.glob(f"zig-*/{zig_name}"))
        native_cc = None if cross else shutil.which("clang") or shutil.which("gcc")
        path = (native_cc or shutil.which("zig")
                or (str(bundled[-1]) if bundled else None))
        if not path:
            if cross:
                raise H0Error("--target requires Zig; install it or supply --cc")
            raise H0Error("install Clang, GCC or Zig, or supply --cc")
    path = str(Path(path).absolute())
    if Path(path).stem.lower() == "zig":
        return [path, "cc"]
    if cross:
        raise H0Error("--target requires Zig")
    return [path]


def tool_env():
    WORK.mkdir(exist_ok=True)
    scratch = WORK / "tmp"
    scratch.mkdir(exist_ok=True)
    cache_suffix = "" if os.name == "nt" else f"-{sys.platform}"
    return dict(os.environ, TEMP=str(scratch), TMP=str(scratch), TMPDIR=str(scratch),
                XDG_CACHE_HOME=str(WORK / "cache"),
                ZIG_GLOBAL_CACHE_DIR=str(WORK / f"zig-cache{cache_suffix}"),
                ZIG_LOCAL_CACHE_DIR=str(WORK / f"zig-local{cache_suffix}"))


def build_gui_entry(command, source, staged, libraries, env, *, heap, isa_flags):
    command = [*command, "-target", HOSTED_TARGETS["windows-x64"]]
    unit = source.with_suffix(".o")
    flags = ["-std=c11", "-O3", "-DNDEBUG", "-DH0_LEAN", "-DH0_GUI_ENTRY", "-fno-stack-protector"]
    if heap:
        flags.append("-DH0_HEAP")
    flags.extend(isa_flags)
    settings = dict(cwd=source.parent, env=env, capture_output=True)
    if subprocess.run([*command, *flags, "-c", str(source), "-o", str(unit)], **settings).returncode:
        return False
    flags = ["-s", "-nostdlib", "-Wl,--subsystem,windows", "-Wl,--entry,nb_gui_entry"]
    result = subprocess.run([*command, *flags, str(unit), *libraries, "-lkernel32", "-o", str(staged)], **settings)
    return result.returncode == 0


def build(functions, output, *, cc=None, native=False, library=False, link=(), lean=False, backend="c",
          freestanding=False, exit_code=False, target=None, windows_gui=False, elf_interpreter=None,
          opt="speed", max_stack=None, no_alloc=False):
    functions = tuple(functions)
    if no_alloc:
        from h0_stack import check_no_alloc
        check_no_alloc(functions)
    if uses_mutex(functions) and (backend != "x64" or freestanding):
        raise H0Error("mutex operations require a hosted x64 build")
    functions = prepare_optional_host_calls(functions)
    if windows_gui and (backend != "x64" or library or freestanding or target == "linux-x64"):
        raise H0Error("--windows-gui requires a hosted x64 PE executable")
    if (backend != "x64" or freestanding or target == "linux-x64") and any(map(windows_only, functions)):
        raise H0Error("a Win32 binding requires a hosted x64 PE build")
    musl_loader = "/lib/ld-musl-x86_64.so.1"
    if (elf_interpreter is None and target == "linux-x64" and sys.platform == "linux"
            and uses_parallel_mutex(functions) and Path(musl_loader).is_file()):
        elf_interpreter = musl_loader
    if elf_interpreter is not None and (backend != "x64" or target != "linux-x64" or freestanding or library):
        raise H0Error("--elf-interpreter requires --backend x64 --target linux-x64")
    if (backend != "x64" or target != "linux-x64" or freestanding or library) and any(map(linux_import, functions)):
        raise H0Error("a Linux library import requires a hosted x64 ELF executable")
    gui = any(operation_name(fn) in GUI_OPERATIONS for fn in functions)
    if backend not in {"c", "x64"} and any(operation_name(fn) == FILE_REPLACE for fn in functions):
        raise H0Error("std/fs.replace requires a hosted x64 or C build")
    if gui and (backend != "c" or lean):
        raise H0Error("window operations in std/gui require the hosted C backend")
    if gui and target == "linux-x64":
        raise H0Error("build std/gui on Linux with the X11 development libraries installed and without --target")
    if gui and not (target == "windows-x64" or sys.platform in {"win32", "linux"}):
        raise H0Error("std/gui windows are supported on Windows and Linux (X11)")
    if not library and not any(fn.kind == "fn" and fn.args[0] == "main" for fn in functions):
        raise H0Error("an executable needs an unnamed Tape entry; use --library for exported functions")
    if not any(fn.kind == "fn" for fn in functions):
        raise H0Error("expected at least one function body")
    output = output.resolve()
    direct_linux = backend == "x64" and target == "linux-x64"
    if target is not None:
        if target not in HOSTED_TARGETS:
            raise H0Error(f"unknown hosted target: {target}")
        if direct_linux and freestanding:
            raise H0Error("the direct Linux x64 target requires a hosted build")
        if backend not in {"c", "x64"} or freestanding or lean or native:
            raise H0Error("--target requires the hosted C backend or the direct x64 backend without --freestanding, --lean or --native")
    if freestanding and (backend == "c" or library):
        raise H0Error("--freestanding requires a direct backend and a program entry")
    if exit_code and (library or freestanding or backend not in {"c", "x64"}):
        raise H0Error("--exit-code requires a hosted executable")
    if backend in {"x64", "rv64", "thumb"}:
        if freestanding:
            functions = reachable_functions(functions)
        if backend != "x64" and any(operation_name(fn) for fn in functions):
            raise H0Error("standard host modules require a hosted target")
        if link or lean:
            raise H0Error("--link and --lean require the C backend")
        if max_stack is not None:
            from h0_stack import analyze_stack, enforce_stack_budget
            enforce_stack_budget(analyze_stack(functions, backend=backend, opt=opt, freestanding=freestanding), max_stack)
        if backend == "rv64":
            program = compile_text(functions, opt=opt)[0] if freestanding else object_file(*compile_unit(functions, opt=opt))
        elif backend == "thumb":
            program = compile_thumb(functions, opt=opt)[0] if freestanding else thumb_object(*compile_thumb_unit(functions, opt=opt))
        else:
            program = compile_image(functions, output.name, library, freestanding, exit_code=exit_code,
                                    linux=direct_linux, windows_gui=windows_gui, elf_interpreter=elf_interpreter, opt=opt)
        with TemporaryDirectory(prefix=".h0-build-", dir=output.parent) as folder:
            staged = Path(folder) / output.name
            staged.write_bytes(program)
            if direct_linux:
                staged.chmod(0o755)
            staged.replace(output)
        return output
    command = compiler(cc, cross=target is not None)
    x64 = target is not None or platform.machine().lower() in {"amd64", "x86_64"}
    isa_flags = ["-march=native"] if native else []
    if not native and len(command) == 2 and x64:
        # Zig may select the host CPU for a local build without an explicit baseline.
        isa_flags.append("-march=x86_64")
    if lean and (not library or os.name != "nt" or platform.machine().lower() not in {"amd64", "x86_64"}
                 or len(command) != 2 or link or any(fn.kind == "extern" for fn in functions)):
        raise H0Error("--lean needs Zig on Windows x64, --library and a self-contained H0 unit")
    env = tool_env()
    windows = target == "windows-x64" if target is not None else os.name == "nt"
    gui_entry = (gui and windows and not library and not link and len(command) == 2
                 and (target == "windows-x64" or platform.machine().lower() in {"amd64", "x86_64"})
                 and not any(fn.kind == "extern" and operation_name(fn) not in GUI_OPERATIONS
                             for fn in functions)
                 and any(fn.kind == "fn" and fn.args[:2] == ("main", ()) for fn in functions))
    with TemporaryDirectory(prefix=".h0-build-", dir=output.parent) as folder:
        c_path = Path(folder) / "unit.c"
        staged = Path(folder) / output.name
        c_path.write_text(emit(functions, library, exit_code=exit_code), encoding="utf-8")
        flags = ["-std=c11", "-O3", "-DNDEBUG"]
        if target is not None:
            flags.extend(["-target", HOSTED_TARGETS[target]])
            if not library:
                flags.append("-s")
                if target == "linux-x64":
                    flags.append("-static")
        flags.extend(isa_flags)
        if library:
            flags.extend(["-shared"] if windows else ["-shared", "-fPIC"])
            if target is None and sys.platform == "darwin":
                flags[flags.index("-shared")] = "-dynamiclib"
        if lean:
            flags.extend(["-DH0_LEAN", "-s", "-nostdlib", "-Wl,--entry,h0_dll_entry"])
            if uses_ownership(functions):
                flags.extend(["-DH0_HEAP", "-lkernel32"])
        libraries = ["-lws2_32"] if windows and any(operation_name(fn) in TCP_OPERATIONS for fn in functions) else []
        if gui:
            libraries.extend(["-luser32", "-lgdi32"] if windows else ["-lX11"])
            if not library:
                if not target:
                    flags.append("-s")
                if windows:
                    flags.append("-Wl,--subsystem,windows")
        if not (gui_entry and build_gui_entry(command, c_path, staged, libraries, env,
                                             heap=uses_ownership(functions), isa_flags=isa_flags)):
            result = subprocess.run(command + flags + [str(c_path), *map(str, link), *libraries, "-o", str(staged)],
                                    cwd=folder, env=env, check=False)
            if result.returncode:
                raise H0Error(f"C compiler exited with status {result.returncode}")
        staged.replace(output)
    return output


def parse_file(path, inputs=None, *, imports=None, import_ordinals=False, source_paths=None):
    if path.is_dir():
        path = path / "main.h0"
    if inputs is not None:
        inputs.add(path.resolve())
    source = path.read_text(encoding="utf-8-sig")
    if tape_source(source):
        return load_tape(path, source, inputs, exports=imports, export_ordinals=import_ordinals,
                         entry_only=imports is not None, source_paths=source_paths)
    if source_paths is not None:
        source_paths.append(path.resolve())
    return Parser(source, path).parse()


def implicit_tape_entry(text):
    prefix, separator, sections = text.partition("\n\n") if text.startswith(">") else ("", "", text)
    body = sections[1:].lstrip(" \n")
    return prefix + separator + (body if body.startswith(".") else "." + body)


def tape_profiles(axes, *, focused):
    if not focused:
        return product(*axes)
    # Cover each spelling choice from both ends of the option space. Large
    # units can mix spellings section by section within the same call layout.
    profiles = {}
    for edge, other in ((0, -1), (-1, 0)):
        base = tuple(axis[edge] for axis in axes)
        profiles[base] = None
        for i, axis in enumerate(axes):
            if axis[edge] != axis[other]:
                profiles[base[:i] + (axis[other],) + base[i + 1:]] = None
    return iter(profiles)


def tape_options(functions, *, constants=True, private_calls=True, relative_calls=True, forward_calls=True,
                 word_literals=True, imports=None, ascii_only=False, implicit_entry=False, expand_folds=False,
                 section_groups=None, call_styles=None, choose_number=None, mask_layouts=None, choose_array=None,
                 emit_group=None):
    functions = tuple(functions)
    trees = {functions: False}
    if constants:
        trees[fold_constants(functions)] = False
    if private_calls:
        loop_calls = inline_loop_calls(functions, max_nodes=24)
        for tree in (reachable_functions(functions), compact_private_calls(functions), loop_calls,
                     fuse_scalar_temporaries(loop_calls)):
            trees.setdefault(tree, True)
            if constants:
                trees.setdefault(fold_constants(tree), True)
    if constants and emit_group is not None:
        # Keep a representative result from each transformation family.
        # The section search supplies spelling combinations within a layout.
        for tree, changed in tuple(trees.items()):
            arithmetic = power_of_two_products(tree)
            guards = merge_exit_guards(compact_boolean_tests(tree))
            selection = compact_return_selection(guards, direct_booleans=True)
            for variant in (arithmetic, bit_fields_as_shifts(arithmetic), guards, selection,
                            complement_predicates(tree), canonical_scalar_selections(selection),
                            compact_unsigned_ranges(tree), compact_prefix_copies(tree)):
                trees.setdefault(variant, changed)
    elif constants:
        for tree, changed in tuple(trees.items()):
            for arithmetic in dict.fromkeys((tree, power_of_two_products(tree))):
                trees.setdefault(arithmetic, changed)
                trees.setdefault(bit_fields_as_shifts(arithmetic), changed)
                predicates = compact_boolean_tests(arithmetic)
                for guards in dict.fromkeys((predicates, merge_exit_guards(predicates))):
                    trees.setdefault(guards, changed)
                    for direct in (True, False):
                        trees.setdefault(compact_return_selection(guards, direct_booleans=direct), changed)
        for tree, changed in tuple(trees.items()):
            for predicate in dict.fromkeys((tree, complement_predicates(tree))):
                trees.setdefault(predicate, changed)
                trees.setdefault(canonical_scalar_selections(predicate), changed)
                trees.setdefault(compact_unsigned_ranges(predicate), changed)
        for tree, changed in tuple(trees.items()):
            trees.setdefault(compact_prefix_copies(tree), changed)
    if constants:
        for tree, changed in tuple(trees.items()):
            trees.setdefault(compact_counted_guards(tree), changed)
    layouts = {(tree, False): changed for tree, changed in trees.items()}
    if relative_calls and private_calls:
        for tree in trees:
            ordered = adjacent_private_calls(tree)
            if ordered != tree:
                layouts.setdefault((ordered, True), True)
    variants = {}
    emitted_sections = {}
    section_ids = {}
    section_dependencies = {}
    numbered_imports = {name for name, (_, section) in (imports or {}).items()
                        if not ascii_only and isinstance(section, int)}
    for (tree, reordered), changed in layouts.items():
        group = {} if emit_group is not None or section_groups is not None and len(tree) > 1 else None
        entry = tree[0] if tree else None
        short_entry = (implicit_entry and (not expand_folds or len(tree) == 1)
                       and entry and entry.kind == "fn" and not entry.internal
                       and not (entry.owns_signature or entry.tagged_signature)
                       and entry.args[:2] == ("main", ()) and len(entry.args[2]) == 1
                       and entry.args[2][0].kind == "ret")
        bodies = [tuple(nodes(fn.args[2])) for fn in tree]
        ids = tuple(section_ids.setdefault(fn, len(section_ids)) for fn in tree)
        all_nodes = tuple(node for body in bodies for node in body)
        ordinals = {fn.args[0]: section for section, fn in enumerate(tree)}
        nearby = relative_calls and any(
            node.kind == "call" and node.args[0] in ordinals and abs(ordinals[node.args[0]] - section) <= 1
            for section, body in enumerate(bodies) for node in body
        )
        call_formats = (True,) if reordered else (False, True) if nearby else (False,)
        forwarding = forward_calls and any(node.kind == "call" and node.args[0] not in INTRINSICS
                                           and any(arg.kind == "var" for arg in node.args[1]) for node in all_nodes)
        extensions = (True, False) if any(node.kind == "call" and node.args[0] == "sar"
                                          and sign_extension(node.args[1]) for node in all_nodes) else (True,)
        forwarding_formats = (False, True) if forwarding else (False,)
        by_style = {}
        word_formats = (False, True) if word_literals and any(
            node.kind == "num" and packed_word(node.args[0]) for node in all_nodes) else (False,)
        number_spellings = {}
        if choose_number is not None:
            for value in dict.fromkeys(node.args[0] for node in all_nodes if node.kind == "num"):
                if spelling := choose_number(value):
                    number_spellings[value] = spelling
        number_formats = (False, True) if number_spellings else (False,)
        prefixable_masks = [
            node.args[1] for node in all_nodes
            if node.kind == "bin" and node.args[0] == "&" and node.args[1].kind != "num"
            and node.args[2].kind == "num" and node.args[2].args[0] in MASK_PREFIXES
        ] if mask_layouts is not None else []
        field_count = sum(node.kind == "bin" and node.args[0] == ">>" for node in prefixable_masks)
        parity_formats = (False, True) if any(map(population_parity, all_nodes)) else (False,)
        run_formats = (False, True) if any(
            node.kind == "bytes" and len(node.args[0]) <= 2 * MAX_REPEAT_LITERAL
            and BYTE_RUN.search(bytes.fromhex(node.args[0])) for node in all_nodes
        ) else (False,)
        effect_forms = (False, True) if any(
            node.kind == "do" and node.args[0].kind == "call"
            and (node.args[0].args[0] in ordinals or node.args[0].args[0] in numbered_imports)
            for node in all_nodes
        ) else (False,)
        collect_styles = call_styles is not None and any(len(forms) > 1 for forms in (
            call_formats, forwarding_formats, word_formats, run_formats, number_formats, effect_forms,
        ))
        toggles = (True, False)
        loops = [node.args for node in all_nodes if node.kind == "for"]
        accumulators = [end for _, end, steps in loops if len(steps) == 1 and steps[0].kind == "set"]
        element_fold = not expand_folds and any(
            end.kind in {"len", "array_len"} and len(steps) == 2 and steps[0].kind == "set"
            and element_fold_load(steps[0].args[2]) and steps[1].kind in {"set", "if"}
            for _, end, steps in loops)
        predicate = any(len(steps) in (1, 2) and steps[-1].kind == "if" for _, _, steps in loops)
        quota_scan = any(node.kind == "while" and node.args[0].kind == "num"
                         and len(node.args[1]) == 3 and node.args[1][-1].kind == "while" for node in all_nodes)
        can_inline = any(node.kind in {"if", "for", "while", "repeat", "split", "array_split", "record_edit"}
                         for node in all_nodes) or "main" in ordinals
        compounds = COMPOUND.values()
        can_update = any(node.kind == "set" and node.args[1] == "=" and node.args[2].kind == "bin"
                         and node.args[2].args[0] + "=" in compounds
                         and node.args[2].args[1].kind == "var" and node.args[2].args[1].args == (node.args[0],)
                         for node in all_nodes)
        dense_dispatch = not expand_folds and any(has_return_table(fn.args[2]) for fn in tree)
        folds = toggles if predicate or accumulators or element_fold or dense_dispatch else (True,)
        inlines = toggles if can_inline else (True,)
        updates_options = (False, True) if can_update else (False,)
        compact_fold = element_fold or dense_dispatch or bool(accumulators) and (
            not expand_folds or any(end.kind == "len" for end in accumulators))
        # A retained choice comes first in the old order. The skipped choices
        # would emit the same source with equal or worse tie-break priority.
        for fold in folds:
            compacts = toggles if quota_scan or fold and compact_fold else (True,)
            axes = (inlines, compacts, extensions, updates_options, call_formats, forwarding_formats,
                    word_formats, run_formats, number_formats, parity_formats, effect_forms)
            for inline, compact, extension, updates, relative, forward, words, runs, numbers, parity, effects in (
                    tape_profiles(axes, focused=emit_group is not None)):
                layout = dict(
                    fold=fold, inline=inline, compact_loops=compact, compact_folds=compact and not expand_folds,
                    compact_extensions=extension, compact_updates=updates, relative_calls=relative,
                    forward_calls=forward, compact_words=words, imports=imports, ascii_only=ascii_only,
                    compact_runs=runs, compact_parity=parity, number_spellings=number_spellings if numbers else None,
                    implicit_effects=effects, section_cache=(emitted_sections, ids, section_dependencies),
                    choose_array=choose_array,
                )
                text = pack_tape(tree, **layout)
                if emit_group is not None:
                    group.setdefault(text, changed or updates)
                    if short_entry:
                        group.setdefault(implicit_tape_entry(text), changed or updates)
                    continue
                # Layout groups keep references to the first emitted string.
                # Identical variants can recur across many option combinations.
                text, _ = variants.setdefault(text, (text, changed or updates))
                if prefixable_masks and text not in mask_layouts:
                    mask_layouts[text] = partial(pack_tape, tree, **layout, prefix_masks=True), field_count
                if collect_styles:
                    style = fold, inline, compact, extension, updates, parity
                    by_style.setdefault(style, {}).setdefault(text, None)
                if group is not None:
                    group.setdefault(text, changed or updates)
                if short_entry:
                    short = implicit_tape_entry(text)
                    short, _ = variants.setdefault(short, (short, changed or updates))
                    if prefixable_masks and short not in mask_layouts:
                        repack, fields = mask_layouts[text]
                        mask_layouts[short] = (lambda repack=repack: implicit_tape_entry(repack())), fields
                    if collect_styles:
                        by_style.setdefault((*style, "implicit"), {}).setdefault(short, None)
                    if group is not None:
                        group.setdefault(short, changed or updates)
        if emit_group is not None:
            emit_group(group)
        elif group is not None and len(group) > 1:
            section_groups.append(group)
        if collect_styles:
            for texts in by_style.values():
                if len(texts) > 1:
                    call_styles.append(tuple(texts))
    return dict(variants.values())


def tape_variants(functions, *, constants=True, private_calls=True):
    return tuple(tape_options(functions, constants=constants, private_calls=private_calls))


def format_source(functions, format, encoding=None, *, ascii_only=False, imports=None, flat=None,
                  expand_folds=False):
    if format == "classic":
        if flat:
            raise H0Error("--flat requires Tape output")
        return pack(optimize(functions, encoding) if encoding else functions) + "\n"
    flat = flat is not False
    if not encoding:
        source = pack_tape(functions, imports=imports, ascii_only=ascii_only, implicit_effects=True)
        if not ascii_only:
            source = compact_host_headers(source)
        return flatten(source) if flat else source
    if imports is None:
        functions = prepare_optional_host_calls(functions, imported_only=True)
    tok = tokenizer(encoding)
    measure = token_scorer(tok)
    cached_section = lru_cache(maxsize=512)(flatten_section)

    def render(source):
        return flatten(source, render_section=cached_section) if flat else source

    spell = glyph_packer(tok, render=render, measure=measure)
    aliases = {} if ascii_only else {
        text: glyph for glyph, text in GLYPHS.items()
        if (text.isascii() and text.isdecimal()) or glyph in NUMBER_GLYPHS
    }

    @lru_cache(maxsize=512)
    def choose_number(value):
        forms = tuple(number_forms(value))
        if not forms:
            return None

        def cost(spelling):
            if spelling.startswith(("+", "-", "~")):
                return measure(spelling) if ascii_only else measure(greedy_pack(spelling, measure, INLINE_GLYPHS))
            prefix, suffix = (spelling[:2], spelling[2:]) if spelling.startswith("\\") else (spelling, "")
            if glyph := aliases.get(prefix):
                return min(measure(spelling), measure(glyph + suffix))
            return measure(spelling)

        best = min(forms, key=cost)
        baseline = cost(str(value))
        if word := packed_word(value):
            baseline = min(baseline, cost(word))
        return best if cost(best) < baseline else None

    @lru_cache(maxsize=512)
    def choose_array(element, payload):
        def cost(text):
            return measure(text if ascii_only else greedy_pack(text, measure, INLINE_GLYPHS))

        return min(array_forms(element, payload, ascii_only=ascii_only), key=cost)

    def rank(item):
        tokens, size = measure(item[0])
        return tokens, item[1], size

    def finish(text):
        if not ascii_only:
            text = refine_glyphs(text, measure, flatten_section if flat else None)
        return compact_dense_bytes(text, measure)

    if len(functions) >= 64:
        plain = pack_tape(functions, imports=imports, ascii_only=ascii_only, implicit_effects=True)
        best = (render(plain if ascii_only else compact_host_headers(plain)), False)
        separator = "\n" if flat else "\n\n"

        @lru_cache(maxsize=4096)
        def packed_section(section):
            if not ascii_only:
                section = greedy_pack(section, lambda text: measure(render(text)))
            return render(section)

        def emit_group(group):
            nonlocal best
            layouts = {}
            for source, changed in group.items():
                sections = source.split("\n\n")
                imports_text = sections.pop(0) if source.startswith(">") else ""
                # A slot is meaningful only for the import order it came from.
                winners = layouts.setdefault(imports_text, [None] * len(sections))
                for i, section in enumerate(sections):
                    text = packed_section(section)
                    cost = rank((text + (separator if i + 1 < len(sections) else ""), changed))
                    if winners[i] is None or cost < winners[i][0]:
                        winners[i] = cost, text
            for imports_text, winners in layouts.items():
                parts = ([imports_text] if imports_text else []) + [text for _, text in winners]
                candidate = separator.join(parts), any(cost[1] for cost, _ in winners)
                if rank(candidate) < rank(best):
                    best = candidate

        tape_options(functions, imports=imports, ascii_only=ascii_only, implicit_entry=True,
                     expand_folds=expand_folds, choose_number=choose_number, choose_array=choose_array,
                     emit_group=emit_group)
        result = finish(best[0] if ascii_only else compact_byte_fragments(best[0], measure))
        return compact_import_slots(result, measure, flat=flat) if not ascii_only and imports else result

    groups = [] if flat else None
    call_styles = []
    mask_layouts = None if ascii_only else {}
    options = tape_options(functions, imports=imports, ascii_only=ascii_only, implicit_entry=True,
                           expand_folds=expand_folds, section_groups=groups, call_styles=call_styles,
                           choose_number=choose_number, mask_layouts=mask_layouts, choose_array=choose_array)
    variants = ((source, (render(source if ascii_only else spell(source)), changed))
                for source, changed in options.items())

    rendered = dict(variants) if groups else None
    best_mask_layout = None
    best_field_layout = None

    def rank_layout(entry):
        nonlocal best_mask_layout, best_field_layout
        source, item = entry
        cost = rank(item)
        if mask_layouts and source in mask_layouts:
            if best_mask_layout is None or cost < best_mask_layout[0]:
                best_mask_layout = cost, source
            _, fields = mask_layouts[source]
            field_cost = -fields, cost
            if fields and (best_field_layout is None or field_cost < best_field_layout[0]):
                best_field_layout = field_cost, source
        return cost

    winner, best = min(rendered.items() if groups else variants, key=rank_layout)
    for group in groups or ():
        # All candidates in a group share the same ordinal layout and signatures.
        # Keep the import prefix with the first section for BPE scoring.
        layouts = {}
        for source, changed in group.items():
            text = rendered[source][0]
            lines = text.split("\n")
            first = next(i for i, line in enumerate(lines) if not line.startswith(">"))
            sections = layouts.setdefault(tuple(lines[:first]), {})
            parts = ["\n".join(lines[:first + 1]), *lines[first + 1:]]
            for i, part in enumerate(parts):
                cost = rank((part + ("\n" if i + 1 < len(parts) else ""), changed))
                if i not in sections or cost < sections[i][0]:
                    sections[i] = cost, part
        for sections in layouts.values():
            text = "\n".join(part for _, part in sections.values())
            mixed = text, any(cost[1] for cost, _ in sections.values())
            if rank(mixed) < rank(best):
                best = mixed

    @lru_cache(maxsize=2048)
    def line_cost(line):
        def score(candidate):
            return measure(" " + cached_section(candidate) + " " if flat else candidate + "\n")

        local = line if ascii_only else greedy_pack(line, score, INLINE_GLYPHS)
        return score(local)

    # Mix local call and literal spellings between otherwise identical emissions.
    # Their section order, instruction boundaries and import slots agree.
    best = finish(best[0]), best[1]
    seen = set()
    for styles in call_styles:
        if winner not in styles:
            continue
        layouts = tuple(source.split("\n") for source in styles)
        if any(len(lines) != len(layouts[0]) for lines in layouts):
            continue
        mixed_source = "\n".join(lines[0] if len(set(lines)) == 1 else min(lines, key=line_cost)
                                 for lines in zip(*layouts))
        if mixed_source in options or mixed_source in seen:
            continue
        seen.add(mixed_source)
        mixed = finish(render(mixed_source if ascii_only else spell(mixed_source))), options[winner]
        if rank(mixed) < rank(best):
            best = mixed
    # Compare the cheapest ordinary mask layout and the layout with the most
    # extractable fields. Ordinary packing can replace a field with two shifts.
    for source in dict.fromkeys(choice[1] for choice in (best_mask_layout, best_field_layout) if choice):
        repack, _ = mask_layouts[source]
        masked = finish(render(spell(repack()))), options[source]
        if rank(masked) < rank(best):
            best = masked
    if not ascii_only and imports:
        return compact_import_slots(best[0], measure, flat=flat)
    return best[0]


def factor_standard_crc32(functions, imports, *, ordinals):
    matches = {fn.args[0] for fn in functions if reflected_crc32(fn) == 0xedb88320}
    if not matches:
        return None
    export = next(index for index, name in STANDARD_ABI["bytes"].items() if name == "crc32") if ordinals else "crc32"
    binding = ("std/bytes", export)
    symbols = dict(imports or ())
    symbol = next((name for name, target in symbols.items() if target == binding), None)
    if symbol is None:
        occupied = symbols.keys() | INTRINSICS.keys() | {fn.args[0] for fn in functions}
        symbol = internal_symbol(("std", "bytes", "crc32"), occupied)
        symbols[symbol] = binding
    rewritten = []
    for fn in functions:
        name, params, _ = fn.args
        if name in matches:
            args = tuple(Node("var", (param,), fn.pos) for param in params)
            if len(args) == 1:
                args += (Node("num", (0,), fn.pos),)
            call = Node("call", (symbol, args), fn.pos)
            fn = replace(fn, args=(name, params, (Node("ret", (call,), fn.pos),)))
        rewritten.append(fn)
    return tuple(rewritten), symbols


def check_diagnostics(error, source):
    diagnostic = {"path": str(source), "message": str(error)}
    if isinstance(error, SourceError):
        line, column = error.location
        diagnostic.update(path=str(error.path), line=line, column=column, message=error.message)
        if error.code is not None:
            diagnostic["code"] = error.code
        if error.edit is not None:
            start, end, text = error.edit
            diagnostic["edit"] = {"start": start, "end": end, "text": text}
    elif isinstance(error, OSError) and error.filename is not None:
        diagnostic["path"] = os.fsdecode(error.filename)
    print(json.dumps([diagnostic], ensure_ascii=False, separators=(",", ":")))


def bundle_agent_project(source, output, encoding, full):
    from h0_agent import agent_files, write_files

    if output.exists() or output.is_symlink():
        raise H0Error("bundle output directory already exists")
    entry = (source / "main.h0" if source.is_dir() else source).resolve()
    files = agent_files(entry, "min-input", encoding, full, parse_file=parse_file,
                        format_source=format_source, work=WORK, reference=ROOT / "AGENTS.md")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="h0-bundle-", dir=output.parent) as directory:
        staging = Path(directory) / "project"
        write_files(staging, files)
        if to_ir(parse_file(staging / entry.name)) != to_ir(parse_file(entry)):
            raise H0Error("bundle changed the linked program")
        if output.exists() or output.is_symlink():
            raise H0Error("bundle output directory already exists")
        staging.rename(output)


def check_native_bindings(functions):
    for fn in functions:
        if linux_import(fn):
            raise H0Error(f"native builds cannot link the Linux shared-library binding {fn.args[0]!r}")
        if binding := windows_import(fn):
            library, symbol = binding
            if library not in WINDOWS_SYSTEM_LIBRARIES:
                raise H0Error(f"native builds only support Windows system DLL bindings, got {fn.args[0]!r}")
            if symbol.startswith("LoadLibrary") or symbol in WINDOWS_DYNAMIC_LOADERS:
                raise H0Error(f"native builds cannot load external libraries at runtime: {fn.args[0]!r}")


def cli(argv=None):
    author_line = f"Author : {__author__}"
    parser = argparse.ArgumentParser(
        prog="h0", formatter_class=argparse.RawDescriptionHelpFormatter, epilog=author_line
    )
    parser.add_argument("--version", action="version", version=f"H0 {VERSION}\n{author_line}")
    commands = parser.add_subparsers(dest="command", required=True)
    tape_writers = {"pack", "from-py", "from-rs", "from-ir"}

    for name in ("check", "guide", "bundle", "pack", "ir", "from-ir", "emit-c", "from-py", "from-rs", "to-py", "to-rs",
                 "build", "run", "stack", "mir"):
        command = commands.add_parser(name)
        if name == "guide":
            command.add_argument("source", type=Path, nargs="?")
        else:
            command.add_argument("source", type=Path)
        if name == "check":
            command.add_argument("--json", action="store_true", help="write diagnostics as a JSON array")
            command.add_argument("--no-alloc", action="store_true", help="statically prove zero heap allocations")
            command.add_argument("--max-stack", type=int, help="enforce static worst-case stack budget in bytes")
            command.add_argument("--backend", choices=("x64", "rv64", "thumb"), default="thumb")
            command.add_argument("--opt", choices=("speed", "size"), default="speed")
        if name == "stack":
            command.add_argument("--backend", choices=("thumb", "rv64", "x64"), default="thumb")
            command.add_argument("--opt", choices=("speed", "size"), default="speed")
            command.add_argument("--max-stack", type=int, help="fail if worst-case stack exceeds this byte budget")
            command.add_argument("--no-alloc", action="store_true", help="fail if any reachable function allocates heap memory")
            command.add_argument("--json", action="store_true", help="emit machine-readable JSON stack/size report")
        if name == "mir":
            command.add_argument("--opt", action="store_true", help="run SCCP/GVN/BCE/LICM/DCE SSA passes")
            command.add_argument("--regalloc", choices=("thumb", "rv64c", "rv32c", "x64"),
                                 help="run compressed-ISA-first Linear-Scan register allocation")
            command.add_argument("--emit-rv32", type=Path, help="emit direct RV32IMC machine code for the first function")
            command.add_argument("--json", action="store_true", help="emit MIR and allocation stats as JSON")
        if name in {"guide", "pack", "ir", "from-ir", "emit-c", "from-py", "from-rs", "to-py", "to-rs", "build"}:
            command.add_argument("-o", "--output", type=Path, required=name == "build")
        if name == "bundle":
            command.add_argument("-o", "--output", type=Path, required=True, help="new directory for Tape sources and AGENTS.md")
            command.add_argument("--tokens", choices=ENCODINGS, default="o200k_base")
            command.add_argument("--full", action="store_true", help="include the full authoring reference")
        if name == "guide":
            mode = command.add_mutually_exclusive_group()
            mode.add_argument("--full", action="store_true", help="include every reference section")
            mode.add_argument("--author", action="store_true", help="write the core authoring guide without a source file")
            command.add_argument("--tokens", choices=ENCODINGS, help="minimize the source glyph glossary by measured BPE cost")
        if name in tape_writers:
            command.add_argument("--tokens", choices=ENCODINGS)
            command.add_argument("--ascii", action="store_true")
            command.add_argument("--tier1", action="store_true",
                                 help="emit Canonical Core Tape using only Tier-1 immutable Hangul glyphs")
            command.add_argument("--expand-folds", action="store_true",
                                 help="write general accumulations as loops or scalar expressions for older compilers")
            layout = command.add_mutually_exclusive_group()
            layout.add_argument("--flat", action="store_true", default=None,
                                help="write one physical line per Tape section")
            layout.add_argument("--multiline", dest="flat", action="store_false",
                                help="write one physical line per Tape instruction")
            layout.add_argument("--one-line", action="store_true", help="join all Tape sections with ;;")
            if name != "from-py":
                modules = command.add_mutually_exclusive_group()
                modules.add_argument("--ordinals", action="store_true", default=True,
                                     help="number bundled Tape imports and calls (default)")
                modules.add_argument("--names", dest="ordinals", action="store_false",
                                     help="spell bundled Tape imports and calls by name")
                modules.add_argument("--linked", action="store_true",
                                     help="embed bundled module functions and remove unused host bindings")
            command.add_argument("--format", choices=("tape", "classic"), default="tape")
        if name == "from-rs":
            command.add_argument("--package")
            command.add_argument("--cargo")
        if name == "pack":
            command.add_argument("--keep-imports", action="store_true",
                                 help="pack the entry while keeping its project imports")
        if name in {"build", "emit-c"}:
            command.add_argument("--library", action="store_true")
        if name == "build":
            command.add_argument("--lean", action="store_true")
            command.add_argument("--freestanding", action="store_true")
            command.add_argument("--opt", choices=("speed", "size"), default="speed",
                                 help="optimize native codegen for speed (default) or minimal Flash size")
            command.add_argument("--max-stack", type=int,
                                 help="statically enforce maximum worst-case stack usage in bytes")
            command.add_argument("--no-alloc", action="store_true",
                                 help="statically prove zero heap allocations across reachable functions")
            command.add_argument("--windows-gui", action="store_true",
                                 help="emit a direct Windows GUI executable without a console")
            command.add_argument("--elf-interpreter", help="override the Linux dynamic loader path")
            command.add_argument("--target", choices=HOSTED_TARGETS,
                                 help="select a hosted Windows PE or Linux ELF target")
        if name == "to-rs":
            command.add_argument("--executable", action="store_true", help="emit a Rust main with H0 argument parsing")
        if name in {"build", "run", "emit-c", "to-rs"}:
            command.add_argument("--exit-code", action="store_true",
                                 help="use the H0 entry result as process status")
        if name in {"build", "run"}:
            command.add_argument("--cc", default=os.environ.get("H0_CC"))
            command.add_argument("--backend", choices=("x64", "rv64", "thumb"), default="x64")
            command.add_argument("--native", action="store_true", help=argparse.SUPPRESS)
            command.add_argument("--link", action="append", type=Path, default=[])
        if name == "run":
            command.add_argument("args", nargs="*")

    options = parser.parse_args(argv)
    try:
        name = options.command
        output = getattr(options, "output", None)
        if name == "bundle":
            bundle_agent_project(options.source, output, options.tokens, options.full)
            return 0
        if name == "guide" and options.author:
            from h0_guide import render_author_guide

            if options.source is not None or options.tokens is not None:
                raise H0Error("--author generates a source-independent guide")
            reference = ROOT / "AGENTS.md"
            if output and output.resolve() == reference:
                raise H0Error("output path equals the guide reference")
            data = render_author_guide(reference.read_text(encoding="utf-8"))
            if output:
                output.write_text(data, encoding="utf-8", newline="\n")
            else:
                sys.stdout.write(data)
            return 0
        if name == "guide" and options.source is None:
            raise H0Error("guide needs a source file or --author")
        imports = None
        if name == "pack" and options.keep_imports:
            if options.linked or options.format != "tape":
                raise H0Error("--keep-imports requires Tape output with imports")
            imports = {}
        inputs = set()
        if output and output.resolve() == options.source.resolve():
            raise H0Error("output path equals the input path")
        importers = {"from-py": convert, "from-ir": read_ir}
        if name == "from-rs":
            functions = load_rust(options.source, inputs, package=options.package, cargo=options.cargo,
                                  environment=tool_env())
            if output and output.resolve() in inputs:
                raise H0Error("output path equals a Rust crate input path")
        elif name in importers:
            importer = importers[name]
            data = importer(options.source.read_text(encoding="utf-8-sig"), options.source)
            functions = Parser(data, options.source).parse()
        else:
            source_paths = [] if name == "guide" else None
            functions = parse_file(options.source, inputs, imports=imports,
                                   import_ordinals=imports is not None and options.ordinals, source_paths=source_paths)
            if output and output.resolve() in inputs:
                raise H0Error("output path equals a linked input path")
            if name == "check":
                if options.no_alloc:
                    from h0_stack import check_no_alloc
                    check_no_alloc(functions)
                if options.max_stack is not None:
                    from h0_stack import analyze_stack, enforce_stack_budget
                    enforce_stack_budget(analyze_stack(functions, backend=options.backend, opt=options.opt), options.max_stack)
                if options.json:
                    print("[]")
                return 0
            if name == "stack":
                from h0_stack import analyze_stack, check_no_alloc, enforce_stack_budget, format_stack_report
                if options.no_alloc:
                    check_no_alloc(functions)
                report = analyze_stack(functions, backend=options.backend, opt=options.opt)
                if options.max_stack is not None:
                    enforce_stack_budget(report, options.max_stack)
                if options.json:
                    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
                else:
                    sys.stdout.write(format_stack_report(report))
                return 0
            if name == "mir":
                from h0_mir import emit_mir_riscv, linear_scan_allocate, lower_to_mir, optimize_mir
                mir_fns = []
                for fn in functions:
                    if fn.kind != "fn":
                        continue
                    m = lower_to_mir(fn)
                    if options.opt:
                        optimize_mir(m)
                    alloc = linear_scan_allocate(m, target=options.regalloc) if options.regalloc else None
                    mir_fns.append((m, alloc))
                if options.emit_rv32:
                    if not mir_fns:
                        raise H0Error("no functions to emit")
                    raw_rv32, _ = emit_mir_riscv(mir_fns[0][0], xlen=32)
                    options.emit_rv32.write_bytes(raw_rv32)
                if options.json:
                    payload = [
                        {"mir": m.to_dict(), **({"regalloc": a.to_dict()} if a else {})}
                        for m, a in mir_fns
                    ]
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    for m, a in mir_fns:
                        sys.stdout.write(m.format() + "\n")
                        if m.stats:
                            sys.stdout.write(f"  ; opt stats: {m.stats}\n")
                        if a:
                            sys.stdout.write(
                                f"  ; regalloc ({a.target}): compressed={a.compressed_ratio:.0%} "
                                f"({a.tier1_count} tier1, {a.tier2_count} tier2, {a.spill_slots} spills)\n"
                            )
                return 0
            if name == "guide":
                from h0_guide import render_guide

                reference = ROOT / "AGENTS.md"
                if output and output.resolve() == reference:
                    raise H0Error("output path equals the guide reference")
                encode = tokenizer(options.tokens).encode_ordinary if options.tokens else None
                data = render_guide(reference.read_text(encoding="utf-8"), functions, source_paths, full=options.full, encode=encode)
            if name == "ir":
                version = version_of(functions)
                data = json.dumps({"version": version, "functions": to_ir(functions)}, separators=(",", ":")) + "\n"
            if name == "emit-c":
                if options.exit_code and options.library:
                    raise H0Error("--exit-code requires an executable")
                data = emit(functions, options.library, exit_code=options.exit_code)
            if name == "to-py":
                data = export(functions, "py")
            if name == "to-rs":
                data = export(functions, "rs", executable=options.executable, exit_code=options.exit_code)
            if name in {"build", "run"}:
                elf_interpreter = getattr(options, "elf_interpreter", None)
                if options.link or (elf_interpreter is not None and
                        (elf_interpreter != "/lib/ld-musl-x86_64.so.1" or not uses_parallel_mutex(functions))):
                    raise H0Error("native builds cannot link external libraries or use a dynamic loader")
                check_native_bindings(functions)
                settings = dict(backend=options.backend, exit_code=options.exit_code)
                if name == "build":
                    target = options.target
                    if sys.platform == "linux" and options.backend == "x64" and target is None and not options.freestanding:
                        target = "linux-x64"
                    build(functions, output, library=options.library, lean=options.lean,
                          freestanding=options.freestanding, target=target, windows_gui=options.windows_gui,
                          elf_interpreter=elf_interpreter, opt=options.opt,
                          max_stack=options.max_stack, no_alloc=options.no_alloc, **settings)
                    return 0
                if options.backend in {"rv64", "thumb"}:
                    raise H0Error("embedded backends emit a firmware object or raw code via build")
                if options.backend == "x64":
                    if sys.platform not in {"win32", "linux"} or platform.machine().lower() not in {"amd64", "x86_64"}:
                        raise H0Error("running a direct x64 executable requires Windows or Linux x64")
                    if sys.platform == "linux":
                        settings["target"] = "linux-x64"
                tool_env()
                with TemporaryDirectory(prefix="run-", dir=WORK) as folder:
                    executable = Path(folder) / ("main.exe" if os.name == "nt" else "main")
                    build(functions, executable, **settings)
                    return subprocess.run([str(executable), *options.args], env=tool_env()).returncode
        if name in tape_writers:
            if options.one_line and options.format != "tape":
                raise H0Error("--one-line requires Tape output")
            if name != "from-py" and imports is None:
                if options.linked:
                    functions = reachable_functions(functions)
                    calls = {node.args[0] for fn in functions for node in nodes(fn.args[2]) if node.kind == "call"}
                    functions = tuple(fn for fn in functions if not operation_name(fn) or fn.args[0] in calls)
                elif options.format == "tape":
                    functions, imports = relink_standard(functions, ordinals=options.ordinals)
            encoder = tokenizer(options.tokens) if options.tokens else None
            measure = token_scorer(encoder) if encoder and options.format == "tape" and options.flat is None else None

            def render_unit(unit, module_imports):
                text = format_source(unit, options.format, options.tokens, ascii_only=options.ascii,
                                     imports=module_imports, flat=options.flat, expand_folds=options.expand_folds)
                if options.one_line:
                    return pack_section_boundaries(text)
                return pack_section_boundaries(text, measure) if measure else text

            data = render_unit(functions, imports)
            if name in {"pack", "from-rs"} and options.format == "tape" and options.tokens and not options.linked:
                if factored := factor_standard_crc32(functions, imports, ordinals=options.ordinals):
                    unit, module_imports = factored
                    candidate = render_unit(unit, module_imports)
                    encode = encoder.encode_ordinary
                    if len(encode(candidate)) < len(encode(data)):
                        data = candidate
            if options.tier1 and options.format == "tape":
                from h0_tier1 import pack_tier1
                data = pack_tier1(data)
            if output and name == "pack" and options.keep_imports:
                source = options.source.resolve()
                root = (source / "main.h0").resolve().parent if source.is_dir() else source.parent
                if options.format == "tape" and output.resolve().parent != root:
                    if any(target not in STANDARD_MODULES for target, _ in Tape(data, output).imports):
                        raise H0Error("--keep-imports output must share the input directory for project imports")
        if output:
            output.write_text(data, encoding="utf-8", newline="\n")
        else:
            sys.stdout.write(data)
        return 0
    except (H0Error, OSError, ValueError, SyntaxError, RecursionError) as exc:
        if name == "check" and options.json:
            check_diagnostics(exc, options.source)
        else:
            print(f"h0: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(cli())
