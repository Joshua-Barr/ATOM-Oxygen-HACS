"""Setup, retry, unload, and the actions registered by the integration itself."""

from __future__ import annotations

import json

import fake_device
import pytest
import voluptuous as vol
from conftest import DEVICE_ID, Device, entity_id, setup_entry, state, wait_until
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.atom_irrigation.const import CONF_TOKEN, DOMAIN


def device_id(hass: HomeAssistant) -> str:
    entry = er.async_get(hass).async_get(entity_id(hass, "button", "stop_all"))
    assert entry is not None and entry.device_id is not None
    return entry.device_id


async def call(hass: HomeAssistant, action: str, **data: object) -> None:
    await hass.services.async_call(
        DOMAIN, action, {"device_id": device_id(hass), **data}, blocking=True
    )


# ------------------------------------------------------------------ setup


async def test_setup_and_unload(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    assert state(hass, "binary_sensor", "connected").state == "on"
    assert len(device.ws_clients) == 1

    assert await hass.config_entries.async_unload(loaded.entry_id)
    assert loaded.state is ConfigEntryState.NOT_LOADED
    await wait_until(hass, lambda: not device.ws_clients)  # frees the controller's socket
    assert state(hass, "binary_sensor", "connected").state == STATE_UNAVAILABLE

    await setup_entry(hass, loaded)
    assert state(hass, "binary_sensor", "connected").state == "on"


async def test_device_info(hass: HomeAssistant, loaded: MockConfigEntry) -> None:
    device = dr.async_get(hass).async_get(device_id(hass))
    assert device is not None
    assert device.identifiers == {(DOMAIN, DEVICE_ID)}
    assert device.name == "ATOM Front Garden"
    assert device.manufacturer == "ATOM Systems"
    assert device.model == "ATOM Oxygen MK.1"
    assert device.sw_version == "1.0.0"


async def test_setup_retries_while_unreachable(
    hass: HomeAssistant, device: Device, entry: MockConfigEntry
) -> None:
    device.offline = True
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert "Could not reach the controller at 127.0.0.1" in entry.reason

    device.recover()
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED
    await hass.config_entries.async_unload(entry.entry_id)


async def test_setup_with_a_name_cut_off_mid_character(
    hass: HomeAssistant, device: Device, entry: MockConfigEntry
) -> None:
    """The controller limits names by bytes, which can leave half a character."""
    config = json.dumps(device.config({}), ensure_ascii=False).encode()
    device.answer("/api/config", 200, config.replace(b"Verge", b"C\xc3"))
    await setup_entry(hass, entry)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_setup_with_rejected_token_asks_to_sign_in(
    hass: HomeAssistant, device: Device, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_TOKEN: "b" * 64})
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]


async def test_requests_never_overlap(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    """The controller only has a few sockets: one request at a time, none kept open."""
    assert device.max_inflight == 1
    assert set(device.connection_headers) == {"close"}


# ---------------------------------------------------------------- actions


async def test_run_and_stop_program(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    await call(hass, "run_program", steps=[{"zone": 3, "minutes": 1}, {"zone": 4, "minutes": 0.5}])
    assert ("POST", "/api/sequence/run") in device.requests
    await wait_until(hass, lambda: state(hass, "valve", "zone_3").state == "open")
    assert device.seq["total"] == 2
    assert device.seq["remaining_sec"] == 60

    await call(hass, "stop_program")
    assert ("POST", "/api/sequence/stop") in device.requests


async def test_set_rain_delay(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    await call(hass, "set_rain_delay", hours=12)
    assert state(hass, "number", "rain_delay_hours").state == "12"
    assert state(hass, "binary_sensor", "rain_delay").state == "on"
    assert state(hass, "sensor", "rain_delay_until").state != "unknown"

    await call(hass, "set_rain_delay", hours=0)
    assert state(hass, "binary_sensor", "rain_delay").state == "off"
    assert state(hass, "sensor", "rain_delay_until").state == "unknown"


@pytest.mark.parametrize(
    ("action", "data"),
    [
        ("run_program", {"steps": []}),
        ("run_program", {"steps": [{"zone": 13, "minutes": 1}]}),
        ("run_program", {"steps": [{"zone": 1, "minutes": 361}]}),
        ("set_rain_delay", {"hours": 169}),
    ],
)
async def test_invalid_action_data(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry, action: str, data: dict
) -> None:
    with pytest.raises(vol.Invalid):
        await call(hass, action, **data)
    assert not [r for r in device.requests if r[0] == "POST"]


async def test_actions_exist_without_a_controller(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, DOMAIN, {})
    for action in ("run_program", "stop_program", "set_rain_delay"):
        assert hass.services.has_service(DOMAIN, action)
    with pytest.raises(ServiceValidationError, match="not a loaded ATOM controller"):
        await hass.services.async_call(
            DOMAIN, "stop_program", {"device_id": "nope"}, blocking=True
        )


async def test_action_on_an_unloaded_controller(
    hass: HomeAssistant, loaded: MockConfigEntry
) -> None:
    await hass.config_entries.async_unload(loaded.entry_id)
    with pytest.raises(ServiceValidationError, match="not a loaded ATOM controller"):
        await call(hass, "stop_program")


async def test_action_refused_by_the_controller(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    device.answer("/api/sequence/run", 400, "No valid steps")
    with pytest.raises(HomeAssistantError, match="refused the request.*No valid steps") as err:
        await call(hass, "run_program", steps=[{"zone": 1, "minutes": 1}])
    assert err.value.translation_key == "request_failed"


async def test_action_while_unreachable(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    device.offline = True
    with pytest.raises(HomeAssistantError, match="Could not reach the controller") as err:
        await call(hass, "stop_program")
    assert err.value.translation_key == "cannot_connect"


async def test_action_with_rejected_token_asks_to_sign_in(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    device.answer("/api/sequence/stop", 401, {"error": "Unauthorized"})
    with pytest.raises(HomeAssistantError, match="sign in again") as err:
        await call(hass, "stop_program")
    assert err.value.translation_key == "invalid_auth"
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress()
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]
    assert fake_device.TOKEN not in str(err.value)
