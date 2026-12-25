"""Update entity: announces newer controller firmware and installs it when asked.

Nothing is installed unless the user presses Install or runs ``update.install`` from an
automation of their own.
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import Any, Final

from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN
from .coordinator import AtomCoordinator
from .entity import AtomConfigEntry, AtomEntity
from .firmware import (
    DEFAULT_BOARD,
    FirmwareFeedError,
    FirmwareRelease,
    fetch_feed,
    fetch_image,
)

_LOGGER = logging.getLogger(__name__)

# The entity doesn't poll, and each controller has only one.
PARALLEL_UPDATES = 0

CHECK_INTERVAL: Final = timedelta(hours=24)
RETRY_INTERVAL: Final = timedelta(hours=1)


class FirmwareCoordinator(DataUpdateCoordinator[dict[str, FirmwareRelease]]):
    """Daily look-up of the newest firmware, shared by every controller.

    It only runs while at least one firmware entity is enabled, so disabling the entity
    stops the request. A failed look-up is not a fault: many controllers sit on networks
    without internet access, so it keeps the last answer, logs at debug level and tries
    again in an hour.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=None,
            name=f"{DOMAIN} firmware releases",
            update_interval=CHECK_INTERVAL,
        )
        self.data = {}
        self._due_at = 0.0  # monotonic time

    @callback
    def async_check_if_due(self) -> None:
        """Look now, in the background, unless the last look-up is recent enough."""
        now = time.monotonic()
        if self._due_at and now < self._due_at:
            return
        # Also keeps a second controller from starting the same look-up at startup.
        self._due_at = now + RETRY_INTERVAL.total_seconds()
        self.hass.async_create_background_task(self.async_refresh(), self.name)

    async def _async_update_data(self) -> dict[str, FirmwareRelease]:
        try:
            releases = await fetch_feed(async_get_clientsession(self.hass))
        except FirmwareFeedError as err:
            _LOGGER.debug("Firmware look-up failed: %s", err)
            self.update_interval = RETRY_INTERVAL
            releases = self.data
        else:
            self.update_interval = CHECK_INTERVAL
        self._due_at = time.monotonic() + self.update_interval.total_seconds()
        return releases


DATA_FIRMWARE: HassKey[FirmwareCoordinator] = HassKey(f"{DOMAIN}_firmware")


async def async_setup_entry(
    hass: HomeAssistant, entry: AtomConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    if (releases := hass.data.get(DATA_FIRMWARE)) is None:
        releases = hass.data[DATA_FIRMWARE] = FirmwareCoordinator(hass)
    async_add_entities([AtomFirmwareUpdate(entry.runtime_data, releases)])


class AtomFirmwareUpdate(AtomEntity, UpdateEntity):
    _attr_device_class = UpdateDeviceClass.FIRMWARE

    def __init__(self, coordinator: AtomCoordinator, releases: FirmwareCoordinator) -> None:
        super().__init__(coordinator, "firmware")
        self._releases = releases
        self._device_page_version: str | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._releases.async_add_listener(self.async_write_ha_state))
        self._releases.async_check_if_due()

    @property
    def _release(self) -> FirmwareRelease | None:
        return self._releases.data.get(self.data.system.get("board") or DEFAULT_BOARD)

    @property
    def installed_version(self) -> str | None:
        return self.data.system.get("firmware_version")

    @property
    def latest_version(self) -> str | None:
        return self._release.version if self._release else None

    @property
    def release_url(self) -> str | None:
        return self._release.url if self._release else None

    @property
    def release_summary(self) -> str | None:
        return self._release.summary if self._release else None

    @property
    def supported_features(self) -> UpdateEntityFeature:
        if self._release and self._release.image:
            return UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
        return UpdateEntityFeature(0)

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        release = self._release
        if release is None or release.image is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="firmware_no_image"
            )
        self.coordinator.raise_if_watering()
        self._attr_in_progress = True
        self._show_progress(None)
        try:
            image = await fetch_image(async_get_clientsession(self.hass), release.image)
        except FirmwareFeedError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_download_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        await self.coordinator.async_install_firmware(
            image, release.version, self._show_progress
        )

    @callback
    def _show_progress(self, percent: int | None) -> None:
        if percent == 100:
            percent = None  # sent; the check and the restart take a time we can't measure
        if percent is None or percent != self._attr_update_percentage:
            self._attr_update_percentage = percent
            self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        # The controller reboots into new firmware without the entry reloading, so the
        # version on the device page has to be moved along here.
        version = self.installed_version
        if version and version != self._device_page_version and self.device_entry:
            self._device_page_version = version
            dr.async_get(self.hass).async_update_device(self.device_entry.id, sw_version=version)
        super()._handle_coordinator_update()
