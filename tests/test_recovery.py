"""Exercise the stable fork's recovery policy with a simulated BLE client."""

import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, call, patch

from custom_components import casambi_bt


class RecoveryTests(IsolatedAsyncioTestCase):
    """Drive the production scheduler without hardware."""

    async def asyncSetUp(self):
        """Set up a connected network."""
        self.client = Mock(
            connected=True, connect=AsyncMock(), disconnect=AsyncMock(), units=[]
        )
        self.entry = Mock()
        self.tasks = []

        def start(_hass, coro, name):
            task = asyncio.create_task(coro, name=name)
            self.tasks.append(task)
            return task

        self.entry.async_create_background_task.side_effect = start
        for name in ("get_async_client", "get_cache_dir", "bluetooth"):
            self.enterContext(patch.object(casambi_bt, name))
        self.enterContext(patch.object(casambi_bt, "Casambi", return_value=self.client))
        self.api = casambi_bt.CasambiApi(Mock(), self.entry, "address", "password")
        await self.api.connect()
        self.lost = self.client.registerDisconnectCallback.call_args.args[0]
        self.client.connected = False

    async def test_repeated_failures(self):
        """Retry after GATT errors even when no advertisement arrives."""
        failures = [casambi_bt.BluetoothError] * 5

        async def connect(*_args):
            if failures:
                raise failures.pop()
            self.client.connected = True

        self.client.connect.side_effect = connect
        with patch.object(asyncio, "sleep", new_callable=AsyncMock) as sleep:
            self.lost()
            self.lost()
            self.api.check_connection()
            await self.tasks[0]
        assert sleep.call_args_list == [call(n) for n in (30, 60, 120, 240, 300, 300)]
        assert self.api.available
        self.entry.async_create_background_task.assert_called_once()
        self.client.registerDisconnectCallback.assert_called_once()
        self.client.registerUnitChangedHandler.assert_called_once()
        await self.api.disconnect()

    async def test_cancel(self):
        """Cancel sleeping reconnect and ignore late callbacks."""
        self.lost()
        await asyncio.sleep(0)
        await self.api.disconnect()
        self.lost()
        self.api.check_connection()
        assert self.tasks[0].cancelled()
        self.entry.async_create_background_task.assert_called_once()
        self.client.connect.assert_awaited_once()

    async def test_reauth(self):
        """A watchdog tick recovers a missed callback but stops on bad credentials."""
        self.client.connect.side_effect = casambi_bt.AuthenticationError
        self.api.check_connection()
        await self.tasks[0]
        self.api.check_connection()
        self.entry.async_start_reauth.assert_called_once()
        self.entry.async_create_background_task.assert_called_once()
        await self.api.disconnect()
