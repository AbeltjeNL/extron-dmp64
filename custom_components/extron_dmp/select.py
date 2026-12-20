"""Preset selector for Extron DMP."""

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import ExtronDMPEntity
from .hub import ExtronDMPConfigEntry, ExtronDMPHub

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ExtronDMPConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the preset selector."""
    hub = entry.runtime_data
    if hub.preset_count > 0:
        async_add_entities([ExtronPresetSelect(hub)])


class ExtronPresetSelect(ExtronDMPEntity, SelectEntity):
    """Recall a preset; shows the last preset recalled (by anyone)."""

    _attr_translation_key = "preset"
    _attr_entity_registry_enabled_default = False

    def __init__(self, hub: ExtronDMPHub) -> None:
        """Initialize."""
        super().__init__(hub, "preset", "preset")
        names = hub.discovery.preset_names
        self._labels: dict[int, str] = {
            n: f"{n}: {names[n]}" if names.get(n) else f"Preset {n}"
            for n in range(1, hub.preset_count + 1)
        }
        self._numbers = {label: n for n, label in self._labels.items()}
        self._attr_options = list(self._labels.values())

    @property
    def available(self) -> bool:
        """Available whenever connected (the current preset may be unknown)."""
        return self.hub.available

    @property
    def current_option(self) -> str | None:
        """Return the last recalled preset."""
        return self._labels.get(self._value) if self._value is not None else None

    async def async_select_option(self, option: str) -> None:
        """Recall the selected preset."""
        await self.hub.async_call(self.hub.client.recall_preset, self._numbers[option])
