"""H0-MIR: Flat SSA CFG intermediate representation, generic optimization passes,
compressed-ISA-first Linear-Scan register allocation, reference interpreter,
and direct RV64IMC / RV32IMC machine-code lowering."""
from collections import defaultdict, deque
from dataclasses import dataclass, field
from struct import pack

from h0_syntax import H0Error, MAX, MEMORY_LOADS, MEMORY_STORES, Node

MASK64 = MAX
MASK32 = 0xffffffff
PURE_OPS = frozenset({
    "const", "arg", "add", "sub", "mul", "and", "or", "xor",
    "shl", "shr", "sar", "neg", "not", "cmp", "select", "len", "ptr",
})
TERMINATORS = frozenset({"br", "cond_br", "ret", "trap"})
COMMUTATIVE = frozenset({"add", "mul", "and", "or", "xor"})
CMP_INVERT = {"==": "!=", "!=": "==", "<": ">=", ">=": "<", ">": "<=", "<=": ">"}
CMP_SWAP = {"==": "==", "!=": "!=", "<": ">", ">": "<", "<=": ">=", ">=": "<="}


@dataclass
class Inst:
    dest: str | None
    op: str
    args: tuple
    meta: object = None

    def format(self):
        lhs = f"{self.dest} = " if self.dest else ""
        meta = f" [{self.meta}]" if self.meta is not None else ""
        arg_str = ", ".join(str(a) for a in self.args)
        return f"{lhs}{self.op}{meta} {arg_str}".rstrip()


@dataclass
class Phi:
    dest: str
    incoming: list  # list of (pred_label, val_name)

    def format(self):
        pairs = ", ".join(f"{blk}:{val}" for blk, val in self.incoming)
        return f"{self.dest} = phi({pairs})"


@dataclass
class BasicBlock:
    label: str
    phis: list = field(default_factory=list)
    insts: list = field(default_factory=list)

    @property
    def terminator(self):
        return self.insts[-1] if self.insts and self.insts[-1].op in TERMINATORS else None

    def successors(self):
        term = self.terminator
        if term is None:
            return ()
        if term.op == "br":
            return (term.args[0],)
        if term.op == "cond_br":
            return (term.args[1], term.args[2])
        return ()


@dataclass
class MirFunction:
    name: str
    params: tuple
    byte_params: tuple
    mut_params: tuple
    blocks: list
    ssa_counter: int = 0
    stats: dict = field(default_factory=dict)

    def block_map(self):
        return {b.label: b for b in self.blocks}

    def predecessors(self):
        preds = {b.label: [] for b in self.blocks}
        for b in self.blocks:
            for succ in b.successors():
                if succ in preds and b.label not in preds[succ]:
                    preds[succ].append(b.label)
        return preds

    def format(self):
        sig = ", ".join(
            f"{p}:{'mut' if i in self.mut_params else 'view' if i in self.byte_params else 'u64'}"
            for i, p in enumerate(self.params)
        )
        lines = [f"fn {self.name}({sig}):"]
        for blk in self.blocks:
            lines.append(f"  {blk.label}:")
            for phi in blk.phis:
                lines.append(f"    {phi.format()}")
            for inst in blk.insts:
                lines.append(f"    {inst.format()}")
        return "\n".join(lines)

    def to_dict(self):
        return {
            "name": self.name,
            "params": list(self.params),
            "byte_params": list(self.byte_params),
            "mut_params": list(self.mut_params),
            "stats": dict(self.stats),
            "blocks": [
                {
                    "label": b.label,
                    "phis": [{"dest": p.dest, "incoming": list(p.incoming)} for p in b.phis],
                    "insts": [{"dest": i.dest, "op": i.op, "args": list(i.args), "meta": i.meta} for i in b.insts],
                }
                for b in self.blocks
            ],
        }


# ---------------------------------------------------------------------------
# AST -> H0-MIR SSA Construction
# ---------------------------------------------------------------------------

class _MirBuilder:
    def __init__(self, fn):
        self.fn = fn
        self.name, self.params, self.body = fn.args
        self.byte_set = set(fn.byte_params)
        self.mut_set = set(fn.mut_params)
        self.blocks = []
        self.block_id = 0
        self.ssa_id = 0
        self.cur = self.new_block("entry")
        self.env = {}          # var_name -> ssa_val (scalar)
        self.views = {}        # view_name -> (ptr_ssa, len_ssa)
        self.loops = []        # stack of (continue_lbl, break_lbl, loop_muts, hdr_phis)

    def fresh(self, prefix="v"):
        val = f"%{prefix}{self.ssa_id}"
        self.ssa_id += 1
        return val

    def new_block(self, prefix="bb"):
        lbl = f"{prefix}{self.block_id}" if self.block_id else prefix
        self.block_id += 1
        blk = BasicBlock(lbl)
        self.blocks.append(blk)
        return blk

    def emit(self, op, *args, dest=True, meta=None, prefix="v"):
        if self.cur.terminator is not None:
            return None
        d = self.fresh(prefix) if dest else None
        self.cur.insts.append(Inst(d, op, args, meta))
        return d

    def const(self, value):
        return self.emit("const", value & MASK64, prefix="c")

    def mutated_vars(self, stmts):
        out = set()
        def walk(n):
            if isinstance(n, tuple):
                for x in n:
                    walk(x)
            elif isinstance(n, Node):
                if n.kind == "set":
                    out.add(n.args[0])
                walk(n.args)
        walk(stmts)
        return sorted(out)

    def build(self):
        for i, p in enumerate(self.params):
            if i in self.byte_set:
                ptr = self.emit("arg", i, meta="ptr", prefix=f"{p}_ptr")
                ln = self.emit("arg", i, meta="len", prefix=f"{p}_len")
                self.views[p] = (ptr, ln)
            else:
                self.env[p] = self.emit("arg", i, meta="u64", prefix=p)
        self.lower_block(self.body)
        if self.cur.terminator is None:
            z = self.const(0)
            self.emit("ret", z, dest=False)
        return MirFunction(
            name=self.name,
            params=self.params,
            byte_params=self.fn.byte_params,
            mut_params=self.fn.mut_params,
            blocks=self.blocks,
            ssa_counter=self.ssa_id,
        )

    def lower_view(self, node):
        if node.kind == "var" and node.args[0] in self.views:
            return self.views[node.args[0]]
        if node.kind == "bytes":
            data = bytes.fromhex(node.args[0])
            ptr = self.emit("const", data, meta="bytes_ptr", prefix="bptr")
            ln = self.const(len(data))
            return ptr, ln
        if node.kind in {"slice", "tail"}:
            ptr, ln = self.lower_view(node.args[0])
            start = self.lower_expr(node.args[1])
            end = ln if node.kind == "tail" else self.lower_expr(node.args[2])
            self.emit("bounds_check", ln, end, dest=False, meta="range_end")
            self.emit("bounds_check", end, start, dest=False, meta="range_order")
            new_ptr = self.emit("add", ptr, start, prefix="sptr")
            new_len = self.emit("sub", end, start, prefix="slen")
            return new_ptr, new_len
        raise H0Error(f"H0-MIR view lowering does not support node {node.kind!r}")

    def lower_expr(self, node):
        k, a = node.kind, node.args
        if k == "num":
            return self.const(a[0])
        if k == "var":
            name, = a
            if name not in self.env:
                raise H0Error(f"H0-MIR undefined scalar {name!r}")
            return self.env[name]
        if k == "len":
            _, ln = self.lower_view(a[0])
            return ln
        if k == "load":
            ptr, ln = self.lower_view(a[0])
            idx = self.lower_expr(a[1])
            self.emit("bounds_check", ln, idx, dest=False, meta=("load", 1))
            addr = self.emit("add", ptr, idx, prefix="addr")
            return self.emit("load8", addr, prefix="b")
        if k == "un":
            op, operand = a
            v = self.lower_expr(operand)
            if op == "-":
                return self.emit("neg", v)
            if op == "~":
                return self.emit("not", v)
            if op == "!":
                z = self.const(0)
                return self.emit("cmp", v, z, meta="==")
            raise H0Error(f"H0-MIR unsupported unary {op!r}")
        if k == "bin":
            op, left, right = a
            if op in {"&&", "||"}:
                lv = self.lower_expr(left)
                z = self.const(0)
                cond = self.emit("cmp", lv, z, meta="!=")
                rhs_bb = self.new_block("sc_rhs")
                merge_bb = self.new_block("sc_merge")
                from_left = self.cur.label
                if op == "&&":
                    self.emit("cond_br", cond, rhs_bb.label, merge_bb.label, dest=False)
                    short_val = self.const(0)
                else:
                    self.emit("cond_br", cond, merge_bb.label, rhs_bb.label, dest=False)
                    short_val = self.const(1)
                # Ensure short_val is emitted before terminator: place in left block before cond_br
                self.cur.insts.insert(-1, Inst(short_val, "const", (0 if op == "&&" else 1,)))
                self.cur = rhs_bb
                rv = self.lower_expr(right)
                rz = self.const(0)
                rbool = self.emit("cmp", rv, rz, meta="!=")
                from_right = self.cur.label
                self.emit("br", merge_bb.label, dest=False)
                self.cur = merge_bb
                res = self.fresh("sc")
                merge_bb.phis.append(Phi(res, [(from_left, short_val), (from_right, rbool)]))
                return res
            lv = self.lower_expr(left)
            rv = self.lower_expr(right)
            op_map = {
                "+": "add", "-": "sub", "*": "mul", "/": "udiv", "%": "urem",
                "&": "and", "|": "or", "^": "xor", "<<": "shl", ">>": "shr",
            }
            if op in op_map:
                return self.emit(op_map[op], lv, rv)
            if op in CMP_INVERT:
                return self.emit("cmp", lv, rv, meta=op)
            raise H0Error(f"H0-MIR unsupported binary {op!r}")
        if k == "call":
            cname, cargs = a
            if cname == "select":
                cond_v = self.lower_expr(cargs[0])
                yes_v = self.lower_expr(cargs[1])
                no_v = self.lower_expr(cargs[2])
                return self.emit("select", cond_v, yes_v, no_v)
            if cname in MEMORY_LOADS:
                width = MEMORY_LOADS[cname]
                ptr, ln = self.lower_view(cargs[0])
                idx = self.lower_expr(cargs[1])
                self.emit("bounds_check", ln, idx, dest=False, meta=("load", width))
                addr = self.emit("add", ptr, idx, prefix="addr")
                return self.emit(f"load{width * 8}", addr, prefix="w")
            if cname in {"sdiv", "srem", "sar"}:
                lv = self.lower_expr(cargs[0])
                rv = self.lower_expr(cargs[1])
                return self.emit(cname, lv, rv)
            if cname in {"pop", "clz64", "ctz64", "rol"}:
                vals = tuple(self.lower_expr(x) for x in cargs)
                return self.emit("call", cname, *vals)
            vals = []
            for x in cargs:
                if x.kind == "var" and x.args[0] in self.views:
                    vals.extend(self.views[x.args[0]])
                elif x.kind in {"slice", "tail", "bytes"}:
                    vals.extend(self.lower_view(x))
                else:
                    vals.append(self.lower_expr(x))
            return self.emit("call", cname, *vals)
        raise H0Error(f"H0-MIR unsupported expression {k!r}")

    def lower_block(self, stmts):
        for stmt in stmts:
            if self.cur.terminator is not None:
                break
            self.lower_stmt(stmt)

    def lower_stmt(self, stmt):
        k, a = stmt.kind, stmt.args
        if k == "ret":
            v = self.lower_expr(a[0])
            self.emit("ret", v, dest=False)
            return
        if k == "do":
            self.lower_expr(a[0])
            return
        if k == "set":
            name, op, rhs = a
            if rhs.kind in {"slice", "tail", "bytes"} or (rhs.kind == "var" and rhs.args[0] in self.views):
                self.views[name] = self.lower_view(rhs)
                return
            rv = self.lower_expr(rhs)
            if op == "=":
                self.env[name] = rv
            else:
                bin_op = {"+=": "add", "-=": "sub", "*=": "mul", "/=": "udiv", "%=": "urem",
                          "&=": "and", "|=": "or", "^=": "xor", "<<=": "shl", ">>=": "shr"}[op]
                self.env[name] = self.emit(bin_op, self.env[name], rv, prefix=name)
            return
        if k == "store":
            target, idx_node, val_node = a
            ptr, ln = self.views[target]
            idx = self.lower_expr(idx_node)
            self.emit("bounds_check", ln, idx, dest=False, meta=("store", 1))
            val = self.lower_expr(val_node)
            addr = self.emit("add", ptr, idx, prefix="saddr")
            self.emit("store8", addr, val, dest=False)
            return
        if k in MEMORY_STORES:
            width = MEMORY_STORES[k]
            target, idx_node, val_node = a
            ptr, ln = self.views[target]
            idx = self.lower_expr(idx_node)
            self.emit("bounds_check", ln, idx, dest=False, meta=("store", width))
            val = self.lower_expr(val_node)
            addr = self.emit("add", ptr, idx, prefix="saddr")
            self.emit(f"store{width * 8}", addr, val, dest=False)
            return
        if k == "if":
            test, yes_body, no_body = a
            cond_v = self.lower_expr(test)
            z = self.const(0)
            cond = self.emit("cmp", cond_v, z, meta="!=")
            saved_env = dict(self.env)
            saved_views = dict(self.views)
            then_bb = self.new_block("then")
            else_bb = self.new_block("else") if no_body else None
            merge_bb = self.new_block("endif")
            pre_lbl = self.cur.label
            self.emit("cond_br", cond, then_bb.label, else_bb.label if else_bb else merge_bb.label, dest=False)

            self.cur = then_bb
            self.lower_block(yes_body)
            then_end_lbl = self.cur.label
            then_env = dict(self.env)
            then_open = self.cur.terminator is None
            if then_open:
                self.emit("br", merge_bb.label, dest=False)

            if else_bb is not None:
                self.cur = else_bb
                self.env = dict(saved_env)
                self.views = dict(saved_views)
                self.lower_block(no_body)
                else_end_lbl = self.cur.label
                else_env = dict(self.env)
                else_open = self.cur.terminator is None
                if else_open:
                    self.emit("br", merge_bb.label, dest=False)
            else:
                else_end_lbl = pre_lbl
                else_env = saved_env
                else_open = True

            self.cur = merge_bb
            self.views = dict(saved_views)
            self.env = {}
            if then_open and else_open:
                for var in saved_env:
                    tv = then_env[var]
                    ev = else_env[var]
                    if tv == ev:
                        self.env[var] = tv
                    else:
                        merged = self.fresh(var)
                        merge_bb.phis.append(Phi(merged, [(then_end_lbl, tv), (else_end_lbl, ev)]))
                        self.env[var] = merged
            elif then_open:
                for var in saved_env:
                    self.env[var] = then_env[var]
            elif else_open:
                for var in saved_env:
                    self.env[var] = else_env[var]
            else:
                self.env = dict(saved_env)
                self.emit("trap", dest=False)
            return
        if k == "for":
            idx_name, end_node, body = a
            end_val = self.lower_expr(end_node)
            zero = self.const(0)
            mutated = [v for v in self.mutated_vars(body) if v in self.env]
            pre_lbl = self.cur.label
            hdr_bb = self.new_block("for_hdr")
            body_bb = self.new_block("for_body")
            latch_bb = self.new_block("for_latch")
            exit_bb = self.new_block("for_exit")
            self.emit("br", hdr_bb.label, dest=False)

            self.cur = hdr_bb
            idx_phi_dest = self.fresh(idx_name)
            idx_phi = Phi(idx_phi_dest, [(pre_lbl, zero)])
            hdr_bb.phis.append(idx_phi)
            hdr_phis = {}
            for v in mutated:
                pv = self.fresh(v)
                phi = Phi(pv, [(pre_lbl, self.env[v])])
                hdr_bb.phis.append(phi)
                hdr_phis[v] = phi
                self.env[v] = pv
            saved_outer = dict(self.env)
            self.env[idx_name] = idx_phi_dest
            cond = self.emit("cmp", idx_phi_dest, end_val, meta="<")
            self.emit("cond_br", cond, body_bb.label, exit_bb.label, dest=False)

            break_incoming = defaultdict(list)
            cont_incoming = defaultdict(list)
            self.loops.append((latch_bb.label, exit_bb.label, mutated, cont_incoming, break_incoming))
            self.cur = body_bb
            self.lower_block(body)
            if self.cur.terminator is None:
                for v in mutated:
                    cont_incoming[v].append((self.cur.label, self.env[v]))
                self.emit("br", latch_bb.label, dest=False)
            self.loops.pop()

            self.cur = latch_bb
            for v in mutated:
                inc = cont_incoming[v]
                if not inc:
                    val_for_back = hdr_phis[v].dest
                elif len(inc) == 1:
                    val_for_back = inc[0][1]
                else:
                    pv = self.fresh(v)
                    latch_bb.phis.append(Phi(pv, inc))
                    val_for_back = pv
                hdr_phis[v].incoming.append((latch_bb.label, val_for_back))
            one = self.const(1)
            next_idx = self.emit("add", idx_phi_dest, one, prefix=f"{idx_name}_next")
            idx_phi.incoming.append((latch_bb.label, next_idx))
            self.emit("br", hdr_bb.label, dest=False)

            self.cur = exit_bb
            self.env = {}
            for v in saved_outer:
                if v in hdr_phis and break_incoming[v]:
                    ev = self.fresh(v)
                    exit_bb.phis.append(Phi(ev, [(hdr_bb.label, hdr_phis[v].dest), *break_incoming[v]]))
                    self.env[v] = ev
                else:
                    self.env[v] = saved_outer[v]
            return
        if k == "while":
            test, body = a
            mutated = [v for v in self.mutated_vars(body) if v in self.env]
            pre_lbl = self.cur.label
            hdr_bb = self.new_block("while_hdr")
            body_bb = self.new_block("while_body")
            exit_bb = self.new_block("while_exit")
            self.emit("br", hdr_bb.label, dest=False)

            self.cur = hdr_bb
            hdr_phis = {}
            for v in mutated:
                pv = self.fresh(v)
                phi = Phi(pv, [(pre_lbl, self.env[v])])
                hdr_bb.phis.append(phi)
                hdr_phis[v] = phi
                self.env[v] = pv
            saved_outer = dict(self.env)
            tv = self.lower_expr(test)
            z = self.const(0)
            cond = self.emit("cmp", tv, z, meta="!=")
            self.emit("cond_br", cond, body_bb.label, exit_bb.label, dest=False)

            break_incoming = defaultdict(list)
            cont_incoming = defaultdict(list)
            self.loops.append((hdr_bb.label, exit_bb.label, mutated, cont_incoming, break_incoming))
            self.cur = body_bb
            self.lower_block(body)
            if self.cur.terminator is None:
                for v in mutated:
                    hdr_phis[v].incoming.append((self.cur.label, self.env[v]))
                self.emit("br", hdr_bb.label, dest=False)
            self.loops.pop()
            for v in mutated:
                hdr_phis[v].incoming.extend(cont_incoming[v])

            self.cur = exit_bb
            self.env = {}
            for v in saved_outer:
                if v in hdr_phis and break_incoming[v]:
                    ev = self.fresh(v)
                    exit_bb.phis.append(Phi(ev, [(hdr_bb.label, hdr_phis[v].dest), *break_incoming[v]]))
                    self.env[v] = ev
                else:
                    self.env[v] = saved_outer[v]
            return
        if k in {"break", "continue"}:
            depth = a[0]
            cont_lbl, brk_lbl, mutated, cont_inc, brk_inc = self.loops[-1 - depth]
            target = brk_lbl if k == "break" else cont_lbl
            bucket = brk_inc if k == "break" else cont_inc
            for v in mutated:
                bucket[v].append((self.cur.label, self.env[v]))
            self.emit("br", target, dest=False)
            return
        raise H0Error(f"H0-MIR unsupported statement {k!r}")


def lower_to_mir(fn):
    """Lower a checked H0 function AST into flat SSA H0-MIR."""
    return _MirBuilder(fn).build()


# ---------------------------------------------------------------------------
# Dominators & Natural Loops
# ---------------------------------------------------------------------------

def compute_dominators(fn):
    """Cooper-Harvey-Kennedy iterative dominator tree over BasicBlocks."""
    order = [b.label for b in fn.blocks]
    preds = fn.predecessors()
    entry = order[0]
    all_nodes = set(order)
    dom = {entry: {entry}}
    for lbl in order[1:]:
        dom[lbl] = set(all_nodes)
    changed = True
    while changed:
        changed = False
        for lbl in order[1:]:
            ps = [p for p in preds[lbl] if p in dom]
            if not ps:
                new_d = {lbl}
            else:
                new_d = set.intersection(*(dom[p] for p in ps)) | {lbl}
            if new_d != dom[lbl]:
                dom[lbl] = new_d
                changed = True
    idom = {entry: None}
    for lbl in order[1:]:
        strict = dom[lbl] - {lbl}
        if not strict:
            idom[lbl] = None
            continue
        idom[lbl] = max(strict, key=lambda d: len(dom[d]))
    return dom, idom


def find_natural_loops(fn, dom):
    """Return list of (header_label, loop_block_set, backedge_sources)."""
    preds = fn.predecessors()
    loops = {}
    for b in fn.blocks:
        for succ in b.successors():
            if succ in dom.get(b.label, ()):
                body = {succ, b.label}
                work = deque([b.label])
                while work:
                    cur = work.popleft()
                    if cur == succ:
                        continue
                    for p in preds.get(cur, ()):
                        if p not in body:
                            body.add(p)
                            work.append(p)
                if succ in loops:
                    loops[succ][0].update(body)
                    loops[succ][1].add(b.label)
                else:
                    loops[succ] = (body, {b.label})
    return [(hdr, body, backs) for hdr, (body, backs) in loops.items()]


# ---------------------------------------------------------------------------
# Generic SSA Optimization Passes
# ---------------------------------------------------------------------------

def _replace_uses(fn, mapping):
    if not mapping:
        return
    def resolve(v):
        seen = set()
        while isinstance(v, str) and v in mapping and v not in seen:
            seen.add(v)
            v = mapping[v]
        return v
    for b in fn.blocks:
        for phi in b.phis:
            phi.incoming = [(lbl, resolve(val)) for lbl, val in phi.incoming]
        for inst in b.insts:
            inst.args = tuple(resolve(a) for a in inst.args)


def _eval_bin(op, a, b):
    a &= MASK64
    b &= MASK64
    if op == "add":
        return (a + b) & MASK64
    if op == "sub":
        return (a - b) & MASK64
    if op == "mul":
        return (a * b) & MASK64
    if op == "udiv":
        return None if b == 0 else a // b
    if op == "urem":
        return None if b == 0 else a % b
    if op == "and":
        return a & b
    if op == "or":
        return a | b
    if op == "xor":
        return a ^ b
    if op == "shl":
        return (a << (b & 63)) & MASK64
    if op == "shr":
        return a >> (b & 63)
    if op == "sar":
        sa = a - (1 << 64) if a >= (1 << 63) else a
        return (sa >> (b & 63)) & MASK64
    return None


def _eval_cmp(pred, a, b):
    return int({
        "==": a == b, "!=": a != b, "<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b,
    }[pred])


def sccp_range_pass(fn):
    """Constant folding + unsigned interval [lo, hi] propagation + algebraic rewrites."""
    consts = {}   # ssa -> int
    bounds = {}   # ssa -> (lo, hi)
    rewrites = 0
    repl = {}

    def get_range(v):
        if v in consts:
            return consts[v], consts[v]
        return bounds.get(v, (0, MASK64))

    for blk in fn.blocks:
        # Trivial phi folding
        kept_phis = []
        for phi in blk.phis:
            vals = {v for _, v in phi.incoming if v != phi.dest}
            if len(vals) == 1:
                repl[phi.dest] = next(iter(vals))
                rewrites += 1
            else:
                kept_phis.append(phi)
        blk.phis = kept_phis

        new_insts = []
        for inst in blk.insts:
            op = inst.op
            args = inst.args
            if op == "const" and isinstance(args[0], int):
                consts[inst.dest] = args[0] & MASK64
                bounds[inst.dest] = (args[0] & MASK64, args[0] & MASK64)
                new_insts.append(inst)
                continue
            if op == "load8":
                bounds[inst.dest] = (0, 255)
                new_insts.append(inst)
                continue
            if op == "load16":
                bounds[inst.dest] = (0, 65535)
                new_insts.append(inst)
                continue
            if op == "load32":
                bounds[inst.dest] = (0, MASK32)
                new_insts.append(inst)
                continue
            if op in {"neg", "not"} and args[0] in consts:
                val = (-consts[args[0]]) & MASK64 if op == "neg" else (~consts[args[0]]) & MASK64
                consts[inst.dest] = val
                bounds[inst.dest] = (val, val)
                new_insts.append(Inst(inst.dest, "const", (val,)))
                rewrites += 1
                continue
            if op == "cmp":
                a, b = args
                if a in consts and b in consts:
                    val = _eval_cmp(inst.meta, consts[a], consts[b])
                    consts[inst.dest] = val
                    bounds[inst.dest] = (val, val)
                    new_insts.append(Inst(inst.dest, "const", (val,)))
                    rewrites += 1
                    continue
                bounds[inst.dest] = (0, 1)
                new_insts.append(inst)
                continue
            if op in {"add", "sub", "mul", "udiv", "urem", "and", "or", "xor", "shl", "shr", "sar"}:
                a, b = args
                if a in consts and b in consts:
                    val = _eval_bin(op, consts[a], consts[b])
                    if val is not None:
                        consts[inst.dest] = val
                        bounds[inst.dest] = (val, val)
                        new_insts.append(Inst(inst.dest, "const", (val,)))
                        rewrites += 1
                        continue
                alo, ahi = get_range(a)
                blo, bhi = get_range(b)
                # Algebraic & strength reductions
                if op == "add" and b in consts and consts[b] == 0:
                    repl[inst.dest] = a; rewrites += 1; continue
                if op == "add" and a in consts and consts[a] == 0:
                    repl[inst.dest] = b; rewrites += 1; continue
                if op == "sub" and b in consts and consts[b] == 0:
                    repl[inst.dest] = a; rewrites += 1; continue
                if op == "sub" and a == b:
                    consts[inst.dest] = 0; bounds[inst.dest] = (0, 0)
                    new_insts.append(Inst(inst.dest, "const", (0,))); rewrites += 1; continue
                if op == "mul" and b in consts:
                    c = consts[b]
                    if c == 0:
                        consts[inst.dest] = 0; bounds[inst.dest] = (0, 0)
                        new_insts.append(Inst(inst.dest, "const", (0,))); rewrites += 1; continue
                    if c == 1:
                        repl[inst.dest] = a; rewrites += 1; continue
                    if c and (c & (c - 1)) == 0:
                        sh = f"%sh{fn.ssa_counter}"; fn.ssa_counter += 1
                        consts[sh] = c.bit_length() - 1
                        new_insts.append(Inst(sh, "const", (c.bit_length() - 1,)))
                        new_insts.append(Inst(inst.dest, "shl", (a, sh)))
                        rewrites += 1; continue
                if op == "udiv" and b in consts and consts[b] > 0:
                    c = consts[b]
                    if ahi < c:
                        consts[inst.dest] = 0; bounds[inst.dest] = (0, 0)
                        new_insts.append(Inst(inst.dest, "const", (0,))); rewrites += 1; continue
                    if c == 1:
                        repl[inst.dest] = a; rewrites += 1; continue
                    if (c & (c - 1)) == 0:
                        sh = f"%sh{fn.ssa_counter}"; fn.ssa_counter += 1
                        consts[sh] = c.bit_length() - 1
                        new_insts.append(Inst(sh, "const", (c.bit_length() - 1,)))
                        new_insts.append(Inst(inst.dest, "shr", (a, sh)))
                        bounds[inst.dest] = (alo >> (c.bit_length() - 1), ahi >> (c.bit_length() - 1))
                        rewrites += 1; continue
                if op == "urem" and b in consts and consts[b] > 0:
                    c = consts[b]
                    if ahi < c:
                        repl[inst.dest] = a; rewrites += 1; continue
                    if (c & (c - 1)) == 0:
                        mk = f"%mk{fn.ssa_counter}"; fn.ssa_counter += 1
                        consts[mk] = c - 1
                        new_insts.append(Inst(mk, "const", (c - 1,)))
                        new_insts.append(Inst(inst.dest, "and", (a, mk)))
                        bounds[inst.dest] = (0, c - 1)
                        rewrites += 1; continue
                    bounds[inst.dest] = (0, c - 1)
                if op == "and":
                    bounds[inst.dest] = (0, min(ahi, bhi))
                    if b in consts and consts[b] == 0:
                        consts[inst.dest] = 0; bounds[inst.dest] = (0, 0)
                        new_insts.append(Inst(inst.dest, "const", (0,))); rewrites += 1; continue
                elif op == "xor" and a == b:
                    consts[inst.dest] = 0; bounds[inst.dest] = (0, 0)
                    new_insts.append(Inst(inst.dest, "const", (0,))); rewrites += 1; continue
                elif op == "shr" and b in consts:
                    bounds[inst.dest] = (alo >> (consts[b] & 63), ahi >> (consts[b] & 63))
                elif op == "add" and ahi + bhi <= MASK64:
                    bounds[inst.dest] = (alo + blo, ahi + bhi)
                new_insts.append(inst)
                continue
            if op == "cond_br" and args[0] in consts:
                target = args[1] if consts[args[0]] else args[2]
                new_insts.append(Inst(None, "br", (target,)))
                rewrites += 1
                continue
            new_insts.append(inst)
        blk.insts = new_insts

    _replace_uses(fn, repl)
    return rewrites, bounds, consts


def gvn_pass(fn):
    """Dominator-tree Global Value Numbering over pure SSA instructions."""
    _, idom = compute_dominators(fn)
    bmap = fn.block_map()
    children = defaultdict(list)
    for lbl, parent in idom.items():
        if parent is not None:
            children[parent].append(lbl)

    repl = {}
    eliminated = 0

    def walk(lbl, table):
        nonlocal eliminated
        blk = bmap[lbl]
        local = dict(table)
        new_insts = []
        for inst in blk.insts:
            if inst.dest and inst.op in PURE_OPS and inst.op != "arg":
                args = inst.args
                if inst.op in COMMUTATIVE and len(args) == 2 and str(args[0]) > str(args[1]):
                    args = (args[1], args[0])
                key = (inst.op, args, inst.meta)
                if key in local:
                    repl[inst.dest] = local[key]
                    eliminated += 1
                    continue
                local[key] = inst.dest
            new_insts.append(inst)
        blk.insts = new_insts
        for child in children[lbl]:
            walk(child, local)

    walk(fn.blocks[0].label, {})
    _replace_uses(fn, repl)
    return eliminated


def bce_pass(fn, bounds, consts):
    """General range-based Bounds Check Elimination using dominating cmp guards and loop bounds."""
    dom, idom = compute_dominators(fn)
    bmap = fn.block_map()
    defs = {}
    for blk in fn.blocks:
        for inst in blk.insts:
            if inst.dest:
                defs[inst.dest] = inst

    # Collect edge-proven facts: block_label -> set of (idx_ssa, len_ssa) proving idx < len
    # Also track min-relations: x <= y (e.g. from select or min clamp)
    leq_map = defaultdict(set)  # a -> set of b where a <= b
    for blk in fn.blocks:
        for inst in blk.insts:
            if inst.op == "select":
                cond, yes_v, no_v = inst.args
                cdef = defs.get(cond)
                if cdef and cdef.op == "cmp":
                    ca, cb = cdef.args
                    if (cdef.meta in {"<", "<="} and yes_v == ca and no_v == cb) or (
                        cdef.meta in {">", ">="} and yes_v == cb and no_v == ca
                    ):
                        leq_map[inst.dest].add(ca)
                        leq_map[inst.dest].add(cb)

    def proves_leq(a, b):
        if a == b:
            return True
        if b in leq_map.get(a, ()):
            return True
        if a in consts and b in bounds and consts[a] <= bounds[b][0]:
            return True
        return False

    edge_lt = defaultdict(set)  # target_label -> set of (lhs, rhs) where lhs < rhs on ALL paths into target
    preds = fn.predecessors()
    for blk in fn.blocks:
        term = blk.terminator
        if term and term.op == "cond_br":
            cond_v, t_lbl, f_lbl = term.args
            cdef = defs.get(cond_v)
            if cdef and cdef.op == "cmp":
                a, b = cdef.args
                if cdef.meta == "<" and len(preds.get(t_lbl, ())) == 1:
                    edge_lt[t_lbl].add((a, b))
                    for sup in leq_map.get(b, ()):
                        edge_lt[t_lbl].add((a, sup))
                elif cdef.meta == ">=" and len(preds.get(f_lbl, ())) == 1:
                    edge_lt[f_lbl].add((a, b))
                    for sup in leq_map.get(b, ()):
                        edge_lt[f_lbl].add((a, sup))

    eliminated = 0
    for blk in fn.blocks:
        proven = set()
        for d in dom.get(blk.label, ()):
            proven.update(edge_lt.get(d, ()))
        new_insts = []
        for inst in blk.insts:
            if inst.op == "bounds_check" and isinstance(inst.meta, tuple) and inst.meta[1] == 1:
                ln, idx = inst.args
                if (idx, ln) in proven:
                    eliminated += 1
                    continue
                if idx in bounds and ln in consts and bounds[idx][1] < consts[ln]:
                    eliminated += 1
                    continue
            new_insts.append(inst)
        blk.insts = new_insts
    return eliminated


def licm_pass(fn):
    """Hoist loop-invariant pure instructions into dominating preheaders."""
    dom, _ = compute_dominators(fn)
    preds = fn.predecessors()
    bmap = fn.block_map()
    loops = find_natural_loops(fn, dom)
    hoisted = 0

    for hdr, body, backs in loops:
        outside_preds = [p for p in preds.get(hdr, ()) if p not in body]
        if len(outside_preds) != 1:
            continue
        preheader = bmap[outside_preds[0]]
        if preheader.terminator is None or preheader.terminator.op != "br":
            continue
        defined_in_loop = set()
        for lbl in body:
            b = bmap[lbl]
            for phi in b.phis:
                defined_in_loop.add(phi.dest)
            for inst in b.insts:
                if inst.dest:
                    defined_in_loop.add(inst.dest)
        changed = True
        while changed:
            changed = False
            for lbl in body:
                b = bmap[lbl]
                kept = []
                for inst in b.insts:
                    if (inst.dest and inst.op in PURE_OPS and inst.op != "arg"
                            and all(not isinstance(a, str) or a not in defined_in_loop for a in inst.args)):
                        preheader.insts.insert(-1, inst)
                        defined_in_loop.discard(inst.dest)
                        hoisted += 1
                        changed = True
                        continue
                    kept.append(inst)
                b.insts = kept
    return hoisted


def dce_pass(fn):
    """Remove unreachable blocks and dead pure instructions."""
    bmap = fn.block_map()
    reachable = set()
    work = deque([fn.blocks[0].label])
    while work:
        lbl = work.popleft()
        if lbl in reachable or lbl not in bmap:
            continue
        reachable.add(lbl)
        for s in bmap[lbl].successors():
            work.append(s)
    fn.blocks = [b for b in fn.blocks if b.label in reachable]
    for b in fn.blocks:
        for phi in b.phis:
            phi.incoming = [(p, v) for p, v in phi.incoming if p in reachable]

    removed = 0
    changed = True
    while changed:
        changed = False
        used = set()
        for b in fn.blocks:
            for phi in b.phis:
                for _, v in phi.incoming:
                    used.add(v)
            for inst in b.insts:
                for a in inst.args:
                    if isinstance(a, str):
                        used.add(a)
        for b in fn.blocks:
            kept_phis = [p for p in b.phis if p.dest in used]
            removed += len(b.phis) - len(kept_phis)
            if len(kept_phis) != len(b.phis):
                changed = True
            b.phis = kept_phis
            kept = []
            for inst in b.insts:
                if inst.dest and inst.op in PURE_OPS and inst.dest not in used:
                    removed += 1
                    changed = True
                    continue
                kept.append(inst)
            b.insts = kept
    return removed


def optimize_mir(fn):
    """Run the full generic SSA optimization pipeline to a fixed point."""
    total = {"sccp_rewrites": 0, "gvn_eliminated": 0, "bce_eliminated": 0, "licm_hoisted": 0, "dce_removed": 0}
    for _ in range(4):
        sccp_n, bounds, consts = sccp_range_pass(fn)
        gvn_n = gvn_pass(fn)
        bce_n = bce_pass(fn, bounds, consts)
        licm_n = licm_pass(fn)
        dce_n = dce_pass(fn)
        total["sccp_rewrites"] += sccp_n
        total["gvn_eliminated"] += gvn_n
        total["bce_eliminated"] += bce_n
        total["licm_hoisted"] += licm_n
        total["dce_removed"] += dce_n
        if not (sccp_n or gvn_n or bce_n or licm_n or dce_n):
            break
    fn.stats.update(total)
    return fn


# ---------------------------------------------------------------------------
# Compressed-ISA-First Linear-Scan Register Allocator
# ---------------------------------------------------------------------------

TARGET_REGISTERS = {
    # (tier1_compressed, tier2_wide)
    "thumb": (
        ("r0", "r1", "r2", "r3", "r4", "r5", "r6", "r7"),     # 16-bit Thumb (2B)
        ("r8", "r9", "r10", "r11"),                            # 32-bit Thumb-2 (4B)
    ),
    "rv64c": (
        ("x8", "x9", "x10", "x11", "x12", "x13", "x14", "x15"),  # RV64C s0-s1, a0-a5 (2B)
        ("x5", "x6", "x7", "x16", "x17", "x18", "x19", "x20",
         "x21", "x22", "x23", "x24", "x25", "x26", "x27", "x28", "x29", "x30", "x31"),
    ),
    "rv32c": (
        ("x8", "x9", "x10", "x11", "x12", "x13", "x14", "x15"),  # RV32C s0-s1, a0-a5 (2B)
        ("x5", "x6", "x7", "x16", "x17", "x18", "x19", "x20",
         "x21", "x22", "x23", "x24", "x25", "x26", "x27", "x28", "x29", "x30", "x31"),
    ),
    "x64": (
        ("rax", "rcx", "rdx", "rbx", "rsi", "rdi"),            # No REX prefix needed
        ("r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15"),
    ),
}


@dataclass
class LinearScanResult:
    target: str
    assignment: dict       # ssa_val -> reg_name or "spill#N"
    intervals: dict        # ssa_val -> (start, end, weight)
    spill_slots: int
    tier1_count: int
    tier2_count: int
    compressed_ratio: float

    def to_dict(self):
        return {
            "target": self.target,
            "spill_slots": self.spill_slots,
            "tier1_compressed_values": self.tier1_count,
            "tier2_wide_values": self.tier2_count,
            "compressed_ratio": round(self.compressed_ratio, 4),
            "assignment": dict(self.assignment),
        }


def linear_scan_allocate(fn, target="rv64c"):
    """Compressed-ISA-first Linear-Scan allocator prioritizing loop-hot values into 16-bit registers."""
    if target not in TARGET_REGISTERS:
        raise H0Error(f"unknown register allocation target: {target!r}")
    tier1, tier2 = TARGET_REGISTERS[target]
    tier1_set = set(tier1)
    dom, _ = compute_dominators(fn)
    loops = find_natural_loops(fn, dom)
    loop_depth = defaultdict(int)
    for _, body, _ in loops:
        for lbl in body:
            loop_depth[lbl] += 1

    # Number every instruction linearly and compute [start, end] + hotness weight.
    pos = 0
    block_range = {}
    start_pos = {}
    end_pos = {}
    weight = defaultdict(int)

    def touch(val, at, w):
        if not isinstance(val, str) or not val.startswith("%"):
            return
        if val not in start_pos:
            start_pos[val] = at
        end_pos[val] = max(end_pos.get(val, at), at)
        weight[val] += w

    for blk in fn.blocks:
        b_start = pos
        w = 1 << min(loop_depth[blk.label] * 3, 12)
        for phi in blk.phis:
            touch(phi.dest, pos, w)
            for _, v in phi.incoming:
                touch(v, pos, w)
        pos += 1
        for inst in blk.insts:
            if inst.dest:
                touch(inst.dest, pos, w)
            for a in inst.args:
                touch(a, pos, w)
            pos += 1
        block_range[blk.label] = (b_start, pos - 1)

    # Extend live ranges across loop backedges for values live into a loop header.
    for hdr, body, _ in loops:
        hdr_start = block_range[hdr][0]
        loop_end = max(block_range[lbl][1] for lbl in body)
        for val, s in list(start_pos.items()):
            if s <= hdr_start and end_pos[val] >= hdr_start:
                end_pos[val] = max(end_pos[val], loop_end)

    intervals = {v: (start_pos[v], end_pos[v], weight[v]) for v in start_pos}
    ordered = sorted(intervals.items(), key=lambda item: (item[1][0], -item[1][2], item[0]))

    free_t1 = list(tier1)
    free_t2 = list(tier2)
    active = []  # list of (end, val, reg, weight)
    assignment = {}
    spills = 0

    def expire(cur_start):
        nonlocal active
        still = []
        for item in active:
            if item[0] < cur_start:
                reg = item[2]
                if reg in tier1_set:
                    free_t1.append(reg)
                else:
                    free_t2.append(reg)
            else:
                still.append(item)
        active = still

    for val, (s, e, w) in ordered:
        expire(s)
        if free_t1:
            reg = free_t1.pop(0)
            assignment[val] = reg
            active.append((e, val, reg, w))
        elif w >= 8 and any(item[2] in tier1_set and item[3] < w for item in active) and free_t2:
            # Demote a cold Tier-1 value to Tier-2 so the hot loop value gets 16-bit compressed ISA!
            victim = min((item for item in active if item[2] in tier1_set), key=lambda x: (x[3], -x[0]))
            active.remove(victim)
            t1_reg = victim[2]
            t2_reg = free_t2.pop(0)
            assignment[victim[1]] = t2_reg
            active.append((victim[0], victim[1], t2_reg, victim[3]))
            assignment[val] = t1_reg
            active.append((e, val, t1_reg, w))
        elif free_t2:
            reg = free_t2.pop(0)
            assignment[val] = reg
            active.append((e, val, reg, w))
        else:
            # Spill the longest-ending lowest-weight interval.
            victim = max(active, key=lambda x: (-x[3], x[0]))
            if (victim[3], -victim[0]) < (w, -e):
                active.remove(victim)
                reg = victim[2]
                assignment[victim[1]] = f"spill#{spills}"
                spills += 1
                assignment[val] = reg
                active.append((e, val, reg, w))
            else:
                assignment[val] = f"spill#{spills}"
                spills += 1

    t1_used = sum(1 for reg in assignment.values() if reg in tier1_set)
    t2_used = sum(1 for reg in assignment.values() if reg not in tier1_set and not reg.startswith("spill#"))
    total_vals = max(1, len(assignment))
    return LinearScanResult(
        target=target,
        assignment=assignment,
        intervals=intervals,
        spill_slots=spills,
        tier1_count=t1_used,
        tier2_count=t2_used,
        compressed_ratio=t1_used / total_vals,
    )


# ---------------------------------------------------------------------------
# Reference MIR Interpreter (for exact semantic equivalence verification)
# ---------------------------------------------------------------------------

def interpret_mir(fn, args, *, max_steps=1_000_000):
    """Execute a MirFunction directly; args contains ints and/or bytearray/bytes for view params."""
    bmap = fn.block_map()
    mem = {}      # base_id -> bytearray
    view_args = {}
    for i, a in enumerate(args):
        if i in fn.byte_params:
            base = (i + 1) << 40
            mem[base] = bytearray(a)
            view_args[i] = (base, len(a))
    vals = {}
    cur = bmap[fn.blocks[0].label]
    prev_lbl = None
    steps = 0

    def resolve_mem(addr):
        for base, buf in mem.items():
            if base <= addr <= base + len(buf):
                return buf, addr - base
        raise RuntimeError(f"MIR trap: invalid memory address {addr:#x}")

    while True:
        # Evaluate phis simultaneously using prev_lbl
        if cur.phis:
            updates = {}
            for phi in cur.phis:
                for p, v in phi.incoming:
                    if p == prev_lbl:
                        updates[phi.dest] = vals[v]
                        break
            vals.update(updates)
        for inst in cur.insts:
            steps += 1
            if steps > max_steps:
                raise RuntimeError("MIR interpreter step limit exceeded")
            op, a = inst.op, inst.args
            if op == "const":
                if inst.meta == "bytes_ptr":
                    base = (len(mem) + 100) << 40
                    mem[base] = bytearray(a[0])
                    vals[inst.dest] = base
                else:
                    vals[inst.dest] = a[0] & MASK64
            elif op == "arg":
                idx = a[0]
                if inst.meta == "ptr":
                    vals[inst.dest] = view_args[idx][0]
                elif inst.meta == "len":
                    vals[inst.dest] = view_args[idx][1]
                else:
                    vals[inst.dest] = args[idx] & MASK64
            elif op in {"add", "sub", "mul", "udiv", "urem", "and", "or", "xor", "shl", "shr", "sar"}:
                res = _eval_bin(op, vals[a[0]], vals[a[1]])
                if res is None:
                    raise ZeroDivisionError("MIR trap: division by zero")
                vals[inst.dest] = res
            elif op == "neg":
                vals[inst.dest] = (-vals[a[0]]) & MASK64
            elif op == "not":
                vals[inst.dest] = (~vals[a[0]]) & MASK64
            elif op == "cmp":
                vals[inst.dest] = _eval_cmp(inst.meta, vals[a[0]], vals[a[1]])
            elif op == "select":
                vals[inst.dest] = vals[a[1]] if vals[a[0]] else vals[a[2]]
            elif op == "bounds_check":
                ln, idx = vals[a[0]], vals[a[1]]
                if inst.meta == "range_end":
                    if idx > ln:
                        raise IndexError("MIR trap: slice end out of bounds")
                elif inst.meta == "range_order":
                    if idx > ln:
                        raise IndexError("MIR trap: slice start > end")
                else:
                    width = inst.meta[1]
                    if ln < width or idx > ln - width:
                        raise IndexError("MIR trap: memory access out of bounds")
            elif op in {"load8", "load16", "load32", "load64"}:
                width = int(op[4:]) // 8
                buf, off = resolve_mem(vals[a[0]])
                vals[inst.dest] = int.from_bytes(buf[off:off + width], "little")
            elif op in {"store8", "store16", "store32", "store64"}:
                width = int(op[5:]) // 8
                buf, off = resolve_mem(vals[a[0]])
                buf[off:off + width] = (vals[a[1]] & ((1 << (width * 8)) - 1)).to_bytes(width, "little")
            elif op == "br":
                prev_lbl = cur.label
                cur = bmap[a[0]]
                break
            elif op == "cond_br":
                prev_lbl = cur.label
                cur = bmap[a[1] if vals[a[0]] else a[2]]
                break
            elif op == "ret":
                return vals[a[0]]
            elif op == "trap":
                raise RuntimeError("MIR trap")
            else:
                raise H0Error(f"MIR interpreter unsupported op {op!r}")


# ---------------------------------------------------------------------------
# Direct RV32IMC / RV64IMC Code Emitter from Optimized H0-MIR
# ---------------------------------------------------------------------------

def emit_mir_riscv(fn, *, xlen=32):
    """Emit compact RV32IMC (32-bit MCU) or RV64IMC machine code directly from optimized H0-MIR.
    Uses compressed-ISA-first register allocation (x8..x15 for 2-byte instructions)."""
    if xlen not in (32, 64):
        raise H0Error("xlen must be 32 or 64")
    target = "rv32c" if xlen == 32 else "rv64c"
    alloc = linear_scan_allocate(fn, target=target)
    if alloc.spill_slots > 0:
        raise H0Error(f"MIR RISC-V direct emitter currently requires zero spills (got {alloc.spill_slots})")

    # Reserve x5(t0), x6(t1), x7(t2) as scratch; map remaining SSA vals cleanly.
    reg_num = {f"x{i}": i for i in range(32)}
    used_callee_saved = sorted({
        reg_num[r] for r in alloc.assignment.values()
        if not r.startswith("spill#") and reg_num[r] in (8, 9, *range(18, 28))
    })

    buf = bytearray()
    labels = {}
    fixups = []  # (offset, kind, target_label, extra)
    trap_lbl = "__trap__"
    needs_trap = False

    def half(v):
        buf.extend(pack("<H", v & 0xffff))

    def word(v):
        buf.extend(pack("<I", v & 0xffffffff))

    def addi(rd, rs1, imm):
        if imm == 0 and rd == rs1:
            return
        if -32 <= imm < 32 and rd != 0 and (rs1 == 0 or rs1 == rd):
            op = 0x4001 if rs1 == 0 else 0x0001  # c.li / c.addi
            half(op | (rd << 7) | ((imm & 31) << 2) | ((imm & 32) << 7))
        elif imm == 0 and rd != 0 and rs1 != 0:
            half(0x8002 | (rd << 7) | (rs1 << 2))  # c.mv
        else:
            word(0x13 | (rd << 7) | (rs1 << 15) | ((imm & 0xfff) << 20))

    def emit_const(rd, val):
        mask = MASK32 if xlen == 32 else MASK64
        val &= mask
        sval = val - (1 << xlen) if val >= (1 << (xlen - 1)) else val
        if -2048 <= sval < 2048:
            addi(rd, 0, sval)
            return
        lo = (sval + 2048) % 4096 - 2048
        hi = (sval - lo) >> 12
        word(0x37 | (rd << 7) | ((hi & 0xfffff) << 12))  # lui
        if lo:
            addi(rd, rd, lo)

    def alu_rr(op, rd, rs1, rs2):
        # Use 2-byte RV-C compressed encodings whenever registers lie in x8..x15!
        if op == "add":
            if rd == rs2 and rd and rs1:
                rs1, rs2 = rs2, rs1
            if rd == rs1 and rd and rs2:
                half(0x9002 | (rd << 7) | (rs2 << 2))  # c.add
                return
            word(0x33 | (rd << 7) | (rs1 << 15) | (rs2 << 20))
            return
        c_ops = {"sub": 0, "xor": 1, "or": 2, "and": 3}
        if op in c_ops and 8 <= rd < 16:
            if op != "sub" and rd == rs2 and 8 <= rs1 < 16:
                rs1, rs2 = rs2, rs1
            if rd == rs1 and 8 <= rs2 < 16:
                half(0x8c01 | ((rd - 8) << 7) | (c_ops[op] << 5) | ((rs2 - 8) << 2))
                return
        spec = {
            "sub": (0, 32), "mul": (0, 1), "udiv": (5, 1), "urem": (7, 1),
            "and": (7, 0), "or": (6, 0), "xor": (4, 0), "shl": (1, 0), "shr": (5, 0), "sar": (5, 32),
        }
        f3, f7 = spec[op]
        word(0x33 | (rd << 7) | (f3 << 12) | (rs1 << 15) | (rs2 << 20) | (f7 << 25))

    def branch(f3, rs1, rs2, target_lbl):
        fixups.append((len(buf), "B", target_lbl, (f3, rs1, rs2)))
        word(0)

    def jump(target_lbl):
        fixups.append((len(buf), "J", target_lbl, None))
        word(0)

    def load_mem(rd, base, width):
        f3 = {1: 4, 2: 5, 4: 2 if xlen == 32 else 6, 8: 3}[width]
        word(0x03 | (rd << 7) | (f3 << 12) | (base << 15))

    def store_mem(rs2, base, width):
        f3 = {1: 0, 2: 1, 4: 2, 8: 3}[width]
        word(0x23 | (f3 << 12) | (base << 15) | (rs2 << 20))

    # Prologue: save any used callee-saved registers
    wbytes = xlen // 8
    frame = ((len(used_callee_saved) * wbytes) + 15) & -16
    if frame:
        addi(2, 2, -frame)
        for idx, reg in enumerate(used_callee_saved):
            f3 = 2 if xlen == 32 else 3
            off = idx * wbytes
            word(0x23 | ((off & 31) << 7) | (f3 << 12) | (2 << 15) | (reg << 20) | ((off >> 5) << 25))

    # Move incoming ABI arguments (a0..a7 = x10..x17) into their allocated registers cleanly
    arg_moves = []
    abi_slot = 10
    for i, _ in enumerate(fn.params):
        if i in fn.byte_params:
            arg_moves.append((abi_slot, f"arg:{i}:ptr"))
            arg_moves.append((abi_slot + 1, f"arg:{i}:len"))
            abi_slot += 2
        else:
            arg_moves.append((abi_slot, f"arg:{i}:u64"))
            abi_slot += 1

    arg_dest = {}
    for inst in fn.blocks[0].insts:
        if inst.op == "arg":
            arg_dest[f"arg:{inst.args[0]}:{inst.meta}"] = reg_num[alloc.assignment[inst.dest]]

    # Parallel copy for ABI args using scratch x5
    pending = [(src, arg_dest[key]) for src, key in arg_moves if key in arg_dest and src != arg_dest[key]]
    while pending:
        sources = {s for s, _ in pending}
        progressed = False
        for pair in list(pending):
            s, d = pair
            if d not in sources:
                addi(d, s, 0)
                pending.remove(pair)
                progressed = True
        if not progressed:
            s, d = pending[0]
            addi(5, s, 0)
            pending[0] = (5, d)

    def emit_phi_copies(src_lbl, dst_lbl):
        dst_blk = bmap[dst_lbl]
        moves = []
        for phi in dst_blk.phis:
            for p, v in phi.incoming:
                if p == src_lbl:
                    sr = reg_num[alloc.assignment[v]]
                    dr = reg_num[alloc.assignment[phi.dest]]
                    if sr != dr:
                        moves.append((sr, dr))
                    break
        while moves:
            srcs = {s for s, _ in moves}
            progressed = False
            for pair in list(moves):
                s, d = pair
                if d not in srcs:
                    addi(d, s, 0)
                    moves.remove(pair)
                    progressed = True
            if not progressed:
                s, d = moves[0]
                addi(5, s, 0)
                moves[0] = (5, d)

    bmap = fn.block_map()
    ret_lbl = "__ret__"
    for blk in fn.blocks:
        labels[blk.label] = len(buf)
        for inst in blk.insts:
            op, a = inst.op, inst.args
            if op == "arg":
                continue
            rd = reg_num[alloc.assignment[inst.dest]] if inst.dest else 0
            if op == "const":
                emit_const(rd, a[0])
            elif op in {"add", "sub", "mul", "udiv", "urem", "and", "or", "xor", "shl", "shr", "sar"}:
                r1, r2 = reg_num[alloc.assignment[a[0]]], reg_num[alloc.assignment[a[1]]]
                if op in {"udiv", "urem"}:
                    needs_trap = True
                    branch(0, r2, 0, trap_lbl)  # beq r2, zero, trap
                alu_rr(op, rd, r1, r2)
            elif op == "neg":
                alu_rr("sub", rd, 0, reg_num[alloc.assignment[a[0]]])
            elif op == "not":
                word(0x13 | (rd << 7) | (4 << 12) | (reg_num[alloc.assignment[a[0]]] << 15) | (0xfff << 20))
            elif op == "cmp":
                r1, r2 = reg_num[alloc.assignment[a[0]]], reg_num[alloc.assignment[a[1]]]
                pred = inst.meta
                if pred == "<":
                    word(0x33 | (rd << 7) | (3 << 12) | (r1 << 15) | (r2 << 20))  # sltu
                elif pred == ">":
                    word(0x33 | (rd << 7) | (3 << 12) | (r2 << 15) | (r1 << 20))
                elif pred == ">=":
                    word(0x33 | (rd << 7) | (3 << 12) | (r1 << 15) | (r2 << 20))
                    word(0x13 | (rd << 7) | (4 << 12) | (rd << 15) | (1 << 20))  # xori 1
                elif pred == "<=":
                    word(0x33 | (rd << 7) | (3 << 12) | (r2 << 15) | (r1 << 20))
                    word(0x13 | (rd << 7) | (4 << 12) | (rd << 15) | (1 << 20))
                elif pred == "==":
                    alu_rr("xor", rd, r1, r2)
                    word(0x13 | (rd << 7) | (3 << 12) | (rd << 15) | (1 << 20))  # sltiu 1
                elif pred == "!=":
                    alu_rr("xor", rd, r1, r2)
                    word(0x33 | (rd << 7) | (3 << 12) | (0 << 15) | (rd << 20))  # sltu zero, rd
            elif op == "select":
                rc = reg_num[alloc.assignment[a[0]]]
                ry = reg_num[alloc.assignment[a[1]]]
                rn = reg_num[alloc.assignment[a[2]]]
                done_sel = f"__sel_{len(buf)}"
                if rd == ry:
                    branch(1, rc, 0, done_sel)
                    addi(rd, rn, 0)
                else:
                    addi(rd, rn, 0)
                    branch(0, rc, 0, done_sel)
                    addi(rd, ry, 0)
                labels[done_sel] = len(buf)
            elif op == "bounds_check":
                rln, ridx = reg_num[alloc.assignment[a[0]]], reg_num[alloc.assignment[a[1]]]
                needs_trap = True
                branch(7, ridx, rln, trap_lbl)  # bgeu idx, len, trap
            elif op in {"load8", "load16", "load32", "load64"}:
                load_mem(rd, reg_num[alloc.assignment[a[0]]], int(op[4:]) // 8)
            elif op in {"store8", "store16", "store32", "store64"}:
                store_mem(reg_num[alloc.assignment[a[1]]], reg_num[alloc.assignment[a[0]]], int(op[5:]) // 8)
            elif op == "br":
                emit_phi_copies(blk.label, a[0])
                jump(a[0])
            elif op == "cond_br":
                rc = reg_num[alloc.assignment[a[0]]]
                t_edge = f"__edge_{blk.label}_{a[1]}_{len(buf)}"
                branch(1, rc, 0, t_edge)
                emit_phi_copies(blk.label, a[2])
                jump(a[2])
                labels[t_edge] = len(buf)
                emit_phi_copies(blk.label, a[1])
                jump(a[1])
            elif op == "ret":
                addi(10, reg_num[alloc.assignment[a[0]]], 0)  # a0 = ret
                jump(ret_lbl)
            elif op == "trap":
                needs_trap = True
                jump(trap_lbl)

    labels[ret_lbl] = len(buf)
    if frame:
        for idx, reg in enumerate(used_callee_saved):
            f3 = 2 if xlen == 32 else 3
            off = idx * wbytes
            word(0x03 | (reg << 7) | (f3 << 12) | (2 << 15) | ((off & 0xfff) << 20))
        addi(2, 2, frame)
    half(0x8082)  # c.jr ra
    if needs_trap:
        labels[trap_lbl] = len(buf)
        half(0x9002)  # c.ebreak

    # Resolve B-type and J-type fixups
    for at, kind, tgt, extra in fixups:
        delta = labels[tgt] - at
        if kind == "B":
            f3, rs1, rs2 = extra
            imm = delta
            enc = (0x63 | ((imm >> 11 & 1) << 7) | ((imm >> 1 & 15) << 8)
                   | (f3 << 12) | (rs1 << 15) | (rs2 << 20)
                   | ((imm >> 5 & 63) << 25) | ((imm >> 12 & 1) << 31))
            buf[at:at + 4] = pack("<I", enc)
        else:
            imm = delta
            enc = (0x6f | ((imm >> 12 & 255) << 12) | ((imm >> 11 & 1) << 20)
                   | ((imm >> 1 & 1023) << 21) | ((imm >> 20 & 1) << 31))
            buf[at:at + 4] = pack("<I", enc)

    return bytes(buf), alloc
