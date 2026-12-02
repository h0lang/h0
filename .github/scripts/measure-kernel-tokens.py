"""Recount the three source examples in the published benchmark section."""

from hashlib import sha256
from pathlib import Path
import re

import tiktoken


EXPECTED = {"h0": 23, "rust": 74, "cpp": 135}


def kernel_sources():
    readme = Path(__file__).resolve().parents[2] / "README.md"
    text = readme.read_text(encoding="utf-8")
    section = text.split("## Published benchmark examples\n", 1)[1].split("\n## ", 1)[0]
    fences = re.findall(r"^```(h0|rust|cpp)\n(.*?)^```$", section, re.MULTILINE | re.DOTALL)
    if len(fences) != len(EXPECTED) or {name for name, _ in fences} != EXPECTED.keys():
        raise ValueError("Expected one published source block each for H0, Rust, and C++")
    return dict(fences)


def main():
    tokenizer = tiktoken.get_encoding("o200k_base")
    print(f"tiktoken {tiktoken.__version__}, {tokenizer.name}")
    counts = {}
    for name, source in kernel_sources().items():
        counts[name] = len(tokenizer.encode_ordinary(source))
        print(f"{name}: {counts[name]} source tokens, sha256={sha256(source.encode('utf-8')).hexdigest()}")
    if counts != EXPECTED:
        raise SystemExit(f"Published counts changed. Expected {EXPECTED}, got {counts}.")


if __name__ == "__main__":
    main()
