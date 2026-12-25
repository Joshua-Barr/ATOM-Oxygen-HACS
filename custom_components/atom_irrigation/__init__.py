"""ATOM Irrigation — local-push Home Assistant integration for ATOM Oxygen controllers.

Talks straight to the controller on the LAN (REST + authenticated WebSocket); no
cloud, no MQTT broker required.
"""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import AtomClient
from .const import (
    CONF_TOKEN,
    DEFAULT_PORT,
    DOMAIN,
    MAX_RUN_SEC,
    NUM_ZONES,
    SERVICE_RUN_PROGRAM,
    SERVICE_SET_RAIN_DELAY,
    SERVICE_STOP_PROGRAM,
)
from .coordinator import AtomCoordinator
from .entity import AtomConfigEntry

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.UPDATE,
    Platform.VALVE,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

ATTR_DEVICE_ID = "device_id"
ATTR_STEPS = "steps"
ATTR_HOURS = "hours"

STEP_SCHEMA = vol.Schema(
    {
        vol.Required("zone"): vol.All(vol.Coerce(int), vol.Range(min=1, max=NUM_ZONES)),
        vol.Required("minutes"): vol.All(
            vol.Coerce(float), vol.Range(min=1 / 60, max=MAX_RUN_SEC / 60)
        ),
    }
)
RUN_PROGRAM_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_STEPS): vol.All(cv.ensure_list, [STEP_SCHEMA], vol.Length(min=1)),
    }
)
DEVICE_ONLY_SCHEMA = vol.Schema({vol.Required(ATTR_DEVICE_ID): cv.string})
RAIN_DELAY_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_HOURS): vol.All(vol.Coerce(int), vol.Range(min=0, max=168)),
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register device-level services (zone-level ones live on the valve platform)."""

    def _coordinator(call: ServiceCall) -> AtomCoordinator:
        # Match on our own identifiers rather than DeviceEntry.config_entries, which
        # HA 2026.x deprecates (config_entry_id replaces it; 2025.x lacks that).
        device = dr.async_get(hass).async_get(call.data[ATTR_DEVICE_ID])
        if device is not None:
            for entry in hass.config_entries.async_entries(DOMAIN):
                if (
                    entry.state is ConfigEntryState.LOADED
                    and (DOMAIN, str(entry.unique_id)) in device.identifiers
                ):
                    return entry.runtime_data
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="unknown_device"
        )

    async def run_program(call: ServiceCall) -> None:
        coord = _coordinator(call)
        steps = [(s["zone"] - 1, round(s["minutes"] * 60)) for s in call.data[ATTR_STEPS]]
        await coord.async_call(coord.client.run_program(steps))

    async def stop_program(call: ServiceCall) -> None:
        coord = _coordinator(call)
        await coord.async_call(coord.client.stop_program())

    async def set_rain_delay(call: ServiceCall) -> None:
        await _coordinator(call).async_set_rain_delay(call.data[ATTR_HOURS])

    hass.services.async_register(DOMAIN, SERVICE_RUN_PROGRAM, run_program, RUN_PROGRAM_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_STOP_PROGRAM, stop_program, DEVICE_ONLY_SCHEMA)
    hass.services.async_register(
        DOMAIN, SERVICE_SET_RAIN_DELAY, set_rain_delay, RAIN_DELAY_SCHEMA
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: AtomConfigEntry) -> bool:
    client = AtomClient(
        async_get_clientsession(hass),
        entry.data[CONF_HOST],
        entry.data.get(CONF_PORT, DEFAULT_PORT),
        entry.data[CONF_TOKEN],
    )
    coordinator = AtomCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.start_websocket()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AtomConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_shutdown()
    return unloaded
