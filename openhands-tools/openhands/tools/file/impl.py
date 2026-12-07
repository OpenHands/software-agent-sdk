"""Executors for the flat file toolset (read, edit, write)."""

import base64
import mimetypes
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from binaryornot.check import is_binary

from openhands.sdk import ImageContent, TextContent
from openhands.sdk.logger import get_logger
from openhands.sdk.tool import ToolExecutor
from openhands.tools.file.definition import (
    DEFAULT_READ_DIR_LIMIT,
    DEFAULT_READ_LINE_LIMIT,
    MAX_DIFF_OLD_CONTENT_BYTES,
    MAX_FILE_SIZE_BYTES,
    MAX_READ_BYTES,
    MAX_READ_LINE_LENGTH,
    FlatFileEditAction,
    FlatFileEditObservation,
    FlatFileReadAction,
    FlatFileReadObservation,
    FlatFileWriteAction,
    FlatFileWriteObservation,
    resolve_file_path,
)
from openhands.tools.file_editor.utils.encoding import EncodingManager


if TYPE_CHECKING:
    from openhands.sdk.conversation import LocalConversation


logger = get_logger(__name__)

IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
_EDIT_SNIPPET_CONTEXT_LINES = 3


def _is_encodable(text: str, encoding: str) -> bool:
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        return False
    return True


def _atomic_write_text(
    path: Path,
    content: str,
    *,
    encoding: str = "utf-8",
    newline: str | None = None,
) -> None:
    """Write ``content`` to ``path`` atomically via a same-directory temp file.

    Preserves symlink targets and existing file mode bits, and removes the temp
    file on any failure so a failed write cannot truncate or destroy the
    original file.
    """
    target = path.resolve() if path.is_symlink() else path
    if encoding != "utf-8" and not _is_encodable(content, encoding):
        logger.warning(
            "Detected encoding '%s' cannot represent updated content for %s; "
            "falling back to 'utf-8'.",
            encoding,
            target,
        )
        encoding = "utf-8"

    tmp = tempfile.NamedTemporaryFile(
        mode="w",
        dir=target.parent,
        prefix=f".{target.name}.",
        suffix=".tmp",
        encoding=encoding,
        newline=newline,
        delete=False,
    )
    tmp_path = Path(tmp.name)
    try:
        with tmp:
            tmp.write(content)
        if target.exists():
            os.chmod(tmp_path, os.stat(target).st_mode & 0o7777)
        Path.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _detect_text_encoding(
    encoding_manager: EncodingManager, path: Path, file_size: int
) -> str | None:
    """Return a clean text encoding for ``path``, or ``None`` for binary files."""
    if file_size <= MAX_FILE_SIZE_BYTES:
        return encoding_manager.resolve_text_encoding(path)
    if is_binary(str(path)):
        return None
    return encoding_manager.get_encoding(path)


class FlatFileReadExecutor(ToolExecutor[FlatFileReadAction, FlatFileReadObservation]):
    """Executor for the flat ``read`` tool."""

    def __init__(self, workspace_root: str, vision_enabled: bool = False):
        self.workspace_root = Path(workspace_root)
        self.vision_enabled = vision_enabled
        self._encoding_manager = EncodingManager()

    def __call__(
        self,
        action: FlatFileReadAction,
        conversation: "LocalConversation | None" = None,  # noqa: ARG002
    ) -> FlatFileReadObservation:
        try:
            resolved_path = resolve_file_path(self.workspace_root, action.path)
        except ValueError as exc:
            return FlatFileReadObservation.from_text(
                text=f"Error: {exc}", is_error=True
            )

        if not resolved_path.exists():
            return FlatFileReadObservation.from_text(
                text=f"Error: Path not found: {resolved_path}",
                is_error=True,
                path=str(resolved_path),
            )

        if resolved_path.is_dir():
            return self._read_directory(resolved_path, action)

        return self._read_file(resolved_path, action)

    def _read_directory(
        self, resolved_path: Path, action: FlatFileReadAction
    ) -> FlatFileReadObservation:
        offset = action.offset or 1
        limit = action.limit or DEFAULT_READ_DIR_LIMIT

        try:
            entries = sorted(
                (
                    f"{entry.name}/" if entry.is_dir() else entry.name
                    for entry in resolved_path.iterdir()
                ),
                key=str.lower,
            )
        except PermissionError:
            return FlatFileReadObservation.from_text(
                text=f"Error: Permission denied: {resolved_path}",
                is_error=True,
                path=str(resolved_path),
                is_directory=True,
            )
        except OSError as exc:
            return FlatFileReadObservation.from_text(
                text=f"Error listing directory {resolved_path}: {exc}",
                is_error=True,
                path=str(resolved_path),
                is_directory=True,
            )

        total = len(entries)
        if total == 0:
            return FlatFileReadObservation.from_text(
                text=f"Directory: {resolved_path} (empty directory)",
                path=str(resolved_path),
                is_directory=True,
                total_lines=0,
            )

        if offset > total:
            return FlatFileReadObservation.from_text(
                text=(
                    f"Error: Offset {offset} exceeds directory entry count ({total})."
                ),
                is_error=True,
                path=str(resolved_path),
                is_directory=True,
                total_lines=total,
            )

        start_idx = offset - 1
        end_idx = min(start_idx + limit, total)
        shown = entries[start_idx:end_idx]
        is_truncated = end_idx < total

        header = f"Directory: {resolved_path} ({total} entries"
        if is_truncated:
            header += f", showing {offset}-{end_idx}"
        header += ")"

        body = "\n".join(shown)
        if is_truncated:
            body += (
                f"\n\n(More entries available. Use read(path={action.path!r}, "
                f"offset={end_idx + 1}, limit={limit}) to see more.)"
            )

        return FlatFileReadObservation.from_text(
            text=f"{header}\n{body}",
            path=str(resolved_path),
            is_directory=True,
            total_lines=total,
            lines_shown=(offset, end_idx),
            is_truncated=is_truncated,
        )

    def _read_image(self, resolved_path: Path) -> FlatFileReadObservation:
        try:
            file_size = resolved_path.stat().st_size
            if file_size > MAX_FILE_SIZE_BYTES:
                return FlatFileReadObservation.from_text(
                    text=(
                        f"Error: Image file {resolved_path} is too large "
                        f"({file_size} bytes; limit is {MAX_FILE_SIZE_BYTES} bytes)."
                    ),
                    is_error=True,
                    path=str(resolved_path),
                )
            image_bytes = resolved_path.read_bytes()
        except OSError as exc:
            return FlatFileReadObservation.from_text(
                text=f"Error reading image {resolved_path}: {exc}",
                is_error=True,
                path=str(resolved_path),
            )

        mime_type, _ = mimetypes.guess_type(str(resolved_path))
        if not mime_type or not mime_type.startswith("image/"):
            mime_type = "image/png"
        encoded = base64.b64encode(image_bytes).decode("utf-8")
        return FlatFileReadObservation(
            content=[
                TextContent(text=f"Read image file: {resolved_path}"),
                ImageContent(image_urls=[f"data:{mime_type};base64,{encoded}"]),
            ],
            path=str(resolved_path),
        )

    def _read_file(
        self, resolved_path: Path, action: FlatFileReadAction
    ) -> FlatFileReadObservation:
        if self.vision_enabled and resolved_path.suffix.lower() in IMAGE_EXTENSIONS:
            return self._read_image(resolved_path)

        try:
            file_size = resolved_path.stat().st_size
        except OSError as exc:
            return FlatFileReadObservation.from_text(
                text=f"Error inspecting file {resolved_path}: {exc}",
                is_error=True,
                path=str(resolved_path),
            )

        if file_size == 0:
            if action.offset is not None and action.offset > 1:
                return FlatFileReadObservation.from_text(
                    text=(
                        f"Error: Offset {action.offset} is beyond file length "
                        "(0 lines)."
                    ),
                    is_error=True,
                    path=str(resolved_path),
                    total_lines=0,
                )
            return FlatFileReadObservation.from_text(
                text=f"Read file: {resolved_path} (empty file)",
                path=str(resolved_path),
                total_lines=0,
            )

        try:
            encoding = _detect_text_encoding(
                self._encoding_manager, resolved_path, file_size
            )
        except PermissionError:
            return FlatFileReadObservation.from_text(
                text=f"Error: Permission denied: {resolved_path}",
                is_error=True,
                path=str(resolved_path),
            )
        except OSError as exc:
            return FlatFileReadObservation.from_text(
                text=f"Error reading file {resolved_path}: {exc}",
                is_error=True,
                path=str(resolved_path),
            )

        if encoding is None:
            return FlatFileReadObservation.from_text(
                text=f"Error: Cannot read binary file: {resolved_path}",
                is_error=True,
                path=str(resolved_path),
            )

        offset = action.offset or 1
        limit = action.limit or DEFAULT_READ_LINE_LIMIT

        try:
            output_lines: list[str] = []
            bytes_used = 0
            total_lines = 0
            truncated_by_bytes = False
            has_more = False

            with open(resolved_path, encoding=encoding) as f:
                for line_no, raw_line in enumerate(f, start=1):
                    total_lines = line_no
                    if line_no < offset:
                        continue
                    if len(output_lines) >= limit:
                        has_more = True
                        if file_size > MAX_FILE_SIZE_BYTES:
                            break
                        continue
                    if truncated_by_bytes:
                        has_more = True
                        if file_size > MAX_FILE_SIZE_BYTES:
                            break
                        continue

                    line_text = raw_line.rstrip("\r\n")
                    if len(line_text) > MAX_READ_LINE_LENGTH:
                        line_text = (
                            line_text[:MAX_READ_LINE_LENGTH] + "... [line truncated]"
                        )
                    formatted = f"{line_no:6d}\t{line_text}"
                    line_bytes = len(formatted.encode("utf-8")) + 1
                    if output_lines and bytes_used + line_bytes > MAX_READ_BYTES:
                        truncated_by_bytes = True
                        has_more = True
                        if file_size > MAX_FILE_SIZE_BYTES:
                            break
                        continue
                    output_lines.append(formatted)
                    bytes_used += line_bytes
        except UnicodeDecodeError:
            return FlatFileReadObservation.from_text(
                text=f"Error: Cannot decode file as text: {resolved_path}",
                is_error=True,
                path=str(resolved_path),
            )
        except PermissionError:
            return FlatFileReadObservation.from_text(
                text=f"Error: Permission denied: {resolved_path}",
                is_error=True,
                path=str(resolved_path),
            )
        except OSError as exc:
            return FlatFileReadObservation.from_text(
                text=f"Error reading file {resolved_path}: {exc}",
                is_error=True,
                path=str(resolved_path),
            )

        if not output_lines:
            return FlatFileReadObservation.from_text(
                text=(
                    f"Error: Offset {offset} is beyond file length "
                    f"({total_lines} lines)."
                ),
                is_error=True,
                path=str(resolved_path),
                total_lines=total_lines,
            )

        end_line = offset + len(output_lines) - 1
        known_total = total_lines if file_size <= MAX_FILE_SIZE_BYTES else None
        is_truncated = has_more

        header = f"Read file: {resolved_path}"
        if is_truncated:
            if known_total is not None:
                header += f" (showing lines {offset}-{end_line} of {known_total})"
            else:
                header += f" (showing lines {offset}-{end_line}, more lines remain)"
            if truncated_by_bytes:
                header += " [output capped at 50 KB]"

        body = "\n".join(output_lines)
        if is_truncated:
            body += (
                f"\n\n(More lines available. Use read(path={action.path!r}, "
                f"offset={end_line + 1}, limit={limit}) to read more.)"
            )

        return FlatFileReadObservation.from_text(
            text=f"{header}\n{body}",
            path=str(resolved_path),
            total_lines=known_total,
            lines_shown=(offset, end_line),
            is_truncated=is_truncated,
        )


class FlatFileEditExecutor(ToolExecutor[FlatFileEditAction, FlatFileEditObservation]):
    """Executor for the flat ``edit`` tool."""

    def __init__(self, workspace_root: str):
        self.workspace_root = Path(workspace_root)
        self._encoding_manager = EncodingManager()

    def __call__(
        self,
        action: FlatFileEditAction,
        conversation: "LocalConversation | None" = None,  # noqa: ARG002
    ) -> FlatFileEditObservation:
        try:
            resolved_path = resolve_file_path(self.workspace_root, action.path)
        except ValueError as exc:
            return FlatFileEditObservation.from_text(
                text=f"Error: {exc}", is_error=True
            )

        if action.old_string == "":
            return FlatFileEditObservation.from_text(
                text=(
                    "Error: old_string must be non-empty. "
                    "Use the write tool to create or overwrite a file."
                ),
                is_error=True,
                path=str(resolved_path),
            )

        if action.old_string == action.new_string:
            return FlatFileEditObservation.from_text(
                text="Error: old_string and new_string must differ.",
                is_error=True,
                path=str(resolved_path),
            )

        if not resolved_path.exists():
            return FlatFileEditObservation.from_text(
                text=(
                    f"Error: File not found: {resolved_path}. "
                    "Use the write tool to create a new file."
                ),
                is_error=True,
                path=str(resolved_path),
            )

        if resolved_path.is_dir():
            return FlatFileEditObservation.from_text(
                text=f"Error: Path is a directory, not a file: {resolved_path}",
                is_error=True,
                path=str(resolved_path),
            )

        try:
            file_size = resolved_path.stat().st_size
            if file_size > MAX_FILE_SIZE_BYTES:
                return FlatFileEditObservation.from_text(
                    text=(
                        f"Error: File {resolved_path} is too large to edit "
                        f"({file_size} bytes; limit is {MAX_FILE_SIZE_BYTES} bytes)."
                    ),
                    is_error=True,
                    path=str(resolved_path),
                )
            encoding = self._encoding_manager.resolve_text_encoding(resolved_path)
            if encoding is None:
                return FlatFileEditObservation.from_text(
                    text=(
                        f"Error: Cannot edit binary or undecodable file: "
                        f"{resolved_path}"
                    ),
                    is_error=True,
                    path=str(resolved_path),
                )
            with open(resolved_path, encoding=encoding, newline="") as f:
                old_content = f.read()
        except PermissionError:
            return FlatFileEditObservation.from_text(
                text=f"Error: Permission denied: {resolved_path}",
                is_error=True,
                path=str(resolved_path),
            )
        except (OSError, UnicodeDecodeError) as exc:
            return FlatFileEditObservation.from_text(
                text=f"Error reading file {resolved_path}: {exc}",
                is_error=True,
                path=str(resolved_path),
            )

        target_old = action.old_string
        target_new = action.new_string
        occurrences = old_content.count(target_old)

        # Match LF old_string against CRLF files without corrupting line endings.
        if occurrences == 0 and "\r\n" in old_content and "\r\n" not in target_old:
            crlf_old = target_old.replace("\n", "\r\n")
            crlf_count = old_content.count(crlf_old)
            if crlf_count > 0:
                target_old = crlf_old
                target_new = target_new.replace("\r\n", "\n").replace("\n", "\r\n")
                occurrences = crlf_count

        if occurrences == 0:
            return FlatFileEditObservation.from_text(
                text=(
                    f"Error: old_string not found in {resolved_path}. "
                    "Use read to verify the exact text and indentation."
                ),
                is_error=True,
                path=str(resolved_path),
            )

        if occurrences > 1 and not action.replace_all:
            return FlatFileEditObservation.from_text(
                text=(
                    f"Error: Found {occurrences} occurrences of old_string in "
                    f"{resolved_path}. Include more surrounding context to make it "
                    "unique, or set replace_all=true."
                ),
                is_error=True,
                path=str(resolved_path),
            )

        first_index = old_content.find(target_old)
        if action.replace_all:
            new_content = old_content.replace(target_old, target_new)
            replacements_made = occurrences
        else:
            new_content = old_content.replace(target_old, target_new, 1)
            replacements_made = 1

        try:
            _atomic_write_text(
                resolved_path,
                new_content,
                encoding=encoding,
                newline="",
            )
        except PermissionError:
            return FlatFileEditObservation.from_text(
                text=f"Error: Permission denied: {resolved_path}",
                is_error=True,
                path=str(resolved_path),
            )
        except OSError as exc:
            return FlatFileEditObservation.from_text(
                text=f"Error writing file {resolved_path}: {exc}",
                is_error=True,
                path=str(resolved_path),
            )

        snippet = _format_edit_snippet(new_content, first_index, target_new)
        summary = (
            f"Successfully edited {resolved_path} ({replacements_made} replacement(s))."
        )
        if snippet:
            summary += f"\n{snippet}"

        return FlatFileEditObservation.from_text(
            text=summary,
            path=str(resolved_path),
            replacements_made=replacements_made,
            old_content=old_content,
            new_content=new_content,
        )


def _format_edit_snippet(new_content: str, first_index: int, target_new: str) -> str:
    """Return a short line-numbered snippet around the first applied edit."""
    start_line = new_content[:first_index].count("\n") + 1
    inserted_lines = target_new.count("\n")
    lines = new_content.splitlines()
    if not lines:
        return ""
    window_start = max(1, start_line - _EDIT_SNIPPET_CONTEXT_LINES)
    window_end = min(
        len(lines), start_line + inserted_lines + _EDIT_SNIPPET_CONTEXT_LINES
    )
    return "\n".join(
        f"{line_no:6d}\t{lines[line_no - 1]}"
        for line_no in range(window_start, window_end + 1)
    )


class FlatFileWriteExecutor(
    ToolExecutor[FlatFileWriteAction, FlatFileWriteObservation]
):
    """Executor for the flat ``write`` tool."""

    def __init__(self, workspace_root: str):
        self.workspace_root = Path(workspace_root)
        self._encoding_manager = EncodingManager()

    def __call__(
        self,
        action: FlatFileWriteAction,
        conversation: "LocalConversation | None" = None,  # noqa: ARG002
    ) -> FlatFileWriteObservation:
        try:
            resolved_path = resolve_file_path(self.workspace_root, action.path)
        except ValueError as exc:
            return FlatFileWriteObservation.from_text(
                text=f"Error: {exc}", is_error=True
            )

        if resolved_path.exists() and resolved_path.is_dir():
            return FlatFileWriteObservation.from_text(
                text=f"Error: Path is a directory, not a file: {resolved_path}",
                is_error=True,
                path=str(resolved_path),
            )

        is_new_file = not resolved_path.exists()
        old_content: str | None = None
        if not is_new_file:
            try:
                if resolved_path.stat().st_size <= MAX_DIFF_OLD_CONTENT_BYTES:
                    encoding = self._encoding_manager.resolve_text_encoding(
                        resolved_path
                    )
                    if encoding is not None:
                        with open(resolved_path, encoding=encoding) as f:
                            old_content = f.read()
            except (OSError, UnicodeDecodeError):
                old_content = None

        try:
            resolved_path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(resolved_path, action.content, encoding="utf-8")
        except PermissionError:
            return FlatFileWriteObservation.from_text(
                text=f"Error: Permission denied: {resolved_path}",
                is_error=True,
                path=str(resolved_path),
            )
        except OSError as exc:
            return FlatFileWriteObservation.from_text(
                text=f"Error writing file {resolved_path}: {exc}",
                is_error=True,
                path=str(resolved_path),
            )

        verb = "Created" if is_new_file else "Updated"
        line_count = len(action.content.splitlines())
        return FlatFileWriteObservation.from_text(
            text=f"{verb} file: {resolved_path} ({line_count} lines)",
            path=str(resolved_path),
            is_new_file=is_new_file,
            old_content=old_content,
            new_content=action.content,
        )
