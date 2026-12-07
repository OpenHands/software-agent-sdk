# Trajectory capture pilot

Agent Server and local SDK conversations support opt-in shadow capture for the
standard LiteLLM Chat Completions and Responses adapters. The journal records
requests at the LiteLLM boundary, before LiteLLM's provider-specific
transformation. It keeps ordered model inputs and tool definitions, including
duplicate entries. Transport credentials, headers, and proxy tracing metadata
are excluded. Model and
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
boundaries, standalone operation boundaries, tool results, checkpoints, and
shutdown flush the pending prefix. Waits end after two seconds without write
progress. Queue capacity has a five-second ceiling, and ordinary flush allows
up to 34 seconds with progress. Conversation teardown shares one ten-second
deadline across trajectory waits, including the early snapshot and final fence.
An incomplete checkpoint keeps the previous ZIP. SQLite lock contention gets up
to 1.5 seconds per busy wait. A SQLite write error disables its store and lets
the other store continue. A writer timeout disables both stores and upload for
the current writer and drops queued records. The sender preserves the preceding
checkpoint and holds the spool locks while the in-flight batch finishes and the
writer attempts to record a capture gap. It then releases the conversation
lease if it still owns the generation. Upload and replay read committed
records. A hard process kill can lose pending records and the gap, leaving the
last run or standalone operation unfinished.

Use local POSIX storage for the active SQLite databases. Protect the spools
from tool processes and keep each database and its WAL together. Cloud Storage
FUSE and network filesystems lack the required SQLite WAL guarantees. For
local sealing, retain both spools across sandbox loss or hand them off before
teardown.

## Cloud shadow upload

Set `OPENHANDS_TRAJECTORY_CLOUD_URL` to the configured Cloud webhook base URL.
Agent Server uses that webhook's session authentication. Cloud independently
enables the conversation IDs with `OPENHANDS_TRAJECTORY_CLOUD_IDS`. The receiver
uses Enterprise's configured GCS or S3-compatible event store. Set both spool
paths to private POSIX directories on the sandbox's local disk, such as
directories under `/tmp`. SQLite WAL needs a local filesystem.
Enroll the conversation on both sides. A marked Cloud 404 settles receipts
locally and stops Cloud uploads for that service lifetime. A marked Agent
Server 412 identifies a forwarded request whose sandbox lacks enrollment.
Both use `X-OpenHands-Trajectory-Error: capture-disabled`. An unmarked Cloud 404
leaves delivery pending and retries after 15–30 seconds or the longer
`Retry-After` delay.

Agent Server wakes the publisher when a journal or witness write commits.
An accepted message checkpoints the spools into the persistent conversation
directory, including when execution is deferred. Shutdown checkpoints before
waiting for subscribers, then fences capture writers and records the final
journal and witness sequences in `watermarks.json` inside the checkpoint.
Resume retains the checkpoint and restores its capture identity. Fusey
runtimes must finish flushing the workspace before another pod mounts it.

Cloud records authenticated launch and input receipts independently of the
sandbox. A receipt can bind the journal's ingress reference to the original
message role and content digest. An authenticated request identifies its
channel, and authorship stays unknown when the entry point cannot establish it.
Agent Server writes direct input receipts and run admissions to an outbox on
the persistent conversation volume before acknowledging an input or starting a
run. The outbox retains independent ingress digests, event IDs, dispatch
dispositions, and Cloud delivery status separately from the journal databases
and their checkpoint. Forwarded launches retain their Cloud-owned receipts.
The SDK also checkpoints the captured input before acknowledging it. Enrolled
ingress fails with an availability error when this local storage cannot persist
the required evidence. A successful `run: true` submission acknowledges
native dispatch. The run can still be active when the server responds. An
interrupted submission can recover its dispatch acknowledgment from a
completed receipt, an identified live attempt, or a retained run outcome
bound to the saved message. A same-key retry can dispatch the saved input when
durable evidence shows admission had yet to begin. An ambiguous run leaves the
message accepted and returns HTTP 409 with `trajectory_run_unresolved`. Review
the conversation before explicitly resuming it with `POST /run`. Agent Server
records completion after the resumed run reaches a durable outcome for that
exact input.

If an open capture stream fails, the server records a
durable capture gap before accepting more input or admitting runs. Native
conversation writes and the admission outbox can still succeed, and the gap
prevents an incomplete capture from receiving a final watermark.

The receipt publisher replays pending operations in order without delaying
input or execution. Temporary receiver failures, including authentication
outages, leave the records pending. An unmarked 404, a 405, a malformed
upload acknowledgment, or a fallback HTML page retries with jittered backoff
even while the conversation is idle. The delay grows to 60–120 seconds per
stream, or longer if requested by `Retry-After`.
An explicit `capture-disabled` 404 settles receipts locally.
Conflicting receiver responses leave retained conflict records and require
investigation before authorizing an archive. Retain the persistent
conversation volume and its outbox across
replacement. Use the outbox inventory when verifying whether every admission
reached Cloud. Missing checkpoint, outbox, or independent Cloud evidence can
leave a capture incomplete after storage loss.

Pending delivery can protect an idle runtime or conversation from eviction for
up to five minutes. Startup and live conversation access resume delivery from
the retained spools, checkpoint and outbox. Idle eviction queues interrupted
delivery for background recovery after 30 seconds. Fetching the catalog
record can start that recovery earlier. Acknowledged run admissions and completed
input receipts are consolidated in fixed-size packs. Keep the packs when
moving a volume. Prior senders read the original request and acceptance from
individual files to deduplicate a retry and reject a changed body. They also
read the loose input-run disposition to prevent a completed input from running
again. Compacting these files requires deploying compatible readers and retaining
a compatible rollback image first. Keep those files along with conflicts,
pending receipts and the latest loose sequence.
For an enrolled sender volume, keep a rollback
image that reads and enforces the local `gap` and `stop` phases. Sender commit
`6bbbfae6db0a7bf35d5eb5558de44d13a4c93314` is a compatible rollback target and
writes both phases itself. Earlier sender readers reject volumes containing
these phases. Retain the local markers to preserve the delivery hold and the
decision to stop dispatch. For native logs from unenrolled conversations, use
the native-event reader described below.

Agent Server rollback can read checkpoints containing `input_dispatch` journal
and witness records. Keep the updated comparison and delivery tools for those
archives. Earlier comparators report `unknown_record:input_dispatch` and
withhold delivery authorization.

Cloud verifies referenced payloads before advancing the archive head. Large
records upload in bounded fragments. The receiver verifies fragment generations
and the assembled record digest before committing the record. The S3 backend
must enforce conditional object writes for both creation and head updates.
Storage outages
and Cloud backpressure return HTTP 503 with `Retry-After`. Agent Server retries
temporary failures with jittered exponential backoff and continues draining
after a run finishes while the conversation service is alive. Journal and
witness uploads also retry authentication failures using the configured session
key. A resumed sandbox uses its newly provisioned session key and starts upload
from retained spools or a checkpoint, even when the conversation stays idle.
A lost reply
can be recovered by replaying the range. The receiver verifies overlapping
bytes and appends the remaining records. A hard kill can still lose
unacknowledged records after the last checkpoint. The archive retains its
verified prefix. A restored spool behind the Cloud watermark requires recovery
of the missing local prefix before uploads can continue under that capture ID.
A fresh spool has a new capture ID and its own archive head.

## Verify Cloud shadow data

For a capture ID, use the stored `journal` and `witness` prefixes as the two
stores. Their respective archive heads contain the seal references. Collect
run IDs from the sibling `admissions` prefix into a JSON array.
Cloud places these prefixes under
`users/<owner>/trajectory-pilot/<conversation_hex>/<capture_hex>/` in its
configured session bucket.
Use the independent Cloud or runtime inventory as the denominator, including
launches without a journal or admission receipt. Use accepted input digests
from the adjacent conversation-level `ingress` prefix as `expected_inputs`
in `admission.json`. Set `expected_through` from the fenced journal checkpoint
and retain the full ingress phase inventory, including unresolved requests.
A missing final watermark is an unverified coverage limitation.

```bash
python -m openhands.agent_server.persistence.trajectory witness-archive \
  "$WITNESS_STORE" witness-seal.json --admitted-runs admitted-run-ids.json \
  --origin interactive --expected-inputs expected-inputs.json \
  --provider-final-hop-requests final-hop-requests.json \
  --expected-through "$FINAL_WATERMARK" > admission.json
python -m openhands.agent_server.persistence.trajectory compare \
  "$JOURNAL_STORE" journal-seal.json admission.json \
  --ingress-receipts ingress-receipts.json --lifecycle-out lifecycle.json > comparison.json
```

Compare each store with the independent evidence. Include a sandbox kill and
replacement, a lost reply after GCS accepts the data, and a GCS write failure in
the production canary.

## Seal and compare a retained local spool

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
valid witness with a malformed provider census, run `witness-archive` or
`witness` with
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

Use the same pinned readback, comparison, and supplied evidence in a fresh
archived dataset-utils output attempt. When the comparison binds a lifecycle
marker, pass its exact bytes with `--lifecycle lifecycle.json` as well.

```bash
python -m replay.journal_atif decoded.jsonl --comparison comparison.json \
  --admission admission.json --ingress-receipts ingress-receipts.json --output "$OUTPUT"
```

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
with `--provider-final-hop-requests final-hop-requests.json` to `witness` or
`witness-archive`.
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
