# Count matching bytes in a shared view

Use this pattern for a byte-level count, such as LF bytes in a log or NUL bytes in a binary payload. It counts bytes, not Unicode scalar values or displayed characters.

```h0
1count_byte_255'a b0 @Za +bEBac255 b
```

The exported function takes one shared byte view `a` and returns a u64 count. `b0` initializes the outer accumulator. `Za` gives the byte length; `@Za` runs that many iterations and binds the next free scalar register `c` as the index. `Bac` reads byte `a[c]`. The prefix expression `EBac255` compares that byte with decimal 255 and produces 0 or 1; `+b` adds the flag to the accumulator. The final `b` returns it.

The loop body has one add instruction, so it needs no explicit block count or TAB. Empty input performs no iterations and returns zero. The outer accumulator survives the loop; the loop index expires. Comparing `c` directly with the target would count positions rather than matching bytes. A byte view itself cannot be compared with a scalar.

## Adapt the target

Keep the view argument, accumulator and byte-read expression. Change the export name and final decimal comparison target for the task. These unedited model outputs were checked, built and run on Windows x64:

```h0
1count_zero'a b0 @Za +bEBac0 b
1count_lf'a b0 @Za +bEBac10 b
1count_upper_e'a b0 @Za +bEBac69 b
```

| Export | Target byte | Small input as hexadecimal bytes | Expected count |
| --- | --- | --- | --- |
| `count_zero` | 0 | `00 01 00` | 2 |
| `count_lf` | 10 | `61 0a 62 0a` | 2 |
| `count_upper_e` | 69, ASCII uppercase E | `45 65 45` | 2 |

These are exported functions, not standalone console programs. Integrate an export into the caller's source or test harness, preserve section order, run the target's native check/build commands, and compare observable results. Test empty input, target-only input, nonmatching bytes, control bytes and representative text. Passing source checking alone does not establish the count.

## Validation and limits

The reference and adapted functions were tested with the native Windows x64 seed pinned by compiler source `40773e91093de4433e61536b7ca5fa45a6f19289`. Each adapted function passed 36 fixture cases, including empty, singleton, repeated target, all 256 byte values, text/control inputs and fixed random byte buffers. This does not establish another compiler version or target.

In the [reference-guided adaptation record](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-qwen3-4b-reference-adaptation-record-2026-12-03.json), Qwen3-4B-Q4_K_M received the complete byte-255 counter algorithm before producing the three adapted functions. No model output was edited and no paid model API was used. The record includes all prompts/responses, fixture inputs/reference counts, harness source and recorded native checks. This is adaptation of a supplied algorithm on closely related tasks, not independent algorithm invention, general model accuracy, token savings or outside adoption. Record SHA-256: `e14df0b9e429d41e651bd690d766d7479e9c6e70095e8afd607bc2760ddebc45`.
