"""Minimize measured BPE tokens without changing public names or behavior."""
from dataclasses import replace as with_fields
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
import os
import re
import string

from h0_opt import bindings
from h0_syntax import BULK, H0Error, Node, pack

ENCODINGS = ("o200k_base", "cl100k_base")
SECTION_PARTS = re.compile(r"[^\n]*(?:\n(?![!-\.0-~가-힣])[^\n]*)*(?:\n|$)")
# These pretokenizers keep the newline in the preceding piece. A line starting
# with a visible ASCII character or a Hangul syllable can then be scored alone.
# Slash is excluded because o200k admits it after the punctuation's newline.
SECTION_SAFE_PATTERNS = {
    "2d1b8dc11e89af71459b36004f698ab3693f59fd84f63e8ec2b49564ab857420",  # o200k_base
    "f021c3d976978e62ee64cdad150cc3405c2e3d6e3b40407850bb9e8d9eb65899",  # cl100k_base
}


def tokenizer(encoding):
    cache = Path(__file__).resolve().parent / ".work" / "tokenizer"
    os.environ.setdefault("TIKTOKEN_CACHE_DIR", str(cache))
    try:
        import tiktoken
    except ImportError as exc:
        raise H0Error("token counting needs tiktoken; see README.md") from exc
    return tiktoken.get_encoding(encoding)


def token_scorer(encoder):
    """Reuse exact BPE costs for unchanged sections within one pack operation."""
    def measure(text):
        return len(encoder.encode_ordinary(text)), len(text.encode("utf-8"))

    pattern = getattr(encoder, "_pat_str", None)
    if not isinstance(pattern, str) or sha256(pattern.encode()).hexdigest() not in SECTION_SAFE_PATTERNS:
        return measure
    def token_count(text):
        return len(encoder.encode_ordinary(text))

    cached = lru_cache(maxsize=4096)(token_count)

    def section_tokens(section):
        return cached(section) if len(section) <= 4096 else token_count(section)

    def score(text):
        length = len(text)
        if "\n" not in text:
            tokens = section_tokens(text)
        elif length <= 4096:
            tokens = sum(map(cached, SECTION_PARTS.findall(text)))
        else:
            tokens = sum(map(section_tokens, SECTION_PARTS.findall(text)))
        return tokens, length if text.isascii() else len(text.encode("utf-8"))

    return score


def rename(fn, old, new):
    def replace(name):
        return new if name == old else name

    def visit(item):
        if isinstance(item, tuple):
            return tuple(map(visit, item))
        if not isinstance(item, Node):
            return item
        kind, a = item.kind, item.args
        if kind == "fn":
            name, params, body = a
            args = name, tuple(map(replace, params)), visit(body)
        elif kind in {"var", "set", "for", "move", "store", "array_store", "record_store", "trybind", *BULK}:
            args = replace(a[0]), *(visit(x) for x in a[1:])
        elif kind == "match":
            args = a[0], visit(a[1]), replace(a[2]), visit(a[3]), replace(a[4]), visit(a[5])
        elif kind in {"split", "array_split"}:
            args = replace(a[0]), visit(a[1]), replace(a[2]), replace(a[3]), visit(a[4])
        else:
            args = visit(a)
        return with_fields(item, args=args)

    return visit(fn)


def optimize(functions, encoding):
    encode = tokenizer(encoding).encode_ordinary

    def cost(program):
        return len(encode(pack(program) + "\n"))

    program = list(functions)
    best = cost(program)
    for index, fn in enumerate(program):
        if fn.kind == "extern":
            continue
        names = bindings(fn)
        for name in sorted(names, key=lambda x: (-len(x), x)):
            candidates = string.ascii_lowercase + string.ascii_uppercase
            selected = fn
            selected_name = name
            for candidate in candidates:
                if candidate in names:
                    continue
                program[index] = rename(fn, name, candidate)
                score = cost(program)
                if score < best:
                    best = score
                    selected = program[index]
                    selected_name = candidate
            program[index] = fn = selected
            names.remove(name)
            names.add(selected_name)
    return tuple(program)
