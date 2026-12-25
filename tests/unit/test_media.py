from __future__ import annotations

import struct
from io import BytesIO
from typing import TYPE_CHECKING

import pytest

from steam import Media

if TYPE_CHECKING:
    from pathlib import Path

PNG = b"\211PNG\r\n\032\n" + struct.pack(">I4sII", 13, b"IHDR", 64, 32) + bytes(200)
GIF = b"GIF89a" + struct.pack("<HH", 64, 32) + bytes(200)
JPEG = b"\xff\xd8\xff\xe0" + struct.pack(">H", 16) + b"JFIF" + bytes(10)
JPEG += b"\xff\xc0" + struct.pack(">HBHH", 11, 8, 32, 64) + bytes(200)


@pytest.mark.parametrize("contents", [PNG, GIF, JPEG], ids=["png", "gif", "jpeg"])
def test_size(contents: bytes, tmp_path: Path) -> None:
    path = tmp_path / "image"
    path.write_bytes(contents)

    with Media(path) as from_file, Media(BytesIO(contents)) as from_buffer:
        for media in (from_file, from_buffer):
            assert (media.width, media.height) == (64, 32)
            assert media.size == len(contents)
            assert media.read() == contents


def test_size_of_buffer_not_at_the_start() -> None:
    buffer = BytesIO(b"something else" + PNG)
    buffer.seek(len(b"something else"))

    with Media(buffer) as media:
        assert media.size == len(PNG)
        assert media.read() == PNG
