# Byte fields in H0 expressions

Use a [compiler built from this source](README.md). The frozen seeds bootstrap the compiler. They predate this grammar.

```h0
2code'a {a.be16(b,0)}
2kind'a {b < a.len && a[b] == 0x2a}
2has_code'a {kind(a,b) && code(a,b) != 0}
```

Each expression is one scalar operand. Receivers are live registers `a` through `z` or a [named input](NAMED-FORMULAS.md), for example `{|data,offset|data.be16(offset,0)}`. Offsets count bytes from zero. A named scalar function can take shared byte arguments in their declared positions. Supply each shared argument as a single register or the corresponding input name. The compiler checks its view type and lifetime. Continue to use Tape statements for mutation and typed calls.

| Operation | Formula | Tape |
| --- | --- | --- |
| Length | `a.len` | `Za` |
| Byte | `a[i]` | `Bai` |
| Byte with fallback | `a.get(i,x)` | `\?1aix` |
| Little-endian unsigned reads | `a.le16(i)`, `a.le32(i)`, `a.le64(i)` | `\B2ai`, `\B4ai`, `\B8ai` |
| Big-endian unsigned reads | `a.be16(i)`, `a.be32(i)`, `a.be64(i)` | `\BHai`, `\BWai`, `\BDai` |
| Little-endian stores | Statement | `\Q2aix`, `\Q4aix`, `\Q8aix` |
| Big-endian stores | Statement | `\QHaix`, `\QWaix`, `\QDaix` |

Pass an optional second argument to any wide read, e.g. `a.be32(i,x)`. The short-input Tape form replaces the `B` in a load with `?` and appends the fallback operand, e.g. `\?Waix`. The offset is evaluated once. If the entire field fits, the fallback is skipped. Otherwise the fallback is evaluated and returned as a u64. No bytes are read from a partial field. An offset past the end, including the maximum u64, takes the fallback. Arithmetic inside the offset still wraps. Keep a separate validity bit if zero is a valid field value and absence must be distinguished from zero.

Without a fallback, an incomplete read traps. Stores check the whole field before writing the low bits of the value. Unaligned offsets are supported on x64 and RV64. Use `0x` or `0X` followed by 1–16 hex digits inside braces. Decimal and hex literals obey the same u64 arithmetic rules.

## A framed event filter

[agent-frame.h0](examples/agent-frame.h0) consumes concatenated records. Each starts with a big-endian u32 size, followed by a little-endian u64 request ID and a UTF-8 JSON object. The size counts the ID and JSON, excluding the size itself. For each non-null `error` member, the filter emits a new frame with the same ID and the exact encoded JSON value, including any quotes or nested fields. Missing and null errors produce no frame. Maximum JSON size is 1 MiB, with 4096 index nodes. It buffers input and output for batch use. Exit status is 0 on success, 1 on invalid or truncated input, and 2 on I/O failure. Earlier complete frames may already have been emitted.

```sh
./h0 build examples/agent-frame.h0 -o build/agent-frame
python3 -B -c 'import struct,sys; p=b"{\"error\":42}"; sys.stdout.buffer.write(struct.pack(">I",8+len(p))+struct.pack("<Q",7)+p)' | build/agent-frame | od -An -tx1
```

Expected output is `00 00 00 0a 07 00 00 00 00 00 00 00 34 32`. On Windows use `.\h0.cmd build examples/agent-frame.h0 -o build\agent-frame.exe` and a binary pipe or a subprocess with byte input.

## Generation guidance

[The GBNF generator](SCALAR-GRAMMAR.md) keeps scalar and byte arguments separate. Its default byte grammar requires fallbacks. Pass `--byte-order big` or `--byte-order little` for a function that follows one wire order. Leave it at `both` for mixed formats. The restriction controls which wide reads the model can spell. The offset, width, fallback and any arithmetic still need behavior checks.

The four private readers in the example are completions from a local Qwen2.5-Coder-3B-Instruct Q4_K_M run with grammar-constrained decoding. The surrounding stream processing and validation were written separately. [The run record](bench/results/wire-generation.json) includes the tasks, generated bodies, observed mistakes during development and the input/output digests. These are development observations on a small set of tasks.
