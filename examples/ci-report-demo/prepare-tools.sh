#!/bin/sh
set -eu

cd "$(dirname "$0")"
if [ "$(uname -s)" != Linux ] || [ "$(uname -m)" != x86_64 ]; then
    echo "This demo requires Linux x64." >&2
    exit 1
fi

stage=$(mktemp -d .h0-tools.XXXXXX)
cleanup() {
    rm -f "$stage/h0-jq" "$stage/h0-grep" "$stage/h0-md"
    rmdir "$stage"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

for spec in 'h0-jq v0.2.0' 'h0-grep v0.1.1' 'h0-md v0.1.2'; do
    tool=${spec% *}
    version=${spec#* }
    curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
        --output "$stage/$tool" \
        "https://github.com/h0lang/$tool/releases/download/$version/$tool-linux-x64"
done

(
    cd "$stage"
    sha256sum -c <<'SUMS'
51e38bd9a796640f172a2514cb83a567f929cc76cdd4d62b143a4adb71705618  h0-jq
66162998f1dfb9954ab8243b8c5f02040db68f2eaad859c13bb595333a04e485  h0-grep
5f5f167cbb2858dc61f98ea21cd7c4b02e5011ec443b51935eb764835f0ad390  h0-md
SUMS
)

mkdir -p bin
chmod 755 "$stage/h0-jq" "$stage/h0-grep" "$stage/h0-md"
mv -f "$stage/h0-jq" "$stage/h0-grep" "$stage/h0-md" bin/
