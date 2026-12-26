"""Re-encode recorded prompts and completions with their own local GGUF vocabulary."""
import argparse
import json
from pathlib import Path
import subprocess

from agent_decode import hash_file


def encoded_length(tokenizer, model, text, generated=False):
    args = [tokenizer, "--offline", "-m", model, "--ids", "--no-escape", "-p", text]
    if generated:
        args.extend(["--no-bos", "--no-parse-special"])
    raw = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=True)
    ids = json.loads(raw.stdout)
    if not isinstance(ids, list) or not all(type(item) is int for item in ids):
        raise ValueError("Expected a list of token IDs")
    return len(ids)


def usage(args):
    run = json.loads(args.decoded.read_bytes())
    if hash_file(args.model) != run["model_sha256"]:
        raise ValueError("The model does not match the recorded run")
    records = []
    for row in run["measurements"]:
        variant = row["variant"]
        prompt = run["prompt"].format(run["guides"][variant], row["task"])
        records.append(dict(name=row["name"], variant=variant, exact_column=row["exact_column"],
                            prompt_tokens=encoded_length(args.tokenizer, args.model, prompt),
                            response_tokens=encoded_length(args.tokenizer, args.model, row["generated"], True)))
    totals = {}
    for variant in run["guides"]:
        subset = [record for record in records if record["variant"] == variant]
        sent = sum(record["prompt_tokens"] for record in subset)
        received = sum(record["response_tokens"] for record in subset)
        exact = sum(record["exact_column"] for record in subset)
        totals[variant] = dict(attempts=len(subset), exact=exact, prompt=sent, response=received,
                               total=sent + received, tokens_per_success=(sent + received) / exact if exact else None)
    return dict(model=run["model"], model_sha256=run["model_sha256"], tokenizer_sha256=hash_file(args.tokenizer),
                decoded_sha256=hash_file(args.decoded), totals=totals, records=records,
                scope="Re-tokenized text only. Includes chat headers, instructions and failed attempts. "
                      "Excludes stop tokens, compiler tools, network, grading and model internals.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("decoded", "model", "tokenizer"):
        parser.add_argument("--" + name, required=True, type=Path)
    print(json.dumps(usage(parser.parse_args()), indent=2))
