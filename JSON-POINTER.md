# Query and update JSON from a long-lived agent

[agent-query.h0](examples/agent-query.h0) is a local JSONL process. One
line yields one reply, including while stdin is still open. Use a compiler
[rebuilt from source](README.md). The new library files are included by
`>+1j` without extra dependencies.

```sh
./h0 build examples/agent-query.h0 -o build/agent-query
printf '%s\n' '["/items/0/name",{"items":[{"name":"서울"}]}]' \
  '[["/a","/b","/c"],{"a":1,"b":null}]' \
  '["/a~1b",{"a/b":0,"keep":true},42]' | build/agent-query
```

On Windows use `.\h0.cmd build examples/agent-query.h0 -o build\agent-query.exe`.
Send UTF-8 directly. The three replies above are

```jsonl
[0,"서울"]
[0,[[0,1],[0,null],[2,null]]]
[0,{"a/b":42,"keep":true}]
```

| Request | Result on success |
| --- | --- |
| `[pointer,document]` | Selected JSON value |
| `[[p1,p2,...],document]` | Ordered list of individual `[status,value]` replies, one parse of the envelope |
| `[pointer,document,replacement]` | Document with just the selected value replaced |

The response is `[status,result]`. A successful JSON null is `[0,null]`.
An absent value gives `[2,null]`. Replacing the root is valid. No file or
previous request is modified. Key order, spacing and number spellings
outside the replacement survive within the document.

| Status | Meaning |
| ---: | --- |
| 0 | Success |
| 1 | Invalid pointer syntax or UTF-8 |
| 2 | No such member, item or descendant |
| 3 | More than one matching object key after JSON escape decoding |
| 4 | Invalid array index syntax |
| 5 | Invalid node layout or starting node in the library |
| 6 | Invalid JSON, request shape or exhausted node storage |
| 7 | Input record exceeds the byte limit and was drained |
| 8 | Path, projection shape or output exceeds the example's limits |

The example accepts up to 1 MiB before LF, 32,768 indexed nodes including
keys and the request wrapper, 64 KiB per decoded path, up to 256 path
entries in a projection and a 2 MiB projection result. Use LF or CRLF.
A final line without LF is processed on EOF. An empty line is an invalid
request. I/O failure exits with status 2.

## H0 library

Use the plain string syntax of [RFC 6901](https://www.rfc-editor.org/rfc/rfc6901.html#section-4).
An empty pointer selects the starting node. `/` selects an empty object
key. Encode a literal tilde as `~0` and a slash as `~1`. Each escape is
decoded once. Compare exact Unicode scalar sequences without normalization.
An array index is a decimal without leading zeroes except `0`. The array
token `-` addresses no existing element. Numeric-looking object keys
remain strings. URI fragment decoding is outside this API.

First call `j0(document,nodes)`. Use a successful index and the exact
document it inspected. The node table needs 16 bytes per node. Node 0 is
the root. Reindex after any change. The library checks bounds, but cannot
authenticate a caller-supplied index against the document.

| Function from `>+j` | Output |
| --- | --- |
| `jP(doc,nodes,root,path)` | Node ordinal or Max |
| `jS(doc,nodes,root,path)` | Packed byte span, high 32 bits start, low 32 bits exclusive end, or Max |
| `jR(doc,nodes,root,path)` | Result with a node ordinal or error code 1–5 |
| `jText(doc,nodes,root,path,out)` | Decoded UTF-8 string length or Max. An empty output measures the length |
| `jSet(doc,nodes,path,replacement,out,scratch)` | New document size or Max. Uses node 0. Scratch indexes the replacement. Output stays untouched on failure |
| `jMany(doc,nodes,root,pathsNode,scratch,out)` | Bytes of a JSON array of individual replies. The path array shares the index with the document. Use nonempty UTF-8 path scratch. On Max discard output |

Mutable buffers must be disjoint. The JSONL example uses `jR` and `jMany`.
For a single update, where `a` is the document and `b` already holds its index,
`g:jSet<TAB>ab\b"/limit"\b"42"ef` writes into `e` with scratch `f`.
Use a literal tab in place of `<TAB>`.

The I/O module adds `iLine(state,out)`. Initialize state with at least
17 zeroed bytes, as for `ir`. A positive return is one plus the payload
length, so 1 denotes an empty line. Zero is clean EOF. Max denotes I/O or
state failure. Max−1 means an oversized line was consumed. Ignore output
on either error. The capacity counts any CR immediately before LF, which
is removed from the returned payload.

## Cost of requesting 32 fields

[bench/agent_query.py](bench/agent_query.py) uses the same executable and
values for both strategies. One strategy serializes the whole document
once per field. The other serializes it once with 32 paths. Each sample
starts one process, sends a stream through pipes and reads all replies.
A separate reference is built from the original fields. All response
bytes must match. The stream contains 256 documents and 8,192 selected
values. Each strategy runs once for warmup and five times in alternating
order. The timings include startup and I/O, excluding workload generation.
The recorded executable hashes use the [original query program](https://github.com/h0lang/h0/tree/23abac7d953ddb2f2ea16604a272138eb8808298)
before its conversion to delimited branches.

| Documents | Input bytes, separate → grouped | Windows x64 | Linux x64 under WSL2 |
| --- | ---: | ---: | ---: |
| Short | 4,200,384 → 270,654 | 87.916 → 20.465 ms (4.30×) | 59.253 → 19.900 ms (2.98×) |
| With tool output | 81,795,008 → 2,695,486 | 152.629 → 22.483 ms (6.79×) | 203.825 → 16.752 ms (12.17×) |

This comparison measures grouping when the client would otherwise resend
the document. A client holding an existing parse tree has different costs.
See [Windows samples](bench/results/query-windows.json) and
[Linux samples](bench/results/query-linux.json). To repeat it, run

```sh
python3 -B bench/agent_query.py --query build/agent-query --out query.json
```

## Cost of grouped projection with the same input

The second comparison keeps **both requests grouped**. It builds the same
[agent-query source](examples/agent-query.h0) with the same compiler.
Only the H0 library changes. The [baseline](https://github.com/h0lang/h0/tree/e91b4fe37391e581b5a98f4ffc7a8b5e20c81ae6)
walks from the first member or item for every path. The updated version
indexes direct members of a large container on a repeat visit. It can
skip nonmatching keys early when their encoded length and suffix allow.
This speedup is measured separately from the wire savings above.

| Input per document | Paths × documents | Windows x64, ms | Linux x64 under WSL2, ms |
| --- | ---: | ---: | ---: |
| 12,000 numeric fields | 256 × 12 | 1,359.685 → 40.931 (33.22×) | 1,203.952 → 37.094 (32.46×) |
| 4,096 tool descriptions | 256 × 24 | 1,094.479 → 51.198 (21.38×) | 829.340 → 39.620 (20.93×) |
| 1,024 escaped Unicode keys | 128 × 32 | 475.781 → 34.775 (13.68×) | 685.410 → 46.687 (14.68×) |
| 4,096 array entries | 256 × 64 | 149.577 → 74.834 (2.00×) | 133.831 → 60.902 (2.20×) |
| 16 tool descriptions | 32 × 2,048 | 92.076 → 72.512 (1.27×) | 101.126 → 68.828 (1.47×) |
| 4,096 tool descriptions | 4 × 64 | 90.619 → 70.980 (1.28×) | 115.034 → 90.398 (1.27×) |

Times are per stream, including process launch and pipes. The benchmark
generates synthetic data and expected responses independently, discards
a warmup, alternates order and compares all reply bytes in five timed
rounds. Input and response hashes also matched between hosts. See the
[Windows samples](bench/results/projection-windows.json) and
[Linux samples](bench/results/projection-linux.json).

The index lives for one call to `jMany`. At least eight selectors and
256–65,535 live nodes enable a zeroed buffer of `4 + 8 * nodes` bytes.
Smaller inputs and larger indexes still work through sequential lookup.
Containers spanning 16 nodes or fewer stay linear. An array index below
eight does not trigger building an item list. Object bucket collisions
are resolved by parent identity and full decoded key comparison. A hash
alone never decides equality or a duplicate. Linear chains remain
possible. The executable grew from 32,256 to 38,912 bytes on Windows
and 30,958 to 37,701 bytes on Linux.

To repeat, build the baseline and updated query executables in separate
source trees, then run the following command with fresh output.

```sh
python3 -B bench/agent_projection.py --before ../h0-before/build/agent-query --after build/agent-query --out projection.json
```
