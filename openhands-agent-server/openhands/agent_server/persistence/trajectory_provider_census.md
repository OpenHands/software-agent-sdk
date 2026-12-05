# Observe provider requests independently

Verifying the provider boundary requires a trusted recording of every dispatch
at the final provider-facing boundary. With a matching gateway-only census or
without an observation, an otherwise eligible archive carries the explicit
delivery limitation `provider_request_boundary_unverified`. Evidence supplied
for either boundary must match the journal. Downstream routing, retries,
fallbacks, cache hits and adapters can change what reaches providers.

Collect the final-hop recording from a trusted observer outside the SDK.
Cover every route used by the enrolled conversation from first dispatch
through final drain, including direct routes, child agents and auxiliary calls.
Capture each dispatch as a separate entry in observation order. Use the actual
endpoint path and the request body after downstream transformations. The reader
supports the Chat Completions, Responses and classification paths listed below.
Other protocols and routes need separately verified observation to establish
provider boundary coverage.

The protected source is a JSON object with `conversation_id` and ordered
`requests`. Each entry has a `path` such as `/v1/chat/completions`,
`/v1/responses` or `/classify`, and the parsed HTTP JSON `body`. With a
trusted recording, run `witness --provider-final-hop-requests final-hop-requests.json`
along with the normal admission inputs. Keep the final-hop file private and
retain it with the original capture. The CLI hashes the file bytes and projects
the observed model, input, tools and Responses instructions. The comparison
checks those fields, count and order against the journal. Route coverage,
capture custody and fields outside the fingerprint depend on the trusted
observer and rollout configuration. The hash identifies retained bytes.

## Record gateway ingress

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
  "$CENSUS_DIR/$CONVERSATION.jsonl" > gateway-inventory.json
```

Pass `gateway-inventory.json` to `witness --expected-provider-requests`.
The inventory labels its boundary `gateway_ingress`.
The LiteLLM wrapper observes incoming bodies before gateway processing.
The forwarding Uvicorn test covers that boundary. Hosted LiteLLM and
customer-key final hops still need separately verified observation.
