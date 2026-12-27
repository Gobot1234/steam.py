from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aiohttp.http_exceptions import ContentLengthError
from yarl import URL

from steam.http import HTTPClient


class _FakeResponse:
    def __init__(self, status: int, body: str | Exception, content_type: str = "application/json") -> None:
        self.status = status
        self._body = body
        self.url = URL("https://example.com/test")
        self.headers = {"Content-Type": content_type}

    async def text(self) -> str:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


def _make_http_client(responses: list[_FakeResponse | Exception]) -> tuple[HTTPClient, MagicMock]:
    http = HTTPClient(MagicMock())
    iterator = iter(responses)

    def fake_request(*args: Any, **kwargs: Any) -> _FakeResponse:
        item = next(iterator)
        if isinstance(item, Exception):
            raise item
        return item

    session = MagicMock()
    session.request.side_effect = fake_request
    http._session = session
    return http, session


@pytest.mark.asyncio
async def test_request_retries_on_client_payload_error(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    payload_err = aiohttp.ClientPayloadError(
        "Response payload is not completed: "
        + "<ContentLengthError: 400, message='Not enough data for satisfy content length header.'>"
    )
    payload_err.__cause__ = ContentLengthError("Not enough data for satisfy content length header.")

    http, session = _make_http_client(
        [
            _FakeResponse(200, payload_err),
            _FakeResponse(200, '{"response": {"ok": true}}'),
        ]
    )

    result = await http.request("GET", "https://example.com/test", api_needs_auth=False)
    assert result == {"response": {"ok": True}}
    assert session.request.call_count == 2
    sleep.assert_awaited_once_with(1)


@pytest.mark.asyncio
async def test_request_retries_on_server_disconnected_and_connection_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    http, session = _make_http_client(
        [
            aiohttp.ServerDisconnectedError("Server disconnected"),
            ConnectionResetError("Connection reset by peer"),
            _FakeResponse(200, '{"ok": 1}'),
        ]
    )

    result = await http.request("GET", "https://example.com/test", api_needs_auth=False)
    assert result == {"ok": 1}
    assert session.request.call_count == 3
    assert [call.args[0] for call in sleep.await_args_list] == [1, 3]


@pytest.mark.asyncio
async def test_request_reraises_client_payload_error_after_retries_exhausted(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    http, session = _make_http_client([_FakeResponse(200, aiohttp.ClientPayloadError("truncated")) for _ in range(5)])

    with pytest.raises(aiohttp.ClientPayloadError, match="truncated"):
        await http.request("GET", "https://example.com/test", api_needs_auth=False)

    assert session.request.call_count == 5
    assert [call.args[0] for call in sleep.await_args_list] == [1, 3, 5, 7]
