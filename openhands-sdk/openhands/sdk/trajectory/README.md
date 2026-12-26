# Trajectory journal protocol v1

The SDK records what an agent sends to and receives from its models and tools
into a local journal; the agent-server uploads it to OpenHands Cloud. This file
is the contract for the SDK capture, the sandbox uploader, the Cloud receiver
and the exporter. Model and tool content can hold private data: keep the spool
private.

## Local journal

- Capture is on iff `OPENHANDS_TRAJECTORY_SPOOL` names a directory. Off means no
  threads, files, locks or work.
- One SQLite (WAL) journal per capture:
  `<spool>/<conversation_hex>/<capture_hex>.sqlite3`. The writer holds an
  exclusive `flock` on `<capture_hex>.lock` for the capture's lifetime. A load
  first waits (up to 10 s) for this process's older closing writer of the same
  conversation; if another writer still holds the journal, that load is not
  captured: a warning names the conversation and a `*.not_captured` marker
  becomes `capture_gap{kind:"load_not_captured"}` in the next capture.
- Rows are immutable and numbered `seq` = 1, 2, 3 … without gaps; each has an
  idempotent `id`. One writer thread per capture opens the journal and commits
  the rows. Recording never waits for the disk. The writer retries a short
  burst of transient SQLite failures with the same row IDs. Only committed
  rows survive a process kill. An interrupted write can lose the queued tail.
- A conversation has one capture per load: it lasts from the load to the close,
  which writes `capture_end`, and records only what happens during that load.
  Several captures per conversation are normal; consumers order them by
  `capture_start.time` and stitch them (events deduplicated by conversation
  and `event_id`).
  A closed journal is never written again. On the next load:
  - a journal without `capture_end` is reopened and gets
    `capture_gap{kind:"unclean_reopen", sdk_version}` (after a new
    `capture_start` if it holds no row);
  - otherwise a new capture starts (`capture_start.reason` = `new`, or `resume`
    when the conversation already has events). If the conversation has events
    but its spool folder is gone, or a journal is corrupt (SQLite `NOTADB` or
    `CORRUPT`), the new capture's second row is `capture_gap{kind:"spool_lost"}`.
    The uploader keeps the folder after it deletes delivered journals, so a
    delivered capture is not reported as lost.
- The writer renames a corrupt journal `*.corrupt`. The uploader renames a
  journal `*.held` if Cloud holds more rows, reports different stored bytes for
  a range, or the file changes identity during upload. Held journals count as
  pending during unload. Neither kind is read, written or sent again;
  both are kept for inspection, count against the spool budget and are deleted
  only with their conversation.
- Before each write the writer checks that its path still names its journal.
  If the journal was deleted, replaced or set aside, the writer goes on in a new
  capture whose first rows are `capture_start` and
  `capture_gap{kind:"journal_lost", lost_capture_id}`. On load, a `*.lock` that
  no writer holds and whose journal is gone records the same gap in the new
  capture, once. The writer removes loss markers after committing their gaps.
  When setting a journal aside, it keeps the SQLite write-ahead log and
  shared-memory files under names matching the renamed database.
- A fork records a `fork` row and then only its own new rows: the copied
  history lives in the source conversation's captures.
- Sub-agent and agent-hook conversations record into their parent's journal:
  a `child_operation` row names the child, and every row recorded for it
  carries `data.conversation_id`.
- All journals of a spool share one budget, `OPENHANDS_TRAJECTORY_SPOOL_MAX_BYTES`
  (default 1 GiB), and keep at least 5 % of the filesystem or 1 GiB free,
  whichever is smaller. Each writer checks both after every 4 MiB it writes;
  the capture that finds them exceeded records `spool_full` and stops.
  Deleting a conversation uploads, then deletes, its journals.
- Use local POSIX storage, never FUSE or network filesystems: they do not give
  SQLite WAL its guarantees, and their slow `fsync` stalls the process. Cloud
  sandboxes set the spool to `/var/openhands/trajectories` (the persistent
  state volume, outside the conversations directory and the workspace) and
  `OPENHANDS_TRAJECTORY_CLOUD_URL` to `<web_url>/api/v1/webhooks`.

## Row format

Each line holds one UTF-8 JSON object and ends with `\n`. The uploader sends
the original bytes except when handling a refused row.

```
{"v":1,"seq":N,"id":"...","kind":"...","time":"<RFC3339 UTC>","run_id":<str|null>,
 "data":{...},"payloads":{"<sha256>":<JSON value>, ...}}
```

- `data` references bodies as `{"$payload":"<sha256>"}`, the SHA-256 of the
  body's canonical JSON (sorted keys, `(",",":")` separators, UTF-8).
- `payloads` carries each body the first time the capture references it; later
  rows only reference it. Repeated prompts, tools and messages are stored once.
- A lone surrogate in a string is written as its JSON escape (`\udxxx`).
- `run_id` is set on the rows of a `run()`'s own work, including its
  sub-agents and a tool that finishes after the run ended. Rows recorded from
  other threads during a run (events emitted by the agent-server, a pause
  requested meanwhile) have a null `run_id`. A message sent while a step runs
  is saved by the run when the step ends, so it carries the run's `run_id`;
  one sent between steps or outside a run has a null `run_id`.
- A row, with its newline, is at most 32 MiB; a larger row is replaced by
  `capture_gap{kind:"row_too_large", row_kind}` with the same `id`, and a row
  that cannot be encoded by `capture_gap{kind:"row_unencodable", row_kind}`.
  An oversized row that cannot fit in the writer's queue becomes a
  `row_queue_limit` gap. These gaps include the attempt ID, fragment range or
  event index where available. If dropping the buffered chat body lets an
  `attempt_end` fit, the writer keeps the outcome and accounting fields,
  sets `raw_response` to null and gives the reason in `raw_response_omitted`.

| Kind | `data` |
| --- | --- |
| `capture_start` | `conversation_id`, `capture_id`, `sdk_version`, `reason` (`new`, `resume`), `configured_model`, initial checkpoint |
| `capture_end` | Closing checkpoint (`execution_status`, `leaf_event_id`, `event_count`, `last_event_seq`, `sdk_metrics`) when conversation state is available |
| `run_start` / `run_end` | `run_end.status`: the conversation's execution status, `error` or `cancelled` |
| `event` | `event_id`, `event_kind`, `event_index` (zero-based position in the loaded log), `event_seq` (durable log sequence), `attempt_id` for direct model outputs, `body` (the event as persisted). Row id `event:<event_id>` or `child_event:<conversation_id>:<event_id>` |
| `fork` | `source_conversation_id` (hex), `from_event_id` (null for a whole-conversation fork) |
| `attempt_start` | `attempt_id`, `request_id` (shared by retries), `attempt` (1, 2 …), `usage_id` (the calling LLM's role), `adapter` (`chat`, `responses`, `decision`), `params`, `omitted_params` (names of transport fields not recorded, e.g. credentials), `instructions`, `tools`, `input` (one payload per message or item) |
| `attempt_response` | `attempt_id`, `body`: the response the SDK received |
| `stream_fragment` | `attempt_id`, zero-based `offset`, `count`, `truncated`, `fragments` (a batch of streamed chunks) |
| `attempt_end` | `attempt_id`, `status` (`completed`, `failed`, `cancelled`), `error_type`, `response_id`, `response_model`, `provider_response_id`, `provider_model`, `fragment_count`, `stream_id_conflict`, `stream_model_conflict`, `stream_usage_conflict`, `usage`, `reported_usage`, `reported_usage_cost`, `usage_source`, `cost`, `cost_source`, `cost_basis`, `raw_response` (buffered chat body), `cost_header` (raw `x-litellm-response-cost` when available) |
| `tool_start` / `tool_result` | Both carry `action_id` and the provider's `tool_call_id`. Start includes `tool_name`. Result includes `status` (`completed`, `failed`), `error_type`, `results` (the events the tool returned) |
| `tool_batch_interrupted` | `pending_action_ids`: actions without a result when the batch was interrupted |
| `tool_late_result` | `action_id`: its completion arrived after the interrupt and was discarded |
| `child_operation` | `child_conversation_id`, `action_id` (the tool call that started it, if any), `configured_model`, initial checkpoint |
| `child_close` | `conversation_id` (the delegated conversation), closing checkpoint |
| `capture_gap` | `kind`, `error_type`, for replaced rows `row_kind` and the replaced row's linking IDs, for `row_rejected` the HTTP `status`, for `journal_lost` the `lost_capture_id` |

`cost_source` is `provider_header`, `usage_or_pricing` (a cost the provider
reported in usage, or LiteLLM pricing), `configured_token_rates`,
`ambiguous_responses_usage`, or null when there is no cost.

Chat and Responses attempts receive an SDK `attempt_id` with capture on or off.
Use it to join a request, its stream, reply and outcome. The journal's event row
records `attempt_id` for direct model outputs, including condensations.
Saved actions and messages carry it in `tool_call.attempt_id` and
`llm_message.attempt_id` so older readers can still load the event.
A condensation retains this link in the journal only.
Providers can reuse response and tool-call IDs. Join tool execution to its action event
by `action_id` within the conversation. Follow that event's `attempt_id` to
find the provider reply. A missing link is unknown. The configured model at
load, requested model in `params`, and reply model may legitimately differ.
`response_id` and `response_model` describe the adapter response.
`provider_response_id` and `provider_model` preserve the provider's labels
when the observed reply can be matched to the adapter response.

The initial checkpoint on `capture_start` or `child_operation` uses the closing
checkpoint's field names prefixed with `initial_`. The parent closes with
`capture_end` and a delegated conversation closes with `child_close`.
Compare the previous close with each load. After an event file
is lost, the surviving events can change index on reload. Use `event_seq`
to order them across captures. Compare `event_index` with `initial_event_count`
and `event_count` within one load. A clean close can follow a failed run.

`sdk_metrics` contains cumulative SDK `cost` and `usage` alongside the numbers
of recorded entries for responses, costs and tokens. A zero total without
any corresponding entries stays null. Compare checkpoints to detect resets
or missing attempts. Never sum totals across loads or treat these SDK
values as provider-confirmed charges.

Concatenate a stream's rows in journal order and check
each `offset` and the final `fragment_count`. The writer receives a batch
every 128 chunks, near 1 MiB, or on a chunk arriving after two seconds.
Older captures have one row without an offset and can truncate at 4096.
`stream_id_conflict` flags distinct non-blank observed chat IDs. The last
usage report is used if the reported counters did not decrease. Conflicting
model labels or decreasing counters set `stream_model_conflict` or
`stream_usage_conflict` and leave the affected provider fields unknown.

`usage` and `cost` are the SDK's accounting values. They can include
estimates and default zeros. `reported_usage` contains only observed counters
bound to the response, including explicit zeros. Missing fields are unknown.
`reported_usage_cost` is the body's charge when available, even when a header
or configured rates take precedence. `usage_source` identifies the observed
chat body exposed by the adapter (`raw_chat_usage`), OpenAI chat chunk before LiteLLM normalization
(`chat_stream_usage`), or Responses observation (`raw_responses_usage` or
`parsed_responses_usage`). Unsupported or ambiguous observations stay null.

`cost_basis` distinguishes those usage sources, `provider_header`,
`configured_token_rates`, `litellm_pricing`, and `ambiguous_responses_usage`.
`response_usage` and `litellm_response_cost` identify adapter values without
independent confirmation of a provider charge. A custom decision adapter can
report a charge in `decision_reply`. These extra fields are optional when reading
older captures.

With capture off, `LLMResponse.provider_usage` has the same observed counters,
body cost and provider labels. `Cost.source` identifies the selected charge.
Completion logs include `provider_usage` when available and `cost_basis` for the
SDK total. Older log readers can still see a zero in `cost` when pricing was
unavailable. Check the basis before treating a zero as a provider quote.

Gap kinds that stop the capture (it records nothing more until
`capture_end`): `writer_failed` (a write or the journal failed), `spool_full`,
`queue_overflow` (more than 64 MiB waiting) and `hook_failed` (a recording hook
raised). Gap kinds that do not: `spool_lost`, `unclean_reopen`,
`load_not_captured`, `journal_lost`, `row_too_large`, `row_queue_limit`, `row_unencodable` and
`acp_unobserved` (an ACP agent turn: its model calls happen in a subprocess).
`row_rejected` is never in the journal: the uploader sends it in place of a row
Cloud refused. `capture_end` is written only after the gap covering
every lost row; if that gap cannot be written, the journal has no
`capture_end` and the next load records `unclean_reopen`.

## Upload (sandbox → Cloud)

Base URL `OPENHANDS_TRAJECTORY_CLOUD_URL` (`<web_url>/api/v1/webhooks`). Requests
carry `X-Session-API-Key` when the server holds the key, plus the headers of the
first webhook whose `base_url` covers the base URL, such as Cloud's
`X-Callback-Key`: the same credentials the webhook calls send.

- `GET {base}/trajectories/{conversation_id}/{capture_id}` →
  `200 {"acked_through": M}` (0 if nothing is stored).
- `POST {base}/trajectories/{conversation_id}/{capture_id}?first=N`,
  `Content-Type: application/x-ndjson`, body = rows N..L. At most 4 MiB and
  1000 rows, except that one row alone may be up to 32 MiB.
- Both ids are 32 lowercase hex digits (UUIDs without dashes).

| Response | Meaning | Sender does |
|---|---|---|
| `200 {"acked_through": M}` | stored (M ≥ L) | advance to L+1 when M = L, verify M > L by GET, back off for M < L |
| `409 {"acked_through": M}` | N ≠ M+1 (lost ack, re-batching) | resume from M+1, verify M > L by GET, back off for M = N−1 |
| `410` | stop: capture off in Cloud, unsupported storage, conversation without owner | stop this capture for the process lifetime; delete the journal once it has `capture_end` |
| `422` with detail `Trajectory rows differ from the stored range` | conflicting segment | set the journal aside without sending overlapping segments |
| other `403`, `413`, `422` to a `POST` | refused batch | halve the batch down to one row, ignoring `Retry-After`. Retry an isolated refusal before substituting a gap. Grow batches after each success |
| `401`, `429`, `5xx`, a `403` to a `GET`, a refusal of a boundary or replacement gap, network | transient | retry the original rows with exponential backoff and jitter, or after `Retry-After` on a `429` or `503`; cap both at 5 min |
| other `4xx` | sender error | log the status and back off 1 h |

The uploader preserves `capture_start` and `capture_end`. A refused interior
row becomes a `row_rejected` gap at the same sequence number. The gap holds no
content, only the linking IDs of the row it replaces: whichever of
`conversation_id`, `attempt_id`, `action_id`, `tool_call_id`,
`child_conversation_id`, `event_index`, `event_seq`, `offset` and `count` the
row has as a string or integer.
If a later request independently references a payload first defined by the
refused row, the first such request carries that payload. If Cloud refuses
that row on its own, or the payload would take it over the single-row limit,
the row is sent as written and the payload is never offered again: later rows
keep a reference that no delivered row defines. Local SQLite
tables track payload hashes, sequence numbers and refusal status codes.
An interrupted gap upload resumes as the same single-row segment. If Cloud
explicitly refuses the gap, the sender retries the original row.
The local rows stay unchanged. A missing or invalid deferred payload makes the
row referencing it a `payload_unavailable` gap with the same linking IDs.

The receiver checks v1 envelopes, contiguous sequence numbers, and the
identity of the capture in row 1. It rejects blank lines (422) and a body
that takes longer than 60 s to arrive (503). It answers 410 for capture-off
or unsupported storage before any lookup.

One uploader per agent-server scans the spool, independent of which
conversations are loaded. It keeps one request in flight per capture and a
small global limit, and sends when there are new rows and 15 s passed, a run
ended, or the capture closed. A write never triggers a request. After
`capture_end` is acknowledged it deletes the journal and its lock. If Cloud
acknowledges more rows than the journal holds (a journal restored from an
older copy, or rows uploaded by someone else), it logs an error and renames the
journal `*.held` at once; a writer still holding it goes on in a new capture
(`journal_lost`), otherwise the next load starts one. A journal it cannot read is
retried later (after 1 h if SQLite reports it corrupt); only the writer sets
corrupt journals aside. Shutdown makes one bounded attempt (≤ 3 s in total),
deleting journals whose `capture_end` it gets acknowledged.

Cloud revokes the session key before it pauses or deletes a sandbox, so the
shutdown attempt would get `401`. Before revoking, Cloud calls
`POST /api/conversations/unload`: the agent server closes every loaded
conversation (writing `capture_end` and sending queued webhook events) and
uploads the journals within a timeout. Deleting a conversation uploads its
journals within 5 s before deleting them.

## Storage (Cloud)

In the event-store bucket, never touching event objects:

- `users/<owner>/trajectories/<conversation_hex>/<capture_hex>/segments/<first:012d>-<last:012d>.ndjson`:
  the request body unchanged, create-only (GCS `ifGenerationMatch=0`, S3
  `If-None-Match: *`). An existing object with identical bytes is a success;
  different bytes answer 422.
- `users/<owner>/trajectories/<conversation_hex>/<capture_hex>/head.json`:
  `{"acked_through": M}`, advanced by compare-and-swap only when N == M+1.
  Missing means 0.
- Write the segment, then swap the head. A crash in between can leave a
  segment beyond the acknowledged head. Readers should use the committed
  prefix and check overlapping rows for byte equality.

## Export

- Cloud readers use `head.json`, list `segments/`, deduplicate identical rows
  by `seq`, check continuity from 1 to the head, and resolve payload references.
- Local: `python -m openhands.sdk.trajectory export
  <journal.sqlite3> [-o rows.ndjson]` writes the original local rows.
- Stitch captures in `capture_start` order and deduplicate each conversation's
  events by `event_id`. A fork links to its source conversation.
- Problems are tags, never errors: no `capture_end` (open capture), `seq` gaps,
  missing payloads, `capture_gap` rows. Several captures are not a problem.
- `tests/agent_server/fixtures/trajectory/*.ndjson` are golden journals made by a
  real capture (tool call, retry, streamed call, `spool_lost`, fork).

### Project LLM attempts and tool results locally

```python
from pathlib import Path

from openhands.sdk.trajectory.journal import iter_rows
from openhands.sdk.trajectory.projection import project_spans

for span in project_spans(iter_rows(Path("capture.sqlite3"))):
    print(span.name, span.status.status_code)
```

Pass one ordered v1 capture per call. Empty input yields no spans. Otherwise,
the first row must be a `capture_start` with `conversation_id` and `capture_id`.
If that row was rejected or either ID is missing, projection raises
`ValueError` because the remaining rows cannot establish stable identities.

The projector reads the entire capture
before yielding OpenTelemetry `ReadableSpan` objects in first-seen order. It
keeps payloads and operation metadata in memory. It sends nothing over the
network. Span attributes can contain private journal content.

Each conversation and capture pair identifies a trace. Within it, the
operation's conversation, type and attempt or action ID identify a span.
Retries get separate spans. Each operation's timestamps advance in sequence
order. If the clock moves backwards, the previous timestamp is reused.
Lone surrogates in span names and text attributes are escaped for OTLP.

Missing end rows give an operation the status `incomplete`. A missing start
row sets `openhands.missing_start`. A completed LLM attempt with no response
row sets `openhands.missing_response`. An open capture sets
`openhands.capture_open`. These flags preserve the recorded execution status.

A tool span gets `openhands.interrupted` set to true if its action is pending
in `tool_batch_interrupted` or appears in `tool_late_result`. A tool can finish
with status `completed` even when the agent discards its late result. These
markers do not create spans or change execution timestamps.

The projector sets `openhands.missing_payload` only when it cannot find a
referenced payload needed to populate a span attribute. It does not check
the raw stream fragments or the original cost header.

Stream events include the fragment count and truncation flag. Other row
kinds, including gaps and forks, do not yet produce spans or events.
