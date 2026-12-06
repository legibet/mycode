"""The CLI's built-in tools: ``read`` / ``write`` / ``edit`` / ``bash``.

Regular :class:`ToolSpec` values built on the SDK tool runtime. ``bash``
streams live output through ``ctx.emit``, spills large output to
``ctx.deps.tool_output_dir``, and on cancellation kills its process group and
returns the captured partial output.
"""

from __future__ import annotations

import asyncio
import codecs
import locale
import os
import re
import shlex
import shutil
import signal
from base64 import b64encode
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from difflib import SequenceMatcher, unified_diff
from io import BytesIO
from pathlib import Path
from typing import BinaryIO, Literal, TextIO
from uuid import uuid4

from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field

from mycode.attachments import SUPPORTED_IMAGE_MIME_TYPES, detect_image_mime_type
from mycode.messages import image_block, text_block
from mycode.tools import ToolContext, ToolExecutionResult, ToolSpec, tool
from mycode_cli.background import BackgroundJob, BackgroundJobs
from mycode_cli.workspace import CliDeps, resolve_path

# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------

DEFAULT_MAX_LINES = 2000
DEFAULT_MAX_BYTES = 50 * 1024
READ_MAX_LINE_CHARS = 2000
_READ_SKIP_CHUNK_CHARS = 64 * 1024
# The most text one read returns to code, which gets it whole or not at all.
CODE_READ_MAX_CHARS = 5_000_000
# An image or PDF file larger than this does not enter the context.
MAX_MEDIA_BYTES = 20 * 1024 * 1024
MAX_IMAGE_SIDE = 2000
# 5 MB once base64-encoded.
MAX_IMAGE_BYTES = 3_750_000
BASH_TIMEOUT_SECONDS = 120
_BASH_READ_CHUNK_SIZE = 64 * 1024
_HIGHLIGHT_CONTEXT_LINES = 40
_HIGHLIGHT_CONTEXT_CHARS = 4000


# ---------------------------------------------------------------------------
# read
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TextWindow:
    """One bounded read of a text file: the lines that fit and what was left out."""

    text: str
    start_line: int
    # Lines consumed from the top of the file, skipped ones included.
    lines_read: int
    # First line not shown because a line or byte limit was reached.
    next_offset: int | None
    first_shortened_line: int | None
    shortened_lines: int

    @property
    def partial(self) -> bool:
        """Whether part of the file from ``start_line`` on is not in ``text``."""

        return self.next_offset is not None or self.shortened_lines > 0

    def render(self, path: Path) -> str:
        """Return ``text`` followed by notices telling the model how to read what was left out of ``path``."""

        parts = [self.text] if self.text else []
        if self.next_offset is not None:
            parts.append(
                f"[Showing lines {self.start_line}-{self.next_offset - 1} of {path}. "
                + f"Use read with offset={self.next_offset} to continue.]"
            )
        if self.first_shortened_line is not None:
            quoted = shlex.quote(str(path))
            line = self.first_shortened_line
            prefix = f"[Line {line} was shortened to {READ_MAX_LINE_CHARS} chars."
            if self.shortened_lines > 1:
                prefix = (
                    f"[{self.shortened_lines} lines were shortened to {READ_MAX_LINE_CHARS} chars. "
                    f"First shortened line: {line}."
                )
            parts.append(
                f"{prefix}\n"
                + "Use bash to inspect it in bytes:\n"
                + f"sed -n '{line}p' {quoted} | head -c 2000\n"
                + f"sed -n '{line}p' {quoted} | tail -c +2001 | head -c 2000]"
            )
        return "\n\n".join(parts)


def read_text_window(file: TextIO, *, offset: int = 1, limit: int = DEFAULT_MAX_LINES) -> TextWindow:
    """Read up to ``limit`` lines from 1-indexed ``offset``, capped at ``DEFAULT_MAX_BYTES`` of UTF-8.

    At most ``READ_MAX_LINE_CHARS + 1`` chars of a line are held at once; longer
    lines are shortened. Reading stops once the window is full, without
    scanning the line that did not fit.
    """

    lines: list[str] = []
    size = 0
    lines_read = 0
    next_offset: int | None = None
    first_shortened_line: int | None = None
    shortened_lines = 0
    while True:
        if len(lines) >= limit:
            # Probe one char instead of reading a possibly huge next line.
            if file.read(1):
                next_offset = lines_read + 1
            break
        head = file.readline(READ_MAX_LINE_CHARS + 1)
        if not head:
            break
        lines_read += 1
        shortened = not head.endswith("\n") and len(head) > READ_MAX_LINE_CHARS
        if lines_read < offset:
            if shortened:
                _skip_line(file)
            continue
        line = head[:READ_MAX_LINE_CHARS] + " ... [line truncated]" if shortened else head.rstrip("\r\n")
        line_bytes = len(line.encode("utf-8")) + 1
        # A shortened line is at most a few KB, so the first line always fits.
        if size + line_bytes > DEFAULT_MAX_BYTES:
            next_offset = lines_read
            break
        if shortened:
            _skip_line(file)
            first_shortened_line = first_shortened_line or lines_read
            shortened_lines += 1
        lines.append(line)
        size += line_bytes
    return TextWindow(
        text="\n".join(lines),
        start_line=offset,
        lines_read=lines_read,
        next_offset=next_offset,
        first_shortened_line=first_shortened_line,
        shortened_lines=shortened_lines,
    )


def _skip_line(file: TextIO) -> None:
    """Consume the rest of the current line in bounded chunks."""

    while (rest := file.readline(_READ_SKIP_CHUNK_CHARS)) and not rest.endswith("\n"):
        pass


def fit_image(data: bytes) -> tuple[bytes, str]:
    """Return ``data`` as an image the model can take, with its MIME type.

    A PNG, JPEG, GIF or WebP image within ``MAX_IMAGE_SIDE`` and
    ``MAX_IMAGE_BYTES`` is returned unchanged. Any other image is scaled down
    to ``MAX_IMAGE_SIDE`` if it is larger and re-encoded as JPEG. Raises
    ``ValueError`` with the reason when ``data`` is over ``MAX_MEDIA_BYTES``,
    cannot be decoded, or is still over ``MAX_IMAGE_BYTES`` as that JPEG.
    """

    if len(data) > MAX_MEDIA_BYTES:
        raise ValueError(f"the file is larger than {MAX_MEDIA_BYTES // 2**20} MB")
    try:
        image = Image.open(BytesIO(data))
        mime_type = Image.MIME.get(image.format or "")
        if (
            mime_type in SUPPORTED_IMAGE_MIME_TYPES
            and max(image.size) <= MAX_IMAGE_SIDE
            and len(data) <= MAX_IMAGE_BYTES
        ):
            # Opening reads only the header; loading fails on a truncated file.
            image.load()
            return data, mime_type
        image = ImageOps.exif_transpose(image)
        image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
        # JPEG has no transparency: transparent areas become white.
        image = image.convert("RGBA")
        flat = Image.new("RGB", image.size, "white")
        flat.paste(image, mask=image.getchannel("A"))
        output = BytesIO()
        flat.save(output, "JPEG", quality=85)
    except Exception as exc:
        # Pillow raises errors of many types on a damaged file.
        raise ValueError("the image could not be decoded") from exc
    if output.tell() > MAX_IMAGE_BYTES:
        raise ValueError("the image is still too large after scaling down")
    return output.getvalue(), "image/jpeg"


def _read_lines(file: TextIO, offset: int, limit: int | None) -> str | None:
    """Return ``limit`` lines from 1-indexed ``offset`` as they are in the file, or all of them to its end.

    ``None`` when that is more than ``CODE_READ_MAX_CHARS``, which is also the most held at once.
    """

    for _ in range(offset - 1):
        _skip_line(file)
    lines: list[str] = []
    size = 0
    while limit is None or len(lines) < limit:
        # One char more than there is room for tells a line that does not fit from one that does.
        line = file.readline(CODE_READ_MAX_CHARS - size + 1)
        if not line:
            break
        size += len(line)
        if size > CODE_READ_MAX_CHARS:
            return None
        lines.append(line)
    return "".join(lines)


def _read(ctx: ToolContext[CliDeps], path: str, offset: int, limit: int) -> ToolExecutionResult:
    """Read an image, or the lines of a text file that fit a model's context, with notices of what was left out."""

    file_path = resolve_path(path, cwd=ctx.deps.cwd)

    if detect_image_mime_type(file_path):
        if not ctx.supports_image_input:
            return ToolExecutionResult(
                output="error: image input is not supported by the current model",
                is_error=True,
            )
        try:
            with file_path.open("rb") as f:
                image, mime_type = fit_image(f.read(MAX_MEDIA_BYTES + 1))
        except FileNotFoundError:
            return ToolExecutionResult(output=f"error: file not found: {path}", is_error=True)
        except ValueError as exc:
            return ToolExecutionResult(output=f"error: cannot read image: {exc}", is_error=True)
        except Exception as exc:
            return ToolExecutionResult(output=f"error: failed to read file: {exc}", is_error=True)
        summary = f"Read image file [{mime_type}]"
        return ToolExecutionResult(
            output=summary,
            content=[
                text_block(summary),
                image_block(b64encode(image).decode("ascii"), mime_type=mime_type, name=file_path.name),
            ],
        )

    start_line = max(offset, 1)
    line_limit = limit if limit > 0 else DEFAULT_MAX_LINES
    try:
        with file_path.open("r", encoding="utf-8") as f:
            window = read_text_window(f, offset=start_line, limit=line_limit)
    except FileNotFoundError:
        return ToolExecutionResult(output=f"error: file not found: {path}", is_error=True)
    except IsADirectoryError:
        return ToolExecutionResult(output=f"error: not a file: {path}", is_error=True)
    except UnicodeDecodeError:
        return ToolExecutionResult(output=f"error: file is not valid utf-8 text: {path}", is_error=True)
    except Exception as exc:
        return ToolExecutionResult(output=f"error: failed to read file: {exc}", is_error=True)

    if window.lines_read < start_line and not (window.lines_read == 0 and start_line == 1):
        return ToolExecutionResult(
            output=f"error: offset {offset} beyond end of file ({window.lines_read} lines)",
            is_error=True,
        )

    return ToolExecutionResult(output=window.render(file_path))


@tool(
    name="read",
    description=("Read a UTF-8 text file or an image. Use offset and limit to read large text files in sections."),
    parameters={
        "path": "File path, relative to the working directory or absolute.",
        "offset": "1-indexed starting line. Defaults to 1.",
        "limit": "Maximum number of lines to return. Defaults to 2000.",
    },
    parallel_safe=True,
)
def read_tool(
    ctx: ToolContext[CliDeps],
    path: str,
    offset: int = 1,
    limit: int = DEFAULT_MAX_LINES,
) -> ToolExecutionResult:
    """Read a UTF-8 text file or a supported image file.

    Offset is 1-indexed. Limit caps the number of lines returned.
    """

    return _read(ctx, path, offset, limit)


@tool(
    name="read",
    description=(
        "Read a UTF-8 text file or an image. Returns the text as it is in the file: all of it, or limit lines "
        f"from offset. More than {CODE_READ_MAX_CHARS:,} characters is an error; read such a file in sections."
    ),
    parameters={
        "path": "File path, relative to the working directory or absolute.",
        "offset": "1-indexed starting line. Defaults to 1.",
        "limit": "Number of lines to return. Defaults to all of them, to the end of the file.",
    },
    parallel_safe=True,
)
def code_read_tool(
    ctx: ToolContext[CliDeps],
    path: str,
    offset: int = 1,
    limit: int | None = None,
) -> ToolExecutionResult:
    """``read`` as code calls it: the value is the text itself, complete or an error.

    ``read_tool`` cuts the text to fit a model's context and adds notices to
    it, which code would take for the file's content. The output, for UIs, is
    still what ``read_tool`` shows.
    """

    if limit is not None and limit <= 0:
        limit = None
    shown = _read(ctx, path, offset, limit or DEFAULT_MAX_LINES)
    if shown.is_error or shown.content is not None:
        return shown
    try:
        with resolve_path(path, cwd=ctx.deps.cwd).open("r", encoding="utf-8") as f:
            text = _read_lines(f, max(offset, 1), limit)
    except UnicodeDecodeError:
        return ToolExecutionResult(output=f"error: file is not valid utf-8 text: {path}", is_error=True)
    except OSError as exc:
        return ToolExecutionResult(output=f"error: failed to read file: {exc}", is_error=True)
    if text is None:
        return ToolExecutionResult(
            output=f"error: more than {CODE_READ_MAX_CHARS:,} characters to return; "
            + "read the file in sections with offset and limit",
            is_error=True,
        )
    return replace(shown, value=text)


# ---------------------------------------------------------------------------
# write
# ---------------------------------------------------------------------------


def _atomic_write_text(path: Path, content: str, *, crlf: bool = False) -> None:
    if crlf:
        content = content.replace("\r\n", "\n").replace("\n", "\r\n")
    tmp = path.with_name(f".{uuid4().hex}.tmp")
    file = tmp.open("x", encoding="utf-8", newline="" if crlf else None)
    try:
        with file:
            file.write(content)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


@tool(
    name="write",
    description=(
        "Create or completely overwrite a UTF-8 text file, creating parent directories as needed. "
        "Use edit for targeted changes to existing files."
    ),
    parameters={
        "path": "File path, relative to the working directory or absolute.",
        "content": "File content.",
    },
)
def write_tool(ctx: ToolContext[CliDeps], path: str, content: str) -> ToolExecutionResult:
    file_path = resolve_path(path, cwd=ctx.deps.cwd)
    try:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(file_path, content)
    except Exception as exc:
        return ToolExecutionResult(output=f"error: failed to write file: {exc}", is_error=True)
    return ToolExecutionResult(output=f"Wrote {path}")


# ---------------------------------------------------------------------------
# edit
# ---------------------------------------------------------------------------


class EditEntry(BaseModel):
    """One text replacement for the edit tool."""

    model_config = ConfigDict(extra="forbid", validate_by_name=True, validate_by_alias=True)

    old_text: str = Field(alias="oldText", description="Text to replace; it must be unique in the original file.")
    new_text: str = Field(alias="newText", description="Replacement text. Empty text deletes the match.")


def _closest_line_hint(text: str, needle: str) -> str | None:
    needle_clean = needle.strip()
    if not needle_clean:
        return None

    best_ratio = 0.0
    best_line = ""
    for line in text.splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        ratio = SequenceMatcher(None, needle_clean, candidate).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_line = candidate
            if ratio >= 1.0:
                break

    if best_ratio < 0.6 or not best_line:
        return None

    if len(best_line) > 120:
        return best_line[:117] + "..."
    return best_line


def _normalize_text(text: str) -> tuple[str, list[int]]:
    """Normalize text while preserving a map back to original offsets."""

    parts: list[str] = []
    imap: list[int] = []
    pos = 0
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        trimmed = content.rstrip(" \t")
        parts.append(trimmed)
        imap.extend(range(pos, pos + len(trimmed)))
        eol = line[len(content) :]
        if eol:
            parts.append("\n")
            imap.append(pos + len(content))
        pos += len(line)

    return "".join(parts), imap


def _highlight_context(patch_body: list[str], old_lines: list[str], new_lines: list[str]) -> list[dict[str, str]]:
    """The text before each hunk in the old and the new file, one entry per hunk.

    A hunk can start inside a multi-line string or comment; the UI feeds this
    text to the highlighter first so each side starts in its own state. The
    window is whole lines, at most 40 lines and 4000 characters, so a construct
    opened further up is still missed.
    """

    def text_before(lines: list[str], hunk_range: str) -> str:
        # A range is "start,length" (",1" omitted); an empty range's start is
        # the line before it.
        start, _, length = hunk_range.partition(",")
        end = int(start) if length == "0" else int(start) - 1
        context = lines[max(0, end - _HIGHLIGHT_CONTEXT_LINES) : end]
        while len("\n".join(context)) > _HIGHLIGHT_CONTEXT_CHARS:
            context.pop(0)
        return "\n".join(context)

    contexts: list[dict[str, str]] = []
    for line in patch_body:
        if line.startswith("@@"):
            old_range, new_range = line.split()[1:3]  # "@@ -a,b +c,d @@"
            contexts.append(
                {
                    "old": text_before(old_lines, old_range[1:]),
                    "new": text_before(new_lines, new_range[1:]),
                }
            )
    return contexts


@tool(
    name="edit",
    description=(
        "Apply one or more non-overlapping replacements to a UTF-8 text file. "
        "Each oldText must identify one unique region in the original file, "
        "and all replacements are applied together. "
        "For multiple disjoint changes in one file, use one call with multiple edits."
    ),
    parameters={
        "path": "File path, relative to the working directory or absolute.",
        "edits": "Replacements to apply.",
    },
)
def edit_tool(ctx: ToolContext[CliDeps], path: str, edits: list[EditEntry]) -> ToolExecutionResult:
    """Replace one or more unique snippets in a file.

    Edits all match against the original file content. Exact match is tried
    first; a conservative fuzzy fallback tolerates line-ending and trailing-
    whitespace differences while only replacing the matched region.
    """

    file_path = resolve_path(path, cwd=ctx.deps.cwd)
    if not edits:
        return ToolExecutionResult(output="error: edits must not be empty", is_error=True)

    multi = len(edits) > 1
    for i, entry in enumerate(edits):
        old_text = entry.old_text
        new_text = entry.new_text
        pfx = f"edits[{i}]: " if multi else ""
        if not old_text:
            return ToolExecutionResult(output=f"error: {pfx}oldText must not be empty", is_error=True)
        if old_text == new_text:
            return ToolExecutionResult(output=f"error: {pfx}oldText and newText are identical", is_error=True)

    try:
        read_mtime_ns = file_path.stat().st_mtime_ns
        with file_path.open("r", encoding="utf-8", newline="") as file:
            text = file.read()
    except FileNotFoundError:
        return ToolExecutionResult(output=f"error: file not found: {path}", is_error=True)
    except IsADirectoryError:
        return ToolExecutionResult(output=f"error: not a file: {path}", is_error=True)
    except Exception as exc:
        return ToolExecutionResult(output=f"error: failed to read file: {exc}", is_error=True)

    matches: list[tuple[int, int, str, int]] = []
    normalized: tuple[str, list[int]] | None = None

    for i, entry in enumerate(edits):
        old_text = entry.old_text
        new_text = entry.new_text
        pfx = f"edits[{i}]: " if multi else ""

        exact_count = text.count(old_text)
        if exact_count == 1:
            pos = text.index(old_text)
            matches.append((pos, pos + len(old_text), new_text, i))
            continue
        if exact_count > 1:
            return ToolExecutionResult(
                output=f"error: {pfx}oldText occurs {exact_count} times; provide a more specific oldText",
                is_error=True,
            )

        if normalized is None:
            normalized = _normalize_text(text)
        norm_text, norm_imap = normalized
        norm_old, _ = _normalize_text(old_text)

        norm_count = norm_text.count(norm_old)
        if norm_count == 0:
            hint = _closest_line_hint(text, old_text)
            msg = f"error: {pfx}oldText not found"
            if hint:
                msg += f". closest line: {hint}"
            return ToolExecutionResult(output=msg, is_error=True)
        if norm_count > 1:
            return ToolExecutionResult(
                output=(
                    f"error: {pfx}oldText occurs {norm_count} times after normalization; "
                    "provide a more specific oldText"
                ),
                is_error=True,
            )

        idx = norm_text.find(norm_old)
        # Normalized matching tolerates whitespace drift; replacement still
        # uses original offsets so untouched content is preserved exactly.
        orig_start = norm_imap[idx]
        end_idx = idx + len(norm_old)
        orig_end = norm_imap[end_idx] if end_idx < len(norm_imap) else len(text)
        matches.append((orig_start, orig_end, new_text, i))

    matches.sort(key=lambda m: m[0])
    for j in range(1, len(matches)):
        _, prev_end, _, prev_i = matches[j - 1]
        curr_start, _, _, curr_i = matches[j]
        if prev_end > curr_start:
            return ToolExecutionResult(
                output=f"error: edits[{prev_i}] and edits[{curr_i}] overlap",
                is_error=True,
            )

    parts: list[str] = []
    cursor = 0
    for start, end, new_text, _ in matches:
        parts.extend((text[cursor:start], new_text))
        cursor = end
    parts.append(text[cursor:])
    updated = "".join(parts)

    if updated == text:
        return ToolExecutionResult(output="error: edits produced no changes", is_error=True)

    try:
        if file_path.stat().st_mtime_ns != read_mtime_ns:
            return ToolExecutionResult(
                output="error: file changed while editing; read it again and retry",
                is_error=True,
            )
        _atomic_write_text(file_path, updated, crlf="\r\n" in text)
    except Exception as exc:
        return ToolExecutionResult(output=f"error: failed to write file: {exc}", is_error=True)

    # The UI renders this standard patch directly; stats are counted from the
    # same patch so TUI and web show the same +N/-N numbers.
    old_lines = text.splitlines()
    new_lines = updated.splitlines()
    patch_lines = list(
        unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            n=3,
            lineterm="",
        )
    )
    patch = "\n".join(patch_lines)
    if patch:
        patch += "\n"
    patch_body = patch_lines[2:]
    added_lines = sum(1 for line in patch_body if line.startswith("+"))
    removed_lines = sum(1 for line in patch_body if line.startswith("-"))

    summary = f"Updated {path}" if len(edits) == 1 else f"Updated {path} ({len(edits)} edits)"
    return ToolExecutionResult(
        output=summary,
        metadata={
            "patch": patch,
            "highlight_context": _highlight_context(patch_body, old_lines, new_lines),
            "added_lines": added_lines,
            "removed_lines": removed_lines,
        },
    )


# ---------------------------------------------------------------------------
# bash
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Truncation:
    # What was cut: earlier lines over the line limit, earlier output over the
    # byte limit, or the start of a final line over the byte limit; None when nothing was.
    truncated_by: Literal["lines", "bytes", "final_line"] | None
    output_lines: int


def truncate_tail(text: str) -> tuple[str, Truncation]:
    """Keep the trailing lines that fit the display line and byte limits.

    Lines end at ``\\n`` only, as in the bash line counts, so ``\\r`` progress
    updates stay on their line.
    """

    lines = [raw_line.rstrip("\r\n") for raw_line in re.findall(r"[^\n]*\n|[^\n]+", text)]
    out_lines: list[str] = []
    out_bytes = 0
    sliced = False

    for line in reversed(lines):
        if len(out_lines) >= DEFAULT_MAX_LINES:
            break
        # Bytes as shown: the line plus the "\n" joining it to the lines kept after it.
        sep = 1 if out_lines else 0
        line_bytes = len(line.encode("utf-8")) + sep
        if out_bytes + line_bytes > DEFAULT_MAX_BYTES:
            # An oversized line is sliced rather than dropped whole, so the
            # result carries the full byte budget even when one line dominates.
            budget = DEFAULT_MAX_BYTES - out_bytes - sep
            if budget > 0:
                encoded = line.encode("utf-8")
                out_lines.append(encoded[-budget:].decode("utf-8", errors="ignore"))
                sliced = True
            break
        out_lines.append(line)
        out_bytes += line_bytes

    out_lines.reverse()
    content = "\n".join(out_lines)

    truncated_by: Literal["lines", "bytes", "final_line"] | None
    if sliced:
        truncated_by = "final_line" if len(out_lines) == 1 else "bytes"
    elif len(out_lines) == len(lines):
        truncated_by = None
    elif len(out_lines) == DEFAULT_MAX_LINES:
        truncated_by = "lines"
    else:
        truncated_by = "bytes"

    return content, Truncation(truncated_by=truncated_by, output_lines=len(out_lines))


@dataclass(frozen=True)
class _BashOutputSnapshot:
    content: str
    truncation: Truncation
    total_lines: int
    full_output_path: Path | None


class _BashOutputAccumulator:
    """Capture raw command output while keeping a bounded display tail.

    The log is written once the decoded output, line terminators included,
    exceeds the line or byte limit. ``truncate_tail`` counts only the text it
    shows, which is never more, so a truncated result always has a log.
    """

    def __init__(self, log_path: Path):
        self.log_path = log_path
        encoding = locale.getpreferredencoding(False)
        self.decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
        self.raw_chunks: list[bytes] = []
        self.tail_text = ""
        self.tail_bytes = 0
        self.total_bytes = 0
        self.completed_lines = 0
        self.has_open_line = False
        self.log_file: BinaryIO | None = None
        self.finished = False

    def append(self, chunk: bytes) -> str:
        if self.finished:
            raise RuntimeError("cannot append after bash output is finished")

        text = self.decoder.decode(chunk)
        self._append_text(text)

        if self.log_file is None:
            self.raw_chunks.append(chunk)
            if self._needs_full_log():
                self.open_log()
        else:
            self.log_file.write(chunk)
            self.log_file.flush()
        return text

    def finish(self) -> str:
        if self.finished:
            return ""

        self.finished = True
        text = self.decoder.decode(b"", final=True)
        self._append_text(text)
        if self.log_file is None and self._needs_full_log():
            self.open_log()
        return text

    def snapshot(self) -> _BashOutputSnapshot:
        content, truncation = truncate_tail(self.tail_text)
        return _BashOutputSnapshot(
            content=content,
            truncation=truncation,
            total_lines=self.completed_lines + int(self.has_open_line),
            full_output_path=self.log_path if self.log_file is not None else None,
        )

    def close(self) -> None:
        if self.log_file is not None:
            with suppress(Exception):
                self.log_file.close()
            self.log_file = None

    def _append_text(self, text: str) -> None:
        if not text:
            return

        encoded_bytes = len(text.encode("utf-8"))
        self.total_bytes += encoded_bytes
        self.tail_text += text
        self.tail_bytes += encoded_bytes
        if self.tail_bytes > DEFAULT_MAX_BYTES * 4:
            self._trim_tail()

        self.completed_lines += text.count("\n")
        self.has_open_line = not text.endswith("\n")

    def _trim_tail(self) -> None:
        encoded = self.tail_text.encode("utf-8")
        start = len(encoded) - DEFAULT_MAX_BYTES * 2
        while start < len(encoded) and encoded[start] & 0xC0 == 0x80:
            start += 1
        self.tail_text = encoded[start:].decode("utf-8", errors="replace")
        self.tail_bytes = len(self.tail_text.encode("utf-8"))

    def _needs_full_log(self) -> bool:
        return (
            self.total_bytes > DEFAULT_MAX_BYTES or self.completed_lines + int(self.has_open_line) > DEFAULT_MAX_LINES
        )

    def open_log(self) -> None:
        """Start writing raw output to the log file, beginning with what was captured so far."""

        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_file = self.log_path.open("wb")
        for chunk in self.raw_chunks:
            self.log_file.write(chunk)
        self.log_file.flush()
        self.raw_chunks = []


def _format_bash_output(snapshot: _BashOutputSnapshot) -> str:
    result = snapshot.content.strip() or "(empty)"
    truncated_by = snapshot.truncation.truncated_by
    if truncated_by is None:
        return result

    match truncated_by:
        case "final_line":
            summary = "Showing the last 50KB of the final output line."
            action = "Use Bash byte-range commands to inspect the complete line."
        case "lines":
            summary = f"Showing the last {snapshot.truncation.output_lines} of {snapshot.total_lines} lines."
            action = "Use read with offset to inspect earlier lines."
        case "bytes":
            summary = "Showing the last 50KB of output."
            action = "Use read to inspect omitted output."

    path = f" Full output: {snapshot.full_output_path}." if snapshot.full_output_path is not None else ""
    return f"{result}\n\n[Output truncated: {summary}{path} {action}]"


def _kill_proc_tree(proc: asyncio.subprocess.Process) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except Exception:
        with suppress(Exception):
            proc.kill()


# bash as a function in code mode: what a call returns depends on ``background``, which a
# JSON schema cannot say. The tool sets ``ToolExecutionResult.value`` to match.
_BASH_STUB = f"""\
class BashResult(TypedDict):
    # Combined stdout and stderr; only the end of it when truncated.
    output: str
    # A non-zero exit code does not raise.
    exit_code: int
    truncated: bool
    # The file holding the complete output when it was truncated.
    log_path: str | None

class BashJob(TypedDict):
    job_id: str
    pid: int
    # The file the command's output is written to.
    log_path: str

@overload
async def bash(command: str, *, timeout: int = {BASH_TIMEOUT_SECONDS}, background: Literal[False] = False) -> BashResult: ...
@overload
async def bash(command: str, *, timeout: int = {BASH_TIMEOUT_SECONDS}, background: Literal[True]) -> BashJob: ...
"""


@tool(
    name="bash",
    description=(
        "Run a bash command in the session working directory. "
        "Large output returns the tail and saves the full log to a file. "
        "With background=true the command keeps running after this call returns; its result "
        "is delivered to you when it exits, even after your turn ends."
    ),
    parameters={
        "command": "Bash command.",
        "timeout": "Timeout in seconds. Defaults to 120. Ignored for background commands.",
        "background": (
            "Run the command in the background and return at once. Use it for long commands "
            "you do not need to wait for (test suites, builds, servers). You receive the result "
            "when the command exits: do not poll, and end your turn if nothing else is left to do. "
            "Read the log file for interim output."
        ),
    },
    streams_output=True,
)
async def bash_tool(
    ctx: ToolContext[CliDeps],
    command: str,
    timeout: int = BASH_TIMEOUT_SECONDS,  # noqa: ASYNC109
    background: bool = False,
) -> ToolExecutionResult:
    """Run a command with ``bash -c`` and return combined stdout/stderr text."""

    jobs = ctx.deps.jobs
    if background and jobs is None:
        return ToolExecutionResult(output="error: background commands are not available in this mode", is_error=True)
    bash = shutil.which("bash")
    if bash is None:
        return ToolExecutionResult(output="error: bash not found on PATH", is_error=True)

    # Names the log. A background command's job takes the same id, so the log is found by its job.
    job_id = uuid4().hex
    log_path = ctx.deps.tool_output_dir / f"bash-{job_id}.log"
    output = _BashOutputAccumulator(log_path)
    try:
        proc = await asyncio.create_subprocess_exec(
            bash,
            "-c",
            command,
            cwd=ctx.deps.cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            limit=_BASH_READ_CHUNK_SIZE,
            start_new_session=os.name == "posix",
        )
    except Exception as exc:
        return ToolExecutionResult(output=f"error: {exc}", is_error=True)

    if not background:
        return await _run_foreground(ctx, proc, output, timeout if timeout > 0 else BASH_TIMEOUT_SECONDS)

    assert jobs is not None
    try:
        output.open_log()
    except OSError as exc:
        _kill_proc_tree(proc)
        return ToolExecutionResult(output=f"error: {exc}", is_error=True)
    label = _command_label(command)
    tool_use_id = ctx.tool_call_id or ""
    stopped = asyncio.Event()

    def stop() -> None:
        stopped.set()
        _kill_proc_tree(proc)

    task = asyncio.create_task(
        _finish_background(jobs, proc, output, job_id=job_id, tool_use_id=tool_use_id, label=label, stopped=stopped)
    )
    jobs.add(
        BackgroundJob(
            id=job_id,
            tool_use_id=tool_use_id,
            name="bash",
            label=label,
            pid=proc.pid,
            started_at=datetime.now(UTC).isoformat(),
            task=task,
            kill=stop,
        )
    )
    return ToolExecutionResult(
        output=f"Started in background (pid {proc.pid}): {label}\nLog: {log_path}",
        value={"job_id": job_id, "pid": proc.pid, "log_path": str(log_path)},
        metadata={"background": True, "pid": proc.pid, "log": str(log_path), "job_id": job_id},
    )


def _command_label(command: str) -> str:
    """One line naming the command in headers; the full text stays in the tool call."""

    label = " ".join(command.split())
    return label if len(label) <= 80 else label[:79] + "…"


async def _run_foreground(
    ctx: ToolContext[CliDeps],
    proc: asyncio.subprocess.Process,
    output: _BashOutputAccumulator,
    timeout_seconds: int,
) -> ToolExecutionResult:
    def emit_output(text: str) -> None:
        if text and ctx.emit is not None:
            ctx.emit(text)

    async def drain_stdout() -> None:
        assert proc.stdout is not None
        while chunk := await proc.stdout.read(_BASH_READ_CHUNK_SIZE):
            emit_output(output.append(chunk))

    async def terminate_and_drain() -> None:
        _kill_proc_tree(proc)
        with suppress(TimeoutError):
            async with asyncio.timeout(1):
                await drain_stdout()
                await proc.wait()

    try:
        try:
            async with asyncio.timeout(timeout_seconds):
                await drain_stdout()
                emit_output(output.finish())
                await proc.wait()
        except TimeoutError:
            await terminate_and_drain()
            emit_output(output.finish())
            return ToolExecutionResult(
                output=f"{_format_bash_output(output.snapshot())}\n\n[Command timed out after {timeout_seconds}s]",
                is_error=True,
            )

        snapshot = output.snapshot()
        result = _format_bash_output(snapshot)
        exit_code = proc.returncode or 0
        if exit_code:
            result += f"\n\n[exit code: {exit_code}]"
        return ToolExecutionResult(
            output=result,
            value={
                "output": snapshot.content,
                "exit_code": exit_code,
                "truncated": snapshot.truncation.truncated_by is not None,
                "log_path": str(snapshot.full_output_path) if snapshot.full_output_path is not None else None,
            },
            is_error=bool(exit_code),
        )

    except asyncio.CancelledError:
        # The cancellation ends here: uncancel so terminate_and_drain's
        # asyncio.timeout is not re-interrupted by the stale cancel request,
        # then return the partial output like any other tool result.
        task = asyncio.current_task()
        assert task is not None
        task.uncancel()
        await terminate_and_drain()
        emit_output(output.finish())
        return ToolExecutionResult(
            output=f"{_format_bash_output(output.snapshot())}\n\nerror: cancelled", is_error=True
        )
    except Exception as exc:
        return ToolExecutionResult(output=f"error: {exc}", is_error=True)
    finally:
        output.close()
        if proc.returncode is None:
            _kill_proc_tree(proc)
        with suppress(asyncio.CancelledError, Exception):
            await proc.wait()


async def _finish_background(
    jobs: BackgroundJobs,
    proc: asyncio.subprocess.Process,
    output: _BashOutputAccumulator,
    *,
    job_id: str,
    tool_use_id: str,
    label: str,
    stopped: asyncio.Event,
) -> None:
    """Drain a background command to its log, then hand its result to the registry.

    When ``stopped`` is set, the header says the user stopped the command, so
    the model does not guess why it died. A failure to capture the output
    (such as a log file that cannot be written) still ends in a notification,
    carrying the error after whatever output was captured.
    """

    error: str | None = None
    try:
        assert proc.stdout is not None
        while chunk := await proc.stdout.read(_BASH_READ_CHUNK_SIZE):
            output.append(chunk)
        output.finish()
        await proc.wait()
    except Exception as exc:
        error = f"error: {exc}"
    finally:
        if proc.returncode is None:
            _kill_proc_tree(proc)
            with suppress(Exception):
                await proc.wait()
        snapshot = output.snapshot()
        output.close()

    exit_code = proc.returncode or 0
    ended = "stopped by the user" if stopped.is_set() else "finished"
    header = f"Background bash {ended} (pid {proc.pid}, exit code {exit_code}): {label}\nLog: {output.log_path}"
    body = _format_bash_output(snapshot)
    if error is not None:
        body = f"{body}\n\n{error}"
    await jobs.notify(
        text_block(
            f"{header}\n\n{body}",
            meta={
                "job": {
                    "id": job_id,
                    "tool_use_id": tool_use_id,
                    "name": "bash",
                    "label": label,
                    "exit_code": exit_code,
                }
            },
        )
    )


DEFAULT_TOOLS: tuple[ToolSpec, ...] = (read_tool, write_tool, edit_tool, bash_tool)
# Tool name -> its Python signature in code mode, where the one generated from the schemas is not enough.
TOOL_STUBS: dict[str, str] = {bash_tool.name: _BASH_STUB}
# Tool name -> the tool that code calls in its place in code mode.
CODE_TOOLS: dict[str, ToolSpec] = {read_tool.name: code_read_tool}
