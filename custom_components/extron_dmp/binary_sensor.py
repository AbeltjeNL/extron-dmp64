"""Connection status for Extron DMP."""

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import ExtronDMPEntity
from .hub import ExtronDMPConfigEntry, ExtronDMPHub

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ExtronDMPConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the connection sensor."""
    async_add_entities([ExtronConnectionSensor(entry.runtime_data)])


class ExtronConnectionSensor(ExtronDMPEntity, BinarySensorEntity):
    """On while the Telnet session is up."""

    _attr_translation_key = "connection"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub: ExtronDMPHub) -> None:
        """Initialize."""
        super().__init__(hub, None, "connection")

    @property
    def available(self) -> bool:
        """Always available."""
        return True

    @property
    def is_on(self) -> bool:
        """Return True when connected."""
        return self.hub.available

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        """Connection status: online, reconnecting or standby (switched off)."""
        if self.hub.available:
            status = "online"
        elif self.hub.standby:
            status = "standby"
        else:
            status = "reconnecting"
        return {"status": status}
