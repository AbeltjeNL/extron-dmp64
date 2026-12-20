"""Diagnostics for Extron DMP."""

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_PASSWORD
from homeassistant.core import HomeAssistant

from .hub import ExtronDMPConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ExtronDMPConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    hub = entry.runtime_data
    return {
        "entry": async_redact_data(dict(entry.data), {CONF_PASSWORD}),
        "options": dict(entry.options),
        "connected": hub.available,
        "started_from_cache": hub.started_from_cache,
        "push_messages_received": hub.client.push_count,
        "info": asdict(hub.client.info),
        "discovery": asdict(hub.discovery),
        "values": dict(hub.client.values),
        "setup_traffic": hub.setup_traffic,
        "recent_traffic": list(hub.client.traffic)[-200:],
    }
