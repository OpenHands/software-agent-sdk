"""Utility functions for truncating text content."""

import csv
import hashlib
import io
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openhands.sdk.logger import get_logger


logger = get_logger(__name__)

# Default truncation limits
DEFAULT_TEXT_CONTENT_LIMIT = 50_000
_DEFAULT_SCHEMA_CARD_LIMIT = 1_600
_MAX_JSON_PARSE_BYTES = 5_000_000

# Default truncation notice
DEFAULT_TRUNCATE_NOTICE = (
    "<response clipped><NOTE>Due to the max output limit, only part of the full "
    "response has been shown to you.</NOTE>"
)  # 113 chars

DEFAULT_TRUNCATE_NOTICE_WITH_PERSIST = (
    "<response clipped><NOTE>Due to the max output limit, only part of the full "
    "response has been shown to you. The complete output has been saved to "
    "{file_path} - you can use other tools to view the full content (truncated "
    "part starts around line {line_num}).</NOTE>"
)


def _save_full_content(content: str, save_dir: str, tool_prefix: str) -> str | None:
    """Save full content to the specified directory and return the file path."""

    save_dir_path = Path(save_dir)

    # Generate hash-based filename for deduplication
    content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()[:8]
    filename = f"{tool_prefix}_output_{content_hash}.txt"
    file_path = save_dir_path / filename

    # Only write if file doesn't exist (deduplication)
    try:
        save_dir_path.mkdir(parents=True, exist_ok=True)
        if not file_path.exists():
            file_path.write_text(content, encoding="utf-8")
    except Exception as e:
        logger.debug(f"Failed to save full content to {file_path}: {e}")
        return None

    return str(file_path)


@dataclass
class _Schema:
    count: int = 0
    types: set[str] = field(default_factory=set)
    objects: int = 0
    fields: dict[str, "_Schema"] = field(default_factory=dict)
    items: "_Schema | None" = None

    def add(self, value: Any) -> None:
        self.count += 1
        if isinstance(value, dict):
            self.objects += 1
            for key, item in value.items():
                self.fields.setdefault(key, _Schema()).add(item)
        elif isinstance(value, list):
            if self.items is None:
                self.items = _Schema()
            for item in value:
                self.items.add(item)
        else:
            self.types.add(
                {
                    type(None): "null",
                    bool: "bool",
                    int: "int",
                    float: "float",
                    str: "str",
                }[type(value)]
            )

    def render(self, budget: int) -> str:
        parts = sorted(self.types)
        if self.objects:
            fields = []
            remaining = budget - len("|".join(parts)) - 3
            for key, value in sorted(self.fields.items()):
                prefix = (
                    json.dumps(key) + ("?" if value.count < self.objects else "") + ":"
                )
                if remaining < len(prefix) + 6:
                    fields.append("...")
                    break
                rendered = prefix + value.render(remaining - len(prefix) - 3)
                fields.append(rendered)
                remaining -= len(rendered) + 2
            parts.append("{" + ", ".join(fields) + "}")
        if self.items is not None:
            prefix = f"array[{self.items.count}]<"
            remaining = budget - len("|".join(parts)) - len(prefix) - 2
            parts.append(prefix + self.items.render(remaining) + ">")
        result = "|".join(parts) or "unknown"
        return result if len(result) <= budget else "..."


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def _parse_structured_schema(content: str) -> tuple[str, int, _Schema] | None:
    schema = _Schema()
    stripped = content.lstrip()
    if not stripped:
        return None
    if stripped[0] in "{[":
        if len(content.encode("utf-8")) <= _MAX_JSON_PARSE_BYTES:
            try:
                value = json.loads(content, parse_constant=_reject_json_constant)
            except json.JSONDecodeError:
                pass
            else:
                schema.add(value)
                return "JSON", len(value) if isinstance(value, list) else 1, schema
        if stripped[0] == "[":
            return None
        if "\n" not in stripped.rstrip():
            return None
        count = 0
        for line in io.StringIO(content):
            if not line.strip():
                continue
            if len(line.encode("utf-8")) > _MAX_JSON_PARSE_BYTES:
                return None
            value = json.loads(line, parse_constant=_reject_json_constant)
            if not isinstance(value, dict):
                return None
            schema.add(value)
            count += 1
        return ("JSONL", count, schema) if count >= 2 else None

    header_line = stripped.split("\n", 1)[0]
    delimiter = "\t" if "\t" in header_line else ","
    rows = csv.reader(io.StringIO(content), delimiter=delimiter, strict=True)
    headers = next(rows)
    if len(headers) < 2 or any(not h.strip() for h in headers):
        return None
    if len(set(headers)) != len(headers):
        return None
    count = 0
    for row in rows:
        if not row:
            continue
        if len(row) != len(headers):
            return None
        # CSV cells are strings; infer numeric types across every data row.
        record: dict[str, Any] = {}
        for key, cell in zip(headers, row):
            try:
                record[key] = int(cell)
            except ValueError:
                try:
                    record[key] = float(cell)
                except ValueError:
                    record[key] = cell
        schema.add(record)
        count += 1
    return ("TSV" if delimiter == "\t" else "CSV", count, schema) if count else None


def _build_structured_schema_card(
    content: str, saved_file_path: str, max_chars: int
) -> str | None:
    header = (
        "<response clipped — STRUCTURED SCHEMA CARD>\n"
        f"saved_to: {json.dumps(saved_file_path)}\n"
    )
    footer = "\n<NOTE>Use local tools on the saved file for exact queries.</NOTE>"
    if len(header) + len(footer) + 80 > max_chars:
        return None
    try:
        if not Path(saved_file_path).is_file():
            return None
        parsed = _parse_structured_schema(content)
        if parsed is None:
            return None
        fmt, count, schema = parsed
        metadata = f"[STRUCTURED_FORMAT: {fmt}]\nrecords: {count}\nschema: "
        budget = max_chars - len(header) - len(metadata) - len(footer)
        return header + metadata + schema.render(budget) + footer
    except (ValueError, csv.Error, RecursionError, OSError):
        return None


def maybe_truncate(
    content: str,
    truncate_after: int | None = None,
    truncate_notice: str = DEFAULT_TRUNCATE_NOTICE,
    save_dir: str | None = None,
    tool_prefix: str = "output",
    structured_schema_card: bool = False,
    max_schema_card_chars: int = _DEFAULT_SCHEMA_CARD_LIMIT,
) -> str:
    """
    Truncate the middle of content if it exceeds the specified length.

    Keeps the head and tail of the content to preserve context at both ends.
    Optionally saves the full content to a file for later investigation.
    If saving fails, returns clipped content without a saved-file reference.
    Opt in to a union schema card for saved JSON, JSONL, CSV, or TSV output.
    Invalid data or an insufficient card budget falls back to head-and-tail.

    Args:
        content: The text content to potentially truncate
        truncate_after: Maximum length before truncation. If None, no truncation occurs
        truncate_notice: Notice to insert in the middle when content is truncated
        save_dir: Working directory to save full content file in
        tool_prefix: Prefix for the saved file (e.g., "bash", "browser", "editor")
        structured_schema_card: Return a structured schema card after successful saving
        max_schema_card_chars: Card character budget, also bounded by truncate_after

    Returns:
        Original content if under limit, or truncated content with head and tail
        preserved, or a structured schema card, with a saved-file reference
        if applicable
    """
    # 1) Early exits: no truncation requested, or content already within limit
    if not truncate_after or len(content) <= truncate_after or truncate_after < 0:
        return content

    # 2) If even the base notice doesn't fit, return a slice of it
    if len(truncate_notice) >= truncate_after:
        return truncate_notice[:truncate_after]

    # 3) Calculate proposed head size based on base notice
    # (for consistent line number calc)
    available_chars = truncate_after - len(truncate_notice)
    # Prefer giving the "extra" char to head (ceil split)
    proposed_head = available_chars // 2 + (available_chars % 2)

    # 4) Optionally save full content, then construct the final notice
    final_notice = truncate_notice
    if save_dir:
        saved_file_path = _save_full_content(content, save_dir, tool_prefix)
        if saved_file_path:
            if structured_schema_card:
                card = _build_structured_schema_card(
                    content, saved_file_path, min(truncate_after, max_schema_card_chars)
                )
                if card is not None:
                    return card

            # Calculate line number where truncation happens (using head_chars)
            head_content_lines = len(content[:proposed_head].splitlines())

            final_notice = DEFAULT_TRUNCATE_NOTICE_WITH_PERSIST.format(
                file_path=saved_file_path,
                line_num=head_content_lines + 1,  # +1 to indicate next line
            )

    # 5) If the final notice (with persist info) alone fills the
    # budget, return a slice of it
    if len(final_notice) >= truncate_after:
        return final_notice[:truncate_after]

    # 6) Allocate remaining budget to head/tail
    remaining = truncate_after - len(final_notice)
    head_chars = min(
        proposed_head, remaining
    )  # Ensure head_chars doesn't exceed remaining
    tail_chars = remaining - head_chars  # non-negative due to previous checks

    return (
        content[:head_chars]
        + final_notice
        + (content[-tail_chars:] if tail_chars > 0 else "")
    )
