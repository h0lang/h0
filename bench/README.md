# Reproducing H0 agent measurements

The [frozen capture](https://github.com/h0lang/h0/blob/23aef370c72cce3b3015cd1382906cf7eb45ff07/EVIDENCE.md) includes recorded edits, generated expressions, CSV results and the exact build digests. The [Korean report](../AGENT-LOOP.md) describes the observations and limits.

Build with `./h0 self-host` or `.\h0.cmd self-host` from the root first. Use Python 3.11+. For the SDK benchmarks and replay use `mcp==2.3.0` and `tiktoken==0.12.0`. The first tokenizer use may populate its cache. Decoding and token counts use local llama.cpp executables and the same GGUF file. Use fresh paths and trusted code. Runtime and decoding measurements execute generated programs.

## Replay without a model

```sh
git fetch origin refs/heads/codex/h0-agent-evidence-20261226
git worktree add --detach ../h0-agent-capture 23aef370c72cce3b3015cd1382906cf7eb45ff07
python -B bench/agent_replay.py --native-root . \
  --traffic ../h0-agent-capture/measurements/mcp.json \
  --decoded ../h0-agent-capture/measurements/decode.json --output replay > replay.json
```

Replay opens four MCP sessions with the traffic program's entry and seven zero-valued functions. The host applies the recorded bodies in order and compares the seven patches with a cumulative patch and the full snapshot. Adding `--run-local` with a fresh output directory also compiles and runs the programs. The checker itself never runs them. Some recorded expressions are wrong. Use [the authored application](../examples/agent-traffic.h0) for calculations.

## Measure a new run

```sh
python -B bench/agent_runtime.py --native-root . --rounds 11 --output timing > timing.json
# Linux only
python -B bench/agent_stream.py --runtime-output timing > pipe.json
mkdir candidates
python -B bench/agent_roundtrip.py --native-root . --compiler-source build/stage1.h0 \
  --worker --repeat 20 --rounds 5 --candidates candidates > traffic.json
python -B bench/agent_decode.py --native-root . --traffic traffic.json --output decoded \
  --compare-brief --completion "$LLAMA_COMPLETION" --model "$MODEL_GGUF" > decoded.json
python -B bench/agent_usage.py --decoded decoded.json --model "$MODEL_GGUF" \
  --tokenizer "$LLAMA_TOKENIZE" > usage.json
```

Preserve the exact JSON bytes. Capture stdout as UTF-8, for example with a POSIX shell or Windows cmd. Older Windows PowerShell redirection can produce UTF-16. The replay checks the traffic digest against the file used to decode.

- Timings include process startup. Baseline and candidate alternate after one discarded warmup each. For the optional legacy comparison supply `--python-before` and `--python-after` with paths to the two independent compilers.
- Packet counts cover the compact tool name and arguments plus one structured reply. The document host owns the original. Tool schemas and text replies are reported separately. Reasoning, transport overhead, host display and behavior checks are outside the count.
- The decoder received seven tasks with 40 rows of actual traffic, including repeated inputs. Agreement on a column does not imply general correctness. The model generated expressions. The host controlled tool calls and edits.
- A WSL2 run showed a slower default Python pipe despite lower child CPU use. Compare the blocking writer and redirected file with the default path before drawing throughput conclusions.
