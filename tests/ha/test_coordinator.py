"""Live updates over the socket, the REST poll behind them, and lost connections."""

from __future__ import annotations

import logging
from datetime import timedelta
from unittest.mock import patch

import pytest
from conftest import DEVICE_ID, Device, entity_id, setup_entry, state, wait_until
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
)

from custom_components.atom_irrigation import api, coordinator


async def poll(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


def reauth_started(hass: HomeAssistant) -> bool:
    return any(
        f["context"]["source"] == SOURCE_REAUTH
        for f in hass.config_entries.flow.async_progress()
    )


# ------------------------------------------------------- lost connections


async def test_socket_drops_and_comes_back(
    hass: HomeAssistant,
    device: Device,
    loaded: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The REST poll carries on by itself while the socket is down."""
    monkeypatch.setattr(api, "WS_BACKOFF_MIN", 0.5)
    await device._set_zone(1, True, 600)
    await wait_until(hass, lambda: state(hass, "valve", "zone_2").state == "open")
    await device.drop_ws()
    await wait_until(hass, lambda: state(hass, "binary_sensor", "connected").state == "off")
    with pytest.raises(HomeAssistantError, match="Could not reach the controller") as err:
        await hass.services.async_call(
            "valve", "open_valve", {"entity_id": entity_id(hass, "valve", "zone_1")}, blocking=True
        )
    assert err.value.translation_key == "cannot_connect"

    device.values[0] = 7.5
    device.zones[4]["active"] = True
    await poll(hass, loaded)
    assert state(hass, "sensor", "input_1").state == "7.5"
    assert state(hass, "valve", "zone_5").state == "open"
    # The poll has no countdown, so zone 2 keeps the one it had.
    assert state(hass, "valve", "zone_2").attributes["remaining_seconds"] == 600
    assert state(hass, "valve", "zone_2").attributes["ends_at"] is not None

    await wait_until(hass, lambda: state(hass, "binary_sensor", "connected").state == "on")


async def test_unreachable_logs_once_and_recovers(
    hass: HomeAssistant,
    device: Device,
    loaded: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    device.offline = True
    await poll(hass, loaded)
    await poll(hass, loaded)
    assert state(hass, "valve", "zone_1").state == STATE_UNAVAILABLE
    assert state(hass, "sensor", "program").state == STATE_UNAVAILABLE
    # These two don't depend on the poll: one reports the link, one lives in HA.
    assert state(hass, "binary_sensor", "connected").state == "on"
    assert state(hass, "number", "manual_run_duration").state == "10"
    lost = [r for r in caplog.records if "Could not reach the controller" in r.getMessage()]
    assert len(lost) == 1

    device.recover()
    await poll(hass, loaded)
    assert state(hass, "valve", "zone_1").state == "closed"
    assert sum("recovered" in r.getMessage() for r in caplog.records) == 1


async def test_poll_with_rejected_token_asks_to_sign_in(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    device.answer("/api/system", 401, {"error": "Unauthorized"})
    await poll(hass, loaded)
    assert reauth_started(hass)
    assert state(hass, "valve", "zone_1").state == STATE_UNAVAILABLE


async def test_socket_with_rejected_token_asks_to_sign_in(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    await device.broadcast({"type": "auth_error"})
    await wait_until(hass, lambda: reauth_started(hass))
    assert state(hass, "binary_sensor", "connected").state == "off"


async def test_socket_keepalive(
    hass: HomeAssistant,
    device: Device,
    entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without these the controller closes the socket first when it runs short."""
    monkeypatch.setattr(api, "WS_KEEPALIVE_SEC", 0.05)
    await setup_entry(hass, entry)
    await wait_until(hass, lambda: device.commands.count({"action": "ping"}) >= 2)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_socket_signs_in_again_when_asked(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    await device.broadcast({"type": "auth_required"})
    loaded.runtime_data.data.clock_valid = False
    await wait_until(hass, lambda: loaded.runtime_data.data.clock_valid)  # new full_state
    assert len(device.ws_clients) == 1


# ------------------------------------------------------------ live updates


async def test_pushed_updates(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    device.values = [9.25, 41.0, 300.0, 23.5]
    await device.push_sensors(
        overcurrent_fault=True,
        rail_current_ma=None,
        sensor_guard={"warning": "Rain", "zones": [{"zone": 2, "reason": "rain"}], "latched": True},
    )
    await wait_until(hass, lambda: state(hass, "sensor", "input_1").state == "9.25")
    assert state(hass, "binary_sensor", "overcurrent").state == "on"
    assert state(hass, "binary_sensor", "sensor_hold_latched").state == "on"
    assert state(hass, "sensor", "sensor_hold").state == "Rain"
    assert state(hass, "sensor", "rail_current").state == "unknown"
    assert state(hass, "valve", "zone_2").attributes["sensor_hold"] == "rain"

    await device.broadcast({"type": "clock", "clock_valid": False})
    await wait_until(hass, lambda: state(hass, "binary_sensor", "clock_not_set").state == "on")


async def test_controller_events(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    events = async_capture_events(hass, "atom_irrigation_event")
    await device.broadcast({"type": "event", "severity": "warn", "message": "Zone 1 skipped"})
    await wait_until(hass, lambda: events)
    assert events[0].data == {
        "device_id": DEVICE_ID, "severity": "warn", "message": "Zone 1 skipped",
    }
    assert state(hass, "sensor", "last_event").state == "Zone 1 skipped"


async def test_unusable_messages_are_ignored(
    hass: HomeAssistant,
    device: Device,
    loaded: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    for ws in device.ws_clients:
        await ws.send_str("not json")
        await ws.send_str("[1, 2]")
        await ws.send_bytes(b"\x00")
    for message in (
        {"type": "lora"},
        {"type": "zone_state", "active": True},
        {"type": "zone_state", "channel": 0, "active": True, "remaining_sec": "soon"},
        {"type": "remote_zone_state", "index": 35, "active": True},
        {"type": "accessory_state", "channel": 99, "duty": 1},
        {"type": "sensor_data", "sensors": [{"ch": None}, {"ch": 9, "value": 1}]},
    ):
        await device.broadcast(message)
    await device.broadcast({"type": "clock", "clock_valid": False})
    await wait_until(hass, lambda: state(hass, "binary_sensor", "clock_not_set").state == "on")
    assert "ws message handler failed: zone_state" in caplog.text  # the "soon" one
    assert state(hass, "binary_sensor", "connected").state == "on"


async def test_alarm_survives_a_lost_socket(
    hass: HomeAssistant,
    device: Device,
    loaded: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The polled sensor readings carry no alarm flags. That must not clear an alarm."""
    monkeypatch.setattr(api, "WS_BACKOFF_MIN", 30)
    await device.broadcast(
        {"type": "sensor_data", "sensors": [{"ch": 0, "value": 99, "alarm_high": True}]}
    )
    await wait_until(hass, lambda: state(hass, "binary_sensor", "input_1_alarm").state == "on")
    assert state(hass, "binary_sensor", "input_1_alarm").attributes["high"] is True
    await device.drop_ws()
    await wait_until(hass, lambda: state(hass, "binary_sensor", "connected").state == "off")
    await poll(hass, loaded)
    assert state(hass, "binary_sensor", "input_1_alarm").state == "on"


async def test_names_changed_on_the_controller(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    device.zone_names[0] = "Rose bed"
    await device.broadcast(
        {"type": "config_update", "zone_names": device.zone_names, "sensor_types": device.sensor_types}
    )
    await wait_until(
        hass,
        lambda: state(hass, "valve", "zone_1").attributes["friendly_name"]
        == "ATOM Front Garden Rose bed",
    )
    await wait_until(hass, lambda: ("GET", "/api/config") in device.requests)


async def test_config_reread_failure_is_harmless(
    hass: HomeAssistant,
    device: Device,
    loaded: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    device.answer("/api/config", 500, "Oops")
    await device.broadcast({"type": "config_update"})
    await wait_until(hass, lambda: "config re-read failed" in caplog.text)
    assert loaded.state is ConfigEntryState.LOADED


async def test_new_hardware_shape_reloads(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    """A second remote zone and a retyped input show up without help from the user."""
    device.remote_cfg[3].update(node_addr=0x1234, node_channel=2, enabled=True, name="Dam")
    device.sensor_types[1] = 8  # soil probe swapped for a dry contact
    await device.broadcast({"type": "config_update"})
    registry = er.async_get(hass)
    await wait_until(
        hass,
        lambda: registry.async_get_entity_id("valve", "atom_irrigation", f"{DEVICE_ID}_remote_zone_3"),
    )
    await wait_until(hass, lambda: state(hass, "valve", "remote_zone_3").state == "closed")
    assert state(hass, "valve", "remote_zone_3").name == "ATOM Front Garden Dam"
    assert state(hass, "binary_sensor", "input_2_contact").state == "on"
    assert loaded.state is ConfigEntryState.LOADED


async def test_removed_remote_zone(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    assert state(hass, "valve", "remote_zone_0").state == "closed"
    device.remote_cfg[0].update(node_addr=0, enabled=False)
    await device.broadcast(device.full_state())
    await wait_until(
        hass, lambda: state(hass, "valve", "remote_zone_0").state == STATE_UNAVAILABLE
    )
    await wait_until(hass, lambda: loaded.state is ConfigEntryState.LOADED)


# ------------------------------------------------ state that is never pushed


async def test_remote_zone_stop_is_picked_up(
    hass: HomeAssistant,
    device: Device,
    loaded: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A remote zone's own stop isn't announced, so the next poll asks again."""
    caplog.set_level(logging.DEBUG)
    remote = entity_id(hass, "valve", "remote_zone_0")
    await hass.services.async_call(
        "atom_irrigation", "run_zone", {"entity_id": remote, "duration": {"seconds": 60}}, blocking=True
    )
    await wait_until(hass, lambda: hass.states.get(remote).state == "open")
    device.remote_active.clear()
    await poll(hass, loaded)
    assert hass.states.get(remote).state == "open"  # not due yet

    later = dt_util.utcnow() + timedelta(seconds=61)
    with patch.object(coordinator.dt_util, "utcnow", return_value=later):
        with patch.object(
            loaded.runtime_data.client, "request_snapshot", side_effect=api.AtomConnectionError
        ):
            await poll(hass, loaded)
        assert "snapshot request failed" in caplog.text
        await poll(hass, loaded)
        await wait_until(hass, lambda: hass.states.get(remote).state == "closed")


async def test_regular_snapshot(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Groups switched in the controller's own app show up with the next full state."""
    device.group_enabled[0] = False
    await poll(hass, loaded)
    assert state(hass, "switch", "group_1").state == "on"
    monkeypatch.setattr(coordinator, "SNAPSHOT_INTERVAL", timedelta(0))
    await poll(hass, loaded)
    await wait_until(hass, lambda: state(hass, "switch", "group_1").state == "off")


async def test_program_controlled_zone(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    """Pushed zone updates don't say whether a program owns the zone; the poll does."""
    device.seq = {"running": True, "step": 1, "total": 1, "current_zone": 2, "remaining_sec": 60}
    await device._set_zone(2, True, 60)
    await wait_until(hass, lambda: state(hass, "valve", "zone_3").state == "open")
    await poll(hass, loaded)
    assert state(hass, "sensor", "program").state == "running"
    assert state(hass, "sensor", "program").attributes["current_zone"] == 3
    assert state(hass, "valve", "zone_3").attributes["program_controlled"] is True
    assert state(hass, "valve", "zone_1").attributes["program_controlled"] is False

    # Another push for the same run keeps it, the end of the run clears it.
    await device.broadcast(
        {"type": "zone_state", "channel": 2, "active": True, "remaining_sec": 30, "zone_name": ""}
    )
    await wait_until(
        hass, lambda: state(hass, "valve", "zone_3").attributes["remaining_seconds"] == 30
    )
    assert state(hass, "valve", "zone_3").attributes["program_controlled"] is True
    await device._set_zone(2, False)
    await wait_until(hass, lambda: state(hass, "valve", "zone_3").state == "closed")
    assert state(hass, "valve", "zone_3").attributes["program_controlled"] is False
