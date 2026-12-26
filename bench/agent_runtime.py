"""Alternate baseline and candidate H0 processes. Measure wall time, not model quality."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import time


def digest(data):
    return hashlib.sha256(data).hexdigest()


def invoke(args, stdin, cwd):
    proc = subprocess.run(args, input=stdin, capture_output=True, cwd=cwd, timeout=90)
    if proc.returncode:
        raise RuntimeError((proc.args, proc.returncode, proc.stderr[:120], proc.stdout[:120]))
    return proc.stdout


def compare(rounds, tasks, expected=None):
    # Discard one warmup per version and alternate which goes first.
    times = {label: [] for label in tasks}
    order = list(tasks)
    for trial in range(rounds + 1):
        for name in order:
            start = time.perf_counter_ns()
            answer = tasks[name]()
            duration = (time.perf_counter_ns() - start) / 1e6
            if expected is None:
                expected = answer
            if answer != expected:
                raise ValueError(f"Unexpected output in {name}: {digest(answer)}")
            if trial:
                times[name].append(round(duration, 3))
        order.reverse()
    medians = {name: statistics.median(values) for name, values in times.items()}
    return dict(answer_sha256=digest(expected), samples_ms=times, median_ms=medians,
                speedup=round(medians["before"] / medians["after"], 3))


def labels(size):
    calls = (f"1step{i} :step{i+1}\ta\n" for i in range(size - 1))
    return ("0 :step0\t3\n" + "".join(calls) + f"1step{size-1} +a1\n").encode()


def measured_run(args):
    root = args.native_root.resolve(strict=True)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    win = os.name == "nt"
    mode = "0" if win else "1"
    name = "h0-windows-x64.exe" if win else "h0-linux-x64"
    tools = {"before": root / "bootstrap" / "seed" / name, "after": root / "build" / name}
    report = dict(host=platform.system(), machine=platform.machine(), python=platform.python_version(),
                  rounds=args.rounds, compilers={k: digest(v.read_bytes()) for k, v in tools.items()},
                  compile={}, execution={})
    # Plus one unnamed entry. The baseline traps at 4097 total sections.
    for size in (128, 1024, 4095):
        code = labels(size)
        tasks = {k: (lambda exe=v: invoke([exe, mode], code, root)) for k, v in tools.items()}
        report["compile"][f"{size}_named_functions"] = compare(args.rounds, tasks)

    # Compare identical, unmodified applications and the actual bundled
    # compiler. The source bundle is optional in a source-only checkout.
    for relative in ("examples/regex.h0", "examples/mcp-server.h0", "build/stage1.h0"):
        path = root / relative
        if not path.is_file() and relative.startswith("build/"):
            continue
        code = path.read_bytes()
        tasks = {k: (lambda exe=v: invoke([exe, mode], code, root)) for k, v in tools.items()}
        result = compare(args.rounds, tasks)
        result.update(source_bytes=len(code), source_sha256=digest(code))
        report["compile"][relative] = result

    def program(label, binaries, data, answer):
        paths = {}
        for key, contents in binaries.items():
            path = output / (label + "-" + key + (".exe" if win else ""))
            path.write_bytes(contents)
            path.chmod(0o755)
            paths[key] = path
        tasks = {k: (lambda exe=v: invoke([exe], data, output)) for k, v in paths.items()}
        result = compare(args.rounds, tasks, answer)
        result.update(program_bytes={k: len(v) for k, v in binaries.items()}, stdin_bytes=len(data),
                      stdout=answer.decode("ascii"))
        report["execution"][label] = result
        return paths

    # The search key changes on each sweep. Include process startup, fill and output.
    loop = "0 aM65536 @Za Xabb b0 @2048 +b:countByte\ta&c255 "
    counter = "2countByte'a c0 @Za +cEBadb c\n"
    memory = (">+1\n" + loop + "?E:!\tb수.1 0\n" + counter).encode()
    streaming = (root / "examples" / "count-lf.h0").read_bytes()
    (output / "memory.h0").write_bytes(memory)
    unit = b'{"status":"ok","count":25}\n'
    payload = (unit * ((8 << 20) // len(unit))) + b'{"status":"end"}'
    def compile_pair(code):
        return {k: invoke([v, mode], code, root) for k, v in tools.items()}

    program("memory_128MiB", compile_pair(memory), b"", b"524288")
    answer = b"%d\n" % payload.count(b"\n")
    paths = program("stdin_8MiB", compile_pair(streaming), payload, answer)
    # Separate a Python communicate() pipe from a blocking writer and
    # redirected file input. In particular the producer can dominate on WSL.
    log = output / "events.jsonl"
    log.write_bytes(payload)

    def from_file(exe, stream):
        stream.seek(0)
        return subprocess.check_output([exe], stdin=stream, cwd=output, timeout=90)

    def blocking(exe):
        # count-lf emits only a single short line after stdin reaches EOF.
        with subprocess.Popen([exe], cwd=output, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            child.stdin.write(payload)
            child.stdin.close()
            child.stdin = None
            data, _ = child.communicate(timeout=90)
            if child.returncode:
                raise RuntimeError((exe.name, child.returncode))
            return data

    def stream_measure(label, reader):
        tasks = {k: (lambda exe=v: reader(exe)) for k, v in paths.items()}
        result = compare(args.rounds, tasks, answer)
        result.update(stdin_bytes=len(payload), stdout=answer.decode("ascii"))
        report["execution"][label] = result

    stream_measure("blocking_pipe_8MiB", blocking)
    with log.open("rb") as stream:
        stream_measure("redirect_8MiB", lambda exe: from_file(exe, stream))
    if hasattr(os, "memfd_create"):
        with os.fdopen(os.memfd_create("h0-stream"), "w+b") as stream:
            stream.write(payload)
            stream_measure("memfd_8MiB", lambda exe: from_file(exe, stream))
    if args.python_before and args.python_after:
        py = {"before": args.python_before.resolve(), "after": args.python_after.resolve()}
        source = output / "memory-python.h0"
        source.write_bytes((loop + "b\n" + counter).encode())
        checks = {k: (lambda compiler=p: invoke([sys.executable, "-B", compiler, "check", source],
                                               b"", compiler.parent)) for k, p in py.items()}
        report["compile"]["python_check_single_file"] = compare(args.rounds, checks)
        large = output / "names-python.h0"
        large.write_bytes(labels(4095))
        names = {k: (lambda compiler=p: invoke([sys.executable, "-B", compiler, "check", large],
                                              b"", compiler.parent)) for k, p in py.items()}
        report["compile"]["python_check_4095"] = compare(args.rounds, names)
        built = {}
        for k, p in py.items():
            binary = output / ("python-" + k + (".exe" if win else ""))
            target = [] if win else ["--target", "linux-x64"]
            invoke([sys.executable, "-B", p, "build", source, "--backend", "x64", "-o", binary,
                    *target], b"", p.parent)
            built[k] = binary.read_bytes()
        program("python_memory_128MiB", built, b"", b"524288\n")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="Fresh directory for benchmark executables")
    parser.add_argument("--rounds", type=int, default=9)
    parser.add_argument("--python-before", type=Path, help="Optional reference legacy h0.py")
    parser.add_argument("--python-after", type=Path, help="Optional candidate legacy h0.py")
    args = parser.parse_args()
    if args.rounds < 1 or bool(args.python_before) != bool(args.python_after):
        parser.error("Use positive rounds and either both Python compiler paths or neither.")
    print(json.dumps(measured_run(args), indent=2))
