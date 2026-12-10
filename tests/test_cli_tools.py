"""Tests for the CLI's read / write / edit tools."""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
from pathlib import Path
from threading import Barrier, Lock
from typing import Any

import pytest
from conftest import image_bytes
from PIL import Image

from mycode.tools import ToolContext, ToolExecutionResult
from mycode_cli.config import WebConfig
from mycode_cli.tools import DEFAULT_TOOLS, read_text_tool, write_tool
from mycode_cli.workspace import CliDeps

_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j1X8AAAAASUVORK5CYII="
)


def _ctx(
    cwd: Path,
    *,
    tool_output_dir: Path | None = None,
    supports_image_input: bool = False,
) -> ToolContext[CliDeps]:
    """Build a ToolContext for the CLI's default tools."""

    return ToolContext(
        deps=CliDeps(
            cwd=cwd,
            tool_output_dir=tool_output_dir if tool_output_dir is not None else cwd,
            web=WebConfig(),
        ),
        supports_image_input=supports_image_input,
    )


async def _call(ctx: ToolContext[CliDeps], name: str, args: dict[str, Any]) -> ToolExecutionResult:
    spec = next(spec for spec in DEFAULT_TOOLS if spec.name == name)
    return await spec.execute(ctx, args)


async def test_concurrent_writes_commit_complete_contents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "file.txt"
    neighbor = tmp_path / "file.txt.tmp"
    neighbor.write_text("unrelated", encoding="utf-8")
    ready = Barrier(2, timeout=5)
    replacing = Lock()
    original_replace = Path.replace
    committed: list[str] = []

    def replace(source: Path, destination: Path) -> Path:
        # Both writes have staged their content before either may replace the file.
        ready.wait()
        with replacing:
            result = original_replace(source, destination)
            committed.append(destination.read_text(encoding="utf-8"))
            return result

    monkeypatch.setattr(Path, "replace", replace)
    first, second = await asyncio.gather(
        write_tool.execute(_ctx(tmp_path), {"path": "file.txt", "content": "first payload\n"}),
        write_tool.execute(_ctx(tmp_path), {"path": "file.txt", "content": "second payload\n"}),
    )

    assert first == second == ToolExecutionResult(output="Wrote file.txt")
    assert sorted(committed) == ["first payload\n", "second payload\n"]
    assert neighbor.read_text(encoding="utf-8") == "unrelated"
    assert set(tmp_path.iterdir()) == {target, neighbor}
    assert target.stat().st_mode == neighbor.stat().st_mode


@pytest.mark.parametrize(
    ("content", "fail_replace", "reason"),
    [
        pytest.param("\ud800", False, "surrogates not allowed", id="encode"),
        pytest.param("replacement", True, "replacement failed", id="replace"),
    ],
)
async def test_failed_write_preserves_target_and_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str, fail_replace: bool, reason: str
) -> None:
    target = tmp_path / "file.txt"
    target.write_text("original", encoding="utf-8")

    if fail_replace:

        def raise_replace(source: Path, destination: Path) -> Path:
            raise OSError("replacement failed")

        monkeypatch.setattr(Path, "replace", raise_replace)

    result = await _call(_ctx(tmp_path), "write", {"path": "file.txt", "content": content})

    assert result.is_error
    assert result.output.startswith("error: failed to write file:")
    assert result.output.endswith(reason)
    assert target.read_text(encoding="utf-8") == "original"
    assert list(tmp_path.iterdir()) == [target]


class TestRead:
    @pytest.mark.parametrize(
        ("path_arg", "window", "expected"),
        [
            pytest.param("test.txt", {}, "one\ntwo\nthree\nfour", id="whole-file"),
            pytest.param("{abs_path}", {}, "outside content", id="absolute-path"),
            pytest.param(
                "test.txt",
                {"limit": 2},
                "one\ntwo\n\n[Showing lines 1-2 of {path}. Use read with offset=3 to continue.]",
                id="limit",
            ),
            pytest.param(
                "test.txt",
                {"offset": 2, "limit": 2},
                "two\nthree\n\n[Showing lines 2-3 of {path}. Use read with offset=4 to continue.]",
                id="offset-and-limit",
            ),
        ],
    )
    async def test_read_returns_the_requested_lines(
        self, tmp_path: Path, path_arg: str, window: dict[str, int], expected: str
    ) -> None:
        cwd = tmp_path / "work"
        outside = tmp_path / "outside"
        cwd.mkdir()
        outside.mkdir()
        local = cwd / "test.txt"
        local.write_text("one\ntwo\nthree\nfour\n")
        external = outside / "abs_test.txt"
        external.write_text("outside content\n")

        result = await _call(_ctx(cwd), "read", {"path": path_arg.format(abs_path=external), **window})

        assert result == ToolExecutionResult(output=expected.format(path=local.resolve()))

    @pytest.mark.parametrize(
        ("args", "expected"),
        [
            pytest.param({"path": "nonexistent.txt"}, "error: file not found: nonexistent.txt", id="not-found"),
            pytest.param({"path": "subdir"}, "error: not a file: subdir", id="directory"),
            pytest.param(
                {"path": "test.txt", "offset": 10},
                "error: offset 10 beyond end of file (2 lines)",
                id="offset-beyond-end",
            ),
            pytest.param(
                {"path": "binary.bin"},
                "error: file is not valid utf-8 text: binary.bin",
                id="binary",
            ),
        ],
    )
    async def test_read_rejects_unreadable_targets(self, tmp_path: Path, args: dict[str, Any], expected: str) -> None:
        (tmp_path / "subdir").mkdir()
        (tmp_path / "test.txt").write_text("line 1\nline 2")
        (tmp_path / "binary.bin").write_bytes(b"\x80\x81\x82\x83")

        result = await _call(_ctx(tmp_path), "read", args)

        assert result == ToolExecutionResult(output=expected, is_error=True)

    async def test_read_truncated_output(self, tmp_path: Path) -> None:
        lines = [f"line {i}" for i in range(3000)]
        (tmp_path / "large.txt").write_text("\n".join(lines))

        result = await _call(_ctx(tmp_path), "read", {"path": "large.txt"})

        assert (
            f"[Showing lines 1-2000 of {tmp_path.resolve() / 'large.txt'}. Use read with offset=2001 to continue.]"
            in result.output
        )

    async def test_read_caps_bytes_regardless_of_limit(self, tmp_path: Path) -> None:
        path = tmp_path / "wide.txt"
        line = "界" * 500
        path.write_text((line + "\n") * 100, encoding="utf-8")

        result = await _call(_ctx(tmp_path), "read", {"path": path.name, "limit": 10_000})

        content, _, notice = result.output.rpartition("\n\n")
        assert result.is_error is False
        assert content == "\n".join([line] * 34)
        assert notice == f"[Showing lines 1-34 of {path.resolve()}. Use read with offset=35 to continue.]"

    async def test_read_stops_at_window_without_scanning_next_line(self, tmp_path: Path) -> None:
        # Invalid UTF-8 deep inside line 2 is only reached if the full window still scans the next line.
        (tmp_path / "mixed.txt").write_bytes(b"ok\n" + b"x" * 1_000_000 + b"\xff\n")

        result = await _call(_ctx(tmp_path), "read", {"path": "mixed.txt", "limit": 1})

        assert result.is_error is False
        assert result.output.startswith("ok\n\n[Showing lines 1-1 of ")

    async def test_read_shortens_long_line_and_adds_slice_hint(self, tmp_path: Path) -> None:
        (tmp_path / "long.txt").write_text("short\n" + ("x" * 2050))

        result = await _call(_ctx(tmp_path), "read", {"path": "long.txt"})

        assert "... [line truncated]" in result.output
        assert "shortened to 2000 chars" in result.output
        assert "sed -n '2p'" in result.output
        assert "head -c 2000" in result.output

    async def test_read_image_returns_structured_content_when_model_supports_images(self, tmp_path: Path) -> None:
        image_path = tmp_path / "tiny.png"
        image_path.write_bytes(_PNG_1X1)

        result = await _call(_ctx(tmp_path, supports_image_input=True), "read", {"path": "tiny.png"})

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

    async def test_read_scales_down_large_image(self, tmp_path: Path) -> None:
        (tmp_path / "wide.png").write_bytes(image_bytes((4000, 10)))

        result = await _call(_ctx(tmp_path, supports_image_input=True), "read", {"path": "wide.png"})

        assert result.output == "Read image file [image/jpeg]"
        assert result.content is not None
        image = result.content[1]
        assert image["type"] == "image"
        assert Image.open(BytesIO(base64.b64decode(image["data"]))).size == (2000, 5)

    async def test_read_damaged_image_is_an_error(self, tmp_path: Path) -> None:
        (tmp_path / "broken.png").write_bytes(_PNG_1X1[:20])

        result = await _call(_ctx(tmp_path, supports_image_input=True), "read", {"path": "broken.png"})

        assert result == ToolExecutionResult(
            output="error: cannot read image: the image could not be decoded", is_error=True
        )

    async def test_read_image_errors_when_model_does_not_support_images(self, tmp_path: Path) -> None:
        (tmp_path / "tiny.png").write_bytes(_PNG_1X1)

        result = await _call(_ctx(tmp_path, supports_image_input=False), "read", {"path": "tiny.png"})

        assert result == ToolExecutionResult(
            output="error: image input is not supported by the current model", is_error=True
        )


class TestWrite:
    async def test_write_creates_parent_directories_and_overwrites_existing_file(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        result = await _call(ctx, "write", {"path": "subdir/nested/file.txt", "content": "First"})
        written = tmp_path / "subdir" / "nested" / "file.txt"
        assert result == ToolExecutionResult(output="Wrote subdir/nested/file.txt")
        assert written.read_text() == "First"

        overwritten = await _call(ctx, "write", {"path": "subdir/nested/file.txt", "content": "Second"})
        assert overwritten == ToolExecutionResult(output="Wrote subdir/nested/file.txt")
        assert written.read_text() == "Second"


class TestEdit:
    @pytest.mark.parametrize(
        ("path", "edits", "expected"),
        [
            pytest.param(
                "test.txt",
                [{"oldText": "apple", "newText": "orange"}],
                "error: oldText occurs 3 times; provide a more specific oldText",
                id="multiple-occurrences",
            ),
            pytest.param(
                "nonexistent.txt",
                [{"oldText": "x", "newText": "y"}],
                "error: file not found: nonexistent.txt",
                id="not-found",
            ),
            pytest.param(
                "test.txt",
                [{"oldText": "", "newText": "Replacement"}],
                "error: oldText must not be empty",
                id="empty-old-text",
            ),
            pytest.param(
                "test.txt",
                [{"oldText": "pear", "newText": "pear"}],
                "error: oldText and newText are identical",
                id="no-op",
            ),
            pytest.param(
                "test.txt",
                [],
                "error: edits must not be empty",
                id="empty-edits",
            ),
        ],
    )
    async def test_edit_rejects_invalid_requests_without_modifying_file(
        self, tmp_path: Path, path: str, edits: list[dict[str, str]], expected: str
    ) -> None:
        test_file = tmp_path / "test.txt"
        test_file.write_text("apple apple apple pear")

        result = await _call(_ctx(tmp_path), "edit", {"path": path, "edits": edits})

        assert result == ToolExecutionResult(output=expected, is_error=True)
        assert test_file.read_text() == "apple apple apple pear"
        assert list(tmp_path.iterdir()) == [test_file]

    async def test_edit_not_found_includes_closest_hint(self, tmp_path: Path) -> None:
        (tmp_path / "test.txt").write_text("alpha\nbeta gamma\ndelta")

        result = await _call(
            _ctx(tmp_path),
            "edit",
            {"path": "test.txt", "edits": [{"oldText": "beta gamam", "newText": "replacement"}]},
        )

        assert result == ToolExecutionResult(output="error: oldText not found. closest line: beta gamma", is_error=True)

    async def test_edit_fuzzy_matches_trailing_whitespace(self, tmp_path: Path) -> None:
        test_file = tmp_path / "test.py"
        test_file.write_text("def f():\n    return 1    \n")

        result = await _call(
            _ctx(tmp_path),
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

    async def test_edit_fuzzy_matches_crlf(self, tmp_path: Path) -> None:
        test_file = tmp_path / "test.txt"
        test_file.write_bytes(b"line1\r\nline2\r\n")

        result = await _call(
            _ctx(tmp_path),
            "edit",
            {"path": "test.txt", "edits": [{"oldText": "line1\nline2\n", "newText": "line1\nlineX\n"}]},
        )

        assert result.is_error is False
        assert result.output == "Updated test.txt"
        assert test_file.read_bytes() == b"line1\r\nlineX\r\n"

    async def test_edit_fuzzy_requires_unique_match(self, tmp_path: Path) -> None:
        test_file = tmp_path / "test.txt"
        test_file.write_bytes(b"x  \r\nx\t\r\n")

        result = await _call(
            _ctx(tmp_path), "edit", {"path": "test.txt", "edits": [{"oldText": "x\n", "newText": "y\n"}]}
        )

        assert result == ToolExecutionResult(
            output="error: oldText occurs 2 times after normalization; provide a more specific oldText",
            is_error=True,
        )

    async def test_multi_edit_overlap_rejected(self, tmp_path: Path) -> None:
        test_file = tmp_path / "test.txt"
        test_file.write_text("aaa bbb ccc")

        result = await _call(
            _ctx(tmp_path),
            "edit",
            {
                "path": "test.txt",
                "edits": [
                    {"oldText": "aaa bbb", "newText": "XXX"},
                    {"oldText": "bbb ccc", "newText": "YYY"},
                ],
            },
        )

        assert result == ToolExecutionResult(output="error: edits[0] and edits[1] overlap", is_error=True)
        assert test_file.read_text() == "aaa bbb ccc"

    async def test_multi_edit_matches_original_text_and_reports_the_patch_in_file_order(self, tmp_path: Path) -> None:
        test_file = tmp_path / "test.txt"
        test_file.write_text("alpha\nuntouched\nomega\n")

        result = await _call(
            _ctx(tmp_path),
            "edit",
            {
                "path": "test.txt",
                "edits": [
                    {"oldText": "omega", "newText": "done with alpha"},
                    {"oldText": "alpha", "newText": "intro\nheading"},
                ],
            },
        )

        assert result.is_error is False
        assert test_file.read_text() == "intro\nheading\nuntouched\ndone with alpha\n"
        assert result.metadata is not None
        assert result.metadata["patch"] == (
            "--- a/test.txt\n+++ b/test.txt\n@@ -1,3 +1,4 @@\n"
            "-alpha\n+intro\n+heading\n untouched\n-omega\n+done with alpha\n"
        )

    @pytest.mark.parametrize(
        ("initial", "old_text", "new_text", "added", "removed"),
        [
            ("foo\n", "foo", "bar", 1, 1),
            ("foo\n", "foo", "foo\nbar\nbaz", 2, 0),
            ("a\nb\nc\n", "a\nb\nc", "a\nc", 0, 1),
            ("x\nold1\nold2\ny\n", "old1\nold2", "new1\nnew2\nnew3", 3, 2),
            ("A\nB\n", "A\nB", "B\nA", 1, 1),
        ],
        ids=["replace", "insert", "delete", "expand", "move"],
    )
    async def test_edit_added_removed_line_stats(
        self, tmp_path: Path, initial: str, old_text: str, new_text: str, added: int, removed: int
    ) -> None:
        (tmp_path / "f.txt").write_text(initial)

        result = await _call(
            _ctx(tmp_path), "edit", {"path": "f.txt", "edits": [{"oldText": old_text, "newText": new_text}]}
        )

        assert result.is_error is False
        assert result.metadata is not None
        assert (result.metadata["added_lines"], result.metadata["removed_lines"]) == (added, removed)

    async def test_edit_highlight_context_precedes_each_hunk_per_side(self, tmp_path: Path) -> None:
        old = [f"line {i}" for i in range(1, 101)]
        new = [*old[:1], "LINE 2", "EXTRA", *old[2:19], "LINE 20", *old[20:69], "LINE 70", *old[70:]]
        test_file = tmp_path / "f.txt"
        test_file.write_text("\n".join(old) + "\n")

        result = await _call(
            _ctx(tmp_path),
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


class TestReadForCode:
    """What ``Path.read_text()`` calls in the python tool's code: ``value`` is what the code gets."""

    async def _read(self, cwd: Path, path: str) -> ToolExecutionResult:
        return await read_text_tool.execute(_ctx(cwd), {"path": path})

    async def test_the_value_is_the_whole_text_and_the_output_what_the_model_would_see(self, tmp_path: Path) -> None:
        # More lines than the model is shown, a line it is shown shortened, and a final newline.
        text = "x" * 2050 + "\n" + "".join(f"line {i}\n" for i in range(3000))
        (tmp_path / "large.txt").write_text(text)

        result = await self._read(tmp_path, "large.txt")

        assert result.value == text
        assert "... [line truncated]" in result.output
        assert "Use read with offset=2001 to continue.]" in result.output

    async def test_text_over_the_limit_is_an_error_not_a_part_of_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("mycode_cli.tools.CODE_READ_MAX_CHARS", 10)
        (tmp_path / "fits.txt").write_text("12345\n1234")
        (tmp_path / "long.txt").write_text("12345\n12345")

        assert (await self._read(tmp_path, "fits.txt")).value == "12345\n1234"
        long = await self._read(tmp_path, "long.txt")
        assert long == ToolExecutionResult(output="error: file has more than 10 characters: long.txt", is_error=True)

    async def test_non_utf8_file_is_an_error(self, tmp_path: Path) -> None:
        (tmp_path / "pixel.png").write_bytes(_PNG_1X1)

        image = await self._read(tmp_path, "pixel.png")

        assert image == ToolExecutionResult(output="error: file is not valid utf-8 text: pixel.png", is_error=True)
