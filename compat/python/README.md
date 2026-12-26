# Optional Python compiler port

The native compiler uses no Python runtime. This directory is only for maintainers of the earlier Python H0 tree at `37e3b4344436fb3c87fd920a1ffa7631c8df10c5`. Its base history is separate from the native repository.

The [complete 21-file patch](https://github.com/h0lang/h0/blob/23aef370c72cce3b3015cd1382906cf7eb45ff07/compat/python/agent-loop.patch) is pinned with the measurement data. It was applied to a clean copy and matched the committed Python workspace. In a clean legacy checkout, use `git -c core.autocrlf=false apply --check PATH_TO_PATCH` followed by the same command without `--check`.

[agent-core.patch](agent-core.patch) updates the legacy parser, compiler, driver and reference. The [JSON Lines session](h0_session.py) and the shared sources are tracked directly here. The Korean quickstart on `main` links to the detailed frozen report. To use this version instead of the complete patch, from the native root run the following with a fresh legacy copy in `../h0-python`.

```sh
git -C ../h0-python -c core.autocrlf=false apply --check "$PWD/compat/python/agent-core.patch"
git -C ../h0-python -c core.autocrlf=false apply "$PWD/compat/python/agent-core.patch"
git archive HEAD:compat/python h0_session.py | tar -xk -C ../h0-python
git archive HEAD h0_patch.py std/scalar.h0 examples/agent-budget.h0 examples/agent-batches.h0 AGENT-LOOP.md 'bench/agent_*.py' | tar -xk -C ../h0-python
cd ../h0-python
python -B h0.py check examples/agent-batches.h0 --json
python -B h0.py agent examples/agent-budget.h0
```

Send `{"op":"focus","selector":"capacity"}` on one line. Copy the returned `ref` into a request like `{"op":"propose","ref":"REF","body":"{c && a > b ? (a-b)/c : 0}","reply":"patch"}`. For cumulative changes request `{"op":"snapshot","patch_only":true}`. The adapter only changes its in-memory draft.
