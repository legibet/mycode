"""Attachment behavior on Agent.achat() / Agent.run()."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from conftest import image_bytes, pdf_bytes

from mycode import Agent, Attachment, ErrorEvent
from mycode.providers.base import MessageDone, ProviderStreamEvent


class _Capture:
    def __init__(self) -> None:
        self.user_content: list[dict[str, Any]] = []

    async def stream_turn(self, request) -> AsyncIterator[ProviderStreamEvent]:
        for message in reversed(request.messages):
            if message.get("role") == "user":
                self.user_content = list(message.get("content") or [])
                break
        yield MessageDone(
            {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
        )


def _agent(**overrides: Any) -> Agent:
    overrides.setdefault("model", "gpt-5.5")
    overrides.setdefault("supports_image_input", True)
    overrides.setdefault("supports_pdf_input", True)
    return Agent(**overrides)


async def _send_attachments(agent: Agent, attachments: list[Any]) -> _Capture:
    cap = _Capture()
    with patch("mycode.agent.get_provider_adapter", return_value=cap):
        async for _ in agent.achat("go", attachments=attachments):
            pass
    return cap


@pytest.mark.parametrize(
    ("filename", "payload", "expected_type", "expected_mime"),
    [
        ("pic", image_bytes((4, 4)), "image", "image/png"),
        ("paper", pdf_bytes(1), "document", "application/pdf"),
    ],
)
async def test_path_attachment_picks_block_by_content(
    tmp_path: Path, filename: str, payload: bytes, expected_type: str, expected_mime: str
) -> None:
    (tmp_path / filename).write_bytes(payload)
    cap = await _send_attachments(_agent(), [tmp_path / filename])
    assert [block["type"] for block in cap.user_content] == ["text", expected_type]
    block = cap.user_content[1]
    assert block["mime_type"] == expected_mime
    assert block["name"] == filename


async def test_relative_text_attachment_uses_process_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "n.txt").write_text("hello world", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    cap = await _send_attachments(_agent(), ["n.txt"])
    assert len(cap.user_content) == 2
    assert cap.user_content[0] == {"type": "text", "text": "go"}
    assert cap.user_content[1]["type"] == "text"
    assert cap.user_content[1]["text"] == '<file name="n.txt">\nhello world\n</file>'


@pytest.mark.parametrize(
    ("media_type", "expected_type"),
    [
        ("image/png", "image"),
        ("application/pdf", "document"),
    ],
)
async def test_bytes_attachment_uses_declared_media_type(media_type: str, expected_type: str) -> None:
    cap = await _send_attachments(_agent(), [Attachment.bytes(b"opaque", media_type=media_type)])
    assert cap.user_content[-1] == {"type": expected_type, "mime_type": media_type, "data": "b3BhcXVl"}


@pytest.mark.parametrize(
    ("attachment", "match"),
    [
        pytest.param("missing.txt", "not found", id="missing-file"),
        pytest.param("sub", "directory", id="directory"),
        pytest.param("b.bin", "unsupported attachment", id="binary-file"),
        pytest.param(
            Attachment.bytes(b"x", media_type="application/zip"),
            "unsupported media_type",
            id="unsupported-media-type",
        ),
    ],
)
async def test_bad_attachment_raises_value_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    attachment: str | Attachment,
    match: str,
) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "b.bin").write_bytes(b"\x00\x01\xff\xfe")
    monkeypatch.chdir(tmp_path)

    with pytest.raises(ValueError, match=match):
        async for _ in _agent().achat("x", attachments=[attachment]):
            pass


def test_bytes_without_media_type_is_rejected_at_construction() -> None:
    with pytest.raises(ValueError, match="media_type"):
        Attachment.bytes(b"x", media_type="")


@pytest.mark.parametrize(
    ("capability", "payload", "input_label"),
    [
        ("supports_image_input", image_bytes((4, 4)), "image input"),
        ("supports_pdf_input", pdf_bytes(1), "PDF input"),
    ],
)
async def test_unsupported_media_emits_error_event_without_calling_provider(
    tmp_path: Path, capability: str, payload: bytes, input_label: str
) -> None:
    (tmp_path / "f").write_bytes(payload)
    agent = _agent(**{capability: False})
    called = False

    class _Block:
        async def stream_turn(self, _request):
            nonlocal called
            called = True
            if False:
                yield  # pragma: no cover

    with patch("mycode.agent.get_provider_adapter", return_value=_Block()):
        events = [e async for e in agent.achat("x", attachments=[tmp_path / "f"])]

    assert called is False
    assert [e.type for e in events] == ["error"]
    assert isinstance(events[0], ErrorEvent)
    assert events[0].message == f"current model does not support {input_label}"
