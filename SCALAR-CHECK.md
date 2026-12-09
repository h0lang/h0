# Check a scalar export against fixtures

`check-scalar.py` runs deterministic, pure u64 exports with caller-supplied expected results. It requires Python 3.10+ and the host-native seed in `bootstrap/seed`. It uses no Python packages or network access. This source tool is separate from older native release archives.

Source must contain named exports and optional helpers, without an entrypoint. For example, save `subtract.h0`:

```h0
2wrap_sub -ab
```

Save `subtract.json` with canonical unsigned decimal strings:

```json
{"export":"wrap_sub","arity":2,"cases":[{"arguments":["5","3"],"expected":"2"},{"arguments":["0","1"],"expected":"18446744073709551615"}]}
```

From the source checkout, with an existing writable output directory:

```sh
python3 -B check-scalar.py --compiler bootstrap/seed/h0-linux-x64 --source subtract.h0 --fixtures subtract.json --output .
```

On Windows:

```powershell
python -B check-scalar.py --compiler bootstrap/seed/h0-windows-x64.exe --source subtract.h0 --fixtures subtract.json --output .
```

Pass the seed executable itself, not `h0` or `h0.cmd`. `--output` must already exist. Uniquely named source and native executables remain there; the checker creates no directories and removes no artifacts.

Exit 0 and JSON status `pass` mean every supplied case passed. Exit 1 and status `mismatch` report the first mismatch, with its zero-based global fixture index, arguments, expected value and actual value. Exit 2 covers input, source, build and execution errors. Argument-parser usage errors use ordinary text output.

Support is limited to pure u64 functions, 1..26 arguments subject to native compiler support, and 1..4096 cases. Values are decimal strings in 0..18446744073709551615. Supply independent expected results rather than computing them from the candidate expression.

Cases run in batches of 128. On a mismatch the checker reruns that call eight times and reconstructs the 64-bit actual value from exit-status bytes. Side effects, nondeterminism, and traps imitating protocol exit values are outside this contract. Candidate code executes locally. A source check and finite passing fixtures do not prove general correctness.

The native Windows/Linux CI regressions cover wrapping arithmetic, full-width mismatch readback, an unordered-clamp counterexample, the second-batch boundary, source errors and invalid fixture input. [The public guide](https://hae.so/project-h0/scalar-check.md) preserves the separate failed local model experiments that motivated the counterexample workflow; these do not establish an improved model success rate.
