"""Buttons: stop everything, clear faults, acknowledge alarms, weather refresh, reboot."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from homeassistant.components.button import (
    ButtonDeviceClass,
    ButtonEntity,
    ButtonEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import AtomCoordinator
from .entity import AtomConfigEntry, AtomEntity

# The client already sends one request at a time. A second queue here would only make
# "Stop all" wait for whatever another button is still doing.
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class AtomButtonDescription(ButtonEntityDescription):
    press_fn: Callable[[AtomCoordinator], Awaitable[None]]


DESCRIPTIONS: tuple[AtomButtonDescription, ...] = (
    AtomButtonDescription(
        key="stop_all",
        translation_key="stop_all",
        press_fn=lambda c: c.async_stop_all(),
    ),
    AtomButtonDescription(
        key="clear_faults",
        translation_key="clear_faults",
        press_fn=lambda c: c.async_call(c.client.clear_faults()),
    ),
    AtomButtonDescription(
        key="ack_alarms",
        translation_key="ack_alarms",
        press_fn=lambda c: c.async_call(c.client.ack_alarms()),
    ),
    AtomButtonDescription(
        key="refresh_weather",
        translation_key="refresh_weather",
        entity_category=EntityCategory.DIAGNOSTIC,
        press_fn=lambda c: c.async_call(c.client.refresh_weather()),
    ),
    AtomButtonDescription(
        key="reboot",
        device_class=ButtonDeviceClass.RESTART,
        entity_category=EntityCategory.CONFIG,
        # No refresh right after: the API is unreachable for ~16 s while it boots.
        press_fn=lambda c: c.async_call(c.client.reboot(), refresh=False),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: AtomConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord = entry.runtime_data
    async_add_entities(AtomButton(coord, d) for d in DESCRIPTIONS)


class AtomButton(AtomEntity, ButtonEntity):
    entity_description: AtomButtonDescription

    def __init__(self, coordinator: AtomCoordinator, description: AtomButtonDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    async def async_press(self) -> None:
        await self.entity_description.press_fn(self.coordinator)
