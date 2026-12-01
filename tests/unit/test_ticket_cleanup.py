import asyncio
import struct
from collections.abc import Iterable
from unittest.mock import AsyncMock, MagicMock
from zlib import crc32

import pytest
from aiohttp import WSMessage, WSMsgType

import steam.client
from steam import App, AuthSessionResponse, Client
from steam.gateway import ConnectionClosed, SteamWebSocket
from steam.protobufs import client_server


@pytest.mark.parametrize("cancel_login", [False, True])
@pytest.mark.parametrize("acknowledge", [False, True])
@pytest.mark.asyncio
async def test_shutdown_ticket_cleanup_does_not_hang(
    monkeypatch: pytest.MonkeyPatch, cancel_login: bool, acknowledge: bool
) -> None:
    client = Client()
    polling = asyncio.Event()
    replies: asyncio.Queue[bytes] = asyncio.Queue()
    socket = MagicMock(closed=False)
    ws = SteamWebSocket(client._state, socket, MagicMock(), MagicMock(url="test"))
    monkeypatch.setattr(steam.client, "_CLOSE_TIMEOUT", 0.05)

    async def receive() -> WSMessage:
        polling.set()
        return WSMessage(WSMsgType.BINARY, await replies.get(), "")

    async def send(data: bytes) -> None:
        if struct.unpack_from("<I", data)[0] & 0x7FFFFFFF == client_server.CMsgClientAuthList.MSG and acknowledge:
            await replies.put(
                bytes(client_server.CMsgClientAuthListAck(message_sequence=client._state._auth_seq_me + 1))
            )

    async def close(**kwargs: object) -> None:
        socket.closed = True

    async def connect(current: Client, **kwargs: object) -> SteamWebSocket:
        current.http.user = MagicMock(id64=123)
        current._state._active_auth_tickets[1824220, 123] = MagicMock(
            app=App(id=1824220), user=current.user, auth_ticket=b"active-ticket"
        )
        current._ready.set()
        return ws

    socket.receive = AsyncMock(side_effect=receive)
    socket.send_bytes = AsyncMock(side_effect=send)
    socket.close = AsyncMock(side_effect=close)

    async with client:
        login = asyncio.create_task(client._login(connect))
        try:
            await asyncio.wait_for(polling.wait(), 1)
            if cancel_login:
                login.cancel()
            else:
                await asyncio.wait_for(client.close(), 1)
                login.cancel()
            await asyncio.wait_for(asyncio.shield(login), 1)

            assert client.is_closed()
            assert not client.is_ready()
            assert client.http._session.closed
            assert ws.closed
            processed_ack = acknowledge and not cancel_login
            assert client._state._auth_seq_me == int(processed_ack)
            assert replies.qsize() == int(acknowledge and cancel_login)
        finally:
            login.cancel()
            await asyncio.wait_for(asyncio.gather(login, return_exceptions=True), 1)


@pytest.mark.parametrize("ticket_count", [0, 1, 2])
@pytest.mark.asyncio
async def test_close_cleanup_order(monkeypatch: pytest.MonkeyPatch, ticket_count: int) -> None:
    client = Client()
    client._closed = False
    client._ready.set()
    client.ws = MagicMock()
    events = []
    tickets = [MagicMock() for _ in range(ticket_count)]
    client._state._active_auth_tickets.update({(index, 123): ticket for index, ticket in enumerate(tickets)})
    deactivate = AsyncMock(side_effect=lambda *args: events.append("deactivate"))
    monkeypatch.setattr(client._state, "deactivate_auth_session_tickets", deactivate)
    monkeypatch.setattr(client._state, "handle_close", AsyncMock(side_effect=lambda: events.append("gateway")))
    monkeypatch.setattr(client, "change_presence", AsyncMock(side_effect=lambda **kwargs: events.append("presence")))
    monkeypatch.setattr(client.http, "close", AsyncMock(side_effect=lambda: events.append("http")))

    await client.close()

    if tickets:
        deactivate.assert_awaited_once_with(*tickets)
    else:
        deactivate.assert_not_awaited()
    assert events == (["deactivate"] if tickets else []) + ["presence", "gateway", "http"]
    assert not client.is_ready()
    await client.close()
    assert client.http.close.await_count == 1


@pytest.mark.parametrize(
    "args, kwargs, expected",
    [
        ((), {}, {7}),
        (([1824220],), {}, {7, 1824220}),
        ((), {"force_app_ids": {1824220}}, {7, 1824220}),
        ((iter([7, 1824220]),), {}, {7, 1824220}),
    ],
)
@pytest.mark.asyncio
async def test_auth_list_accepts_optional_positional_or_keyword_app_ids(
    args: tuple[Iterable[int], ...], kwargs: dict[str, Iterable[int]], expected: set[int]
) -> None:
    client = Client()
    client.http.user = MagicMock(id64=123)
    client.ws = MagicMock()
    send = client.ws.send_proto_and_wait = AsyncMock(
        return_value=client_server.CMsgClientAuthListAck(message_sequence=7)
    )
    state = client._state
    ticket = MagicMock(app=App(id=7), user=client.user, auth_ticket=b"active-ticket")
    state._active_auth_tickets[7, 123] = ticket
    state._auth_seq_me = 6
    state._auth_seq_them = 3

    await state.send_auth_list(*args, **kwargs)

    message = send.call_args.args[0]
    assert set(message.app_ids) == expected
    assert len(message.tickets) == 1
    assert message.tickets[0].gameid == 7
    assert message.tickets[0].ticket == b"active-ticket"
    assert state._auth_seq_me == 7
    assert state._auth_seq_them == 7


@pytest.mark.parametrize("error", [None, RuntimeError("HTTP close failed")])
@pytest.mark.asyncio
async def test_close_without_gateway_still_closes_http_and_clears_ready(
    monkeypatch: pytest.MonkeyPatch, error: Exception | None
) -> None:
    client = Client()
    client._closed = False
    client._ready.set()
    close = AsyncMock(side_effect=error)
    monkeypatch.setattr(client.http, "close", close)

    if error is None:
        await client.close()
    else:
        with pytest.raises(RuntimeError, match="HTTP close failed"):
            await client.close()

    close.assert_awaited_once()
    assert not client.is_ready()


@pytest.mark.parametrize(
    "revocation_error, gateway_error",
    [
        (RuntimeError("unavailable"), None),
        (asyncio.CancelledError(), None),
        (ConnectionClosed(MagicMock(url="test")), None),
        (RuntimeError("unavailable"), ConnectionClosed(MagicMock(url="test"))),
    ],
)
@pytest.mark.asyncio
async def test_close_cleans_up_after_revocation_failure(
    monkeypatch: pytest.MonkeyPatch,
    revocation_error: BaseException,
    gateway_error: Exception | None,
) -> None:
    client = Client()
    client._closed = False
    client._ready.set()
    client.ws = MagicMock()
    ticket = MagicMock()
    client._state._active_auth_tickets[1, 2] = ticket
    deactivate = AsyncMock(side_effect=revocation_error)
    gateway_close = AsyncMock(side_effect=gateway_error)
    http_close = AsyncMock()
    monkeypatch.setattr(client._state, "deactivate_auth_session_tickets", deactivate)
    monkeypatch.setattr(client._state, "handle_close", gateway_close)
    monkeypatch.setattr(client.http, "close", http_close)
    monkeypatch.setattr(client, "change_presence", AsyncMock())

    if isinstance(revocation_error, ConnectionClosed):
        await client.close()
    else:
        with pytest.raises(type(revocation_error)):
            await client.close()

    deactivate.assert_awaited_once_with(ticket)
    gateway_close.assert_awaited_once()
    http_close.assert_awaited_once()
    assert not client.is_ready()
    await client.close()
    assert http_close.await_count == 1


@pytest.mark.parametrize(
    "removed, remaining",
    [
        (((7, 123),), ()),
        (((7, 456),), ()),
        (((7, 123), (8, 456)), ((9, 123),)),
        (((8, 456), (7, 123)), ((9, 123),)),
        (((7, 123),), ((7, 456),)),
    ],
)
@pytest.mark.asyncio
async def test_deactivate_tickets_preserves_app_ids_and_remaining_tickets(
    removed: tuple[tuple[int, int], ...], remaining: tuple[tuple[int, int], ...]
) -> None:
    client = Client()
    client.http.user = MagicMock(id64=123)
    client.ws = MagicMock()
    send = client.ws.send_proto_and_wait = AsyncMock(
        return_value=client_server.CMsgClientAuthListAck(message_sequence=1)
    )
    state = client._state
    tickets = {
        (app_id, user_id): MagicMock(
            app=App(id=app_id),
            user=client.user if user_id == 123 else MagicMock(id64=user_id),
            auth_ticket=f"{app_id}:{user_id}".encode(),
        )
        for app_id, user_id in removed + remaining
    }
    state._active_auth_tickets.update(tickets)

    await state.deactivate_auth_session_tickets(*(tickets[key] for key in removed))

    message = send.call_args.args[0]
    assert set(message.app_ids) == {app_id for app_id, _ in removed + remaining}
    assert [(entry.gameid, entry.ticket) for entry in message.tickets] == [
        (app_id, tickets[app_id, user_id].auth_ticket) for app_id, user_id in remaining
    ]
    assert state._active_auth_tickets == {key: tickets[key] for key in remaining}


@pytest.mark.asyncio
async def test_deactivate_requires_tickets() -> None:
    with pytest.raises(AssertionError):
        await Client()._state.deactivate_auth_session_tickets()


@pytest.mark.parametrize("own_ticket", [False, True])
@pytest.mark.parametrize("response", [AuthSessionResponse.OK, AuthSessionResponse.AuthTicketCanceled])
def test_authentication_callbacks_update_and_dispatch_registered_tickets(
    monkeypatch: pytest.MonkeyPatch, own_ticket: bool, response: AuthSessionResponse
) -> None:
    client = Client()
    client.http.user = MagicMock(id64=123)
    user = client.user if own_ticket else MagicMock(id64=456)
    ticket = MagicMock(app=App(id=7), user=user, auth_ticket=b"registered-ticket")
    state = client._state
    key = ticket.app.id, ticket.user.id64
    state._active_auth_tickets[key] = ticket
    dispatch = MagicMock()
    monkeypatch.setattr(state, "dispatch", dispatch)
    message = client_server.CMsgClientTicketAuthComplete(
        ticket_crc=crc32(ticket.auth_ticket), eauth_session_response=response, estate=int(not own_ticket)
    )

    state.handle_ticket_auth_complete(message)

    assert (key in state._active_auth_tickets) == (response == AuthSessionResponse.OK)
    dispatch.assert_called_once_with("authentication_ticket_update", ticket, response, int(not own_ticket))


def test_late_cancellation_does_not_remove_a_replacement_ticket(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Client()
    client.http.user = MagicMock(id64=123)
    replacement = MagicMock(app=App(id=7), user=client.user, auth_ticket=b"replacement-ticket")
    state = client._state
    state._active_auth_tickets[7, 123] = replacement
    dispatch = MagicMock()
    monkeypatch.setattr(state, "dispatch", dispatch)

    state.handle_ticket_auth_complete(
        client_server.CMsgClientTicketAuthComplete(
            ticket_crc=crc32(b"removed-ticket"), eauth_session_response=AuthSessionResponse.AuthTicketCanceled
        )
    )

    assert state._active_auth_tickets == {(7, 123): replacement}
    dispatch.assert_not_called()
