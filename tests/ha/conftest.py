"""Shared fixtures: the integration in Home Assistant's test harness.

The other end is the simulated controller (tests/fake_device.py) on a loopback port,
so api.py, the coordinator and the entities all run for real. Home Assistant doesn't
run on Windows; use Linux, macOS, WSL or a container. From the folder that contains
custom_components/:

    pip install -r tests/ha/requirements.txt
    python -m pytest tests/ha -n auto --cov=custom_components.atom_irrigation --cov-report=term-missing

This folder has no __init__.py on purpose: ``python -m unittest discover -s tests``
then skips it, and test_api.py keeps running without Home Assistant installed.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import sys
from collections.abc import AsyncGenerator, Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

TESTS = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(TESTS.parent), str(TESTS)]

import fake_device  # noqa: E402

from custom_components.atom_irrigation import api, update  # noqa: E402
from custom_components.atom_irrigation.const import CONF_TOKEN, DOMAIN  # noqa: E402

HOST = "127.0.0.1"
DEVICE_ID = fake_device.DEVICE_ID
TITLE = f"Oxygen MK.1 ({DEVICE_ID})"


class Device(fake_device.FakeDevice):
    """The simulated controller, made repeatable and able to fail on request."""

    def __init__(self) -> None:
        super().__init__(demo=True)
        self.port = 0
        self.canned: dict[str, tuple[int, str | bytes]] = {}  # path -> (status, body)
        self.offline = False
        self.requests: list[tuple[str, str]] = []
        self.values = [12.0, 38.0, 310.0, 23.8]
        self.app.middlewares.append(self._intercept)

    @web.middleware
    async def _intercept(self, request: web.Request, handler: Any) -> web.StreamResponse:
        self.requests.append((request.method, request.path))
        if self.offline:
            assert request.transport is not None
            request.transport.close()
            return web.Response()
        if (canned := self.canned.get(request.path)) is not None:
            status, body = canned
            return web.Response(
                status=status, body=body.encode() if isinstance(body, str) else body
            )
        return await handler(request)

    def answer(self, path: str, status: int, body: Any) -> None:
        """Answer ``path`` with this from now on, instead of the simulated reply."""
        raw = body if isinstance(body, str | bytes) else json.dumps(body)
        self.canned[path] = (status, raw)

    def recover(self) -> None:
        self.offline = False
        self.canned.clear()

    async def go_offline(self) -> None:
        self.offline = True
        await self.drop_ws()

    # Every push comes from the test, never from the 2 s heartbeat.
    async def _on_startup(self, _app: web.Application) -> None:
        return

    async def login(self, req: web.Request) -> web.Response:
        self._last_login = -10.0  # the 2 s login throttle would only slow the tests down
        return await super().login(req)

    def _sensor_values(self) -> list[float]:
        return list(self.values)

    def _flags(self) -> dict:
        return {**super()._flags(), "rail_current_ma": 250.0, "rail_bus_mv": 24000}

    async def push_sensors(self, **extra: Any) -> None:
        """Send one heartbeat. ``extra`` overrides top-level fields."""
        await self.broadcast(
            {
                "type": "sensor_data",
                "sensors": [
                    {"ch": i, "value": v, "units": "", "alarm_high": False, "alarm_low": False}
                    for i, v in enumerate(self.values)
                ],
                **self._flags(),
                **extra,
            }
        )


async def wait_until(
    hass: HomeAssistant, condition: Callable[[], Any], timeout: float = 5
) -> None:
    """Wait for something that arrives over the socket."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)
    await hass.async_block_till_done()


def entity_id(hass: HomeAssistant, platform: str, key: str) -> str:
    """Look an entity up by its unique ID."""
    found = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{DEVICE_ID}_{key}")
    assert found, f"no {platform} entity with key {key}"
    return found


def state(hass: HomeAssistant, platform: str, key: str) -> State:
    st = hass.states.get(entity_id(hass, platform, key))
    assert st is not None
    return st


@pytest.fixture(autouse=True)
def _environment(
    enable_custom_integrations: None,
    socket_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Load custom integrations, allow loopback sockets, reconnect quickly."""
    monkeypatch.setattr(api, "WS_BACKOFF_MIN", 0.05)


@pytest.fixture(autouse=True)
def releases(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The published firmware list: empty unless a test fills it. Never the real one."""
    lookup = AsyncMock(return_value={})
    monkeypatch.setattr(update, "fetch_feed", lookup)
    return lookup


@pytest.fixture
async def device(socket_enabled: None) -> AsyncGenerator[Device]:
    dev = Device()
    runner, dev.port = await fake_device.start(dev, HOST)
    yield dev
    await runner.cleanup()


@pytest.fixture
def entry(device: Device) -> MockConfigEntry:
    """A set-up controller, not yet added to Home Assistant."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=TITLE,
        unique_id=DEVICE_ID,
        data={CONF_HOST: HOST, CONF_PORT: device.port, CONF_TOKEN: fake_device.TOKEN},
    )


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Load the entry and wait for the first full state over the socket."""
    if hass.config_entries.async_get_entry(entry.entry_id) is None:
        entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    await wait_until(hass, lambda: entry.runtime_data.data.group_enabled)


@pytest.fixture
async def loaded(
    hass: HomeAssistant, device: Device, entry: MockConfigEntry
) -> AsyncGenerator[MockConfigEntry]:
    """The integration, loaded and connected to the simulated controller."""
    await setup_entry(hass, entry)
    device.requests.clear()
    device.commands.clear()
    yield entry
    if entry.state is ConfigEntryState.LOADED:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
