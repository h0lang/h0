# Native tail transfers

A direct call can supply the entire return value. On Windows x64, Linux
x64 and RV64 the native compiler can jump to the next function with
bounded stack use. This also applies to a call in either selected arm of
a lazy conditional, to early returns and to [braced formulas](AGENT-EDITS.md).

```h0
0 {even(10000001,0x1234,7,11) & 255}
4-even {a ? odd(a-1,b+c,c,d) : b}
4-odd {a==0 ? b : even(a-1,b+d,c,d)}
```

The alternating calls add 7 exactly 5,000,001 times and 11 exactly
5,000,000 times, starting from 0x1234. The low byte is 187.

[agent-lines.h0](examples/agent-lines.h0) uses the same technique with
a shared byte view. It counts LF-separated records containing at least
one byte above ASCII space. A pending bit carries across input chunks,
including an unterminated last record. It is a byte counter and accepts
arbitrary input. For JSON validation see [agent-events.h0](examples/agent-events.h0).

```sh
./h0 build examples/agent-lines.h0 -o build/agent-lines
printf 'one\r\n \t\nthree\nlast' | build/agent-lines
```

The program prints 3. On Windows build with
`.\h0.cmd build examples/agent-lines.h0 -o build\agent-lines.exe`.

## What is eligible

- A call to another H0 section must use at most four scalar register arguments.
  Generated code releases the caller's frame and branches with the original
  return address.
- A self call can also reuse a fixed frame for more scalar arguments or
  incoming shared bytes. The outgoing argument area remains live. The
  target skips stack allocation and, on RV64, the return-address save.
  The compiler checks the actual prologue shape. It leaves other shapes alone.
- Calls involving mutable or typed parameters, tagged results, host
  operations and foreign functions keep the usual calling convention.
  Arithmetic around a call, such as `{1 + depth(a-1)}`, still needs a
  return to its caller. General recursion can exhaust the stack.
- Every optimized edge keeps its link record. Graphs and caller queries
  still describe the source calls. Programs that require a guaranteed stack bound
  can use an explicit loop.

## Execution checks

A Windows x64 build of the 8,192-section reverse chain in
[the capacity benchmark](CAPACITY.md) previously exhausted its default
stack. The optimized PE, ELF and raw RV64 programs all return 79. The
alternating example above returned 187 on each target. RV64 was run with
QEMU. An eight-argument rotation with a weighted final value and a nested
non-tail calculation also returned the expected values on all three
targets. The line counter processed 17,160,015 bytes and reported
1,040,001 records on both x64 hosts.
