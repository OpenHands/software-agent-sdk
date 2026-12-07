# Trajectory capture pilot

Agent Server and local SDK conversations support opt-in shadow capture for the
standard LiteLLM Chat Completions and Responses adapters. The journal records
requests at the LiteLLM boundary, before LiteLLM's provider-specific
transformation. It keeps ordered model inputs and tool definitions, including
duplicate entries. Transport credentials and headers are excluded. Model and
tool content can contain private data. Keep the spool, witness, archive, and
decoded journal private.

Set `OPENHANDS_TRAJECTORY_SHADOW_IDS` to the comma-separated UUIDs of enrolled
conversations. UUIDs may use either case and omit hyphens. Surrounding whitespace
and invalid entries are ignored. Set `OPENHANDS_TRAJECTORY_SHADOW_SPOOL` and
`OPENHANDS_TRAJECTORY_WITNESS_SPOOL` to separately retained directories. Agent
Server records an admitted run in the witness before scheduling it. The SDK
adds boundary checksums to the witness before writing the shadow records. Set
`OPENHANDS_TRAJECTORY_SHADOW_ORIGIN` to `interactive`, `automation`, or
`evaluation` when the enrolled cohort shares a known origin. Otherwise the
journal records `unknown`.

The capture writer reuses SQLite connections and commits journal and witness
batches with `synchronous=FULL`. It groups up to 32 records per transaction and
starts a partial batch after 50 ms. The queue applies backpressure at 128 records
or 16 MiB and can accept one oversized record at a time. Admission, run
boundaries, standalone operation boundaries, and tool results flush the pending
prefix. Waits end after two seconds without progress. Queue capacity has a
five-second ceiling, and ordinary flush allows up to 34 seconds with progress.
Conversation teardown shares one ten-second deadline across trajectory waits,
including run cancellation and the final close. This leaves 20 seconds of the
default runtime grace period for other cleanup. SQLite lock contention gets up
to 1.5 seconds per busy wait. A SQLite write error disables its store and lets
the other store continue. A writer timeout disables both stores and drops
queued records. The writer attempts to record a capture gap after its in-flight
batch finishes. Replay reads committed records. A hard process kill can lose
pending records and the gap, leaving the last run or standalone operation
unfinished.

Use local POSIX storage that survives sandbox loss. The platform owns the
spool and its SQLite WAL files through teardown. Protect both volumes from
tool processes. Keep each database and its WAL together and use a platform
worker with access on the same host while capture is active. Drain it as part
of teardown or recover it after hard termination. Cloud Storage FUSE and
network filesystems lack the required SQLite WAL guarantees. A sandbox whose
only disk is deleted at teardown needs a platform handoff before enrollment.

## Seal and compare

Run the worker with platform credentials. Configure the bucket for private access,
version retention, and an IAM identity that can create and read objects. The
sandbox session key is independent of these credentials. A seal pins each
immutable compressed segment by generation and checksum. The worker reads
back every segment before publishing the seal. The archive head advances
only when its expected generation still matches and the spool reproduces
the entire acknowledged prefix. Concurrent workers can retry against the
new head. Seal references and journal
data stay in the `shadow/v1` namespace.

```bash
export OPENHANDS_SUPPRESS_BANNER=1
python -m openhands.agent_server.persistence.trajectory seal "$SPOOL" "$CONVERSATION" "$STORE" > seal.json
python -m openhands.agent_server.persistence.trajectory witness "$WITNESS" "$CONVERSATION" \
  --origin interactive --admitted-runs admitted-run-ids.json \
  --expected-inputs expected-inputs.json --expected-through "$FINAL_WATERMARK" \
  --provider-final-hop-requests final-hop-requests.json > admission.json
python -m openhands.agent_server.persistence.trajectory compare "$STORE" seal.json admission.json \
  --ingress-receipts ingress-receipts.json --lifecycle-out lifecycle.json > comparison.json
```

`STORE` is a local directory or a `gs://` prefix. The platform worker uses
its existing `gcloud storage` installation and credentials for GCS. The
witness command can derive admitted runs
from Agent Server when there is no external run list. The pilot also needs a Cloud
enrollment inventory to detect conversations missing from both stores and
the witness. Supply independently enumerated run IDs, the final acknowledged
watermark, and a mapping from accepted input references to checksums. For Cloud
conversations, supply the full verified ingress inventory, including requested,
dispatched, ambiguous, accepted, completed, and cancelled records. Run-requested
input and launch receipts with accepted native messages require a completed
dispatch disposition and a root run bound to the exact accepted event.
An exact run-start branch head supplies that binding. An input dispatch marker
must be in the run and point to either the latest user message on the starting
branch or an input appended during the run. It qualifies when the run finishes,
gets stuck, or waits for confirmation and its terminal branch contains the input.
A historical input can
appear in a later prompt's context and have a marker even when the run selected
a different input. An unproven completion carries an ingress limitation. Inputs explicitly
submitted without a run need only their accepted event binding. The comparison
authorizes the checked dispatch map through its digest. Recompare older source
archives using their original receipts. For conversations with no Cloud inputs,
use an empty expected-input map and supply an empty ingress array when the
absence was observed independently. Omit an unavailable inventory.
Unresolved admissions and requests remain coverage limitations.
The SDK records provider options it cannot safely
capture as coverage gaps. Legacy coverage comes from generation-pinned
native event bytes. Model attempts and run IDs the legacy source cannot
prove stay missing. A comparison records gaps,
orphaned links, unfinished work, and shadow-only or legacy-only evidence.

For an independently routed capture, see the
[provider observation setup](trajectory_provider_census.md).

Use `read STORE seal.json` to read verified JSONL for the dataset exporter.
The first line contains the seal and its reference. A consumer must require
the full sequence through that watermark and a successful process exit. The
trusted comparison report provides a version 7 `delivery_authorization` for
a readable sealed recording. Its checksums bind the seal, the exact supplied
admission and ingress bytes, the canonical decoded preamble and records, and
the scoped `delivery_limitations`. Omitted admission uses the digest of empty
bytes. Omitted ingress uses the digest of `[]`. Each omission has an explicit
unverified tag. The exporter verifies these bindings against the same inputs.

`verification` describes the coverage proof independently of delivery.
It is `verified` when the strict coverage checks succeed, the provider final
hop is independently verified, ingress evidence was supplied, and an independent
lifecycle check found no deletion marker. Otherwise it is `limited`. Consumers can filter
by the exact scope of a limitation. The comparison and its authorization are
private inputs to the exporter. Exporters redact raw details and identifiers
before publishing an artifact.

If the witness is unavailable, compare the pinned journal without an admission
file or supply any independently retained admission evidence. For an otherwise
valid witness with a malformed provider census, run `witness` with
`--allow-invalid-provider-census`. The resulting admission keeps the witness
and records `unverified:invalid_provider_census` at comparison. This receipt
permits ordinary delivery with limited verification. The default witness
command still rejects a malformed census, and a census that names another
conversation is rejected in either mode.

For protected Cloud journal stores under
`users/<owner>/trajectory-pilot/<conversation>/<capture>/journal`, comparison
checks the conversation-root `lifecycle/conversation_deleted.json` marker.
It also recognizes the older conversation-root `journal` location. Only a
definitively missing marker establishes `lifecycle_status` of `absent`. This
describes the published marker at comparison time. The live conversation can
already be deleted while marker publication is pending. When the platform
reports a committed deletion, run comparison with `--expect-deleted` and retry
after the marker is published. A read error or a disagreement with a supplied
snapshot stops comparison.
The authorization records the observed generation and digest when present and
adds `lifecycle:conversation_deleted` without exposing the deletion timestamp.
An offline copy can pass the retained marker with `--lifecycle`. A source with
no available lifecycle check carries an explicit unverified tag. The optional
`--lifecycle-out` writes the exact observed marker bytes, or an empty file when
no marker was observed. Rerun comparison against the protected Cloud root when
preparing a new delivery. Earlier comparisons describe their own observation
and do not certify the current lifecycle state.
After losing a pinned generation, recover from the retained spool
or another copy with matching bytes. A replacement object generation gets
a new seal reference. Seals also record a checksum of the uncompressed
records so compression changes can be verified independently of object bytes.
If the archive head disappears after publication, the uploader stops. Use the
platform's retained acknowledgment to restore the latest verified head before
resuming uploads.

The private report has `shadow_diagnostics` for scoped findings. Each entry
contains a stable `code`, a `scope`, scoped `ids`, and the original `detail`.
`shadow_diagnostic_counts` groups them by code within that comparison. For a
cohort count, select one comparison per seal and evidence basis before summing.
The report can be produced after the original conversation span has ended.

After reading the verified seal and records, `compare` also emits a private
`shadow_inspection` descriptor. It binds the pinned seal, watermark, eligibility
result, input bytes, decoded records, and scoped diagnostics for internal review.
Legacy callers can use `compare --strict` to retain the version 4–6
authorization and coverage-gated status. The ordinary report carries the same
legacy proof under `strict_delivery_authorization` when available. A known
deletion requires the version 7 path to carry its lifecycle tag.

Archive each comparison with the admission inventory. Measure the admitted
run denominator, explained and unexplained gaps by boundary, sequence
coverage, readable reasoning, bytes, object writes, append latency and
time to seal. Exercise sandbox termination, retries, interrupts, rejected
and parallel tools, resumes, deployment, and storage failures before
changing the delivery reader. The proposed observation and rollback gates
are in [SDK #7036](https://github.com/OpenHands/software-agent-sdk/issues/7036).

## Read captured model calls

Each `attempt_start` gives the call's machine-readable `operation`, its human-readable
`purpose`, and the request and attempt IDs. Retries share a request ID. For example,
`title_generation` describes a title request. A manual `/condense` creates a
`manual_condensation` operation, and its model request belongs to a nested
`condensation_summary` operation. `ask_agent`, `goal_judge`, `toolshield` and
`critic` identify other calls that would otherwise resemble ordinary agent turns.

```bash
jq -c 'select(.record.kind == "attempt_start") | .record |
  {run_id} + (.data | {operation, purpose, operation_id, child_operation_id,
                        request_id, attempt_id})' decoded.jsonl
```

Look up `operation_id` in `operation_start` and `operation_end` for the
triggering event or action, parent operation and resulting event when known.
A detached call can have a null run ID. A task or agent-hook child has its own
conversation and run IDs. Follow `child_operation_id` back to the parent's
delegation. An ACP prompt records the external-agent boundary and a coverage
gap for its unseen model calls. A judge running in a separate client process
needs observations from that process to establish its provider history.

On the Responses path, `attempt_start.parameters.stream` records the request.
`attempt_transport` records how the SDK received the response and, when observable,
whether the provider streamed it. A buffered provider response can be surfaced
as an SDK iterator. An `event` record's `data.tool_outcome` gives the committed
tool status and execution ID when the SDK observed a worker. Its action ID is in
`data.action_id` and the native payload. A `tool_result` retains what the worker
returned before transcript policy, and a `tool_late_result` retains a worker's
later return under its execution ID. An interrupted worker can have uncertain
side effects. Historical journals can carry a separate `tool_outcome` record.

A witnessed late result can resolve an interruption for delivery when its
original execution started before the interruption and the same paused run
committed a native cancellation for that action. The transcript retains the
cancellation and the journal retains the worker's result separately.

For a live Responses HTTP stream the journal reads explicit token counters from
its matching raw `response.completed` event. A recorded zero is valid. Missing
or synthesized counts, a buffered response surfaced as a stream, and an
unmatched terminal response cannot establish provider usage. The comparison
lists affected attempt IDs in `shadow.responses_stream_tokens_unavailable`.
`usage_status: usage_missing` identifies an attempt without both primary
counters. This limitation alone leaves eligibility unchanged.
The journal stores a zero from an HTTP error under
`cost_source: http_error_header` because a proxy can supply that value by default.
If an accepted stream later fails, `cost_origin: stream_response` identifies a
charge reported on that stream. Requalification withholds the cost total if an
older failed attempt reports zero and lacks both a recorded response and stream
provenance.

SDK accounting uses a valid `x-litellm-response-cost` header for buffered and
streaming Responses calls, including when capture is off. An explicit zero
replaces a model-price estimate. A gateway that cannot price a call should
omit the header.

LiteLLM can coerce a Responses `usage.cost` boolean to `1.0`. Without a valid
charge header, this normalized amount is recorded as unknown with
`cost_status: ambiguous_responses_usage`. Any independent estimate is recorded
as `estimated_cost_usd` with `cost_estimate_source`. An observed numeric one
from an uncoerced Responses mapping has `cost_origin: raw_responses_usage`.
A one-dollar charge confirmed by the matching raw terminal SSE response has
`cost_origin: raw_responses_stream_usage`. Its raw value and response ID are
bound to the same protected attempt.
Once the installed LiteLLM parser preserves numeric one and rejects booleans,
a typed numeric one has `cost_origin: strict_responses_usage`. Older sealed
records retain their original bytes, and downstream requalification treats
unmarked body-only Responses charges of one as unknown.

The SDK uses `AgentErrorEvent.action_id` and `AgentErrorEvent.cancelled` when
committing tool outcomes. Newly written native events and public event
responses use the previous shape by default. The private journal and witness
use the complete event body. Legacy errors with a repeated provider call ID
may still lack an unambiguous owner on cold resume.

Previously sealed captures may contain a `native_tool_outcome:LegacyEventFormat`
marker and a native digest of the projected event. Comparison can reconcile
this encoding when the marker and the run-bound, inline tool outcome have
matching witness receipts and the native digest matches the previous shape. The resulting schema 6
authorization binds the reconciled IDs alongside the full decoded archive digest.

Release and deploy the [reader-only change](https://github.com/OpenHands/software-agent-sdk/pull/7296)
to Agent Server and strict Python clients before enabling typed writes.
Retain an immutable compatible rollback image and test it on a mixed volume.
Then set `OPENHANDS_NATIVE_TOOL_OUTCOME_COMPATIBLE_IDS` to a comma-separated
list of canonical conversation UUIDs for volumes restricted to compatible
readers. Set the value to `*` by itself only when every conversation opened
by the server has compatible readers, including after rollback. In a UUID
list, a `*` entry has no effect. LocalConversation reads the setting at open.
Capture enrollment alone leaves the previous format in use. Child and fork
destinations use their own UUID. A fork to an unlisted UUID copies typed errors
in the previous shape.

An existing volume retains every field it already contains. Removing an ID
or clearing the wildcard affects future writes when the conversation reopens. Keep
compatible readers and rollback images for volumes previously written in the
typed format. SDK 1.66.0 can treat such events as unreadable and execute the
action again on resume.

## Compare the journal with separate observations

A version 2 witness records native event order and content, provider attempts,
and operation boundaries. The SDK writes each provider attempt to the witness and
journal from the same capture hook. Separate storage can expose a missing or
changed journal record. A call that bypasses the hook can be absent from both.
An independent transport observer is needed to detect that omission, including
for child and auxiliary calls. Old witnesses remain readable for
recovery. Reconciled historical tool outcomes require version 6 authorization. Other
comparisons use version 5 when the archive has committed tool outcome metadata
and version 4 otherwise. Versions 2 and 3
only represented delivery with a bound final-hop recording. Upgrade exporters
before using the new comparisons.

When available, pass the trusted, independently observed final-hop recording
with `--provider-final-hop-requests final-hop-requests.json` to `witness`.
Include every provider-facing dispatch in the observer's order, including
retries, fallbacks and child and auxiliary calls. The witness CLI computes
the request fingerprints from that file and binds the SHA-256 of its exact bytes.
Each lowercase SHA-256 fingerprint covers the UTF-8 JSON array
`[model, input_key, input, tools]` using sorted object keys, compact separators
and unescaped Unicode. Use `messages` for Chat Completions, `input` for Responses
or the critic, and JSON null for absent tools. For Responses with a non-null
top-level `instructions` field, append `{"instructions": value}` as the fifth
item, including when the value is an empty string. New recordings use fingerprint
version 2 and append the adapter and supported request options to that array.
Historical inventories with no version field use version 1 and compare under
their original field coverage. Use the retained recordings to recompute them
with the current fingerprint. See the [provider observation setup](trajectory_provider_census.md)
for the exact projection.

The final-hop observer and enrollment must cover every route used during the
conversation. Provider options and transformations outside the fingerprint
fields require separate evidence. Requests with
overlapping SDK attempt intervals can arrive in either order. The comparator
rejects a reversed pair when one attempt ended before the other started. The
authorization binds the inventory through the admission digest and includes
`provider_requests_verified: true` and `provider_final_hop_source_sha256`.
A missing final-hop recording or matching gateway-only census adds
`unverified:provider_request_boundary_unverified`, sets
`provider_requests_verified` to false, and leaves the authorization's final-hop
digest null. Contradictory inventories for the same recording carry integrity
tags. Malformed or mismatched evidence sources fail validation. Recompute untyped
legacy inventories from their original recordings to compare them under this
policy. The unverified boundary limitation also applies when direct-provider or
customer-key traffic lacks a final-hop observer.
Count mismatches include up to 16 candidate census positions and archived
attempt-start sequence numbers per side. These positions reflect missing or
extra occurrences of the same request fingerprint. Repetitions can leave more
than one candidate. The tags carry positions only, without fingerprints.
Use an empty `requests` array only for a trusted recording that covered the
entire conversation and saw zero dispatches.

`compare` prints its JSON report and exits 0 for a readable sealed archive.
`compare --strict` exits 1 when no legacy authorization is available. Invalid
input or an unreadable archive exits 2. Use `--strict` in existing coverage
gates. When a gate also requires a verified provider final hop and a checked
lifecycle, assert `.delivery_authorization.verification == "verified"` in the
version 7 report. The canary
needs an independent enrollment inventory to discover a conversation for which
all local evidence was lost.

## Migration

Dry-run `select admission.json candidates.json --ingress-receipts ingress-receipts.json`
for each pinned inventory
entry. The input is a JSON array with each candidate's `source` (`shadow`
or `legacy`), `store` (directory or GCS prefix), and `archive` reference
(`key`, `generation`, `sha256`, and `size`). A shadow reference points to
a seal. A legacy reference points to a verified inventory comprising
`conversation_id`, `events` (pinned object references), and `gaps`.
The reader checks the source bytes before deriving evidence. Older Classic
caches and other source families still use the dataset recovery workflow. Keep
both references in the report. Selection requires one candidate that covers the
required evidence and every compatible candidate's evidence, with zero
candidate gaps. Keep the legacy reference when evidence ties. Independently
verified evidence can resolve conflicts. Unknown or incomparable evidence
produces a hold.

`verified` identifies an exact match to the independently supplied final
watermark, with independent run enumeration and matching ingress receipts when
applicable.
`verified_with_limitations` identifies an otherwise exact match when the provider
final hop is unverified. `recoverable_prefix` identifies a candidate covering
the available inventory when the final archive watermark is unverified or the
candidate runs beyond it. Use these statuses for migration review. Delivery
requires a separate positive comparison receipt.

Publish an immutable version of the selection manifest and preserve the
references used by earlier deliveries. Verify each referenced object and
previous delivery before switching the reader's manifest pointer. Keep both
writers and rollback to the old manifest during the observation window.
