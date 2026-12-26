"""Assemble the H0 agent preview from Git objects and the verified self-hosted build."""
import argparse
import gzip
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import subprocess
import tarfile
import zipfile

SOURCE = "5e05628630ab04f26907b0308373c3ea70ed8071"
CAPTURE = "23aef370c72cce3b3015cd1382906cf7eb45ff07"
STEM = "h0-agent-batch-x64"
STAMP = 1798243200  # 2026-12-26 00:00:00 UTC


def digest(data):
    return sha256(data).hexdigest()


def sums(files):
    return "".join(f"{digest(files[name])}  {name}\n" for name in sorted(files)).encode()


def assemble(root, output):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root)

    files = {}
    executable = {"build/h0-linux-x64", "build/h0-windows-x64.exe"}
    with tarfile.open(fileobj=BytesIO(git("archive", "--format=tar", SOURCE)), mode="r:") as archive:
        for item in archive:
            path = PurePosixPath(item.name)
            if item.isdir() or item.name.startswith(".") or path.parts[0] in ("packaging", "plugin.json", "skills"):
                continue
            if not item.isfile() or path.is_absolute() or ".." in path.parts or "\\" in item.name:
                raise ValueError(item.name)
            files[item.name] = archive.extractfile(item).read()
            if item.mode & 0o111:
                executable.add(item.name)
    info = json.loads(git("show", CAPTURE + ":measurements/build.json"))
    for name in ("build/h0-windows-x64.exe", "build/h0-linux-x64", "build/stage1.h0"):
        files[name] = (root / name).read_bytes()
        if digest(files[name]) != info["files"][name]["sha256"]:
            raise ValueError(f"Rebuild the pinned source first: {name}")
    for name in ("mcp.json", "decode.json", "replay.json"):
        files["capture/" + name] = git("show", CAPTURE + ":measurements/" + name)
    for target in ("windows", "linux"):
        metrics = json.loads(files[f"bench/results/batch-{target}.json"])
        if metrics["replay_sha256"] != digest(files["capture/replay.json"]):
            raise ValueError("Mismatched replay")
        for name, expected in metrics["tools"].items():
            if digest(files[name]) != expected:
                raise ValueError(f"Measurement source changed: {name}")
    files["START.ko.md"] = Path(__file__).with_name("START.ko.md").read_bytes().replace(b"\r\n", b"\n")
    files["VERSION.json"] = (json.dumps(dict(source=SOURCE, capture=CAPTURE,
                                             tree=git("rev-parse", SOURCE + "^{tree}").decode().strip()),
                                        indent=2) + "\n").encode()
    files["SHA256SUMS"] = sums(files)
    output.mkdir(parents=True, exist_ok=False)
    zpath, tpath = output / (STEM + ".zip"), output / (STEM + ".tar.gz")
    with zipfile.ZipFile(zpath, "x") as zip_out, tpath.open("xb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=STAMP) as gz:
            with tarfile.open(fileobj=gz, mode="w|") as tar:
                for name, data in sorted(files.items()):
                    key = "h0/" + name
                    path = output / key
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("xb") as f:
                        f.write(data)
                    mode = 0o755 if name in executable else 0o644
                    path.chmod(mode)
                    zi = zipfile.ZipInfo(key, (2026, 12, 26, 0, 0, 0))
                    zi.create_system = 3
                    zi.external_attr = (0o100000 | mode) << 16
                    zip_out.writestr(zi, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
                    ti = tarfile.TarInfo(key)
                    ti.mode, ti.size, ti.mtime = mode, len(data), STAMP
                    tar.addfile(ti, BytesIO(data))
    with zipfile.ZipFile(zpath) as z, tarfile.open(tpath, "r:gz") as t:
        if len(z.infolist()) != len(files) or len(t.getmembers()) != len(files):
            raise ValueError("Archive inventory changed")
        for name, value in files.items():
            key = "h0/" + name
            if z.read(key) != value or t.extractfile(key).read() != value:
                raise ValueError(name)
    (output / "SHA256SUMS").write_bytes(sums({p.name: p.read_bytes() for p in (zpath, tpath)}))
    print(f"Verified {len(files)} entries in each archive.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True, help="Repository with the two pinned objects and build/")
    parser.add_argument("--output", type=Path, required=True, help="New destination for both archives and h0/")
    args = parser.parse_args()
    assemble(args.checkout.resolve(strict=True), args.output.resolve())
