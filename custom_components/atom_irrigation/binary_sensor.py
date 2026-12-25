"""Binary sensors: link, master valve, faults/holds, alarms, dry-contact inputs."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import SENSOR_TYPE_DRY_CONTACT, SENSOR_TYPE_NONE
from .coordinator import AtomCoordinator, AtomData
from .entity import AtomConfigEntry, AtomEntity

# Read-only, and the coordinator fetches everything: nothing to limit.
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class AtomBinaryDescription(BinarySensorEntityDescription):
    value_fn: Callable[[AtomData], bool | None]
    attrs_fn: Callable[[AtomData], dict[str, Any]] | None = None
    # Stays available while REST polling fails (it *reports* the link state).
    always_available: bool = False


DESCRIPTIONS: tuple[AtomBinaryDescription, ...] = (
    AtomBinaryDescription(
        key="connected",
        translation_key="connected",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.ws_connected,
        always_available=True,
    ),
    AtomBinaryDescription(
        key="master_valve",
        translation_key="master_valve",
        device_class=BinarySensorDeviceClass.OPENING,
        value_fn=lambda d: d.master_active,
    ),
    AtomBinaryDescription(
        key="rain_delay",
        translation_key="rain_delay",
        value_fn=lambda d: d.rain_delay_remaining_sec > 0,
        attrs_fn=lambda d: {"remaining_seconds": d.rain_delay_remaining_sec},
    ),
    AtomBinaryDescription(
        key="zone_fault",
        translation_key="zone_fault",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda d: bool(d.faults.get("any_active")),
        attrs_fn=lambda d: {
            "zones": {
                z.get("zone"): z.get("fault")
                for z in d.faults.get("zones", []) or []
                if z.get("fault_mask")
            }
        },
    ),
    AtomBinaryDescription(
        key="sensor_hold_latched",
        translation_key="sensor_hold_latched",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda d: bool(d.guard.get("latched")),
    ),
    AtomBinaryDescription(
        key="overcurrent",
        translation_key="overcurrent",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.overcurrent_fault,
    ),
    AtomBinaryDescription(
        key="valve_wiring_fault",
        translation_key="valve_wiring_fault",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.hw_config_fault,
    ),
    AtomBinaryDescription(
        key="clock_not_set",
        translation_key="clock_not_set",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: not d.clock_valid,
    ),
    AtomBinaryDescription(
        key="external_control",
        translation_key="external_control_active",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d: d.io_mode,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: AtomConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord = entry.runtime_data
    entities: list[BinarySensorEntity] = [AtomBinarySensor(coord, d) for d in DESCRIPTIONS]
    for ch, s in sorted(coord.data.sensors.items()):
        if s.type == SENSOR_TYPE_NONE:
            continue
        if s.type == SENSOR_TYPE_DRY_CONTACT:
            entities.append(AtomContactSensor(coord, ch))
        else:
            entities.append(AtomInputAlarm(coord, ch))
    async_add_entities(entities)


class AtomBinarySensor(AtomEntity, BinarySensorEntity):
    entity_description: AtomBinaryDescription

    def __init__(self, coordinator: AtomCoordinator, description: AtomBinaryDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        return self.entity_description.always_available or super().available

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.value_fn(self.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        fn = self.entity_description.attrs_fn
        return fn(self.data) if fn else None


class AtomInputAlarm(AtomEntity, BinarySensorEntity):
    """Latched high/low threshold alarm on one sensor input (POST /api/alarms/ack clears)."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_translation_key = "input_alarm"

    def __init__(self, coordinator: AtomCoordinator, channel: int) -> None:
        super().__init__(coordinator, f"input_{channel + 1}_alarm")
        self._ch = channel
        self._attr_translation_placeholders = {"input": str(channel + 1)}

    @property
    def is_on(self) -> bool:
        s = self.data.sensors[self._ch]
        return s.alarm_high or s.alarm_low

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        s = self.data.sensors[self._ch]
        return {"high": s.alarm_high, "low": s.alarm_low}


class AtomContactSensor(AtomEntity, BinarySensorEntity):
    """Dry-contact input (rain switch / float switch) — on when the contact closes."""

    _attr_translation_key = "input_contact"

    def __init__(self, coordinator: AtomCoordinator, channel: int) -> None:
        super().__init__(coordinator, f"input_{channel + 1}_contact")
        self._ch = channel
        self._attr_translation_placeholders = {"input": str(channel + 1)}

    @property
    def is_on(self) -> bool | None:
        v = self.data.sensors[self._ch].value
        return None if v is None else v >= 0.5
