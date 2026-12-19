"""ABox 部署入口。"""
from __future__ import annotations

import argparse
import sys

import start


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="multi-freehand plugin abox")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("manager", "start only the instance management service"),
                            ("start", "start a detached ABox instance"),
                            ("status", "show instance status"), ("stop", "stop the entire instance")):
        commands.add_parser(name, help=help_text).add_argument("root")
    args = parser.parse_args(argv)
    return start.main([args.command, args.root])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
