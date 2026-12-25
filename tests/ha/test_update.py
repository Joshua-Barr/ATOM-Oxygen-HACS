"""Firmware updates: the look-up, what is shown, and installing."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import timedelta
from unittest.mock import AsyncMock

import fake_device
import pytest
from conftest import DEVICE_ID, HOST, Device, entity_id, setup_entry, state, wait_until
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import ATTR_ENTITY_ID, CONF_HOST, CONF_PORT
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.atom_irrigation import coordinator
from custom_components.atom_irrigation.api import AtomConnectionError
from custom_components.atom_irrigation.const import CONF_TOKEN, DOMAIN
from custom_components.atom_irrigation.firmware import (
    FirmwareFeedError,
    FirmwareImage,
    FirmwareRelease,
)

NOTES = "https://example.com/notes"


def release(version: str = "1.1.0", image: FirmwareImage | None = None) -> dict:
    return {"oxygen": FirmwareRelease(version, NOTES, "Fixes", image)}


@pytest.fixture
def published(device: Device, monkeypatch: pytest.MonkeyPatch) -> Device:
    """A controller that restarts quickly, and waits in the integration to match."""
    device.offline_sec, device.trial_sec = 0.2, 0.2
    monkeypatch.setattr(coordinator, "INSTALL_QUIET_SEC", 0.6)
    monkeypatch.setattr(coordinator, "INSTALL_RETURN_SEC", 0.5)
    monkeypatch.setattr(coordinator, "INSTALL_POLL_SEC", 0.05)
    return device


@pytest.fixture
def image(device: Device, releases: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> FirmwareImage:
    """Version 1.1.0, published with an image that can be installed."""
    served = fake_device.firmware_image()
    found = FirmwareImage(
        f"http://{HOST}:{device.port}/firmware.bin", hashlib.sha256(served).hexdigest()
    )
    device.canned["/firmware.bin"] = (200, served)
    releases.return_value = release(image=found)
    return found


async def install(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        "update", "install", {ATTR_ENTITY_ID: entity_id(hass, "update", "firmware")}, blocking=True
    )


def firmware_state(hass: HomeAssistant) -> str:
    return state(hass, "update", "firmware").state


# ----------------------------------------------------------------- look-up


@pytest.mark.parametrize(
    ("found", "shown"),
    [
        (release("1.1.0"), "on"),
        (release("1.0.10"), "on"),
        (release("1.0.0"), "off"),
        (release("0.9.9"), "off"),
        ({"hydrogen": FirmwareRelease("2.0.0", NOTES)}, "unknown"),
        ({}, "unknown"),
    ],
)
async def test_announces_newer_firmware_only(
    hass: HomeAssistant, entry: MockConfigEntry, releases: AsyncMock, found: dict, shown: str
) -> None:
    releases.return_value = found
    await setup_entry(hass, entry)
    await wait_until(hass, lambda: firmware_state(hass) == shown)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_version_without_an_image_is_only_announced(
    hass: HomeAssistant, device: Device, releases: AsyncMock, entry: MockConfigEntry
) -> None:
    releases.return_value = release()
    await setup_entry(hass, entry)
    await wait_until(hass, lambda: firmware_state(hass) == "on")
    attributes = state(hass, "update", "firmware").attributes
    assert attributes["release_url"] == NOTES
    assert attributes["release_summary"] == "Fixes"
    assert attributes["supported_features"] == 0
    with pytest.raises(HomeAssistantError):
        await install(hass)
    assert ("POST", "/ota") not in device.requests
    await hass.config_entries.async_unload(entry.entry_id)


async def test_failed_lookup_is_quiet_and_retried(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    releases: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    releases.side_effect = FirmwareFeedError("no internet")
    await setup_entry(hass, entry)
    await wait_until(hass, lambda: releases.await_count == 1)
    assert firmware_state(hass) == "unknown"
    assert not [r for r in caplog.records if "atom" in r.name and r.levelno >= logging.WARNING]

    releases.side_effect, releases.return_value = None, release()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=1, minutes=1))
    await wait_until(hass, lambda: firmware_state(hass) == "on")

    # A later failure keeps the last answer.
    releases.side_effect = FirmwareFeedError("no internet")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=26))
    await wait_until(hass, lambda: releases.await_count == 3)
    assert firmware_state(hass) == "on"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_disabled_entity_makes_no_request(
    hass: HomeAssistant, entry: MockConfigEntry, releases: AsyncMock
) -> None:
    er.async_get(hass).async_get_or_create(
        "update",
        DOMAIN,
        f"{DEVICE_ID}_firmware",
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    await setup_entry(hass, entry)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(days=2))
    await hass.async_block_till_done()
    releases.assert_not_awaited()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_controllers_and_reloads_share_one_lookup(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry, releases: AsyncMock
) -> None:
    second = MockConfigEntry(
        domain=DOMAIN,
        unique_id="ffffff",
        data={CONF_HOST: HOST, CONF_PORT: device.port, CONF_TOKEN: fake_device.TOKEN},
    )
    await setup_entry(hass, second)
    await hass.config_entries.async_reload(second.entry_id)
    await hass.async_block_till_done()
    assert releases.await_count == 1
    await hass.config_entries.async_unload(second.entry_id)


# ----------------------------------------------------------------- install


async def test_install(
    hass: HomeAssistant, published: Device, image: FirmwareImage, loaded: MockConfigEntry
) -> None:
    await wait_until(hass, lambda: firmware_state(hass) == "on")
    seen: list[State] = []

    @callback
    def record(event: Event[EventStateChangedData]) -> None:
        assert event.data["new_state"] is not None
        seen.append(event.data["new_state"])

    stop = async_track_state_change_event(hass, entity_id(hass, "update", "firmware"), record)
    await install(hass)
    stop()
    await wait_until(hass, lambda: state(hass, "binary_sensor", "connected").state == "on")

    assert published.firmware == "1.1.0"
    assert not published.rolled_back  # nothing contacted it too soon after the restart
    assert firmware_state(hass) == "off"
    assert "unavailable" not in {st.state for st in seen}
    progress = [st.attributes["update_percentage"] for st in seen if st.attributes["in_progress"]]
    percentages = [percent for percent in progress if percent is not None]
    assert percentages and percentages == sorted(percentages)
    assert state(hass, "update", "firmware").attributes["in_progress"] is False
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), loaded.entry_id)
    assert [d.sw_version for d in devices if (DOMAIN, DEVICE_ID) in d.identifiers] == ["1.1.0"]


@pytest.mark.parametrize("what", ["zone", "remote zone", "program"])
async def test_install_waits_for_watering(
    hass: HomeAssistant,
    published: Device,
    image: FirmwareImage,
    loaded: MockConfigEntry,
    what: str,
) -> None:
    await wait_until(hass, lambda: firmware_state(hass) == "on")
    data = loaded.runtime_data.data
    if what == "zone":
        data.zones[2].active = True
    elif what == "remote zone":
        data.remote_zones[0].active = True
    else:
        data.sequence = {"running": True}
    with pytest.raises(ServiceValidationError) as err:
        await install(hass)
    assert err.value.translation_key == "firmware_watering"
    assert ("POST", "/ota") not in published.requests


async def test_damaged_download_is_not_sent(
    hass: HomeAssistant, published: Device, image: FirmwareImage, loaded: MockConfigEntry
) -> None:
    await wait_until(hass, lambda: firmware_state(hass) == "on")
    published.canned["/firmware.bin"] = (200, b"\xe9 something else")
    with pytest.raises(HomeAssistantError) as err:
        await install(hass)
    assert err.value.translation_key == "firmware_download_failed"
    assert ("POST", "/ota") not in published.requests
    assert state(hass, "binary_sensor", "connected").state == "on"


async def test_controller_refuses_the_image(
    hass: HomeAssistant, published: Device, image: FirmwareImage, loaded: MockConfigEntry
) -> None:
    await wait_until(hass, lambda: firmware_state(hass) == "on")
    published.answer("/ota", 400, "Firmware signature invalid")
    with pytest.raises(HomeAssistantError) as err:
        await install(hass)
    assert err.value.translation_key == "firmware_rejected"
    assert "signature" in err.value.translation_placeholders["error"]
    assert firmware_state(hass) == "on"
    await wait_until(hass, lambda: state(hass, "binary_sensor", "connected").state == "on")


async def test_token_refused(
    hass: HomeAssistant, published: Device, image: FirmwareImage, loaded: MockConfigEntry
) -> None:
    await wait_until(hass, lambda: firmware_state(hass) == "on")
    published.answer("/ota", 401, {"error": "Unauthorized"})
    with pytest.raises(HomeAssistantError):
        await install(hass)
    await hass.async_block_till_done()
    assert [f["context"]["source"] for f in hass.config_entries.flow.async_progress()] == [
        SOURCE_REAUTH
    ]


async def test_connection_lost_during_the_upload(
    hass: HomeAssistant,
    published: Device,
    image: FirmwareImage,
    loaded: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await wait_until(hass, lambda: firmware_state(hass) == "on")
    monkeypatch.setattr(
        loaded.runtime_data.client,
        "install_firmware",
        AsyncMock(side_effect=AtomConnectionError("reset")),
    )
    with pytest.raises(HomeAssistantError) as err:
        await install(hass)
    assert err.value.translation_key == "firmware_upload_failed"


async def test_controller_falls_back_to_the_old_version(
    hass: HomeAssistant,
    published: Device,
    image: FirmwareImage,
    loaded: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await wait_until(hass, lambda: firmware_state(hass) == "on")
    published.trial_sec = 5
    monkeypatch.setattr(coordinator, "INSTALL_QUIET_SEC", 0.3)  # too early: it rolls back
    with pytest.raises(HomeAssistantError) as err:
        await install(hass)
    assert err.value.translation_key == "firmware_not_applied"
    assert err.value.translation_placeholders == {"version": "1.0.0"}
    assert firmware_state(hass) == "on"


async def test_controller_does_not_come_back(
    hass: HomeAssistant, published: Device, image: FirmwareImage, loaded: MockConfigEntry
) -> None:
    await wait_until(hass, lambda: firmware_state(hass) == "on")
    published.offline_sec = 5
    with pytest.raises(HomeAssistantError) as err:
        await install(hass)
    assert err.value.translation_key == "firmware_no_reply"
    assert not loaded.runtime_data.client.paused


async def test_polling_stops_during_an_install(
    hass: HomeAssistant, published: Device, image: FirmwareImage, loaded: MockConfigEntry
) -> None:
    """A poll that falls into the restart must not reach the controller."""
    await wait_until(hass, lambda: firmware_state(hass) == "on")
    task = hass.async_create_task(install(hass))
    while published.firmware != "1.1.0":
        await asyncio.sleep(0.01)
    await loaded.runtime_data.async_refresh()
    with pytest.raises(HomeAssistantError):
        await loaded.runtime_data.async_set_rain_delay(24)
    await task
    assert not published.rolled_back
    assert loaded.runtime_data.last_update_success
