# Trajectory journal

Agent Server and local SDK conversations can record an exact, ordered journal
of everything the agent sends to and receives from its models and tools.
Capture is off unless `OPENHANDS_TRAJECTORY_SPOOL` names a directory. With
capture off, no hook writes anything. With capture on, a capture failure is
logged and recorded as a gap; it never fails the conversation.

Model and tool content can contain private data. Keep the spool and archives
private. Transport credentials, headers and proxy metadata are not recorded.

## What is recorded

Each conversation gets one SQLite database, `<conversation_id>.sqlite3`, in the
spool directory. Every record has a `sequence` (1, 2, 3, … without gaps), the
`conversation_id`, an optional `run_id`, a `kind`, `recorded_at` and `data`.
Large bodies are stored once as content-addressed payloads and referenced from
`data.payload_refs` by SHA-256.

| Kind | Meaning |
| --- | --- |
| `run_start`, `run_end` | A `run()`/`arun()` boundary, with branch head, SDK version and final status. |
| `event` | A native conversation event as persisted, including user messages and tool outcomes (`data.tool_outcome`). |
| `fork` | The conversation was forked from another conversation. |
| `attempt_start` | One provider attempt at the LiteLLM boundary: ordered inputs, tools and supported parameters. Retries share a `request_id`. |
| `attempt_transport`, `stream_fragment`, `stream_limit` | How the response arrived; streamed chunks up to 256 KiB per attempt. |
| `attempt_response`, `attempt_usage`, `attempt_end` | The response body, token usage and cost with its source, and the attempt outcome. |
| `request_end` | The request outcome and the selected attempt. |
| `model_event` | Links an action or message event to the attempt that produced it. |
| `tool_start`, `tool_result`, `tool_late_result`, `tool_batch_interrupted` | Tool execution as the worker saw it, before transcript policy. |
| `operation_start`, `operation_end` | An auxiliary model call outside the agent turn: title, `ask_agent`, condensation, critic, hooks, judges, ToolShield and others. `purpose` describes it. |
| `child_operation`, `child_operation_end` | A task sub-agent or agent hook conversation, recorded into the parent journal under `child_operation_id`. |
| `capture_gap` | Something could not be recorded, with its kind and error type. |

A Responses response that repeats `instructions` or `tools` unchanged within an
attempt stores them once; later copies are replaced by `echo_omitted` with the
digest and the locator of the stored copy.

## Durability

A background writer commits records in batches of up to 32 with SQLite
`synchronous=FULL` and WAL. Run boundaries, tool results and standalone
operation boundaries wait until their records are on disk. The queue holds at
most 128 records or 16 MiB. Waits give up after two seconds without progress;
conversation and server shutdown share a ten-second deadline. A timeout or
write error disables capture for that conversation and records a gap when
possible. Use local POSIX storage: network filesystems and Cloud Storage FUSE
do not provide the guarantees SQLite WAL needs.

Each journal has a capture ID and a single writer, enforced by a lock file next
to the database. Agent Server copies the journal into
`.trajectory-<conversation_id>.zip` in the conversation directory when the
conversation closes, so a replacement sandbox that keeps the conversation
volume but loses the spool continues the same capture. The checkpoint records
the capture ID, the last sequence and whether it is final. A resumed
conversation restores the checkpoint when it extends the local spool, refuses
one that diverges, and runs without capture if neither exists.

## Seal

`seal` copies a journal into an archive store as gzip segments and publishes a
seal, a JSON object with the conversation ID, `through` (the last sequence),
the segment references and each run's final status. Each segment reference
carries the object key, generation, SHA-256 and size of the compressed bytes,
and the SHA-256 of the uncompressed records. Objects live under
`journal/v1/<conversation_id>/`, and `head.json` points to the latest seal.
A reader verifies every checksum, the contiguous sequence `1..through` and the
run outcomes before trusting the records. Sealing again extends the archive and
rejects a spool that disagrees with the acknowledged prefix.

```bash
python -m openhands.agent_server.persistence.trajectory seal "$SPOOL" "$CONVERSATION" "$STORE" > seal.json
python -m openhands.agent_server.persistence.trajectory read "$STORE" seal.json > journal.jsonl
```

`read` prints the seal on the first line and then one verified record with its
payloads per line. It exits non-zero on any missing or corrupt record.

## Delivery to OpenHands Cloud

When `OPENHANDS_TRAJECTORY_CLOUD_URL` matches the base URL of a configured
webhook, Agent Server uploads each journal to
`<url>/trajectories/<conversation_id>/<capture_id>/journal` with that
webhook's headers and the session API key. It asks Cloud for its acknowledged
sequence and prefix checksum, checks that checksum against the local journal,
and posts the following records as NDJSON batches of up to 128 records or
4 MiB. A larger record is sent as content-addressed fragments followed by a
manifest. Cloud verifies the prefix and payload references, stores the batch
under `journal/v1/<conversation_id>/` and replies with the new acknowledged
sequence, which must equal the last record sent. A conflicting prefix or
acknowledgment stops the upload; the spool keeps every record.

Uploads start when the server starts for every conversation with a spool or
checkpoint, when a conversation resumes, and after each journal write. They
retry timeouts, 404, 405, 408, 429, 5xx, authentication failures and
malformed replies with jittered exponential backoff up to two minutes, or
longer when Cloud sends `Retry-After`. A replayed range is accepted when its
bytes match, so a lost acknowledgment is harmless. An idle conversation stays
loaded for up to five minutes while an upload is pending. On close, Agent
Server fences the writer, writes the final checkpoint and gives the upload
one bounded attempt of up to five seconds; anything left is sent after the
next start.

## Configuration

| Variable | Effect |
| --- | --- |
| `OPENHANDS_TRAJECTORY_SPOOL` | Directory for the journal databases. Unset disables capture. |
| `OPENHANDS_TRAJECTORY_CLOUD_URL` | Cloud webhook base URL that receives uploads. Unset keeps journals local. |
