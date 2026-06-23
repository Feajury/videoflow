"""VideoFlow CLI - Video auto editing and publishing system."""

import argparse
import sys

from . import trimmer


def main():
    parser = argparse.ArgumentParser(
        description="VideoFlow - Video auto editing and publishing system.",
    )
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # trim subcommand
    trim_parser = subparsers.add_parser(
        "trim",
        help="Detect and remove frozen/black/white/low-motion frames, then split into segments",
    )
    trimmer._build_parser(trim_parser)

    if len(sys.argv) == 1:
        parser.print_help()
        sys.exit(1)

    args = parser.parse_args()

    if args.command == "trim":
        trimmer._execute(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
