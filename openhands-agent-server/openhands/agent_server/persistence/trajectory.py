import argparse
import json
import re
import sqlite3
from pathlib import Path
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from openhands.agent_server.persistence.trajectory_archive import (
    ArchiveGap,
    DirectoryStore,
    Hash,
    ObjectRef,
    ObjectStore,
    read_seal,
    read_segments,
    seal_journal,
)
from openhands.agent_server.persistence.trajectory_gcs import GCSStore
from openhands.agent_server.persistence.trajectory_lifecycle import LifecycleSource
from openhands.agent_server.persistence.trajectory_provider_census import (
    ProviderRequestInventory,
    read_final_hop_inventory,
    read_gateway_inventory,
    read_provider_census,
)
from openhands.agent_server.persistence.trajectory_validation import (
    INGRESS_RECEIPTS,
    Admission,
    CandidateSource,
    _identity,
    compare_verified_archive,
    read_witness,
    read_witness_records,
    select,
    verify_candidate,
)
from openhands.sdk.observability.trajectory_journal import Journal
from openhands.sdk.utils.files import atomic_write_text


def _store(location: str) -> ObjectStore:
    if not location.startswith("gs://"):
        return DirectoryStore(Path(location))

    return GCSStore(location)


_LIFECYCLE_ARCHIVE = re.compile(
    r"(?P<scope>(?:.*/)?users/[^/]+/trajectory-pilot/(?P<conversation>[^/]+))"
    r"(?:/(?P<capture>[^/]+))?/journal"
)


def _lifecycle_source(location: str) -> LifecycleSource | None:
    match = _LIFECYCLE_ARCHIVE.fullmatch(location.rstrip("/"))
    if match is None:
        return None
    if any(part in (".", "..") for part in match[0].split("/")):
        raise ArchiveGap("Invalid Cloud lifecycle archive scope")
    if capture := match["capture"]:
        UUID(capture)
    return LifecycleSource(_store(match["scope"]), str(UUID(match["conversation"])))


def _provider_inventory(args: argparse.Namespace) -> ProviderRequestInventory | None:
    if args.provider_final_hop_requests:
        return read_final_hop_inventory(args.provider_final_hop_requests)
    if args.provider_census_recording:
        return read_provider_census(args.provider_census_recording)
    if args.expected_provider_requests:
        return read_gateway_inventory(args.expected_provider_requests)
    return None


def main() -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    seal = commands.add_parser("seal")
    seal.add_argument("spool", type=Path)
    seal.add_argument("conversation")
    seal.add_argument("store")
    witness = commands.add_parser("witness")
    witness.add_argument("spool", type=Path)
    witness.add_argument("conversation")
    archived_witness = commands.add_parser("witness-archive")
    archived_witness.add_argument("store")
    archived_witness.add_argument("seal", type=Path)
    for command in (witness, archived_witness):
        command.add_argument(
            "--origin",
            choices=["interactive", "automation", "evaluation", "unknown"],
            default="unknown",
        )
        command.add_argument(
            "--admitted-runs", type=Path, required=command is archived_witness
        )
        command.add_argument("--expected-inputs", type=Path)
        provider = command.add_mutually_exclusive_group()
        provider.add_argument(
            "--expected-provider-requests",
            type=Path,
            help="Gateway ingress inventory from provider-census (boundary unverified)",
        )
        provider.add_argument(
            "--provider-census-recording",
            type=Path,
            help="Closed gateway recorder .jsonl (boundary unverified)",
        )
        provider.add_argument(
            "--provider-final-hop-requests",
            type=Path,
            help="Independent request recording at the provider-facing boundary",
        )
        command.add_argument(
            "--allow-invalid-provider-census",
            action="store_true",
            help="Keep the verified witness if the provider census is malformed",
        )
        command.add_argument("--expected-through", type=int)
    census = commands.add_parser(
        "provider-census", help="Export fingerprints from a closed external recorder"
    )
    census.add_argument("recording", type=Path)
    read = commands.add_parser("read")
    read.add_argument("store")
    read.add_argument("seal", type=Path)
    verify = commands.add_parser("compare")
    verify.add_argument("store")
    verify.add_argument("seal", type=Path)
    verify.add_argument("admission", nargs="?", type=Path)
    verify.add_argument("--ingress-receipts", type=Path)
    verify.add_argument("--lifecycle", type=Path)
    verify.add_argument("--lifecycle-out", type=Path)
    verify.add_argument(
        "--expect-deleted",
        action="store_true",
        help="Require the published marker for a known deletion",
    )
    verify.add_argument(
        "--strict", action="store_true", help="Emit legacy strict proof"
    )
    # TODO: Remove dual-write comparison after the rollback window and migration.
    # https://github.com/OpenHands/software-agent-sdk/issues/7036
    verify.add_argument("--legacy", type=Path)
    migrate = commands.add_parser("select")
    migrate.add_argument("admission", type=Path)
    migrate.add_argument("candidates", type=Path)
    migrate.add_argument("--ingress-receipts", type=Path)
    args = parser.parse_args()
    try:
        _run(args, parser)
    except ValidationError as exc:
        parser.error(f"Invalid {exc.title} input")
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, IndexError) as exc:
        parser.error(str(exc))


def _run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    if args.command == "provider-census":
        print(read_provider_census(args.recording).model_dump_json())
        return

    if args.command == "select":
        admission = Admission.model_validate_json(args.admission.read_bytes())
        sources = TypeAdapter(list[CandidateSource]).validate_json(
            args.candidates.read_bytes()
        )
        candidates = [
            verify_candidate(
                _store(source.store),
                source,
                admission.conversation_id,
                collect_provider_requests=admission.expected_provider_requests
                is not None,
                provider_fingerprint_version=admission.provider_fingerprint_version,
                witness_evidence=(
                    admission.evidence if admission.witness is not None else None
                ),
            )
            for source in sources
        ]
        ingress = (
            INGRESS_RECEIPTS.validate_json(args.ingress_receipts.read_bytes())
            if args.ingress_receipts
            else None
        )
        selected, status = select(admission, candidates, ingress_receipts=ingress)
        print(
            json.dumps(
                {
                    "conversation_id": admission.conversation_id,
                    "status": status,
                    "selected": selected.model_dump() if selected else None,
                    "candidates": [item.model_dump() for item in candidates],
                },
                sort_keys=True,
            )
        )
        return

    if args.command in ("witness", "witness-archive"):
        admitted = (
            TypeAdapter(set[str]).validate_json(args.admitted_runs.read_bytes())
            if args.admitted_runs
            else None
        )
        if args.command == "witness":
            if not (args.spool / f"{args.conversation}.sqlite3").is_file():
                parser.error("Expected an existing witness spool")
            admission = read_witness(
                Journal(args.spool, args.conversation), args.origin, admitted
            )
        else:
            store = _store(args.store)
            ref = ObjectRef.model_validate_json(args.seal.read_bytes())
            snapshot = read_seal(store, ref)
            admission = read_witness_records(
                snapshot.conversation_id,
                (item.record for item in read_segments(store, snapshot)),
                args.origin,
                admitted,
            )
        if args.expected_through is not None and args.expected_through < 0:
            parser.error("Expected a nonnegative watermark")
        inputs = (
            TypeAdapter(dict[str, Hash]).validate_json(
                args.expected_inputs.read_bytes()
            )
            if args.expected_inputs
            else {}
        )
        invalid_census = False
        try:
            inventory = _provider_inventory(args)
        except ValueError:
            if not args.allow_invalid_provider_census:
                raise
            inventory = None
            invalid_census = True
        if inventory is not None and _identity(
            inventory.observation.conversation_id
        ) != _identity(admission.conversation_id):
            raise ArchiveGap("Provider observation and witness conversation IDs differ")
        admission = admission.model_copy(
            update={
                "expected_inputs": inputs,
                "expected_provider_requests": inventory.fingerprints
                if inventory
                else None,
                "provider_request_observation": (
                    inventory.observation if inventory else None
                ),
                "provider_census_status": "invalid" if invalid_census else None,
                "expected_through": args.expected_through,
            }
        )
        print(admission.model_dump_json())
        return

    store = _store(args.store)
    if args.command == "seal":
        if not (args.spool / f"{args.conversation}.sqlite3").is_file():
            parser.error("Expected an existing conversation spool")
        ref = seal_journal(Journal(args.spool, args.conversation), store)
        print(ref.model_dump_json())
        return

    ref = ObjectRef.model_validate_json(args.seal.read_bytes())
    if args.command == "compare":
        admission_bytes = args.admission.read_bytes() if args.admission else None
        ingress_bytes = (
            args.ingress_receipts.read_bytes() if args.ingress_receipts else None
        )
        legacy = None
        if args.legacy:
            source = CandidateSource.model_validate_json(args.legacy.read_bytes())
            if source.source != "legacy":
                parser.error("Expected a legacy candidate source")
            legacy = verify_candidate(
                _store(source.store), source, read_seal(store, ref).conversation_id
            )

        def save_lifecycle(marker: bytes | None) -> None:
            atomic_write_text(args.lifecycle_out, (marker or b"").decode())

        report = compare_verified_archive(
            store,
            ref,
            admission_bytes,
            legacy,
            ingress_receipt_bytes=ingress_bytes,
            lifecycle_source=_lifecycle_source(args.store),
            lifecycle_bytes=args.lifecycle.read_bytes() if args.lifecycle else None,
            save_lifecycle=save_lifecycle if args.lifecycle_out else None,
            expect_deleted=args.expect_deleted,
            strict=args.strict,
        )
        print(json.dumps(report, sort_keys=True))
        if args.strict and report["delivery_authorization"] is None:
            raise SystemExit(1)
        return

    snapshot = read_seal(store, ref)
    records = read_segments(store, snapshot)
    if args.command == "read":
        print(json.dumps({"seal": snapshot.model_dump(), "seal_ref": ref.model_dump()}))
        for item in records:
            print(
                json.dumps(
                    {
                        "record": item.record.model_dump(),
                        "payloads": item.payloads,
                    },
                    ensure_ascii=False,
                )
            )


if __name__ == "__main__":
    main()
