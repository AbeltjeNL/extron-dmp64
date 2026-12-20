"""Button to explore the DMP again (e.g. after changing names or groups)."""

from homeassistant.components.button import ButtonEntity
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
    """Set up the button."""
    async_add_entities([ExtronRediscoverButton(entry.runtime_data)])


class ExtronRediscoverButton(ExtronDMPEntity, ButtonEntity):
    """Forget the cached exploration and reload (reads only)."""

    _attr_translation_key = "rediscover"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub: ExtronDMPHub) -> None:
        """Initialize."""
        super().__init__(hub, None, "rediscover")

    async def async_press(self) -> None:
        """Clear the cache and reload the integration."""
        await self.hub.async_clear_cache()
        self.hass.config_entries.async_schedule_reload(self.hub.entry.entry_id)
