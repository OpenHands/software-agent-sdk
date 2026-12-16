from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, cast

import pytest
from pydantic import PrivateAttr

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import Conversation
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import ObservationEvent
from openhands.sdk.llm import (
    ImageContent,
    LLMResponse,
    Message,
    MessageToolCall,
    TextContent,
    content_to_str,
)
from openhands.sdk.llm.streaming import TokenCallbackType
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import ToolDefinition
from openhands.sdk.tool.builtins.vision_inspect import (
    VISION_INSPECT_TOOL_NAME,
    VisionInspectAction,
    VisionInspectExecutor,
    VisionInspectObservation,
)


if TYPE_CHECKING:
    from openhands.sdk.llm.llm import LLMCallContext


class CapturingVisionLLM(TestLLM):
    __test__ = False
    _calls: list[list[Message]] = PrivateAttr(default_factory=list)

    @property
    def calls(self) -> list[list[Message]]:
        return self._calls

    def completion(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None = None,
        add_security_risk_prediction: bool = False,
        on_token: TokenCallbackType | None = None,
        call_context: "LLMCallContext | None" = None,
        **kwargs: Any,
    ) -> LLMResponse:
        self._calls.append(messages)
        return super().completion(
            messages=messages,
            tools=tools,
            add_security_risk_prediction=add_security_risk_prediction,
            on_token=on_token,
            call_context=call_context,
            **kwargs,
        )


def _run_vision_inspect(
    monkeypatch: pytest.MonkeyPatch,
    vision_reply: str,
    question: str = "What does this screenshot say?",
) -> tuple[VisionInspectObservation, list[list[Message]]]:
    monkeypatch.setattr(
        "openhands.sdk.agent.base.has_vision_profile_available", lambda: False
    )
    vision = cast(
        CapturingVisionLLM,
        CapturingVisionLLM.from_messages(
            [Message(role="assistant", content=[TextContent(text=vision_reply)])],
            model="gpt-4o",
            base_url="https://vision.example.test/",
        ),
    )
    parent = TestLLM.from_messages([], model="text-only-model", disable_vision=True)
    conversation = Conversation(agent=Agent(llm=parent, tools=[]))
    conversation._ensure_agent_ready()
    monkeypatch.setattr(
        LocalConversation,
        "get_or_create_profile_llm",
        lambda self, profile_name, usage_id: vision,
    )
    conversation.send_message(
        Message(
            role="user",
            content=[
                TextContent(text="Check this screenshot."),
                ImageContent(image_urls=["https://example.com/screenshot.png"]),
            ],
        )
    )
    try:
        observation = VisionInspectExecutor(["vision-profile"])(
            VisionInspectAction(image_index=0, question=question),
            conversation=cast(LocalConversation, conversation),
        )
    finally:
        conversation.close()
    return observation, vision.calls


def test_vision_inspect_separates_visible_text_and_interpretation(monkeypatch):
    vision_reply = (
        "Visible text:\n"
        "Upload complete\n\n"
        "Interpretation:\n"
        "This means the file is ready to use."
    )
    observation, calls = _run_vision_inspect(monkeypatch, vision_reply)

    assert not observation.is_error
    assert len(calls) == 1
    vision_messages = calls[0]
    assert vision_messages[0].role == "system"
    system_text = "".join(content_to_str(vision_messages[0].content)).lower()
    assert "visible text" in system_text
    assert "interpretation" in system_text
    assert "paraphrase" in system_text

    rendered = observation.visualize.plain
    assert "Inspected image with vision: image 0 via vision-profile" in rendered
    assert "Visible text:\nUpload complete" in rendered
    assert "Interpretation:\nThis means the file is ready to use." in rendered
    assert rendered.index("Visible text:") < rendered.index("Interpretation:")

    bold_labels = [
        rendered[span.start : span.end]
        for span in observation.visualize.spans
        if span.style == "bold"
    ]
    assert bold_labels == ["Visible text:\n", "Interpretation:\n"]

    llm_text = "".join(content_to_str(observation.to_llm_content))
    assert "Visible text:\nUpload complete" in llm_text
    assert "Interpretation:\nThis means the file is ready to use." in llm_text
    assert observation.text == llm_text


@pytest.mark.parametrize(
    "vision_reply",
    [
        "Interpretation:\nThe image shows a cat sitting on a windowsill.",
        "Visible text:\n\nInterpretation:\nThe image shows a cat sitting on a windowsill.",  # noqa: E501
        "Visible text: None\n\nInterpretation:\nThe image shows a cat sitting on a windowsill.",  # noqa: E501
        "The image shows a cat sitting on a windowsill.",
    ],
)
def test_vision_inspect_omits_visible_text_section_when_no_quoted_text(
    monkeypatch, vision_reply: str
):
    observation, _ = _run_vision_inspect(monkeypatch, vision_reply)

    assert not observation.is_error
    rendered = observation.visualize.plain
    llm_text = "".join(content_to_str(observation.to_llm_content))

    assert "Visible text" not in rendered
    assert "Visible text" not in llm_text
    assert "Paraphrased" not in rendered
    assert "Interpretation:\nThe image shows a cat sitting on a windowsill." in rendered
    assert "Interpretation:\nThe image shows a cat sitting on a windowsill." in llm_text


@pytest.mark.parametrize(
    "vision_reply",
    [
        (
            "Paraphrased image text:\n"
            "Blurred banner appearing to say the upload succeeded.\n\n"
            "Interpretation:\n"
            "The operation likely finished."
        ),
        (
            "Visible text (paraphrased):\n"
            "Blurred banner appearing to say the upload succeeded.\n\n"
            "Interpretation:\n"
            "The operation likely finished."
        ),
    ],
)
def test_vision_inspect_marks_paraphrased_passage_separately(
    monkeypatch, vision_reply: str
):
    observation, _ = _run_vision_inspect(monkeypatch, vision_reply)

    assert not observation.is_error
    rendered = observation.visualize.plain
    llm_text = "".join(content_to_str(observation.to_llm_content))

    assert "Visible text:" not in rendered
    assert "Visible text:" not in llm_text
    assert (
        "Paraphrased image text:\nBlurred banner appearing to say the upload succeeded."
        in rendered
    )
    assert (
        "Paraphrased image text:\nBlurred banner appearing to say the upload succeeded."
        in llm_text
    )
    assert "Interpretation:\nThe operation likely finished." in rendered


def test_vision_inspect_renders_visible_paraphrased_and_interpretation_together(
    monkeypatch,
):
    vision_reply = (
        "Visible text:\n"
        "Settings\n\n"
        "Paraphrased image text:\n"
        "A small blurry caption mentioning automatic sync.\n\n"
        "Interpretation:\n"
        "This is the application's settings screen."
    )
    observation, _ = _run_vision_inspect(monkeypatch, vision_reply)

    rendered = observation.visualize.plain
    assert rendered.index("Visible text:") < rendered.index("Paraphrased image text:")
    assert rendered.index("Paraphrased image text:") < rendered.index("Interpretation:")


def test_vision_inspect_error_observation_keeps_current_rendering():
    error_obs = VisionInspectObservation.from_text(
        text="Image index 5 is out of range.",
        is_error=True,
        image_index=5,
        question="What is shown?",
        profile_name="vision-profile",
    )
    rendered = error_obs.visualize.plain
    assert rendered == "Failed to inspect image: image 5 via vision-profile"
    assert "Visible text" not in rendered
    assert "Paraphrased" not in rendered
    assert "Interpretation" not in rendered

    error_with_answer = VisionInspectObservation.from_text(
        text="Model failed.",
        is_error=True,
        image_index=0,
        question="What is shown?",
        answer="Visible text:\nfoo\n\nInterpretation:\nbar",
    )
    rendered_with_answer = error_with_answer.visualize.plain
    assert rendered_with_answer == (
        "Failed to inspect image: image 0\nVisible text:\nfoo\n\nInterpretation:\nbar"
    )
    # No bold section heading spans should be applied to error observations.
    assert [
        span.style for span in error_with_answer.visualize.spans if span.style == "bold"
    ] == []


def test_vision_inspect_observation_event_serialization_round_trip(monkeypatch):
    vision_reply = (
        "Visible text:\nUpload complete\n\nInterpretation:\nThe file is ready to use."
    )
    observation, _ = _run_vision_inspect(monkeypatch, vision_reply)
    event = ObservationEvent(
        source="environment",
        tool_name=VISION_INSPECT_TOOL_NAME,
        tool_call_id="call_vision_1",
        action_id="action_vision_1",
        observation=observation,
    )

    serialized = event.model_dump_json()
    restored = ObservationEvent.model_validate_json(serialized)
    restored_obs = cast(VisionInspectObservation, restored.observation)

    assert set(VisionInspectObservation.model_fields.keys()) == {
        "content",
        "is_error",
        "image_index",
        "question",
        "profile_name",
        "model",
        "base_url",
        "answer",
    }
    assert restored_obs.content == observation.content
    assert restored_obs.to_llm_content == observation.to_llm_content
    assert restored_obs.answer == observation.answer
    assert restored_obs.visualize.plain == observation.visualize.plain
    assert "Visible text:\nUpload complete" in restored.visualize.plain
    assert "Interpretation:\nThe file is ready to use." in restored.visualize.plain

    # Legacy serialized VisionInspectObservation with unlabeled plain answer loads
    # cleanly and renders without inventing a Visible text section.
    legacy_event = ObservationEvent(
        source="environment",
        tool_name=VISION_INSPECT_TOOL_NAME,
        tool_call_id="call_vision_legacy",
        action_id="action_vision_legacy",
        observation=VisionInspectObservation.from_text(
            text="It shows a cat.",
            image_index=0,
            question="What is shown?",
            profile_name="vision-profile",
            answer="It shows a cat.",
        ),
    )
    restored_legacy = ObservationEvent.model_validate_json(
        legacy_event.model_dump_json()
    )
    assert "Visible text" not in restored_legacy.visualize.plain
    assert "Interpretation:\nIt shows a cat." in restored_legacy.visualize.plain


def test_vision_inspect_end_to_end_conversation_delivers_labeled_tool_result(
    monkeypatch,
):
    monkeypatch.setattr(
        "openhands.sdk.agent.base.has_vision_profile_available", lambda: True
    )
    monkeypatch.setattr(
        "openhands.sdk.tool.builtins.vision_inspect._candidate_vision_profiles",
        lambda: ["vision-profile"],
    )
    parent = cast(
        CapturingVisionLLM,
        CapturingVisionLLM.from_messages(
            [
                Message(
                    role="assistant",
                    content=[TextContent(text="I will inspect the screenshot.")],
                    tool_calls=[
                        MessageToolCall(
                            id="call_vision_e2e",
                            name=VISION_INSPECT_TOOL_NAME,
                            arguments=(
                                '{"image_index": 0, "question": "What does it show?"}'
                            ),
                            origin="completion",
                        )
                    ],
                ),
                Message(
                    role="assistant",
                    content=[TextContent(text="The upload finished.")],
                ),
            ],
            model="text-only-model",
            disable_vision=True,
        ),
    )
    vision = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[
                    TextContent(
                        text=(
                            "Visible text:\nUpload complete\n\n"
                            "Interpretation:\nThe file is ready to use."
                        )
                    )
                ],
            )
        ],
        model="gpt-4o",
    )
    monkeypatch.setattr(
        LocalConversation,
        "get_or_create_profile_llm",
        lambda self, profile_name, usage_id: vision,
    )

    conversation = Conversation(agent=Agent(llm=parent, tools=[]))
    try:
        conversation.send_message(
            Message(
                role="user",
                content=[
                    TextContent(text="Is the upload done?"),
                    ImageContent(image_urls=["https://example.com/upload.png"]),
                ],
            )
        )
        conversation.run()

        assert (
            conversation.state.execution_status == ConversationExecutionStatus.FINISHED
        )
        assert len(parent.calls) == 2
        tool_messages = [m for m in parent.calls[1] if m.role == "tool"]
        assert len(tool_messages) == 1
        tool_text = "".join(content_to_str(tool_messages[0].content))
        assert "Visible text:\nUpload complete" in tool_text
        assert "Interpretation:\nThe file is ready to use." in tool_text

        obs_events = [
            e
            for e in conversation.state.events
            if isinstance(e, ObservationEvent)
            and e.tool_name == VISION_INSPECT_TOOL_NAME
        ]
        assert len(obs_events) == 1
        assert "Visible text:\nUpload complete" in obs_events[0].visualize.plain
        assert (
            "Interpretation:\nThe file is ready to use."
            in obs_events[0].visualize.plain
        )
    finally:
        conversation.close()


def test_vision_inspect_handles_formatting_edge_cases(monkeypatch):
    # Markdown/case headings, indented multiline visible text, and colon-bearing body
    # lines that start with "Interpretation of ..." must not break section parsing.
    vision_reply = (
        "**VISIBLE TEXT:**\n"
        "def upload():\n"
        "    return 'ok'\n"
        "Interpretation of results: Pending\n\n"
        "## interpretation\n"
        "Shows a Python function and a status line."
    )
    observation, _ = _run_vision_inspect(monkeypatch, vision_reply)
    rendered = observation.visualize.plain

    assert (
        "Visible text:\n"
        "def upload():\n"
        "    return 'ok'\n"
        "Interpretation of results: Pending"
    ) in rendered
    assert "Interpretation:\nShows a Python function and a status line." in rendered

    # Quoted literal "None" in visible text must not be stripped as an empty sentinel.
    quoted_none_obs, _ = _run_vision_inspect(
        monkeypatch,
        'Visible text: "None"\n\nInterpretation: The dropdown is set to None.',
    )
    assert 'Visible text:\n"None"' in quoted_none_obs.visualize.plain

    # Whitespace-only vision answer must produce an error observation, not empty blocks.
    blank_obs, _ = _run_vision_inspect(monkeypatch, "   \n  ")
    assert blank_obs.is_error
    assert "Visible text" not in blank_obs.visualize.plain
    assert "Interpretation" not in blank_obs.visualize.plain

    # Preamble before a heading and repeated headings are preserved without loss.
    preamble_obs, _ = _run_vision_inspect(
        monkeypatch,
        (
            "Confirmation dialog.\n"
            "Visible text : Upload complete\n"
            "Visible text: OK\n"
            "Interpretation: Ready to proceed."
        ),
    )
    preamble_rendered = preamble_obs.visualize.plain
    assert "Visible text:\nUpload complete\nOK" in preamble_rendered
    assert (
        "Interpretation:\nConfirmation dialog.\n\nReady to proceed."
        in preamble_rendered
    )

    # Bulleted empty-text placeholders are omitted, while quoted bullet items stay.
    bullet_none_obs, _ = _run_vision_inspect(
        monkeypatch,
        "Visible text:\n- None\n\nInterpretation:\nA plain blue sky.",
    )
    assert not bullet_none_obs.is_error
    assert "Visible text" not in bullet_none_obs.visualize.plain
    assert "Interpretation:\nA plain blue sky." in bullet_none_obs.visualize.plain

    bullet_quoted_obs, _ = _run_vision_inspect(
        monkeypatch,
        'Visible text:\n- "None"\n\nInterpretation:\nA dropdown option.',
    )
    assert 'Visible text:\n- "None"' in bullet_quoted_obs.visualize.plain

    # Numbered headings parse identically to plain headings.
    numbered_obs, _ = _run_vision_inspect(
        monkeypatch,
        "1. Visible text: Upload complete\n2. Interpretation: Ready to use.",
    )
    assert "Visible text:\nUpload complete" in numbered_obs.visualize.plain
    assert "Interpretation:\nReady to use." in numbered_obs.visualize.plain

    # Heading-only empty reply still produces an error observation.
    heading_only_obs, _ = _run_vision_inspect(monkeypatch, "Visible text:\n   ")
    assert heading_only_obs.is_error
    assert "Visible text" not in heading_only_obs.visualize.plain
    assert "Interpretation" not in heading_only_obs.visualize.plain


@pytest.mark.parametrize(
    ("vision_reply", "expected_body"),
    [
        ("Visible text: No readable text.", "No readable text."),
        ("Visible text: None", "None"),
        ("Visible text: N/A\nParaphrased image text: None", "N/A\nNone"),
    ],
)
def test_vision_inspect_preserves_placeholder_only_reply_as_interpretation(
    monkeypatch, vision_reply: str, expected_body: str
):
    observation, _ = _run_vision_inspect(monkeypatch, vision_reply)

    assert not observation.is_error
    rendered = observation.visualize.plain
    llm_text = "".join(content_to_str(observation.to_llm_content))

    assert "Visible text" not in rendered
    assert "Visible text" not in llm_text
    assert "Paraphrased" not in rendered
    assert "Paraphrased" not in llm_text
    assert f"Interpretation:\n{expected_body}" in rendered
    assert f"Interpretation:\n{expected_body}" in llm_text


@pytest.mark.parametrize(
    ("vision_reply", "expected_visible", "expected_interpretation"),
    [
        (
            "Visible text: :8080\nInterpretation: The server listens on port 8080.",
            ":8080",
            "The server listens on port 8080.",
        ),
        (
            "Visible text: Upload complete\nInterpretation: :8080 is bound.",
            "Upload complete",
            ":8080 is bound.",
        ),
        (
            "**Visible text:** :wq\n**Interpretation:** Vim is quitting and saving.",
            ":wq",
            "Vim is quitting and saving.",
        ),
        (
            "**Visible text**: :root { --fg: #000; }\n"
            "**Interpretation**: CSS custom property declaration.",
            ":root { --fg: #000; }",
            "CSS custom property declaration.",
        ),
        (
            "Visible text: ::1\nInterpretation: IPv6 loopback address.",
            "::1",
            "IPv6 loopback address.",
        ),
        (
            "Visible text:__init__.py\nInterpretation: Python package initializer.",
            "__init__.py",
            "Python package initializer.",
        ),
        (
            "Visible text:**Upload complete**\nInterpretation: Bold status message.",
            "**Upload complete**",
            "Bold status message.",
        ),
        (
            "**Visible text:**__init__.py\n**Interpretation**:__main__.py",
            "__init__.py",
            "__main__.py",
        ),
    ],
)
def test_vision_inspect_preserves_inline_colon_and_emphasis_bodies(
    monkeypatch,
    vision_reply: str,
    expected_visible: str,
    expected_interpretation: str,
):
    observation, _ = _run_vision_inspect(monkeypatch, vision_reply)

    assert not observation.is_error
    rendered = observation.visualize.plain
    llm_text = "".join(content_to_str(observation.to_llm_content))

    expected_visible_block = f"Visible text:\n{expected_visible}"
    expected_interp_block = f"Interpretation:\n{expected_interpretation}"
    assert expected_visible_block in rendered
    assert expected_interp_block in rendered
    assert rendered.index("Visible text:") < rendered.index("Interpretation:")
    assert expected_visible_block in llm_text
    assert expected_interp_block in llm_text


@pytest.mark.parametrize(
    "malformed_reply",
    [
        "*Visible text:** Upload complete",
        "**Visible text:* Upload complete",
        "*Visible text**: Upload complete",
        "**Interpretation** of results: Pending",
    ],
)
def test_vision_inspect_ignores_mismatched_emphasis_headings(
    monkeypatch, malformed_reply: str
):
    observation, _ = _run_vision_inspect(monkeypatch, malformed_reply)

    assert not observation.is_error
    rendered = observation.visualize.plain
    llm_text = "".join(content_to_str(observation.to_llm_content))
    assert "Visible text:\n" not in rendered
    assert f"Interpretation:\n{malformed_reply}" in rendered
    assert llm_text == f"Interpretation:\n{malformed_reply}"
