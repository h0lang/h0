#!/bin/sh
set -eu

image=$1
workspace=$(mktemp -d "${RUNNER_TEMP:-/tmp}/h0-compiler.XXXXXXXX")
trap 'rm -f "$workspace/calendar.h0" "$workspace/calendar" "$workspace/corpus.jsonl"; rmdir "$workspace"' EXIT

docker run --rm --network none --entrypoint id "$image" -u | grep -Fx 65532
docker run --rm --network none "$image" check /opt/h0/examples/calendar.h0
calendar=$(docker run --rm --network none "$image" run /opt/h0/examples/calendar.h0 -- 2026)
printf '%s\n' "$calendar" | grep -F '2026-01'
docker run --rm --network none "$image" corpus /opt/h0/bootstrap/fixtures/corpus-escape.h0 > "$workspace/corpus.jsonl"
toolchain=$(dirname "$(dirname "$2")")
cmp "$toolchain/bootstrap/fixtures/corpus-escape.jsonl" "$workspace/corpus.jsonl"

expect_check_rejection() {
    expected_message=$1
    shift
    if rejection=$(docker run --rm --network none "$image" check /opt/h0/examples/calendar.h0 "$@" 2>&1); then
        printf '%s\n' 'Expected the installed H0 check command to reject these arguments.' >&2
        return 1
    else
        rejection_status=$?
    fi
    if [ "$rejection_status" -ne 2 ]; then
        printf 'Unexpected rejection exit %s: %s\n' "$rejection_status" "$rejection" >&2
        return 1
    fi
    printf '%s\n' "$rejection" | grep -F "$expected_message" >/dev/null
}

expect_check_rejection 'unknown option: --json' --json
expect_check_rejection 'missing value for --target' --target
expect_check_rejection 'unknown target: bogus' --target bogus --target linux

cp "$2" "$workspace/calendar.h0"
docker run --rm --network none --user "$(id -u):$(id -g)" \
    --mount "type=bind,src=$workspace,dst=/work" \
    "$image" build calendar.h0 -o calendar
test -x "$workspace/calendar"
calendar=$("$workspace/calendar" 2026)
printf '%s\n' "$calendar" | grep -F '2026-01'
printf '%s\n' 'Verified non-root H0, corpus JSON escaping, strict check arguments, calendar check, in-container execution, and a host-runnable Linux x64 binary.'
