# Condenser

The condenser is one of the systems used by OpenHands to manage the context window.

At regular intervals, or when requested by the agent or a user, the context window is condensed by replacing the first half of all events with a single summary event. This strategy performs well in benchmarks and strikes a balance between:
1. **Per-completion cost**: by regularly condensing, the context window stays bounded and completions use less tokens.
2. **Cache optimization**: condensation destroys the prompt cache, but doing so regularly keeps the cost of rebuilding the prompt cache low.
3. **Early context**: events are summarized, and summaries are also summarized in future condensations, so important information stays in the context.
4. **Recent context**: the back half of the context is untouched, so the agent has an easy time continuing the current task.

The primary condensation strategy is implemented in the [LLM summarizing condenser](llm_summarizing_condenser.py). The remaining condensation infrastructure is used to facilitate rapid condenser prototyping and specialized downstream use cases.

## Event-Based Condensations and the View

The conversation is an important source of state for the agent, and at the heart is an append-only event log. Events capture almost every non-environment state change, and the agent takes events from this log that subclass [`LLMConvertibleEvent`](../../event/base.py) and converts them to messages that can be sent to completion endpoints.

The fact that the event log is append-only means that, even if we lose the environment the agent ran in, we have an almost perfect record of what transpired. Incredible for debugging and for enabling broader agent uses. But this poses a slight problem for the condensation system: how can we forget events from an append-only log?

Since we can only add data to an append-only structure, we mark condensations with a special [`Condensation`](../../event/condenser.py) event. These are similar to _tombstones_ in Apache systems like Cassandra and Kafka, and contain information about how to apply a condensation. The precise semantics are captured in the [`Condensation.apply`](../../event/condenser.py) method, which converts a list of `LLMConvertibleEvent` objects by forgetting marked events and inserting summaries.

Of course, now the agent cannot just grab all instances of `LLMConvertibleEvent` when communicating with the LLM. To capture "all events currently relevant to the LLM" we use the [`View`](../view/view.py) class, which does the work of applying condensation events as they come in. Views also maintain some metadata that ensures condensers don't accidentally forget critical events or insert summaries where they shouldn't.

## Letting an agent shorten the last tool result

Enable the optional built-in with `Agent(llm=llm, include_default_tools=["FinishTool", "PruneLastResultTool"])`. Keep any other tools your task needs in the agent configuration.

When a search returns mostly build artifacts, the agent can call `prune_last_result(summary="Only src/app.py:42 matched outside target/")` alongside its next action. Only the last result of the preceding tool batch is eligible. A new user message closes this opportunity. The tool rejects errors, incomplete results, non-text output, and replacements that would not shorten the displayed text. The agent should keep results it still needs verbatim.

The next request keeps the original tool call and its matching result ID. Its result body becomes `[pruned] <summary>`. The event log retains the full output and an `ObservationPrunedEvent` recording the target and summary. This event leaves pending condensation requests and the global condenser thresholds unchanged.

## Triggering Condensation

Condensation is triggered in two main cases:
1. A resource limit is reached ([`max_tokens` or `max_size`](llm_summarizing_condenser.py)) in the current view, or
2. An explicit condensation request is made.

The condensation requests can be made by a user (see [`Conversation.condense`](../../conversation/base.py)) or by the agent. Agents will request a condensation when they detect issues with the context window. These issues vary by model and provider -- we do our best to capture as many cases as possible in [`is_context_window_exceeded`](../../llm/exceptions/classifier.py).

## Handling Failure

Condensation is not always possible. The LLM expects a certain structure to the messages (see the [view properties](../view/properties/) and the [API compliance tests](../../../../../tests/integration/tests/)), and sometimes the default condensation strategy will necessarily violate that structure.

When that happens, the condenser has to determine if condensation is _needed_ right now or if we're just trying to maintain our upper bound on the size of the context. In the latter situation the condenser just returns the view uncondensed. Since the resource limit condensation trigger is still satisfied, the condenser will just try again the next time the agent takes a step. These condensation triggers are "soft".

If condensation is explicitly requested, the conversation is often in a state that cannot proceed without condensation (e.g., context window exceptions). Skipping and trying on the next step is not an option: there won't _be_ a next step. These are "hard" condensation triggers, and when our balanced condensation isn't an option we forget-and-summarize the entire view in a hard context reset (see [`LLMSummarizingCondenser.hard_context_reset`](llm_summarizing_condenser.py) for an implementation).
