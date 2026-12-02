#!/bin/sh
set -eu

image=$1
workspace=$(mktemp -d "${RUNNER_TEMP:-/tmp}/h0-compiler.XXXXXXXX")
trap 'rm -f "$workspace/calendar.h0" "$workspace/calendar"; rmdir "$workspace"' EXIT

docker run --rm --network none --entrypoint id "$image" -u | grep -Fx 65532
docker run --rm --network none "$image" check /opt/h0/examples/calendar.h0
calendar=$(docker run --rm --network none "$image" run /opt/h0/examples/calendar.h0 -- 2026)
printf '%s\n' "$calendar" | grep -F '2026-01'

cp "$2" "$workspace/calendar.h0"
docker run --rm --network none --user "$(id -u):$(id -g)" \
    --mount "type=bind,src=$workspace,dst=/work" \
    "$image" build calendar.h0 -o calendar
test -x "$workspace/calendar"
calendar=$("$workspace/calendar" 2026)
printf '%s\n' "$calendar" | grep -F '2026-01'
printf '%s\n' 'Verified non-root H0, calendar check, in-container execution, and a host-runnable Linux x64 binary.'
