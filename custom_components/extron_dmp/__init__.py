"""The Extron DMP integration."""

import logging
import re

import probatio

from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    ServiceValidationError,
)
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
    service,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .client import CR, ESC, CommandNotAllowed, DMPError, InvalidAuth
from .const import DOMAIN, STORAGE_VERSION
from .hub import ExtronDMPConfigEntry, ExtronDMPHub

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.MEDIA_PLAYER,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_SEND_COMMAND = "send_command"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_COMMAND = "command"
ATTR_TIMEOUT = "timeout"

SEND_COMMAND_SCHEMA = probatio.Schema(
    {
        probatio.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        probatio.Required(ATTR_COMMAND): cv.string,
        probatio.Optional(ATTR_TIMEOUT, default=3): probatio.All(
            probatio.Coerce(float), probatio.Range(min=0.5, max=30)
        ),
    }
)


def _expand_command(command: str) -> str:
    """Replace {esc}/{cr} placeholders with the real control characters."""
    for placeholder, char in (
        ("{esc}", ESC),
        ("{ESC}", ESC),
        ("{cr}", CR),
        ("{CR}", CR),
    ):
        command = command.replace(placeholder, char)
    return command


async def _async_send_command(call: ServiceCall) -> ServiceResponse:
    """Send a raw (allow-listed) SIS command and return the reply."""
    entry: ExtronDMPConfigEntry = service.async_get_config_entry(
        call.hass, DOMAIN, call.data.get(ATTR_CONFIG_ENTRY_ID)
    )
    command = call.data[ATTR_COMMAND]
    try:
        response = await entry.runtime_data.client.send_raw(
            _expand_command(command), call.data[ATTR_TIMEOUT]
        )
    except CommandNotAllowed as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="command_not_allowed",
            translation_placeholders={"command": command},
        ) from err
    except DMPError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="command_failed",
            translation_placeholders={"error": str(err)},
        ) from err
    return {"response": response}


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's actions."""
    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND_COMMAND,
        _async_send_command,
        schema=SEND_COMMAND_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    return True


MAC_RE = re.compile(r"(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}", re.IGNORECASE)


async def async_migrate_entry(hass: HomeAssistant, entry: ExtronDMPConfigEntry) -> bool:
    """Migrate old entries.

    1.1 -> 1.2: versions up to 0.3.1 stored the MAC with the DMP's "Iph" reply
    prefix as unique id ("iph 00:05:a6:..."). Clean it and move the device and
    entities along so nothing is lost.
    """
    # Home Assistant itself refuses entries from a newer version, and only calls
    # this for entries older than ConfigFlow.MINOR_VERSION (3).
    if entry.minor_version < 2:
        old = entry.unique_id or ""
        new = old
        if (match := MAC_RE.search(old)) is not None:
            new = dr.format_mac(match.group(0).replace("-", ":"))
        if new != old:
            prefix = f"{old}_"

            @callback
            def _move(reg_entry: er.RegistryEntry) -> dict[str, str] | None:
                if reg_entry.unique_id.startswith(prefix):
                    return {
                        "new_unique_id": f"{new}_{reg_entry.unique_id[len(prefix) :]}"
                    }
                return None

            await er.async_migrate_entries(hass, entry.entry_id, _move)
            dev_reg = dr.async_get(hass)
            if device := dev_reg.async_get_device_by_identifier(
                (DOMAIN, old), entry.entry_id
            ):
                dev_reg.async_update_device(
                    device.id,
                    new_identifiers={(DOMAIN, new)},
                    new_connections={(dr.CONNECTION_NETWORK_MAC, new)},
                )
            _LOGGER.info("Migrated unique id %r to %r", old, new)
        hass.config_entries.async_update_entry(
            entry, unique_id=new, version=1, minor_version=2
        )
    # 1.2 -> 1.3: the preset selector is off by default from 1.0.2 on. Switch an
    # existing one off once; if the user turns it back on, that is respected.
    ent_reg = er.async_get(hass)
    entity_id = ent_reg.async_get_entity_id(
        "select", DOMAIN, f"{entry.unique_id}_preset"
    )
    preset = ent_reg.async_get(entity_id) if entity_id else None
    if preset is not None and preset.disabled_by is None:
        ent_reg.async_update_entity(
            preset.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
        )
    hass.config_entries.async_update_entry(entry, minor_version=3)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ExtronDMPConfigEntry) -> bool:
    """Set up an Extron DMP from a config entry."""
    hub = ExtronDMPHub(hass, entry)
    try:
        await hub.async_setup()
    except InvalidAuth as err:
        await hub.async_shutdown()
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="invalid_auth"
        ) from err
    except DMPError as err:
        await hub.async_shutdown()
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"error": str(err)},
        ) from err

    entry.runtime_data = hub
    await hub.async_fix_garbled_entity_ids()
    hub.async_sync_channel_entities()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    try:
        await hub.async_refresh_missing()
    except DMPError as err:  # polling and reconnecting take over from here
        _LOGGER.debug("Initial read of missing values failed: %s", err)
    hub.async_remove_stale_entities()
    hub.async_start_background_tasks()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ExtronDMPConfigEntry) -> None:
    """Remove the cached discovery when the integration entry is deleted."""
    await Store[dict[str, object]](
        hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
    ).async_remove()


async def async_unload_entry(hass: HomeAssistant, entry: ExtronDMPConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_shutdown()
    return unloaded
