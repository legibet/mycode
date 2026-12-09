"""Tests for the SDK's append-only message timeline store."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import pytest

from mycode.compact import build_marker
from mycode.messages import ConversationMessage, build_message, flatten_message_text, text_block
from mycode.session import SessionStore


@pytest.fixture
def store(tmp_path: Path) -> SessionStore:
    return SessionStore(data_dir=tmp_path / "sessions")


def _text_message(role: Literal["user", "assistant"], text: str) -> ConversationMessage:
    return build_message(role, [text_block(text)])


async def test_append_creates_session_and_replays_messages(store: SessionStore) -> None:
    assert not store.session_exists("s1")
    assert await store.load_messages("s1") == []

    messages: list[ConversationMessage] = [
        _text_message("user", "How do I write a Python function?"),
        _text_message("assistant", "Start with def."),
    ]
    for message in messages:
        await store.append_message("s1", message)

    assert store.session_exists("s1")
    assert await store.load_messages("s1") == messages


async def test_load_raw_messages_keeps_rewound_tails(store: SessionStore) -> None:
    assert await store.load_raw_messages("s1") == []

    for record in (_text_message("user", "hi"), _text_message("assistant", "rewound reply")):
        await store.append_message("s1", record)
    await store.append_rewind("s1", 0)

    assert await store.load_messages("s1") == []

    raw = await store.load_raw_messages("s1")
    assert [record["role"] for record in raw] == ["user", "assistant", "rewind"]


async def test_multiple_rewinds_are_applied_in_order(store: SessionStore) -> None:
    for message in (
        _text_message("user", "a"),
        _text_message("assistant", "b"),
        _text_message("user", "c"),
    ):
        await store.append_message("s1", message)
    await store.append_rewind("s1", 1)
    await store.append_message("s1", _text_message("user", "d"))
    await store.append_message("s1", _text_message("assistant", "e"))
    await store.append_rewind("s1", 2)
    await store.append_message("s1", _text_message("user", "f"))

    loaded = await store.load_messages("s1")

    assert [flatten_message_text(message) for message in loaded] == ["a", "d", "f"]


@pytest.mark.parametrize(
    ("rewind_to", "replacement", "expected_roles", "expected_texts"),
    [
        (0, "fresh start", ["user"], ["fresh start"]),
        (
            3,
            "explain Y instead",
            ["user", "assistant", "compact", "user"],
            ["hello", "hi", "summary", "explain Y instead"],
        ),
    ],
)
async def test_rewind_keeps_only_compact_markers_before_the_target(
    store: SessionStore,
    rewind_to: int,
    replacement: str,
    expected_roles: list[str],
    expected_texts: list[str],
) -> None:
    for message in (
        _text_message("user", "hello"),
        _text_message("assistant", "hi"),
        build_marker("summary", trigger="auto", provider="p", model="m", context_window=100, keep_from=1),
        _text_message("user", "explain X"),
        _text_message("assistant", "X is..."),
    ):
        await store.append_message("s1", message)

    await store.append_rewind("s1", rewind_to)
    await store.append_message("s1", _text_message("user", replacement))

    loaded = await store.load_messages("s1")
    raw = await store.load_raw_messages("s1")

    assert [message["role"] for message in loaded] == expected_roles
    assert [flatten_message_text(message) for message in loaded] == expected_texts
    assert [record["role"] for record in raw] == ["user", "assistant", "compact", "user", "assistant", "rewind", "user"]
