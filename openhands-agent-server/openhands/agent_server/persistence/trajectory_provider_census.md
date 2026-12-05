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
the observed model, input, tools, Responses instructions, adapter and
supported options. The comparison checks those fields, count and order against
the journal. The hash identifies retained bytes. Route coverage and recording
custody depend on the trusted observer and rollout configuration.

## Fingerprint scope

Version 2 extends the historical fingerprint array `[model, input_key, input, tools]`
and its optional `{"instructions": value}` Responses entry. It appends
`{"adapter": "chat" | "responses" | "critic", "options": {...}}`.
The options include these top-level fields when present and non-null:

- `temperature`, `top_p`, `top_k`, `frequency_penalty`, `presence_penalty`,
  `seed`, `stop`, `n`, `logprobs`, `top_logprobs`
- `max_tokens`, `max_completion_tokens`, `max_output_tokens`, `tool_choice`,
  `parallel_tool_calls`, `reasoning`, `reasoning_effort`, `thinking`
- `response_format`, `text`, `include`, `truncation`, `previous_response_id`,
  `audio`, `modalities`, `chat_template_kwargs`, `safety_settings`, `return_token_ids`
- `prompt_cache_key`, `prompt_cache_retention`, `service_tier`, `store`

Integral numbers use the same representation in `temperature`, `top_p`,
`frequency_penalty` and `presence_penalty`. The SDK projection flattens recorded
`extra_body` options into the request, matching how the OpenAI client serializes
them. The final-hop recording uses the actual serialized request body. The
fingerprint excludes headers, query parameters, options outside this list,
`stream` and `stream_options`. LiteLLM can request a buffered Responses result
from the provider and deliver it to the SDK as a stream. The journal tracks
response delivery separately.

Existing version 1 inventories retain their narrower checks. When the original
final-hop file is available, pass it to `witness` again to run the version 2
comparison. Earlier gateway files retain only the original fingerprints.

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
Chat Completions, Responses and classification requests. It fingerprints them
in the order that complete request bodies reach the recorder. Known health probes are answered
locally and model discovery is allowed under the configured prefix.
An unprefixed provider request, another conversation's path, a WebSocket or an
unsupported scoped request makes the recording incomplete. The recorder writes
request fingerprints and sequence numbers without retaining headers or prompts.

Keep the receipt directory private and retain its route reservation through
shutdown. After the last request, stop the worker gracefully. A healthy nonempty
recording publishes `<conversation-uuid>.jsonl`. A crash, incomplete recording,
or zero observed requests leaves only the `.open` file and prevents reuse of
that reservation. Use independent evidence for a genuine zero-request census.

Pass the closed file to `witness --provider-census-recording` to check the
checkpoint and hash the exact file bytes. You can also export the recorder's
original file with `provider-census` and pass that JSON inventory to
`witness --expected-provider-requests`. This path reconstructs the original
recorder format from the fingerprints and checks that it matches the inventory's
source digest. Use the closed file directly if its bytes use a different JSONL
formatting. Both paths label the observation `gateway_ingress` and rely on
operator custody of the evidence.

The LiteLLM wrapper observes incoming bodies before gateway processing.
The forwarding Uvicorn test covers that boundary. Hosted LiteLLM and
customer-key final hops still need separately verified observation.
