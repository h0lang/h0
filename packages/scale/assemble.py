"""Build both host previews from the pinned H0 source and matching compilers."""
import argparse
from datetime import datetime, timezone
import gzip
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import platform
import subprocess
import sys
import tarfile
import zipfile


SOURCE = "1b6c73c789be37f606a5c377ae0741b1301a9915"
STEM = "h0-agent-scale-x64"
STAMP = datetime(2026, 12, 27, tzinfo=timezone.utc)
BUILD = {
    "build/h0-linux-x64": "89dddc7c7bb852953dc291961495a93645c4a6561d3860b5346885f49959f978",
    "build/h0-windows-x64.exe": "0978fddacdd8f6cd6c3366aa80205fbce9d8190c2678cf684411b2d86aa6b672",
    "build/stage1.h0": "d3685f00e3ad2d4bd42c5766865cec67349f1fcc9477619f27d8b1d63cb36683",
}
PROGRAMS = (
    "agent-batches", "agent-budget", "agent-echo", "agent-events", "agent-frame",
    "agent-lines", "agent-mcp", "agent-query", "agent-traffic", "agent-usage",
)
LIBRARIES = {"budget-tools": "agent", "generated-tools": "generated",
             "data-tools": "data", "batch-tools": "batch"}
TARGETS = (("windows", "0", ".exe"), ("linux", "1", ""))


def digest(data):
    return sha256(data).hexdigest()


def sums(files):
    return "".join(f"{digest(files[name])}  {name}\n" for name in sorted(files)).encode()


def encode(value):
    return (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()


def assemble(root, output):
    if sys.platform not in ("win32", "linux") or platform.machine().lower() not in ("x86_64", "amd64"):
        raise ValueError("Run on Windows or Linux x64")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, timeout=90)

    files, modes = {}, {}
    output.mkdir(parents=True, exist_ok=False)
    work = output / "h0"

    def add(name, data, executable=False):
        path = PurePosixPath(name)
        if (name in files or path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name
                or "\n" in name or "\r" in name or str(path) != name):
            raise ValueError(name)
        target = work / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(data)
        files[name] = data
        modes[name] = 0o755 if executable else 0o644
        target.chmod(modes[name])

    with tarfile.open(fileobj=BytesIO(git("archive", "--format=tar", SOURCE)), mode="r:") as archive:
        for item in archive:
            path = PurePosixPath(item.name)
            if item.isdir() or item.name.startswith(".") or path.parts[0] in ("packaging", "plugin.json"):
                continue
            if not item.isfile():
                raise ValueError(item.name)
            add(item.name, archive.extractfile(item).read(), bool(item.mode & 0o111))
    for name, expected in BUILD.items():
        data = (root / name).read_bytes()
        if digest(data) != expected:
            raise ValueError("Rebuild the pinned checkout first: " + name)
        add(name, data, not name.endswith(".h0"))

    for target, _, suffix in TARGETS:
        record = json.loads(files[f"bench/results/project-preview-{target}.json"])
        if record["compiler_sha256"][1] != BUILD[f"build/h0-{target}-x64{suffix}"]:
            raise ValueError("Mismatched measured compiler for " + target)
        for path, expected in record["project_modules_sha256"].items():
            if digest(files[path]) != expected:
                raise ValueError("Mismatched measured module " + path)

    compiler = work / "build" / ("h0-windows-x64.exe" if os.name == "nt" else "h0-linux-x64")

    def run(mode, data):
        return subprocess.check_output([compiler, mode], cwd=work, input=data, timeout=90)

    # Compile in the fresh archive tree, so unrelated working edits, untracked
    # libraries and local output paths cannot leak into the samples.
    for target, mode, suffix in TARGETS:
        if run(mode, files["build/stage1.h0"]) != files["build/h0-" + target + "-x64" + suffix]:
            raise ValueError("Fixed point mismatch for " + target)

    sources = {name: f"examples/{name}.h0" for name in PROGRAMS}
    for name, library in LIBRARIES.items():
        body = files[f"examples/tools/{library}.h0"]
        sources[name] = f"generated/{name}.h0"
        add(sources[name], run("74", body))
        catalog = run("75", body)
        if not json.loads(catalog)["tools"]:
            raise ValueError(name)
        add(f"catalog/{name}.json", catalog)

    results = {}
    for name, path in sorted(sources.items()):
        for target, mode, suffix in TARGETS:
            product = f"bin/{target}/{name}{suffix}"
            binary = run(mode, files[path])
            resolved = run(str(68 + int(mode)), files[path])
            if run(str(71 + int(mode)), resolved) != binary:
                raise ValueError("Offline replay mismatch for " + product)
            add(product, binary, True)
            results[product] = dict(source=path, resolved_sha256=digest(resolved),
                                    bytes=len(binary), sha256=digest(binary))
    for target, _, suffix in TARGETS:
        report = json.loads(files[f"bench/results/tool-batch-{target}.json"])
        expected = dict(library=digest(files["examples/tools/batch.h0"]),
                        generated=digest(files["generated/batch-tools.h0"]),
                        executable=digest(files[f"bin/{target}/batch-tools{suffix}"]))
        if (report["compiler_sha256"] != BUILD[f"build/h0-{target}-x64{suffix}"]
                or report["batch_sha256"] != expected):
            raise ValueError("Mismatched measured batch server for " + target)
    launcher = json.loads(files["bench/results/launcher-windows.json"])
    for name, expected in launcher["input_sha256"]["after"].items():
        path = name if name == "h0.cmd" else "bootstrap/" + name
        if digest(files[path]) != expected:
            raise ValueError("Windows launcher differs from the measurement: " + path)
    for name, path in [("schema", "catalog/batch-tools.json"),
                       ("server.exe", "bin/windows/batch-tools.exe"),
                       *((name, name) for name in BUILD)]:
        if digest(files[path]) != launcher["output_sha256"][name]:
            raise ValueError("Different Windows CLI output for " + name)
    add("VERSION.json", encode(dict(source=SOURCE, tree=git("rev-parse", SOURCE + "^{tree}").decode().strip(),
                                    build=BUILD, products=results)))
    for name in ("START.ko.md", "demo/agent-echo.jsonl", "demo/agent-mcp.jsonl",
                 "demo/data-tools.jsonl", "demo/budget-tools.jsonl", "demo/batch-tools.jsonl",
                 "demo/generated-tools.jsonl", "demo/query.jsonl", "demo/events.jsonl"):
        data = (Path(__file__).parent / name).read_bytes().replace(b"\r\n", b"\n")
        if name == "START.ko.md":
            # Link to the pinned public source on GitHub and the same
            # local files when the pack is used offline.
            prefix = f"https://github.com/h0lang/h0/blob/{SOURCE}/".encode()
            data = data.replace(b"](" + prefix, b"](")
        add(name, data)
    add("SHA256SUMS", sums(files))
    zpath, tpath = output / (STEM + ".zip"), output / (STEM + ".tar.gz")
    timestamp = int(STAMP.timestamp())
    with zipfile.ZipFile(zpath, "x") as z, tpath.open("xb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=timestamp) as gz:
            with tarfile.open(fileobj=gz, mode="w|") as t:
                for name, data in sorted(files.items()):
                    key = "h0/" + name
                    mode = modes[name]
                    zi = zipfile.ZipInfo(key, STAMP.timetuple()[:6])
                    zi.create_system = 3
                    zi.external_attr = (0o100000 | mode) << 16
                    z.writestr(zi, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
                    ti = tarfile.TarInfo(key)
                    ti.mode, ti.size, ti.mtime = mode, len(data), timestamp
                    t.addfile(ti, BytesIO(data))

    with zipfile.ZipFile(zpath) as z, tarfile.open(tpath, "r:gz") as t:
        if len(z.infolist()) != len(files) or len(t.getmembers()) != len(files):
            raise ValueError("Unexpected archive entries")
        for name, data in files.items():
            key = "h0/" + name
            if (z.read(key) != data or t.extractfile(key).read() != data or
                    t.getmember(key).mode != modes[name] or
                    (z.getinfo(key).external_attr >> 16) & 0o777 != modes[name]):
                raise ValueError(key)

    (output / "SHA256SUMS").write_bytes(sums({p.name: p.read_bytes() for p in (zpath, tpath)}))
    print(f"Verified {len(files)} files in each archive, including {len(results)} native examples.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True, help="Git checkout with pinned commit and build/")
    parser.add_argument("--output", type=Path, required=True, help="New folder for both archives and h0/")
    args = parser.parse_args()
    assemble(args.checkout.resolve(strict=True), args.output.resolve())
