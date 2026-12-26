"""Measure child CPU and voluntary context switches in the Linux pipe workload.

Use the directory already built by agent_runtime.py. This is the same pair of
count-lf executables, event stream and stdout contract in both writer modes.
"""
import argparse
import hashlib
import json
from pathlib import Path
import platform
import resource
import statistics
import subprocess
import time


def digest(data):
    return hashlib.sha256(data).hexdigest()


def stream(executable, events, writer):
    start = resource.getrusage(resource.RUSAGE_CHILDREN)
    clock = time.perf_counter_ns()
    if writer == "communicate":
        data = subprocess.run([executable], input=events, capture_output=True, check=True, timeout=90).stdout
    else:
        with subprocess.Popen([executable], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            child.stdin.write(events)
            child.stdin.close()
            child.stdin = None
            data, _ = child.communicate(timeout=90)
            if child.returncode:
                raise RuntimeError((executable.name, child.returncode))
    elapsed = (time.perf_counter_ns() - clock) / 1e6
    end = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = (end.ru_utime + end.ru_stime) - (start.ru_utime + start.ru_stime)
    return data, dict(ms=round(elapsed, 3), cpu_ms=round(cpu * 1000, 3),
                      voluntary_switches=end.ru_nvcsw - start.ru_nvcsw,
                      involuntary_switches=end.ru_nivcsw - start.ru_nivcsw)


def report(args):
    folder = args.runtime_output.resolve(strict=True)
    events = (folder / "events.jsonl").read_bytes()
    result = dict(kernel=platform.release(), python=platform.python_version(),
                  rounds=args.rounds, data_sha256=digest(events), programs={}, writers={})
    expected = b"%d\n" % events.count(b"\n")
    programs = {name: folder / ("stdin_8MiB-" + name) for name in ("before", "after")}
    for name, path in programs.items():
        result["programs"][name] = digest(path.read_bytes())
    for writer in ("communicate", "blocking"):
        samples = {name: [] for name in programs}
        order = list(programs)
        for iteration in range(args.rounds + 1):
            for name in order:
                output, measurement = stream(programs[name], events, writer)
                if output != expected:
                    raise ValueError(f"Unexpected stream output for {name}")
                if iteration:
                    samples[name].append(measurement)
            order.reverse()
        medians = {key: {k: statistics.median(row[k] for row in rows) for k in rows[0]}
                   for key, rows in samples.items()}
        result["writers"][writer] = dict(medians=medians, samples=samples)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-output", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=11)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("Use at least one round")
    print(json.dumps(report(args), indent=2))
