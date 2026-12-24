"""Base entity for ATOM Irrigation."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import AtomCoordinator

AtomConfigEntry = ConfigEntry[AtomCoordinator]


class AtomEntity(CoordinatorEntity[AtomCoordinator]):
    """Common device info + unique-id scheme: ``<device_id>_<key>``."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: AtomCoordinator, key: str) -> None:
        super().__init__(coordinator)
        device_id = coordinator.config_entry.unique_id
        self._attr_unique_id = f"{device_id}_{key}"
        system = coordinator.data.system if coordinator.data else {}
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, str(device_id))},
            name=system.get("device_name") or f"ATOM {device_id}",
            manufacturer=MANUFACTURER,
            model=system.get("product_name") or "ATOM Oxygen",
            sw_version=system.get("firmware_version"),
            configuration_url=coordinator.client.base_url,
        )

    @property
    def data(self):
        return self.coordinator.data
