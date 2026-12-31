"""What can ask the user for input, and the shape of the user's answer.

One request shape covers every way a conversation can wait on the user: an
agent's ``ask_user`` question, a ``request_secret`` card, an MCP server's
elicitation, an ACP agent's elicitation. Clients render one card from it.

The shape is MCP elicitation's (spec 2026-07-28, ``client/elicitation``):

- a **form request**: a message and a flat form of primitive fields, or
- a **URL request**: a message and a link the user opens outside the client,

answered with ``accept`` (and, for a form, its content), ``decline`` or
``cancel``. Field schemas serialize to the JSON Schema subset MCP allows, so an
MCP server's ``requestedSchema`` parses into these models as it is.

Four additions go beyond MCP, each marked *Extension* where it is defined:

- :attr:`Option.description`: one sentence on what picking the option does;
- :attr:`ChoiceInput.recommended`: the option the asker recommends, which is
  not the same as a pre-filled ``default``;
- :class:`TextInput.multiline`: a hint to show a text area;
- :class:`SecretInput`: a value the client stores as a secret and never sends
  back; the answer carries only the name it was stored under.

An MCP server never receives these: OpenHands is the MCP *client*, so schemas
only come in from servers, and an MCP schema is a subset of this one.
"""

from collections.abc import Mapping
from typing import Annotated, Any, ClassVar, Final, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    model_validator,
)


class _Model(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, populate_by_name=True, serialize_by_alias=True
    )


# ── Options ──────────────────────────────────────────────────────────────────


class Option(_Model):
    """One choice of a :class:`ChoiceInput` or :class:`MultiChoiceInput`.

    MCP spells a titled option ``{"const": ..., "title": ...}``.
    """

    const: str = Field(description="The value sent back when it is picked.")
    title: str = Field(description="What the user sees.")
    description: str | None = Field(
        default=None,
        description=(
            "Extension: one sentence on what happens if it is picked. JSON "
            "Schema allows it on a oneOf entry; MCP's subset leaves it out."
        ),
    )


def _options_from_enum(data: Any, key: str) -> Any:
    """Read MCP's untitled spelling, ``{"enum": [...]}``, as titled options."""
    if isinstance(data, dict) and "enum" in data and key not in data:
        data = dict(data)
        data[key] = [{"const": v, "title": v} for v in data.pop("enum")]
    return data


def _check_unique(options: list[Option]) -> None:
    values = [o.const for o in options]
    if len(set(values)) != len(values):
        raise ValueError(f"Option values must be unique, got {values}")


# ── Fields ───────────────────────────────────────────────────────────────────


class _Input(_Model):
    input_kind: ClassVar[str]
    title: str | None = Field(default=None, description="The field's label.")
    description: str | None = Field(default=None, description="Help text.")


StringFormat = Literal["email", "uri", "date", "date-time"]


class TextInput(_Input):
    """Free text. MCP: string schema."""

    input_kind: ClassVar[str] = "text"

    type: Literal["string"] = "string"
    min_length: int | None = Field(
        default=None,
        ge=0,
        validation_alias="minLength",
        serialization_alias="minLength",
    )
    max_length: int | None = Field(
        default=None,
        ge=1,
        validation_alias="maxLength",
        serialization_alias="maxLength",
    )
    pattern: str | None = Field(
        default=None, description="Allowed by MCP 2025-11-25; kept for its servers."
    )
    format: StringFormat | None = None
    default: str | None = None
    multiline: bool = Field(
        default=False, description="Extension: show a text area, not one line."
    )

    def check(self, value: object) -> None:
        if not isinstance(value, str):
            raise ValueError("expects text")
        if self.min_length is not None and len(value) < self.min_length:
            raise ValueError(f"needs at least {self.min_length} characters")
        if self.max_length is not None and len(value) > self.max_length:
            raise ValueError(f"takes at most {self.max_length} characters")


class NumberInput(_Input):
    """A number. MCP: number schema (``number`` or ``integer``)."""

    input_kind: ClassVar[str] = "number"

    type: Literal["number", "integer"] = "number"
    minimum: float | None = None
    maximum: float | None = None
    default: float | None = None

    def check(self, value: object) -> None:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError("expects a number")
        if self.type == "integer" and not float(value).is_integer():
            raise ValueError("expects a whole number")
        if self.minimum is not None and value < self.minimum:
            raise ValueError(f"is below {self.minimum:g}")
        if self.maximum is not None and value > self.maximum:
            raise ValueError(f"is above {self.maximum:g}")


class BooleanInput(_Input):
    """Yes or no. MCP: boolean schema."""

    input_kind: ClassVar[str] = "boolean"

    type: Literal["boolean"] = "boolean"
    default: bool | None = None

    def check(self, value: object) -> None:
        if not isinstance(value, bool):
            raise ValueError("expects true or false")


class ChoiceInput(_Input):
    """Pick one. MCP: single-select enum, titled (``oneOf``) or not (``enum``)."""

    input_kind: ClassVar[str] = "choice"

    type: Literal["string"] = "string"
    options: list[Option] = Field(
        min_length=1, validation_alias="oneOf", serialization_alias="oneOf"
    )
    default: str | None = None
    recommended: str | None = Field(
        default=None,
        description=(
            "Extension: the value of the option the asker recommends. Unlike "
            "`default`, nothing is pre-filled: the user still picks."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _untitled(cls, data: Any) -> Any:
        return _options_from_enum(data, "oneOf")

    @model_validator(mode="after")
    def _known_values(self) -> Self:
        _check_unique(self.options)
        values = {o.const for o in self.options}
        for name, value in (
            ("default", self.default),
            ("recommended", self.recommended),
        ):
            if value is not None and value not in values:
                raise ValueError(f"{name} {value!r} is not one of the options")
        return self

    def check(self, value: object) -> None:
        if not isinstance(value, str) or value not in {o.const for o in self.options}:
            raise ValueError("is not one of the options")


class OptionList(_Model):
    """The ``items`` of a multi-select: ``{"anyOf": [...]}`` or ``{"enum": [...]}``."""

    type: Literal["string"] | None = None
    options: list[Option] = Field(
        min_length=1, validation_alias="anyOf", serialization_alias="anyOf"
    )

    @model_validator(mode="before")
    @classmethod
    def _untitled(cls, data: Any) -> Any:
        return _options_from_enum(data, "anyOf")

    @model_validator(mode="after")
    def _unique(self) -> Self:
        _check_unique(self.options)
        return self


class MultiChoiceInput(_Input):
    """Pick several. MCP: multi-select enum."""

    input_kind: ClassVar[str] = "multi"

    type: Literal["array"] = "array"
    items: OptionList
    min_items: int | None = Field(
        default=None, ge=0, validation_alias="minItems", serialization_alias="minItems"
    )
    max_items: int | None = Field(
        default=None, ge=1, validation_alias="maxItems", serialization_alias="maxItems"
    )
    default: list[str] | None = None

    def check(self, value: object) -> None:
        values = {o.const for o in self.items.options}
        if not isinstance(value, list) or any(v not in values for v in value):
            raise ValueError("expects a list of the options")
        if self.min_items is not None and len(value) < self.min_items:
            raise ValueError(f"needs at least {self.min_items} picked")
        if self.max_items is not None and len(value) > self.max_items:
            raise ValueError(f"takes at most {self.max_items} picked")


SECRET_FORMAT: Final = "secret"


class SecretInput(_Input):
    """Extension: a secret, such as an API key. Not in MCP.

    The client saves the value to the user's secrets, never into the
    conversation, and answers with the name it was saved under (the user may
    rename it). The field's key is the name the asker wants, for example
    ``GITHUB_TOKEN``.

    MCP forbids secrets in form mode because the form's data passes through
    the client. Here the client is OpenHands itself, the secrets store is its
    own, and the asker gets only the name, so the value goes nowhere MCP's
    rule protects against. An MCP server that needs a secret still asks with a
    :class:`UrlRequest`.
    """

    input_kind: ClassVar[str] = "secret"

    type: Literal["string"] = "string"
    format: Literal["secret"] = SECRET_FORMAT

    def check(self, value: object) -> None:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("expects the name the secret was saved under")


_KIND_BY_TYPE: Final = {
    "number": "number",
    "integer": "number",
    "boolean": "boolean",
    "array": "multi",
}


def _field_kind(data: Any) -> str | None:
    if isinstance(data, _Input):
        return data.input_kind
    if not isinstance(data, Mapping):
        return None
    kind = data.get("type")
    if kind == "string":
        if data.get("format") == SECRET_FORMAT:
            return "secret"
        if any(key in data for key in ("oneOf", "options", "enum")):
            return "choice"
        return "text"
    return _KIND_BY_TYPE.get(kind) if isinstance(kind, str) else None


FormInput = Annotated[
    Annotated[TextInput, Tag("text")]
    | Annotated[NumberInput, Tag("number")]
    | Annotated[BooleanInput, Tag("boolean")]
    | Annotated[ChoiceInput, Tag("choice")]
    | Annotated[MultiChoiceInput, Tag("multi")]
    | Annotated[SecretInput, Tag("secret")],
    Discriminator(_field_kind),
]
"""One field of a form. MCP's field types share ``type: "string"``, so the
kind is read from ``type`` together with ``format`` and the option keys."""

AnswerValue = str | int | float | bool | list[str]
"""A field's value in an answer. MCP: ``ElicitResult.content`` values."""


class Form(_Model):
    """A flat form. MCP: ``requestedSchema``."""

    type: Literal["object"] = "object"
    properties: dict[str, FormInput] = Field(min_length=1)
    required: list[str] = Field(default_factory=list)
    schema_uri: str | None = Field(
        default=None, validation_alias="$schema", serialization_alias="$schema"
    )

    @model_validator(mode="after")
    def _required_exist(self) -> Self:
        unknown = set(self.required) - self.properties.keys()
        if unknown:
            raise ValueError(f"required names unknown fields: {sorted(unknown)}")
        return self

    def check(self, content: Mapping[str, AnswerValue]) -> None:
        """Raise ``ValueError`` if accepted content does not fit this form."""
        problems = [f"unknown field {k!r}" for k in content if k not in self.properties]
        problems += [f"{k!r} is required" for k in self.required if k not in content]
        for key, value in content.items():
            field = self.properties.get(key)
            if field is None:
                continue
            try:
                field.check(value)
            except ValueError as e:
                problems.append(f"{key!r} {e}")
        if problems:
            raise ValueError("; ".join(problems))


# ── Requests ─────────────────────────────────────────────────────────────────


class FormRequest(_Model):
    """Ask the user to fill a form. MCP: ``ElicitRequestFormParams``."""

    mode: Literal["form"] = "form"
    message: str = Field(min_length=1, description="Why the input is needed.")
    form: Form = Field(
        validation_alias="requestedSchema", serialization_alias="requestedSchema"
    )


class UrlRequest(_Model):
    """Send the user to a page outside the client. MCP: ``ElicitRequestURLParams``.

    For sign-ins, payments and secrets an MCP server must not see pass through
    the client. ``accept`` means the user agreed to open the page, not that
    they finished there; the asker finds that out itself.
    """

    mode: Literal["url"] = "url"
    message: str = Field(min_length=1)
    url: str = Field(pattern=r"^https?://", description="Shown in full before opening.")


def _request_mode(data: Any) -> str:
    if isinstance(data, Mapping):
        return data.get("mode") or "form"  # MCP: no mode means form
    return data.mode if isinstance(data, FormRequest | UrlRequest) else "form"


FormOrUrlRequest = Annotated[
    Annotated[FormRequest, Tag("form")] | Annotated[UrlRequest, Tag("url")],
    Discriminator(_request_mode),
]


# ── Who asks ─────────────────────────────────────────────────────────────────


class AskedByAgent(_Model):
    """The conversation's agent, through one of its tools."""

    type: Literal["agent"] = "agent"
    tool: str = Field(description="The tool that asked, e.g. `ask_user`.")


class AskedByMcpServer(_Model):
    """An MCP server, while running one of its tools. MCP requires clients to
    show which server asks."""

    type: Literal["mcp_server"] = "mcp_server"
    server: str = Field(description="The server's name in the MCP config.")
    tool: str = Field(description="The server's tool that needs the input.")


class AskedByAcpAgent(_Model):
    """An ACP agent (Claude Code, Codex, Gemini CLI, ...) running the turn."""

    type: Literal["acp_agent"] = "acp_agent"
    provider: str


Asker = Annotated[
    AskedByAgent | AskedByMcpServer | AskedByAcpAgent, Field(discriminator="type")
]


# ── Request and answer ───────────────────────────────────────────────────────


class UserInputRequest(_Model):
    """Something in a conversation waits on the user's input.

    Named ``UserInput`` rather than MCP's ``InputRequest``, because MCP's also
    covers sampling and roots, which the user never sees.
    """

    asked_by: Asker
    action_id: str = Field(
        description=(
            "The tool call that waits: the agent's own call, or the MCP or ACP "
            "tool call that needs the input."
        )
    )
    request: FormOrUrlRequest
    for_conversation: str | None = Field(
        default=None,
        description=(
            "Set when a project's coordinator passes on a member's request: the "
            "member conversation the answer goes to."
        ),
    )
    for_request: str | None = Field(
        default=None,
        description="The member's request this one passes on, by its id there.",
    )

    @model_validator(mode="after")
    def _passed_on_together(self) -> Self:
        if self.for_request is not None and self.for_conversation is None:
            raise ValueError("for_request needs for_conversation")
        return self


AnswerAction = Literal["accept", "decline", "cancel"]
"""MCP's three answers: ``accept`` (submitted), ``decline`` (said no),
``cancel`` (dismissed without choosing)."""


class UserInputAnswer(_Model):
    """The user's answer. MCP: ``ElicitResult``."""

    action: AnswerAction
    content: dict[str, AnswerValue] | None = Field(
        default=None,
        description="The filled form, with `accept` on a form request only.",
    )

    @model_validator(mode="after")
    def _content_only_on_accept(self) -> Self:
        if self.content is not None and self.action != "accept":
            raise ValueError("Only an accept carries content")
        return self

    def check(self, request: FormRequest | UrlRequest) -> None:
        """Raise ``ValueError`` if this answer does not fit ``request``."""
        if isinstance(request, UrlRequest):
            if self.content is not None:
                raise ValueError("A URL request's answer carries no content")
            return
        if self.action == "accept":
            content = self.content or {}
            if all(isinstance(v, str) and not v.strip() for v in content.values()):
                raise ValueError("An accept on a form fills at least one field")
            request.form.check(content)
