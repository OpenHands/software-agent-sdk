"""Integration test for thinking-block prefix binding across LLMSummarizingCondenser.

Reproduces https://github.com/OpenHands/software-agent-sdk/issues/7457:
With Anthropic extended/adaptive thinking enabled, ``LLMSummarizingCondenser``
forgets earlier events and inserts a summary ahead of a kept tail of assistant
turns carrying signed ``thinking`` blocks. On prefix-bound Anthropic models
(e.g. Claude Opus/Sonnet 5.5), replaying those stale signatures causes a
deterministic 400 ``Invalid signature in thinking block ... bound to a different
conversation`` on the very next LLM call.

This test validates that:
1. ``LLMSummarizingCondenser`` triggers condensation while keeping a tail of
   signed thinking blocks.
2. The next LLM call after condensation succeeds without a 400 / error status.
3. Further tool-calling turns and a second condensation in the same
   conversation also succeed cleanly.
"""

from openhands.sdk import Tool
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import ActionEvent, Condensation
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.tool import register_tool
from openhands.tools.terminal import TerminalTool
from tests.integration.base import BaseIntegrationTest, SkipTest, TestResult


INSTRUCTION = """Using the terminal tool, run separate `echo step-N` commands
for N = 1 through 14.
Execute ONE `echo` command per tool call — do not combine commands in a loop
or script. After running all 14 echo commands, reply with "done"."""


class ThinkingBlockBindingCondenserTest(BaseIntegrationTest):
    """Verify LLMSummarizingCondenser + Anthropic thinking survives prefix binding."""

    INSTRUCTION: str = INSTRUCTION

    def __init__(self, *args, **kwargs):
        self.condensations: list[Condensation] = []
        self.error_events: list[ConversationErrorEvent] = []
        self.thinking_action_count: int = 0
        self.post_condensation_thinking_action_count: int = 0
        self.condensation_with_kept_tail_thinking: bool = False
        super().__init__(*args, **kwargs)

    @property
    def tools(self) -> list[Tool]:
        """Provide terminal tool for sequential echo calls."""
        register_tool("TerminalTool", TerminalTool)
        return [Tool(name="TerminalTool")]

    @property
    def condenser(self) -> LLMSummarizingCondenser:
        """Configure LLMSummarizingCondenser to trigger at least 2 condensations."""
        condenser_llm = self.create_llm_copy("test-condenser-llm")
        return LLMSummarizingCondenser(
            llm=condenser_llm,
            max_size=10,
            max_tokens=None,
            keep_first=2,
        )

    @property
    def max_iteration_per_run(self) -> int:
        return 40

    def setup(self) -> None:
        """Skip models that do not support Anthropic thinking blocks."""
        features = self.llm._model_features()
        has_thinking = features.thinking_mode in {"adaptive", "manual"} or bool(
            self.llm_config.get("extended_thinking")
        )
        if not has_thinking:
            raise SkipTest(
                f"Model {self.llm.model} does not use Anthropic thinking blocks "
                f"(thinking_mode={features.thinking_mode})"
            )

    def conversation_callback(self, event) -> None:
        super().conversation_callback(event)
        if isinstance(event, ActionEvent) and event.thinking_blocks:
            self.thinking_action_count += 1
            if self.condensations:
                self.post_condensation_thinking_action_count += 1
        elif isinstance(event, ConversationErrorEvent):
            self.error_events.append(event)
        elif isinstance(event, Condensation):
            self.condensations.append(event)
            # Check whether this condensation left any kept-tail action carrying
            # signed thinking blocks whose preceding prefix changed.
            view = self.conversation.state.view
            for view_event in view.events:
                if (
                    view_event.id in view.prefix_modified_event_ids
                    and isinstance(view_event, ActionEvent)
                    and view_event.thinking_blocks
                ):
                    self.condensation_with_kept_tail_thinking = True
                    break

    def run_instructions(self, conversation: LocalConversation) -> None:
        conversation.send_message(message=self.instruction_message)
        conversation.run()

    def verify_result(self) -> TestResult:
        reasons: list[str] = []

        if self.error_events:
            codes = [e.code for e in self.error_events]
            reasons.append(f"Conversation recorded error event(s): {codes}")

        status = self.conversation.state.execution_status
        if status != ConversationExecutionStatus.FINISHED:
            reasons.append(f"Expected FINISHED status, got {status}")

        if len(self.condensations) < 2:
            reasons.append(
                f"Expected at least 2 condensations, got {len(self.condensations)}"
            )

        if self.thinking_action_count == 0:
            reasons.append("Expected at least one ActionEvent with thinking_blocks")

        if self.post_condensation_thinking_action_count == 0:
            reasons.append(
                "Expected at least one post-condensation ActionEvent with "
                "thinking_blocks (thinking must remain active after condensation)"
            )

        if not self.condensation_with_kept_tail_thinking:
            reasons.append(
                "Condensation did not retain a kept-tail ActionEvent with "
                "thinking_blocks after a modified prefix"
            )

        if reasons:
            return TestResult(
                success=False,
                reason="; ".join(reasons),
            )

        return TestResult(
            success=True,
            reason=(
                f"Completed {len(self.condensations)} LLMSummarizingCondenser "
                f"condensations with {self.thinking_action_count} thinking action(s) "
                "and zero signature-binding errors."
            ),
        )
