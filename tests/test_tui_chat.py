"""Tests for the interactive chat: input handling, attachments, and tool review."""

from __future__ import annotations

import asyncio
import base64
import html
import json
import shlex
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, tzinfo
from io import StringIO
from pathlib import Path
from typing import Any, Self, cast, override

import pytest
from conftest import TerminalHarness, image_bytes, pdf_bytes
from prompt_toolkit.completion import Completer, DummyCompleter
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.output.vt100 import Vt100_Output

from mycode import CancelledEvent, ErrorEvent, Event, TextEvent, ToolDoneEvent, ToolStartEvent, UserMessageEvent
from mycode.agent import Agent
from mycode.messages import ConversationMessage, TextBlock, build_message, merge_user_messages, text_block
from mycode.models import ModelMetadata
from mycode.providers import get_provider_adapter, list_env_discoverable_providers
from mycode.providers.base import MessageDone, ProviderStreamEvent
from mycode_cli.background import BackgroundJob
from mycode_cli.config import PermissionConfig, ResolvedProvider, Settings, WebConfig, get_settings, resolve_provider
from mycode_cli.permissions import ToolReviewRequest
from mycode_cli.runtime import LocalAgentHost
from mycode_cli.sessions import SessionLockedError, SessionStore
from mycode_cli.tui import chat as chat_module
from mycode_cli.tui.chat import (
    TerminalChat,
    _build_chat_key_bindings,
    _PromptCompleter,
)
from mycode_cli.tui.terminal import Terminal
from mycode_cli.tui.theme import TOOL_MARKER
from mycode_cli.workspace import CliDeps

type _MakeChat = Callable[..., TerminalChat]


@pytest.fixture(autouse=True)
def cli_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".mycode"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MYCODE_HOME", str(home))
    for provider in list_env_discoverable_providers():
        for env_name in get_provider_adapter(provider).env_api_key_names:
            monkeypatch.delenv(env_name, raising=False)
    return home


def settings_for(cwd: str) -> Settings:
    return Settings(
        providers={},
        cwd=cwd,
        project=cwd,
        config_paths=[],
    )


PROVIDER = ResolvedProvider(
    provider_name="anthropic",
    provider="anthropic",
    model="claude-sonnet-4-6",
    api_key=None,
    api_base=None,
    metadata=ModelMetadata(provider="anthropic", model="claude-sonnet-4-6"),
)


@pytest.fixture
def make_chat(tmp_path: Path) -> Iterator[_MakeChat]:
    chats: list[TerminalChat] = []

    def factory(
        agent: object | None = None,
        harness: TerminalHarness | None = None,
        *,
        settings: Settings | None = None,
        store: SessionStore | None = None,
        resolved_provider: ResolvedProvider = PROVIDER,
        session_id: str = "s",
    ) -> TerminalChat:
        chat = TerminalChat(
            settings=settings or settings_for(str(tmp_path)),
            store=store or SessionStore(data_dir=tmp_path / "sessions"),
            resolved_provider=resolved_provider,
            session_id=session_id,
        )
        if agent is not None:
            chat.agent = cast(Any, agent)
        if harness is not None:
            chat.terminal = harness.terminal
        chats.append(chat)
        return chat

    try:
        yield factory
    finally:
        for chat in chats:
            chat._lock.release()


class _AttachmentAgent:
    model = "claude-sonnet-4-6"

    def __init__(
        self,
        *,
        supports_image_input: bool = True,
        supports_pdf_input: bool = True,
    ) -> None:
        self.supports_image_input = supports_image_input
        self.supports_pdf_input = supports_pdf_input

    def cancel(self) -> None:
        return None


async def test_new_session_keeps_configured_tools_and_uses_the_new_session_directory(
    harness: TerminalHarness, tmp_path: Path, make_chat: _MakeChat
) -> None:
    store = SessionStore(data_dir=tmp_path / "sessions")
    settings = replace(settings_for(str(tmp_path)), web=WebConfig(search="tavily"))
    chat = make_chat(harness=harness, settings=settings, store=store, session_id="old")
    tools = list(chat.agent.tools)

    assert await chat._run_command("/new")

    assert chat.session_id != "old"
    assert "websearch" in tools
    assert "agent" in tools
    assert list(chat.agent.tools) == tools
    deps = cast(CliDeps, chat.agent.deps)
    # The subagent host is rebuilt with the agent, for the new session.
    assert isinstance(deps.agents, LocalAgentHost)
    assert deps.agents.session_id == chat.session_id
    assert deps == CliDeps(
        cwd=tmp_path,
        tool_output_dir=store.tool_output_dir(chat.session_id),
        web=settings.web,
        jobs=chat.jobs,
        agents=deps.agents,
    )


async def test_switching_sessions_moves_the_claim_and_refuses_one_open_elsewhere(
    harness: TerminalHarness, tmp_path: Path, make_chat: _MakeChat
) -> None:
    chat = make_chat(_AttachmentAgent(), harness)
    store = chat.store
    await store.record_user_turn("busy", cwd=str(tmp_path), text="busy session")
    with pytest.raises(SessionLockedError):
        store.lock("s", "the web server")

    async def resume_busy() -> None:
        before = len(harness.text())

        async def pick() -> None:
            await harness.wait_for(lambda: "busy session" in harness.text()[before:])
            harness.pipe.send_text("\r")

        async with asyncio.TaskGroup() as group:
            group.create_task(pick())
            group.create_task(chat._run_command("/resume"))

    async def main() -> None:
        with store.lock("busy", "the web server"):
            await resume_busy()
            assert chat.session_id == "s"
        await resume_busy()

    await chat.terminal.run(main)

    assert "session busy is in use by the web server" in harness.text()
    assert chat.session_id == "busy"
    with store.lock("s", "the web server"):
        pass
    with pytest.raises(SessionLockedError):
        store.lock("busy", "the web server")


async def test_resume_stays_put_when_the_picked_session_was_deleted(
    harness: TerminalHarness, tmp_path: Path, make_chat: _MakeChat
) -> None:
    chat = make_chat(_AttachmentAgent(), harness)
    await chat.store.create_session("other", cwd=str(tmp_path))

    async def main() -> None:
        async def delete_then_pick() -> None:
            await harness.wait_for(lambda: "New chat" in harness.text())
            # The web UI deletes the session while the picker is open.
            await chat.store.delete_session("other")
            harness.pipe.send_text("\r")

        async with asyncio.TaskGroup() as group:
            group.create_task(delete_then_pick())
            group.create_task(chat._run_command("/resume"))

    await chat.terminal.run(main)

    assert chat.session_id == "s"
    assert "session no longer exists" in harness.text()


async def _submit(
    tmp_path: Path, steps: list[tuple[str | bytes, str | None]], *, completer: Completer | None = None
) -> str:
    """Drive the chat input with ``(keys, wait_for_text)`` steps and return the first submitted text."""

    with create_pipe_input() as pipe:
        output = StringIO()
        terminal = Terminal(
            history_path=str(tmp_path / "history"),
            completer=completer or DummyCompleter(),
            key_bindings=_build_chat_key_bindings(),
            input=pipe,
            output=Vt100_Output(stdout=output, get_size=lambda: Size(rows=24, columns=80), term="xterm-256color"),
        )
        harness = TerminalHarness(terminal, pipe, output)
        results: list[str] = []

        async def main() -> None:
            async def drive_input() -> None:
                for keys, expected in steps:
                    before = len(harness.text())
                    if isinstance(keys, bytes):
                        pipe.send_bytes(keys)
                    else:
                        pipe.send_text(keys)
                    if expected is not None:
                        await harness.wait_for(
                            lambda expected=expected, before=before: expected in harness.text()[before:]
                        )

            async with asyncio.timeout(5), asyncio.TaskGroup() as group:
                group.create_task(drive_input())
                submitted = group.create_task(terminal.read())
            results.append(submitted.result())

        await terminal.run(main)
    return results[0]


class TestPromptInput:
    async def test_enter_submits_unique_slash_completion(self, tmp_path: Path) -> None:
        result = await _submit(tmp_path, [("/m", "/model"), ("\r", None)], completer=_PromptCompleter())

        assert result == "/model"

    async def test_enter_accepts_ambiguous_slash_completion_before_submit(self, tmp_path: Path) -> None:
        result = await _submit(
            tmp_path, [("/r", "/resume"), ("\r", "❯ /resume"), ("\r", None)], completer=_PromptCompleter()
        )

        assert result == "/resume "

    async def test_enter_accepts_path_completion(self, tmp_path: Path) -> None:
        (tmp_path / "folder").mkdir()
        (tmp_path / "folder" / "bar.txt").write_text("x", encoding="utf-8")

        result = await _submit(
            tmp_path,
            [("@f", "@folder/"), ("\r", "@folder/bar.txt"), ("\r", "❯ @folder/bar.txt"), ("\r", None)],
            completer=_PromptCompleter(cwd=str(tmp_path)),
        )

        assert result == "@folder/bar.txt"

    @pytest.mark.parametrize(
        ("pasted", "expected"),
        [
            pytest.param("{a}", "@{a}", id="single-image"),
            pytest.param('"{b}"', "@'{b}'", id="quoted-space-path"),
            pytest.param("{a} '{b}'", "@{a} @'{b}'", id="multiple-paths"),
            pytest.param("{note}", "@{note}", id="text-file"),
            pytest.param("hello world", "hello world", id="non-file-text"),
        ],
    )
    async def test_bracketed_paste_rewrites_existing_file_paths(
        self, tmp_path: Path, pasted: str, expected: str
    ) -> None:
        files = {"a": tmp_path / "a.png", "b": tmp_path / "b b.jpg", "note": tmp_path / "note.txt"}
        files["a"].write_bytes(b"x")
        files["b"].write_bytes(b"x")
        files["note"].write_text("x", encoding="utf-8")
        raw = pasted.format(**files)

        result = await _submit(tmp_path, [(b"\x1b[200~" + raw.encode() + b"\x1b[201~\r", None)])

        assert result == expected.format(**files)


class TestAttachments:
    async def test_turn_sends_text_and_media_at_the_attachment_limits(
        self, harness: TerminalHarness, tmp_path: Path, make_chat: _MakeChat
    ) -> None:
        code_file = tmp_path.resolve() / "main.py"
        image = image_bytes((2000, 10))
        pdf = pdf_bytes(20)
        code_file.write_text("print(42)\n", encoding="utf-8")
        (tmp_path / "diagram.png").write_bytes(image)
        (tmp_path / "report.pdf").write_bytes(pdf)
        agent = _TurnAgent()
        agent.finish.set()
        chat = make_chat(agent, harness)

        async def main() -> None:
            await chat._run_turn("check @main.py @diagram.png @report.pdf")

        await chat.terminal.run(main)

        [message] = agent.turns
        assert message["role"] == "user"
        assert message["content"] == [
            {"type": "text", "text": "check @main.py @diagram.png @report.pdf"},
            {
                "type": "text",
                "text": f'<file name="{code_file}">\nprint(42)\n</file>',
                "meta": {"attachment": True, "path": str(code_file)},
            },
            {
                "type": "image",
                "data": base64.b64encode(image).decode("ascii"),
                "mime_type": "image/png",
                "name": "diagram.png",
            },
            {
                "type": "document",
                "data": base64.b64encode(pdf).decode("ascii"),
                "mime_type": "application/pdf",
                "name": "report.pdf",
            },
        ]

    async def test_names_files_that_are_not_included_by_path_in_prompt_order(
        self, harness: TerminalHarness, tmp_path: Path, make_chat: _MakeChat
    ) -> None:
        image_file = tmp_path.resolve() / "diagram.png"
        pdf_file = tmp_path.resolve() / 'report <"draft">.pdf'
        binary_file = tmp_path.resolve() / "blob.bin"
        image_file.write_bytes(image_bytes((4, 4)))
        pdf_file.write_bytes(pdf_bytes(1))
        binary_file.write_bytes(b"\x00\x01\x02\xff\xfe")
        agent = _TurnAgent(supports_pdf_input=False)
        agent.finish.set()
        chat = make_chat(agent, harness)

        async def main() -> None:
            await chat._run_turn(f"check @{image_file} @{shlex.quote(str(pdf_file))} @{binary_file}")

        await chat.terminal.run(main)

        [message] = agent.turns
        image, pdf, binary = message["content"][1:]
        assert image["type"] == "image"
        assert pdf["type"] == "text"
        assert pdf.get("meta") == {"attachment": True, "path": str(pdf_file)}
        assert pdf["text"].startswith(f'<file name="{html.escape(str(pdf_file), quote=True)}">')
        assert f"The file is at {pdf_file}." in pdf["text"]
        assert binary["type"] == "text"
        assert binary.get("meta") == {"attachment": True, "path": str(binary_file)}
        assert binary["text"].startswith(f'<file name="{html.escape(str(binary_file), quote=True)}">')
        assert f"The file is at {binary_file}." in binary["text"]


class TestToolReview:
    @pytest.mark.parametrize(
        ("keys", "script", "decision", "cancelled", "expected_header"),
        [
            pytest.param("\r", None, "allow", False, f"{TOOL_MARKER} Review  Bash", id="allow"),
            pytest.param("\x1b[B\r", None, "deny", True, f"{TOOL_MARKER} Review  Bash", id="deny"),
            pytest.param("\x1b", None, "deny", True, f"{TOOL_MARKER} Review  Bash", id="dismiss"),
            pytest.param(
                "\r",
                "Run the tests",
                "allow",
                False,
                f"{TOOL_MARKER} Review  Bash  python: Run the tests",
                id="nested-python",
            ),
        ],
    )
    async def test_review_prints_the_request_and_uses_the_chooser(
        self,
        harness: TerminalHarness,
        make_chat: _MakeChat,
        keys: str,
        script: str | None,
        decision: str,
        cancelled: bool,
        expected_header: str,
    ) -> None:
        cancels: list[str] = []
        results: list[str] = []

        class _ReviewAgent(_AttachmentAgent):
            context_window = None

            @override
            def cancel(self) -> None:
                cancels.append("cancel")

            async def achat(self, message: str) -> AsyncIterator[Event]:
                yield ToolStartEvent(
                    tool_call={"type": "tool_use", "id": "call-1", "name": "bash", "input": {"command": "rm -rf build"}}
                )
                request = ToolReviewRequest("call-1", "bash", "rm -rf build", PermissionConfig(), script=script)
                results.append(await chat._review_tool_call(request))
                yield ToolDoneEvent(tool_use_id="call-1", output="", is_error=False)

        chat = make_chat(_ReviewAgent(), harness)

        async def main() -> None:
            async def drive_input() -> None:
                await harness.wait_for(lambda: "Allow" in harness.text())
                harness.pipe.send_text(keys)

            renderer = await chat._turn_renderer()
            async with asyncio.TaskGroup() as group:
                group.create_task(drive_input())
                group.create_task(renderer.render(chat.agent, "rm the build"))

        await chat.terminal.run(main)

        rendered = harness.text()
        assert results == [decision]
        assert cancels == (["cancel"] if cancelled else [])
        # A denial stops the turn, so it holds background wakes like Esc does.
        assert chat.jobs.suspended is cancelled
        # The decided review is a block of the turn, apart from the tool block after it.
        assert f"{expected_header}\n  rm -rf build\n\n{TOOL_MARKER} Bash  rm -rf build\n" in rendered
        # The open review blocks on a permission; an allow resumes the work.
        blocked, *after = harness.statuses()
        assert blocked == {"state": "blocked", "app": "mycode", "kind": "permission", "msg": "Bash rm -rf build"}
        assert [report["state"] for report in after] == (["clear"] if cancelled else ["working", "clear"])

    async def test_parallel_reviews_queue_one_at_a_time_and_name_their_agent(
        self, harness: TerminalHarness, make_chat: _MakeChat
    ) -> None:
        results: list[str] = []

        class _ParallelAgent(_AttachmentAgent):
            context_window = None

            async def achat(self, message: str) -> AsyncIterator[Event]:
                # Two blocking subagents ask at once.
                async def review(number: int) -> None:
                    request = ToolReviewRequest(
                        f"call-{number}", "bash", f"make {number}", PermissionConfig(), agent=f"Task {number}"
                    )
                    results.append(f"Task {number}: {await chat._review_tool_call(request)}")

                await asyncio.gather(review(1), review(2))
                yield TextEvent(delta="done")

        chat = make_chat(_ParallelAgent(), harness)

        async def main() -> None:
            async def drive_input() -> None:
                await harness.wait_for(lambda: "agent: Task 1" in harness.text())
                harness.pipe.send_text("\r")
                await harness.wait_for(lambda: "agent: Task 2" in harness.text())
                harness.pipe.send_text("\x1b[B\r")

            renderer = await chat._turn_renderer()
            async with asyncio.TaskGroup() as group:
                group.create_task(drive_input())
                group.create_task(renderer.render(chat.agent, "build both"))

        await chat.terminal.run(main)

        rendered = harness.text()
        # One chooser at a time: the second request shows only once the first is decided.
        assert results == ["Task 1: allow", "Task 2: deny"]
        assert rendered.index("agent: Task 1") < rendered.index("agent: Task 2")
        assert f"{TOOL_MARKER} Review  Bash  agent: Task 1\n  make 1\n" in rendered
        assert f"{TOOL_MARKER} Review  Bash  agent: Task 2\n  make 2\n" in rendered


class _TurnAgent(_AttachmentAgent):
    """Fake agent whose first turn waits for ``finish`` or a cancel, then delivers pending steers."""

    context_window = None

    def __init__(
        self,
        *,
        accepting: bool = True,
        fail_commit: bool = False,
        supports_image_input: bool = True,
        supports_pdf_input: bool = True,
    ) -> None:
        super().__init__(supports_image_input=supports_image_input, supports_pdf_input=supports_pdf_input)
        self.accepting = accepting
        self.fail_commit = fail_commit
        self.messages: list[ConversationMessage] = []
        self.steers: list[ConversationMessage] = []
        self.turns: list[ConversationMessage] = []
        self.cancels = 0
        self.finish = asyncio.Event()

    def steer(self, message: ConversationMessage) -> bool:
        if self.accepting:
            self.steers.append(message)
        return self.accepting

    def take_steers(self) -> list[ConversationMessage]:
        steers, self.steers = self.steers, []
        return steers

    def pending_steers(self) -> list[ConversationMessage]:
        return list(self.steers)

    @override
    def cancel(self) -> None:
        self.cancels += 1
        self.finish.set()

    async def achat(self, message: ConversationMessage) -> AsyncIterator[Event]:
        self.turns.append(message)
        # The real achat() commits a stamped copy of its input before anything
        # else can stop it.
        if self.fail_commit and len(self.turns) > 1:
            raise OSError("disk full")
        self.messages.append({**message, "meta": {**(message.get("meta") or {}), "created_at": "2026-01-01T00:00:00Z"}})
        if len(self.turns) == 1:
            await self.finish.wait()
        if self.cancels:
            yield CancelledEvent()
            return
        if steers := self.take_steers():
            delivered = merge_user_messages(steers, steer=True)
            self.messages.append(delivered)
            yield UserMessageEvent(message=delivered)
        yield TextEvent(delta=f"answer {len(self.turns)}")


def _steered(agent: _TurnAgent) -> list[ConversationMessage]:
    return [message for message in agent.messages if message.get("meta", {}).get("steer")]


class TestMidTurnInput:
    """Enter steers and Ctrl+Q queues while a turn runs; Alt+Up and Esc take the pending input back."""

    @staticmethod
    async def _turn(
        harness: TerminalHarness,
        chat: TerminalChat,
        agent: _TurnAgent,
        steps: list[tuple[str, str | None]],
        *,
        finish: bool = True,
        after: list[str] | None = None,
    ) -> list[str]:
        """Run one turn while typing ``steps``, let it finish, then submit ``after`` and return what is read."""

        read: list[str] = []

        async def main() -> None:
            turn = asyncio.create_task(chat._run_turn("first"))
            await harness.wait_for(lambda: chat.terminal.busy)
            for keys, expected in steps:
                before = len(harness.text())
                harness.pipe.send_text(keys)
                if expected is not None:
                    await harness.wait_for(lambda expected=expected, before=before: expected in harness.text()[before:])
            if finish:
                agent.finish.set()
            await turn
            for key in after or []:
                harness.pipe.send_text(key)
                read.append(await harness.terminal.read())

        await harness.terminal.run(main)
        return read

    async def test_enter_steers_with_the_built_message(
        self, harness: TerminalHarness, tmp_path: Path, make_chat: _MakeChat
    ) -> None:
        notes = tmp_path.resolve() / "notes.txt"
        notes.write_text("remember sqlite", encoding="utf-8")
        agent = _TurnAgent()
        chat = make_chat(agent, harness)

        await self._turn(harness, chat, agent, [("use @notes.txt\r", "steer use @notes.txt")])

        [steer] = _steered(agent)
        assert steer["content"] == [
            {"type": "text", "text": "use @notes.txt"},
            {
                "type": "text",
                "text": f'<file name="{notes}">\nremember sqlite\n</file>',
                "meta": {"attachment": True, "path": str(notes)},
            },
        ]
        assert len(steer["meta"]["input_ids"]) == 1
        rendered = harness.text()
        assert "steer use @notes.txt" in rendered
        assert "❯ use @notes.txt  steer" in rendered
        assert len(agent.turns) == 1
        assert [report["state"] for report in harness.statuses()] == ["working", "done", "clear"]

    async def test_refused_steer_and_ctrl_q_queue_for_the_next_turn(
        self, harness: TerminalHarness, make_chat: _MakeChat
    ) -> None:
        agent = _TurnAgent(accepting=False)
        chat = make_chat(agent, harness)

        await self._turn(harness, chat, agent, [("one\r", "queued one"), ("two\x11", "queued two")])

        merged = agent.turns[1]
        assert merged["content"] == [{"type": "text", "text": "one"}, {"type": "text", "text": "two"}]
        assert "steer" not in merged["meta"]
        assert len(set(merged["meta"]["input_ids"])) == 2
        rendered = harness.text()
        assert "queued one" in rendered
        assert "queued two" in rendered
        assert "❯ one\n\n  two\n" in rendered
        assert "answer 2" in rendered

    async def test_ctrl_q_queues_even_when_steering_works(self, harness: TerminalHarness, make_chat: _MakeChat) -> None:
        agent = _TurnAgent()
        chat = make_chat(agent, harness)

        await self._turn(harness, chat, agent, [("later\x11", "queued later")])

        assert _steered(agent) == []
        assert agent.turns[1]["content"] == [text_block("later")]

    @pytest.mark.parametrize("command", ["/model", "exit", "quit"])
    async def test_commands_are_refused_during_a_turn_and_stay_in_the_input(
        self, harness: TerminalHarness, make_chat: _MakeChat, command: str
    ) -> None:
        agent = _TurnAgent()
        chat = make_chat(agent, harness)

        read = await self._turn(
            harness, chat, agent, [(f"{command}\r", "commands are unavailable during a turn")], after=["\r"]
        )

        assert _steered(agent) == []
        assert len(agent.turns) == 1
        assert "commands are unavailable during a turn" in harness.text()
        assert read == [command]

    async def test_compact_with_text_is_sent_as_a_steer(self, harness: TerminalHarness, make_chat: _MakeChat) -> None:
        agent = _TurnAgent()
        chat = make_chat(agent, harness)

        await self._turn(harness, chat, agent, [("/compact some text\r", "steer /compact some text")])

        [steer] = _steered(agent)
        assert steer["content"] == [{"type": "text", "text": "/compact some text"}]
        assert "commands are unavailable during a turn" not in harness.text()

    async def test_alt_up_takes_back_steers_and_queue_ahead_of_the_draft(
        self, harness: TerminalHarness, make_chat: _MakeChat
    ) -> None:
        agent = _TurnAgent()
        chat = make_chat(agent, harness)

        read = await self._turn(
            harness,
            chat,
            agent,
            [("a\r", "steer a"), ("b\x11", "queued b"), ("draft", "draft"), ("\x1b[1;3A", "❯ a")],
            after=["\r"],
        )

        assert _steered(agent) == []
        assert len(agent.turns) == 1
        assert read == ["a\n\nb\n\ndraft"]

    async def test_alt_up_after_the_agent_took_a_steer_leaves_it_to_its_delivery(
        self, harness: TerminalHarness, make_chat: _MakeChat
    ) -> None:
        class DeliveringAgent(_TurnAgent):
            def __init__(self) -> None:
                super().__init__()
                self.taken = asyncio.Event()
                self.deliver = asyncio.Event()

            @override
            def take_steers(self) -> list[ConversationMessage]:
                steers = super().take_steers()
                if steers:
                    self.taken.set()
                return steers

            @override
            async def achat(self, message: ConversationMessage) -> AsyncIterator[Event]:
                async for event in super().achat(message):
                    if event.type == "user_message":
                        await self.deliver.wait()
                    yield event

        agent = DeliveringAgent()
        chat = make_chat(agent, harness)
        read: list[str] = []

        async def main() -> None:
            turn = asyncio.create_task(chat._run_turn("first"))
            await harness.wait_for(lambda: chat.terminal.busy)
            harness.pipe.send_text("a\r")
            await harness.wait_for(lambda: "steer a" in harness.text())
            harness.pipe.send_text("b\x11")
            await harness.wait_for(lambda: "queued b" in harness.text())
            before = len(harness.text())
            harness.pipe.send_text("draft")
            await harness.wait_for(lambda: "draft" in harness.text()[before:])
            agent.finish.set()
            await asyncio.wait_for(agent.taken.wait(), timeout=2)
            # Alt+Up while `a` is being delivered takes back `b`, leaving `a` to finish delivering.
            before_take_back = len(harness.text())
            harness.pipe.send_text("\x1b[1;3A")
            await harness.wait_for(lambda: "❯ b" in harness.text()[before_take_back:])
            agent.deliver.set()
            await turn
            harness.pipe.send_text("\r")
            read.append(await harness.terminal.read())

        await harness.terminal.run(main)

        assert len(agent.turns) == 1
        assert read == ["b\n\ndraft"]
        assert [steer["content"] for steer in _steered(agent)] == [[{"type": "text", "text": "a"}]]
        assert harness.text().count("❯ a  steer") == 1

    async def test_error_returns_the_steer_then_the_queue_ahead_of_the_draft(
        self, harness: TerminalHarness, make_chat: _MakeChat
    ) -> None:
        class FailingAgent(_TurnAgent):
            @override
            async def achat(self, message: ConversationMessage) -> AsyncIterator[Event]:
                self.turns.append(message)
                self.messages.append(message)
                await self.finish.wait()
                yield ErrorEvent(message="provider failed")

        agent = FailingAgent()
        chat = make_chat(agent, harness)

        read = await self._turn(
            harness,
            chat,
            agent,
            [("a\r", "steer a"), ("b\x11", "queued b"), ("draft", "draft")],
            after=["\r"],
        )

        assert _steered(agent) == []
        assert len(agent.turns) == 1
        assert read == ["a\n\nb\n\ndraft"]
        assert harness.statuses()[1] == {"state": "error", "app": "mycode", "msg": "provider failed"}

    async def test_esc_takes_back_then_cancels(self, harness: TerminalHarness, make_chat: _MakeChat) -> None:
        agent = _TurnAgent()
        chat = make_chat(agent, harness)

        read = await self._turn(
            harness,
            chat,
            agent,
            [("a\r", "steer a"), ("b\x11", "queued b"), ("\x1b", None)],
            finish=False,
            after=["\r"],
        )

        assert agent.cancels == 1
        assert len(agent.turns) == 1
        assert "cancelled" in harness.text()
        assert read == ["a\n\nb"]
        assert [report["state"] for report in harness.statuses()] == ["working", "idle", "clear"]

    async def test_a_queued_turn_whose_commit_fails_returns_to_the_editor(
        self, harness: TerminalHarness, make_chat: _MakeChat
    ) -> None:
        agent = _TurnAgent(fail_commit=True)
        chat = make_chat(agent, harness)
        read: list[str] = []

        async def main() -> None:
            turn = asyncio.create_task(chat._run_turn("first"))
            await harness.wait_for(lambda: chat.terminal.busy)
            harness.pipe.send_text("later\x11")
            await harness.wait_for(lambda: "queued later" in harness.text())
            agent.finish.set()
            with pytest.raises(OSError, match="disk full"):
                await turn
            harness.pipe.send_text("\r")
            read.append(await harness.terminal.read())

        await harness.terminal.run(main)

        assert len(agent.turns) == 2
        assert read == ["later"]

    async def test_a_committed_turn_is_not_returned_to_the_editor(
        self, harness: TerminalHarness, tmp_path: Path, make_chat: _MakeChat, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The real SDK commits a stamped copy of the input, not the object the TUI built."""

        release = asyncio.Event()

        class Adapter:
            calls = 0

            async def stream_turn(self, request: object) -> AsyncIterator[ProviderStreamEvent]:
                Adapter.calls += 1
                if Adapter.calls == 1:
                    await release.wait()
                yield MessageDone({"role": "assistant", "content": [{"type": "text", "text": "ok"}]})

        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
        monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: Adapter())
        agent = Agent(
            model="claude-sonnet-4-6", provider="anthropic", session_dir=tmp_path / "sessions", session_id="s"
        )
        chat = make_chat(agent, harness)
        read: list[str] = []

        async def main() -> None:
            turn = asyncio.create_task(chat._run_turn("first"))
            await harness.wait_for(lambda: chat.terminal.busy)
            harness.pipe.send_text("later\x11")
            await harness.wait_for(lambda: "queued later" in harness.text())
            release.set()
            await turn
            harness.pipe.send_text("draft\r")
            read.append(await harness.terminal.read())

        await harness.terminal.run(main)

        assert [m["role"] for m in agent.messages] == ["user", "assistant", "user", "assistant"]
        assert agent.messages[2]["meta"]["input_ids"]
        assert read == ["draft"]

    async def test_esc_while_the_queued_turn_is_prepared_returns_the_queue(
        self, harness: TerminalHarness, make_chat: _MakeChat, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        agent = _TurnAgent()
        preparing = asyncio.Event()
        second_prepare = asyncio.Event()
        release = asyncio.Event()

        load_totals = SessionStore.load_totals

        async def gated(store: SessionStore, session_id: str) -> Any:
            if preparing.is_set():
                second_prepare.set()
                await release.wait()
            preparing.set()
            return await load_totals(store, session_id)

        monkeypatch.setattr(SessionStore, "load_totals", gated)
        chat = make_chat(agent, harness)
        read: list[str] = []

        async def main() -> None:
            turn = asyncio.create_task(chat._run_turn("first"))
            await harness.wait_for(lambda: chat.terminal.busy)
            harness.pipe.send_text("later\x11")
            await harness.wait_for(lambda: "queued later" in harness.text())
            agent.finish.set()
            await asyncio.wait_for(second_prepare.wait(), timeout=2)
            # The first turn is over and the queued turn is being prepared.
            harness.pipe.send_text("\x1b")
            await harness.wait_for(lambda: agent.cancels == 1)
            release.set()
            await turn
            harness.pipe.send_text("\r")
            read.append(await harness.terminal.read())

        await harness.terminal.run(main)

        assert len(agent.turns) == 1
        assert read == ["later"]
        assert "answer 2" not in harness.text()


class TestModelSwitch:
    @pytest.fixture
    def chat(self, harness: TerminalHarness, tmp_path: Path, cli_home: Path, make_chat: _MakeChat) -> TerminalChat:
        cli_home.mkdir(parents=True)
        providers = {
            "alpha": {
                "type": "openai_chat",
                "api_key": "k",
                "base_url": "http://alpha",
                "supports_reasoning_effort": True,
                "models": {"a1": {"reasoning_efforts": ["low", "high"]}, "a2": {}},
            },
            "beta": {"type": "openai_chat", "api_key": "k", "base_url": "http://beta", "models": {"b1": {}}},
        }
        (cli_home / "config.json").write_text(json.dumps({"providers": providers}))
        settings = get_settings(str(tmp_path))
        return make_chat(
            harness=harness,
            settings=settings,
            resolved_provider=resolve_provider(settings, provider_name="alpha", model="a1"),
        )

    @pytest.mark.parametrize(
        ("query", "keys", "expected"),
        [
            pytest.param("", "\x1b[B\x1b[B\r", ("beta", "b1", "http://beta"), id="every-provider"),
            # Esc would cancel a picker, so the switch proves none opened.
            pytest.param("a2", "\x1b", ("alpha", "a2", "http://alpha"), id="exact-name"),
            pytest.param("beta/b9", "\x1b", ("beta", "b9", "http://beta"), id="provider-slash-model"),
            pytest.param("bet", "\r", ("beta", "b1", "http://beta"), id="filtered-picker"),
        ],
    )
    async def test_switch_model(
        self,
        chat: TerminalChat,
        harness: TerminalHarness,
        query: str,
        keys: str,
        expected: tuple[str, str, str],
    ) -> None:
        async def main() -> None:
            async def send() -> None:
                await harness.wait_for(lambda: "type to filter" in harness.text())
                harness.pipe.send_text(keys)

            task = asyncio.create_task(send())
            try:
                async with asyncio.timeout(5):
                    await chat._run_command(f"/model {query}".strip())
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        await chat.terminal.run(main)

        assert (chat.resolved_provider.provider_name, chat.agent.model, chat.agent.api_base) == expected

    async def test_failed_rebuild_keeps_the_current_session_and_agent(
        self, chat: TerminalChat, harness: TerminalHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        agent, resolved, jobs = chat.agent, chat.resolved_provider, chat.jobs

        def unreadable(**_kwargs: object) -> None:
            raise PermissionError("session file is unreadable")

        monkeypatch.setattr("mycode_cli.tui.chat.build_agent", unreadable)

        async def main() -> None:
            await chat._run_command("/model a2")
            await chat._run_command("/effort high")
            await chat._run_command("/new")

        await chat.terminal.run(main)

        assert (chat.agent, chat.resolved_provider, chat.jobs, chat.session_id) == (agent, resolved, jobs, "s")
        assert harness.text().count("session file is unreadable") == 3


def _job_block(tool_use_id: str = "toolu_1") -> TextBlock:
    return text_block(
        "Background bash finished (pid 1, exit code 1): pytest -q\nLog: /x.log\n\nline a\nline b",
        meta={"job": {"id": "job_1", "tool_use_id": tool_use_id, "name": "bash", "label": "pytest -q", "exit_code": 1}},
    )


class TestBackgroundJobs:
    """A finished background job steers the running turn, or wakes the idle loop with its own turn."""

    CARD = f"{TOOL_MARKER} Background finished  pytest -q  exit 1"

    async def test_result_during_a_turn_is_delivered_as_a_steer(
        self, harness: TerminalHarness, make_chat: _MakeChat
    ) -> None:
        agent = _TurnAgent()
        chat = make_chat(agent, harness)
        block = _job_block()

        async def main() -> None:
            turn = asyncio.create_task(chat._run_turn("first"))
            await harness.wait_for(lambda: len(agent.turns) == 1)
            await chat.jobs.notify(block)
            agent.finish.set()
            await turn

        await harness.terminal.run(main)

        [steer] = _steered(agent)
        assert steer["content"] == [block]
        assert steer["meta"]["input_ids"] == []
        assert len(agent.turns) == 1
        assert chat.jobs.pending == []
        rendered = harness.text()
        assert f"{self.CARD}\n  line a\n  line b\n\nanswer 1\n" in rendered
        # No user echo or steer tag: the job text stays out of the echo.
        assert "steer" not in rendered
        assert "❯ " not in rendered
        assert "Background bash finished" not in rendered

    async def test_refused_steer_leaves_the_result_for_a_wake_turn(
        self, harness: TerminalHarness, make_chat: _MakeChat
    ) -> None:
        agent = _TurnAgent(accepting=False)
        chat = make_chat(agent, harness)
        block = _job_block()
        after_turn: list[tuple[int, list[TextBlock]]] = []

        async def main() -> None:
            turn = asyncio.create_task(chat._run_turn("first"))
            await harness.wait_for(lambda: len(agent.turns) == 1)
            await chat.jobs.notify(block)
            agent.finish.set()
            await turn
            after_turn.append((len(agent.turns), list(chat.jobs.pending)))
            loop = asyncio.create_task(chat._main())
            await harness.wait_for(lambda: len(agent.turns) == 2 and not chat.terminal.busy)
            harness.pipe.send_text("\x04")
            await loop

        await harness.terminal.run(main)

        assert after_turn == [(1, [block])]
        assert agent.turns[1] == build_message("user", [block])
        assert chat.jobs.pending == []
        assert harness.text().count(self.CARD) == 1

    async def test_refused_steer_rides_with_the_queued_turn(
        self, harness: TerminalHarness, make_chat: _MakeChat
    ) -> None:
        agent = _TurnAgent(accepting=False)
        chat = make_chat(agent, harness)
        block = _job_block()

        async def main() -> None:
            turn = asyncio.create_task(chat._run_turn("first"))
            await harness.wait_for(lambda: chat.terminal.busy)
            harness.pipe.send_text("two\x11")
            await harness.wait_for(lambda: "queued two" in harness.text())
            await chat.jobs.notify(block)
            agent.finish.set()
            await turn

        await harness.terminal.run(main)

        assert len(agent.turns) == 2
        assert agent.turns[1]["content"] == [block, {"type": "text", "text": "two"}]
        assert chat.jobs.pending == []
        rendered = harness.text()
        assert rendered.count(self.CARD) == 1
        assert rendered.index(self.CARD) < rendered.index("❯ two")

    async def test_idle_result_wakes_the_session_without_input(
        self, harness: TerminalHarness, make_chat: _MakeChat
    ) -> None:
        # An idle agent refuses steers, as the real one does.
        agent = _TurnAgent(accepting=False)
        agent.finish.set()
        chat = make_chat(agent, harness)
        block = _job_block()

        async def main() -> None:
            loop = asyncio.create_task(chat._main())
            await harness.wait_for(lambda: any(status["state"] == "idle" for status in harness.statuses()))
            await chat.jobs.notify(block)
            await harness.wait_for(lambda: len(agent.turns) == 1 and not chat.terminal.busy)
            harness.pipe.send_text("\x04")
            await loop

        await harness.terminal.run(main)

        assert agent.turns == [build_message("user", [block])]
        assert chat.jobs.pending == []
        rendered = harness.text()
        assert rendered.count(self.CARD) == 1
        # The reply is spaced from the card like any other block.
        assert f"{self.CARD}\n  line a\n  line b\n\n" in rendered
        assert "answer 1" in rendered

    async def test_esc_holds_wakes_until_the_next_user_message(
        self, harness: TerminalHarness, make_chat: _MakeChat
    ) -> None:
        agent = _TurnAgent(accepting=False)
        chat = make_chat(agent, harness)
        block = _job_block()
        after_stop: list[tuple[bool, list[TextBlock]]] = []

        async def main() -> None:
            turn = asyncio.create_task(chat._run_turn("first"))
            await harness.wait_for(lambda: len(agent.turns) == 1 and chat.terminal.busy)
            await chat.jobs.notify(block)
            harness.pipe.send_text("\x1b")
            await turn
            after_stop.append((chat.jobs.suspended, list(chat.jobs.pending)))
            loop = asyncio.create_task(chat._main())
            await harness.wait_for(lambda: "mycode · anthropic" in harness.text())
            assert len(agent.turns) == 1
            harness.pipe.send_text("next\r")
            await harness.wait_for(lambda: len(agent.turns) == 2 and not chat.terminal.busy)
            harness.pipe.send_text("\x04")
            await loop

        await harness.terminal.run(main)

        assert after_stop == [(True, [block])]
        assert agent.turns[1]["content"] == [block, {"type": "text", "text": "next"}]
        assert chat.jobs.suspended is False
        assert chat.jobs.pending == []

    async def test_a_wake_whose_commit_fails_suspends_and_keeps_the_result(
        self, harness: TerminalHarness, make_chat: _MakeChat
    ) -> None:
        agent = _TurnAgent(fail_commit=True)
        agent.finish.set()
        chat = make_chat(agent, harness)
        block = _job_block()
        read: list[str] = []

        async def main() -> None:
            await chat._run_turn("first")
            chat.jobs.pending.append(block)
            harness.terminal.set_input("draft")
            with pytest.raises(OSError, match="disk full"):
                await chat._run_turn(None)
            harness.pipe.send_text("\r")
            read.append(await harness.terminal.read())

        await harness.terminal.run(main)

        assert agent.turns[1] == build_message("user", [block])
        assert chat.jobs.suspended is True
        assert chat.jobs.pending == [block]
        assert read == ["draft"]

    async def test_new_session_stops_live_jobs(self, harness: TerminalHarness, make_chat: _MakeChat) -> None:
        chat = make_chat(harness=harness)
        old_jobs = chat.jobs
        tasks: list[asyncio.Task[None]] = []

        async def run_forever() -> None:
            await asyncio.Event().wait()

        async def main() -> None:
            task = asyncio.create_task(run_forever())
            tasks.append(task)
            old_jobs.add(
                BackgroundJob(
                    id="job_1",
                    tool_use_id="toolu_1",
                    name="bash",
                    label="sleep 100",
                    pid=1,
                    started_at="",
                    task=task,
                    kill=lambda: None,
                )
            )
            await chat._run_command("/new")
            await chat.jobs.notify(_job_block("after new"))
            woken.append(await asyncio.wait_for(chat._read_or_wake(), timeout=2))

        woken: list[str | None] = []
        await harness.terminal.run(main)

        assert tasks[0].cancelled()
        assert f"{TOOL_MARKER} stopped 1 background job\n" in harness.text()
        assert chat.jobs is not old_jobs
        assert chat.jobs.jobs == []
        assert chat.session_id != "s"
        assert cast(CliDeps, chat.agent.deps).jobs is chat.jobs
        assert woken == [None]


def _write_child(
    store: SessionStore,
    child_id: str,
    description: str,
    *,
    created_at: str,
    last: dict[str, Any] | None = None,
    messages: list[ConversationMessage] | None = None,
) -> None:
    directory = store.agents_dir("s") / child_id
    directory.mkdir(parents=True)
    info: dict[str, Any] = {
        "description": description,
        "provider": "anthropic",
        "model": "claude-sonnet-4-6",
        "effort": None,
        "permission": "safe",
        "created_at": created_at,
    }
    if last is not None:
        info["last"] = last
    (directory / "agent.json").write_text(json.dumps(info))
    (directory / "messages.jsonl").write_text("".join(json.dumps(message) + "\n" for message in messages or []))


_CHILD_MESSAGES: list[ConversationMessage] = [
    build_message("user", [text_block("find the loader")]),
    build_message("assistant", [text_block("It is in config.py")]),
]


class _FrozenDatetime(datetime):
    @classmethod
    @override
    def now(cls, tz: tzinfo | None = None) -> Self:
        return cls(2026, 1, 3, 0, 0, 12, tzinfo=tz)


class TestAgentsCommand:
    """``/agents`` lists the session's subagents, running ones first, and shows or stops the chosen one."""

    @staticmethod
    async def _run(harness: TerminalHarness, chat: TerminalChat, steps: list[tuple[str, str]]) -> bool:
        kept_open: list[bool] = []

        async def main() -> None:
            async def drive_input() -> None:
                for expected, keys in steps:
                    await harness.wait_for(lambda expected=expected: expected in harness.text())
                    harness.pipe.send_text(keys)

            try:
                async with asyncio.timeout(5), asyncio.TaskGroup() as group:
                    group.create_task(drive_input())
                    command = group.create_task(chat._run_command("/agents"))
                kept_open.append(command.result())
            finally:
                for job in chat.jobs.jobs:
                    job.task.cancel()

        await harness.terminal.run(main)
        return kept_open[0]

    @staticmethod
    def _add_running(chat: TerminalChat, kills: list[str]) -> None:
        _write_child(
            chat.store,
            "c-run",
            "Watch the build",
            # Oldest created_at, so appearing first proves running beats finished regardless of age.
            created_at="2025-12-31T00:00:00+00:00",
            messages=[build_message("user", [text_block("watch it")])],
        )

        async def run_forever() -> None:
            await asyncio.Event().wait()

        chat.jobs.add(
            BackgroundJob(
                id="job_run",
                tool_use_id="toolu_run",
                name="agent",
                label="Watch the build",
                started_at="2026-01-03T00:00:00+00:00",
                task=asyncio.create_task(run_forever()),
                kill=lambda: kills.append("toolu_run"),
                session_id="c-run",
            )
        )

    async def test_lists_running_then_finished_newest_first_and_prints_the_chosen_transcript(
        self, harness: TerminalHarness, make_chat: _MakeChat, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(chat_module, "datetime", _FrozenDatetime)
        chat = make_chat(_AttachmentAgent(), harness)
        last = {
            "tool_use_id": "c-done",
            "status": "completed",
            "tool_calls": 3,
            "duration_ms": 45_210,
            "usage": {"input_tokens": 10},
            "cost": {"total": 0.03},
            # Finished after c-lost was created, despite an earlier created_at.
            "finished_at": "2026-01-02T12:00:00+00:00",
        }
        _write_child(
            chat.store,
            "c-done",
            "Find the config loader",
            created_at="2026-01-01T00:00:00+00:00",
            last=last,
            messages=_CHILD_MESSAGES,
        )
        _write_child(chat.store, "c-lost", "Old crash", created_at="2026-01-02T00:00:00+00:00")
        kills: list[str] = []
        self._add_running(chat, kills)

        # Down once from the running row lands on the most recently finished child.
        assert await self._run(harness, chat, [("Find the config loader", "\x1b[B\r")])

        rendered = harness.text()
        running = rendered.index("Watch the build  12s")
        done = rendered.index("Find the config loader  completed · 3 tools · 45s · $0.03")
        lost = rendered.index("Old crash  interrupted")
        assert running < done < lost
        assert (
            "── Agent: Find the config loader ──\n\n❯ find the loader\nIt is in config.py\n\n── end ──\n"
        ) in rendered
        assert kills == []

    @pytest.mark.parametrize(
        ("action_keys", "stopped"),
        [pytest.param("\r", True, id="stop"), pytest.param("\x1b[B\r", False, id="transcript")],
    )
    async def test_running_agent_can_be_stopped_or_show_its_transcript_so_far(
        self, harness: TerminalHarness, make_chat: _MakeChat, action_keys: str, stopped: bool
    ) -> None:
        chat = make_chat(_AttachmentAgent(), harness)
        kills: list[str] = []
        self._add_running(chat, kills)

        assert await self._run(harness, chat, [("Watch the build", "\r"), ("Stop", action_keys)])

        rendered = harness.text()
        assert kills == (["toolu_run"] if stopped else [])
        assert (f"{TOOL_MARKER} stopped Watch the build\n" in rendered) is stopped
        transcript = "── Agent: Watch the build ──\n\n❯ watch it\n\n── end ──\n"
        assert (transcript in rendered) is not stopped
