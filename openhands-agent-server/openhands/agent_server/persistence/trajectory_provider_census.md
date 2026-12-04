# Record an independent provider request inventory

Run the recorder in front of an external gateway dedicated to one enrolled
conversation. The gateway must sit outside the SDK sandbox and use durable
storage under operator control. Start it before the first request and route
every model call for the conversation through it, including calls from child
agents and auxiliary features. The UUID in the path identifies the recording.
Restrict access to the listener through the gateway's normal authentication
and routing controls.

Put `trajectory_provider_census.py` on the existing proxy environment's Python
path. For a LiteLLM ASGI proxy, use its existing `WORKER_CONFIG` and start the
wrapper with one worker and ASGI lifespan enabled:

```bash
export OPENHANDS_PROVIDER_CENSUS_CONVERSATION="$CONVERSATION"
export OPENHANDS_PROVIDER_CENSUS_DIRECTORY="$CENSUS_DIR"
export WORKER_CONFIG="$LITELLM_CONFIG"
uvicorn --factory trajectory_provider_census:litellm_recorder \
  --workers 1 --lifespan on --no-access-log
```

Set the application's OpenAI-compatible provider base URL to
`https://<gateway>/_trajectory/<conversation-uuid>/v1`. The wrapper forwards
Chat Completions, Responses and classification requests. It fingerprints the
requested model, input, tools and Responses instructions in the order that
complete request bodies reach the recorder. Known health probes are answered
locally and model discovery is allowed under the configured prefix.
An unprefixed provider request, another conversation's path, a WebSocket or an
unsupported scoped request makes the recording incomplete. The recorder writes
request fingerprints and sequence numbers without retaining headers or prompts.

Keep the receipt directory private and retain its route reservation through
shutdown. After the last request, stop the worker gracefully. A healthy nonempty
recording publishes `<conversation-uuid>.jsonl`. A crash, incomplete recording,
or zero observed requests leaves only the `.open` file and prevents reuse of
that reservation. Use independent evidence for a genuine zero-request census.

```bash
python -m openhands.agent_server.persistence.trajectory provider-census \
  "$CENSUS_DIR/$CONVERSATION.jsonl" > provider-hashes.json
```

Pass `provider-hashes.json` to `witness --expected-provider-requests`. This
procedure was exercised with a forwarding Uvicorn ASGI app. The hosted LiteLLM
fleet and customer-key routes are outside that verification. A BYOK call or
other traffic that bypasses the dedicated listener still needs independent
evidence. The recorder has no visibility into bypassed traffic.
