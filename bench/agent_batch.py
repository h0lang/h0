"""Compare one checked group with seven individual edits from the frozen H0 traffic replay."""
import argparse
import asyncio
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
from statistics import median

import tiktoken

from agent_replay import NAMES, draft
from agent_roundtrip import apply, connect, digest


async def edit(client, grouped, base, bodies):
    first = len(client.calls)
    candidate = base
    if grouped:
        focus = await client.invoke("h0_focus_many", selectors=list(bodies))
        sections = {name: f"3{name} {body}" for name, body in bodies.items()}
        update = await client.invoke("h0_propose_many", ref=focus["ref"], sections=sections, reply="patch")
        candidate = apply(candidate, update)
    else:
        for name, body in bodies.items():
            focus = await client.invoke("h0_focus", selector=name)
            update = await client.invoke("h0_propose", ref=focus["ref"], body=body, reply="patch")
            candidate = apply(candidate, update)
    calls = client.calls[first:]
    metrics = dict(calls=len(calls), ms=round(sum(c["ms"] for c in calls), 3), **client.totals(calls))
    return candidate, metrics


async def measure_variant(root, exe, target, path, encoders, bodies, expected, rounds):
    original = path.read_bytes()
    records = {"single": [], "group": []}
    first_edit = {}
    async with (connect(root, exe, path, target, encoders, True) as (single, schema),
                connect(root, exe, path, target, encoders, True, batch_edits=True) as (group, extra)):
        order = [("single", single), ("group", group)]
        for iteration in range(rounds + 1):
            for name, client in order:
                candidate, metrics = await edit(client, name == "group", original, bodies)
                # Keep both verification and restoration outside the measured calls.
                snapshot = await client.invoke("h0_snapshot", patch_only=True)
                if apply(original, snapshot) != candidate or digest(candidate) != expected:
                    raise ValueError("Replay and checked patch differ")
                if iteration:
                    records[name].append(metrics)
                else:
                    first_edit[name] = metrics
                if iteration < rounds:
                    restored, _ = await edit(client, name == "group", candidate, dict.fromkeys(bodies, "0"))
                    if restored != original:
                        raise ValueError("Original draft was not restored")
            order.reverse()
    if path.read_bytes() != original:
        raise ValueError("The input file changed during replay")
    medians = {mode: {metric: median(r[metric] for r in rows) for metric in rows[0]}
               for mode, rows in records.items()}
    return dict(original_sha256=digest(original), draft_sha256=expected,
                schema=dict(single=schema, group=extra), first_edit=first_edit, medians=medians, rounds=records)


async def measure(args):
    root = args.native_root.resolve(strict=True)
    output = args.output.resolve()
    target = "windows" if os.name == "nt" else "linux"
    exe = root / "build" / ("h0-windows-x64.exe" if target == "windows" else "h0-linux-x64")
    baseline = (root / "examples/agent-traffic.h0").read_bytes()
    capture = args.decoded.read_bytes()
    replay = args.replay.read_bytes()
    reference = json.loads(replay)
    if reference["decoded_sha256"] != digest(capture) or reference["source_sha256"] != digest(baseline):
        raise ValueError("Replay must match the supplied model capture and application")
    encoders = [tiktoken.get_encoding(name) for name in ("o200k_base", "cl100k_base")]
    output.mkdir(parents=True, exist_ok=False)
    tools = ("mcp-compiler.py", "h0_patch.py", "bench/agent_roundtrip.py", "bench/agent_batch.py")
    report = dict(target=target, machine=platform.machine(), python=platform.python_version(),
                  mcp=version("mcp"), tiktoken=version("tiktoken"), rounds=args.rounds,
                  compiler_sha256=digest(exe.read_bytes()), replay_sha256=digest(replay),
                  tools={name: digest((root / name).read_bytes()) for name in tools}, variants={})
    if not reference["variants"]:
        raise ValueError("Supply a replay with recorded edits")
    measurements = json.loads(capture)["measurements"]
    for name, recorded in reference["variants"].items():
        outputs = [r for r in measurements if r["variant"] == name]
        if name not in ("prefix", "formula", "helpers", "brief") or tuple(r["name"] for r in outputs) != NAMES:
            raise ValueError("Unexpected application or function order")
        bodies = {r["name"]: r["generated"] for r in outputs}
        path = output / (name + ".h0")
        path.write_bytes(draft(baseline.decode("utf-8"), name in ("helpers", "brief")))
        report["variants"][name] = await measure_variant(
            root, exe, target, path, encoders, bodies, recorded["draft_sha256"], args.rounds)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("native-root", "decoded", "replay", "output"):
        parser.add_argument("--" + option, type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=5)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("Use at least one measured round")
    print(json.dumps(asyncio.run(measure(args)), indent=2))
