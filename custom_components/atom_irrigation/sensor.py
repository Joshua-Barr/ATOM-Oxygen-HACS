"""Sensors: the four analog/pulse inputs plus controller status/diagnostics."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfInformation,
    UnitOfPrecipitationDepth,
    UnitOfPressure,
    UnitOfTemperature,
    UnitOfVolumeFlowRate,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import (
    SENSOR_TYPE_DRY_CONTACT,
    SENSOR_TYPE_FLOW,
    SENSOR_TYPE_HUMIDITY,
    SENSOR_TYPE_NONE,
    SENSOR_TYPE_PRESSURE,
    SENSOR_TYPE_PULSE,
    SENSOR_TYPE_RAIN,
    SENSOR_TYPE_SOIL,
    SENSOR_TYPE_TEMPERATURE,
    SENSOR_TYPE_VOLTAGE,
)
from .coordinator import AtomCoordinator, AtomData
from .entity import AtomConfigEntry, AtomEntity

# Read-only, and the coordinator fetches everything: nothing to limit.
PARALLEL_UPDATES = 0

# sensor type → (translation key, device class, HA unit, precision).
# The analog rain type is a live 0–50 mm reading off the pin voltage, so it
# stays MEASUREMENT like the rest; accumulated rain needs a pulse (tipping-bucket) input.
INPUT_TYPES: dict[int, tuple[str, SensorDeviceClass | None, str | None, int]] = {
    SENSOR_TYPE_FLOW: (
        "flow",
        SensorDeviceClass.VOLUME_FLOW_RATE,
        UnitOfVolumeFlowRate.LITERS_PER_MINUTE,
        2,
    ),
    SENSOR_TYPE_SOIL: ("soil_moisture", SensorDeviceClass.MOISTURE, PERCENTAGE, 0),
    SENSOR_TYPE_RAIN: (
        "rain",
        SensorDeviceClass.PRECIPITATION,
        UnitOfPrecipitationDepth.MILLIMETERS,
        1,
    ),
    SENSOR_TYPE_PRESSURE: ("pressure", SensorDeviceClass.PRESSURE, UnitOfPressure.KPA, 0),
    SENSOR_TYPE_VOLTAGE: (
        "voltage",
        SensorDeviceClass.VOLTAGE,
        UnitOfElectricPotential.VOLT,
        2,
    ),
    SENSOR_TYPE_TEMPERATURE: (
        "temperature",
        SensorDeviceClass.TEMPERATURE,
        UnitOfTemperature.CELSIUS,
        1,
    ),
    SENSOR_TYPE_HUMIDITY: ("humidity", SensorDeviceClass.HUMIDITY, PERCENTAGE, 0),
    # Pulse inputs carry whatever unit the K-factor gives — take the device's string.
    SENSOR_TYPE_PULSE: ("pulse", None, None, 2),
}


async def async_setup_entry(
    hass: HomeAssistant, entry: AtomConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord = entry.runtime_data
    entities: list[SensorEntity] = [
        AtomInputSensor(coord, ch)
        for ch, s in sorted(coord.data.sensors.items())
        if s.type not in (SENSOR_TYPE_NONE, SENSOR_TYPE_DRY_CONTACT) and s.type in INPUT_TYPES
    ]
    entities += [AtomStatusSensor(coord, d) for d in STATUS_SENSORS]
    async_add_entities(entities)


class AtomInputSensor(AtomEntity, SensorEntity):
    """One configured sensor input (SEN1–SEN4)."""

    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: AtomCoordinator, channel: int) -> None:
        super().__init__(coordinator, f"input_{channel + 1}")
        self._ch = channel
        stype = coordinator.data.sensors[channel].type
        key, dev_class, unit, precision = INPUT_TYPES[stype]
        self._attr_translation_key = key
        self._attr_translation_placeholders = {"input": str(channel + 1)}
        self._attr_device_class = dev_class
        self._attr_suggested_display_precision = precision
        self._fixed_unit = unit

    @property
    def native_unit_of_measurement(self) -> str | None:
        return self._fixed_unit or self.data.sensors[self._ch].units or None

    @property
    def native_value(self) -> float | None:
        return self.data.sensors[self._ch].value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        s = self.data.sensors[self._ch]
        return {
            "input": self._ch + 1,
            "alarm_high": s.alarm_high,
            "alarm_low": s.alarm_low,
            "calibrated": s.calibrated,
        }


def _round_min(dt: datetime) -> datetime:
    """Round to the minute so poll-to-poll jitter doesn't spam state changes."""
    return (dt + timedelta(seconds=30)).replace(second=0, microsecond=0)


def _rain_delay_until(d: AtomData) -> datetime | None:
    if d.rain_delay_remaining_sec <= 0:
        return None
    return _round_min(dt_util.utcnow() + timedelta(seconds=d.rain_delay_remaining_sec))


def _booted_at(d: AtomData) -> datetime | None:
    up = d.system.get("uptime_ms")
    if not isinstance(up, (int, float)):
        return None
    return _round_min(dt_util.utcnow() - timedelta(milliseconds=up))


def _active_zone(d: AtomData) -> str:
    names = [
        z.name or f"Zone {ch + 1}"
        for ch, z in sorted(d.zones.items())
        if z.active and not (d.accessory_mask >> ch) & 1
    ]
    names += [r.name or f"Remote zone {i + 1}" for i, r in sorted(d.remote_zones.items()) if r.active]
    return ", ".join(names)[:255] if names else "idle"


def _last_event(d: AtomData) -> str | None:
    msg = (d.last_event or {}).get("message")
    return msg[:255] if isinstance(msg, str) and msg else None


def _program(d: AtomData) -> str:
    seq = d.sequence
    if not seq.get("running"):
        return "idle"
    return "soaking" if seq.get("soaking") else "running"


def _program_attrs(d: AtomData) -> dict[str, Any]:
    seq = d.sequence
    if not seq.get("running"):
        return {}
    cz = seq.get("current_zone")
    return {
        "step": seq.get("step"),
        "total_steps": seq.get("total"),
        "current_zone": cz + 1 if isinstance(cz, int) else None,
        "remaining_seconds": seq.get("remaining_sec"),
        "phase_remaining_seconds": seq.get("phase_remaining_sec"),
    }


@dataclass(frozen=True, kw_only=True)
class AtomSensorDescription(SensorEntityDescription):
    value_fn: Callable[[AtomData], Any]
    attrs_fn: Callable[[AtomData], dict[str, Any]] | None = None


STATUS_SENSORS: tuple[AtomSensorDescription, ...] = (
    AtomSensorDescription(
        key="active_zone",
        translation_key="active_zone",
        value_fn=_active_zone,
    ),
    AtomSensorDescription(
        key="program",
        translation_key="program",
        device_class=SensorDeviceClass.ENUM,
        options=["idle", "running", "soaking"],
        value_fn=_program,
        attrs_fn=_program_attrs,
    ),
    AtomSensorDescription(
        key="rain_delay_until",
        translation_key="rain_delay_until",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_rain_delay_until,
    ),
    AtomSensorDescription(
        key="last_skip",
        translation_key="last_skip",
        value_fn=lambda d: (d.last_skip or {}).get("reason"),
        attrs_fn=lambda d: {
            "schedule_id": (d.last_skip or {}).get("schedule_id"),
            "time": dt_util.utc_from_timestamp(d.last_skip["time"]).isoformat()
            if d.last_skip and isinstance(d.last_skip.get("time"), (int, float)) and d.last_skip["time"] > 0
            else None,
        },
    ),
    AtomSensorDescription(
        key="last_event",
        translation_key="last_event",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_last_event,
        attrs_fn=lambda d: dict(d.last_event or {}),
    ),
    AtomSensorDescription(
        key="sensor_hold",
        translation_key="sensor_hold",
        value_fn=lambda d: d.guard.get("warning") or None,
        attrs_fn=lambda d: {
            "zones": d.guard.get("zones", []),
            "last_stop": d.guard.get("last_stop"),
        },
    ),
    AtomSensorDescription(
        key="rail_current",
        translation_key="rail_current",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.MILLIAMPERE,
        suggested_display_precision=0,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.rail_current_ma if d.current_sense_ok else None,
    ),
    AtomSensorDescription(
        key="rail_voltage",
        translation_key="rail_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: round(d.rail_bus_mv / 1000, 2)
        if d.current_sense_ok and d.rail_bus_mv is not None
        else None,
    ),
    AtomSensorDescription(
        key="booted_at",
        translation_key="booted_at",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_booted_at,
    ),
    AtomSensorDescription(
        key="free_heap",
        translation_key="free_heap",
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.KIBIBYTES,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d: d.system.get("free_heap"),
    ),
)


class AtomStatusSensor(AtomEntity, SensorEntity):
    entity_description: AtomSensorDescription

    def __init__(self, coordinator: AtomCoordinator, description: AtomSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        fn = self.entity_description.attrs_fn
        return fn(self.data) if fn else None
