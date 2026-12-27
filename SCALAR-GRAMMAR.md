# Constrain a pure-u64 expression export

To generate a native MCP tool, see [named inputs and expression binding](NAMED-FORMULAS.md). Use `--tool --formula --names` with `--name` to fix the interface. Add `--helpers-only --helpers ceil_div` to limit scalar generation to inputs, unsigned literals and calls to that helper.

Generate a signature-specific GBNF file for llama.cpp. Python 3.10+ is required; no Python packages or network requests are used by the generator. Compiler/model/client binaries are separate downloads.

From the source checkout, write to an existing directory:

```sh
python -B scalar-expression-grammar.py --name choose --arity 3 --max-depth 3 --output choose.gbnf
```

The output file must be new and its parent must already exist. Omit `--output` to print GBNF to stdout. The generator creates no directories and removes no files. Pass the resulting file to the compatible llama.cpp client's `--grammar-file` option. The parser check used llama-completion build 12925, commit 58bd04a05. See the pinned upstream GBNF guide: https://github.com/ggml-org/llama.cpp/blob/58bd04a058809625c626f84ca2b0158481fa8006/grammars/README.md

The grammar fixes the requested name and arity and constrains the body to one pure u64 expression. It permits arguments a..h as appropriate for arity 1..8, canonical decimal literals 0..18446744073709551615, unary operations, binary arithmetic/bit/compare/shift/logical operations, and lazy `\i` selection. Binary/ternary operands use literal TAB separators. The example command targets `3choose` at depth 3.

Supported depth is 0..8 (default 4). This is an expression subset: no local bindings, named calls, imports, byte views, loops, tags or effects. It is not a complete H0 grammar. Completed output still needs a native source check and independent behavior fixtures. Token limits can truncate expressions, compiler limits can reject large output, and division/remainder can trap on zero. The grammar does not establish intended behavior.

## Body-only generation and formulas in the source build

```sh
python -B scalar-expression-grammar.py --arity 3 --body-only --formula --output metric.gbnf
```

`--body-only` removes the header and optional final LF. The generated string can go straight into the `body` field of [h0_propose](AGENT-EDITS.md). The host supplies the function identity and arity. Omit `--formula` to preserve prefix notation. Without `--body-only`, supply `--name` to generate an export.

`--formula` uses a braced infix u64 subset. An example is `{c && a>b ? (a-b)/c : 0}`. Depth zero allows an argument or decimal. At higher depths the outer expression supports up to three binary operators per chain, capped by the depth, and one optional conditional. The depth bounds recursive unary or parenthesized terms in each chain. The grammar budgets the longest spelling, including optional spaces, within 512 bytes. Deeply nested operands can have a narrower decimal range. The compiler accepts additional valid expressions outside this constrained subset.

When the caller imports `>+S`, add `--scalar-helpers` with `--formula` to allow `min_u64`, `max_u64`, `add_sat`, `sub_sat`, `ceil_div`, `div_zero`, `mod_zero` and `distance`. The generator reserves bytes for each name, comma and pair of parentheses. Without the flag, calls stay outside the generated subset.

## Constrain reads from shared byte arguments

```sh
python -B scalar-expression-grammar.py --name field --arity 2 --formula --shared a --output field.gbnf
python -B scalar-expression-grammar.py --name field --arity 2 --formula --shared a --brief
```

The first command targets `2field'a`, with shared bytes in `a` and a u64 in `b`. A possible completion is `2field'a {a.le32(b,0)}`. Supply the letters in argument order, without separators. For example, `--arity 3 --shared ac` reserves `a` and `c` for bytes and keeps `b` scalar. All arguments may be views. Use `--body-only` to omit the header.

With `--shared`, the generator permits hex constants and byte lengths. At positive depth it also permits [byte reads](WIRE.md) with a lazy fallback for a short input. Add `--allow-trapping-reads` to permit `a[b]` and wide reads without a fallback. The default policy covers the read itself. A bad arithmetic expression in the index or chosen fallback can still trap, and unsigned address calculations can wrap. Inspect behavior on representative inputs.

If a message format fixes the byte order, pass `--byte-order big` or `--byte-order little` on both commands. This restricts the wide read operators. It does not validate the selected field width or the interpretation of the value. The default is `both`.

## Pair a short guide with the grammar

Use the same arguments twice. Pass the GBNF to the decoder locally. Send the short output of the second command along with the actual task to the model.

```sh
python -B scalar-expression-grammar.py --arity 3 --body-only --formula --scalar-helpers --output metric-helpers.gbnf
python -B scalar-expression-grammar.py --arity 3 --body-only --formula --scalar-helpers --brief
```

`--brief` prints a single instruction line. The line reflects the argument registers, header, prefix or infix notation and helper availability. The decoder enforces the full operator and depth limits. With depth zero the line omits operator and helper suggestions. Prompt length and arithmetic accuracy are separate measurements.

An accepted expression can still calculate the wrong value or divide by zero. The earlier validation record below covers the original export grammar.

## Validation scope

The [standalone preview validation record](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-scalar-expression-grammar-preview-2026-12-09-r2-verification.json) records native Windows x64 and Linux x64 under WSL results: 97 independently constructed expressions, including every supported operator, plus eight full-width ABI cases passed the same 784 Python-oracle assertions on each platform. A wrong-expected-value control failed on both. The emitted numeric rule passed 1009 positive and 1010 negative string checks. The actual llama.cpp parser accepted the sample grammar; an undefined-rule control was rejected during initialization. Zero model tokens were requested in these parser checks.

These finite checks do not prove every grammar derivation compiles, and the expressions were not sampled from the grammar or generated by a model. No improvement in model accuracy, task success, latency or cost is established.

The source CI checks the actual emitted `unsigned` rule and resolves its referenced numeric rules. Two mutation controls must be rejected: allowing leading zeros/out-of-range 20-digit values, and removing 20-digit values entirely. It also checks all eight supported argument counts using full-width values, for a total of 784 behavior assertions on each host. Run its native tests from the checkout:

```sh
python -B .github/scripts/test_scalar_expression_grammar.py
```

The test uses the matching seed under `bootstrap/seed` and retains flat artifacts in the checkout root by default. Optionally set `H0_TEST_OUTPUT_DIR` to another existing writable directory and `H0_TEST_NATIVE_SEED` to a host-native seed executable. It creates no directories and removes no artifacts.

For behavior checks on generated exports, use [the scalar fixture checker](SCALAR-CHECK.md). The source helper is separate from older native compiler archives.
