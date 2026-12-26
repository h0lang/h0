"""Time full paginated index walks on one source with two H0 document adapters."""
import argparse
import asyncio
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
from statistics import median

from agent_roundtrip import connect, digest


async def walk(client, source_hash):
    rows = []
    start = len(client.calls)
    while True:
        page = await client.invoke("h0_index", offset=len(rows))
        if page["source_sha256"] != source_hash or not page["sections"]:
            raise ValueError("Changed source or missing page")
        rows.extend(page["sections"])
        if len(rows) == page["count"]:
            break
        if len(rows) > page["count"]:
            raise ValueError("Section count changed during traversal")
    calls = client.calls[start:]
    return rows, dict(pages=len(calls), ms=round(sum(c["ms"] for c in calls), 3))


async def measure(args):
    after = args.native_root.resolve(strict=True)
    before = args.before_root.resolve(strict=True)
    target = "windows" if os.name == "nt" else "linux"
    exe = after / "build" / ("h0-windows-x64.exe" if target == "windows" else "h0-linux-x64")
    source = (args.source or after / "build/stage1.h0").resolve(strict=True)
    data = source.read_bytes()
    source_hash = digest(data)
    results = dict(target=target, python=platform.python_version(), mcp=version("mcp"),
                   compiler_sha256=digest(exe.read_bytes()), source_sha256=source_hash, source_bytes=len(data),
                   rounds=args.rounds, adapters={}, first_walk={}, samples_ms={})
    for name, root in (("before", before), ("after", after)):
        results["adapters"][name] = digest((root / "mcp-compiler.py").read_bytes())
        results["samples_ms"][name] = []
    expected = None
    async with (connect(before, exe, source, target, [], True) as (old, _),
                connect(after, exe, source, target, [], True) as (new, _)):
        order = [("before", old), ("after", new)]
        for run in range(args.rounds + 1):
            for label, client in order:
                rows, sample = await walk(client, source_hash)
                if expected is None:
                    expected = rows
                elif rows != expected:
                    raise ValueError("The two indexes differ")
                if run:
                    results["samples_ms"][label].append(sample["ms"])
                else:
                    results["first_walk"][label] = sample
            order.reverse()
    results["sections"] = len(expected)
    results["index_sha256"] = digest(("\n".join(expected) + "\n").encode())
    results["median_ms"] = {k: median(v) for k, v in results["samples_ms"].items()}
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native-root", type=Path, required=True)
    parser.add_argument("--before-root", type=Path, required=True)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--rounds", type=int, default=5)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("Use at least one measured round")
    print(json.dumps(asyncio.run(measure(args)), indent=2))
