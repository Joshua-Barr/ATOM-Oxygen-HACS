"""Irrigation zones as HA water valves.

Local zones whose bit is set in ``accessory_mask`` are repurposed accessory outputs
(pump/lighting relay) — those are exposed as switches instead (switch.py), because
the firmware refuses zone commands on them and vice-versa.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components.valve import (
    ValveDeviceClass,
    ValveEntity,
    ValveEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_platform
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    DOMAIN,
    MAX_RUN_SEC,
    SERVICE_EXTEND_ZONE,
    SERVICE_RUN_ZONE,
    WS_EXTEND_ZONE,
    WS_RUN_REMOTE_ZONE,
    WS_RUN_ZONE,
    WS_STOP_REMOTE_ZONE,
    WS_STOP_ZONE,
)
from .coordinator import AtomCoordinator
from .entity import AtomConfigEntry, AtomEntity

# One short command per action, sent in the order they were asked for.
PARALLEL_UPDATES = 1

ATTR_DURATION = "duration"
ATTR_VOLUME = "volume_litres"
ATTR_MINUTES = "minutes"


async def async_setup_entry(
    hass: HomeAssistant, entry: AtomConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord = entry.runtime_data
    data = coord.data
    entities: list[ValveEntity] = [
        AtomZoneValve(coord, ch)
        for ch in sorted(data.zones)
        if not (data.accessory_mask >> ch) & 1
    ]
    entities += [AtomRemoteZoneValve(coord, idx) for idx in sorted(data.remote_zones)]
    async_add_entities(entities)

    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        SERVICE_RUN_ZONE,
        {
            vol.Exclusive(ATTR_DURATION, "amount"): cv.positive_time_period,
            vol.Exclusive(ATTR_VOLUME, "amount"): vol.All(
                vol.Coerce(float), vol.Range(min=0.1, max=100000)
            ),
        },
        "async_run_zone",
    )
    platform.async_register_entity_service(
        SERVICE_EXTEND_ZONE,
        {
            vol.Required(ATTR_MINUTES): vol.All(
                vol.Coerce(float), vol.Range(min=1 / 60, max=MAX_RUN_SEC / 60)
            )
        },
        "async_extend_zone",
    )


class _ValveBase(AtomEntity, ValveEntity):
    _attr_device_class = ValveDeviceClass.WATER
    _attr_reports_position = False
    _attr_supported_features = ValveEntityFeature.OPEN | ValveEntityFeature.CLOSE

    def _duration(self, duration: Any | None) -> int:
        sec = (
            int(duration.total_seconds())
            if duration is not None
            else self.coordinator.default_run_sec
        )
        if not 1 <= sec <= MAX_RUN_SEC:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="bad_duration",
                translation_placeholders={"max": str(MAX_RUN_SEC // 60)},
            )
        return sec


class AtomZoneValve(_ValveBase):
    """One local irrigation zone (channel 0-11)."""

    _attr_translation_key = "zone"

    def __init__(self, coordinator: AtomCoordinator, channel: int) -> None:
        super().__init__(coordinator, f"zone_{channel + 1}")
        self._ch = channel
        self._attr_translation_placeholders = {"zone": str(channel + 1)}

    @property
    def _zone(self):
        return self.data.zones[self._ch]

    @property
    def name(self) -> str | None:
        return self._zone.name or super().name  # unnamed → translated "Zone {zone}"

    @property
    def is_closed(self) -> bool:
        return not self._zone.active

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        z = self._zone
        return {
            "zone": self._ch + 1,
            "remaining_seconds": z.remaining_sec,
            "ends_at": z.ends_at.isoformat() if z.ends_at else None,
            "run_time_seconds": z.run_time_sec,
            "soaking": z.soaking,
            "program_controlled": z.seq,
            "fault": self.data.zone_fault(self._ch),
            "sensor_hold": self.data.zone_guard_reason(self._ch),
        }

    async def async_open_valve(self) -> None:
        await self.async_run_zone()

    async def async_close_valve(self) -> None:
        await self.coordinator.async_send(WS_STOP_ZONE, channel=self._ch)

    async def async_run_zone(self, duration=None, volume_litres: float | None = None) -> None:
        if volume_litres:
            # Closed-loop volume run; backstopped on-device by the zone max-run cap.
            await self.coordinator.async_send(
                WS_RUN_ZONE, channel=self._ch, duration_sec=0, volume_l=volume_litres
            )
        else:
            await self.coordinator.async_send(
                WS_RUN_ZONE, channel=self._ch, duration_sec=self._duration(duration)
            )

    async def async_extend_zone(self, minutes: float) -> None:
        if not self._zone.active:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="zone_not_running"
            )
        if self._zone.seq:
            # Firmware ignores extends on sequencer-owned zones (it re-arms its own
            # deadline each cycle) — say so instead of silently doing nothing.
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="zone_program_controlled"
            )
        await self.coordinator.async_send(
            WS_EXTEND_ZONE, channel=self._ch, add_sec=round(minutes * 60)
        )


class AtomRemoteZoneValve(_ValveBase):
    """A remote zone on a paired LoRa node."""

    _attr_translation_key = "remote_zone"

    def __init__(self, coordinator: AtomCoordinator, index: int) -> None:
        super().__init__(coordinator, f"remote_zone_{index}")
        self._idx = index
        self._attr_translation_placeholders = {"zone": str(index + 1)}

    @property
    def _zone(self):
        return self.data.remote_zones.get(self._idx)

    @property
    def available(self) -> bool:
        return super().available and self._zone is not None

    @property
    def name(self) -> str | None:
        z = self._zone
        return (z.name if z else None) or super().name

    @property
    def is_closed(self) -> bool:
        return not (self._zone and self._zone.active)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        z = self._zone
        if z is None:
            return {}
        return {
            "remaining_seconds": z.remaining_sec,
            "ends_at": z.ends_at.isoformat() if z.ends_at else None,
            "node_address": f"{z.node_addr:04X}",
            "node_channel": z.node_channel,
        }

    async def async_open_valve(self) -> None:
        await self.async_run_zone()

    async def async_close_valve(self) -> None:
        await self.coordinator.async_send(WS_STOP_REMOTE_ZONE, index=self._idx)

    async def async_run_zone(self, duration=None, volume_litres: float | None = None) -> None:
        if volume_litres:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="remote_no_volume"
            )
        await self.coordinator.async_send(
            WS_RUN_REMOTE_ZONE, index=self._idx, duration_sec=self._duration(duration)
        )

    async def async_extend_zone(self, minutes: float) -> None:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="remote_no_extend"
        )
