# Named formula inputs

A formula can name the function's inputs in order. Each name is local to
one pair of braces. Names are convenient when the input order matters or
when the formula also defines an MCP interface.

```h0
>+S
3budget {|limit,used,unit| div_zero(sub_sat(limit,used),unit)}
3byte_or'a {|data,offset,fallback| data.get(offset,fallback)}
1length'a {|payload| payload.len}
1size'a {|message| length(message)}
```

The first function has the same lowering as
`3budget {div_zero(sub_sat(a,b),c)}`. The second takes one shared
byte view and two unsigned integers. The quote on the header still
selects the byte slot. The fourth calls a function taking a shared view.

- Use `|name,...|` before the first operand, with one distinct identifier
  per argument, in header order. Whitespace around commas is optional.
  Names are case-sensitive ASCII H0 identifiers of 1–64 bytes. The
  entire content of the braces, including the list, fits in 512 bytes.
- In a named formula, input references must use the listed names.
  A call such as `size(message)` still uses the program's function table.
  A name followed by `(` is a call. The alias of an argument always
  reads that register's current value.
- For locals or a loop index use an ordinary positional formula. Other
  formulas in the function retain their own independent scope. Error
  E142 points to a malformed parameter list or unknown named input.
  Named and positional operands share the same bounds, arithmetic,
  short-circuit and target checks.

## Export a tool

Put `#tool` directly above a public function whose body starts with a
named formula. The generator can take the parameter names directly from
the list. A description after `|` is optional. If the annotation also
lists names, they must match in order. For a program using other
instructions before the formula, list the names in the annotation.

```h0
>+S
#tool | Round the task count up to whole batches.
2batches {|tasks,workers| ceil_div(tasks,workers)}
```

[Build instructions](TOOL-EXPORT.md) cover Windows and Linux, the
generated source, protocol subset and how to inspect the schema. Try
the [14-tool library](examples/tools/generated.h0). From a rebuilt
checkout run `./h0 tools examples/tools/generated.h0 --schema`, then
`./h0 tools examples/tools/generated.h0 -o tools-server`. On Windows
use `.\h0.cmd` and a new output filename ending in `.exe`.

## Let a model supply one expression

The [grammar generator](scalar-expression-grammar.py) can fix the tool
signature, byte order, permitted read width and list of available
operations. The model can supply just the expression. Keep the flags
identical for the brief, grammar and binding.

```sh
set -- --tool --formula --name batches --names tasks,workers \
  --helpers-only --helpers ceil_div --expression-only
python3 -B scalar-expression-grammar.py "$@" --brief
python3 -B scalar-expression-grammar.py "$@" --output batches.gbnf
# Use a model completion here, or try this candidate.
printf '%s\n' 'ceil_div(tasks,workers)' > candidate.txt
python3 -B scalar-expression-grammar.py "$@" --bind candidate.txt --output tasks.h0
./h0 tools tasks.h0 --schema
./h0 tools tasks.h0 -o batches-server
```

```powershell
$opts = @('--tool','--formula','--name','batches','--names','tasks,workers',
          '--helpers-only','--helpers','ceil_div','--expression-only')
python -B scalar-expression-grammar.py @opts --brief
python -B scalar-expression-grammar.py @opts --output batches.gbnf
'ceil_div(tasks,workers)' | Set-Content -Encoding ascii -Path candidate.txt
python -B scalar-expression-grammar.py @opts --bind candidate.txt --output tasks.h0
.\h0.cmd tools tasks.h0 --schema
.\h0.cmd tools tasks.h0 -o batches-server.exe
```

- `--names` infers the arity. Pass up to eight distinct input names,
  with a total of at most 256 ASCII bytes including commas for the
  bounded grammar. `--shared a` marks the first slot as a byte view.
- `--tool` produces the full named library by default. It excludes raw
  division and remainder operators and byte reads without a fallback.
  `--expression-only` omits the declaration, parameter list and braces.
- `--tool --batch` emits [`#tool[]`](TOOL-BATCH.md). The model can use
  the same expression for one row. With `--expression-only` pass
  `--batch` when binding to select the array interface for the server.
  For `batches`, `{"items":[{"tasks":17,"workers":4}]}` returns
  `{"value":[5]}`.
- `--helpers` takes a comma-separated list of binary functions in
  `std/scalar.h0` from the [supported set](SCALAR-GRAMMAR.md). It
  enables the import. `--helpers-only` limits a scalar expression to
  inputs, unsigned literals and these helper calls.
- For binary data pass flags such as `--name field --names data,offset,missing
  --shared a --byte-order little --view-access 16`. The resulting grammar
  allows byte length and one read width. Choose `length` to allow only
  lengths, `8` for a single byte, or `16`, `32`, `64` for wider fields.
  All byte offsets are zero-based. State the units in the task.
- `--bind` reads at most 1,024 bytes of input including whitespace.
  It checks the expression's byte limit and vocabulary and inserts
  it into the named header. Use the compiler to check syntax and types.
  Review the resulting source before execution. A correct signature and
  valid formula do not establish that the math or choice of offset is
  right.

## Observations on a local model

The 14 bodies in the example came from a local Qwen2.5-Coder-3B-Instruct
Q4_K_M run with llama-completion and a fixed seed. The surrounding code
was assembled from signatures and the descriptions were edited for
readability. Six tasks were used during guide development. Eight more
tasks were recorded separately. Both runs below used the final grammar
generator, the same tasks and 256 native tool calls per task. The scoped
run supplies extra information from the caller, such as the choice of
rounding function or field width. It measures the effect of giving this
information to the generator.

| Input group | All 256 correct, general | All 256 correct, scoped | Matched calls, general | Matched calls, scoped |
| --- | ---: | ---: | ---: | ---: |
| Development | 4/6 | 6/6 | 1,313/1,536 | 1,536/1,536 |
| Additional | 6/8 | 7/8 | 1,817/2,048 | 2,021/2,048 |
| Total | 10/14 | 13/14 | 3,130/3,584 | 3,557/3,584 |

The additional task that missed 27 reads said “at index”. The generated
formula used `index * 4` for a 32-bit field. The workload expected a byte
offset. A separate run with “zero-based byte offset” used `index` and
matched all 256. The combined server uses that clarified body. This
follow-up is excluded from the table. These are small workload
observations with one model, a single decode per configuration and
deterministic inputs. They do not estimate general completion rates.

[Recorded expressions and hashes](bench/results/named-tools.json) include
both successful and unsuccessful outputs. Use the following command to
[replay them](bench/agent_tools.py) locally. Choose a new directory on an
executable filesystem. The replay uses Python's standard library and the
rebuilt compiler. It regenerates GBNF and prompt files, checks their
hashes, builds native processes, records live MCP requests and responses,
and compares the matching counts and response hashes. It requires no
model or network access.

```sh
python3 -B bench/agent_tools.py --out tools-replay
```

For inference, use the recorded executable and model hashes, runtime
options and the generated prompt and GBNF files with `-p` and
`--grammar-file`. The capture excludes the CLI end-of-text marker and
surrounding formatting. Runtime and hardware can affect new decodes.
