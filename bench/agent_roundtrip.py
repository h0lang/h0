"""Measure real MCP edits on the same native compiler. No model, grading or network."""
import argparse
import asyncio
from contextlib import asynccontextmanager
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import statistics
import sys
import time

from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client
import tiktoken

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from h0_patch import apply


# (program, selector, unique old substring, replacement). The document
# operation gets the containing body. Neither client has to generate code.
EDITS = (
    ("agent-budget", "capacity", "c != 0", "c"),
    ("word-frequency", "wfg", "1024", "2048"),
    ("regex", "regex_hex", "?AGa48La57.-a48 a|a32 ?AGa97La102.-a87 16",
     "b{a|32} {a>=48&&a<=57?a-48:b>=97&&b<=102?b-87:16}"),
    ("mcp-server", "mcp_cat", "@Zb( Xa+cdBbd ) 0", "?Zb( Kac KeZb ]fb ) 0"),
)


def digest(data):
    return hashlib.sha256(data).hexdigest()


class Meter:
    def __init__(self, client, encoders):
        self.client = client
        self.encoders = encoders
        self.calls = []

    def measure(self, value):
        packet = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return {encoder.name: len(encoder.encode_ordinary(packet)) for encoder in self.encoders}

    async def invoke(self, name, **kwargs):
        start = time.perf_counter()
        result = await self.client.call_tool(name, kwargs)
        ms = 1000 * (time.perf_counter() - start)
        if result.is_error or result.structured_content is None:
            raise RuntimeError(f"Tool did not complete: {name}")
        self.calls.append(dict(name=name, ms=round(ms, 3),
                               request=self.measure(dict(name=name, arguments=kwargs)),
                               reply=self.measure(result.structured_content),
                               text_reply={enc.name: sum(len(enc.encode_ordinary(t.text)) for t in result.content
                                                        if t.type == "text") for enc in self.encoders}))
        return result.structured_content

    def totals(self, calls, reply="reply"):
        return {enc.name: sum(c[side][enc.name] for c in calls for side in ("request", reply))
                for enc in self.encoders}


@asynccontextmanager
async def connect(root, compiler, source, target, encoders, worker, *, batch_edits=False):
    args = ["-B", str(root / "mcp-compiler.py"), "--compiler", str(compiler), "--toolchain-root", str(root),
            "--compiler-sha256", digest(compiler.read_bytes())]
    if source:
        args.extend(["--document", str(source), "--document-target", target])
    if worker:
        args.append("--worker")
    if batch_edits:
        args.append("--batch-edits")
    keep = ("TEMP", "TMP", "TMPDIR", "PYTHONPATH", "PYTHONPYCACHEPREFIX", "XDG_CACHE_HOME")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    params = StdioServerParameters(command=sys.executable, args=args, env=env, cwd=str(root))
    async with Client(stdio_client(params), mode="auto", cache=None, read_timeout_seconds=30) as client:
        meter = Meter(client, encoders)
        tools = (await client.list_tools()).tools
        definitions = [dict(name=t.name, description=t.description, inputSchema=t.input_schema) for t in tools]
        yield meter, meter.measure(definitions)


async def warm_edits(root, compiler, target, encoders, pairs):
    path = root / "examples" / "agent-budget.h0"
    original = path.read_bytes()
    variants = ("{c && a > b ? (a - b) / c : 0}", "{a <= b || !c ? 0 : (a - b) / c}")
    report = {}
    for worker in (False, True):
        start = time.perf_counter()
        async with connect(root, compiler, path, target, encoders, worker) as (meter, _):
            startup = 1000 * (time.perf_counter() - start)
            samples = []
            for iteration in range(pairs + 1):
                section = await meter.invoke("h0_focus", selector="capacity")
                body = variants[iteration % 2]
                result = await meter.invoke("h0_propose", ref=section["ref"], body=body)
                if not result["accepted"] or result["base_source_sha256"] != section["source_sha256"]:
                    raise ValueError("The compiler did not accept a fresh edit")
                samples.append(round(sum(c["ms"] for c in meter.calls[-2:]), 3))
            final = await meter.invoke("h0_snapshot")
            if not (final["check"]["valid"] and final["check"]["source_sha256"]
                    == result["source_sha256"] == digest(final["source"].encode())
                    and final["base_source_sha256"] == digest(original) == digest(path.read_bytes())):
                raise ValueError("Repeated edits did not match the final snapshot")
            report["worker" if worker else "per_call"] = dict(
                connect_and_list_ms=round(startup, 3), first_pair_ms=samples[0], samples_ms=samples[1:],
                median_pair_ms=round(statistics.median(samples[1:]), 3), final_sha256=result["source_sha256"])
    return report


async def compiler_edit(root, compiler, path, target, encoders, worker, output):
    # The compiler bundle itself is a realistic large document. Exchange
    # one prefix expression for its equivalent infix spelling in fxOp.
    original = path.read_bytes()
    async with connect(root, compiler, path, target, encoders, worker) as (meter, schema):
        focus = await meter.invoke("h0_focus", selector="fxOp")
        before = focus["section"].partition(" ")[2]
        after = before.replace("|S1\t8c", "{(1 << 8) | c}")
        if before == after or original.count(before.encode()) != 1:
            raise ValueError("Compilation example changed")
        result = await meter.invoke("h0_propose", ref=focus["ref"], body=after, reply="patch")
        if not result["accepted"]:
            raise ValueError(result["diagnostic"])
        patch = await meter.invoke("h0_snapshot", patch_only=True)
        full = await meter.invoke("h0_snapshot")
        rebuilt = apply(original, patch)
        if not (rebuilt == apply(original, result) == original.replace(before.encode(), after.encode())
                == full["source"].encode()
                and full["check"]["valid"] and full["check"]["source_sha256"] == digest(rebuilt)
                and result["source_sha256"] == digest(rebuilt) and path.read_bytes() == original):
            raise ValueError("Compiler draft, patch or full snapshot diverged")
        if output:
            with (output / "compiler-draft.h0").open("xb") as dst:
                dst.write(rebuilt)
            with (output / "compiler-patch.json").open("x", encoding="utf-8") as dst:
                json.dump(patch, dst, ensure_ascii=False)
        return dict(original_bytes=len(original), source_sha256=digest(original), draft_sha256=digest(rebuilt),
                    original_tokens={e.name: len(e.encode_ordinary(original.decode())) for e in encoders},
                    schema=schema, calls=meter.calls, patch_snapshot=meter.totals(meter.calls[2:3]),
                    full_snapshot=meter.totals(meter.calls[3:]), inline_patch=meter.totals(meter.calls[:2]),
                    patch_flow=meter.totals(meter.calls[:3]),
                    full_flow=meter.totals(meter.calls[:2] + meter.calls[3:]))


async def measure(args):
    root = args.native_root.resolve(strict=True)
    compiler = root / "build" / ("h0-windows-x64.exe" if os.name == "nt" else "h0-linux-x64")
    encoders = [tiktoken.get_encoding(name) for name in ("o200k_base", "cl100k_base")]
    report = dict(compiler=digest(compiler.read_bytes()), target=args.target, python=platform.python_version(),
                  worker=args.worker, rounds=args.rounds, adapter_sha256=digest((root / "mcp-compiler.py").read_bytes()),
                  host=platform.system(), mcp=version("mcp"), tiktoken=version("tiktoken"), edits=[])
    if args.repeat:
        report["repeated"] = await warm_edits(root, compiler, args.target, encoders, args.repeat)
    if args.compiler_source:
        report["compiler_edit"] = await compiler_edit(root, compiler, args.compiler_source, args.target,
                                                      encoders, args.worker, args.candidates)
    for name, selector, old, new in EDITS:
        path = root / "examples" / (name + ".h0")
        original = path.read_bytes()
        source = original.decode("utf-8")
        if source.count(old) != 1:
            raise ValueError(f"The edit anchor changed in {name}")
        expected = source.replace(old, new)
        data = dict(program=name, selector=selector, source_sha256=digest(original),
                    candidate_sha256=digest(expected.encode()))
        for mode in ("stateless", "document", "inline_patch", "snapshot", "patch"):
            records = []
            for _ in range(args.rounds):
                doc = path if mode != "stateless" else None
                async with connect(root, compiler, doc, args.target, encoders, args.worker) as (meter, schema):
                    if doc:
                        ctx = await meter.invoke("h0_focus", selector=selector)
                        body = ctx["section"].partition(" ")[2].replace(old, new)
                        flags = {"reply": "source"} if mode == "document" else (
                            {"reply": "patch"} if mode == "inline_patch" else {})
                        change = await meter.invoke("h0_propose", ref=ctx["ref"], body=body, **flags)
                        if not change["accepted"]:
                            raise ValueError(change["diagnostic"])
                        if mode == "inline_patch":
                            out = dict(change, source=apply(original, change).decode())
                        elif mode == "patch":
                            out = await meter.invoke("h0_snapshot", patch_only=True)
                            out["source"] = apply(original, out).decode()
                        else:
                            out = change if mode == "document" else await meter.invoke("h0_snapshot")
                    else:
                        check = await meter.invoke("h0_check_source", source=source, target=args.target)
                        out = await meter.invoke("h0_replace_and_check", source=source, target=args.target,
                                                 expected_source_sha256=check["source_sha256"], old=old, new=new)
                    if mode not in ("document", "inline_patch") and not (out["check"]["valid"]
                                                   and out["check"]["source_sha256"] == out["source_sha256"]):
                        raise ValueError(f"Invalid or stale check for {name}")
                    if not (out["source"] == expected and out["source_sha256"] == data["candidate_sha256"]
                            and out["base_source_sha256"] == data["source_sha256"] == digest(path.read_bytes())):
                        raise ValueError(f"Unmatched source, check or result for {name}")
                    records.append(dict(tokens=meter.totals(meter.calls), calls=meter.calls,
                                        text_tokens=meter.totals(meter.calls, "text_reply"),
                                        ms=sum(c["ms"] for c in meter.calls)))
            data[mode] = dict(schema=schema, median_ms=statistics.median(r["ms"] for r in records),
                              median_text_tokens={e.name: statistics.median(r["text_tokens"][e.name] for r in records)
                                                  for e in encoders},
                              median_tokens={e.name: statistics.median(r["tokens"][e.name] for r in records)
                                             for e in encoders}, records=records)
        if args.candidates:
            with (args.candidates / path.name).open("xb") as file:
                file.write(expected.encode())
        report["edits"].append(data)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native-root", required=True, type=Path, help="Self-hosted native H0 checkout")
    parser.add_argument("--candidates", type=Path, help="Existing directory for new candidate files")
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--worker", action="store_true", help="Reuse the native compiler for both clients")
    parser.add_argument("--compiler-source", type=Path, help="Also edit build/stage1.h0 and reconstruct its patch")
    parser.add_argument("--repeat", type=int, default=0, help="Also compare warm document edits in one connection")
    parser.add_argument("--target", choices=("windows", "linux"), default="windows" if os.name == "nt" else "linux")
    args = parser.parse_args()
    if args.rounds < 1 or args.repeat < 0:
        parser.error("--rounds must be positive and --repeat nonnegative")
    print(json.dumps(asyncio.run(measure(args)), indent=2))
