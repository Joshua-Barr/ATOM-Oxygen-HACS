"""Switches: external-control mode, schedule groups, repurposed accessory channels."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    NUM_GROUPS,
    WS_SET_ACCESSORY_CHANNEL,
    WS_SET_GROUP_ENABLED,
    WS_SET_IO_MODE,
)
from .coordinator import AtomCoordinator
from .entity import AtomConfigEntry, AtomEntity

# The client already sends one command at a time. A second queue here would only make
# a pump switch wait for the refresh that follows an external control change.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: AtomConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord = entry.runtime_data
    data = coord.data
    entities: list[SwitchEntity] = [AtomExternalControlSwitch(coord)]
    entities += [AtomGroupSwitch(coord, g) for g in range(NUM_GROUPS)]
    entities += [
        AtomAccessorySwitch(coord, ch)
        for ch in sorted(data.zones)
        if (data.accessory_mask >> ch) & 1
    ]
    async_add_entities(entities)


class AtomExternalControlSwitch(AtomEntity, SwitchEntity):
    """``io_mode``: suspend the controller's own schedules so HA drives the zones.

    Only internal schedules pause — manual/HA commands and every on-device safety
    limit (max-run caps, sensor holds, overcurrent) keep working.
    """

    _attr_translation_key = "external_control"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: AtomCoordinator) -> None:
        super().__init__(coordinator, "external_control")
        self._pending: bool | None = None

    @property
    def is_on(self) -> bool:
        # io_mode only comes back on the next /api/system poll — hold the commanded
        # value until then so the toggle doesn't bounce.
        if self._pending is not None:
            if self._pending == self.data.io_mode:
                self._pending = None
            else:
                return self._pending
        return self.data.io_mode

    async def _set(self, on: bool) -> None:
        await self.coordinator.async_send(WS_SET_IO_MODE, enabled=on)
        self._pending = on
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)


class AtomGroupSwitch(AtomEntity, SwitchEntity):
    """Enable/disable one of the four schedule program groups."""

    _attr_translation_key = "schedule_group"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: AtomCoordinator, group: int) -> None:
        super().__init__(coordinator, f"group_{group + 1}")
        self._g = group
        self._attr_translation_placeholders = {"group": str(group + 1)}

    @property
    def name(self) -> str | None:
        labels = self.data.group_labels
        if self._g < len(labels) and labels[self._g]:
            return f"Schedules: {labels[self._g]}"
        return super().name  # no label → translated "Schedule group {group}"

    @property
    def available(self) -> bool:
        # group state only arrives in the WS full_state snapshot
        return super().available and self._g < len(self.data.group_enabled)

    @property
    def is_on(self) -> bool | None:
        ge = self.data.group_enabled
        return ge[self._g] if self._g < len(ge) else None

    async def _set(self, on: bool) -> None:
        await self.coordinator.async_send(WS_SET_GROUP_ENABLED, group=self._g, enabled=on)
        # No push for group changes — reflect locally; the next full_state confirms.
        self.data.group_enabled[self._g] = on
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)


class AtomAccessorySwitch(AtomEntity, SwitchEntity):
    """A zone output repurposed as an on/off accessory (pump start relay, lights…)."""

    _attr_translation_key = "accessory_channel"

    def __init__(self, coordinator: AtomCoordinator, channel: int) -> None:
        super().__init__(coordinator, f"accessory_ch_{channel + 1}")
        self._ch = channel
        self._attr_translation_placeholders = {"channel": str(channel + 1)}

    @property
    def name(self) -> str | None:
        n = self.data.zones[self._ch].name
        return n or super().name  # unnamed → translated "Output {channel}"

    @property
    def is_on(self) -> bool:
        return self.data.zones[self._ch].active

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_send(WS_SET_ACCESSORY_CHANNEL, channel=self._ch, state=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_send(WS_SET_ACCESSORY_CHANNEL, channel=self._ch, state=False)
