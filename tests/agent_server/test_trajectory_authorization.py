import hashlib
import json
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from uuid import UUID, uuid4

import pytest
from litellm import ModelResponse
from pydantic import SecretStr

from openhands.agent_server.persistence.trajectory import main
from openhands.agent_server.persistence.trajectory_archive import (
    ArchiveGap,
    DirectoryStore,
    ProviderInterval,
    coverage,
    read_seal,
    read_segments,
    seal_journal,
)
from openhands.agent_server.persistence.trajectory_lifecycle import (
    LIFECYCLE_OBJECT,
    LifecycleSource,
)
from openhands.agent_server.persistence.trajectory_provider_census import (
    ProviderRequestObservation,
)
from openhands.agent_server.persistence.trajectory_validation import (
    INGRESS_RECEIPTS,
    Admission,
    CandidateSource,
    WitnessFacts,
    _provider_census_gap,
    compare,
    compare_verified_archive,
    read_witness,
    select,
    verify_candidate,
)
from openhands.sdk.event import ActionEvent, AgentErrorEvent, Condensation, MessageEvent
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.event.tool_outcomes import committed_tool_outcome
from openhands.sdk.event.types import SourceType
from openhands.sdk.llm import LLM, Message, MessageToolCall, TextContent
from openhands.sdk.observability.trajectory_capture import (
    ShadowCapture,
    capture_operation,
    capture_run,
    use_admission,
    use_ingress,
)
from openhands.sdk.observability.trajectory_journal import (
    Journal,
    boundary_evidence,
    digest,
    encode,
)


def _final_hop_observation(conversation_id, requests=()):
    return ProviderRequestObservation(
        conversation_id=conversation_id,
        boundary="provider_final_hop",
        source_sha256=digest(
            encode({"conversation_id": conversation_id, "requests": requests})
        ),
    )


@pytest.fixture
def enrolled_archive(tmp_path):
    conversation = uuid4()
    journal = Journal(tmp_path / "shadow", str(conversation))
    witness = Journal(tmp_path / "witness", str(conversation))
    capture = ShadowCapture(journal, witness, origin="interactive")
    receipts = []
    expected_inputs = {}
    for kind, ingress_id in (("launch", conversation), ("input", uuid4())):
        message = Message(role="user", content=[TextContent(text=kind)])
        event = MessageEvent(id=str(ingress_id), source="user", llm_message=message)
        with use_ingress(ingress_id.hex):
            capture.witness_event(event)
            capture.append_event(event)
        checksum = digest(encode(message.model_dump(include={"role", "content"})))
        expected_inputs[str(ingress_id)] = checksum
        marker = {"conversation_id": conversation.hex, "ingress_ref": str(ingress_id)}
        request = {
            **marker,
            "kind": kind,
            "channel": "web",
            "author": "unknown",
            "input_sha256": checksum,
            "run_requested": kind == "input",
        }
        if kind == "launch":
            request["launch_ref"] = ingress_id.hex
        receipts.extend(
            [
                {**request, "phase": "requested"},
                {**marker, "phase": "dispatched", "claim": uuid4().hex},
                {**marker, "phase": "ambiguous"},
                {**request, "phase": "accepted", "event_id": ingress_id.hex},
                {**marker, "phase": "completed"},
            ]
        )
    ticket = capture.admit()
    assert ticket is not None
    with (
        use_admission(ticket),
        capture_run(capture, lambda: str(ingress_id), lambda: "finished"),
    ):
        pass
    admission = read_witness(witness, "interactive", {ticket.run_id}).model_copy(
        update={
            "expected_through": 4,
            "expected_inputs": expected_inputs,
            "expected_provider_requests": [],
            "provider_request_observation": _final_hop_observation(str(conversation)),
        }
    )
    store = DirectoryStore(tmp_path / "archive")
    return store, seal_journal(journal, store), admission, receipts, capture, witness


def test_provider_inventory_finds_a_call_missing_from_both_spools(enrolled_archive):
    store, ref, admission, receipts, _, _ = enrolled_archive
    expected = digest(encode(["mock", "input", "generate a title", None]))
    seal = read_seal(store, ref)
    decoded = [{"seal": seal.model_dump(), "seal_ref": ref.model_dump()}]
    decoded.extend(
        {"record": item.record.model_dump(), "payloads": item.payloads}
        for item in read_segments(store, seal)
    )
    receipt_bytes = json.dumps(receipts).encode()
    for requests in ([], [expected]):
        manifest = admission.model_copy(update={"expected_provider_requests": requests})
        observation = manifest.provider_request_observation
        assert observation is not None
        admission_bytes = manifest.model_dump_json().encode()
        report = compare_verified_archive(
            store,
            ref,
            admission_bytes,
            ingress_receipt_bytes=receipt_bytes,
            lifecycle_source=LifecycleSource(store, manifest.conversation_id),
        )
        assert report["shadow_inspection"] == {
            "schema_version": 1,
            "conversation_id": manifest.conversation_id,
            "seal_ref": ref.model_dump(),
            "through": seal.through,
            "shadow_eligible": not requests,
            "admission_sha256": digest(admission_bytes),
            "ingress_receipts_sha256": digest(receipt_bytes),
            "decoded_sha256": digest(
                b"".join(encode(line) + b"\n" for line in decoded)
            ),
            "diagnostics_sha256": digest(encode(report["shadow_diagnostics"])),
        }
        assert report["provider_requests_verified"] is (not requests)
        delivery = report["delivery_authorization"]
        assert delivery == {
            **report["shadow_inspection"],
            "schema_version": 7,
            "verification": "limited" if requests else "verified",
            "provider_requests_verified": not requests,
            "provider_final_hop_source_sha256": (
                None if requests else observation.source_sha256
            ),
            "delivery_limitations": report["shadow_diagnostics"],
            "lifecycle_status": "absent",
            "lifecycle_sha256": None,
            "lifecycle_revision": None,
        }
        if requests:
            assert "provider_request_count:0/1" in report["shadow_gaps"]
            assert report["shadow_diagnostics"] == [
                {
                    "code": "integrity:provider_request_count",
                    "scope": "conversation",
                    "ids": {
                        "conversation_id": manifest.conversation_id,
                        "expected_positions": "1",
                    },
                    "detail": "provider_request_count:0/1",
                }
            ]
            assert report["shadow_eligible"] is False
            assert report["strict_delivery_authorization"] is None
            assert expected not in encode(delivery).decode()
        else:
            assert report["shadow_diagnostics"] == []
            assert report["shadow_eligible"] is True
            assert (
                report["strict_delivery_authorization"]["provider_requests_verified"]
                is True
            )


def test_comparison_requires_readable_segments_for_inspection(enrolled_archive):
    store, ref, admission, receipts, *_ = enrolled_archive
    seal = read_seal(store, ref)
    (store.root / seal.segments[0].object.key).unlink()

    with pytest.raises(ArchiveGap, match="Unavailable object"):
        compare_verified_archive(
            store,
            ref,
            admission.model_dump_json().encode(),
            ingress_receipt_bytes=encode(receipts),
        )


def test_provider_count_tag_locates_repeated_and_extra_requests(enrolled_archive):
    store, ref, admission, receipts, *_ = enrolled_archive
    shadow = coverage(read_segments(store, read_seal(store, ref)))
    repeated, extra, matched = "1" * 64, "2" * 64, "3" * 64
    shadow.provider_intervals = [
        ProviderInterval(extra, 51, 52),
        ProviderInterval(repeated, 2, 3),
        ProviderInterval(matched, 5, 6),
        ProviderInterval(extra, 21, 22),
    ]
    report = compare(
        admission.model_copy(
            update={"expected_provider_requests": [repeated] * 32 + [matched]}
        ),
        shadow,
        None,
        ingress_receipts=INGRESS_RECEIPTS.validate_json(encode(receipts)),
    )
    assert report["shadow_diagnostics"] == [
        {
            "code": "integrity:provider_request_count",
            "scope": "conversation",
            "ids": {
                "conversation_id": admission.conversation_id,
                "expected_positions": ",".join(str(i) for i in range(1, 17)),
                "observed_sequences": "21,51",
            },
            "detail": "provider_request_count:4/33",
        }
    ]
    assert not report["provider_requests_verified"]


@pytest.mark.parametrize("archived", [False, True], ids=["spool", "sealed"])
def test_corrupt_census_keeps_independent_witness_by_default(
    tmp_path, monkeypatch, capsys, enrolled_archive, archived
):
    store, ref, original, receipts, _, witness = enrolled_archive
    source = tmp_path / "provider.json"
    admitted = tmp_path / "admitted.json"
    inputs = tmp_path / "inputs.json"
    admitted.write_bytes(encode(sorted(original.run_ids)))
    inputs.write_bytes(encode(original.expected_inputs))
    source.write_bytes(b'{"requests": [ malformed private evidence')
    if archived:
        witness_store = DirectoryStore(tmp_path / "witness-archive")
        witness_seal = tmp_path / "witness-seal.json"
        witness_seal.write_text(seal_journal(witness, witness_store).model_dump_json())
        journal_seal = tmp_path / "journal-seal.json"
        journal_seal.write_text(ref.model_dump_json())
        witness_args = ["witness-archive", str(witness_store.root), str(witness_seal)]
        journal_args = ["witness-archive", str(store.root), str(journal_seal)]
    else:
        witness_args = ["witness", str(witness.path.parent), original.conversation_id]
        journal_args = ["witness", str(tmp_path / "shadow"), original.conversation_id]
    args = [
        "trajectory",
        *witness_args,
        "--origin",
        "interactive",
        "--admitted-runs",
        str(admitted),
        "--expected-inputs",
        str(inputs),
        "--expected-through",
        "4",
        "--provider-final-hop-requests",
        str(source),
    ]
    fallback = args
    monkeypatch.setattr(sys, "argv", fallback)
    main()
    admission_bytes = capsys.readouterr().out.encode()
    recovered = Admission.model_validate_json(admission_bytes)
    assert recovered == original.model_copy(
        update={
            "expected_provider_requests": None,
            "provider_request_observation": None,
            "provider_census_status": "invalid",
        }
    )
    report = compare_verified_archive(
        store, ref, admission_bytes, ingress_receipt_bytes=encode(receipts)
    )
    assert report["shadow_gaps"] == ["invalid_provider_census"]
    assert report["strict_delivery_authorization"] is None
    proof = report["delivery_authorization"]
    assert proof["schema_version"] == 7
    assert proof["verification"] == "limited"
    assert proof["provider_requests_verified"] is False
    assert proof["provider_final_hop_source_sha256"] is None
    assert proof["admission_sha256"] == digest(admission_bytes)
    assert {
        "code": "unverified:invalid_provider_census",
        "scope": "conversation",
        "ids": {"conversation_id": original.conversation_id},
        "detail": "invalid_provider_census",
    } in proof["delivery_limitations"]
    assert b"private evidence" not in encode(report)

    monkeypatch.setattr(sys, "argv", ["trajectory", *journal_args, *fallback[4:]])
    with pytest.raises(SystemExit) as failure:
        main()
    assert failure.value.code == 2
    assert "Unexpected witness record" in capsys.readouterr().err

    source.write_bytes(encode({"conversation_id": str(uuid4()), "requests": []}))
    monkeypatch.setattr(sys, "argv", fallback)
    with pytest.raises(SystemExit) as failure:
        main()
    assert failure.value.code == 2
    assert (
        "Provider observation and witness conversation IDs differ"
        in capsys.readouterr().err
    )

    with pytest.raises(
        ValueError, match="An invalid census cannot supply provider requests"
    ):
        compare_verified_archive(
            store,
            ref,
            original.model_copy(update={"provider_census_status": "invalid"})
            .model_dump_json()
            .encode(),
        )


def test_readable_conflicting_records_carry_an_integrity_tag(tmp_path):
    journal = Journal(tmp_path / "spool", "conversation")
    journal.append("run_start", {}, run_id="run")
    journal.append("run_end", {"status": "finished"}, run_id="run", record_id="end-1")
    journal.append("run_end", {"status": "error"}, run_id="run", record_id="end-2")
    store = DirectoryStore(tmp_path / "archive")
    report = compare_verified_archive(store, seal_journal(journal, store))
    assert report["strict_delivery_authorization"] is None
    assert {
        "code": "integrity:conflicting_evidence",
        "scope": "run",
        "ids": {"conversation_id": "conversation", "run_id": "run"},
        "detail": "conflicting_evidence:run_end:run",
    } in report["delivery_authorization"]["delivery_limitations"]


def test_repeated_diagnostics_are_bounded_per_code_and_scope(tmp_path):
    journal = Journal(tmp_path / "spool", "conversation")
    for index in range(40):
        journal.append("run_start", {}, run_id=f"run-{index:02}")
    store = DirectoryStore(tmp_path / "archive")
    report = compare_verified_archive(store, seal_journal(journal, store))
    tags = report["delivery_authorization"]["delivery_limitations"]
    unfinished = [tag for tag in tags if tag["code"] == "incomplete:unfinished_run"]
    assert len(unfinished) == 16
    assert {
        "code": "incomplete:diagnostics_truncated",
        "scope": "conversation",
        "ids": {"conversation_id": "conversation"},
        "detail": "incomplete:unfinished_run:run:24",
    } in tags
    assert report["shadow_diagnostic_counts"]["incomplete:unfinished_run"] == 40
    assert report["delivery_authorization"]["diagnostics_sha256"] == digest(
        encode(tags)
    )


def test_lifecycle_lookup_failure_refuses_comparison(enrolled_archive, monkeypatch):
    store, ref, admission, receipts, *_ = enrolled_archive

    def failed(key):
        assert key == LIFECYCLE_OBJECT
        raise OSError("Lifecycle archive unavailable")

    monkeypatch.setattr(store, "head", failed)
    with pytest.raises(OSError, match="Lifecycle archive unavailable"):
        compare_verified_archive(
            store,
            ref,
            admission.model_dump_json().encode(),
            ingress_receipt_bytes=encode(receipts),
            lifecycle_source=LifecycleSource(store, admission.conversation_id),
        )


def test_compare_cli_authorizes_bare_archive(
    tmp_path, monkeypatch, capsys, enrolled_archive
):
    store, ref, admission, *_ = enrolled_archive
    ref_file = tmp_path / "seal.json"
    ref_file.write_text(ref.model_dump_json())
    args = ["trajectory", "compare", str(store.root), str(ref_file)]
    monkeypatch.setattr(sys, "argv", args)
    main()
    report = json.loads(capsys.readouterr().out)
    authorization = report["delivery_authorization"]
    assert authorization["schema_version"] == 7
    assert authorization["conversation_id"] == admission.conversation_id
    assert authorization["verification"] == "limited"
    assert authorization["admission_sha256"] == digest(b"")
    assert authorization["ingress_receipts_sha256"] == digest(b"[]")
    assert report["strict_delivery_authorization"] is None
    assert {
        "unverified:missing_admission",
        "unverified:missing_ingress_receipts",
        "unverified:missing_capture_witness_v2",
        "unverified:missing_external_run_inventory",
        "unverified:provider_request_boundary_unverified",
        "unverified:conversation_lifecycle_unchecked",
    } <= {tag["code"] for tag in authorization["delivery_limitations"]}

    monkeypatch.setattr(sys, "argv", [*args, "--strict"])
    with pytest.raises(SystemExit) as failure:
        main()
    assert failure.value.code == 1
    assert json.loads(capsys.readouterr().out)["delivery_authorization"] is None


@pytest.mark.parametrize("capture_scope", [True, False])
def test_compare_cli_refreshes_cloud_lifecycle(
    tmp_path, monkeypatch, capsys, enrolled_archive, capture_scope
):
    store, ref, admission, receipts, *_ = enrolled_archive
    root = (
        tmp_path
        / "users"
        / "owner"
        / "trajectory-pilot"
        / UUID(admission.conversation_id).hex
    )
    archive = root / uuid4().hex / "journal" if capture_scope else root / "journal"
    shutil.copytree(store.root, archive)
    ref_file = tmp_path / "seal.json"
    admission_file = tmp_path / "admission.json"
    ingress_file = tmp_path / "ingress.json"
    lifecycle_file = tmp_path / "lifecycle.json"
    ref_file.write_text(ref.model_dump_json())
    admission_file.write_text(admission.model_dump_json())
    ingress_file.write_bytes(encode(receipts))
    args = [
        "trajectory",
        "compare",
        str(archive),
        str(ref_file),
        str(admission_file),
        "--ingress-receipts",
        str(ingress_file),
        "--lifecycle-out",
        str(lifecycle_file),
    ]
    monkeypatch.setattr(sys, "argv", args)
    main()
    before = json.loads(capsys.readouterr().out)["delivery_authorization"]
    assert before["lifecycle_status"] == "absent"
    assert before["verification"] == "verified"
    assert lifecycle_file.read_bytes() == b""

    monkeypatch.setattr(sys, "argv", [*args, "--strict"])
    main()
    assert (
        json.loads(capsys.readouterr().out)["delivery_authorization"]["schema_version"]
        == 4
    )
    monkeypatch.setattr(sys, "argv", [*args, "--expect-deleted"])
    with pytest.raises(SystemExit) as failure:
        main()
    assert failure.value.code == 2
    assert (
        "Expected a published conversation deletion marker" in capsys.readouterr().err
    )

    marker = encode(
        {
            "schema": "openhands.trajectory.lifecycle.v1",
            "conversation_id": str(UUID(admission.conversation_id)),
            "code": "lifecycle:conversation_deleted",
            "deleted_at": "2026-12-07T08:30:46.000001Z",
        }
    )
    DirectoryStore(root).put(LIFECYCLE_OBJECT, marker)
    main()
    report = json.loads(capsys.readouterr().out)
    after = report["delivery_authorization"]
    assert after["lifecycle_status"] == "present"
    assert after["verification"] == "limited"
    assert report["strict_delivery_authorization"] is None
    assert after["decoded_sha256"] == before["decoded_sha256"]
    assert after["lifecycle_sha256"] == after["lifecycle_revision"] == digest(marker)
    assert lifecycle_file.read_bytes() == marker
    assert after["delivery_limitations"] == [
        {
            "code": "lifecycle:conversation_deleted",
            "scope": "conversation",
            "ids": {"conversation_id": admission.conversation_id},
            "detail": "conversation_deleted",
        }
    ]

    monkeypatch.setattr(sys, "argv", [*args, "--strict"])
    with pytest.raises(SystemExit) as failure:
        main()
    assert failure.value.code == 1
    assert json.loads(capsys.readouterr().out)["delivery_authorization"] is None

    mismatched = tmp_path / "stale-lifecycle.json"
    mismatched.write_bytes(marker.replace(b"08:30:46", b"08:30:47"))
    monkeypatch.setattr(sys, "argv", [*args, "--lifecycle", str(mismatched)])
    with pytest.raises(SystemExit) as failure:
        main()
    assert failure.value.code == 2
    assert "differs from archive" in capsys.readouterr().err


@pytest.mark.parametrize(
    "dispatch", ["missing", "observed", "off_final_branch", "separate_run", "run_false"]
)
def test_completed_followup_requires_native_dispatch(tmp_path, dispatch):
    journal = Journal(tmp_path / "shadow", "conversation")
    witness = Journal(tmp_path / "witness", "conversation")
    capture = ShadowCapture(journal, witness, origin="interactive")
    receipts = []
    expected_inputs = {}

    def accept(user_id, run):
        message = Message(role="user", content=[TextContent(text=user_id)])
        event = MessageEvent(id=user_id, source="user", llm_message=message)
        with use_ingress(user_id):
            capture.witness_event(event)
            capture.append_event(event)
        checksum = digest(encode(message.model_dump(include={"role", "content"})))
        expected_inputs[user_id] = checksum
        receipt = {
            "conversation_id": "conversation",
            "ingress_ref": user_id,
            "kind": "input",
            "input_sha256": checksum,
            "run_requested": run,
        }
        receipts.extend(
            [
                {**receipt, "phase": "requested"},
                {**receipt, "phase": "accepted", "event_id": user_id},
            ]
        )
        if run:
            receipts.append({**receipt, "phase": "completed", "event_id": user_id})

    accept("first", True)
    ticket = capture.admit()
    assert ticket is not None
    head = "first"
    with use_admission(ticket), capture_run(capture, lambda: head, lambda: "finished"):
        accept("followup", dispatch != "run_false")
        head = "followup"
        if dispatch in {"observed", "off_final_branch"}:
            capture.append("input_dispatch", {"event_id": head})
        if dispatch == "off_final_branch":
            head = "first"
    admitted = {ticket.run_id}
    if dispatch == "separate_run":
        after = capture.admit()
        assert after is not None
        admitted.add(after.run_id)
        with (
            use_admission(after),
            capture_run(capture, lambda: head, lambda: "finished"),
        ):
            pass
    store = DirectoryStore(tmp_path / "archive")
    seal = seal_journal(journal, store)
    admission = read_witness(witness, "interactive", admitted).model_copy(
        update={
            "expected_inputs": expected_inputs,
            "expected_through": read_seal(store, seal).through,
            "expected_provider_requests": [],
            "provider_request_observation": _final_hop_observation("conversation"),
        }
    )
    receipt_bytes = encode(receipts)
    report = compare_verified_archive(
        store,
        seal,
        admission.model_dump_json().encode(),
        ingress_receipt_bytes=receipt_bytes,
    )
    assert report["provider_requests_verified"] is True
    assert report["conflicting_input_events"] == []
    unproven = dispatch in {"missing", "off_final_branch"}
    expected_gap = ["unproven_ingress_dispatch:followup"] if unproven else []
    assert report["ingress_gaps"] == expected_gap
    assert bool(report["strict_delivery_authorization"]) is (not unproven)
    candidate = verify_candidate(
        store,
        CandidateSource(source="shadow", store=str(store.root), archive=seal),
        "conversation",
        collect_provider_requests=True,
    )
    disposition = "recoverable_prefix" if unproven else "verified"
    assert select(
        admission,
        [candidate],
        ingress_receipts=INGRESS_RECEIPTS.validate_json(receipt_bytes),
    ) == (candidate, disposition)


@pytest.mark.parametrize("includes_newer_user", [False, True])
def test_archived_marker_requires_newly_selected_input(tmp_path, includes_newer_user):
    journal = Journal(tmp_path / "shadow", "conversation")
    witness = Journal(tmp_path / "witness", "conversation")
    capture = ShadowCapture(journal, witness, origin="interactive")
    ticket = capture.admit()
    assert ticket is not None
    receipts = []
    expected_inputs = {}
    events: tuple[tuple[str, SourceType, str | None], ...] = (
        ("pending", "user", None),
        ("head", "user" if includes_newer_user else "environment", "pending"),
    )
    for event_id, source, parent in events:
        message = Message(role="user", content=[TextContent(text=event_id)])
        event = MessageEvent(
            id=event_id, source=source, llm_message=message, parent_id=parent
        )
        with use_ingress(event_id):
            capture.witness_event(event)
            capture.append_event(event)
        if source == "user":
            checksum = digest(encode(message.model_dump(include={"role", "content"})))
            expected_inputs[event_id] = checksum
            receipts.extend(
                {
                    "conversation_id": "conversation",
                    "ingress_ref": event_id,
                    "event_id": event_id,
                    "kind": "input",
                    "input_sha256": checksum,
                    "run_requested": True,
                    "run_id": ticket.run_id,
                    "phase": phase,
                }
                for phase in ("requested", "accepted", "completed")
            )
    with (
        use_admission(ticket),
        capture_run(capture, lambda: "head", lambda: "finished"),
    ):
        capture.append("input_dispatch", {"event_id": "pending"})
    capture.close()
    store = DirectoryStore(tmp_path / "archive")
    ref = seal_journal(journal, store)
    admission = read_witness(witness, "interactive", {ticket.run_id}).model_copy(
        update={
            "expected_inputs": expected_inputs,
            "expected_through": read_seal(store, ref).through,
        }
    )
    receipt_bytes = encode(receipts)
    report = compare_verified_archive(
        store,
        ref,
        admission.model_dump_json().encode(),
        ingress_receipt_bytes=receipt_bytes,
    )
    expected_gaps = ["unproven_ingress_dispatch:pending"] if includes_newer_user else []
    assert report["shadow_gaps"] == []
    assert report["ingress_gaps"] == expected_gaps
    assert (report["strict_delivery_authorization"] is None) is includes_newer_user
    assert report["ingress_input_dispatches"] == {
        "head" if includes_newer_user else "pending": ticket.run_id
    }
    candidate = verify_candidate(
        store,
        CandidateSource(source="shadow", store=str(store.root), archive=ref),
        "conversation",
    )
    assert select(
        admission,
        [candidate],
        ingress_receipts=INGRESS_RECEIPTS.validate_json(receipt_bytes),
    ) == (
        candidate,
        "recoverable_prefix" if includes_newer_user else "verified_with_limitations",
    )


def test_provider_inventory_preserves_retries_inputs_and_tools(tmp_path):
    journal = Journal(tmp_path / "shadow", "conversation")
    messages = [{"role": "user", "content": "hello"}]
    tools = [{"type": "function", "function": {"name": "lookup"}}]
    for idx, available in enumerate((tools, tools, None), 1):
        journal.append(
            "attempt_start",
            {
                "request_id": "request",
                "attempt_id": str(idx),
                "attempt": idx,
                "input_key": "messages",
                "input_count": 1,
                "input_value": None,
                "parameters": {"model": "mock"},
                "adapter": "chat",
            },
            run_id="run",
            payloads=(available, *messages),
        )
    store = DirectoryStore(tmp_path / "store")
    seal = read_seal(store, seal_journal(journal, store))
    actual = coverage(read_segments(store, seal), collect_provider_requests=True)
    with_tools = digest(encode(["mock", "messages", messages, tools]))
    without_tools = digest(encode(["mock", "messages", messages, None]))
    assert actual.provider_requests == [with_tools, with_tools, without_tools]


@pytest.mark.parametrize("overlap", [False, True])
def test_provider_inventory_accepts_only_causally_possible_wire_reordering(
    tmp_path, monkeypatch, overlap
):
    journal = Journal(tmp_path / "shadow", "conversation")
    witness = Journal(tmp_path / "witness", "conversation")
    capture = ShadowCapture(journal, witness, origin="evaluation")
    ticket = capture.admit()
    assert ticket is not None
    title_started, release_title = Event(), Event()
    wire = {}

    def provider(**kwargs):
        messages = kwargs["messages"]
        name = messages[0]["content"][0]["text"]
        if name == "title" and overlap:
            title_started.set()
            assert release_title.wait(5)
        wire[name] = digest(
            encode([kwargs["model"], "messages", messages, kwargs.get("tools")])
        )
        return ModelResponse(
            id=f"provider-{name}",
            model="gpt-4o",
            choices=[{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
        )

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", provider)
    llm = LLM(model="gpt-4o", api_key=SecretStr("example"))

    def complete(name):
        llm.completion(
            messages=[Message(role="system", content=[TextContent(text=name)])]
        )

    def title():
        with capture_operation("title_generation", "Generate title", capture=capture):
            complete("title")

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(title)
        try:
            if overlap:
                assert title_started.wait(5)
            else:
                future.result(timeout=5)
            with (
                use_admission(ticket),
                capture_run(capture, lambda: None, lambda: "finished"),
            ):
                complete("turn")
        finally:
            release_title.set()
        future.result(timeout=5)

    assert list(wire) == (["turn", "title"] if overlap else ["title", "turn"])
    store = DirectoryStore(tmp_path / "archive")
    ref = seal_journal(journal, store)
    through = read_seal(store, ref).through
    census = [wire["turn"], wire["title"]]
    admission = read_witness(witness, "evaluation", {ticket.run_id}).model_copy(
        update={
            "expected_through": through,
            "expected_provider_requests": census,
            "provider_request_observation": _final_hop_observation(
                "conversation", census
            ),
        }
    )
    report = compare_verified_archive(store, ref, admission.model_dump_json().encode())
    assert report["shadow"]["provider_requests"] == [wire["title"], wire["turn"]]
    assert report["provider_requests_verified"] is overlap
    assert report["shadow_eligible"] is overlap, report
    candidate = verify_candidate(
        store,
        CandidateSource(source="shadow", store=str(store.root), archive=ref),
        "conversation",
        collect_provider_requests=True,
    )
    if overlap:
        assert select(admission, [candidate]) == (candidate, "verified")
        without_watermark = admission.model_copy(update={"expected_through": None})
        assert select(without_watermark, [candidate]) == (
            candidate,
            "recoverable_prefix",
        )
        assert not report["shadow_gaps"]
    else:
        assert select(admission, [candidate]) == (None, "missing_verified_evidence")
        assert report["shadow_gaps"] == ["provider_request_mismatch:1"]


@pytest.mark.parametrize(
    ("expected", "gap"),
    [
        (["a", "b", "a", "c"], None),
        (["b", "a", "a", "c"], "provider_request_mismatch:1"),
        (["a", "b", "c", "a"], "provider_request_mismatch:3"),
        (["a", "b", "c"], "provider_request_count:4/3"),
    ],
)
def test_provider_inventory_matches_repeated_hashes_within_causality(expected, gap):
    observed = [
        ProviderInterval("a", 1, 9),
        ProviderInterval("a", 2, 3),
        ProviderInterval("b", 4, 5),
        ProviderInterval("c", 10, 11),
    ]
    assert _provider_census_gap(expected, observed) == gap


def test_comparison_binds_accepted_ingress_and_decoded_archive(
    tmp_path, monkeypatch, capsys, enrolled_archive
):
    store, ref, admission, receipts, _, _ = enrolled_archive
    ref_file, admission_file, receipt_file = (
        tmp_path / "seal.json",
        tmp_path / "admission.json",
        tmp_path / "receipts.json",
    )
    admission_bytes = admission.model_dump_json(indent=2).encode()
    receipt_bytes = json.dumps(receipts, indent=2).encode()
    ref_file.write_text(ref.model_dump_json())
    admission_file.write_bytes(admission_bytes)
    receipt_file.write_bytes(receipt_bytes)
    archive_path = str(store.root)
    monkeypatch.setattr(
        sys, "argv", ["trajectory", "read", archive_path, str(ref_file)]
    )
    main()
    decoded = capsys.readouterr().out.splitlines()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "trajectory",
            "compare",
            archive_path,
            str(ref_file),
            str(admission_file),
            "--ingress-receipts",
            str(receipt_file),
        ],
    )
    main()
    comparison = json.loads(capsys.readouterr().out)
    assert comparison["shadow_eligible"], comparison
    observation = admission.provider_request_observation
    assert observation is not None
    assert comparison["strict_delivery_authorization"] == {
        "schema_version": 4,
        "provider_requests_verified": True,
        "provider_final_hop_source_sha256": observation.source_sha256,
        "delivery_limitations": [],
        "ingress_input_dispatches_sha256": digest(
            encode(comparison["ingress_input_dispatches"])
        ),
        "conversation_id": admission.conversation_id,
        "seal_ref": ref.model_dump(),
        "through": 4,
        "admission_sha256": digest(admission_bytes),
        "ingress_receipts_sha256": digest(receipt_bytes),
        "decoded_sha256": digest(
            b"".join(encode(json.loads(line)) + b"\n" for line in decoded)
        ),
    }


def _rewrite_archive(tmp_path, items, conversation_id):
    replacement = Journal(tmp_path / "replacement", conversation_id)
    for item in items:
        record = item.record
        data = {
            key: value for key, value in record.data.items() if key != "payload_refs"
        }
        replacement.append(
            record.kind, data, run_id=record.run_id, payloads=item.payloads
        )
    store = DirectoryStore(tmp_path / "mutated")
    return store, seal_journal(replacement, store)


def test_comparison_rejects_reordered_native_events(tmp_path, enrolled_archive):
    store, ref, admission, receipts, _, _ = enrolled_archive
    first, second, *rest = read_segments(store, read_seal(store, ref))
    store, ref = _rewrite_archive(
        tmp_path, [second, first, *rest], admission.conversation_id
    )
    report = compare_verified_archive(
        store,
        ref,
        admission.model_dump_json().encode(),
        ingress_receipt_bytes=encode(receipts),
        lifecycle_source=LifecycleSource(store, admission.conversation_id),
    )
    assert not any(report["stores"]["shadow"].values())
    assert report["shadow_gaps"] == ["native_event_inventory_mismatch"]
    assert report["shadow_diagnostics"] == [
        {
            "code": "integrity:native_event_inventory_mismatch",
            "scope": "conversation",
            "ids": {"conversation_id": admission.conversation_id},
            "detail": "native_event_inventory_mismatch",
        }
    ]
    assert report["strict_delivery_authorization"] is None


@pytest.mark.parametrize(
    ("case", "gap", "conflict"),
    [
        ("current", None, None),
        ("historical", None, None),
        ("changed_owner", "native_event_inventory_mismatch", "event:error"),
        ("changed_receipt", "native_event_inventory_mismatch", "event:error"),
        ("bare_event", "native_event_inventory_mismatch", None),
        ("absent_marker", "native_event_inventory_mismatch", None),
        ("duplicate_marker", "duplicate_evidence:capture_gap:error", None),
        ("sibling_child", "native_event_inventory_mismatch", None),
        ("wrong_run", "native_event_inventory_mismatch", None),
    ],
)
def test_comparison_verifies_legacy_tool_outcome_projection(
    tmp_path, case, gap, conflict
):
    cid = str(uuid4())
    journal = Journal(tmp_path / "shadow", cid)
    witness = Journal(tmp_path / "witness", cid)
    capture = ShadowCapture(journal, witness, origin="interactive")
    marker = {
        "gap_id": "error",
        "kind": "native_tool_outcome",
        "error_type": "LegacyEventFormat",
    }
    call = MessageToolCall(
        id="call", name="missing", arguments="{}", origin="completion"
    )
    action = ActionEvent(
        id="action",
        thought=[],
        tool_name=call.name,
        tool_call_id=call.id,
        tool_call=call,
        llm_response_id="response",
        action=None,
    )
    error = AgentErrorEvent(
        id="error",
        action_id=action.id,
        parent_id=action.id,
        tool_name=action.tool_name,
        tool_call_id=action.tool_call_id,
        error="Tool is unavailable.",
    )
    ticket = capture.admit()
    assert ticket is not None
    capture.witness_event(action)
    capture.append_event(action)
    if case == "changed_owner":
        other_action = action.model_copy(update={"id": "other-action"})
        capture.witness_event(other_action)
        capture.append_event(other_action)
    if case == "wrong_run":
        capture.append("capture_gap", marker)
    with use_admission(ticket), capture_run(capture, lambda: None, lambda: "finished"):
        typed = error._with_legacy_tool_outcome_shape()
        capture.witness_event(
            typed
            if case == "current"
            else AgentErrorEvent.model_validate(typed.model_dump())
        )
        if case not in {"current", "absent_marker", "wrong_run"}:
            capture.append("capture_gap", marker)
        capture.append_event(
            typed,
            tool_outcome=(
                None if case == "bare_event" else committed_tool_outcome(typed)
            ),
        )
    admission = read_witness(witness, "interactive", {ticket.run_id})
    store = DirectoryStore(tmp_path / "archive")
    ref = seal_journal(journal, store)
    seal = read_seal(store, ref)
    if case in {"changed_owner", "duplicate_marker", "sibling_child"}:
        items = list(read_segments(store, seal))
        if case == "changed_owner":
            event_index = next(
                index
                for index, item in enumerate(items)
                if item.record.kind == "event"
                and item.record.data["event_id"] == "error"
            )
            item = items[event_index]
            items[event_index] = replace(
                item,
                record=item.record.model_copy(
                    update={"data": {**item.record.data, "action_id": "other-action"}}
                ),
                payloads=({**item.payloads[0], "action_id": "other-action"},),
            )
        else:
            index = next(
                i for i, item in enumerate(items) if item.record.kind == "capture_gap"
            )
            if case == "duplicate_marker":
                items.insert(index, items[index])
            else:
                item = items[index]
                record = item.record
                scoped_marker = {
                    **record.data,
                    "child_operation_id": "delegation",
                    "child_conversation_id": "sibling",
                }
                items[index] = replace(
                    item, record=record.model_copy(update={"data": scoped_marker})
                )
                evidence = boundary_evidence(
                    record.kind, record.run_id, scoped_marker, ()
                )
                assert evidence is not None
                admission.evidence[evidence[0]] = evidence[1]
        store, ref = _rewrite_archive(tmp_path, items, cid)
    if case == "changed_receipt":
        admission.evidence["event:error"] = "0" * 64
    admission = admission.model_copy(
        update={"expected_through": read_seal(store, ref).through}
    )
    report = compare_verified_archive(store, ref, admission.model_dump_json().encode())
    authorization = report["strict_delivery_authorization"]
    if gap:
        assert gap in report["shadow_gaps"]
        assert authorization is None
    else:
        assert not report["shadow_gaps"]
        assert authorization["schema_version"] == (5 if case == "current" else 6)
        if case == "historical":
            assert authorization["reconciled_legacy_tool_outcomes_sha256"] == digest(
                encode(["error"])
            )
        else:
            assert "reconciled_legacy_tool_outcomes_sha256" not in authorization
    assert report["stores"]["shadow"]["conflicting"] == ([conflict] if conflict else [])


@pytest.mark.parametrize("cost_status", ["ambiguous_responses_usage", None])
def test_comparison_scopes_incomplete_format_and_attempt_usage_evidence(
    tmp_path, cost_status
):
    journal = Journal(tmp_path / "shadow", "conversation")
    journal.append("run_start", {}, run_id="run")
    journal.append(
        "capture_gap",
        {
            "gap_id": "error",
            "kind": "native_tool_outcome",
            "error_type": "LegacyEventFormat",
        },
        run_id="run",
    )
    error = AgentErrorEvent(
        id="error", tool_name="terminal", tool_call_id="tool-call", error="Tool failed"
    )
    journal.append(
        "event",
        {
            "event_id": error.id,
            "event_kind": "AgentErrorEvent",
            "parent_id": None,
            "action_id": None,
        },
        payloads=(error.model_dump(mode="json"),),
        run_id="run",
    )
    journal.append(
        "attempt_start",
        {
            "attempt_id": "attempt",
            "request_id": "request",
            "adapter": "responses",
            "parameters": {},
            "input_key": "input",
            "input_count": 0,
        },
        payloads=(None,),
        run_id="run",
    )
    journal.append(
        "attempt_usage",
        {
            "attempt_id": "attempt",
            "evidence_version": 1,
            "scope": "conversation",
            **({"cost_status": cost_status} if cost_status else {}),
            "cost_source": "provider_usage",
            "cost_usd": 1.0,
            "observed_body_cost_usd": 1.0,
            "estimated_cost_usd": 0.0001,
            "malformed_body_cost": {"type": "string", "source": "wire"},
            "usage_status": "usage_missing",
        },
        run_id="run",
    )
    store = DirectoryStore(tmp_path / "archive")
    ref = seal_journal(journal, store)
    admission = Admission(
        conversation_id="conversation",
        origin="interactive",
        run_ids={"run"},
        evidence={},
    )
    report = compare_verified_archive(store, ref, admission.model_dump_json().encode())

    assert "native_tool_outcome:LegacyEventFormat" in report["shadow_gaps"]
    assert "unfinished_run:run" in report["shadow_gaps"]
    assert not report["shadow_eligible"]
    assert report["strict_delivery_authorization"] is None
    by_code = {tag["code"]: tag for tag in report["shadow_diagnostics"]}
    assert by_code["incomplete:unfinished_run"] == {
        "code": "incomplete:unfinished_run",
        "scope": "run",
        "ids": {"conversation_id": "conversation", "run_id": "run"},
        "detail": "unfinished_run:run",
    }
    assert by_code["format:legacy_tool_outcome"] == {
        "code": "format:legacy_tool_outcome",
        "scope": "event",
        "ids": {
            "conversation_id": "conversation",
            "run_id": "run",
            "event_id": "error",
            "gap_id": "error",
        },
        "detail": "native_tool_outcome:LegacyEventFormat",
    }
    for code in ("body_observed", "estimate", "usage_missing"):
        tag = by_code[f"cost:{code}"]
        assert tag["scope"] == "attempt"
        assert tag["ids"] == {
            "conversation_id": "conversation",
            "run_id": "run",
            "attempt_id": "attempt",
        }
    assert "cost:provider_usage" not in by_code
    assert (
        by_code["cost:malformed_body_cost"]["detail"]
        == "attempt_usage:malformed_body_cost:wire:string"
    )
    assert ("cost:ambiguous_responses_usage" in by_code) is bool(cost_status)
    assert report["shadow_diagnostic_counts"]["cost:usage_missing"] == 1


def test_comparison_preserves_unrecognized_gap_and_keeps_code_bounded(enrolled_archive):
    store, ref, admission, receipts, *_ = enrolled_archive
    shadow = coverage(
        read_segments(store, read_seal(store, ref)), collect_provider_requests=True
    )
    shadow.observed_gaps.extend(["future_gap:opaque", "future_gap:opaque"])
    report = compare(
        admission,
        shadow,
        None,
        ingress_receipts=INGRESS_RECEIPTS.validate_json(encode(receipts)),
    )

    assert not report["shadow_eligible"]
    assert report["shadow_gaps"] == ["future_gap:opaque"]
    assert report["shadow_diagnostic_counts"] == {"unverified:unknown_gap": 1}
    assert report["shadow_diagnostics"][0]["detail"] == "future_gap:opaque"


@pytest.mark.parametrize(
    "case",
    [
        "stream",
        "buffered",
        "raw-string",
        "different-response",
        "wrong-wire",
        "boolean",
        "rounded-string",
        "historical",
        "missing-raw",
        "failed",
    ],
)
def test_comparison_labels_only_corroborated_raw_dollar_as_provider_usage(
    tmp_path, case
):
    journal = Journal(tmp_path / "spool", "conversation")
    attempt = {"attempt_id": "attempt"}
    journal.append("run_start", {}, run_id="run")
    journal.append(
        "attempt_start",
        {
            **attempt,
            "request_id": "request",
            "adapter": "responses",
            "parameters": {},
            "input_key": "input",
            "input_count": 0,
        },
        payloads=(None,),
        run_id="run",
    )
    buffered = case == "buffered"
    journal.append(
        "attempt_transport",
        {
            **attempt,
            "boundary": "litellm_return",
            "delivery_mode": "streaming",
            "wire_mode": "non_streaming"
            if buffered or case == "wrong-wire"
            else "streaming",
        },
        run_id="run",
    )
    journal.append(
        "stream_fragment", {**attempt, "index": 0}, payloads=({},), run_id="run"
    )
    journal.append(
        "attempt_usage",
        {
            **attempt,
            "scope": "conversation",
            "evidence_version": 1,
            "cost_usd": 1.0,
            "cost_source": "provider_usage",
            "observed_body_cost_usd": 1.0,
            "body_cost_source": "raw_responses_usage",
            "cost_origin": {
                "historical": "raw_responses_usage",
                "buffered": "raw_responses_buffered_usage",
            }.get(case, "raw_responses_stream_usage"),
        },
        run_id="run",
    )
    raw = (
        {}
        if case in ("missing-raw", "historical")
        else {
            "raw_terminal_cost": {
                "response_id": "unrelated"
                if case == "different-response"
                else "response",
                "value": {
                    "boolean": True,
                    "raw-string": "1.0",
                    "rounded-string": "1.00000000000000000001",
                }.get(case, 1.0),
            },
        }
    )
    journal.append(
        "attempt_response",
        {
            **attempt,
            **raw,
            "readable_reasoning": "unavailable",
        },
        payloads=({"id": "response"},),
        run_id="run",
    )
    journal.append(
        "attempt_end",
        {**attempt, "status": "failed" if case == "failed" else "completed"},
        run_id="run",
    )
    store = DirectoryStore(tmp_path / "archive")
    report = compare_verified_archive(store, seal_journal(journal, store))
    cost_codes = {
        tag["code"]
        for tag in report["delivery_authorization"]["delivery_limitations"]
        if tag["code"] in {"cost:provider_usage", "cost:body_observed"}
    }
    assert cost_codes == {
        "cost:provider_usage"
        if case in ("stream", "buffered", "raw-string")
        else "cost:body_observed"
    }


@pytest.fixture
def condensation_records(tmp_path):
    journal = Journal(tmp_path / "spool", "conversation")
    capture = ShadowCapture(journal)
    with capture_run(capture, lambda: None, lambda: "finished"):
        capture.append(
            "operation_start",
            {
                "operation_id": "manual",
                "operation": "manual_condensation",
                "expected_provider": False,
            },
        )
        capture.append(
            "operation_start",
            {
                "operation_id": "summary",
                "operation": "condensation_summary",
                "expected_provider": True,
                "parent_operation_id": "manual",
            },
        )
        capture.append(
            "attempt_start",
            {
                "attempt_id": "attempt",
                "request_id": "request",
                "operation_id": "summary",
                "adapter": "chat",
                "parameters": {},
                "input_key": "messages",
                "input_count": 0,
            },
            payloads=(None,),
        )
        capture.append(
            "attempt_response",
            {"attempt_id": "attempt", "readable_reasoning": "unavailable"},
            payloads=({"id": "provider"},),
        )
        capture.append("attempt_usage", {"attempt_id": "attempt", "scope": "usage"})
        capture.append("attempt_end", {"attempt_id": "attempt", "status": "completed"})
        capture.append(
            "request_end",
            {
                "request_id": "request",
                "operation_id": "summary",
                "status": "completed",
                "selected_attempt": "attempt",
            },
        )
        event = Condensation(id="result", llm_response_id="provider")
        capture.append(
            "operation_end",
            {
                "operation_id": "summary",
                "status": "completed",
                "result_event_id": event.id,
            },
        )
        capture.append_event(event)
        capture.append(
            "operation_end", {"operation_id": "manual", "status": "completed"}
        )
    store = DirectoryStore(tmp_path / "archive")
    ref = seal_journal(journal, store)
    items = list(read_segments(store, read_seal(store, ref)))
    assert not coverage(iter(items)).observed_gaps
    return items


def _update_data(item, **fields):
    record = item.record
    return replace(
        item, record=record.model_copy(update={"data": record.data | fields})
    )


@pytest.mark.parametrize("premature_end", ["summary", "manual"])
def test_coverage_rejects_premature_operation_end(
    tmp_path, condensation_records, premature_end
):
    items = condensation_records
    index = next(
        index
        for index, item in enumerate(items)
        if item.record.kind == "operation_end"
        and item.record.data["operation_id"] == premature_end
    )
    moved = items.pop(index)
    response_index = next(
        index
        for index, item in enumerate(items)
        if item.record.kind == "attempt_response"
    )
    items.insert(response_index, moved)
    store, ref = _rewrite_archive(tmp_path, items, "conversation")
    report = coverage(read_segments(store, read_seal(store, ref)))
    assert f"operation_closed_with_pending_work:{premature_end}" in report.observed_gaps
    if premature_end == "summary":
        assert "attempt_outside_operation:attempt" in report.observed_gaps
        assert "request_outside_operation:request" in report.observed_gaps
    else:
        assert "operation_outside_parent:summary" in report.observed_gaps


def test_coverage_rejects_usage_claiming_another_operation(
    tmp_path, condensation_records
):
    items = [
        _update_data(item, operation_id="manual")
        if item.record.kind == "attempt_usage"
        else item
        for item in condensation_records
    ]
    store, ref = _rewrite_archive(tmp_path, items, "conversation")
    report = coverage(read_segments(store, read_seal(store, ref)))
    assert report.observed_gaps == ["attempt_operation_owner:attempt"]


def test_coverage_rejects_nested_child_without_tool_execution(tmp_path):
    journal = Journal(tmp_path / "spool", "conversation")
    scopes = [{}, {"child_operation_id": "op-0", "child_conversation_id": "child-0"}]
    for level, scope in enumerate(scopes):
        run = f"run-{level}"
        action, execution = f"action-{level}", f"execution-{level}"
        journal.append("run_start", scope, run_id=run)
        journal.append(
            "event",
            {
                "event_id": action,
                "event_kind": "ActionEvent",
                "parent_id": None,
                "action_id": None,
                **scope,
            },
            run_id=run,
            payloads=({"id": action, "kind": "ActionEvent"},),
        )
        journal.append(
            "tool_start",
            {"action_id": action, "execution_id": execution, **scope},
            run_id=run,
        )
        journal.append(
            "child_operation",
            {
                "operation_id": f"op-{level}",
                "child_id": f"child-{level}",
                "task_id": f"task-{level}",
                "action_id": action,
                "execution_id": execution,
                **scope,
            },
            run_id=run,
        )
    nested = {"child_operation_id": "op-1", "child_conversation_id": "child-1"}
    journal.append("run_start", nested, run_id="run-2")
    for level, scope in reversed(list(enumerate([*scopes, nested]))):
        journal.append(
            "run_end", {"status": "finished", **scope}, run_id=f"run-{level}"
        )
        if scope:
            journal.append("child_operation_end", {"status": "completed", **scope})

    store = DirectoryStore(tmp_path / "archive")
    ref = seal_journal(journal, store)
    items = list(read_segments(store, read_seal(store, ref)))
    assert not coverage(iter(items)).observed_gaps
    modified = [
        _update_data(item, execution_id="missing-execution")
        if item.record.kind == "child_operation"
        and item.record.data["operation_id"] == "op-1"
        else item
        for item in items
    ]
    store, ref = _rewrite_archive(tmp_path, modified, "conversation")
    report = coverage(read_segments(store, read_seal(store, ref)))
    assert report.observed_gaps == ["invalid_child_operation:op-1"]


@pytest.mark.parametrize("mutation", ["remove_capture", "reorder_requests"])
def test_comparison_rejects_missing_or_reordered_provider_requests(
    tmp_path,
    monkeypatch,
    mutation,
):
    journal = Journal(tmp_path / "spool", "conversation")
    witness = Journal(tmp_path / "witness", "conversation")
    capture = ShadowCapture(journal, witness, origin="evaluation")
    ticket = capture.admit()
    assert ticket is not None
    census = []

    def provider(**kwargs):
        census.append(
            digest(
                encode(
                    [
                        kwargs["model"],
                        "messages",
                        kwargs["messages"],
                        kwargs.get("tools"),
                    ]
                )
            )
        )
        return ModelResponse(
            id=f"provider-{len(census)}",
            model="gpt-4o",
            choices=[{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
        )

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", provider)
    llm = LLM(model="gpt-4o", api_key=SecretStr("example"))
    with use_admission(ticket), capture_run(capture, lambda: None, lambda: "finished"):
        llm.completion(
            messages=[Message(role="system", content=[TextContent(text="first")])]
        )
        if mutation == "remove_capture":
            monkeypatch.setattr(
                "openhands.sdk.llm.llm.transport_request", lambda *_a, **_kw: None
            )
        llm.completion(
            messages=[Message(role="system", content=[TextContent(text="second")])]
        )

    assert len(census) == 2
    admission = read_witness(witness, "evaluation", {ticket.run_id})
    store = DirectoryStore(tmp_path / "archive")
    ref = seal_journal(journal, store)
    seal = read_seal(store, ref)
    inventory = (
        admission.model_copy(
            update={
                "expected_through": seal.through,
                "expected_provider_requests": census,
                "provider_request_observation": _final_hop_observation(
                    admission.conversation_id, census
                ),
            }
        )
        .model_dump_json()
        .encode()
    )
    if mutation == "reorder_requests":
        positive = compare_verified_archive(store, ref, inventory)
        assert positive["shadow_eligible"], positive
        start, *model, end = read_segments(store, seal)
        midpoint = next(
            i for i, item in enumerate(model, 1) if item.record.kind == "request_end"
        )
        store, ref = _rewrite_archive(
            tmp_path, [start, *model[midpoint:], *model[:midpoint], end], "conversation"
        )
    report = compare_verified_archive(store, ref, inventory)
    assert not any(report["stores"]["shadow"].values())
    assert report["shadow_gaps"] == [
        "provider_attempt_inventory_mismatch",
        "provider_request_count:1/2"
        if mutation == "remove_capture"
        else "provider_request_mismatch:1",
    ]
    assert report["strict_delivery_authorization"] is None


@pytest.mark.parametrize(
    "invalid",
    [
        "malformed",
        "witness",
        "omitted_census",
        "null_census",
        "untyped_census",
        "foreign_census",
        "foreign_gateway",
        "conflicting_gateway",
    ],
)
def test_compare_cli_fails_closed(
    tmp_path, monkeypatch, capsys, enrolled_archive, invalid
):
    store, ref, admission, receipts, _, _ = enrolled_archive
    ref_file, inventory_file, receipt_file = [
        tmp_path / name for name in ("seal", "admission", "ingress")
    ]
    ref_file.write_text(ref.model_dump_json())
    receipt_file.write_bytes(encode(receipts))
    inventory = admission.model_dump(mode="json")
    if invalid == "witness":
        del inventory["witness"]
    elif invalid == "omitted_census":
        del inventory["expected_provider_requests"]
    elif invalid == "null_census":
        inventory["expected_provider_requests"] = None
    elif invalid == "untyped_census":
        del inventory["provider_request_observation"]
    elif invalid in {"foreign_census", "foreign_gateway"}:
        inventory["provider_request_observation"]["conversation_id"] = "other"
    elif invalid == "conflicting_gateway":
        inventory["expected_provider_requests"] = ["0" * 64]
    if invalid in {"foreign_gateway", "conflicting_gateway"}:
        inventory["provider_request_observation"]["boundary"] = "gateway_ingress"
    inventory_file.write_bytes(
        b"not JSON" if invalid == "malformed" else encode(inventory)
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "trajectory",
            "compare",
            str(store.root),
            str(ref_file),
            str(inventory_file),
            "--ingress-receipts",
            str(receipt_file),
        ],
    )
    if invalid in {"malformed", "foreign_census", "foreign_gateway"}:
        args = sys.argv
        for flags in ([], ["--strict"]):
            monkeypatch.setattr(sys, "argv", [*args, *flags])
            with pytest.raises(SystemExit) as failure:
                main()
            output = capsys.readouterr()
            assert failure.value.code == 2
            assert (
                "Invalid Admission input"
                if invalid == "malformed"
                else "Provider observation and archive conversation IDs differ"
            ) in output.err
            assert not output.out
        return

    main()
    report = json.loads(capsys.readouterr().out)
    assert report["shadow_gaps"] == [
        {
            "witness": "missing_capture_witness_v2",
            "omitted_census": "missing_provider_request_inventory",
            "null_census": "missing_provider_request_inventory",
            "untyped_census": "missing_provider_request_observation",
            "conflicting_gateway": "provider_request_count:0/1",
        }[invalid]
    ]
    assert report["provider_requests_verified"] is (invalid == "witness")
    assert report["delivery_limitations"] == report["shadow_diagnostics"]
    assert report["shadow_eligible"] is False
    assert report["strict_delivery_authorization"] is None
    assert report["delivery_authorization"]["verification"] == "limited"


@pytest.mark.parametrize("gateway", [False, True])
def test_complete_archive_without_final_hop_is_authorized_with_limitation(
    enrolled_archive, gateway
):
    store, ref, admission, receipts, *_ = enrolled_archive
    inventory = admission.model_dump(mode="json")
    if gateway:
        inventory["provider_request_observation"]["boundary"] = "gateway_ingress"
    else:
        del inventory["expected_provider_requests"]
        del inventory["provider_request_observation"]

    def compare(inventory):
        return compare_verified_archive(
            store,
            ref,
            encode(inventory),
            ingress_receipt_bytes=encode(receipts),
            lifecycle_source=LifecycleSource(store, admission.conversation_id),
        )

    report = compare(inventory)
    assert report["shadow_eligible"]
    assert report["shadow_gaps"] == []
    assert report["delivery_limitations"] == report["shadow_diagnostics"]
    assert report["shadow_diagnostics"] == [
        {
            "code": "unverified:provider_request_boundary_unverified",
            "scope": "conversation",
            "ids": {"conversation_id": admission.conversation_id},
            "detail": "provider_request_boundary_unverified",
        }
    ]
    proof = report["strict_delivery_authorization"]
    assert proof["schema_version"] == 4
    assert proof["delivery_limitations"] == ["provider_request_boundary_unverified"]
    assert (
        proof["provider_requests_verified"]
        is report["provider_requests_verified"]
        is False
    )
    assert proof["provider_final_hop_source_sha256"] is None
    assert report["delivery_authorization"]["verification"] == "limited"

    del inventory["witness"]
    report = compare(inventory)
    assert report["shadow_gaps"] == ["missing_capture_witness_v2"]
    assert report["strict_delivery_authorization"] is None


@pytest.mark.parametrize(
    ("field", "requested", "accepted"),
    [
        ("author", "human", "system"),
        ("channel", "web", "api"),
        ("launch_ref", UUID(int=1).hex, UUID(int=2).hex),
        ("capture_id", UUID(int=3).hex, UUID(int=4).hex),
    ],
)
def test_comparison_rejects_changed_ingress_attribution(
    field, requested, accepted, enrolled_archive
):
    store, ref, admission, receipts, _, _ = enrolled_archive
    phase = {
        row["phase"]: row
        for row in receipts
        if row.get("kind") == ("input" if field == "capture_id" else "launch")
    }
    phase["requested"][field] = requested
    phase["accepted"][field] = accepted
    report = compare_verified_archive(
        store,
        ref,
        admission.model_dump_json().encode(),
        ingress_receipt_bytes=encode(receipts),
    )
    ingress_ref = UUID(phase["requested"]["ingress_ref"]).hex
    assert f"conflicting_ingress:{ingress_ref}" in report["ingress_gaps"]
    assert report["strict_delivery_authorization"] is None


@pytest.mark.parametrize("changed", [False, True])
def test_comparison_normalizes_uuid_aliases_for_duplicate_phase(
    changed, enrolled_archive
):
    store, ref, admission, receipts, _, _ = enrolled_archive
    accepted = next(
        row
        for row in receipts
        if row["phase"] == "accepted" and row.get("kind") == "launch"
    )
    alias = {
        **accepted,
        "conversation_id": str(UUID(accepted["conversation_id"])),
        "ingress_ref": UUID(accepted["ingress_ref"]).hex,
        "event_id": str(UUID(accepted["event_id"])),
        "launch_ref": str(UUID(accepted["launch_ref"])),
    }
    if changed:
        alias["author"] = "system"
    receipts.append(alias)
    receipt_bytes = encode(receipts)
    report = compare_verified_archive(
        store,
        ref,
        admission.model_dump_json().encode(),
        ingress_receipt_bytes=receipt_bytes,
    )
    authorization = report["strict_delivery_authorization"]
    if changed:
        assert f"conflicting_ingress:{alias['ingress_ref']}" in report["ingress_gaps"]
        assert authorization is None
    else:
        assert not report["ingress_gaps"]
        assert authorization["ingress_receipts_sha256"] == digest(receipt_bytes)


@pytest.mark.parametrize(
    ("failure", "field"),
    [
        ("pending", "ingress_gaps"),
        ("unconfirmed_run", "ingress_gaps"),
        ("unconfirmed_direct_run", "ingress_gaps"),
        ("unconfirmed_sparse_run", "ingress_gaps"),
        ("unconfirmed_launch", "ingress_gaps"),
        ("wrong_event", "conflicting_input_events"),
        ("unknown_watermark", "shadow_gaps"),
        ("unconfirmed_tail", "shadow_gaps"),
    ],
)
def test_comparison_withholds_authorization(failure, field, enrolled_archive):
    store, ref, admission, receipts, _, _ = enrolled_archive
    if failure == "pending":
        receipts.append(
            {
                "kind": "input",
                "phase": "requested",
                "conversation_id": admission.conversation_id,
                "ingress_ref": uuid4().hex,
                "input_sha256": "a" * 64,
                "run_requested": False,
            }
        )
    elif failure in {
        "unconfirmed_run",
        "unconfirmed_direct_run",
        "unconfirmed_sparse_run",
    }:
        input_ref = next(
            row["ingress_ref"] for row in receipts if row.get("kind") == "input"
        )
        missing = {"completed"}
        if failure == "unconfirmed_direct_run":
            missing |= {"dispatched", "ambiguous"}
        receipts = [
            row
            for row in receipts
            if row["ingress_ref"] != input_ref or row["phase"] not in missing
        ]
        if failure == "unconfirmed_sparse_run":
            next(
                row
                for row in receipts
                if row["ingress_ref"] == input_ref and row["phase"] == "accepted"
            ).pop("run_requested")
    elif failure == "unconfirmed_launch":
        launch_ref = next(
            row["ingress_ref"] for row in receipts if row.get("kind") == "launch"
        )
        receipts = [
            row
            for row in receipts
            if (row["ingress_ref"], row["phase"]) != (launch_ref, "completed")
        ]
        for row in receipts:
            if row["ingress_ref"] == launch_ref and "run_requested" in row:
                row["run_requested"] = True
    elif failure == "wrong_event":
        accepted = next(row for row in receipts if row["phase"] == "accepted")
        accepted["event_id"] = uuid4().hex
    elif failure == "unknown_watermark":
        admission = admission.model_copy(update={"expected_through": None})
    else:
        admission = admission.model_copy(update={"expected_through": 3})

    report = compare_verified_archive(
        store,
        ref,
        admission.model_dump_json().encode(),
        ingress_receipt_bytes=encode(receipts),
    )
    assert report[field]
    assert not report["shadow_eligible"]
    assert report["strict_delivery_authorization"] is None


def test_witness_only_admission_needs_independent_disposition(enrolled_archive):
    store, ref, admission, receipts, capture, witness = enrolled_archive
    ticket = capture.admit()
    assert ticket is not None
    admission = read_witness(witness, "interactive", admission.run_ids).model_copy(
        update={
            "expected_through": admission.expected_through,
            "expected_inputs": admission.expected_inputs,
            "expected_provider_requests": admission.expected_provider_requests,
            "provider_request_observation": admission.provider_request_observation,
        }
    )
    assert ticket.run_id in admission.run_ids
    assert ticket.run_id not in (admission.external_run_ids or set())
    inventory = admission.model_dump_json().encode()
    report = compare_verified_archive(
        store, ref, inventory, ingress_receipt_bytes=encode(receipts)
    )
    assert report["missing_runs"] == report["unenumerated_runs"] == [ticket.run_id]
    assert report["strict_delivery_authorization"] is None
    run = {
        "kind": "run",
        "conversation_id": admission.conversation_id,
        "ingress_ref": ticket.run_id,
        "run_id": ticket.run_id,
        "run_requested": True,
    }
    receipts.extend(
        {**run, "phase": phase} for phase in ("requested", "accepted", "cancelled")
    )
    report = compare_verified_archive(
        store, ref, inventory, ingress_receipt_bytes=encode(receipts)
    )
    assert report["cancelled_runs"] == [ticket.run_id]
    assert report["strict_delivery_authorization"] is not None


def test_migration_requires_inputs_and_final_prefix(enrolled_archive):
    store, ref, admission, receipts, _, _ = enrolled_archive
    verified = verify_candidate(
        store,
        CandidateSource(source="shadow", store=str(store.root), archive=ref),
        admission.conversation_id,
        collect_provider_requests=True,
    )
    ingress = INGRESS_RECEIPTS.validate_json(encode(receipts))
    assert select(admission, [verified], ingress_receipts=ingress) == (
        verified,
        "verified",
    )
    assert select(admission, [verified]) == (verified, "recoverable_prefix")
    missing_census = admission.model_copy(
        update={
            "expected_provider_requests": None,
            "provider_request_observation": None,
        }
    )
    assert select(missing_census, [verified], ingress_receipts=ingress) == (
        verified,
        "verified_with_limitations",
    )
    newer = verified.model_copy(update={"through": 5})
    assert select(admission, [newer], ingress_receipts=ingress) == (
        newer,
        "recoverable_prefix",
    )
    for update in ({"through": 3}, {"inputs": {}}, {"input_events": {}}):
        incomplete = verified.model_copy(update=update)
        assert select(admission, [incomplete], ingress_receipts=ingress) == (
            None,
            "missing_verified_evidence",
        )


@pytest.mark.parametrize(
    "outcomes",
    [
        "matched",
        "crossed",
        "cancelled",
        "late",
        "bound_after_run",
        "legacy_bound_error",
        "orphan_tool_error",
        "conversation_error",
    ],
)
def test_coverage_separates_worker_completion_from_native_outcome(tmp_path, outcomes):
    journal = Journal(tmp_path / "spool", "conversation")
    store = DirectoryStore(tmp_path / "archive")
    journal.append("run_start", {}, run_id="run")
    for action_id in ("left", "right"):
        journal.append(
            "event",
            {
                "event_id": action_id,
                "event_kind": "ActionEvent",
                "parent_id": None,
                "action_id": None,
            },
            run_id="run",
            payloads=(
                {
                    "id": action_id,
                    "kind": "ActionEvent",
                    "tool_name": "terminal",
                    "tool_call_id": "shared-provider",
                },
            ),
        )
        journal.append(
            "tool_start",
            {"action_id": action_id, "execution_id": action_id},
            run_id="run",
        )
    delayed = []
    for action_id, other in (("left", "right"), ("right", "left")):
        cancelled = action_id == "left" and outcomes in {"cancelled", "late"}
        legacy_error = action_id == "left" and outcomes == "legacy_bound_error"
        event_id = f"{action_id}-result"
        outcome = {
            "id": event_id,
            "kind": "AgentErrorEvent" if cancelled else "ObservationEvent",
            "action_id": action_id,
            "observation": {"is_error": False},
            "tool_name": "terminal",
            "tool_call_id": "shared-provider",
        }
        if legacy_error:
            outcome = AgentErrorEvent(
                id=event_id,
                tool_name="terminal",
                tool_call_id="shared-provider",
                error="Tool failed",
            ).model_dump(mode="json", exclude={"action_id"})
        if cancelled:
            journal.append(
                "tool_batch_interrupted",
                {"interrupt_id": "interrupt", "pending_action_ids": [action_id]},
                run_id="run",
            )
        journal.append(
            "event",
            {
                "event_id": event_id,
                "event_kind": outcome["kind"],
                "parent_id": action_id,
                "action_id": action_id,
            },
            run_id="run",
            payloads=(outcome,),
        )
        link = {
            "action_id": action_id,
            "event_id": event_id,
            "status": "cancelled"
            if cancelled
            else "error"
            if legacy_error
            else "success",
        }
        journal.append("tool_outcome", link, run_id="run")
        if not cancelled or outcomes == "late":
            if cancelled:
                event_id = f"{action_id}-late"
                link = {**link, "status": "success", "event_id": event_id}
                outcome = {**outcome, "id": event_id, "kind": "ObservationEvent"}
            result = {
                **link,
                "execution_id": other if outcomes == "crossed" else action_id,
            }
            if outcomes in {"late", "bound_after_run"} and action_id == "left":
                delayed.append((result, outcome))
            else:
                journal.append("tool_result", result, run_id="run", payloads=(outcome,))
    if outcomes in {"orphan_tool_error", "conversation_error"}:
        extra_error = (
            AgentErrorEvent(
                id="extra-error",
                tool_name="terminal",
                tool_call_id="shared-provider",
                error="Unowned tool failure",
                parent_id="right-result",
            )
            if outcomes == "orphan_tool_error"
            else ConversationErrorEvent(
                id="extra-error",
                detail="Conversation failed",
                code="RuntimeError",
                source="environment",
                parent_id="right-result",
            )
        )
        journal.append(
            "event",
            {
                "event_id": extra_error.id,
                "event_kind": extra_error.kind,
                "parent_id": extra_error.parent_id,
                "action_id": None,
            },
            run_id="run",
            payloads=(extra_error.model_dump(mode="json", exclude={"action_id"}),),
        )
    journal.append("run_end", {"status": "finished"}, run_id="run")
    for result, outcome in delayed:
        journal.append("tool_result", result, run_id="run", payloads=(outcome,))
    ref = seal_journal(journal, store)
    observed = coverage(read_segments(store, read_seal(store, ref)))
    admission = Admission(
        conversation_id="conversation",
        origin="interactive",
        run_ids={"run"},
        externally_enumerated=True,
        external_run_ids={"run"},
        expected_through=observed.through,
        expected_provider_requests=[],
        provider_request_observation=_final_hop_observation("conversation"),
        evidence=observed.evidence,
        witness=WitnessFacts(
            version=2, native_events=observed.native_events, provider_attempts={}
        ),
    )
    report = compare_verified_archive(store, ref, admission.model_dump_json().encode())
    assert report["provider_requests_verified"] is True
    eligible = outcomes in {
        "matched",
        "bound_after_run",
        "legacy_bound_error",
        "conversation_error",
    }
    assert report["shadow_eligible"] is eligible
    assert (report["strict_delivery_authorization"] is not None) is eligible
    if eligible:
        assert report["strict_delivery_authorization"]["schema_version"] == 4
    assert ("unbound_agent_error:extra-error" in report["shadow_gaps"]) is (
        outcomes == "orphan_tool_error"
    )
    if outcomes == "orphan_tool_error":
        assert report["shadow_gaps"] == ["unbound_agent_error:extra-error"]
        assert not any(report["stores"]["shadow"].values())
        candidate = verify_candidate(
            store,
            CandidateSource(source="shadow", store=str(store.root), archive=ref),
            "conversation",
        )
        old_admission = admission.model_copy(
            update={
                "witness": None,
                "expected_provider_requests": None,
                "provider_request_observation": None,
            }
        )
        assert select(old_admission, [candidate]) == (candidate, "recoverable_prefix")
    assert ("unbound_worker_outcome:left-late" in report["shadow_gaps"]) is (
        outcomes == "late"
    )
    assert ("execution_owner:left" in report["shadow_gaps"]) is (outcomes == "crossed")
    assert observed.executions["left"] == {
        "crossed": "unfinished",
        "cancelled": "unfinished",
        "legacy_bound_error": "error",
    }.get(outcomes, "success")
    assert observed.actions["left"] == {
        "cancelled": ["cancelled"],
        "late": ["cancelled"],
        "legacy_bound_error": ["error"],
    }.get(outcomes, ["success"])


def test_archived_witness_preserves_independent_inventory(
    tmp_path, monkeypatch, capsys, enrolled_archive
):
    _, _, expected, _, _, witness = enrolled_archive
    store = DirectoryStore(tmp_path / "archived-witness")
    ref = seal_journal(witness, store)
    seal_file = tmp_path / "witness-seal.json"
    runs_file = tmp_path / "external-runs.json"
    inputs_file = tmp_path / "expected-inputs.json"
    requests_file = tmp_path / "final-hop-requests.json"
    seal_file.write_text(ref.model_dump_json())
    runs_file.write_text(json.dumps(sorted(expected.external_run_ids or ())))
    inputs_file.write_text(json.dumps(expected.expected_inputs))
    requests_file.write_text(
        json.dumps({"conversation_id": expected.conversation_id, "requests": []})
    )
    expected = expected.model_copy(
        update={
            "provider_request_observation": ProviderRequestObservation(
                conversation_id=expected.conversation_id,
                boundary="provider_final_hop",
                source_sha256=digest(requests_file.read_bytes()),
                fingerprint_version=2,
            ),
        }
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "trajectory",
            "witness-archive",
            str(store.root),
            str(seal_file),
            "--origin",
            expected.origin,
            "--admitted-runs",
            str(runs_file),
            "--expected-inputs",
            str(inputs_file),
            "--provider-final-hop-requests",
            str(requests_file),
            "--expected-through",
            str(expected.expected_through),
        ],
    )
    main()
    assert Admission.model_validate_json(capsys.readouterr().out) == expected


@pytest.mark.parametrize(
    ("case", "gap"),
    [
        ("bound", None),
        ("extended_content", None),
        ("policy_error", None),
        ("cancelled", None),
        ("crossed", "committed_execution_owner:result"),
        ("crossed_worker_action", "execution_owner:execution"),
        ("crossed_worker_run", "execution_owner:execution"),
        ("missing_worker", "committed_worker_result:result"),
        ("null_execution_with_worker", "committed_worker_result:result"),
        ("changed_worker_tool", "committed_worker_payload:result"),
        ("changed_worker_parent", "committed_worker_payload:result"),
        ("changed_observation", "committed_worker_payload:result"),
        ("replaced_extended_content", "committed_worker_payload:result"),
        ("policy_error_changed_event", "committed_worker_payload:result"),
        ("false_worker_success", "worker_outcome:result"),
        ("contradictory_status", "invalid_committed_outcome:result"),
        ("invalid_native_cancellation", "invalid_native_cancellation:result"),
        ("wrong_envelope_parent", "invalid_committed_outcome:result"),
        ("duplicate_link", "canonical_outcome:result"),
        ("interrupted_worker", "interrupted_outcome:result"),
        ("late_worker", "late_worker_outcome:result"),
        ("stripped", None),
    ],
)
@pytest.mark.parametrize("worker_timing", ("before_native", "before_end", "after_end"))
def test_committed_event_authorization(tmp_path, case, gap, worker_timing):
    journal = Journal(tmp_path / "spool", "conversation")
    store = DirectoryStore(tmp_path / "archive")
    cancelled = case in {
        "cancelled",
        "contradictory_status",
        "invalid_native_cancellation",
    }
    kind = "AgentErrorEvent" if cancelled else "ObservationEvent"
    rewritten = case in {"policy_error", "policy_error_changed_event"}
    status = "cancelled" if cancelled else "error" if rewritten else "success"
    execution_id = None if cancelled else "execution"
    event: dict[str, object] = {
        "id": "result",
        "kind": kind,
        "action_id": "action",
        "parent_id": "action",
        "tool_name": "fixture",
    }
    if cancelled:
        event["cancelled"] = 1 if case == "invalid_native_cancellation" else True
    else:
        event["observation"] = {"is_error": rewritten, "content": ["committed"]}
        event["extended_content"] = [{"type": "text", "text": "initial"}]
    if case == "extended_content":
        event["extended_content"] = [
            {"type": "text", "text": "initial"},
            {"type": "text", "text": "added after the worker"},
        ]
    fields: dict[str, object] = {
        "event_id": "result",
        "event_kind": kind,
        "parent_id": None if case == "wrong_envelope_parent" else "action",
        "action_id": "action",
    }
    outcome = {
        "status": "error"
        if case in {"contradictory_status", "invalid_native_cancellation"}
        else status,
        "execution_id": {
            "crossed": "other_execution",
            "null_execution_with_worker": None,
        }.get(case, execution_id),
    }
    witnessed = boundary_evidence(
        "event", "run", {**fields, "tool_outcome": outcome}, (event,)
    )
    assert witnessed is not None
    journal.append("run_start", {}, run_id="run")
    action_ids = (
        ("action", "other-action") if case == "crossed_worker_action" else ("action",)
    )
    for action_id in action_ids:
        journal.append(
            "event",
            {
                "event_id": action_id,
                "event_kind": "ActionEvent",
                "parent_id": None,
                "action_id": None,
            },
            run_id="run",
            payloads=(
                {"id": action_id, "kind": "ActionEvent", "tool_name": "fixture"},
            ),
        )
    if execution_id is not None:
        journal.append(
            "tool_start",
            {"action_id": "action", "execution_id": execution_id},
            run_id="run",
        )
    if case == "interrupted_worker":
        journal.append(
            "tool_batch_interrupted",
            {"interrupt_id": "interrupt", "pending_action_ids": ["action"]},
            run_id="run",
        )

    def append_worker():
        if execution_id is None or case == "missing_worker":
            return
        worker_action = "other-action" if case == "crossed_worker_action" else "action"
        worker_run = "other-run" if case == "crossed_worker_run" else "run"
        worker_event = {
            **event,
            "action_id": worker_action,
            "parent_id": "other-action" if case == "changed_worker_parent" else None,
            "observation": {
                "is_error": case == "false_worker_success",
                "content": ["worker"]
                if rewritten or case == "changed_observation"
                else ["committed"],
            },
            "extended_content": [
                {
                    "type": "text",
                    "text": "replaced"
                    if case == "replaced_extended_content"
                    else "initial",
                }
            ],
        }
        if case in {"changed_worker_tool", "policy_error_changed_event"}:
            worker_event["tool_name"] = "other-tool"
        journal.append(
            "tool_late_result" if case == "late_worker" else "tool_result",
            {
                "action_id": worker_action,
                "event_id": "result",
                "status": "success",
                "execution_id": execution_id,
            },
            run_id=worker_run,
            payloads=(worker_event,),
        )

    if worker_timing == "before_native":
        append_worker()
    if case != "stripped":
        fields["tool_outcome"] = outcome
    journal.append("event", fields, run_id="run", payloads=(event,))
    if case == "duplicate_link":
        journal.append(
            "tool_outcome",
            {"action_id": "action", "event_id": "result", "status": status},
            run_id="run",
        )
    if worker_timing == "before_end":
        append_worker()
    journal.append("run_end", {"status": "finished"}, run_id="run")
    if worker_timing == "after_end":
        append_worker()
    ref = seal_journal(journal, store)
    observed = coverage(read_segments(store, read_seal(store, ref)))
    admission = Admission(
        conversation_id="conversation",
        origin="interactive",
        run_ids={"run"},
        externally_enumerated=True,
        external_run_ids={"run"},
        expected_through=observed.through,
        expected_provider_requests=[],
        provider_request_observation=_final_hop_observation("conversation"),
        evidence={**observed.evidence, witnessed[0]: witnessed[1]},
        witness=WitnessFacts(
            version=2, native_events=observed.native_events, provider_attempts={}
        ),
    )
    report = compare_verified_archive(store, ref, admission.model_dump_json().encode())
    if gap is not None:
        assert gap in report["shadow_gaps"]
    if case == "stripped":
        assert report["stores"]["shadow"]["conflicting"] == ["event:result"]
    if gap is not None or case == "stripped":
        assert report["strict_delivery_authorization"] is None
    else:
        assert report["shadow_eligible"], report["shadow_gaps"]
        assert report["strict_delivery_authorization"]["schema_version"] == 5
        assert observed.actions["action"] == [status]


@pytest.mark.parametrize(
    ("case", "gap"),
    [
        ("complete", None),
        ("raced_interrupt", None),
        ("worker_error", None),
        ("missing", "interrupted_tool_execution:action"),
        ("missing_cancel", "late_worker_outcome:late"),
        ("unmarked_cancel", "late_worker_outcome:late"),
        ("missing_execution", "late_worker_outcome:late"),
        ("unknown_execution", "execution:unseen"),
        ("wrong_run", "execution_owner:execution"),
        ("wrong_action", "worker_outcome:late"),
        ("wrong_child_scope", "late_worker_outcome:late"),
        ("wrong_tool", "late_worker_outcome:late"),
        ("wrong_call_id", "late_worker_outcome:late"),
        ("reused_event_id", "late_worker_outcome:cancelled"),
        ("start_after_interrupt", "late_worker_outcome:late"),
        ("duplicate_result", "duplicate_execution_result:execution"),
        ("unlisted_result", "late_worker_outcome:late"),
        ("uncertain_sibling", "interrupted_tool_execution:sibling"),
        ("mislabelled_normal", "duplicate_worker_outcome:late"),
        ("finished_run", "late_worker_outcome:late"),
        ("changed_late_bytes", None),
        ("unwitnessed", None),
    ],
)
def test_authorizes_only_complete_witnessed_interrupted_workers(tmp_path, case, gap):
    journal = Journal(tmp_path / "spool", "conversation")
    store = DirectoryStore(tmp_path / "archive")
    action_id, execution_id, run_id = "action", "execution", "run"
    tool = {"tool_name": "fixture", "tool_call_id": "provider-id"}
    identity = {"action_id": action_id, **tool}
    cancelled = AgentErrorEvent(
        id="cancelled",
        parent_id=action_id,
        error="Interrupted tool call",
        cancelled=case != "unmarked_cancel",
        action_id=action_id,
        tool_name=tool["tool_name"],
        tool_call_id=tool["tool_call_id"],
    )
    cancelled_body = cancelled.model_dump(mode="json")
    late_status = "error" if case == "worker_error" else "success"
    late_id = cancelled.id if case == "reused_event_id" else "late"
    late_body: dict[str, object] = {
        "id": late_id,
        "kind": "ObservationEvent",
        **identity,
        "observation": {"is_error": late_status == "error", "content": ["returned"]},
    }
    late_data: dict[str, str | None] = {
        "action_id": action_id,
        "execution_id": execution_id,
        "event_id": late_id,
        "status": late_status,
    }
    late_kind = "tool_result" if case == "mislabelled_normal" else "tool_late_result"
    late_run = "other" if case == "wrong_run" else run_id
    expected_late_evidence = boundary_evidence(
        late_kind, late_run, late_data, (late_body,)
    )
    assert expected_late_evidence is not None
    if case == "missing_execution":
        late_data["execution_id"] = None
    if case == "unknown_execution":
        late_data["execution_id"] = "unseen"
    if case == "wrong_action":
        late_body["action_id"] = "sibling"
    if case == "wrong_child_scope":
        late_data["child_operation_id"] = "other-operation"
        late_data["child_conversation_id"] = "other-conversation"
    if case == "wrong_tool":
        late_body["tool_name"] = "other-tool"
    if case == "wrong_call_id":
        late_body["tool_call_id"] = "other-call"
    if case == "changed_late_bytes":
        late_body["observation"] = {"is_error": False, "content": ["changed"]}

    def append_late():
        journal.append(late_kind, late_data, run_id=late_run, payloads=(late_body,))

    journal.append("run_start", {}, run_id=run_id)
    journal.append(
        "event",
        {
            "event_id": action_id,
            "event_kind": "ActionEvent",
            "parent_id": None,
            "action_id": None,
        },
        run_id=run_id,
        payloads=({"id": action_id, "kind": "ActionEvent", **tool},),
    )
    start_data = {"action_id": action_id, "execution_id": execution_id}
    if case != "start_after_interrupt":
        journal.append("tool_start", start_data, run_id=run_id)
    if case == "raced_interrupt":
        append_late()
    pending = [action_id, "sibling"] if case == "uncertain_sibling" else [action_id]
    journal.append(
        "tool_batch_interrupted",
        {
            "interrupt_id": "interrupt",
            "pending_action_ids": pending,
            "uncertain_action_ids": [] if case == "unlisted_result" else pending,
        },
        run_id=run_id,
    )
    if case == "start_after_interrupt":
        journal.append("tool_start", start_data, run_id=run_id)
    if case != "missing_cancel":
        disposition = {
            "action_id": action_id,
            "event_id": cancelled.id,
            "status": "cancelled",
        }
        journal.append(
            "tool_result",
            {**disposition, "execution_id": None},
            run_id=run_id,
            payloads=({**cancelled_body, "parent_id": None},),
        )
        event_data: dict[str, object] = {
            "event_id": cancelled.id,
            "event_kind": cancelled.kind,
            "parent_id": action_id,
            "action_id": action_id,
        }
        if case != "unmarked_cancel":
            event_data["tool_outcome"] = {"status": "cancelled", "execution_id": None}
        journal.append("event", event_data, run_id=run_id, payloads=(cancelled_body,))
        if case == "unmarked_cancel":
            journal.append("tool_outcome", disposition, run_id=run_id)
    run_status = "finished" if case == "finished_run" else "paused"
    journal.append("run_end", {"status": run_status}, run_id=run_id)
    if case not in {"missing", "raced_interrupt"}:
        append_late()
    if case == "duplicate_result":
        duplicate = {**late_body, "id": "duplicate"}
        journal.append(
            late_kind,
            {**late_data, "event_id": "duplicate"},
            run_id=late_run,
            payloads=(duplicate,),
        )

    ref = seal_journal(journal, store)
    observed = coverage(read_segments(store, read_seal(store, ref)))
    evidence = observed.evidence.copy()
    if case == "changed_late_bytes":
        evidence[expected_late_evidence[0]] = expected_late_evidence[1]
    if case == "unwitnessed":
        evidence.pop(expected_late_evidence[0])
    admission = Admission(
        conversation_id="conversation",
        origin="interactive",
        run_ids={run_id},
        externally_enumerated=True,
        external_run_ids={run_id},
        expected_through=observed.through,
        expected_provider_requests=[],
        provider_request_observation=_final_hop_observation("conversation"),
        evidence=evidence,
        witness=WitnessFacts(
            version=2, native_events=observed.native_events, provider_attempts={}
        ),
    )
    report = compare_verified_archive(store, ref, admission.model_dump_json().encode())
    if gap is not None:
        assert gap in report["shadow_gaps"]
    if case == "changed_late_bytes":
        assert report["stores"]["shadow"]["conflicting"] == ["tool_late_result:late"]
    if case == "unwitnessed":
        assert report["stores"]["shadow"]["unwitnessed"] == ["tool_late_result:late"]
    if gap is not None or case in {"changed_late_bytes", "unwitnessed"}:
        assert report["strict_delivery_authorization"] is None
    else:
        assert report["shadow_eligible"], report["shadow_gaps"]
        assert report["strict_delivery_authorization"]["schema_version"] == 5
        assert observed.actions == {action_id: ["cancelled"]}
        assert observed.executions == {execution_id: late_status}


def test_comparison_tags_unavailable_cost_and_malformed_header(tmp_path):
    journal = Journal(tmp_path / "shadow", "conversation")
    journal.append("run_start", {}, run_id="run")
    for attempt_id, usage in (
        ("unpriced", {"cost_usd": None, "cost_source": None}),
        ("bad-header", {"cost_usd": None, "malformed_header_cost": True}),
        ("free", {"cost_usd": 0.0, "cost_source": "provider_header"}),
    ):
        journal.append(
            "attempt_start",
            {
                "attempt_id": attempt_id,
                "request_id": "request",
                "adapter": "completion",
                "parameters": {},
                "input_key": "messages",
                "input_count": 0,
            },
            payloads=(None,),
            run_id="run",
        )
        journal.append(
            "attempt_usage",
            {
                "attempt_id": attempt_id,
                "evidence_version": 1,
                "scope": "conversation",
                "tokens": {"prompt_tokens": 1, "completion_tokens": 1},
                **usage,
            },
            run_id="run",
        )
    store = DirectoryStore(tmp_path / "archive")
    ref = seal_journal(journal, store)
    admission = Admission(
        conversation_id="conversation",
        origin="interactive",
        run_ids={"run"},
        evidence={},
    )
    report = compare_verified_archive(store, ref, admission.model_dump_json().encode())

    tagged = {
        (tag["code"], tag["ids"].get("attempt_id"))
        for tag in report["shadow_diagnostics"]
    }
    assert ("cost:unavailable", "unpriced") in tagged
    assert ("cost:unavailable", "bad-header") in tagged
    assert ("cost:malformed_header", "bad-header") in tagged
    assert ("cost:unavailable", "free") not in tagged
    assert ("cost:provider_header", "free") in tagged


@pytest.mark.parametrize(
    ("stored_in", "forged_digest", "flagged"),
    [
        ("stream_fragment:0", False, False),
        ("stream_fragment:9", False, True),
        ("stream_fragment:0", True, True),
    ],
)
def test_comparison_checks_omitted_echo_references(
    tmp_path, stored_in, forged_digest, flagged
):
    instructions = "Follow the repository rules."
    digest = hashlib.sha256(encode(instructions)).hexdigest()
    journal = Journal(tmp_path / "shadow", "conversation")
    journal.append("run_start", {}, run_id="run")
    journal.append(
        "attempt_start",
        {
            "attempt_id": "attempt",
            "request_id": "request",
            "adapter": "responses",
            "parameters": {},
            "input_key": "input",
            "input_count": 0,
        },
        payloads=(None,),
        run_id="run",
    )
    response = {"id": "resp", "object": "response", "status": "in_progress"}
    journal.append(
        "stream_fragment",
        {"attempt_id": "attempt", "index": 0},
        payloads=(
            {
                "type": "response.created",
                "response": {**response, "instructions": instructions},
            },
        ),
        run_id="run",
    )
    journal.append(
        "stream_fragment",
        {
            "attempt_id": "attempt",
            "index": 1,
            "echo_omitted": {
                "instructions": {
                    "sha256": "0" * 64 if forged_digest else digest,
                    "stored_in": stored_in,
                }
            },
        },
        payloads=({"type": "response.in_progress", "response": response},),
        run_id="run",
    )
    store = DirectoryStore(tmp_path / "archive")
    ref = seal_journal(journal, store)
    admission = Admission(
        conversation_id="conversation",
        origin="interactive",
        run_ids={"run"},
        evidence={},
    )
    report = compare_verified_archive(store, ref, admission.model_dump_json().encode())

    assert ("echo_reference:attempt" in report["shadow_gaps"]) is flagged
    codes = {tag["code"] for tag in report["shadow_diagnostics"]}
    assert ("integrity:echo_reference" in codes) is flagged
