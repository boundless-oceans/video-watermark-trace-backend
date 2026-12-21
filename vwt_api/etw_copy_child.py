"""Single-use copy worker for the local ETW probe. No ETW privileges required."""

import json
import os
import sys


def main():
    # The parent sends the request only after the PID filter and consumer are ready.
    request = sys.stdin.buffer.readline()
    if not request:
        return 1
    source, target, remaining = json.loads(request)
    if not 0 < remaining <= 16 * 1024 * 1024:
        return 2
    with open(source, "rb") as original, open(target, "xb", buffering=0) as copy:
        while remaining:
            block = original.read(min(remaining, 128 * 1024))
            if not block or copy.write(block) != len(block):
                return 3
            remaining -= len(block)
        if original.read(1):
            return 4
        os.fsync(copy.fileno())
    if sys.argv[1:] == ["--wait-for-check"]:
        # Keep the process alive after closing the file until the parent releases stdin.
        sys.stdout.buffer.write(b"1")
        sys.stdout.buffer.flush()
        sys.stdin.buffer.read(1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
