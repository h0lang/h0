# Named u64 scalar helpers

`std/scalar.h0` provides 20 pure u64 helpers so callers can reuse named operations rather than copy their Tape bodies. This module uses the existing CLI module-loading mechanism. Its exports share the translation unit's name space; avoid defining another export with the same name.

Put `# std/scalar.h0` in a comment within the source file's first eight lines. The CLI appends the module before checking or building:

```sh
./h0 check examples/scalar-library.h0
./h0 run examples/scalar-library.h0
```

On Windows use `h0.cmd` instead of `./h0`. The example returns exit status zero when its two assertions pass. Alternatively, supply `--with std/scalar.h0` explicitly. Specifying both the comment and that same `--with` path loads the file once.

This is a source addition. An older compiler archive or immutable container image does not acquire it automatically: use a checkout containing `std/scalar.h0`, or copy the module into an existing toolchain's `std/` directory. The compiler seed itself is unchanged. No package or model API is required.

## Direct import in the source build

The rebuilt compiler accepts `>+S` on the first line, including in the check, focus and body proposal protocols. Use `>+1S` to add standard I/O. Pick one loading method per program to avoid duplicate names. With this import `3 {min_u64(a, b+c)}` calls the same helper as a prefix call. The earlier seeds still use the comment or `--with` forms above.

## API

Arguments and results are unsigned 64-bit integers. Mathematical formulas below describe the result; `MAX` is 18446744073709551615. Unless stated otherwise, arithmetic inside Tape wraps modulo 2^64.

| Export | Arguments | Result |
| --- | --- | --- |
| `add_wrap` | a, b | (a + b) modulo 2^64 |
| `sub_wrap` | a, b | (a - b) modulo 2^64 |
| `mul_wrap` | a, b | (a * b) modulo 2^64 |
| `min_u64` | a, b | Unsigned minimum |
| `max_u64` | a, b | Unsigned maximum |
| `distance` | a, b | Mathematical unsigned absolute difference |
| `add_sat` | a, b | min(a + b, MAX), using the mathematical sum |
| `sub_sat` | a, b | max(a - b, 0), using the mathematical difference |
| `div_zero` | a, b | floor(a / b), or zero when b is zero |
| `mod_zero` | a, b | a modulo b, or zero when b is zero |
| `rotate_left` | a, b | Rotate a left by b modulo 64 |
| `rotate_right` | a, b | Rotate a right by b modulo 64 |
| `mask_low` | a | Lowest a bits set; all bits set when a >= 64 |
| `is_power_two` | a | One for a nonzero power of two, otherwise zero |
| `ones` | a | Count of set bits |
| `parity` | a | Set-bit count modulo two |
| `clamp_u64` | a, b, c | Clamp a to inclusive bounds b,c; requires b <= c |
| `midpoint` | a, b | floor((a + b) / 2), without overflowing the mathematical sum |
| `clear_lowest` | a | Clear the lowest set bit; zero remains zero |
| `ceil_div` | a, b | Mathematical ceiling of a / b, or zero when b is zero |

## Compose calls

Use the normal named-call syntax with literal TAB separators. For example, the following export returns min(abs(a-b), c):

```h0
3cap_distance d:distance	ab :min_u64	dc
```

The two other arguments of `distance` need no separator because `a` and `b` are register operands. The TAB after each call name is significant. Bind the distance to the next free register `d`, then pass `d,c` to `min_u64`.

An overflow-safe rounded-up average can reuse `midpoint`:

```h0
2average_up c:midpoint	ab +c&^ab1
```

It adds the low bit of a XOR b to the floor average. Unlike adding the arguments first in u64, this preserves the mathematical result when their sum exceeds MAX. For unordered clamp endpoints, sort the bounds before calling `clamp_u64`:

```h0
3clamp_unordered d:min_u64	bc e:max_u64	bc :clamp_u64	ade
```

## Direct native and MCP use

The comment is interpreted by the CLI wrapper. Passing a string directly to a seed or to `h0_check_source` does not run the CLI's module loader. For those routes, include the module's source after the caller in the same Tape input. Do not use `>std/scalar.h0` or `:0.distance` for this native CLI mechanism. See [compiler MCP](MCP-COMPILER.md) for the source checker's input and timeout limits.

## Verification

With Python 3.10+, run `python -B .github/scripts/test_scalar_library.py`. It uses the actual CLI to auto-load the module and checks 128 edge/random inputs for each of the 20 exports plus six compositions: 3,328 behavior assertions per host. Composition coverage includes capped distance, rounded-up average, zero-safe alignment, rotate/XOR, mask exclusion and unordered clamp. Fixtures use independent Python integer formulas. It also checks all three source-check targets, explicit module loading, de-duplication, a compiled wrong-result control that must fail its oracle, and source/output paths containing spaces. On Windows it also uses batch-wrapper filenames containing spaces and literal percent-delimited text. Source/output filenames also exercise percent-delimited text and shell metacharacters without creating directories.

The script writes only files in an existing output directory. Set `H0_TEST_OUTPUT_DIR` to select it. All verifier-created source, binary, report and wrapper-fixture files stay in that directory. Windows wrapper fixtures change only the lookup path for the existing toolchain's PowerShell implementation; the toolchain directory is not modified. Local validation passed on Windows x64 and Linux x64 under WSL; the Linux replay used the current shell wrapper with only its toolchain-root path adapted. CI uses the repository wrappers directly. These finite tests do not prove arbitrary-input correctness or improved model accuracy. No model was invoked to produce the composition examples.
