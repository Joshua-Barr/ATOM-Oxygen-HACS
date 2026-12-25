"""Zone valves: local zones and zones on a remote node."""

from __future__ import annotations

from typing import Any

import pytest
from conftest import Device, entity_id, setup_entry, state, wait_until
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.atom_irrigation.const import DOMAIN


async def call(hass: HomeAssistant, domain: str, action: str, key: str, **data: Any) -> None:
    await hass.services.async_call(
        domain, action, {"entity_id": entity_id(hass, "valve", key), **data}, blocking=True
    )


async def test_open_and_close(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    await call(hass, "valve", "open_valve", "zone_1")
    await wait_until(hass, lambda: state(hass, "valve", "zone_1").state == "open")
    attributes = state(hass, "valve", "zone_1").attributes
    assert attributes["zone"] == 1
    assert attributes["remaining_seconds"] == 600  # the default manual run duration
    assert attributes["ends_at"] is not None
    assert state(hass, "sensor", "active_zone").state == "Front lawn"

    await call(hass, "valve", "close_valve", "zone_1")
    await wait_until(hass, lambda: state(hass, "valve", "zone_1").state == "closed")
    assert state(hass, "valve", "zone_1").attributes["ends_at"] is None
    assert device.commands == [
        {"action": "run_zone", "channel": 0, "duration_sec": 600},
        {"action": "stop_zone", "channel": 0},
    ]


async def test_run_zone(hass: HomeAssistant, device: Device, loaded: MockConfigEntry) -> None:
    await call(hass, DOMAIN, "run_zone", "zone_2", duration={"minutes": 3})
    await call(hass, DOMAIN, "run_zone", "zone_3", volume_litres=250)
    await call(hass, DOMAIN, "run_zone", "remote_zone_0", duration={"minutes": 2})
    await wait_until(hass, lambda: len(device.commands) == 3)
    assert device.commands == [
        {"action": "run_zone", "channel": 1, "duration_sec": 180},
        {"action": "run_zone", "channel": 2, "duration_sec": 0, "volume_l": 250.0},
        {"action": "run_remote_zone", "index": 0, "duration_sec": 120},
    ]


async def test_extend_zone(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    await call(hass, "valve", "open_valve", "zone_1")
    await wait_until(hass, lambda: state(hass, "valve", "zone_1").state == "open")
    await call(hass, DOMAIN, "extend_zone", "zone_1", minutes=5)
    await wait_until(
        hass, lambda: state(hass, "valve", "zone_1").attributes["remaining_seconds"] == 900
    )
    assert device.commands[-1] == {"action": "extend_zone", "channel": 0, "add_sec": 300}


async def test_remote_zone(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    before = state(hass, "valve", "remote_zone_0")
    assert before.name == "ATOM Front Garden Back paddock"
    assert before.attributes["node_address"] == "4944"
    assert before.attributes["node_channel"] == 1

    await call(hass, "valve", "open_valve", "remote_zone_0")
    await wait_until(hass, lambda: state(hass, "valve", "remote_zone_0").state == "open")
    assert state(hass, "valve", "remote_zone_0").attributes["remaining_seconds"] == 600
    assert state(hass, "sensor", "active_zone").state == "Back paddock"

    await call(hass, "valve", "close_valve", "remote_zone_0")
    await wait_until(hass, lambda: state(hass, "valve", "remote_zone_0").state == "closed")


@pytest.mark.parametrize(
    ("action", "key", "data", "translation_key"),
    [
        ("run_zone", "zone_1", {"duration": {"hours": 7}}, "bad_duration"),
        ("run_zone", "zone_1", {"duration": {"seconds": 0}}, "bad_duration"),
        ("extend_zone", "zone_1", {"minutes": 5}, "zone_not_running"),
        ("run_zone", "remote_zone_0", {"volume_litres": 5}, "remote_no_volume"),
        ("extend_zone", "remote_zone_0", {"minutes": 5}, "remote_no_extend"),
    ],
)
async def test_refused_actions(
    hass: HomeAssistant,
    device: Device,
    loaded: MockConfigEntry,
    action: str,
    key: str,
    data: dict[str, Any],
    translation_key: str,
) -> None:
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, DOMAIN, action, key, **data)
    assert err.value.translation_key == translation_key
    assert str(err.value) != translation_key  # it has a message
    assert not device.commands


async def test_extend_refused_during_a_program(
    hass: HomeAssistant, device: Device, loaded: MockConfigEntry
) -> None:
    """The controller silently ignores this one, so the user has to hear it from us."""
    device.seq = {"running": True, "step": 1, "total": 1, "current_zone": 0, "remaining_sec": 60}
    await device._set_zone(0, True, 60)
    await wait_until(hass, lambda: state(hass, "valve", "zone_1").state == "open")
    await loaded.runtime_data.async_refresh()
    with pytest.raises(ServiceValidationError, match="part of a program"):
        await call(hass, DOMAIN, "extend_zone", "zone_1", minutes=5)
    assert not device.commands


async def test_zone_fault(hass: HomeAssistant, device: Device, loaded: MockConfigEntry) -> None:
    device.answer(
        "/api/faults",
        200,
        {"any_active": True, "zones": [{"zone": 2, "fault_mask": 1, "fault": "No flow"}]},
    )
    await loaded.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert state(hass, "valve", "zone_2").attributes["fault"] == "No flow"
    assert state(hass, "valve", "zone_1").attributes["fault"] is None
    assert state(hass, "binary_sensor", "zone_fault").state == "on"
    assert state(hass, "binary_sensor", "zone_fault").attributes["zones"] == {2: "No flow"}


async def test_unnamed_zones(
    hass: HomeAssistant, device: Device, entry: MockConfigEntry
) -> None:
    """Outputs without a name on the controller are numbered."""
    device.zone_names = [""] * 12
    device.group_labels = [""] * 4
    device.remote_cfg[0]["name"] = ""
    await setup_entry(hass, entry)
    assert entity_id(hass, "valve", "zone_1") == "valve.atom_front_garden_zone_1"
    assert state(hass, "valve", "zone_1").name == "ATOM Front Garden Zone 1"
    assert state(hass, "valve", "remote_zone_0").name == "ATOM Front Garden Remote zone 1"
    assert state(hass, "switch", "accessory_ch_12").name == "ATOM Front Garden Output 12"
    assert state(hass, "switch", "group_1").name == "ATOM Front Garden Schedule group 1"
    await hass.config_entries.async_unload(entry.entry_id)
