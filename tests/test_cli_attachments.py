"""Tests for the files the CLI attaches to a user message."""

from __future__ import annotations

from base64 import b64decode
from collections.abc import Callable
from io import BytesIO
from pathlib import Path

import pytest
from conftest import image_bytes, pdf_bytes
from PIL import Image

from mycode.messages import ContentBlock
from mycode_cli.attachments import file_block


def _attach(path: Path, data: bytes, *, supports_image: bool = True, supports_pdf: bool = True) -> ContentBlock:
    path.write_bytes(data)
    return file_block(path, name=str(path), supports_image=supports_image, supports_pdf=supports_pdf)


def _decoded(block: ContentBlock) -> Image.Image:
    assert block["type"] == "image"
    return Image.open(BytesIO(b64decode(block["data"])))


def test_large_text_file_uses_first_read_window(tmp_path: Path) -> None:
    lines = "".join(f"line-{index}\n" for index in range(1, 2101))
    block = _attach(tmp_path / "big.txt", lines.encode("utf-8"))

    assert block["type"] == "text"
    assert "line-1\n" in block["text"]
    assert "line-2000\n" in block["text"]
    assert "line-2001\n" not in block["text"]
    assert "Use read with offset=2001 to continue." in block["text"]


def test_larger_image_is_scaled_down_to_jpeg(tmp_path: Path) -> None:
    # Transparent pixels must come out white, not black.
    block = _attach(tmp_path / "shot.png", image_bytes((4000, 2000), mode="RGBA"))

    assert block["type"] == "image"
    assert block["mime_type"] == "image/jpeg"
    image = _decoded(block)
    assert image.size == (2000, 1000)
    assert image.getpixel((0, 0)) == (255, 255, 255)


def test_scaled_photo_keeps_its_exif_orientation(tmp_path: Path) -> None:
    exif = Image.Exif()
    exif[0x0112] = 6  # stored on its side: viewers rotate it by 90 degrees
    data = image_bytes((4000, 2000), "JPEG", exif=exif)

    image = _decoded(_attach(tmp_path / "photo.jpg", data))

    assert image.size == (1000, 2000)


def test_image_over_the_byte_limit_is_reencoded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = image_bytes((100, 100), compress_level=0)
    monkeypatch.setattr("mycode_cli.tools.MAX_IMAGE_BYTES", len(data) - 1)

    block = _attach(tmp_path / "shot.png", data)

    assert block["type"] == "image"
    assert block["mime_type"] == "image/jpeg"
    assert _decoded(block).size == (100, 100)


def test_image_that_stays_over_the_byte_limit_is_named_by_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mycode_cli.tools.MAX_IMAGE_BYTES", 1)

    path = tmp_path / "shot.png"
    block = _attach(path, image_bytes((10, 10)))

    assert block["type"] == "text"
    assert "still too large after scaling down" in block["text"]
    assert f"The file is at {path}." in block["text"]


@pytest.mark.parametrize(
    ("filename", "make_data", "supports", "reason"),
    [
        pytest.param(
            "shot.png",
            lambda: image_bytes((10, 10)),
            {"supports_image": False},
            "does not accept image input",
            id="image-unsupported",
        ),
        pytest.param(
            "shot.png",
            lambda: image_bytes((100, 100), compress_level=0)[:1000],
            {},
            "could not be decoded",
            id="image-corrupt",
        ),
        pytest.param(
            "report.pdf",
            lambda: pdf_bytes(1),
            {"supports_pdf": False},
            "does not accept PDF input",
            id="pdf-unsupported",
        ),
        pytest.param(
            "report.pdf",
            lambda: pdf_bytes(21),
            {},
            "has 21 pages and the limit is 20",
            id="pdf-too-many-pages",
        ),
        pytest.param(
            "report.pdf",
            lambda: b"%PDF-1.7\nnot a pdf",
            {},
            "could not be parsed",
            id="pdf-corrupt",
        ),
        pytest.param(
            "blob.bin",
            lambda: b"\x00\x01\x02\xff\xfe",
            {},
            "not text, an image or a PDF",
            id="binary-file",
        ),
    ],
)
def test_file_that_is_not_included_is_named_by_its_path(
    tmp_path: Path, filename: str, make_data: Callable[[], bytes], supports: dict[str, bool], reason: str
) -> None:
    path = tmp_path / filename

    block = _attach(path, make_data(), **supports)

    assert block["type"] == "text"
    assert block.get("meta") == {"attachment": True, "path": str(path)}
    assert reason in block["text"]
    assert f"The file is at {path}." in block["text"]
