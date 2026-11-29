"""Static embedded resource proofs: worst-case stack budget and zero-allocation checks."""
from dataclasses import dataclass

from h0_opt import nodes, reachable_functions
from h0_syntax import (ALLOCATIONS, ARRAY_EDITS, ARRAY_SPLICE_COPY, H0Error, OWNED_TYPES,
                       STRING_OPERATIONS, VECTOR_CALLS, owned_record)

HEAP_CALLS = (
    {"string_copy", "string_join", ARRAY_SPLICE_COPY}
    | ARRAY_EDITS.keys()
    | (VECTOR_CALLS.keys() - {"vector_truncate"})
)


@dataclass(frozen=True)
class FunctionStack:
    name: str
    code_bytes: int
    frame_bytes: int
    helper_bytes: int
    callees: tuple
    worst_bytes: int | None
    worst_path: tuple
    cycle: tuple | None
    exported: bool


@dataclass(frozen=True)
class StackReport:
    backend: str
    opt: str
    total_code_bytes: int
    uses_alloc: bool
    entries: tuple
    functions: dict
    worst_entry: str | None
    worst_bytes: int | None
    worst_path: tuple
    unbounded_cycles: tuple

    def to_dict(self):
        return {
            "backend": self.backend,
            "opt": self.opt,
            "total_code_bytes": self.total_code_bytes,
            "uses_alloc": self.uses_alloc,
            "entries": list(self.entries),
            "worst_entry": self.worst_entry,
            "worst_stack_bytes": self.worst_bytes,
            "worst_call_path": list(self.worst_path),
            "unbounded_cycles": [list(cycle) for cycle in self.unbounded_cycles],
            "functions": {
                name: {
                    "code_bytes": info.code_bytes,
                    "frame_bytes": info.frame_bytes,
                    "helper_bytes": info.helper_bytes,
                    "callees": list(info.callees),
                    "worst_stack_bytes": info.worst_bytes,
                    "worst_call_path": list(info.worst_path),
                    "cycle": list(info.cycle) if info.cycle else None,
                    "exported": info.exported,
                }
                for name, info in self.functions.items()
            },
        }


def find_allocations(functions):
    """Return a list of (function_name, reason) for every heap-allocating construct."""
    offenders = []
    for fn in reachable_functions(tuple(functions)):
        name = fn.args[0]
        if fn.owns_signature or fn.owner_params or fn.owner_result:
            offenders.append((name, "owning buffer signature"))
            continue
        if any(ty in OWNED_TYPES or owned_record(ty) for _, ty in fn.tag_params):
            offenders.append((name, "owned typed parameter"))
            continue
        if fn.tag_result and (fn.tag_result in OWNED_TYPES or owned_record(fn.tag_result)):
            offenders.append((name, f"owned return type {fn.tag_result!r}"))
            continue
        if fn.kind != "fn":
            continue
        for node in nodes(fn.args[2]):
            if node.kind in ALLOCATIONS or node.kind == "realloc_vector":
                offenders.append((name, f"heap allocation node {node.kind!r}"))
                break
            if node.kind == "call" and node.args[0] in HEAP_CALLS:
                offenders.append((name, f"allocating intrinsic {node.args[0]!r}"))
                break
    return offenders


def check_no_alloc(functions):
    """Statically prove zero heap allocations across all reachable functions."""
    offenders = find_allocations(functions)
    if offenders:
        summary = ", ".join(f"{name} ({reason})" for name, reason in offenders[:4])
        more = f" (+{len(offenders) - 4} more)" if len(offenders) > 4 else ""
        raise H0Error(f"--no-alloc violated: {summary}{more}")


def build_report(backend, opt, meta, uses_alloc):
    frames = meta["frames"]
    sizes = meta["sizes"]
    helpers = meta["helpers"]
    callees_map = meta["callees"]
    exported = set(meta["exported"])
    total_code = meta["total_code_bytes"]
    all_names = tuple(frames.keys())

    # Detect cycles and compute exact worst-case stack via memoized DFS.
    memo = {}
    visiting = {}
    cycles = []
    seen_cycles = set()

    def solve(name, stack_trace):
        if name in memo:
            return memo[name]
        if name in visiting:
            cycle = tuple(stack_trace[visiting[name]:]) + (name,)
            key = frozenset(cycle)
            if key not in seen_cycles:
                seen_cycles.add(key)
                cycles.append(cycle)
            return None, (), cycle
        visiting[name] = len(stack_trace)
        stack_trace.append(name)

        own = frames.get(name, 0)
        helper = helpers.get(name, 0)
        best_child = helper
        best_path = ()
        found_cycle = None

        for callee in callees_map.get(name, ()):
            if callee not in frames:
                continue
            child_bytes, child_path, child_cycle = solve(callee, stack_trace)
            if child_cycle is not None:
                found_cycle = child_cycle
                break
            if child_bytes > best_child:
                best_child = child_bytes
                best_path = child_path

        stack_trace.pop()
        del visiting[name]

        if found_cycle is not None:
            result = (None, (), found_cycle)
        else:
            result = (own + best_child, (name, *best_path), None)
        memo[name] = result
        return result

    func_infos = {}
    for name in all_names:
        worst_bytes, worst_path, cycle = solve(name, [])
        func_infos[name] = FunctionStack(
            name=name,
            code_bytes=sizes.get(name, 0),
            frame_bytes=frames.get(name, 0),
            helper_bytes=helpers.get(name, 0),
            callees=tuple(callees_map.get(name, ())),
            worst_bytes=worst_bytes,
            worst_path=worst_path,
            cycle=cycle,
            exported=name in exported,
        )

    entries = tuple(name for name in all_names if name in exported) or all_names
    worst_entry = None
    worst_bytes = 0
    worst_path = ()
    for name in entries:
        info = func_infos[name]
        if info.worst_bytes is None:
            worst_entry = name
            worst_bytes = None
            worst_path = info.cycle or (name,)
            break
        if info.worst_bytes >= worst_bytes:
            worst_entry = name
            worst_bytes = info.worst_bytes
            worst_path = info.worst_path

    return StackReport(
        backend=backend,
        opt=opt,
        total_code_bytes=total_code,
        uses_alloc=uses_alloc,
        entries=entries,
        functions=func_infos,
        worst_entry=worst_entry,
        worst_bytes=worst_bytes,
        worst_path=worst_path,
        unbounded_cycles=tuple(cycles),
    )


def analyze_stack(functions, backend="thumb", opt="speed", *, freestanding=False):
    """Compile with exact frame instrumentation and compute static worst-case stack depth."""
    functions = tuple(functions)
    uses_alloc = bool(find_allocations(functions))
    meta = {}
    if backend == "thumb":
        from h0_thumb import compile_unit
        compile_unit(functions, opt=opt, stats=meta)
    elif backend == "rv64":
        from h0_rv64 import compile_unit
        compile_unit(functions, opt=opt, stats=meta)
    elif backend == "x64":
        from h0_x64 import compile_image
        has_main = any(fn.kind == "fn" and fn.args[0] == "main" for fn in functions)
        compile_image(functions, "stack-check.bin", library=not has_main, freestanding=freestanding and has_main,
                      opt=opt, stats=meta)
    else:
        raise H0Error(f"unsupported backend for stack analysis: {backend!r}")
    return build_report(backend, opt, meta, uses_alloc)


def enforce_stack_budget(report, max_stack):
    """Raise H0Error if any entry exceeds max_stack bytes or reaches unbounded recursion."""
    if max_stack < 0:
        raise H0Error("--max-stack must be a non-negative integer")
    if report.worst_bytes is None:
        cycle_text = " -> ".join(report.worst_path)
        raise H0Error(f"static stack bound violated ({report.backend}): unbounded recursion cycle {cycle_text}")
    if report.worst_bytes > max_stack:
        chain = " -> ".join(
            f"{fn}({report.functions[fn].frame_bytes}B)" for fn in report.worst_path if fn in report.functions
        )
        raise H0Error(
            f"static stack budget exceeded ({report.backend}): {report.worst_entry} requires "
            f"{report.worst_bytes} bytes (limit {max_stack}); path: {chain}"
        )


def format_stack_report(report):
    lines = [
        f"H0 Static Stack & Size Report (backend={report.backend}, opt={report.opt})",
        f"  total code : {report.total_code_bytes} bytes",
        f"  heap alloc : {'YES' if report.uses_alloc else 'no (0-alloc proven)'}",
    ]
    if report.worst_bytes is None:
        lines.append(f"  worst stack: UNBOUNDED (recursion cycle: {' -> '.join(report.worst_path)})")
    else:
        path = " -> ".join(f"{n}({report.functions[n].frame_bytes}B)" for n in report.worst_path if n in report.functions)
        lines.append(f"  worst stack: {report.worst_bytes} bytes via {path}")
    lines.append("")
    lines.append(f"  {'function':<24} {'code(B)':>8} {'frame(B)':>9} {'helper(B)':>10} {'worst(B)':>9}  callees")
    lines.append("  " + "-" * 74)
    for name, info in report.functions.items():
        worst = "UNBOUND" if info.worst_bytes is None else str(info.worst_bytes)
        mark = "*" if info.exported else " "
        callees = ", ".join(info.callees) if info.callees else "-"
        lines.append(
            f" {mark}{name:<24} {info.code_bytes:>8} {info.frame_bytes:>9} {info.helper_bytes:>10} {worst:>9}  {callees}"
        )
    return "\n".join(lines) + "\n"
