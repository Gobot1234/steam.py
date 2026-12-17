"""Tests for ManifestPathIO using fake chunks."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from steam import manifest, utils
from steam.manifest import ManifestPath
from steam.models import StreamReaderProto
from steam.protobufs.content_manifest import PayloadFileMapping, PayloadFileMappingChunkData

if TYPE_CHECKING:
    from pathlib import Path

# 2 Lines of text + last un-terminated line. Split accross two chunks
CHUNKS = [b"one\ntw", b"o\nlast"]
DECODED_CONTENT = b"".join(CHUNKS)


@pytest.fixture(autouse=True)
def no_crypto(monkeypatch: pytest.MonkeyPatch) -> None:
    # Interpret chunks as uncompressed plaintext data
    monkeypatch.setattr(utils, "symmetric_decrypt", lambda data, key: data)
    monkeypatch.setattr(manifest, "unzip", lambda data: data)


def make_manifestpath(chunks: list[bytes] = CHUNKS, key: bytes | None = b"key", flags: int = 0) -> ManifestPath:
    """A real ManifestPath backed by a fake manifest and content server."""
    data = {bytes([i]).hex(): chunk for i, chunk in enumerate(chunks)}

    async def get(url: str) -> bytes:
        return data[url.rsplit("/", 1)[1]]

    fake_manifest = SimpleNamespace(_key=key, depot_id=1, server=SimpleNamespace(get=get), _paths={})
    mapping = PayloadFileMapping(
        filename="file.txt",
        flags=flags,
        chunks=[PayloadFileMappingChunkData(sha=bytes([i])) for i in range(len(chunks))],
    )
    return ManifestPath(manifest=fake_manifest, mapping=mapping)  # type: ignore


@pytest.mark.asyncio
async def test_matches_proto() -> None:
    async with make_manifestpath().open() as io:
        assert isinstance(io, StreamReaderProto)


@pytest.mark.asyncio
async def test_read_bytes() -> None:
    assert await make_manifestpath().read_bytes() == DECODED_CONTENT


@pytest.mark.asyncio
async def test_read_in_pieces() -> None:
    async with make_manifestpath().open() as io:
        assert await io.read(5) == b"one\nt"
        assert await io.read(5) == b"wo\nla"
        assert await io.read(5) == b"st"
        assert await io.read(5) == b""


@pytest.mark.asyncio
async def test_readexactly() -> None:
    async with make_manifestpath().open() as io:
        assert await io.readexactly(len(DECODED_CONTENT)) == DECODED_CONTENT
        with pytest.raises(asyncio.IncompleteReadError):
            await io.readexactly(1)


@pytest.mark.asyncio
async def test_save(tmp_path: Path) -> None:
    target = tmp_path / "file.txt"
    assert await make_manifestpath().save(target) == len(DECODED_CONTENT)
    assert target.read_bytes() == DECODED_CONTENT


@pytest.mark.asyncio
async def test_iter_lines() -> None:
    async with make_manifestpath([b"one\ntw", b"o\n"]).open() as io:
        assert [line async for line in io] == [b"one\n", b"two\n"]

# Known bugs marked xfail.
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="readuntil() drops a final line with no newline")
@pytest.mark.asyncio
async def test_iter_lines_without_final_newline() -> None:
    async with make_manifestpath().open() as io:
        assert [line async for line in io] == [b"one\n", b"two\n", b"last"]


@pytest.mark.asyncio
async def test_iter_chunked() -> None:
    async with make_manifestpath().open() as io:
        assert [part async for part in io.iter_chunked(5)] == [b"one\nt", b"wo\nla", b"st"]


@pytest.mark.xfail(strict=True, raises=IndexError, reason="read1() indexes past the last chunk")
@pytest.mark.asyncio
async def test_iter_chunks() -> None:
    received = bytearray()
    calls = 0
    async with make_manifestpath().open() as io:
        async for data, _ in io.iter_chunks():
            received += data
            calls += 1
            # readchunk() always returns True, so manually end test
            assert calls <= len(CHUNKS) + 1, "iter_chunks() did not stop at end of file"
    assert received == DECODED_CONTENT


@pytest.mark.xfail(strict=True, raises=IndexError, reason="read1() indexes past the last chunk")
@pytest.mark.asyncio
async def test_iter_any() -> None:
    async with make_manifestpath().open() as io:
        assert b"".join([part async for part in io.iter_any()]) == DECODED_CONTENT
