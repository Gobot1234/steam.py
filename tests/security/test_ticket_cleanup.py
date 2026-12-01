import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from steam.client import Client
from steam.gateway import ConnectionClosed
from steam.protobufs import client_server
from steam.state import ConnectionState


class TicketCleanup(unittest.IsolatedAsyncioTestCase):
    async def test_close_without_tickets_closes_gateway_before_http(self):
        events = []
        state = SimpleNamespace(
            _active_auth_tickets={},
            deactivate_auth_session_tickets=AsyncMock(),
            handle_close=AsyncMock(side_effect=lambda: events.append("gateway")),
        )
        client = SimpleNamespace(
            _closed=False,
            ws=object(),
            _state=state,
            change_presence=AsyncMock(side_effect=lambda **kwargs: events.append("presence")),
            http=SimpleNamespace(close=AsyncMock(side_effect=lambda: events.append("http"))),
            _ready=asyncio.Event(),
        )
        client._ready.set()
        client.is_closed = lambda: client._closed
        await Client.close(client)
        state.deactivate_auth_session_tickets.assert_not_awaited()
        self.assertEqual(events, ["presence", "gateway", "http"])
        self.assertFalse(client._ready.is_set())

    async def test_auth_list_accepts_optional_positional_or_keyword_app_ids(self):
        owner = SimpleNamespace(id64=123)
        active = SimpleNamespace(app=SimpleNamespace(id=7), user=owner, auth_ticket=b"active-ticket")
        for args, kwargs, expected in (
            ((), {}, {7}),
            (([1824220],), {}, {7, 1824220}),
            ((), {"force_app_ids": {1824220}}, {7, 1824220}),
            (((app_id for app_id in (7, 1824220)),), {}, {7, 1824220}),
        ):
            with self.subTest(args=args, kwargs=kwargs):
                state = SimpleNamespace(
                    user=owner,
                    _active_auth_tickets={(7, 123): active},
                    _game_connect_bytes=[],
                    _auth_seq_me=6,
                    _auth_seq_them=3,
                    _h_steam_pipe=1,
                    ws=SimpleNamespace(
                        send_proto_and_wait=AsyncMock(
                            return_value=client_server.CMsgClientAuthListAck(message_sequence=7)
                        )
                    ),
                )
                await ConnectionState.send_auth_list(state, *args, **kwargs)
                call = state.ws.send_proto_and_wait.call_args
                message = call.args[0]
                self.assertEqual(set(message.app_ids), expected)
                self.assertEqual(len(message.tickets), 1)
                self.assertEqual(message.tickets[0].gameid, 7)
                self.assertEqual(message.tickets[0].ticket, b"active-ticket")
                self.assertEqual(state._auth_seq_me, 7)
                self.assertEqual(state._auth_seq_them, 7)

    async def test_close_without_gateway_still_closes_http_and_clears_ready(self):
        for error in (None, RuntimeError("HTTP close failed")):
            with self.subTest(error=error):
                client = SimpleNamespace(
                    _closed=False,
                    ws=None,
                    http=SimpleNamespace(close=AsyncMock(side_effect=error)),
                    _ready=asyncio.Event(),
                )
                client._ready.set()
                client.is_closed = lambda: client._closed
                if error is None:
                    await Client.close(client)
                else:
                    with self.assertRaisesRegex(RuntimeError, "HTTP close failed"):
                        await Client.close(client)
                client.http.close.assert_awaited_once()
                self.assertFalse(client._ready.is_set())

    async def test_gateway_disconnect_does_not_hide_revocation_failure(self):
        state = SimpleNamespace(
            _active_auth_tickets={(1, 2): object()},
            deactivate_auth_session_tickets=AsyncMock(side_effect=RuntimeError("revocation failed")),
            handle_close=AsyncMock(side_effect=ConnectionClosed(SimpleNamespace(url="test"))),
        )
        client = SimpleNamespace(
            _closed=False,
            ws=object(),
            _state=state,
            change_presence=AsyncMock(),
            http=SimpleNamespace(close=AsyncMock()),
            _ready=asyncio.Event(),
        )
        client._ready.set()
        client.is_closed = lambda: client._closed
        with self.assertRaisesRegex(RuntimeError, "revocation failed"):
            await Client.close(client)
        state.handle_close.assert_awaited_once()
        client.http.close.assert_awaited_once()
        self.assertFalse(client._ready.is_set())

    async def test_close_tolerates_an_already_disconnected_gateway(self):
        state = SimpleNamespace(
            _active_auth_tickets={(1, 2): object()},
            deactivate_auth_session_tickets=AsyncMock(side_effect=ConnectionClosed(SimpleNamespace(url="test"))),
            handle_close=AsyncMock(),
        )
        client = SimpleNamespace(
            _closed=False,
            ws=object(),
            _state=state,
            change_presence=AsyncMock(),
            http=SimpleNamespace(close=AsyncMock()),
            _ready=asyncio.Event(),
        )
        client.is_closed = lambda: client._closed
        await Client.close(client)
        state.handle_close.assert_awaited_once()
        client.http.close.assert_awaited_once()

    async def test_own_ticket_removal_notifies_steam(self):
        owner = SimpleNamespace(id64=123)
        ticket = SimpleNamespace(app=SimpleNamespace(id=1824220), user=owner)
        state = SimpleNamespace(user=owner, _active_auth_tickets={(1824220, 123): ticket}, send_auth_list=AsyncMock())
        await ConnectionState.deactivate_auth_session_tickets(state, ticket)
        self.assertFalse(state._active_auth_tickets)
        state.send_auth_list.assert_awaited_once_with(force_app_ids={1824220})
        with self.assertRaises(AssertionError):
            await ConnectionState.deactivate_auth_session_tickets(state)
        self.assertEqual(state.send_auth_list.await_count, 1)

    async def test_close_cleans_up_even_when_revocation_fails_or_is_cancelled(self):
        for error in (None, RuntimeError("unavailable"), asyncio.CancelledError()):
            ticket = object()
            state = SimpleNamespace(
                _active_auth_tickets={(1, 2): ticket},
                deactivate_auth_session_tickets=AsyncMock(side_effect=error),
                handle_close=AsyncMock(),
            )
            client = SimpleNamespace(
                _closed=False,
                ws=object(),
                _state=state,
                change_presence=AsyncMock(),
                http=SimpleNamespace(close=AsyncMock()),
                _ready=asyncio.Event(),
            )
            client.is_closed = lambda: client._closed
            if error is None:
                await Client.close(client)
            else:
                with self.assertRaises(type(error)):
                    await Client.close(client)
            state.deactivate_auth_session_tickets.assert_awaited_once_with(ticket)
            state.handle_close.assert_awaited_once()
            client.http.close.assert_awaited_once()
            await Client.close(client)
            self.assertEqual(client.http.close.await_count, 1)
