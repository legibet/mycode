"""Tests for the TUI terminal owner (input routing, cancel keys, chooser, scrollback output)."""

from __future__ import annotations

import asyncio
import logging
from io import StringIO
from pathlib import Path

import pytest
from conftest import TerminalHarness
from prompt_toolkit.completion import WordCompleter
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.key_binding.key_processor import KeyPress
from prompt_toolkit.keys import Keys
from prompt_toolkit.output.vt100 import Vt100_Output
from rich.text import Text

from mycode_cli.tui import terminal as terminal_module
from mycode_cli.tui.markdown import MarkdownBlock
from mycode_cli.tui.terminal import Terminal, _KittyKeyParser


async def test_print_treats_strings_as_plain_text(harness: TerminalHarness) -> None:
    harness.terminal.print("[red]model[/red] [effort: high]")

    assert harness.text() == "[red]model[/red] [effort: high]\n"


async def test_prints_during_run_keep_their_order(harness: TerminalHarness) -> None:
    harness.terminal.print("before")

    async def main() -> None:
        harness.terminal.print("one")
        harness.terminal.print("two", "three")
        await harness.terminal.flush()
        harness.terminal.print("four")

    await harness.terminal.run(main)
    harness.terminal.print("after")

    # Redraws of the input area are interleaved, so check order by position.
    rendered = harness.text()
    positions = [rendered.index(f"{word}\n") for word in ("before", "one", "two", "three", "four", "after")]
    assert positions == sorted(positions)


async def test_run_propagates_errors_from_main(harness: TerminalHarness) -> None:
    async def main() -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await harness.terminal.run(main)


@pytest.mark.parametrize(
    "newline", ["\x1b\r", "\x1b[13;2u", "\x1b[13;3u"], ids=["esc-enter", "kitty-shift-enter", "kitty-alt-enter"]
)
async def test_enter_submits_and_newline_keys_insert_newline(harness: TerminalHarness, newline: str) -> None:
    terminal, pipe = harness.terminal, harness.pipe
    results: list[str] = []

    async def main() -> None:
        pipe.send_text("first\r")
        results.append(await terminal.read())
        pipe.send_text(f"two{newline}lines\r")
        results.append(await terminal.read())

    await terminal.run(main)

    assert results == ["first", "two\nlines"]


async def test_enter_and_ctrl_q_while_busy_go_to_the_run(harness: TerminalHarness) -> None:
    terminal, pipe = harness.terminal, harness.pipe
    submitted: list[tuple[str, bool]] = []
    results: list[str] = []
    refused = asyncio.Event()

    def on_submit(text: str, queue: bool) -> bool:
        submitted.append((text, queue))
        if text == "refused":
            refused.set()
            return False
        return True

    async def main() -> None:
        with terminal.running(on_cancel=lambda: None, on_submit=on_submit):
            # Ctrl+Q is XON on a tty; prompt_toolkit's raw mode turns flow control off.
            pipe.send_text("one\rtwo\x11refused\r")
            await asyncio.wait_for(refused.wait(), timeout=2)
        # A refused text stays in the input; idle, Ctrl+Q submits like Enter.
        pipe.send_text(" kept\x11")
        results.append(await terminal.read())

    await terminal.run(main)

    assert submitted == [("one", False), ("two", True), ("refused", False)]
    assert results == ["refused kept"]


async def test_enter_while_busy_without_a_taker_keeps_the_input(harness: TerminalHarness) -> None:
    terminal, pipe = harness.terminal, harness.pipe
    results: list[str] = []

    async def main() -> None:
        with terminal.running(on_cancel=lambda: None):
            pipe.send_text("later\r!")
            await harness.wait_for(lambda: "later!" in harness.text())
        pipe.send_text("\r")
        results.append(await terminal.read())

    await terminal.run(main)

    assert results == ["later!"]


@pytest.mark.parametrize("keys", ["\x1b[1;3A", "\x1b\x1b[A", "\x1b[1;131A"], ids=["csi", "esc-prefix", "kitty-numlock"])
async def test_alt_up_takes_back_while_busy(harness: TerminalHarness, keys: str) -> None:
    terminal, pipe = harness.terminal, harness.pipe
    calls: list[str] = []
    took_back = asyncio.Event()

    def on_take_back() -> None:
        calls.append("take back")
        took_back.set()

    async def main() -> None:
        with terminal.running(on_cancel=lambda: calls.append("cancel"), on_take_back=on_take_back):
            pipe.send_text(keys)
            await asyncio.wait_for(took_back.wait(), timeout=2)

    await terminal.run(main)

    assert calls == ["take back"]


@pytest.mark.parametrize("esc", ["\x1b", "\x1b[27u"], ids=["legacy", "kitty"])
async def test_esc_cancels_while_busy(harness: TerminalHarness, esc: str) -> None:
    terminal, pipe = harness.terminal, harness.pipe
    cancels: list[str] = []
    cancelled = asyncio.Event()

    def on_cancel() -> None:
        cancels.append("cancel")
        cancelled.set()

    async def main() -> None:
        with terminal.running(on_cancel=on_cancel):
            pipe.send_text(esc)
            await asyncio.wait_for(cancelled.wait(), timeout=2)

    await terminal.run(main)

    assert cancels == ["cancel"]


@pytest.mark.parametrize("ctrl_c", ["\x03", "\x1b[99;5u"], ids=["legacy", "kitty"])
async def test_ctrl_c_cancels_while_busy_and_clears_input_otherwise(harness: TerminalHarness, ctrl_c: str) -> None:
    terminal, pipe = harness.terminal, harness.pipe
    cancels: list[str] = []
    results: list[str] = []
    cancelled = asyncio.Event()

    def on_cancel() -> None:
        cancels.append("cancel")
        cancelled.set()

    async def main() -> None:
        with terminal.running(on_cancel=on_cancel):
            pipe.send_text(ctrl_c)
            await asyncio.wait_for(cancelled.wait(), timeout=2)
        pipe.send_text(f"draft{ctrl_c}kept\r")
        results.append(await terminal.read())

    await terminal.run(main)

    assert cancels == ["cancel"]
    assert results == ["kept"]


async def test_kitty_keys_edit_like_their_legacy_keys(harness: TerminalHarness) -> None:
    terminal, pipe = harness.terminal, harness.pipe
    results: list[str] = []

    async def main() -> None:
        # Alt+Backspace deletes a word, Super+A is ignored, keypad Enter submits.
        pipe.send_text("one two\x1b[127;3u\x1b[97;9uthree\x1b[57414u")
        results.append(await terminal.read())

    await terminal.run(main)

    assert results == ["one three"]


async def test_kitty_functional_keys_strip_lock_and_ignore_unsupported_modifiers(harness: TerminalHarness) -> None:
    terminal, pipe = harness.terminal, harness.pipe
    results: list[str] = []

    async def main() -> None:
        # NumLock Home, NumLock Delete, insert "a", NumLock End, NumLock Left, keypad Left, insert "-";
        # Super+Up (plain / NumLock), Super+Shift+Enter, Ctrl+8, Ctrl+;, and kitty F1 must not leak text;
        # NumLock keypad Enter submits.
        pipe.send_text(
            "xbcd"
            "\x1b[1;129H\x1b[3;129~a"
            "\x1b[1;129F\x1b[1;129D\x1b[57417u-"
            "\x1b[1;9A\x1b[1;137B\x1b[13;10u\x1b[56;5u\x1b[59;5u\x1b[P\x1b[1;129P"
            "\x1b[57414;129u"
        )
        results.append(await asyncio.wait_for(terminal.read(), timeout=2))

    await terminal.run(main)

    assert results == ["ab-cd"]


@pytest.mark.parametrize(
    ("sequence", "expected"),
    [
        ("\x1b[P", [Keys.F1]),
        ("\x1b[1;129P", [Keys.F1]),
        ("\x1b[1;130P", [Keys.F13]),
        ("\x1b[13;133~", [Keys.ControlF3]),
        ("\x1b[7;133~", [Keys.ControlHome]),
        ("\x1b[1;132A", [Keys.Escape, Keys.ShiftUp]),
        ("\x1b[5;135~", [Keys.Escape, Keys.ControlPageUp]),
        ("\x1b[1;9A", [Keys.Ignore]),
        ("\x1b[1;137A", [Keys.Ignore]),
        ("\x1b[1;129E", [Keys.Ignore]),
        ("\x1b[57427;129~", [Keys.Ignore]),
        ("\x1b[9;4u", [Keys.Escape, Keys.BackTab]),
        ("\x1b[9;6u", [Keys.BackTab]),
        ("\x1b[47;5u", [Keys.ControlUnderscore]),
        ("\x1b[56;5u", [Keys.Ignore]),
        ("\x1b[59;5u", [Keys.Ignore]),
        ("\x1b[9999999u", [Keys.Ignore]),
        ("\x1b[24;80R", [Keys.CPRResponse]),
        ("\x1b[<0;10;20M", [Keys.Vt100MouseEvent]),
    ],
)
def test_kitty_parser_maps_functional_and_csi_u_sequences(sequence: str, expected: list[Keys]) -> None:
    keys: list[KeyPress] = []
    _KittyKeyParser(keys.append).feed_and_flush(sequence)
    assert [press.key for press in keys] == expected


def test_kitty_parser_preserves_bracketed_paste_and_legacy_csi_u_data() -> None:
    keys: list[KeyPress] = []
    parser = _KittyKeyParser(keys.append)
    # Non-Kitty tilde numbers with modifiers must not enter bracketed-paste mode; following text arrives normally.
    parser.feed_and_flush("\x1b[200;129~x")
    assert keys[-1] == KeyPress("x", "x")

    keys.clear()
    # Genuine paste, shifted printable CSI u, Ctrl+Z legacy byte, and Alt+(Shift+)ß without crashing.
    parser.feed_and_flush("\x1b[200~pasted\x1b[201~\x1b[97;130u\x1b[122;5u\x1b[223;3u\x1b[223;4u")
    assert keys == [
        KeyPress(Keys.BracketedPaste, "pasted"),
        KeyPress("A", "A"),
        KeyPress(Keys.ControlZ, "\x1a"),
        KeyPress(Keys.Escape, "\x1b"),
        KeyPress("ß", "ß"),
        KeyPress(Keys.Escape, "\x1b"),
        KeyPress("ß", "ß"),
    ]


async def test_run_turns_the_kitty_keyboard_protocol_on_and_off(harness: TerminalHarness) -> None:
    async def main() -> None:
        assert "\x1b[>1u" in harness.output.getvalue()

    await harness.terminal.run(main)

    assert harness.output.getvalue().endswith("\x1b[<u")


async def test_ctrl_d_on_empty_input_raises_eof(harness: TerminalHarness) -> None:
    terminal, pipe = harness.terminal, harness.pipe

    async def main() -> None:
        pipe.send_text("\x04")
        await terminal.read()

    with pytest.raises(EOFError):
        await terminal.run(main)


@pytest.mark.parametrize(
    "down", ["\x1b[B", "\x1b[1;129B", "\x1b[1;65B", "\x1b[57420u"], ids=["legacy", "numlock", "capslock", "keypad"]
)
async def test_choose_selects_with_arrows_and_enter(harness: TerminalHarness, down: str) -> None:
    terminal, pipe = harness.terminal, harness.pipe
    results: list[str | None] = []
    options = [("a", "Alpha"), ("b", "Beta"), ("c", "Gamma")]

    async def main() -> None:
        pipe.send_text(f"{down}\r")
        results.append(await terminal.choose(options, default="b"))

    await terminal.run(main)

    assert results == ["c"]


async def test_choose_returns_none_on_esc_and_keeps_the_draft(harness: TerminalHarness) -> None:
    terminal, pipe = harness.terminal, harness.pipe
    results: list[str | None] = []

    async def main() -> None:
        pipe.send_text("draft")
        await harness.wait_for(lambda: "draft" in harness.text())

        async def keys() -> None:
            await harness.wait_for(lambda: "Alpha" in harness.text())
            pipe.send_text("\x1b")

        async with asyncio.TaskGroup() as group:
            group.create_task(keys())
            choice = group.create_task(terminal.choose([("a", "Alpha"), ("b", "Beta")]))
        results.append(choice.result())
        pipe.send_text("\r")
        results.append(await terminal.read())

    await terminal.run(main)

    assert results == [None, "draft"]


async def test_choose_cuts_long_labels_to_one_row(harness: TerminalHarness) -> None:
    terminal, pipe = harness.terminal, harness.pipe

    async def main() -> None:
        async def keys() -> None:
            await harness.wait_for(lambda: "…" in harness.text())
            pipe.send_text("\x1b")

        async with asyncio.TaskGroup() as group:
            group.create_task(keys())
            group.create_task(terminal.choose([("a", "y" * 200)]))

    await terminal.run(main)

    rendered = harness.text()
    assert "y" * 77 in rendered
    assert "y" * 78 not in rendered
    assert "…" in rendered


async def test_choose_skips_headings_and_filters_by_typing(harness: TerminalHarness) -> None:
    terminal, pipe = harness.terminal, harness.pipe
    results: list[str | None] = []
    options = ["alpha", ("a1", "one"), ("a2", "two"), "beta", ("b1", "three")]

    async def main() -> None:
        pipe.send_text("\x1b[B\x1b[B\r")
        results.append(await terminal.choose(options, default="a1"))
        pipe.send_text("\r")
        results.append(await terminal.choose(options, default="a1", query="tw"))
        pipe.send_text("beta\r")
        results.append(await terminal.choose(options, default="a1"))

        # Enter does nothing without a match; erasing the filter focuses the first option.
        pipe.send_text("zz\r")

        async def erase_filter() -> None:
            await harness.wait_for(lambda: "no matches" in harness.text())
            pipe.send_text("\x7f\x7f\r")

        async with asyncio.TaskGroup() as group:
            group.create_task(erase_filter())
            choice = group.create_task(terminal.choose(options, default="a1"))
        results.append(choice.result())

    await terminal.run(main)

    assert results == ["b1", "a2", "b1", "a1"]
    assert "no matches" in harness.text()


async def test_tail_shows_the_last_lines(harness: TerminalHarness) -> None:
    async def main() -> None:
        harness.terminal.set_tail(Text("\n".join(f"row {index}" for index in range(40))))
        await harness.wait_for(lambda: "row 39" in harness.text())

    await harness.terminal.run(main)

    rendered = harness.text()
    assert "row 39" in rendered
    # The 24-row test terminal gives the tail at most 12 rows.
    assert "row 28" in rendered
    assert "row 27\r" not in rendered
    assert "row 0\r" not in rendered


async def test_pending_lines_appear_above_the_input_while_busy(harness: TerminalHarness) -> None:
    terminal = harness.terminal

    async def main() -> None:
        terminal.set_pending([Text("steer use sqlite"), Text("queued run the tests")])
        with terminal.running(on_cancel=lambda: None, on_submit=lambda _text, _queue: True):
            # Above the input.
            await harness.wait_for(lambda: "steer use sqlite\r\nqueued run the tests\r\n❯" in harness.text())

    await terminal.run(main)


async def test_commit_redraws_the_new_tail_in_the_same_write(harness: TerminalHarness) -> None:
    async def main() -> None:
        harness.terminal.set_tail(Text("prefix\nold tail"))
        await harness.wait_for(lambda: "old tail" in harness.text())
        harness.output.seek(0)
        harness.output.truncate()
        harness.terminal.print("prefix")
        harness.terminal.set_tail(Text("new tail"))
        await harness.terminal.flush()

    await harness.terminal.run(main)

    # The frame drawn with the commit must not repeat the tail the commit replaced.
    rendered = harness.text()
    assert rendered.index("prefix") < rendered.index("new tail")
    assert "old tail" not in rendered


async def test_log_records_go_through_the_terminal(harness: TerminalHarness) -> None:
    async def main() -> None:
        # Sync tools run in worker threads; their records must reach the loop thread first.
        await asyncio.to_thread(logging.getLogger("mycode.test").warning, "from a worker thread")
        try:
            raise ValueError("bad")
        except ValueError:
            logging.getLogger("mycode.test").exception("Provider request failed")
        await harness.terminal.flush()

    await harness.terminal.run(main)

    assert "error: Provider request failed: ValueError('bad')" in harness.text()
    assert "warning: from a worker thread" in harness.text()


async def test_tail_drops_hyperlink_sequences(harness: TerminalHarness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(terminal_module, "_COLOR_SYSTEM", "truecolor")

    async def main() -> None:
        harness.terminal.set_tail(MarkdownBlock("See [docs](https://example.com/docs)."))
        await harness.wait_for(lambda: "See docs." in harness.text())

    await harness.terminal.run(main)

    assert "See docs." in harness.text()
    assert "\x1b]8;" not in harness.output.getvalue()


async def test_completion_menu_fits_a_short_terminal(tmp_path: Path) -> None:
    output = StringIO()
    with create_pipe_input() as pipe:
        terminal = Terminal(
            history_path=str(tmp_path / "history"),
            completer=WordCompleter(["/help", "/compact"]),
            input=pipe,
            output=Vt100_Output(stdout=output, get_size=lambda: Size(rows=8, columns=80), term="xterm-256color"),
        )
        short = TerminalHarness(terminal, pipe, output)

        async def main() -> None:
            with terminal.running(on_cancel=lambda: None):
                terminal.set_tail(Text("a\nb\nc\nd"))
                pipe.send_text("/")
                await short.wait_for(lambda: "/help" in short.text())

        await terminal.run(main)

    assert "too small" not in output.getvalue()
    assert "/help" in output.getvalue()


async def test_status_reports_skip_repeats_and_are_cleared_on_exit(harness: TerminalHarness) -> None:
    async def main() -> None:
        harness.terminal.set_status("working")
        harness.terminal.set_status("working")
        # The message is one line of at most 2048 bytes, cut on a character boundary.
        harness.terminal.set_status("blocked", permission=True, msg="Bash  rm\n-rf\tbuild " + "é" * 1100)

    await harness.terminal.run(main)

    working, blocked, clear = harness.statuses()
    assert working == {"state": "working", "app": "mycode"}
    assert blocked["state"] == "blocked"
    assert blocked["kind"] == "permission"
    assert blocked["msg"].startswith("Bash  rm -rf build éé")
    assert len(blocked["msg"].encode()) <= 2048
    assert clear == {"state": "clear"}
