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
  first waits (up to 10 s) for this process's closing writer of the same
  conversation; if another writer still holds the journal, that load is not
  captured: a warning names the conversation and a `*.not_captured` marker
  becomes `capture_gap{kind:"load_not_captured"}` in the next capture.
- Rows are immutable and numbered `seq` = 1, 2, 3 … without gaps; each has an
  idempotent `id`. One writer thread per capture opens the journal and commits
  the rows; recording never waits for the disk and never raises into the agent.
- A conversation has one capture per load: it lasts from the load to the close,
  which writes `capture_end`, and records only what happens during that load.
  Several captures per conversation are normal; consumers order them by
  `capture_start.time` and stitch them (events deduplicated by `event_id`).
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
- The writer renames a corrupt journal `*.corrupt`; the uploader renames one
  Cloud holds more rows of `*.held`. Neither is read, written or sent again;
  both are kept for inspection, count against the spool budget and are deleted
  only with their conversation.
- Before each write the writer checks that its path still names its journal.
  If the journal was deleted, replaced or set aside, the writer goes on in a new
  capture whose first rows are `capture_start` and
  `capture_gap{kind:"journal_lost", lost_capture_id}`. On load, a `*.lock` that
  no writer holds and whose journal is gone records the same gap in the new
  capture, once.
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

One JSON object per line (UTF-8, `\n`-terminated); the uploaded bytes and the
stored rows are identical:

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

| Kind | `data` |
| --- | --- |
| `capture_start` | `conversation_id`, `capture_id`, `sdk_version`, `reason` (`new`, `resume`) |
| `capture_end` | — |
| `run_start` / `run_end` | `run_end.status`: the conversation's execution status, `error` or `cancelled` |
| `event` | `event_id`, `event_kind`, `body` (the event as persisted). Row id `event:<event_id>` |
| `fork` | `source_conversation_id` (hex), `from_event_id` (null for a whole-conversation fork) |
| `attempt_start` | `attempt_id`, `request_id` (shared by retries), `attempt` (1, 2 …), `usage_id` (the calling LLM's role), `adapter` (`chat`, `responses`, `decision`), `params`, `omitted_params` (names of transport fields not recorded, e.g. credentials), `instructions`, `tools`, `input` (one payload per message or item) |
| `attempt_response` | `attempt_id`, `body`: the response the SDK received |
| `stream_fragment` | `attempt_id`, `count`, `truncated`, `fragments`: the streamed chunks (up to 4096) |
| `attempt_end` | `attempt_id`, `status` (`completed`, `failed`, `cancelled`), `error_type`, `usage` (SDK-normalized tokens), `cost`, `cost_source`, `raw_response` (provider body as received, chat only), `cost_header` (raw `x-litellm-response-cost`) |
| `tool_start` / `tool_result` | `action_id`, `tool_name` / `status` (`completed`, `failed`), `error_type`, `results` (the events the tool returned) |
| `tool_batch_interrupted` | `pending_action_ids`: actions without a result when the batch was interrupted |
| `tool_late_result` | `action_id`: its completion arrived after the interrupt and was discarded |
| `child_operation` | `child_conversation_id`, `action_id` (the tool call that started it, if any) |
| `capture_gap` | `kind`, `error_type`, for replaced rows `row_kind`, for `row_rejected` the HTTP `status`, for `journal_lost` the `lost_capture_id` |

`cost_source` is `provider_header`, `usage_or_pricing` (a cost the provider
reported in usage, or LiteLLM pricing), `configured_token_rates`,
`ambiguous_responses_usage`, or null when there is no cost.

Gap kinds that stop the capture (it records nothing more until
`capture_end`): `writer_failed` (a write or the journal failed), `spool_full`,
`queue_overflow` (more than 64 MiB waiting) and `hook_failed` (a recording hook
raised). Gap kinds that do not: `spool_lost`, `unclean_reopen`,
`load_not_captured`, `journal_lost`, `row_too_large`, `row_unencodable` and
`acp_unobserved` (an ACP agent turn: its model calls happen in a subprocess).
`row_rejected` is never in the journal: the uploader sends it in place of a row
Cloud refused. `capture_end` is written only after the gap covering
every lost row; if that gap cannot be written, the journal has no
`capture_end` and the next load records `unclean_reopen`.

## Upload (sandbox → Cloud)

Base URL `OPENHANDS_TRAJECTORY_CLOUD_URL` (`<web_url>/api/v1/webhooks`), header
`X-Session-API-Key`.

- `GET {base}/trajectories/{conversation_id}/{capture_id}` →
  `200 {"acked_through": M}` (0 if nothing is stored).
- `POST {base}/trajectories/{conversation_id}/{capture_id}?first=N`,
  `Content-Type: application/x-ndjson`, body = rows N..L. At most 4 MiB and
  1000 rows, except that one row alone may be up to 32 MiB.
- Both ids are 32 lowercase hex digits (UUIDs without dashes).

| Response | Meaning | Sender does |
|---|---|---|
| `200 {"acked_through": M}` | stored (M ≥ L) | continue from M+1 |
| `409 {"acked_through": M}` | N ≠ M+1 (lost ack, re-batching) | continue from M+1 |
| `410` | stop: capture off in Cloud, unsupported storage, conversation without owner | stop this capture for the process lifetime; delete the journal once it has `capture_end` |
| `403`, `413`, `422` to a `POST` | refused rows: an edge WAF in front of Cloud blocked the content, an oversized or malformed batch, or different bytes for an already stored range | halve the batch and send again, down to one row; send a row refused alone as `capture_gap{kind:"row_rejected", row_kind, status}` with its `seq` and nothing of its content; grow batches back after each success |
| other `4xx`, and `413`, `422` to a refused row's gap | sender bug | log an error, back off 1 h |
| `401`, `429`, `5xx`, a `403` to a `GET` or to a refused row's gap, network | transient (a busy receiver answers `503` with `Retry-After: 5`) | exponential backoff with jitter, cap 5 min, honor `Retry-After` |

The receiver rejects blank lines (422) and a body that takes longer than 60 s
to arrive (503), and answers 410 for capture-off or unsupported storage before
any lookup.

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
- Write the segment, then swap the head. An orphan segment from a crash in
  between is harmless: rows are immutable per `seq`, readers deduplicate by
  `seq`. The receiver treats rows as opaque bytes (size, line count, trailing
  newline only) and imports nothing from the SDK.

## Export

- Cloud: list `segments/`, read them, deduplicate rows by `seq`, check `seq`
  is contiguous from 1, resolve payload references.
- Local: `python -m openhands.sdk.trajectory export
  <journal.sqlite3> [-o rows.ndjson]` writes the same rows.
- A conversation's captures are stitched in `capture_start` order (events
  deduplicated by `event_id`); a fork links to its source conversation.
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
