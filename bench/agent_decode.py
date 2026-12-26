"""Offline constrained decoding benchmark on measured MCP traffic, without an agent or network.

Each completion supplies only an expression. Run completed, grammar-restricted
scalar programs on the recorded requests. Report full-column agreement with
the arithmetic summaries. No generated source is installed in the checkout.
"""
import argparse
import hashlib
import json
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import time


# a and b are observed tokens for the same session edit, c is the document
# tool description cost. These summaries use a >= b > 0 and c > 0.
METRICS = [
    ("combined", "Add a, b and c.", lambda a, b, c: a + b + c),
    ("lower", "Return the smaller of a and the sum of b and c.", lambda a, b, c: min(a, b + c)),
    ("net", "Subtract b and c from a. If that would be negative, return zero.",
     lambda a, b, c: max(a - b - c, 0)),
    ("percent", "Return the integer part of 100 times b divided by a. a is positive.",
     lambda a, b, c: 100 * b // a),
    ("capacity", "Starting with a tokens, reserve b. How many complete groups of c tokens fit in the remainder? "
     "a is at least b and c is positive.", lambda a, b, c: (a - b) // c),
    ("saves", "Return 1 if a exceeds the sum of b and c, otherwise return 0.",
     lambda a, b, c: int(a > b + c)),
    ("blocks", "How many blocks of size c are needed for a plus b tokens? Round up. c is positive.",
     lambda a, b, c: (a + b + c - 1) // c),
]
GUIDES = {
    "prefix": "Use H0 prefix notation. Binary + - * / % < > E D L G A O mean add, subtract, multiply, divide, "
              "remainder, less, greater, equal, unequal, <=, >=, and, or. "
              "Conditional is \\i followed by condition, yes, no. Separate operands with a TAB. Example *+a\tb\tc.",
    "formula": "Use H0 infix notation with braces, ordinary operators + - * / % < > == != <= >= && ||, "
               "parentheses and condition ? yes : no. Example {(a+b)*c}.",
}
GUIDES["helpers"] = (GUIDES["formula"] +
                     " You may also call min_u64(x,y), max_u64(x,y), sub_sat(x,y) for unsigned subtraction "
                     "clamped at zero, add_sat(x,y) for saturating addition, ceil_div(x,y) for division rounded up, "
                     "div_zero(x,y) for integer division, mod_zero(x,y) for remainder, distance(x,y) for absolute "
                     "difference. Division and remainder helpers return zero for y=0.")
PROMPT = ("<|im_start|>system\nComplete a pure unsigned 64-bit integer expression. "
          "Variables are a, b, c. Division truncates. Emit only the expression body. No explanations."
          "<|im_end|>\n<|im_start|>user\n{}\n{}<|im_end|>\n<|im_start|>assistant\n")


def hash_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def decode(args, guide, task, grammar):
    prompt = PROMPT.format(guide, task)
    command = [args.completion, "--offline", "--model", args.model, "--device", "none",
               "--n-gpu-layers", "0", "--no-conversation", "--no-display-prompt", "--no-warmup",
               "--no-escape", "--color", "off", "--temp", "0", "-s", "42", "-t", "4", "-c", "1024",
               "--grammar-file", grammar, "-p", prompt, "-n", "96"]
    start = time.perf_counter()
    completion = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
    elapsed = round(time.perf_counter() - start, 3)
    raw = completion.stdout.decode("utf-8").rstrip("\r\n")
    marker = " [end of text]"
    body = raw.removesuffix(marker)
    result = dict(seconds=elapsed, generated=body, complete=completion.returncode == 0 and raw.endswith(marker))
    if completion.returncode:
        raise RuntimeError(f"llama-completion exited with {completion.returncode}")
    return result


def pure_body(body, variant):
    # In addition to GBNF, admit only a single braced arithmetic operand or
    # a prefix expression alphabet without calls, imports, loops or host operations.
    if variant in ("formula", "helpers", "brief"):
        extra = "abcdefghijklmnopqrstuvwxyz_," if variant in ("helpers", "brief") else ""
        return (body.startswith("{") and body.endswith("}") and len(body) <= 514
                and set(body[1:-1]) <= set("abc0123456789 +-*/%&^|<>=!~?:()" + extra))
    return bool(body) and set(body) <= set("abc0123456789\t+-*/%&^|<>EDLGSTRAON~!P\\ilt")


def measure(args):
    root = args.native_root.resolve(strict=True)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    win = platform.system() == "Windows"
    compiler = root / "build" / ("h0-windows-x64.exe" if win else "h0-linux-x64")
    grammar_tool = root / "scalar-expression-grammar.py"
    traffic = json.loads(args.traffic.read_bytes())
    rows = []
    for case in traffic["edits"]:
        for first, second in zip(case["stateless"]["records"], case["inline_patch"]["records"], strict=True):
            for encoder in ("o200k_base", "cl100k_base"):
                rows.append((first["tokens"][encoder], second["tokens"][encoder],
                             case["inline_patch"]["schema"][encoder]))
    if not rows or any(not (a >= b > 0 and c > 0) for a, b, c in rows):
        raise ValueError("The measurement columns are outside the stated domain")
    guides = dict(GUIDES)
    options = [sys.executable, "-B", grammar_tool, "--arity", "3", "--max-depth", "4", "--body-only"]
    if args.compare_brief:
        guides["brief"] = subprocess.check_output(
            [*options, "--formula", "--scalar-helpers", "--brief"]).decode("utf-8").strip()
    result = dict(model=args.model.name, model_sha256=hash_file(args.model), runtime_sha256=hash_file(args.completion),
                  compiler_sha256=hash_file(compiler), grammar_sha256=hash_file(grammar_tool),
                  traffic_sha256=hash_file(args.traffic), rows=len(rows), distinct_rows=len(set(rows)),
                  prompt=PROMPT, guides=guides, measurements=[])
    grammars = {}
    for variant in guides:
        flags = [] if variant == "prefix" else ["--formula"]
        if variant in ("helpers", "brief"):
            flags.append("--scalar-helpers")
        filename = output / (variant + ".gbnf")
        subprocess.run([*options, *flags, "--output", filename], check=True)
        grammars[variant] = filename
    for index, (name, task, expression) in enumerate(METRICS):
        reference = [expression(*row) for row in rows]
        variants = list(guides)
        offset = index % len(variants)
        for variant in variants[offset:] + variants[:offset]:
            record = decode(args, guides[variant], task, grammars[variant])
            record.update(name=name, task=task, variant=variant, accepted=False, outputs=0,
                          matched_rows=0, exact_column=False)
            result["measurements"].append(record)
            body = record["generated"]
            if record["complete"] and pure_body(body, variant):
                modules = ">+1S" if variant in ("helpers", "brief") else ">+1"
                code = (modules + "\n3 d:metric\tabc ?E:!\td수.1 0\n3metric " + body + "\n").encode()
                check = subprocess.run([compiler, "5" if win else "6"], cwd=root, input=code,
                                       capture_output=True, timeout=20)
                record["accepted"] = check.returncode == 0 and check.stdout == b"ok\n"
                if record["accepted"]:
                    image = subprocess.run([compiler, "0" if win else "1"], input=code, cwd=root,
                                           capture_output=True, timeout=20, check=True).stdout
                    exe = output / (name + "-" + variant + (".exe" if win else ""))
                    exe.write_bytes(image)
                    exe.chmod(0o755)
                    values = {}
                    for row in dict.fromkeys(rows):
                        proc = subprocess.run([exe, *map(str, row)], stdin=subprocess.DEVNULL,
                                              capture_output=True, timeout=5)
                        if not proc.returncode and proc.stdout.isdigit():
                            values[row] = int(proc.stdout)
                    record["outputs"] = sum(row in values for row in rows)
                    record["matched_rows"] = sum(values.get(row) == ref for row, ref in zip(rows, reference))
                    record["exact_column"] = record["matched_rows"] == len(rows)
            print(name, variant, record["accepted"], record["matched_rows"], file=sys.stderr, flush=True)
    for variant in guides:
        data = [item for item in result["measurements"] if item["variant"] == variant]
        result[variant] = dict(expressions=len(data), accepted=sum(item["accepted"] for item in data),
                               exact_columns=sum(item["exact_column"] for item in data),
                               median_process_seconds=statistics.median(item["seconds"] for item in data))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compare-brief", action="store_true", help="Also measure the generated short helper guide")
    for key in ("native-root", "output", "traffic", "model", "completion"):
        parser.add_argument("--" + key, type=Path, required=True)
    print(json.dumps(measure(parser.parse_args()), ensure_ascii=False, indent=2))
