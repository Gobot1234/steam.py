import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from steam.client import Client
from steam.gateway import ConnectionClosed
from steam.state import ConnectionState


class TicketCleanup(unittest.IsolatedAsyncioTestCase):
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
