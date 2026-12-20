"""Base entity for Extron DMP."""

from typing import Any

from homeassistant.core import callback
from homeassistant.helpers.entity import Entity

from .hub import ALL, ExtronDMPHub


class ExtronDMPEntity(Entity):
    """Entity bound to one or more value keys of the hub."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self, hub: ExtronDMPHub, key: str | list[str] | None, unique_suffix: str
    ) -> None:
        """Initialize the entity."""
        self.hub = hub
        self._keys: list[str] = (
            [] if key is None else [key] if isinstance(key, str) else key
        )
        self._key = self._keys[0] if self._keys else None
        self._attr_unique_id = f"{hub.unique_id}_{unique_suffix}"
        hub.entity_unique_ids.add(self._attr_unique_id)
        self._attr_device_info = hub.device_info

    @property
    def _value(self) -> Any:
        return self.hub.client.values.get(self._key) if self._key else None

    def _values(self) -> list[Any]:
        values = self.hub.client.values
        return [values.get(key) for key in self._keys]

    @property
    def available(self) -> bool:
        """Available when connected and all values are known."""
        values = self.hub.client.values
        return self.hub.available and all(key in values for key in self._keys)

    async def async_added_to_hass(self) -> None:
        """Subscribe to updates (connect/disconnect notifies every listener)."""
        await super().async_added_to_hass()
        for key in self._keys or [ALL]:
            self.async_on_remove(
                self.hub.async_add_listener(key, self.async_write_ha_state)
            )

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Handle an entity_id change in place (HA 2026.11+).

        The hub subscription is keyed on DMP values, not on the entity_id, so
        nothing has to be re-keyed.
        """
        super().async_entity_id_changed(old_entity_id)
