"""Tests for the CLI's read / write / edit tools."""

from __future__ import annotations

import asyncio
import base64
import tempfile
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from threading import Barrier, Lock, local
from typing import Any

import pytest
from conftest import image_bytes
from PIL import Image

from mycode.tools import ToolContext, ToolExecutionResult
from mycode_cli.config import WebConfig
from mycode_cli.tools import (
    CODE_TOOLS,
    DEFAULT_MAX_BYTES,
    DEFAULT_TOOLS,
    MAX_IMAGE_SIDE,
    READ_MAX_LINE_CHARS,
    _atomic_write_text,
)
from mycode_cli.workspace import CliDeps

_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j1X8AAAAASUVORK5CYII="
)


def _ctx(
    cwd: str,
    *,
    tool_output_dir: Path | None = None,
    supports_image_input: bool = False,
) -> ToolContext[CliDeps]:
    """Build a ToolContext for the CLI's default tools."""

    return ToolContext(
        deps=CliDeps(
            cwd=Path(cwd),
            tool_output_dir=tool_output_dir if tool_output_dir is not None else Path(cwd),
            web=WebConfig(),
        ),
        supports_image_input=supports_image_input,
    )


def _call(ctx: ToolContext[CliDeps], name: str, args: dict[str, Any]) -> ToolExecutionResult:
    spec = next(spec for spec in DEFAULT_TOOLS if spec.name == name)
    return asyncio.run(spec.execute(ctx, args))


def test_atomic_writes_commit_their_own_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "file.txt"
    neighbor = tmp_path / "file.txt.tmp"
    neighbor.write_text("unrelated", encoding="utf-8")
    ready = Barrier(2, timeout=5)
    replacing = Lock()
    writer = local()
    original_replace = Path.replace

    def replace(source: Path, destination: Path) -> Path:
        ready.wait()
        with replacing:
            assert source.read_bytes() == writer.expected
            result = original_replace(source, destination)
            assert destination.read_bytes() == writer.expected
            return result

    def write(content: str) -> None:
        writer.expected = content.encode("utf-8")
        _atomic_write_text(target, content)

    monkeypatch.setattr(Path, "replace", replace)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(write, text) for text in ("甲" * 10000, "乙" * 20000)]
        for future in futures:
            future.result(timeout=10)

    assert neighbor.read_text(encoding="utf-8") == "unrelated"
    assert set(tmp_path.iterdir()) == {target, neighbor}
    assert target.stat().st_mode == neighbor.stat().st_mode


@pytest.mark.parametrize("failure", ["encode", "replace"])
def test_atomic_write_failure_preserves_target_and_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    target = tmp_path / "file.txt"
    target.write_text("original", encoding="utf-8")

    def fail_replace(source: Path, destination: Path) -> Path:
        raise OSError("replacement failed")

    if failure == "replace":
        monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises((UnicodeEncodeError, OSError)):
        _atomic_write_text(target, "\ud800" if failure == "encode" else "replacement")
    assert target.read_text(encoding="utf-8") == "original"
    assert list(tmp_path.iterdir()) == [target]


class TestRead:
    def test_read_existing_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ctx = _ctx(tmpdir)
            (Path(tmpdir) / "test.txt").write_text("Hello, World!")

            result = _call(ctx, "read", {"path": "test.txt"})
            assert result.output == "Hello, World!"

    def test_read_nonexistent_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            result = _call(_ctx(tmpdir), "read", {"path": "nonexistent.txt"})

            assert result.is_error is True
            assert "error" in result.output.lower()
            assert "not found" in result.output.lower()

    def test_read_directory(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "subdir").mkdir()

            result = _call(_ctx(tmpdir), "read", {"path": "subdir"})
            assert result.is_error is True
            assert "error" in result.output.lower()
            assert "not a file" in result.output.lower()

    def test_read_with_offset(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "test.txt").write_text("line 1\nline 2\nline 3\nline 4")

            result = _call(_ctx(tmpdir), "read", {"path": "test.txt", "offset": 2, "limit": 2})
            assert "line 2" in result.output
            assert "line 3" in result.output
            assert "line 1" not in result.output
            assert "line 4" not in result.output

    def test_read_with_limit_only(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "test.txt").write_text("line 1\nline 2\nline 3\nline 4")

            result = _call(_ctx(tmpdir), "read", {"path": "test.txt", "limit": 2})
            assert "line 1" in result.output
            assert "line 2" in result.output
            assert "line 3" not in result.output

    def test_read_offset_beyond_end(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "test.txt").write_text("line 1\nline 2")

            result = _call(_ctx(tmpdir), "read", {"path": "test.txt", "offset": 10})
            assert result.is_error is True
            assert "error" in result.output.lower()
            assert "beyond" in result.output.lower()

    def test_read_binary_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "binary.bin").write_bytes(b"\x80\x81\x82\x83")

            result = _call(_ctx(tmpdir), "read", {"path": "binary.bin"})
            assert result.is_error is True
            assert "error" in result.output.lower()
            assert "utf-8" in result.output.lower()

    def test_read_truncated_output(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            lines = [f"line {i}" for i in range(3000)]
            (Path(tmpdir) / "large.txt").write_text("\n".join(lines))

            result = _call(_ctx(tmpdir), "read", {"path": "large.txt"})
            assert (
                f"[Showing lines 1-2000 of {Path(tmpdir).resolve() / 'large.txt'}. Use read with offset=2001 to continue.]"
                in result.output
            )

    def test_read_caps_bytes_regardless_of_limit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "wide.txt").write_text(("y" * 1000 + "\n") * 200)

            result = _call(_ctx(tmpdir), "read", {"path": "wide.txt", "limit": 10_000})

            content, _, notice = result.output.rpartition("\n\n")
            assert len(content.encode()) <= DEFAULT_MAX_BYTES
            assert "Use read with offset=" in notice

    def test_read_stops_at_window_without_scanning_next_line(self):
        # Invalid UTF-8 deep inside line 2 is only reached if the full window still scans the next line.
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "mixed.txt").write_bytes(b"ok\n" + b"x" * 1_000_000 + b"\xff\n")

            result = _call(_ctx(tmpdir), "read", {"path": "mixed.txt", "limit": 1})

            assert result.is_error is False
            assert result.output.startswith("ok\n\n[Showing lines 1-1 of ")

    def test_read_shortens_long_line_and_adds_slice_hint(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "long.txt").write_text("short\n" + ("x" * (READ_MAX_LINE_CHARS + 50)))

            result = _call(_ctx(tmpdir), "read", {"path": "long.txt"})

            assert "... [line truncated]" in result.output
            assert f"shortened to {READ_MAX_LINE_CHARS} chars" in result.output
            assert "sed -n '2p'" in result.output
            assert "head -c 2000" in result.output

    def test_read_image_returns_structured_content_when_model_supports_images(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            image_path = Path(tmpdir) / "tiny.png"
            image_path.write_bytes(_PNG_1X1)

            result = _call(_ctx(tmpdir, supports_image_input=True), "read", {"path": "tiny.png"})

            assert result.is_error is False
            assert result.output == "Read image file [image/png]"
            assert result.content == [
                {"type": "text", "text": "Read image file [image/png]"},
                {
                    "type": "image",
                    "data": base64.b64encode(image_path.read_bytes()).decode("utf-8"),
                    "mime_type": "image/png",
                    "name": "tiny.png",
                },
            ]

    def test_read_scales_down_large_image(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "wide.png").write_bytes(image_bytes((MAX_IMAGE_SIDE * 2, 10)))

            result = _call(_ctx(tmpdir, supports_image_input=True), "read", {"path": "wide.png"})

            assert result.output == "Read image file [image/jpeg]"
            assert result.content is not None
            image = result.content[1]
            assert image["type"] == "image"
            assert Image.open(BytesIO(base64.b64decode(image["data"]))).size == (MAX_IMAGE_SIDE, 5)

    def test_read_damaged_image_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "broken.png").write_bytes(_PNG_1X1[:20])

            result = _call(_ctx(tmpdir, supports_image_input=True), "read", {"path": "broken.png"})

            assert result.is_error is True
            assert result.output == "error: cannot read image: the image could not be decoded"

    def test_read_image_errors_when_model_does_not_support_images(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "tiny.png").write_bytes(_PNG_1X1)

            result = _call(_ctx(tmpdir, supports_image_input=False), "read", {"path": "tiny.png"})

            assert result.is_error is True
            assert "not supported by the current model" in result.output


class TestWrite:
    def test_write_creates_parent_directories_and_overwrites_existing_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ctx = _ctx(tmpdir)
            result = _call(ctx, "write", {"path": "subdir/nested/file.txt", "content": "First"})
            written = Path(tmpdir) / "subdir" / "nested" / "file.txt"
            assert result.output == "Wrote subdir/nested/file.txt"
            assert written.read_text() == "First"

            overwritten = _call(ctx, "write", {"path": "subdir/nested/file.txt", "content": "Second"})
            assert overwritten.is_error is False
            assert written.read_text() == "Second"


class TestEdit:
    def test_edit_success(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "test.txt"
            test_file.write_text("Hello, World!")

            result = _call(
                _ctx(tmpdir), "edit", {"path": "test.txt", "edits": [{"oldText": "World", "newText": "Universe"}]}
            )
            assert result.is_error is False
            assert result.metadata is not None
            assert isinstance(result.metadata["patch"], str)
            assert test_file.read_text() == "Hello, Universe!"

    def test_edit_multiple_occurrences(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "test.txt"
            test_file.write_text("apple apple apple")

            result = _call(
                _ctx(tmpdir), "edit", {"path": "test.txt", "edits": [{"oldText": "apple", "newText": "orange"}]}
            )
            assert result.is_error is True
            assert "occurs" in result.output.lower()
            assert test_file.read_text() == "apple apple apple"

    def test_edit_nonexistent_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            result = _call(
                _ctx(tmpdir), "edit", {"path": "nonexistent.txt", "edits": [{"oldText": "x", "newText": "y"}]}
            )
            assert result.is_error is True
            assert "not found" in result.output.lower()

    def test_edit_rejects_empty_old_text(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "test.txt"
            test_file.write_text("Hello, World!")

            result = _call(
                _ctx(tmpdir), "edit", {"path": "test.txt", "edits": [{"oldText": "", "newText": "Replacement"}]}
            )
            assert result.is_error is True
            assert "must not be empty" in result.output.lower()
            assert test_file.read_text() == "Hello, World!"

    def test_edit_rejects_no_op(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "test.txt"
            test_file.write_text("Hello, World!")

            result = _call(
                _ctx(tmpdir), "edit", {"path": "test.txt", "edits": [{"oldText": "World", "newText": "World"}]}
            )
            assert result.is_error is True
            assert "identical" in result.output.lower()
            assert test_file.read_text() == "Hello, World!"

    def test_edit_not_found_includes_closest_hint(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "test.txt").write_text("alpha\nbeta gamma\ndelta")

            result = _call(
                _ctx(tmpdir),
                "edit",
                {"path": "test.txt", "edits": [{"oldText": "beta gamam", "newText": "replacement"}]},
            )
            assert result.is_error is True
            assert "closest line" in result.output.lower()
            assert "beta gamma" in result.output

    def test_edit_fuzzy_matches_trailing_whitespace(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "test.py"
            test_file.write_text("def f():\n    return 1    \n")

            result = _call(
                _ctx(tmpdir),
                "edit",
                {
                    "path": "test.py",
                    "edits": [
                        {
                            "oldText": "def f():\n    return 1\n",
                            "newText": "def f():\n    return 2\n",
                        }
                    ],
                },
            )
            assert result.is_error is False
            assert test_file.read_text() == "def f():\n    return 2\n"

    def test_edit_fuzzy_matches_crlf(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "test.txt"
            test_file.write_bytes(b"line1\r\nline2\r\n")

            result = _call(
                _ctx(tmpdir),
                "edit",
                {"path": "test.txt", "edits": [{"oldText": "line1\nline2\n", "newText": "line1\nlineX\n"}]},
            )
            assert result.is_error is False
            assert test_file.read_bytes() == b"line1\r\nlineX\r\n"

    def test_edit_fuzzy_requires_unique_match(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "test.txt"
            test_file.write_bytes(b"x  \r\nx\t\r\n")

            result = _call(_ctx(tmpdir), "edit", {"path": "test.txt", "edits": [{"oldText": "x\n", "newText": "y\n"}]})
            assert result.is_error is True
            assert "occurs" in result.output.lower()
            assert "normalization" in result.output.lower()

    # ---- multi-edit tests ----

    def test_multi_edit_disjoint(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "test.txt"
            test_file.write_text("aaa\nbbb\nccc\nddd\n")

            result = _call(
                _ctx(tmpdir),
                "edit",
                {
                    "path": "test.txt",
                    "edits": [
                        {"oldText": "aaa", "newText": "AAA"},
                        {"oldText": "ccc", "newText": "CCC"},
                    ],
                },
            )
            assert result.is_error is False
            assert test_file.read_text() == "AAA\nbbb\nCCC\nddd\n"

    def test_multi_edit_overlap_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "test.txt"
            test_file.write_text("aaa bbb ccc")

            result = _call(
                _ctx(tmpdir),
                "edit",
                {
                    "path": "test.txt",
                    "edits": [
                        {"oldText": "aaa bbb", "newText": "XXX"},
                        {"oldText": "bbb ccc", "newText": "YYY"},
                    ],
                },
            )
            assert result.is_error is True
            assert "overlap" in result.output.lower()
            assert test_file.read_text() == "aaa bbb ccc"

    def test_multi_edit_empty_list_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "test.txt").write_text("content")

            result = _call(_ctx(tmpdir), "edit", {"path": "test.txt", "edits": []})
            assert result.is_error is True
            assert "empty" in result.output.lower()

    def test_multi_edit_with_line_expansion(self):
        """Multi-edit where one edit adds lines — later edit metadata should reflect shifted lines."""
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "test.txt"
            test_file.write_text("a\nb\nc\n")

            result = _call(
                _ctx(tmpdir),
                "edit",
                {
                    "path": "test.txt",
                    "edits": [
                        {"oldText": "a", "newText": "a1\na2"},
                        {"oldText": "c", "newText": "C"},
                    ],
                },
            )
            assert result.is_error is False
            assert test_file.read_text() == "a1\na2\nb\nC\n"

    def test_multi_edit_patch_uses_file_order(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "test.txt"
            test_file.write_text("line 1\nline 2\nline 3\nline 4\nline 5\n")

            result = _call(
                _ctx(tmpdir),
                "edit",
                {
                    "path": "test.txt",
                    "edits": [
                        {"oldText": "line 5", "newText": "LINE 5"},
                        {"oldText": "line 2", "newText": "LINE 2"},
                    ],
                },
            )

            assert result.is_error is False
            assert result.metadata is not None
            patch = result.metadata["patch"]
            assert isinstance(patch, str)
            assert patch.index("-line 2") < patch.index("-line 5")
            assert test_file.read_text() == "line 1\nLINE 2\nline 3\nline 4\nLINE 5\n"

    def test_edit_added_removed_line_stats(self):
        cases = [
            ("foo\n", "foo", "bar", 1, 1),
            ("foo\n", "foo", "foo\nbar\nbaz", 2, 0),
            ("a\nb\nc\n", "a\nb\nc", "a\nc", 0, 1),
            ("x\nold1\nold2\ny\n", "old1\nold2", "new1\nnew2\nnew3", 3, 2),
            ("A\nB\n", "A\nB", "B\nA", 1, 1),
        ]
        for initial, old_text, new_text, expected_added, expected_removed in cases:
            with tempfile.TemporaryDirectory() as tmpdir:
                test_file = Path(tmpdir) / "f.txt"
                test_file.write_text(initial)
                result = _call(
                    _ctx(tmpdir),
                    "edit",
                    {"path": "f.txt", "edits": [{"oldText": old_text, "newText": new_text}]},
                )
                assert result.is_error is False
                assert result.metadata is not None
                assert result.metadata["added_lines"] == expected_added
                assert result.metadata["removed_lines"] == expected_removed

    def test_edit_highlight_context_precedes_each_hunk_per_side(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            old = [f"line {i}" for i in range(1, 101)]
            new = [*old[:1], "LINE 2", "EXTRA", *old[2:19], "LINE 20", *old[20:69], "LINE 70", *old[70:]]
            test_file = Path(tmpdir) / "f.txt"
            test_file.write_text("\n".join(old) + "\n")

            result = _call(
                _ctx(tmpdir),
                "edit",
                {
                    "path": "f.txt",
                    "edits": [
                        {"oldText": "line 2\n", "newText": "LINE 2\nEXTRA\n"},
                        {"oldText": "line 20\n", "newText": "LINE 20\n"},
                        {"oldText": "line 70\n", "newText": "LINE 70\n"},
                    ],
                },
            )

            assert test_file.read_text() == "\n".join(new) + "\n"
            assert result.metadata is not None
            # Hunks start at old/new lines 1/1, 17/18 and 67/68. The second
            # hunk's preceding text differs per side; the third is capped.
            assert result.metadata["highlight_context"] == [
                {"old": "", "new": ""},
                {"old": "\n".join(old[0:16]), "new": "\n".join(new[0:17])},
                {"old": "\n".join(old[26:66]), "new": "\n".join(new[27:67])},
            ]


class TestReadInCode:
    """``read`` as code mode's code calls it: ``value`` is what the code gets."""

    def _read(self, tmpdir: str, **args: Any) -> ToolExecutionResult:
        return asyncio.run(CODE_TOOLS["read"].execute(_ctx(tmpdir, supports_image_input=True), args))

    def test_the_value_is_the_whole_text_and_the_output_what_the_model_would_see(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            # More lines than the model is shown, a line it is shown shortened, and a final newline.
            text = "x" * (READ_MAX_LINE_CHARS + 50) + "\n" + "".join(f"line {i}\n" for i in range(3000))
            (Path(tmpdir) / "large.txt").write_text(text)

            result = self._read(tmpdir, path="large.txt")

            assert result.value == text
            assert "... [line truncated]" in result.output
            assert "Use read with offset=2001 to continue.]" in result.output

    def test_offset_and_limit_select_whole_lines(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "notes.txt").write_text("one\ntwo\nthree\nfour")

            assert self._read(tmpdir, path="notes.txt", offset=2, limit=2).value == "two\nthree\n"
            assert self._read(tmpdir, path="notes.txt", offset=3).value == "three\nfour"
            beyond = self._read(tmpdir, path="notes.txt", offset=5)
            assert beyond.output == "error: offset 5 beyond end of file (4 lines)"

    def test_text_over_the_limit_is_an_error_not_a_part_of_it(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr("mycode_cli.tools.CODE_READ_MAX_CHARS", 10)
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "notes.txt").write_text("12345\n12345\n")

            assert self._read(tmpdir, path="notes.txt", limit=1).value == "12345\n"
            whole = self._read(tmpdir, path="notes.txt")
            assert whole.is_error
            assert whole.value is None
            assert "read the file in sections with offset and limit" in whole.output

    def test_an_image_is_read_as_the_model_reads_it(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "pixel.png").write_bytes(_PNG_1X1)

            result = self._read(tmpdir, path="pixel.png")

            assert result.value is None
            assert result.content is not None
            assert [block["type"] for block in result.content] == ["text", "image"]


def test_read_accepts_absolute_path():
    with tempfile.TemporaryDirectory() as tmpdir:
        test_file = Path(tmpdir) / "abs_test.txt"
        test_file.write_text("Absolute path content")

        result = _call(_ctx("/tmp"), "read", {"path": str(test_file)})
        assert "Absolute path content" in result.output
