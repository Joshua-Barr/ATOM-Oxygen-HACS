"""api.py against the fake device. Needs only aiohttp:

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys
import unittest

import aiohttp

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fake_device  # noqa: E402

# Load api.py directly — importing the package would pull in homeassistant.
_spec = importlib.util.spec_from_file_location(
    "atom_api", HERE.parent / "custom_components" / "atom_irrigation" / "api.py"
)
api = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(api)  # type: ignore[union-attr]


async def wait_for(pred, timeout=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not pred():
        if loop.time() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.02)


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dev = fake_device.FakeDevice()
        self.runner, self.port = await fake_device.start(self.dev)
        self.session = aiohttp.ClientSession()
        api.WS_BACKOFF_MIN = 0.05  # fast reconnects for the test

    async def asyncTearDown(self):
        await self.session.close()
        await self.runner.cleanup()

    def client(self, token=None):
        return api.AtomClient(self.session, "127.0.0.1", self.port, token)

    async def test_version_is_public(self):
        info = await self.client().get_version()
        self.assertEqual(info["device_id"], "1a2b3c")
        self.assertEqual(info["api_major"], 1)

    async def test_login_and_authed_get(self):
        c = self.client()
        token = await c.login(fake_device.PASSWORD)
        self.assertEqual(token, fake_device.TOKEN)
        self.assertEqual((await c.get_system())["device_id"], "1a2b3c")

    async def test_bad_password_then_rate_limit(self):
        c = self.client()
        with self.assertRaises(api.AtomAuthError):
            await c.login("nope")
        with self.assertRaises(api.AtomRateLimitError):
            await c.login(fake_device.PASSWORD)

    async def test_pin_pairing(self):
        c = self.client()
        with self.assertRaises(api.AtomAuthError):
            await c.pair("000000")
        self.assertEqual(await c.pair(fake_device.PIN), fake_device.TOKEN)

    async def test_no_token_and_bad_token(self):
        with self.assertRaises(api.AtomAuthError):
            await self.client().get_system()
        with self.assertRaises(api.AtomAuthError):
            await self.client("b" * 64).get_system()

    async def test_connection_error(self):
        c = api.AtomClient(self.session, "127.0.0.1", 1, fake_device.TOKEN)
        with self.assertRaises(api.AtomConnectionError):
            await c.get_version()

    async def test_rain_delay_roundtrip(self):
        c = self.client(fake_device.TOKEN)
        await c.set_rain_delay(500)  # device clamps
        self.assertEqual((await c.get_rain_delay())["remaining_sec"], 168 * 3600)

    async def test_ws_handshake_command_and_reconnect(self):
        c = self.client(fake_device.TOKEN)
        msgs: list[dict] = []
        states: list[bool] = []
        ws = c.websocket(msgs.append, states.append)
        task = asyncio.create_task(ws.run())
        try:
            await wait_for(lambda: ws.connected)
            await wait_for(lambda: any(m.get("type") == "full_state" for m in msgs))
            # auth frames are consumed by the client, never delivered
            self.assertFalse(any(m.get("type", "").startswith("auth") for m in msgs))

            await c.send_command("run_zone", channel=2, duration_sec=600)
            await wait_for(lambda: any(m.get("type") == "zone_state" for m in msgs))
            self.assertIn({"action": "run_zone", "channel": 2, "duration_sec": 600},
                          self.dev.commands)

            await self.dev.drop_ws()
            await wait_for(lambda: False in states)
            with self.assertRaises(api.AtomConnectionError):
                await ws.send("stop_zone", channel=2)
            await wait_for(lambda: ws.connected and states.count(True) >= 2)
        finally:
            await ws.stop()
            task.cancel()

    async def test_rest_is_serialised_and_closes_sockets(self):
        # The device has 4 sockets per server and LRU-evicts on overflow, so a burst
        # of parallel polls must not fan out into parallel connections.
        c = self.client(fake_device.TOKEN)
        await asyncio.gather(*(c.get_system() for _ in range(5)), c.get_outputs())
        self.assertEqual(self.dev.max_inflight, 1)
        self.assertEqual(set(self.dev.connection_headers), {"close"})

    async def test_ws_keepalive_and_snapshot(self):
        saved = api.WS_KEEPALIVE_SEC
        api.WS_KEEPALIVE_SEC = 0.05
        c = self.client(fake_device.TOKEN)
        msgs: list[dict] = []
        ws = c.websocket(msgs.append)
        task = asyncio.create_task(ws.run())
        try:
            await wait_for(lambda: ws.connected)
            # keepalive frames are what keep the device's LRU purge off this socket
            await wait_for(lambda: {"action": "ping"} in self.dev.commands)

            def full_states():
                return sum(1 for m in msgs if m.get("type") == "full_state")

            await wait_for(lambda: full_states() == 1)
            await c.request_snapshot()
            await wait_for(lambda: full_states() == 2)
            self.assertFalse(any(m.get("type", "").startswith("auth") for m in msgs))
        finally:
            api.WS_KEEPALIVE_SEC = saved
            await ws.stop()
            task.cancel()

    async def test_ws_bad_token_reports_auth_failure(self):
        c = self.client("c" * 64)
        failed = asyncio.Event()
        ws = c.websocket(lambda m: None, None, failed.set)
        await asyncio.wait_for(ws.run(), timeout=5)  # returns (doesn't retry) on auth_error
        self.assertTrue(failed.is_set())
        self.assertFalse(ws.connected)


if __name__ == "__main__":
    unittest.main()
