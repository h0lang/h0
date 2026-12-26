"""Replay recorded scalar completions as checked edits of a multi-function CSV tool.

The default mode only reconstructs patches. --run-local also compiles and runs
the programs. Use it only with trusted local captures and a trusted toolchain.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import subprocess

from agent_decode import METRICS, hash_file, pure_body
from agent_roundtrip import apply, connect, digest


NAMES = tuple(name for name, _, _ in METRICS)


def counts(traffic):
    for case in traffic["edits"]:
        for full, patch in zip(case["stateless"]["records"], case["inline_patch"]["records"], strict=True):
            for key in ("o200k_base", "cl100k_base"):
                yield full["tokens"][key], patch["tokens"][key], case["inline_patch"]["schema"][key]


def draft(source, helpers):
    # Keep the real application entry, argument guards and CSV formatting.
    # Omit all seven hand-authored arithmetic bodies in the initial document.
    entry = next(line for line in source.splitlines() if line.startswith("3 "))
    imports = ">+1S" if helpers else ">+1"
    return ("\n".join([imports, entry, *(f"3{name} 0" for name in NAMES)]) + "\n").encode()


def execute(root, compiler, folder, label, source, rows):
    win = os.name == "nt"
    binary = subprocess.run([compiler, "0" if win else "1"], cwd=root, input=source, capture_output=True,
                            check=True, timeout=30).stdout
    path = folder / (label + (".exe" if win else ""))
    path.write_bytes(binary)
    path.chmod(0o755)
    actual = {}
    for row in dict.fromkeys(rows):
        proc = subprocess.run([path, *map(str, row)], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=5, cwd=folder)
        if proc.returncode or proc.stderr:
            raise RuntimeError(f"Could not produce the CSV for {label}")
        fields = proc.stdout.rstrip(b"\r\n").split(b",")
        if len(fields) != len(NAMES) or not all(value.isdigit() for value in fields):
            raise ValueError(f"Malformed CSV in {label}")
        actual[row] = list(map(int, fields))
    values = [actual[row] for row in rows]
    (folder / (label + ".csv")).write_text(
        "a,b,c," + ",".join(NAMES) + "\n" +
        "".join(",".join(map(str, [*row, *v])) + "\n" for row, v in zip(rows, values)),
        encoding="utf-8", newline="\n")
    return values, digest(binary)


async def replay(args):
    root = args.native_root.resolve(strict=True)
    folder = args.output.resolve()
    capture = json.loads(args.decoded.read_bytes())
    if capture["traffic_sha256"] != hash_file(args.traffic):
        raise ValueError("Supply the same raw traffic used for generation")
    rows = list(counts(json.loads(args.traffic.read_bytes())))
    if not rows or any(not (0 < b <= a < 2**56 and 0 < c < 2**56) for a, b, c in rows):
        raise ValueError("Traffic outside the application domain")
    baseline = (root / "examples/agent-traffic.h0").read_bytes()
    target = "windows" if os.name == "nt" else "linux"
    compiler = root / "build" / ("h0-windows-x64.exe" if target == "windows" else "h0-linux-x64")
    folder.mkdir(parents=True, exist_ok=False)
    result = dict(target=target, compiler_sha256=hash_file(compiler), decoded_sha256=hash_file(args.decoded),
                  traffic_sha256=hash_file(args.traffic), source_sha256=digest(baseline), rows=len(rows),
                  distinct_rows=len(set(rows)), variants={})
    if args.run_local:
        original, result["reference_binary"] = execute(root, compiler, folder, "authored", baseline, rows)
        if original != [[op(*row) for _, _, op in METRICS] for row in rows]:
            raise ValueError("Authored program does not reproduce the traffic summaries")
    for variant in ("prefix", "formula", "helpers", "brief"):
        outputs = [r for r in capture["measurements"] if r["variant"] == variant]
        if not outputs:
            continue
        if tuple(r["name"] for r in outputs) != NAMES:
            raise ValueError("Unexpected metric order or count")
        start = draft(baseline.decode("utf-8"), variant in ("helpers", "brief"))
        path = folder / (variant + "-initial.h0")
        path.write_bytes(start)
        current = start
        changes = []
        async with connect(root, compiler, path, target, [], True) as (client, _):
            for row in outputs:
                name = row["name"]
                body = row["generated"]
                if not row["complete"] or not row["accepted"] or not pure_body(body, variant):
                    raise ValueError(f"Incomplete source for {variant}/{name}")
                state = await client.invoke("h0_focus", selector=name)
                if state["source_sha256"] != digest(current) or state["section"] != f"3{name} 0":
                    raise ValueError("Unexpected focused section")
                accepted = await client.invoke("h0_propose", ref=state["ref"], body=body, reply="patch")
                if not accepted["accepted"]:
                    raise ValueError(accepted["diagnostic"])
                current = apply(current, accepted)
                changes.append(dict(name=name, base_source_sha256=accepted["base_source_sha256"],
                                    source_sha256=digest(current), edits=accepted["edits"]))
            patch = await client.invoke("h0_snapshot", patch_only=True)
            full = await client.invoke("h0_snapshot")
            if not (apply(start, patch) == current == full["source"].encode("utf-8")
                    and full["check"]["valid"] and full["check"]["source_sha256"] == digest(current)
                    and path.read_bytes() == start):
                raise ValueError("Final snapshot differs from the host reconstruction")
        (folder / (variant + ".h0")).write_bytes(current)
        (folder / (variant + "-patch.json")).write_text(json.dumps(patch, indent=2), encoding="utf-8")
        record = dict(proposals=len(changes), changes=changes, draft_sha256=digest(current),
                      calls=len(client.calls), cumulative_ranges=len(patch["edits"]))
        if args.run_local:
            values, record["binary_sha256"] = execute(root, compiler, folder, variant, current, rows)
            agreement = {name: sum(a[i] == b[i] for a, b in zip(original, values)) for i, name in enumerate(NAMES)}
            record["matched_rows"] = agreement
            record["exact_columns"] = sum(v == len(rows) for v in agreement.values())
            record["same_as_single_expressions"] = all(agreement[o["name"]] == o["matched_rows"] for o in outputs)
        result["variants"][variant] = record
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("native-root", "traffic", "decoded", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--run-local", action="store_true", help="Compile and run only trusted local records")
    print(json.dumps(asyncio.run(replay(parser.parse_args())), indent=2))
