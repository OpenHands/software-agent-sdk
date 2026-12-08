import argparse
import json
import sqlite3
from pathlib import Path

from pydantic import ValidationError

from openhands.agent_server.persistence.trajectory_archive import (
    DirectoryStore,
    ObjectRef,
    read_seal,
    read_segments,
    seal_journal,
)
from openhands.sdk.observability.trajectory_journal import Journal


def main() -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    seal = commands.add_parser("seal")
    seal.add_argument("spool", type=Path)
    seal.add_argument("conversation")
    seal.add_argument("store", type=Path)
    read = commands.add_parser("read")
    read.add_argument("store", type=Path)
    read.add_argument("seal", type=Path)
    args = parser.parse_args()
    try:
        _run(args, parser)
    except ValidationError as exc:
        parser.error(f"Invalid {exc.title} input")
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, IndexError) as exc:
        parser.error(str(exc))


def _run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    store = DirectoryStore(args.store)
    if args.command == "seal":
        if not (args.spool / f"{args.conversation}.sqlite3").is_file():
            parser.error("Expected an existing conversation spool")
        ref = seal_journal(Journal(args.spool, args.conversation), store)
        print(ref.model_dump_json())
        return

    ref = ObjectRef.model_validate_json(args.seal.read_bytes())
    snapshot = read_seal(store, ref)
    print(json.dumps({"seal": snapshot.model_dump(), "seal_ref": ref.model_dump()}))
    for item in read_segments(store, snapshot):
        print(
            json.dumps(
                {"record": item.record.model_dump(), "payloads": item.payloads},
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()
