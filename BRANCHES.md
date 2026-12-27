# Edit a complete branch without updating counts

Use a compiler rebuilt from source or the current preview. A program can
mix delimited statements with the original counts. The notation changes
how the compiler finds the end of each arm. The scopes and register
assignments are the same as for the counted form.

| Statement | Scope |
| --- | --- |
| `?a( +b1 )( +b2 )` | Increment b by 1 when a is nonzero, by 2 otherwise. The second arm is optional. |
| `Ca( .b )( .0 )` | Match a Result in a with only a live. Bind b to the Ok or Err payload and return b or 0. |
| `[a( .b )( .0 )` | Match an Option in a. Bind b only for Some. |
| `Ka8( "b0 "c1 )` | Split mutable a at 8, fill the prefix with zeros and the suffix with ones. |

A match needs both arms. In the table b and c are the next free registers
wherever a new binding is introduced. Each arm starts with the same
outer scope. A split suspends the original writable register until the
closing parenthesis. Changes to existing outer registers survive.

Put a space before each closing parenthesis. The second opening
parenthesis can follow immediately or after spaces. Keep the normal
operand separators, including tabs between adjacent decimal constants
or between a named call and a register argument. Use an explicit dot to
return from inside a block. A conditional with two returning arms can
end a function. An entire nested statement including its second arm
occupies one slot in a counted parent.

```h0
2 a{a+1} ?{a > b}( .{a-b} )( .0 )
```

```h0
0 aM16 Ka8( "b2 "c3 ) +Ba0Ba15
```

A missing closing parenthesis reports E136. A delimited match missing
its second arm reports E139. Existing counted branches, single-statement
guards, loops and call conventions remain supported.

## Aggregate usage from a JSONL log

[agent-usage.h0](examples/agent-usage.h0) combines a mutable split, two
Option matches, a Result match, a checked addition and a streaming reader.
It accepts one JSON object per line with `usage.input_tokens` and
`usage.output_tokens`. Both must be decimal, unsigned u64 integers
without exponents, fractional parts or quotes. A missing, duplicate or
invalid field skips the whole row. Other fields are ignored.

```sh
./h0 build examples/agent-usage.h0 -o build/agent-usage
printf '%s\n' '{"usage":{"input_tokens":100,"output_tokens":20}}' \
  '{"usage":{"input_tokens":42}}' \
  '{"usage":{"input_tokens":9,"output_tokens":11}}' | build/agent-usage
```

The output is `2,1,109,31` followed by LF. The columns are rows included,
rows skipped, total input tokens and total output tokens. A record above
1 MiB before LF or above 32,768 indexed nodes counts as skipped. This
program accepts complete per-event counters. Do not sum repeated
cumulative snapshots as if they were increments. Totals are printed at
EOF. I/O errors exit with status 2. A sum outside u64 exits with status 3
before printing totals.

The [JSON query process](JSON-POINTER.md) uses a Result match to render a
selected value or report its lookup status. The [editing workflow](AGENT-EDITS.md)
accepts the same block syntax in a replacement body.
