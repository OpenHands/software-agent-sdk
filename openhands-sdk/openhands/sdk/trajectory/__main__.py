"""Export a trajectory journal as the rows it uploads (see README.md)."""

import argparse
import sqlite3
import sys
from pathlib import Path

from openhands.sdk.trajectory.journal import iter_rows


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m openhands.sdk.trajectory")
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export", help="Write a journal's rows as NDJSON.")
    export.add_argument("journal", type=Path)
    export.add_argument("-o", "--output", type=Path)
    args = parser.parse_args(argv)
    if not args.journal.is_file():
        parser.error(f"No journal at {args.journal}")
    # iter_rows opens the journal lazily, after opening the output would truncate it.
    if args.output and args.output.exists() and args.output.samefile(args.journal):
        parser.error("Journal and output must not be the same file")
    output = args.output.open("wb") if args.output else sys.stdout.buffer
    try:
        for row in iter_rows(args.journal):
            output.write(row + b"\n")
    except sqlite3.Error as error:
        parser.error(f"Cannot read {args.journal}: {error}")
    finally:
        if args.output:
            output.close()


if __name__ == "__main__":
    main()
