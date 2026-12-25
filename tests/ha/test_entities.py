"""Switches, numbers, buttons, sensors, icons and diagnostics."""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any

import fake_device
import pytest
from conftest import DEVICE_ID, Device, entity_id, setup_entry, state, wait_until
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache_with_extra_data,
)

from custom_components.atom_irrigation import api, sensor
from custom_components.atom_irrigation.const import DOMAIN
from custom_components.atom_irrigation.diagnostics import (
    async_get_config_entry_diagnostics,
)

COMPONENT = pathlib.Path(sensor.__file__).parent


async def call(
    hass: HomeAssistant, platform: str, action: str, key: str, **data: Any
) -> None:
    await hass.services.async_call(
        platform, action, {"entity_id": entity_id(hass, platform, key), **data}, blocking=True
    )


async def poll(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def test_entity_set(hass: HomeAssistant, loaded: MockConfigEntry) -> None:
    """Unique IDs are what keeps a user's names and history. They must never change."""
    entities = er.async_entries_for_config_entry(er.async_get(hass), loaded.entry_id)
    keys: dict[str, set[str]] = {}
    for ent in entities:
        keys.setdefault(ent.domain, set()).add(ent.unique_id.removeprefix(f"{DEVICE_ID}_"))
    assert keys["valve"] == {*(f"zone_{n}" for n in range(1, 12)), "remote_zone_0"}
    assert keys["switch"] == {
        "external_control", "group_1", "group_2", "group_3", "group_4", "accessory_ch_12",
    }
    assert keys["number"] == {
        "manual_run_duration", "rain_delay_hours", *(f"accessory_{n}_duty" for n in range(1, 7)),
    }
    assert keys["button"] == {"stop_all", "clear_faults", "ack_alarms", "refresh_weather", "reboot"}
    assert keys["sensor"] == {
        "input_1", "input_2", "input_3", "input_4", "active_zone", "program", "rain_delay_until",
        "last_skip", "last_event", "sensor_hold", "rail_current", "rail_voltage", "booted_at",
        "free_heap",
    }
    assert keys["binary_sensor"] == {
        "connected", "master_valve", "rain_delay", "zone_fault", "sensor_hold_latched",
        "overcurrent", "valve_wiring_fault", "clock_not_set", "external_control",
        "input_1_alarm", "input_2_alarm", "input_3_alarm", "input_4_alarm",
    }
    assert {e.unique_id for e in entities if e.disabled_by} == {
        f"{DEVICE_ID}_free_heap", f"{DEVICE_ID}_external_control",
    }


# --------------------------------------------------------------- switches


async def test_external_control(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    await call(hass, "switch", "turn_on", "external_control")
    assert state(hass, "switch", "external_control").state == "on"
    await wait_until(hass, lambda: device.io_mode)
    await poll(hass, loaded)
    assert state(hass, "switch", "external_control").state == "on"

    device.io_mode = False  # switched off on the controller itself
    await poll(hass, loaded)
    assert state(hass, "switch", "external_control").state == "off"

    await call(hass, "switch", "turn_off", "external_control")
    assert device.commands == [
        {"action": "set_io_mode", "enabled": True},
        {"action": "set_io_mode", "enabled": False},
    ]


async def test_schedule_groups(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    assert state(hass, "switch", "group_1").name == "ATOM Front Garden Schedules: Lawns"
    assert state(hass, "switch", "group_3").name == "ATOM Front Garden Schedule group 3"
    assert state(hass, "switch", "group_3").state == "off"
    await call(hass, "switch", "turn_on", "group_3")
    assert state(hass, "switch", "group_3").state == "on"
    await call(hass, "switch", "turn_off", "group_1")
    assert state(hass, "switch", "group_1").state == "off"
    await wait_until(hass, lambda: device.group_enabled == [False, True, True, True])


async def test_accessory_output(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    assert state(hass, "switch", "accessory_ch_12").name == "ATOM Front Garden Pump relay"
    await call(hass, "switch", "turn_on", "accessory_ch_12")
    await wait_until(hass, lambda: state(hass, "switch", "accessory_ch_12").state == "on")
    assert state(hass, "sensor", "active_zone").state == "idle"  # a pump isn't a zone
    await call(hass, "switch", "turn_off", "accessory_ch_12")
    await wait_until(hass, lambda: state(hass, "switch", "accessory_ch_12").state == "off")


# ---------------------------------------------------------------- numbers


async def test_manual_run_duration(
    hass: HomeAssistant, device: Device, entry: MockConfigEntry
) -> None:
    """Restored after a restart, and used when a valve is opened."""
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State("number.atom_front_garden_manual_run_duration", "25"),
                {
                    "native_max_value": 360, "native_min_value": 1, "native_step": 1,
                    "native_unit_of_measurement": "min", "native_value": 25,
                },
            )
        ],
    )
    await setup_entry(hass, entry)
    assert state(hass, "number", "manual_run_duration").state == "25"
    await call(hass, "valve", "open_valve", "zone_1")
    await call(hass, "number", "set_value", "manual_run_duration", value=3)
    await call(hass, "valve", "open_valve", "zone_2")
    await wait_until(hass, lambda: len(device.commands) >= 2)
    durations = [c["duration_sec"] for c in device.commands if c["action"] == "run_zone"]
    assert durations == [1500, 180]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_rain_delay_number(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    await call(hass, "number", "set_value", "rain_delay_hours", value=24)
    assert state(hass, "number", "rain_delay_hours").state == "24"
    assert ("POST", "/api/rain-delay") in device.requests


async def test_accessory_duty(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    await call(hass, "number", "set_value", "accessory_1_duty", value=40)
    await wait_until(hass, lambda: state(hass, "number", "accessory_1_duty").state == "40")
    assert device.commands == [{"action": "set_dc_pwm", "channel": 0, "duty": 40}]


# ---------------------------------------------------------------- buttons


@pytest.mark.parametrize(
    ("key", "path"),
    [
        ("clear_faults", "/api/faults/clear"),
        ("ack_alarms", "/api/alarms/ack"),
        ("refresh_weather", "/api/weather/refresh"),
    ],
)
async def test_buttons(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry, key: str, path: str
) -> None:
    await call(hass, "button", "press", key)
    assert ("POST", path) in device.requests


async def test_reboot(
    hass: HomeAssistant,
    device: Device,
    loaded: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api, "WS_BACKOFF_MIN", 0.5)
    await call(hass, "button", "press", "reboot")
    assert ("POST", "/api/system/reboot") in device.requests
    await wait_until(hass, lambda: state(hass, "binary_sensor", "connected").state == "off")
    await wait_until(hass, lambda: state(hass, "binary_sensor", "connected").state == "on")


async def test_button_refused(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    device.answer("/api/weather/refresh", 400, "Weather not enabled")
    with pytest.raises(HomeAssistantError, match="Weather not enabled"):
        await call(hass, "button", "press", "refresh_weather")


async def test_stop_all(hass: HomeAssistant, device: Device, loaded: MockConfigEntry) -> None:
    await call(hass, "valve", "open_valve", "zone_1")
    await wait_until(hass, lambda: state(hass, "valve", "zone_1").state == "open")
    await call(hass, "button", "press", "stop_all")
    await wait_until(hass, lambda: state(hass, "valve", "zone_1").state == "closed")
    assert device.commands[-1] == {"action": "emergency_stop"}


async def test_stop_all_stops_outputs_even_if_the_program_call_fails(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    device.seq = {"running": True, "step": 1, "total": 1, "current_zone": 0, "remaining_sec": 60}
    await poll(hass, loaded)
    device.answer("/api/sequence/stop", 500, "Oops")
    await call(hass, "button", "press", "stop_all")
    assert ("POST", "/api/sequence/stop") in device.requests
    await wait_until(hass, lambda: {"action": "emergency_stop"} in device.commands)


async def test_stop_all_does_not_wait_for_another_button(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    """A slow request behind another button must not hold up Stop all."""
    release = asyncio.Event()
    original = loaded.runtime_data.client.refresh_weather

    async def slow() -> None:
        await release.wait()
        await original()

    loaded.runtime_data.client.refresh_weather = slow
    weather = hass.async_create_task(call(hass, "button", "press", "refresh_weather"))
    await asyncio.sleep(0)
    async with asyncio.timeout(3):
        await call(hass, "button", "press", "stop_all")
    assert not weather.done()
    release.set()
    await weather


# ---------------------------------------------------------------- sensors


@pytest.mark.parametrize(
    ("sensor_type", "units", "device_class", "unit"),
    [
        (0, "L/min", "volume_flow_rate", "L/min"),
        (1, "%", "moisture", "%"),
        (2, "mm", "precipitation", "mm"),
        (3, "kPa", "pressure", "kPa"),
        (4, "V", "voltage", "V"),
        (5, "C", "temperature", "°C"),
        (6, "%RH", "humidity", "%"),
        (7, "pulses", None, "pulses"),
    ],
)
async def test_input_types(
    hass: HomeAssistant,
    device: Device,
    entry: MockConfigEntry,
    sensor_type: int,
    units: str,
    device_class: str | None,
    unit: str,
) -> None:
    device.sensor_types = [sensor_type, 0xFF, 0xFF, 0xFF]
    device.values[0] = 12.5
    await setup_entry(hass, entry)
    reading = state(hass, "sensor", "input_1")
    assert reading.attributes.get("device_class") == device_class
    assert reading.attributes["unit_of_measurement"] == unit
    assert float(reading.state) == 12.5
    assert reading.attributes["calibrated"] is True
    registry = er.async_get(hass)
    assert not registry.async_get_entity_id("sensor", DOMAIN, f"{DEVICE_ID}_input_2")
    await hass.config_entries.async_unload(entry.entry_id)


async def test_dry_contact(
    hass: HomeAssistant, device: Device, entry: MockConfigEntry
) -> None:
    device.sensor_types = [8, 0xFF, 0xFF, 0xFF]
    device.values[0] = 0.0
    await setup_entry(hass, entry)
    assert state(hass, "binary_sensor", "input_1_contact").state == "off"
    device.values[0] = 1.0
    await device.push_sensors()
    await wait_until(hass, lambda: state(hass, "binary_sensor", "input_1_contact").state == "on")
    device.values[0] = None
    await device.push_sensors()
    await wait_until(
        hass, lambda: state(hass, "binary_sensor", "input_1_contact").state == "unknown"
    )
    await hass.config_entries.async_unload(entry.entry_id)


async def test_program_sensor(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    assert state(hass, "sensor", "program").state == "idle"
    device.answer(
        "/api/sequence",
        200,
        {"running": True, "soaking": True, "step": 2, "total": 3, "current_zone": 4,
         "remaining_sec": 90, "phase_remaining_sec": 30},
    )
    await poll(hass, loaded)
    program = state(hass, "sensor", "program")
    assert program.state == "soaking"
    assert program.attributes["step"] == 2
    assert program.attributes["total_steps"] == 3
    assert program.attributes["current_zone"] == 5
    assert program.attributes["phase_remaining_seconds"] == 30


async def test_last_skip(hass: HomeAssistant, device: Device, loaded: MockConfigEntry) -> None:
    assert state(hass, "sensor", "last_skip").state == "unknown"
    assert state(hass, "sensor", "last_skip").attributes["time"] is None
    skip = {"reason": "Rain delay", "schedule_id": 4, "time": 1_800_000_000}
    await device.broadcast({**device.full_state(), "last_skip": skip})
    await wait_until(hass, lambda: state(hass, "sensor", "last_skip").state == "Rain delay")
    assert state(hass, "sensor", "last_skip").attributes["schedule_id"] == 4
    assert state(hass, "sensor", "last_skip").attributes["time"] == "2027-01-15T08:00:00+00:00"


async def test_rail_sensors(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    assert state(hass, "sensor", "rail_current").state == "250.0"
    assert state(hass, "sensor", "rail_voltage").state == "24.0"
    await device.push_sensors(current_sense_ok=False)
    await wait_until(hass, lambda: state(hass, "sensor", "rail_current").state == "unknown")
    assert state(hass, "sensor", "rail_voltage").state == "unknown"


async def test_last_boot_without_uptime(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    assert state(hass, "sensor", "booted_at").state not in ("unknown", STATE_UNAVAILABLE)
    device.answer("/api/system", 200, {"firmware_version": "1.0.0"})
    await poll(hass, loaded)
    assert state(hass, "sensor", "booted_at").state == "unknown"


# ------------------------------------------------- icons and diagnostics


def test_icons_match_the_strings() -> None:
    """icons.json and strings.json describe the same entities and actions."""
    icons = json.loads((COMPONENT / "icons.json").read_text(encoding="utf-8"))
    strings = json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))
    for platform, entries in icons["entity"].items():
        assert set(entries) <= set(strings["entity"][platform])
    assert set(icons["services"]) == set(strings["services"])
    translations = json.loads((COMPONENT / "translations/en.json").read_text(encoding="utf-8"))
    assert strings == translations


async def test_diagnostics(hass: HomeAssistant, loaded: MockConfigEntry) -> None:
    diagnostics = await async_get_config_entry_diagnostics(hass, loaded)
    text = json.dumps(diagnostics, default=str)
    assert fake_device.TOKEN not in text
    assert f"atom-{DEVICE_ID}.local" not in text
    assert diagnostics["last_update_success"] is True
    assert diagnostics["state"]["zones"][0]["name"] == "Front lawn"
