#!/usr/bin/env python3
"""Default behavior script: returns no expected behavior.

The runtime runs this script with `expect_behavior` before model steps when
`behavior_features` is enabled. It reads a JSON array of {"type": "...",
"description": "..."} objects from stdin and writes a JSON array of expected
behavior objects {"type": "...", "description": "..."} to stdout.
"""
import json
import sys


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] != "expect_behavior":
        print("usage: behavior_features.py expect_behavior", file=sys.stderr)
        return 2
    try:
        json.load(sys.stdin)
    except (ValueError, OSError):
        pass
    print("[]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
