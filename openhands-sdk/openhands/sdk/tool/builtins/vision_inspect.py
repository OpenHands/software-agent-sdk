import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, ClassVar, Self

from pydantic import Field
from rich.text import Text

from openhands.sdk.llm import ImageContent, Message, TextContent
from openhands.sdk.llm.llm import LLM
from openhands.sdk.llm.llm_profile_store import LLMProfileStore
from openhands.sdk.tool.tool import (
    Action,
    Observation,
    ToolAnnotations,
    ToolDefinition,
    ToolExecutor,
)


if TYPE_CHECKING:
    from openhands.sdk.conversation.impl.local_conversation import LocalConversation
    from openhands.sdk.conversation.state import ConversationState


VISION_INSPECT_TOOL_NAME = "inspect_image_with_vision"
VISION_PROFILE_USAGE_PREFIX = "vision-profile"

_VISIBLE_TEXT_LABEL = "Visible text"
_PARAPHRASED_TEXT_LABEL = "Paraphrased image text"
_INTERPRETATION_LABEL = "Interpretation"

_SECTION_ORDER: tuple[str, ...] = (
    _VISIBLE_TEXT_LABEL,
    _PARAPHRASED_TEXT_LABEL,
    _INTERPRETATION_LABEL,
)

_SECTION_ALIASES: dict[str, str] = {
    "visible text": _VISIBLE_TEXT_LABEL,
    "paraphrased image text": _PARAPHRASED_TEXT_LABEL,
    "paraphrased visible text": _PARAPHRASED_TEXT_LABEL,
    "visible text (paraphrased)": _PARAPHRASED_TEXT_LABEL,
    "paraphrased text": _PARAPHRASED_TEXT_LABEL,
    "paraphrased": _PARAPHRASED_TEXT_LABEL,
    "interpretation": _INTERPRETATION_LABEL,
}

_EMPTY_TEXT_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "none",
        "(none)",
        "n/a",
        "none visible",
        "no visible text",
        "no text",
        "no text visible",
        "no readable text",
        "no text in image",
        "no text in the image",
    }
)

_SECTION_LABEL_PATTERN = "|".join(
    re.escape(alias) for alias in sorted(_SECTION_ALIASES, key=len, reverse=True)
)

_HEADING_PREFIX_PATTERN = r"^\s*(?P<prefix>#{1,6}\s+|(?:[-*]|\d+\.)\s+)?"

_EMPHASIZED_SECTION_HEADING_RE = re.compile(
    _HEADING_PREFIX_PATTERN
    + r"(?P<open>\*{1,2}|_{1,2})"
    + rf"(?P<label>{_SECTION_LABEL_PATTERN})"
    + r"(?:"
    + r"\s*(?P<colon_in>:)(?P=open)"
    + r"|(?P=open)(?:\s*(?P<colon_out>:))?"
    + r")"
    + r"(?P<rest>.*)$",
    re.IGNORECASE,
)

_PLAIN_SECTION_HEADING_RE = re.compile(
    _HEADING_PREFIX_PATTERN
    + rf"(?P<label>{_SECTION_LABEL_PATTERN})"
    + r"(?:\s*(?P<colon>:))?"
    + r"(?P<rest>.*)$",
    re.IGNORECASE,
)

_VISION_SYSTEM_PROMPT = (
    "Answer the user's question about the attached image using concise plain text "
    "with labeled sections that separate text read from the image from your own "
    "commentary:\n"
    f"- {_VISIBLE_TEXT_LABEL}: Quote only text that is clearly readable in the "
    "image. Omit this section completely if there is no clearly readable text to "
    "quote.\n"
    f"- {_PARAPHRASED_TEXT_LABEL}: Summarize or note any blurry, partially "
    "obscured, or hard-to-read image text as a paraphrase rather than an exact "
    "transcription. Omit this section completely if there is none.\n"
    f"- {_INTERPRETATION_LABEL}: Provide your description, answer, and conclusions "
    "about the image."
)


def _match_section_heading(line: str) -> tuple[str, str] | None:
    if (match := _EMPHASIZED_SECTION_HEADING_RE.match(line)) is not None:
        raw_rest = match.group("rest")
        if match.group("colon_in") and raw_rest.startswith(match.group("open")[0]):
            return None
        has_colon = bool(match.group("colon_in") or match.group("colon_out"))
        rest = raw_rest.strip()
        if not has_colon and rest:
            return None
        return _SECTION_ALIASES[match.group("label").lower()], rest

    match = _PLAIN_SECTION_HEADING_RE.match(line)
    if match is None:
        return None
    rest = match.group("rest").strip()
    if not match.group("colon"):
        prefix = match.group("prefix") or ""
        if rest or not prefix.lstrip().startswith("#"):
            return None
    return _SECTION_ALIASES[match.group("label").lower()], rest


def _trim_blank_lines(lines: Sequence[str]) -> str:
    start = 0
    end = len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return "\n".join(lines[start:end])


def _is_empty_image_text(body: str) -> bool:
    cleaned = re.sub(r"^[-*]\s+", "", body.strip())
    normalized = " ".join(cleaned.lower().rstrip(".").split())
    return not normalized or normalized in _EMPTY_TEXT_PLACEHOLDERS


def _parse_vision_answer(answer: str) -> list[tuple[str, str]]:
    normalized = answer.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.strip():
        return []

    buckets: dict[str, list[str]] = {label: [] for label in _SECTION_ORDER}
    current_label: str | None = None
    matched_heading = False
    preamble: list[str] = []

    for line in normalized.split("\n"):
        heading = _match_section_heading(line)
        if heading is not None:
            matched_heading = True
            current_label, inline_text = heading
            if inline_text:
                buckets[current_label].append(inline_text)
            continue
        if current_label is None:
            preamble.append(line)
        else:
            buckets[current_label].append(line)

    if not matched_heading:
        return [(_INTERPRETATION_LABEL, _trim_blank_lines(normalized.split("\n")))]

    preamble_text = _trim_blank_lines(preamble)
    if preamble_text:
        existing_interp = _trim_blank_lines(buckets[_INTERPRETATION_LABEL])
        buckets[_INTERPRETATION_LABEL] = (
            [preamble_text, "", existing_interp] if existing_interp else [preamble_text]
        )

    sections: list[tuple[str, str]] = []
    fallback_bodies: list[str] = []
    for label in _SECTION_ORDER:
        body = _trim_blank_lines(buckets[label])
        if not body:
            continue
        if label != _INTERPRETATION_LABEL and _is_empty_image_text(body):
            fallback_bodies.append(body)
            continue
        sections.append((label, body))
    if not sections and fallback_bodies:
        return [(_INTERPRETATION_LABEL, "\n".join(fallback_bodies))]
    return sections


def _format_vision_answer(answer: str) -> str:
    sections = _parse_vision_answer(answer)
    return "\n\n".join(f"{label}:\n{body}" for label, body in sections)


class VisionInspectAction(Action):
    """Action for asking a vision model about an attached image."""

    image_index: int = Field(
        ge=0,
        description=(
            "Zero-based index of the image to inspect. Images are numbered in "
            "conversation order across user messages and tool observations, "
            "matching the references in the rewritten messages."
        ),
    )
    question: str = Field(
        min_length=1,
        description="Question to ask the vision model about the selected image.",
    )
    profile_name: str | None = Field(
        default=None,
        description=(
            "Optional saved vision-capable LLM profile name. If omitted, the first "
            "available vision profile listed in the tool description is used."
        ),
    )

    @property
    def visualize(self) -> Text:
        content = Text()
        content.append("Inspect image with vision: ", style="bold magenta")
        content.append(f"image {self.image_index}")
        if self.profile_name:
            content.append(f" via {self.profile_name}")
        content.append("\nQuestion: ", style="bold")
        content.append(self.question)
        return content


class VisionInspectObservation(Observation):
    """Observation returned after a vision model inspects an image."""

    image_index: int = Field(description="Image index that was inspected.")
    question: str = Field(description="Question asked of the vision model.")
    profile_name: str | None = Field(
        default=None, description="Vision-capable profile used for inspection."
    )
    model: str | None = Field(
        default=None, description="Vision-capable model used for inspection."
    )
    base_url: str | None = Field(
        default=None, description="Vision-capable LLM endpoint used for inspection."
    )
    answer: str | None = Field(
        default=None, description="Text answer returned by the vision model."
    )

    @property
    def visualize(self) -> Text:
        content = Text()
        if self.is_error:
            content.append("Failed to inspect image", style="bold red")
            content.append(f": image {self.image_index}")
            if self.profile_name:
                content.append(f" via {self.profile_name}")
            if self.answer:
                content.append("\n")
                content.append(self.answer)
            return content

        content.append("Inspected image with vision", style="bold green")
        content.append(f": image {self.image_index}")
        if self.profile_name:
            content.append(f" via {self.profile_name}")
        if self.answer:
            for idx, (label, body) in enumerate(_parse_vision_answer(self.answer)):
                content.append("\n\n" if idx > 0 else "\n")
                content.append(f"{label}:\n", style="bold")
                content.append(body)
        return content


def _candidate_vision_profiles() -> list[str]:
    """Return saved profile names that appear to support vision."""
    profiles: list[str] = []
    # Only the model's capabilities are read here, never its key; the tool
    # loads the chosen profile through the conversation's cipher-bound store.
    store = LLMProfileStore(cipher=None)
    for summary in store.list_summaries():
        name = summary.get("name")
        model = summary.get("model")
        if not isinstance(name, str) or not isinstance(model, str):
            continue
        try:
            llm = LLM(model=model, base_url=summary.get("base_url"))
        except Exception:
            continue
        if llm.vision_is_active():
            profiles.append(name)
            continue
        try:
            llm = store.load(name)
        except Exception:
            continue
        if llm.vision_is_active():
            profiles.append(name)
    return sorted(profiles)


def has_vision_profile_available() -> bool:
    """Return True when at least one saved profile appears vision-capable."""
    return bool(_candidate_vision_profiles())


def _format_profiles(profile_names: Sequence[str]) -> str:
    if not profile_names:
        return "- No saved vision-capable LLM profiles are currently available."
    return "\n".join(f"- {name}" for name in profile_names)


def _conversation_image_urls(conversation: "LocalConversation") -> list[str]:
    """All image URLs in conversation order.

    Covers user messages and tool observations (e.g. browser screenshots),
    matching the numbering ``image_index`` refers to: the agent rewrites
    every image-bearing message, not just the latest user message.
    """
    from openhands.sdk.event import MessageEvent, ObservationEvent

    urls: list[str] = []
    for event in conversation.state.events:
        if isinstance(event, MessageEvent):
            contents: Sequence[object] = event.llm_message.content
        elif isinstance(event, ObservationEvent):
            contents = event.observation.to_llm_content
        else:
            continue
        for content in contents:
            if isinstance(content, ImageContent):
                urls.extend(content.image_urls)
    return urls


# Backwards-compatible alias for the pre-generalization helper.
_latest_user_image_urls = _conversation_image_urls


class VisionInspectExecutor(ToolExecutor):
    def __init__(self, profile_names: Sequence[str]) -> None:
        self._profile_names = tuple(profile_names)

    def __call__(
        self,
        action: VisionInspectAction,
        conversation: "LocalConversation | None" = None,
    ) -> VisionInspectObservation:
        if conversation is None:
            return VisionInspectObservation.from_text(
                text="Cannot inspect images without an active conversation.",
                is_error=True,
                image_index=action.image_index,
                question=action.question,
                profile_name=action.profile_name,
            )

        profile_name = action.profile_name or (
            self._profile_names[0] if self._profile_names else None
        )
        if profile_name is None:
            return VisionInspectObservation.from_text(
                text="No vision-capable LLM profile is available.",
                is_error=True,
                image_index=action.image_index,
                question=action.question,
            )
        if profile_name not in self._profile_names:
            return VisionInspectObservation.from_text(
                text=(
                    f"Profile '{profile_name}' is not listed as a vision-capable "
                    "profile for this conversation."
                ),
                is_error=True,
                image_index=action.image_index,
                question=action.question,
                profile_name=profile_name,
            )

        image_urls = _conversation_image_urls(conversation)
        if action.image_index >= len(image_urls):
            return VisionInspectObservation.from_text(
                text=(
                    f"Image index {action.image_index} is out of range. "
                    f"The conversation has {len(image_urls)} image(s)."
                ),
                is_error=True,
                image_index=action.image_index,
                question=action.question,
                profile_name=profile_name,
            )

        try:
            vision_llm = conversation.get_or_create_profile_llm(
                profile_name=profile_name,
                usage_id=f"{VISION_PROFILE_USAGE_PREFIX}:{profile_name}",
            )
        except Exception as exc:
            return VisionInspectObservation.from_text(
                text=(
                    f"Failed to load vision profile '{profile_name}': "
                    f"{type(exc).__name__}: {exc}"
                ),
                is_error=True,
                image_index=action.image_index,
                question=action.question,
                profile_name=profile_name,
            )

        if not vision_llm.vision_is_active():
            return VisionInspectObservation.from_text(
                text=(
                    f"Profile '{profile_name}' loaded model '{vision_llm.model}', "
                    "which does not currently support vision."
                ),
                is_error=True,
                image_index=action.image_index,
                question=action.question,
                profile_name=profile_name,
                model=vision_llm.model,
            )

        messages = [
            Message(
                role="system",
                content=[TextContent(text=_VISION_SYSTEM_PROMPT)],
            ),
            Message(
                role="user",
                content=[
                    TextContent(text=action.question),
                    ImageContent(image_urls=[image_urls[action.image_index]]),
                ],
            ),
        ]
        response = vision_llm.generate(messages=messages, store=False)
        answer = next(
            (
                content.text
                for content in response.message.content
                if isinstance(content, TextContent)
            ),
            "",
        )
        formatted_answer = _format_vision_answer(answer)
        if not formatted_answer:
            return VisionInspectObservation.from_text(
                text="The vision model returned no text answer.",
                is_error=True,
                image_index=action.image_index,
                question=action.question,
                profile_name=profile_name,
                model=vision_llm.model,
                base_url=vision_llm.base_url,
            )

        return VisionInspectObservation.from_text(
            text=formatted_answer,
            image_index=action.image_index,
            question=action.question,
            profile_name=profile_name,
            model=vision_llm.model,
            base_url=vision_llm.base_url,
            answer=answer,
        )


_DESCRIPTION_TEMPLATE = (
    "Ask a saved vision-capable LLM profile to inspect an image from the latest "
    "user message and return a text answer.\n\n"
    "Use this when the current model cannot understand images, the latest user "
    "message includes an image, and visual details are needed to answer. The "
    "current model should pass the image_index shown in the user message and a "
    "specific question for the vision model. The cost of this vision model call "
    "is tracked in the same conversation stats.\n\n"
    "Available vision-capable profiles:\n"
    "{profiles}"
)


class VisionInspectTool(ToolDefinition[VisionInspectAction, VisionInspectObservation]):
    """Tool for one-off image inspection through a saved vision profile."""

    user_selectable: ClassVar[bool] = False

    name: ClassVar[str] = VISION_INSPECT_TOOL_NAME

    @classmethod
    def create(
        cls,
        conv_state: "ConversationState | None" = None,  # noqa: ARG003
        **params,
    ) -> Sequence[Self]:
        if params:
            raise ValueError("VisionInspectTool doesn't accept parameters")

        profile_names = _candidate_vision_profiles()
        if not profile_names:
            return []

        return [
            cls(
                description=_DESCRIPTION_TEMPLATE.format(
                    profiles=_format_profiles(profile_names)
                ),
                action_type=VisionInspectAction,
                observation_type=VisionInspectObservation,
                executor=VisionInspectExecutor(profile_names),
                annotations=ToolAnnotations(
                    readOnlyHint=True,
                    destructiveHint=False,
                    idempotentHint=True,
                    openWorldHint=True,
                ),
            )
        ]
