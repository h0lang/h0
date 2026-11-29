"""Regression tests for embedded H0 optimizations:
  1. Static stack budget (--max-stack), recursion cycle detection, and --no-alloc proofs
  2. --opt=size Flash reduction + Unicorn semantic parity (Thumb-2 & RV64IMC)
  3. H0-MIR SSA passes (SCCP/GVN/BCE/LICM/DCE) + Compressed-ISA Linear-Scan + RV32IMC/RV64IMC Unicorn execution
  4. Tier-1 Immutable Core Glyphs (--tier1) & verified Rust->H0 LoRA dataset pipeline
"""
import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import h0
from h0_mir import emit_mir_riscv, interpret_mir, linear_scan_allocate, lower_to_mir, optimize_mir
from h0_rust_modules import load as load_rust
from h0_rv64 import compile_text as rv64_text
from h0_stack import analyze_stack, check_no_alloc, enforce_stack_budget
from h0_syntax import H0Error, Parser, to_ir
from h0_tape import Tape
from h0_thumb import compile_text as thumb_text
from h0_tier1 import classify_source_glyphs, pack_tier1
from unicorn import UC_ARCH_ARM, UC_ARCH_RISCV, UC_MODE_RISCV32, UC_MODE_RISCV64, UC_MODE_THUMB, Uc
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_SP
from unicorn.riscv_const import (UC_RISCV_REG_A0, UC_RISCV_REG_A1, UC_RISCV_REG_A2, UC_RISCV_REG_A3,
                                 UC_RISCV_REG_RA, UC_RISCV_REG_SP)

ROOT = Path(__file__).resolve().parent

INLINE_RUST_SAMPLES = {
    "bulk.rs": (
        "pub fn bulk_edit(output: &mut [u8], input: &[u8], pivot: u64) -> u64 {\n"
        "    let (left, right) = output.split_at_mut(pivot as usize);\n"
        "    left.fill(165u8);\n"
        "    right.copy_from_slice(input);\n"
        "    let end = (output.len() as u64).wrapping_sub(1);\n"
        "    let dest = pivot.wrapping_add(1);\n"
        "    output.copy_within(pivot as usize..end as usize, dest as usize);\n"
        "    u64::from(output[0]) + u64::from(output[dest as usize])\n"
        "}\n"
    ),
    "find_zero.rs": (
        "pub fn find_zero(data: &[u8]) -> u64 {\n"
        "    match data.iter().position(|&b| b == 0) {\n"
        "        Some(i) => i as u64,\n"
        "        None => u64::MAX,\n"
        "    }\n"
        "}\n"
    ),
    "max_byte.rs": (
        "pub fn max_byte(data: &[u8]) -> u64 {\n"
        "    let mut best = 0u64;\n"
        "    for &b in data {\n"
        "        if (b as u64) > best { best = b as u64; }\n"
        "    }\n"
        "    best\n"
        "}\n"
    ),
}


def run_rv(code, off, xlen, args):
    mu = Uc(UC_ARCH_RISCV, UC_MODE_RISCV32 if xlen == 32 else UC_MODE_RISCV64)
    base, data, stack = 0x10000, 0x20000, 0x30000
    mu.mem_map(base, 0x10000)
    mu.mem_map(data, 0x10000)
    mu.mem_map(stack, 0x10000)
    mu.mem_write(base, code)
    mu.reg_write(UC_RISCV_REG_SP, stack + 0x8000)
    mu.reg_write(UC_RISCV_REG_RA, base + 0xff00)
    regs = (UC_RISCV_REG_A0, UC_RISCV_REG_A1, UC_RISCV_REG_A2, UC_RISCV_REG_A3)
    slot, doff = 0, 0
    for arg in args:
        if isinstance(arg, (bytes, bytearray)):
            mu.mem_write(data + doff, arg)
            mu.reg_write(regs[slot], data + doff)
            mu.reg_write(regs[slot + 1], len(arg))
            slot += 2
            doff += 0x1000
        else:
            mu.reg_write(regs[slot], arg)
            slot += 1
    mu.emu_start(base + off, base + 0xff00)
    return mu.reg_read(UC_RISCV_REG_A0)


def run_thumb_1view(code, off, payload):
    mu = Uc(UC_ARCH_ARM, UC_MODE_THUMB)
    base, data, stack = 0x10000, 0x20000, 0x30000
    mu.mem_map(base, 0x10000)
    mu.mem_map(data, 0x10000)
    mu.mem_map(stack, 0x10000)
    mu.mem_write(base, code)
    mu.mem_write(data, payload)
    mu.reg_write(UC_ARM_REG_SP, stack + 0x8000)
    mu.reg_write(UC_ARM_REG_LR, (base + 0xff00) | 1)
    mu.reg_write(UC_ARM_REG_R0, data)
    mu.reg_write(UC_ARM_REG_R2, len(payload))
    mu.reg_write(UC_ARM_REG_R3, 0)
    mu.emu_start((base + off) | 1, base + 0xff00)
    return mu.reg_read(UC_ARM_REG_R0) | (mu.reg_read(UC_ARM_REG_R1) << 32)


class EmbeddedOptimizationTests(unittest.TestCase):
    def test_stack_budget_and_no_alloc_proofs(self):
        fns = Parser("leaf(a:b){s=0;@i:a[]{s+=a[i]}^s} report(a:b){^leaf(a)+1}", "stack-test").parse()
        check_no_alloc(fns)
        rep_thumb = analyze_stack(fns, backend="thumb", opt="size")
        self.assertFalse(rep_thumb.uses_alloc)
        self.assertIsNotNone(rep_thumb.worst_bytes)
        enforce_stack_budget(rep_thumb, rep_thumb.worst_bytes)
        with self.assertRaisesRegex(H0Error, "static stack budget exceeded"):
            enforce_stack_budget(rep_thumb, rep_thumb.worst_bytes - 1)

        owned = Parser("main(n){b=[n];^b[]}", "owned-test").parse()
        with self.assertRaisesRegex(H0Error, "--no-alloc violated"):
            check_no_alloc(owned)

    def test_recursion_cycle_vs_tail_recursion(self):
        rec = Parser("a(n){?!n{^0}^1+b(n-1)} b(n){?!n{^0}^1+a(n-1)}", "rec").parse()
        for backend in ("thumb", "rv64", "x64"):
            rep = analyze_stack(rec, backend=backend)
            self.assertIsNone(rep.worst_bytes)
            self.assertTrue(rep.unbounded_cycles)
            with self.assertRaisesRegex(H0Error, "unbounded recursion cycle"):
                enforce_stack_budget(rep, 4096)

        tail = Parser("fact(n,acc){?!n{^acc}^fact(n-1,acc*n)}", "tail").parse()
        for backend in ("thumb", "rv64", "x64"):
            rep = analyze_stack(tail, backend=backend)
            self.assertIsNotNone(rep.worst_bytes)
            self.assertLessEqual(rep.worst_bytes, 128)

    def test_opt_size_reduces_flash_and_preserves_unicorn_semantics(self):
        payload = bytes((i * 29 + 3) & 255 for i in range(97))
        with TemporaryDirectory() as tmp:
            paths = []
            for name, code in INLINE_RUST_SAMPLES.items():
                p = Path(tmp) / name
                p.write_text(code, encoding="utf-8")
                paths.append(p)
            for p in paths:
                fns = load_rust(p)
                for backend in ("thumb", "rv64"):
                    r_spd = analyze_stack(fns, backend=backend, opt="speed")
                    r_sz = analyze_stack(fns, backend=backend, opt="size")
                    self.assertLess(r_sz.total_code_bytes, r_spd.total_code_bytes, (p.name, backend))

                c_spd, s_spd = rv64_text(fns, opt="speed")
                c_sz, s_sz = rv64_text(fns, opt="size")
                t_spd, ts_spd = thumb_text(fns, opt="speed")
                t_sz, ts_sz = thumb_text(fns, opt="size")
                for fn in fns:
                    if fn.kind != "fn" or fn.internal or len(fn.args[1]) != 1 or fn.byte_params != (0,) or fn.tagged_signature:
                        continue
                    sym = "h0_" + fn.args[0]
                    if sym in s_spd:
                        self.assertEqual(run_rv(c_spd, s_spd[sym][0], 64, [payload]),
                                         run_rv(c_sz, s_sz[sym][0], 64, [payload]), (p.name, sym, "rv64"))
                    if sym in ts_spd:
                        self.assertEqual(run_thumb_1view(t_spd, ts_spd[sym][0], payload),
                                         run_thumb_1view(t_sz, ts_sz[sym][0], payload), (p.name, sym, "thumb"))

    def test_mir_passes_regalloc_and_rv32imc_rv64imc_execution(self):
        src = (
            "sum_mod(a:b){s=0;@i:a[]{s+=a[i]%1000}^s}\n"
            "xor_pair(a:b,b:b){n=select(a[]<b[],a[],b[]);s=0;@i:n{s+=a[i]^b[i]}^s}\n"
            "weighted(a:b,k){s=0;@i:a[]{m=k*4;s+=a[i]+m}^s}\n"
            "fib(n){a=0;b=1;@i:n{t=a+b;a=b;b=t}^a}\n"
        )
        fns = Parser(src, "mir-test").parse()
        da = bytes([10, 20, 30, 40, 255, 7, 13, 99, 128, 1])
        db = bytes([5, 15, 25, 35, 100, 200, 11, 22])
        inputs = {"sum_mod": [da], "xor_pair": [da, db], "weighted": [da, 7], "fib": [20]}
        for fn in fns:
            name = fn.args[0]
            raw = lower_to_mir(fn)
            opt = optimize_mir(copy.deepcopy(raw))
            v_raw = interpret_mir(raw, inputs[name])
            v_opt = interpret_mir(opt, inputs[name])
            self.assertEqual(v_raw, v_opt, name)
            if name in {"sum_mod", "xor_pair", "weighted"}:
                self.assertGreaterEqual(opt.stats["bce_eliminated"], 1, name)
            if name == "weighted":
                self.assertGreaterEqual(opt.stats["licm_hoisted"], 2)
            for xlen in (32, 64):
                code, alloc = emit_mir_riscv(opt, xlen=xlen)
                self.assertEqual(alloc.spill_slots, 0)
                self.assertGreaterEqual(alloc.compressed_ratio, 0.75)
                self.assertEqual(run_rv(code, 0, xlen, inputs[name]), v_opt, (name, xlen))
            thumb_alloc = linear_scan_allocate(opt, target="thumb")
            self.assertGreaterEqual(thumb_alloc.compressed_ratio, 0.75)

    def test_tier1_glyphs_and_lora_dataset_pipeline(self):
        sample = "긴 BaSb2\n2f'a c수 다<bc왕탈a0c\n"
        sample_fns = Tape(sample, Path("sample.h0")).parse()
        tier1 = pack_tier1(sample)
        t1, t2 = classify_source_glyphs(tier1)
        self.assertTrue(len(t1) > 0)
        self.assertEqual(t2, ())
        self.assertEqual(to_ir(Tape(tier1, Path("sample.h0")).parse()), to_ir(sample_fns))

        from tools.lora_dataset import main as lora_main
        with TemporaryDirectory() as tmp:
            rs1 = Path(tmp) / "bulk.rs"
            rs2 = Path(tmp) / "max_byte.rs"
            rs1.write_text(INLINE_RUST_SAMPLES["bulk.rs"], encoding="utf-8")
            rs2.write_text(INLINE_RUST_SAMPLES["max_byte.rs"], encoding="utf-8")
            out = Path(tmp) / "lora.jsonl"
            self.assertEqual(lora_main([str(rs1), str(rs2), "-o", str(out)]), 0)
            lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
            self.assertGreaterEqual(len(lines), 4)
            for rec in lines:
                self.assertIn("messages", rec)
                self.assertIn("metrics", rec)


if __name__ == "__main__":
    unittest.main(verbosity=2)
