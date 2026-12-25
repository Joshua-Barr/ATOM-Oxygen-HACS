"""Numbers: manual-run default duration, rain delay, DC accessory duty."""

from __future__ import annotations

import math

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberMode,
    RestoreNumber,
    NumberEntity,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DEFAULT_RUN_MIN, MAX_RUN_SEC, WS_SET_DC_PWM
from .coordinator import AtomCoordinator
from .entity import AtomConfigEntry, AtomEntity

# The client already sends one request at a time. A second queue here would only make
# a pump's duty wait for the refresh that follows a rain delay change.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: AtomConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord = entry.runtime_data
    entities: list[NumberEntity] = [AtomRunDurationNumber(coord), AtomRainDelayNumber(coord)]
    if coord.data.accessories_available:
        entities += [AtomDutyNumber(coord, ch) for ch in range(len(coord.data.accessories))]
    async_add_entities(entities)


class AtomRunDurationNumber(AtomEntity, RestoreNumber):
    """Duration used when a zone valve is opened without an explicit duration.

    Lives in HA (restored across restarts), not on the device.
    """

    _attr_translation_key = "manual_run_duration"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_device_class = NumberDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_native_min_value = 1
    _attr_native_max_value = MAX_RUN_SEC // 60
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: AtomCoordinator) -> None:
        super().__init__(coordinator, "manual_run_duration")
        self._attr_native_value = DEFAULT_RUN_MIN

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last and last.native_value is not None:
            self._attr_native_value = last.native_value
        self.coordinator.default_run_sec = int(self._attr_native_value * 60)

    @property
    def available(self) -> bool:
        return True  # purely local setting

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self.coordinator.default_run_sec = int(value * 60)
        self.async_write_ha_state()


class AtomRainDelayNumber(AtomEntity, NumberEntity):
    """Rain delay in hours (0 cancels; firmware caps at 168 h)."""

    _attr_translation_key = "rain_delay_hours"
    _attr_device_class = NumberDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_native_min_value = 0
    _attr_native_max_value = 168
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: AtomCoordinator) -> None:
        super().__init__(coordinator, "rain_delay_hours")

    @property
    def native_value(self) -> int:
        return math.ceil(self.data.rain_delay_remaining_sec / 3600)

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_rain_delay(int(value))


class AtomDutyNumber(AtomEntity, NumberEntity):
    """PWM duty on one DC accessory output (pump/injector)."""

    _attr_translation_key = "accessory_duty"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator: AtomCoordinator, channel: int) -> None:
        super().__init__(coordinator, f"accessory_{channel + 1}_duty")
        self._ch = channel
        self._attr_translation_placeholders = {"channel": str(channel + 1)}

    @property
    def native_value(self) -> int | None:
        acc = self.data.accessories
        return acc[self._ch] if self._ch < len(acc) else None

    async def async_set_native_value(self, value: float) -> None:
        # The device broadcasts accessory_state back, which updates us.
        await self.coordinator.async_send(WS_SET_DC_PWM, channel=self._ch, duty=int(value))
