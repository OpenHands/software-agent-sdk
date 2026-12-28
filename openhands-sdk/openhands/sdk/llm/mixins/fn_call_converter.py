"""Convert function calling messages to non-function calling messages and vice versa.

This will inject prompts so that models that doesn't support function calling
can still be used with function calling agents.

We follow format from: https://docs.litellm.ai/docs/completion/function_call
"""  # noqa: E501

import copy
import json
import re
from collections.abc import Iterable
from typing import Any, Final, Literal, NotRequired, TypedDict, cast

from litellm import ChatCompletionToolParam, ChatCompletionToolParamFunctionChunk

from openhands.sdk.llm.exceptions import (
    FunctionCallConversionError,
    FunctionCallValidationError,
)
from openhands.sdk.llm.mixins.fn_call_examples import get_example_for_tools


class CacheControl(TypedDict):
    type: Literal["ephemeral"]


class TextPart(TypedDict):
    type: Literal["text"]
    text: str
    cache_control: NotRequired[CacheControl]


Content = str | list[TextPart]

# Inspired by: https://docs.together.ai/docs/llama-3-function-calling#function-calling-w-llama-31-70b
MISSING_DESCRIPTION_PLACEHOLDER: Final[str] = "No description provided"
SCHEMA_INDENT_STEP: Final[int] = 2
SCHEMA_UNION_KEYS: Final[tuple[str, str, str]] = ("anyOf", "oneOf", "allOf")


system_message_suffix_TEMPLATE = """
You have access to the following functions:

{description}

If you choose to call a function ONLY reply in the following format with NO suffix:

<function=example_function_name>
<parameter=example_parameter_1>value_1</parameter>
<parameter=example_parameter_2>
This is the value for the second parameter
that can span
multiple lines
</parameter>
</function>

<IMPORTANT>
Reminder:
- Function calls MUST follow the specified format, start with <function= and end with </function>
- Required parameters MUST be specified
- Only call one function at a time
- You may provide optional reasoning for your function call in natural language BEFORE the function call, but NOT after.
- If there is no function call available, answer the question like normal with your current knowledge and do not tell the user about function calls
</IMPORTANT>
"""  # noqa: E501

SECURITY_RISK_PARAM_EXAMPLE: Final[str] = "<parameter=security_risk>LOW</parameter>\n"
SUMMARY_PARAM_EXAMPLE: Final[str] = (
    "<parameter=summary>Brief description of action</parameter>\n"
)
SECURITY_PARAMS_EXAMPLE: Final[str] = (
    SECURITY_RISK_PARAM_EXAMPLE + SUMMARY_PARAM_EXAMPLE
)

STOP_WORDS = ["</function"]

IN_CONTEXT_LEARNING_EXAMPLE_PREFIX = get_example_for_tools

IN_CONTEXT_LEARNING_EXAMPLE_SUFFIX = """
--------------------- END OF NEW TASK DESCRIPTION ---------------------

PLEASE follow the format strictly! PLEASE EMIT ONE AND ONLY ONE FUNCTION CALL PER MESSAGE.
"""  # noqa: E501

# Regex patterns for function call parsing
# Note: newline after function name is optional for compatibility with various models
FN_REGEX_PATTERN = r"<function=([^>]+)>\n?(.*?)</function>"
FN_PARAM_REGEX_PATTERN = r"<parameter=([^>]+)>(.*?)</parameter>"

# Add new regex pattern for tool execution results
TOOL_RESULT_REGEX_PATTERN = r"EXECUTION RESULT of \[(.*?)\]:\n(.*)"


def convert_tool_call_to_string(tool_call: dict) -> str:
    """Convert tool call to content in string format."""
    for key in ("function", "id", "type"):
        if key not in tool_call:
            raise FunctionCallConversionError(f"Tool call must contain '{key}' key.")
    if tool_call["type"] != "function":
        raise FunctionCallConversionError("Tool call type must be 'function'.")

    try:
        args = json.loads(tool_call["function"]["arguments"])
    except json.JSONDecodeError as e:
        raise FunctionCallConversionError(
            f"Failed to parse arguments as JSON. "
            f"Arguments: {tool_call['function']['arguments']}"
        ) from e

    parts = [f"<function={tool_call['function']['name']}>"]
    for name, value in args.items():
        if isinstance(value, (list, dict)):
            rendered = json.dumps(value)
        else:
            rendered = str(value)
        if isinstance(value, str) and "\n" in value:
            parts.append(f"<parameter={name}>\n{rendered}\n</parameter>")
        else:
            parts.append(f"<parameter={name}>{rendered}</parameter>")
    parts.append("</function>")
    return "\n".join(parts)


def _summarize_schema_type(schema: object | None) -> str:
    """
    Capture array, union, enum, and nested type info.
    """
    if not isinstance(schema, dict):
        return "unknown" if schema is None else str(schema)

    for key in SCHEMA_UNION_KEYS:
        if key in schema:
            return " or ".join(_summarize_schema_type(option) for option in schema[key])

    schema_type = schema.get("type")
    if isinstance(schema_type, list):
        return " or ".join(str(t) for t in schema_type)
    if schema_type == "array":
        items = schema.get("items")
        if isinstance(items, list):
            item_types = ", ".join(_summarize_schema_type(item) for item in items)
            return f"array[{item_types}]"
        if isinstance(items, dict):
            return f"array[{_summarize_schema_type(items)}]"
        return "array"
    if schema_type:
        return str(schema_type)
    if "enum" in schema:
        return "enum"
    return "unknown"


def _indent(indent: int) -> str:
    return " " * indent


def _nested_indent(indent: int, levels: int = 1) -> int:
    return indent + SCHEMA_INDENT_STEP * levels


def _get_description(schema: dict[str, object] | None) -> str:
    """
    Extract description from schema, or return placeholder if missing.
    """
    if not isinstance(schema, dict):
        return MISSING_DESCRIPTION_PLACEHOLDER
    description = schema.get("description")
    if isinstance(description, str) and description.strip():
        return description
    return MISSING_DESCRIPTION_PLACEHOLDER


def _format_union_details(schema: dict[str, object], indent: int) -> list[str] | None:
    for key in SCHEMA_UNION_KEYS:
        options = schema.get(key)
        if not isinstance(options, list):
            continue
        lines = [f"{_indent(indent)}{key} options:"]
        for option in options:
            option_type = _summarize_schema_type(option)
            option_line = f"{_indent(_nested_indent(indent))}- {option_type}"
            option_line += (
                f": {_get_description(option if isinstance(option, dict) else None)}"
            )
            lines.append(option_line)
            lines.extend(_format_schema_detail(option, _nested_indent(indent, 2)))
        return lines
    return None


def _format_array_details(schema: dict[str, object], indent: int) -> list[str]:
    lines = [f"{_indent(indent)}Array items:"]
    items = schema.get("items")
    if isinstance(items, list):
        for index, item_schema in enumerate(items):
            item_type = _summarize_schema_type(item_schema)
            lines.append(
                f"{_indent(_nested_indent(indent))}- index {index}: {item_type}"
            )
            lines.extend(_format_schema_detail(item_schema, _nested_indent(indent, 2)))
    elif isinstance(items, dict):
        lines.append(
            f"{_indent(_nested_indent(indent))}Type: {_summarize_schema_type(items)}"
        )
        lines.extend(_format_schema_detail(items, _nested_indent(indent, 2)))
    else:
        lines.append(f"{_indent(_nested_indent(indent))}Type: unknown")
    return lines


def _format_additional_properties(
    additional_props: object | None, indent: int
) -> list[str]:
    if isinstance(additional_props, dict):
        line = (
            f"{_indent(indent)}Additional properties allowed: "
            f"{_summarize_schema_type(additional_props)}"
        )
        lines = [line]
        lines.extend(_format_schema_detail(additional_props, _nested_indent(indent)))
        return lines
    if additional_props is True:
        return [f"{_indent(indent)}Additional properties allowed."]
    if additional_props is False:
        return [f"{_indent(indent)}Additional properties not allowed."]
    return []


def _format_object_details(schema: dict[str, Any], indent: int) -> list[str]:
    lines: list[str] = []
    properties = schema.get("properties", {})
    required = set(schema.get("required", []))
    if isinstance(properties, dict) and properties:
        lines.append(f"{_indent(indent)}Object properties:")
        for name, prop in properties.items():
            prop_type = _summarize_schema_type(prop)
            required_flag = "required" if name in required else "optional"
            prop_desc = _get_description(prop if isinstance(prop, dict) else None)
            lines.append(
                f"{_indent(_nested_indent(indent))}- {name} ({prop_type},"
                f" {required_flag}): {prop_desc}"
            )
            lines.extend(_format_schema_detail(prop, _nested_indent(indent, 2)))
    lines.extend(
        _format_additional_properties(schema.get("additionalProperties"), indent)
    )
    return lines


def _format_schema_detail(schema: object | None, indent: int = 4) -> list[str]:
    """Recursively describe arrays, objects, unions, and additional properties."""
    if not isinstance(schema, dict):
        return []

    union_lines = _format_union_details(schema, indent)
    if union_lines is not None:
        return union_lines

    schema_type = schema.get("type")
    if isinstance(schema_type, list):
        allowed_types = ", ".join(str(t) for t in schema_type)
        return [f"{_indent(indent)}Allowed types: {allowed_types}"]

    if schema_type == "array":
        return _format_array_details(schema, indent)

    if schema_type == "object":
        return _format_object_details(schema, indent)

    return []


def convert_tools_to_description(tools: list[ChatCompletionToolParam]) -> str:
    ret = ""
    for i, tool in enumerate(tools):
        assert tool["type"] == "function"
        fn = tool["function"]
        if i > 0:
            ret += "\n"
        ret += f"---- BEGIN FUNCTION #{i + 1}: {fn['name']} ----\n"
        if "description" in fn:
            ret += f"Description: {fn['description']}\n"

        if "parameters" in fn:
            ret += "Parameters:\n"
            properties = fn["parameters"].get("properties", {})
            required_params = set(fn["parameters"].get("required", []))

            for j, (param_name, param_info) in enumerate(properties.items()):
                is_required = param_name in required_params
                param_status = "required" if is_required else "optional"
                param_type = _summarize_schema_type(param_info)

                desc = _get_description(
                    param_info if isinstance(param_info, dict) else None
                )

                if "enum" in param_info:
                    enum_values = ", ".join(f"`{v}`" for v in param_info["enum"])
                    desc += f"\nAllowed values: [{enum_values}]"

                ret += (
                    f"  ({j + 1}) {param_name} ({param_type}, {param_status}): {desc}\n"
                )

                detail_lines = _format_schema_detail(param_info, indent=6)
                if detail_lines:
                    ret += "\n".join(detail_lines) + "\n"

        else:
            ret += "No parameters are required for this function.\n"

        ret += f"---- END FUNCTION #{i + 1} ----\n"
    return ret


def _build_system_message_suffix(
    tools: list[ChatCompletionToolParam],
    include_security_params: bool,
    include_summary_param: bool = True,
) -> str:
    """Build the system message suffix with tool descriptions."""
    formatted_tools = convert_tools_to_description(tools)
    template = system_message_suffix_TEMPLATE
    if include_security_params:
        extra_params = SECURITY_RISK_PARAM_EXAMPLE
        if include_summary_param:
            extra_params += SUMMARY_PARAM_EXAMPLE
        template = template.replace("</function>", extra_params + "</function>")
    return template.format(description=formatted_tools)


def _append_to_content(content: Content, suffix: str) -> Content:
    """Append text to content (string or list format)."""
    if isinstance(content, str):
        return content + suffix
    if isinstance(content, list):
        if content and content[-1]["type"] == "text":
            content[-1]["text"] += suffix
        else:
            content.append({"type": "text", "text": suffix})
        return content
    raise FunctionCallConversionError(
        f"Unexpected content type {type(content)}. Expected str or list."
    )


def _wrap_content_with_example(
    content: Content,
    prefix: str,
    suffix: str,
) -> Content:
    """Wrap content with prefix and suffix for in-context learning."""
    if isinstance(content, str):
        return prefix + content + suffix
    if isinstance(content, list):
        if content and content[0]["type"] == "text":
            content[0]["text"] = prefix + content[0]["text"] + suffix
        else:
            content = (
                [cast(TextPart, {"type": "text", "text": prefix})]
                + content
                + [cast(TextPart, {"type": "text", "text": suffix})]
            )
        return content
    raise FunctionCallConversionError(
        f"Unexpected content type {type(content)}. Expected str or list."
    )


def _convert_system_to_non_fncall(
    content: Content,
    system_message_suffix: str,
) -> dict:
    """Convert system message to non-function-call format."""
    content = _append_to_content(content, system_message_suffix)
    return {"role": "system", "content": content}


def _convert_user_to_non_fncall(
    content: Content,
    tools: list[ChatCompletionToolParam],
    is_first_user_message: bool,
    add_in_context_learning_example: bool,
) -> dict:
    """Convert user message to non-function-call format."""
    if is_first_user_message and add_in_context_learning_example:
        example = IN_CONTEXT_LEARNING_EXAMPLE_PREFIX(tools)
        if example:
            content = _wrap_content_with_example(
                content, example, IN_CONTEXT_LEARNING_EXAMPLE_SUFFIX
            )
    return {"role": "user", "content": content}


def _convert_assistant_to_non_fncall(
    message: dict,
    content: Content,
    messages: list[dict],
) -> dict:
    """Convert assistant message to non-function-call format."""
    if "tool_calls" in message and message["tool_calls"] is not None:
        if len(message["tool_calls"]) != 1:
            raise FunctionCallConversionError(
                f"Expected exactly one tool call in the message. "
                f"More than one tool call is not supported. "
                f"But got {len(message['tool_calls'])} tool calls. "
                f"Content: {content}"
            )
        try:
            tool_content = convert_tool_call_to_string(message["tool_calls"][0])
        except FunctionCallConversionError as e:
            raise FunctionCallConversionError(
                f"Failed to convert tool call to string.\n"
                f"Current tool call: {message['tool_calls'][0]}.\n"
                f"Raw messages: {json.dumps(messages, indent=2)}"
            ) from e

        if isinstance(content, str):
            content = (content + "\n\n" + tool_content).lstrip()
        elif isinstance(content, list):
            if content and content[-1]["type"] == "text":
                content[-1]["text"] = (
                    content[-1]["text"] + "\n\n" + tool_content
                ).lstrip()
            else:
                content.append({"type": "text", "text": tool_content})
        else:
            raise FunctionCallConversionError(
                f"Unexpected content type {type(content)}. "
                f"Expected str or list. Content: {content}"
            )
    return {"role": "assistant", "content": content}


def _convert_tool_to_non_fncall(message: dict, content: Content) -> dict:
    """Convert tool message to non-function-call format (as user message)."""
    tool_name = message.get("name", "function")
    prefix = f"EXECUTION RESULT of [{tool_name}]:\n"

    if isinstance(content, str):
        content = prefix + content
    elif isinstance(content, list):
        first_text = next((c for c in content if c["type"] == "text"), None)
        if first_text:
            first_text["text"] = prefix + first_text["text"]
        else:
            content = [cast(TextPart, {"type": "text", "text": prefix})] + content

        if "cache_control" in message:
            content[-1]["cache_control"] = cast(CacheControl, {"type": "ephemeral"})
    else:
        raise FunctionCallConversionError(
            f"Unexpected content type {type(content)}. Expected str or list."
        )

    return {"role": "user", "content": content}


def convert_fncall_messages_to_non_fncall_messages(
    messages: list[dict],
    tools: list[ChatCompletionToolParam],
    add_in_context_learning_example: bool = True,
    include_security_params: bool = False,
    include_summary_param: bool = True,
) -> list[dict]:
    """Convert function calling messages to non-function calling messages."""
    messages = copy.deepcopy(messages)
    system_message_suffix = _build_system_message_suffix(
        tools, include_security_params, include_summary_param=include_summary_param
    )

    converted_messages = []
    first_user_message_encountered = False

    for message in messages:
        role = message["role"]
        content: Content = message.get("content") or ""

        if role == "system":
            converted_messages.append(
                _convert_system_to_non_fncall(content, system_message_suffix)
            )
        elif role == "user":
            converted_messages.append(
                _convert_user_to_non_fncall(
                    content,
                    tools,
                    not first_user_message_encountered,
                    add_in_context_learning_example,
                )
            )
            first_user_message_encountered = True
        elif role == "assistant":
            converted_messages.append(
                _convert_assistant_to_non_fncall(message, content, messages)
            )
        elif role == "tool":
            converted_messages.append(_convert_tool_to_non_fncall(message, content))
        else:
            raise FunctionCallConversionError(
                f"Unexpected role {role}. Expected system, user, assistant or tool."
            )

    return converted_messages


def _unframe_param_value(raw: str) -> str:
    """Undo the newline framing of ``convert_tool_call_to_string``.

    Single-line content is stripped. Content that is still multiline once
    stripped keeps its own indentation and trailing newline and loses only the
    frame on each side: one newline (LF or CRLF) and any spaces or tabs
    between it and the tag.
    """
    unframed = re.sub(r"\A[ \t]*\r?\n", "", raw)
    unframed = re.sub(r"\r?\n[ \t]*\Z", "", unframed)
    stripped = unframed.strip()
    return unframed if "\n" in stripped else stripped


def _extract_and_validate_params(
    matching_tool: ChatCompletionToolParamFunctionChunk,
    param_matches: Iterable[re.Match],
    fn_name: str,
) -> dict:
    parameters = matching_tool.get("parameters") or {}
    properties: dict[str, dict] = parameters.get("properties") or {}
    required_params = set(parameters.get("required") or [])
    allowed_params = set(properties)

    params: dict = {}
    found_params: set[str] = set()

    for param_match in param_matches:
        param_name = param_match.group(1)
        param_value: Any = _unframe_param_value(param_match.group(2))

        # security_risk is excluded here for the same reason it's excluded from
        # missing_params below: read-only tools (e.g. finish) never declare it
        # as an allowed parameter (see add_security_risk_prediction in
        # tool.py), but models include it on every call regardless of tool.
        if (
            allowed_params
            and param_name not in allowed_params
            and param_name != "security_risk"
        ):
            raise FunctionCallValidationError(
                f"Parameter '{param_name}' is not allowed for function '{fn_name}'. "
                f"Allowed parameters: {allowed_params}"
            )

        prop = properties.get(param_name, {})
        param_type = prop.get("type", "string")

        if param_type == "integer":
            try:
                param_value = int(param_value)
            except ValueError:
                raise FunctionCallValidationError(
                    f"Parameter '{param_name}' is expected to be an integer."
                )
        elif param_type == "array":
            try:
                param_value = json.loads(param_value)
            except json.JSONDecodeError:
                raise FunctionCallValidationError(
                    f"Parameter '{param_name}' is expected to be an array."
                )

        enum = prop.get("enum")
        if enum is not None and param_value not in enum:
            raise FunctionCallValidationError(
                f"Parameter '{param_name}' is expected to be one of {enum}."
            )

        params[param_name] = param_value
        found_params.add(param_name)

    # security_risk is excluded: it's validated later in Agent._extract_security_risk,
    # which knows whether a security analyzer is configured. Weaker models may omit it
    # when no analyzer is active; LLMSecurityAnalyzer enforces it for stronger ones.
    missing_params = required_params - found_params - {"security_risk"}
    if missing_params:
        raise FunctionCallValidationError(
            f"Missing required parameters for function '{fn_name}': {missing_params}"
        )
    return params


# Kimi K3 can emit a `<tool_call>` wrapper with the tool name on its own line
# instead of the prompted `<function=NAME>` opener (see issue #4540):
#     <tool_call>file_editor
#     <parameter=command>view</parameter>
#     </tool_call>
# Zero-argument calls use the same wrapper with no parameter lines:
#     <tool_call>list_skills
#     </tool_call>
_TOOL_CALL_WRAPPER_PATTERN = re.compile(
    r"<tool_call>\s*(?P<name>[A-Za-z_][\w.-]*)\s*"
    r"(?:(?P<body>(?:<parameter=[^>]+>(?:(?!</parameter>).)*</parameter>\s*)+)"
    r"(?:</tool_call>)?"
    r"|(?P<closer></tool_call>))",
    re.DOTALL,
)


def _rewrite_tool_call_wrapper(content: str) -> str:
    """Rewrite a lone `<tool_call>` wrapper into the canonical call dialect.

    Only a single wrapper is rewritten; several are passed through unchanged.
    Openers quoted inside a parameter value belong to the enclosing wrapper.
    """
    matches = list(_TOOL_CALL_WRAPPER_PATTERN.finditer(content))
    if len(matches) != 1:
        return content
    match = matches[0]
    body = match.group("body") or ""
    rewritten = f"<function={match.group('name')}>\n{body}</function>"
    return content[: match.start()] + rewritten + content[match.end() :]


def _is_tool_call_wrapper_only(content: Content) -> bool:
    """True when content carries a bare wrapper and no canonical call text."""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = " ".join(
            item.get("text", "") for item in content if item.get("type") == "text"
        )
    else:
        return False
    return "<tool_call>" in text and "<function=" not in text


def _preprocess_model_output(content: str) -> str:
    """Clean up model-specific formatting before parsing function calls.

    Rewrites a lone `<tool_call>NAME` wrapper into the canonical
    `<function=NAME>...</function>` dialect, then removes the tags some models
    (like Nemotron) emit around canonical calls:
    - `</think>` before the call
    - `<tool_call>` / `</tool_call>` around the call
    """
    content = _normalize_parameter_tags(content)
    if "<function=" not in content:
        content = _rewrite_tool_call_wrapper(content)
    # Runs after the rewrite so wrapper-shaped responses lose these too.
    content = re.sub(r"</think>\s*(?=<function=)", "", content)
    content = re.sub(r"<tool_call>\s*(?=<function=)", "", content)
    return re.sub(r"(?<=</function>)\s*</tool_call>", "", content)


def _fix_stopword(content: str) -> str:
    """Fix the issue when some LLM would NOT return the stopword."""
    content = _preprocess_model_output(content)
    if "<function=" in content and content.count("<function=") == 1:
        if content.endswith("</"):
            content = content.rstrip() + "function>"
        elif not content.rstrip().endswith("</function>"):
            content = content + "\n</function>"
    return content


def _normalize_parameter_tags(fn_body: str) -> str:
    """Normalize malformed parameter tags to the canonical format.

    Some models occasionally emit malformed parameter tags like:
        <parameter=command=str_replace</parameter>
    instead of the correct:
        <parameter=command>str_replace</parameter>

    This function rewrites the malformed form into the correct one to allow
    downstream parsing to succeed.
    """
    # Replace '<parameter=name=value</parameter>'
    # with '<parameter=name>value</parameter>'
    return re.sub(
        r"<parameter=([a-zA-Z0-9_]+)=([^<]*)</parameter>",
        r"<parameter=\1>\2</parameter>",
        fn_body,
    )


# Legacy tool names that some models emit, mapped to the registered tool name.
# This is the single table for both tool-call paths: the non-native converter
# below and ``openhands.sdk.agent.utils.normalize_tool_call``.
TOOL_NAME_ALIASES: Final[dict[str, str]] = {
    "bash": "terminal",
    "command": "terminal",
    "execute": "terminal",
    "execute_bash": "terminal",
    "git": "terminal",
    "reset": "terminal",
    "str_replace": "file_editor",
    "str_replace_editor": "file_editor",
}

# Aliases that are themselves executables. Unlike ``bash``, whose ``command``
# passes through unchanged, these must be prepended to the command argument
# (``git`` + ``status`` -> ``git status``). Only ``normalize_tool_call``
# rewrites arguments, so the converter resolves their schema but keeps the
# emitted name for it.
TERMINAL_COMMAND_PREFIX_ALIASES: Final[frozenset[str]] = frozenset({"git", "reset"})


def _find_tool(
    tools: list[ChatCompletionToolParam],
    name: str,
) -> ChatCompletionToolParamFunctionChunk | None:
    """Find a tool by name in the tools list."""
    return next(
        (
            tool["function"]
            for tool in tools
            if tool["type"] == "function" and tool["function"]["name"] == name
        ),
        None,
    )


def _resolve_tool_name(
    tools: list[ChatCompletionToolParam],
    fn_name: str,
) -> tuple[str, ChatCompletionToolParamFunctionChunk]:
    """Resolve tool name (with alias fallback) and return the matching tool."""
    matching_tool = _find_tool(tools, fn_name)

    # Try aliases if tool not found (some models use legacy names)
    if not matching_tool and fn_name in TOOL_NAME_ALIASES:
        alias_target = TOOL_NAME_ALIASES[fn_name]
        matching_tool = _find_tool(tools, alias_target)
        if fn_name not in TERMINAL_COMMAND_PREFIX_ALIASES:
            fn_name = alias_target

    if not matching_tool:
        available_tools = [
            tool["function"]["name"] for tool in tools if tool["type"] == "function"
        ]
        raise FunctionCallValidationError(
            f"Function '{fn_name}' not found in available tools: {available_tools}"
        )

    return fn_name, matching_tool


def _remove_suffix_from_content(content: Content, suffix: str) -> Content:
    """Remove a suffix from content (string or list format)."""
    if isinstance(content, str):
        return content.split(suffix)[0]
    if isinstance(content, list) and content and content[-1]["type"] == "text":
        content[-1]["text"] = content[-1]["text"].split(suffix)[0]
    return content


def _strip_in_context_example(
    content: Content,
    tools: list[ChatCompletionToolParam],
) -> Content:
    """Remove in-context learning examples from content."""
    example = IN_CONTEXT_LEARNING_EXAMPLE_PREFIX(tools)
    suffix = IN_CONTEXT_LEARNING_EXAMPLE_SUFFIX

    if isinstance(content, str):
        return content.removeprefix(example).removesuffix(suffix)
    if isinstance(content, list):
        for item in content:
            if item["type"] == "text":
                item["text"] = item["text"].removeprefix(example).removesuffix(suffix)
        return content
    raise FunctionCallConversionError(
        f"Unexpected content type {type(content)}. Expected str or list."
    )


def _find_tool_result_match(content: Content) -> re.Match | None:
    """Find tool result pattern in content."""
    if isinstance(content, str):
        return re.search(TOOL_RESULT_REGEX_PATTERN, content, re.DOTALL)
    if isinstance(content, list):
        return next(
            (
                _match
                for item in content
                if item.get("type") == "text"
                and (
                    _match := re.search(
                        TOOL_RESULT_REGEX_PATTERN, item["text"], re.DOTALL
                    )
                )
            ),
            None,
        )
    raise FunctionCallConversionError(
        f"Unexpected content type {type(content)}. Expected str or list."
    )


def _convert_system_to_fncall(content: Content, system_message_suffix: str) -> dict:
    """Convert system message to function-call format by removing suffix."""
    content = _remove_suffix_from_content(content, system_message_suffix)
    return {"role": "system", "content": content}


def _convert_user_to_fncall(
    content: Content,
    tools: list[ChatCompletionToolParam],
    tool_call_counter: int,
    is_first_user_message: bool,
) -> tuple[dict, bool]:
    """Convert user message to function-call format.

    Returns:
        Tuple of (converted message, whether it was a tool result).
    """
    if is_first_user_message:
        content = _strip_in_context_example(content, tools)

    tool_result_match = _find_tool_result_match(content)

    if tool_result_match:
        # Validate content has text if it's a list
        if isinstance(content, list):
            text_items = [item for item in content if item.get("type") == "text"]
            if not text_items:
                raise FunctionCallConversionError(
                    f"Could not find text content in message with tool result. "
                    f"Content: {content}"
                )

        tool_name = tool_result_match.group(1)
        tool_result = tool_result_match.group(2).strip()

        return {
            "role": "tool",
            "name": tool_name,
            "content": [{"type": "text", "text": tool_result}]
            if isinstance(content, list)
            else tool_result,
            "tool_call_id": f"toolu_{tool_call_counter - 1:02d}",
        }, True

    return {"role": "user", "content": content}, False


def _find_function_match(content: Content) -> tuple[Content, re.Match | None]:
    """Find function call pattern in content and return fixed content with match."""
    if isinstance(content, str):
        content = _fix_stopword(content)
        fn_match = re.search(FN_REGEX_PATTERN, content, re.DOTALL)
        return content, fn_match

    if isinstance(content, list):
        if content and content[-1]["type"] == "text":
            content[-1]["text"] = _fix_stopword(content[-1]["text"])
            fn_match = re.search(FN_REGEX_PATTERN, content[-1]["text"], re.DOTALL)
        else:
            fn_match = None

        # Check if function call exists in wrong position
        fn_match_exists = any(
            item.get("type") == "text"
            and re.search(FN_REGEX_PATTERN, item["text"], re.DOTALL)
            for item in content
        )
        if fn_match_exists and not fn_match:
            raise FunctionCallConversionError(
                f"Expecting function call in the LAST index of content list. "
                f"But got content={content}"
            )
        return content, fn_match

    raise FunctionCallConversionError(
        f"Unexpected content type {type(content)}. Expected str or list."
    )


def _strip_function_call_from_content(content: Content) -> Content:
    """Remove the function call part from content."""
    if isinstance(content, list):
        assert content and content[-1]["type"] == "text"
        content[-1]["text"] = content[-1]["text"].split("<function=")[0].strip()
    elif isinstance(content, str):
        content = content.split("<function=")[0].strip()
    else:
        raise FunctionCallConversionError(
            f"Unexpected content type {type(content)}. Expected str or list."
        )
    return content


def _convert_assistant_to_fncall(
    message: dict,
    content: Content,
    tools: list[ChatCompletionToolParam],
    tool_call_counter: int,
) -> tuple[dict, int]:
    """Convert assistant message to function-call format.

    Returns:
        Tuple of (converted message, updated tool_call_counter).
    """
    content, fn_match = _find_function_match(content)

    if not fn_match:
        return message, tool_call_counter

    fn_name = fn_match.group(1)
    fn_body = _normalize_parameter_tags(fn_match.group(2))

    fn_name, matching_tool = _resolve_tool_name(tools, fn_name)

    # Parse parameters
    param_matches = re.finditer(FN_PARAM_REGEX_PATTERN, fn_body, re.DOTALL)
    params = _extract_and_validate_params(matching_tool, param_matches, fn_name)

    # Create tool call
    tool_call = {
        "index": 1,  # always 1 because we only support one tool call per message
        "id": f"toolu_{tool_call_counter:02d}",
        "type": "function",
        "function": {"name": fn_name, "arguments": json.dumps(params)},
    }

    content = _strip_function_call_from_content(content)

    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [tool_call],
    }, tool_call_counter + 1


def convert_non_fncall_messages_to_fncall_messages(
    messages: list[dict],
    tools: list[ChatCompletionToolParam],
    include_security_params: bool = False,
    include_summary_param: bool = True,
) -> list[dict]:
    """Convert non-function calling messages back to function calling messages."""
    messages = copy.deepcopy(messages)
    system_message_suffix = _build_system_message_suffix(
        tools, include_security_params, include_summary_param=include_summary_param
    )

    converted_messages = []
    tool_call_counter = 1
    first_user_message_encountered = False

    for message in messages:
        role = message["role"]
        content: Content = message.get("content") or ""

        if role == "system":
            converted_messages.append(
                _convert_system_to_fncall(content, system_message_suffix)
            )
        elif role == "user":
            converted_msg, was_tool_result = _convert_user_to_fncall(
                content,
                tools,
                tool_call_counter,
                not first_user_message_encountered,
            )
            converted_messages.append(converted_msg)
            first_user_message_encountered = True
            # Note: tool_call_counter not incremented here since tool results
            # reference the previous counter value
        elif role == "assistant":
            wrapper_only = _is_tool_call_wrapper_only(content)
            original_content = copy.deepcopy(content) if wrapper_only else None
            try:
                converted_msg, tool_call_counter = _convert_assistant_to_fncall(
                    message, content, tools, tool_call_counter
                )
            except (FunctionCallConversionError, FunctionCallValidationError):
                # Wrapper text before the last message is kept as-is; only the
                # last message may surface a conversion failure.
                if not wrapper_only or message is messages[-1]:
                    raise
                converted_msg = {**message, "content": original_content}
            converted_messages.append(converted_msg)
        else:
            raise FunctionCallConversionError(
                f"Unexpected role {role}. Expected system, user, or assistant "
                f"in non-function calling messages."
            )

    return converted_messages


def convert_from_multiple_tool_calls_to_single_tool_call_messages(
    messages: list[dict],
    ignore_final_tool_result: bool = False,
) -> list[dict]:
    """Break one message with multiple tool calls into multiple messages."""
    converted_messages = []

    pending_tool_calls: dict[str, dict] = {}
    for message in messages:
        role: str
        content: Content
        role = message["role"]
        content = message.get("content") or ""
        if role == "assistant":
            if message.get("tool_calls") and len(message["tool_calls"]) > 1:
                # handle multiple tool calls by breaking them into multiple messages
                for i, tool_call in enumerate(message["tool_calls"]):
                    pending_tool_calls[tool_call["id"]] = {
                        "role": "assistant",
                        "content": content if i == 0 else "",
                        "tool_calls": [tool_call],
                    }
            else:
                converted_messages.append(message)
        elif role == "tool":
            if message["tool_call_id"] in pending_tool_calls:
                # remove the tool call from the pending list
                _tool_call_message = pending_tool_calls.pop(message["tool_call_id"])
                converted_messages.append(_tool_call_message)
                # add the tool result
                converted_messages.append(message)
            else:
                assert len(pending_tool_calls) == 0, (
                    f"Found pending tool calls but not found in pending list: "
                    f"{pending_tool_calls=}"
                )
                converted_messages.append(message)
        else:
            assert len(pending_tool_calls) == 0, (
                f"Found pending tool calls but not expect to handle it "
                f"with role {role}: "
                f"{pending_tool_calls=}, {message=}"
            )
            converted_messages.append(message)

    if not ignore_final_tool_result and len(pending_tool_calls) > 0:
        raise FunctionCallConversionError(
            f"Found pending tool calls but no tool result: {pending_tool_calls=}"
        )
    return converted_messages
