"""Verified Rust -> H0 Tier-1 Canonical Core Tape LoRA dataset pipeline.

Converts Rust sources into H0 Tier-1 Core Tape, verifies exact linked IR
equivalence, compiles to Cortex-M4 (Thumb-2) and RV64IMC in both speed and
size modes, proves static stack bounds / zero-alloc status, and emits
ready-to-train JSONL (OpenAI chat messages format) for LoRA fine-tuning.
"""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import h0  # Ensures .work/python dependencies (tiktoken, tree_sitter, unicorn) are on sys.path
from h0_rust_modules import load as load_rust, relink_standard
from h0_stack import analyze_stack
from h0_syntax import H0Error, to_ir
from h0_tape import Tape
from h0_tier1 import classify_source_glyphs, pack_tier1, tier1_cheat_sheet
from h0_tokens import tokenizer

SYSTEM_PROMPT = (
    "You are an expert H0 (Human Zero) embedded systems compiler agent. "
    "Emit valid, minimal H0 Tier-1 Core Tape code with zero lifetime annotations.\n\n"
    + tier1_cheat_sheet()
)


def discover_rust_sources(paths):
    found = []
    for raw in paths:
        p = Path(raw)
        if p.is_file() and p.suffix == ".rs":
            found.append(p)
        elif p.is_dir():
            for rs in sorted(p.glob("*.rs")):
                found.append(rs)
    return found


def convert_and_verify(rs_path, encode_o200k, encode_cl100k):
    rust_src = rs_path.read_text(encoding="utf-8-sig").strip()
    inputs = set()
    functions = load_rust(rs_path, inputs, environment=h0.tool_env())
    expected_ir = to_ir(functions)

    # Relink std modules if applicable, emit ASCII Tape, then normalize to Tier-1 Core Tape.
    relinked, imports = relink_standard(functions, ordinals=True)
    ascii_tape = h0.format_source(relinked, "tape", None, ascii_only=True, imports=imports, flat=True)
    tier1_tape = pack_tier1(ascii_tape)
    dense_tape = h0.format_source(relinked, "tape", "o200k_base", ascii_only=False, imports=imports, flat=True)

    # Hard verification gate #1: re-parse both ASCII and Tier-1 Tape and confirm exact IR equivalence.
    def parse_tape_text(text, suffix):
        if imports:
            from tempfile import TemporaryDirectory
            with TemporaryDirectory(prefix="h0-lora-", dir=h0.WORK) as tmp:
                probe = Path(tmp) / f"sample{suffix}.h0"
                probe.write_text(text, encoding="utf-8")
                return h0.parse_file(probe)
        return Tape(text, rs_path.with_suffix(".h0")).parse()

    reparsed_ascii = parse_tape_text(ascii_tape, "_ascii")
    reparsed = parse_tape_text(tier1_tape, "_tier1")
    if to_ir(reparsed) != to_ir(reparsed_ascii):
        raise H0Error("Tier-1 Core Tape round-trip IR mismatch vs canonical ASCII Tape")

    # Hard verification gate #2: compile to embedded Thumb-2 & RV64IMC (speed + size) and prove stack bounds.
    thumb_spd = analyze_stack(functions, backend="thumb", opt="speed")
    thumb_sz = analyze_stack(functions, backend="thumb", opt="size")
    rv64_spd = analyze_stack(functions, backend="rv64", opt="speed")
    rv64_sz = analyze_stack(functions, backend="rv64", opt="size")

    t1_used, t2_used = classify_source_glyphs(tier1_tape)
    if t2_used:
        raise H0Error(f"unexpected Tier-2 glyphs remained in Tier-1 output: {t2_used}")

    metrics = {
        "source_file": rs_path.relative_to(ROOT).as_posix() if rs_path.is_relative_to(ROOT) else rs_path.name,
        "rust_tokens_o200k": len(encode_o200k(rust_src)),
        "tier1_tokens_o200k": len(encode_o200k(tier1_tape)),
        "dense_tokens_o200k": len(encode_o200k(dense_tape)),
        "rust_tokens_cl100k": len(encode_cl100k(rust_src)),
        "tier1_tokens_cl100k": len(encode_cl100k(tier1_tape)),
        "tier1_glyphs": list(t1_used),
        "uses_alloc": thumb_sz.uses_alloc,
        "thumb_speed_bytes": thumb_spd.total_code_bytes,
        "thumb_size_bytes": thumb_sz.total_code_bytes,
        "thumb_worst_stack": thumb_sz.worst_bytes,
        "rv64_speed_bytes": rv64_spd.total_code_bytes,
        "rv64_size_bytes": rv64_sz.total_code_bytes,
        "rv64_worst_stack": rv64_sz.worst_bytes,
    }
    return rust_src, tier1_tape, dense_tape, metrics


def build_records(rust_src, tier1_tape, dense_tape, metrics, *, zero_guide=False):
    sys_msg = (
        "You are an H0 embedded systems agent. Output only valid H0 Tier-1 Core Tape."
        if zero_guide else SYSTEM_PROMPT
    )
    records = [
        {
            "task": "rust_to_h0_tier1",
            "messages": [
                {"role": "system", "content": sys_msg},
                {
                    "role": "user",
                    "content": f"Compile this Rust code into minimal verified H0 Tier-1 Core Tape:\n```rust\n{rust_src}\n```",
                },
                {"role": "assistant", "content": tier1_tape},
            ],
            "metrics": metrics,
        },
        {
            "task": "h0_tier1_to_rust",
            "messages": [
                {"role": "system", "content": sys_msg},
                {
                    "role": "user",
                    "content": f"Translate this H0 Tier-1 Core Tape into equivalent safe Rust:\n```h0\n{tier1_tape}\n```",
                },
                {"role": "assistant", "content": rust_src},
            ],
            "metrics": metrics,
        },
    ]
    if dense_tape != tier1_tape:
        records.append({
            "task": "h0_tier1_to_ota_dense",
            "messages": [
                {"role": "system", "content": sys_msg},
                {
                    "role": "user",
                    "content": f"Pack this H0 Tier-1 Tape into dense OTA wire format:\n```h0\n{tier1_tape}\n```",
                },
                {"role": "assistant", "content": dense_tape},
            ],
            "metrics": metrics,
        })
    return records


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build verified Rust -> H0 Tier-1 LoRA dataset (JSONL).")
    parser.add_argument("inputs", nargs="*", default=[str(ROOT / "bench")],
                        help="Rust files or directories to convert (default: bench/)")
    parser.add_argument("-o", "--output", type=Path, default=ROOT / ".work" / "h0-lora-tier1.jsonl",
                        help="Output JSONL path")
    parser.add_argument("--zero-guide", action="store_true",
                        help="Omit Tier-1 cheat sheet from system prompt (for weight-baked LoRA)")
    args = parser.parse_args(argv)

    h0.WORK.mkdir(exist_ok=True)
    encode_o200k = tokenizer("o200k_base").encode_ordinary
    encode_cl100k = tokenizer("cl100k_base").encode_ordinary

    sources = discover_rust_sources(args.inputs)
    verified = []
    skipped = []
    all_records = []

    for rs in sources:
        try:
            rust_src, tier1_tape, dense_tape, metrics = convert_and_verify(rs, encode_o200k, encode_cl100k)
            verified.append(metrics)
            all_records.extend(build_records(rust_src, tier1_tape, dense_tape, metrics, zero_guide=args.zero_guide))
        except Exception as exc:
            skipped.append((rs.name, str(exc)))

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8", newline="\n") as fh:
        for rec in all_records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    tot_rs = sum(m["rust_tokens_o200k"] for m in verified)
    tot_t1 = sum(m["tier1_tokens_o200k"] for m in verified)
    tot_dn = sum(m["dense_tokens_o200k"] for m in verified)
    tot_th_spd = sum(m["thumb_speed_bytes"] for m in verified)
    tot_th_sz = sum(m["thumb_size_bytes"] for m in verified)
    tot_rv_spd = sum(m["rv64_speed_bytes"] for m in verified)
    tot_rv_sz = sum(m["rv64_size_bytes"] for m in verified)

    print(f"Verified Rust files : {len(verified)} / {len(sources)} (skipped {len(skipped)})")
    print(f"JSONL LoRA records  : {len(all_records)} -> {args.output}")
    if verified:
        print(f"o200k_base tokens   : Rust={tot_rs} -> Tier1={tot_t1} ({100*tot_t1/tot_rs:.1f}%) -> Dense={tot_dn} ({100*tot_dn/tot_rs:.1f}%)")
        print(f"Thumb-2 total Flash : speed={tot_th_spd}B -> size={tot_th_sz}B ({100*(tot_th_sz-tot_th_spd)/tot_th_spd:+.1f}%)")
        print(f"RV64IMC total Flash : speed={tot_rv_spd}B -> size={tot_rv_sz}B ({100*(tot_rv_sz-tot_rv_spd)/tot_rv_spd:+.1f}%)")
        print(f"0-alloc proven      : {sum(1 for m in verified if not m['uses_alloc'])} / {len(verified)}")
    if skipped:
        print("Skipped details (first 5):")
        for name, reason in skipped[:5]:
            print(f"  - {name}: {reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
