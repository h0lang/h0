"""Apply a checked H0 proposal or patch-only snapshot to a new file. Read its JSON on stdin."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys


def ranges(base, candidate):
    """One minimal UTF-8 edit per changed physical line, based on the original bytes."""
    offset = 0
    edits = []
    for before, after in zip(base.split(b"\n"), candidate.split(b"\n"), strict=True):
        if before != after:
            old, new = before.decode("utf-8"), after.decode("utf-8")
            left, tail = 0, 0
            limit = min(len(old), len(new))
            while left < limit and old[left] == new[left]:
                left += 1
            while left + tail < limit and old[-1-tail] == new[-1-tail]:
                tail += 1
            edits.append(dict(start=offset + len(old[:left].encode("utf-8")),
                              end=offset + len(old[:len(old)-tail].encode("utf-8")),
                              text=new[left:len(new)-tail]))
        offset += len(before) + 1
    return edits


def apply(base, packet):
    """Reject stale bases, rejected checks, overlapping runs and a mismatched result."""
    if not isinstance(packet, dict) or sha256(base).hexdigest() != packet.get("base_source_sha256"):
        raise ValueError("The base file does not match the original document")
    check = packet.get("check")
    target = packet.get("source_sha256")
    edits = packet.get("edits")
    if "check" in packet:
        valid = (isinstance(check, dict) and check.get("valid") is True and check.get("check_only") is True
                 and check.get("source_sha256") == target)
    else:
        valid = packet.get("accepted") is True and packet.get("check_only") is True
    if not valid or not isinstance(edits, list):
        raise ValueError("Expected an accepted proposal or checked snapshot with edits")
    result = bytearray()
    cursor = 0
    for item in edits:
        if not isinstance(item, dict):
            raise ValueError("Invalid edit")
        start, end, text = (item.get(k) for k in ("start", "end", "text"))
        if (type(start) is not int or type(end) is not int or not isinstance(text, str)
                or not cursor <= start <= end <= len(base) or "\n" in text or "\r" in text):
            raise ValueError("Invalid byte range or replacement")
        for index in (start, end):
            if index < len(base) and base[index] & 0xC0 == 0x80:
                raise ValueError("Edit would split UTF-8")
        result.extend(base[cursor:start])
        result.extend(text.encode("utf-8"))
        cursor = end
    result.extend(base[cursor:])
    if sha256(result).hexdigest() != target:
        raise ValueError("Candidate bytes do not match the checked document")
    result.decode("utf-8")
    return bytes(result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument("--out", type=Path, required=True, help="New file to create")
    args = parser.parse_args()
    try:
        result = apply(args.original.read_bytes(), json.loads(sys.stdin.buffer.read().decode("utf-8")))
        with args.out.open("xb") as destination:
            destination.write(result)
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
