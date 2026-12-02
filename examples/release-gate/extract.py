"""Keep the reachable H0 C functions verbatim for the freestanding Wasm build."""
import re
import sys
from pathlib import Path

emitted, result = map(Path, sys.argv[1:])
source = emitted.read_text(encoding="utf-8")
functions = [
    "nb_borrow",
    "nb_load",
    "nb_word_at",
    "nb_word_load",
    "nb_fn__h0m_3std_5bytes_5crc32",
    "nb_fn_crc32",
    "h0_crc32",
]
pieces = ["""/* Freestanding prelude for verbatim H0 C output. */
typedef __UINT64_TYPE__ uint64_t;
typedef struct { const unsigned char *data; uint64_t len; } nb_bytes;
#define UINT64_C(value) value##ULL
#define H0_TRAP() __builtin_trap()
#define H0_MAX_VIEW __PTRDIFF_MAX__
#define H0_EXPORT
"""]
for name in functions:
    match = re.search(rf"^[\w ]+\*?{name}\([^\n]+\) \{{\n.*?^\}}", source, re.M | re.S)
    if not match:
        raise SystemExit(f"Missing emitted definition: {name}")
    pieces.append(match[0])
result.write_text("\n\n".join(pieces) + "\n", encoding="utf-8", newline="\n")
