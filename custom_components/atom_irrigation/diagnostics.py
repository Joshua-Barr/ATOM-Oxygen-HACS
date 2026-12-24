"""Diagnostics download (Settings → Devices → ATOM → Download diagnostics)."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_TOKEN
from .entity import AtomConfigEntry

TO_REDACT = {CONF_TOKEN, "mdns_host"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: AtomConfigEntry
) -> dict[str, Any]:
    coord = entry.runtime_data
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "last_update_success": coord.last_update_success,
        "state": async_redact_data(asdict(coord.data), TO_REDACT),
    }
