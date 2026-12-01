import asyncio
from collections.abc import Iterable
from unittest.mock import AsyncMock, MagicMock
from zlib import crc32

import pytest

from steam import App, AuthSessionResponse, Client
from steam.gateway import ConnectionClosed
from steam.protobufs import client_server


@pytest.mark.asyncio
async def test_close_without_tickets_closes_gateway_before_http(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Client()
    client._closed = False
    client._ready.set()
    client.ws = MagicMock()
    events = []
    deactivate = AsyncMock()
    monkeypatch.setattr(client._state, "deactivate_auth_session_tickets", deactivate)
    monkeypatch.setattr(client._state, "handle_close", AsyncMock(side_effect=lambda: events.append("gateway")))
    monkeypatch.setattr(client, "change_presence", AsyncMock(side_effect=lambda **kwargs: events.append("presence")))
    monkeypatch.setattr(client.http, "close", AsyncMock(side_effect=lambda: events.append("http")))

    await client.close()

    deactivate.assert_not_awaited()
    assert events == ["presence", "gateway", "http"]
    assert not client.is_ready()


@pytest.mark.parametrize(
    "app_ids, keyword, expected",
    [
        (None, False, {7}),
        ([1824220], False, {7, 1824220}),
        ({1824220}, True, {7, 1824220}),
        (iter([7, 1824220]), False, {7, 1824220}),
    ],
)
@pytest.mark.asyncio
async def test_auth_list_accepts_optional_positional_or_keyword_app_ids(
    app_ids: Iterable[int] | None, keyword: bool, expected: set[int]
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

    if app_ids is None:
        await state.send_auth_list()
    elif keyword:
        await state.send_auth_list(force_app_ids=app_ids)
    else:
        await state.send_auth_list(app_ids)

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
        (None, None),
        (RuntimeError("unavailable"), None),
        (asyncio.CancelledError(), None),
        (ConnectionClosed(MagicMock(url="test")), None),
        (RuntimeError("unavailable"), ConnectionClosed(MagicMock(url="test"))),
    ],
)
@pytest.mark.asyncio
async def test_close_cleans_up_after_revocation_failure(
    monkeypatch: pytest.MonkeyPatch,
    revocation_error: BaseException | None,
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

    if revocation_error is None or isinstance(revocation_error, ConnectionClosed):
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


@pytest.mark.asyncio
async def test_own_ticket_removal_notifies_steam(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Client()
    client.http.user = MagicMock(id64=123)
    ticket = MagicMock(app=App(id=1824220), user=client.user)
    state = client._state
    state._active_auth_tickets[1824220, 123] = ticket
    send = AsyncMock()
    monkeypatch.setattr(state, "send_auth_list", send)

    await state.deactivate_auth_session_tickets(ticket)

    assert not state._active_auth_tickets
    send.assert_awaited_once_with(force_app_ids={1824220})
    with pytest.raises(AssertionError):
        await state.deactivate_auth_session_tickets()
    assert send.await_count == 1


@pytest.mark.asyncio
async def test_last_ticket_removal_sends_app_id_with_an_empty_ticket_list() -> None:
    client = Client()
    client.http.user = MagicMock(id64=123)
    client.ws = MagicMock()
    send = client.ws.send_proto_and_wait = AsyncMock(
        return_value=client_server.CMsgClientAuthListAck(message_sequence=1)
    )
    state = client._state
    ticket = MagicMock(app=App(id=1824220), user=client.user, auth_ticket=b"active-ticket")
    state._active_auth_tickets[1824220, 123] = ticket

    await state.deactivate_auth_session_tickets(ticket)

    message = send.call_args.args[0]
    assert message.app_ids == [1824220]
    assert message.tickets == []
    assert not state._active_auth_tickets


@pytest.mark.parametrize("own_ticket_last", [False, True])
@pytest.mark.asyncio
async def test_mixed_ticket_removal_preserves_unrelated_tickets(
    monkeypatch: pytest.MonkeyPatch, own_ticket_last: bool
) -> None:
    client = Client()
    client.http.user = MagicMock(id64=123)
    state = client._state
    own = MagicMock(app=App(id=7), user=client.user)
    other = MagicMock(app=App(id=8), user=MagicMock(id64=456))
    keep = MagicMock(app=App(id=9), user=client.user)
    state._active_auth_tickets.update({(7, 123): own, (8, 456): other, (9, 123): keep})
    send = AsyncMock()
    monkeypatch.setattr(state, "send_auth_list", send)
    tickets = (other, own) if own_ticket_last else (own, other)

    await state.deactivate_auth_session_tickets(*tickets)

    assert state._active_auth_tickets == {(9, 123): keep}
    send.assert_awaited_once_with(force_app_ids={7, 8})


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
