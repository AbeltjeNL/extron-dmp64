"""Mute switches for Extron DMP."""

from typing import Any, cast

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import ENABLED_BY_DEFAULT, describe_oid
from .entity import ExtronDMPEntity
from .hub import ExtronDMPConfigEntry, ExtronDMPHub
from .pairing import StereoPair

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ExtronDMPConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up mute switches."""
    hub = entry.runtime_data
    entities: list[SwitchEntity] = [
        ExtronMuteSwitch(hub, oid) for oid in hub.discovery.mutes
    ]
    entities += [
        ExtronGroupMuteSwitch(hub, group)
        for group, gtype in hub.discovery.groups.items()
        if gtype == "mute"
    ]
    entities += [
        ExtronPairMuteSwitch(hub, pair)
        for pair in hub.pairs
        if all(oid in hub.discovery.mutes for oid in pair.oids)
    ]
    async_add_entities(entities)


class ExtronMuteSwitch(ExtronDMPEntity, SwitchEntity):
    """Mute of one DSP block or mix-point (on = muted)."""

    def __init__(self, hub: ExtronDMPHub, oid: int) -> None:
        """Initialize."""
        super().__init__(hub, f"M{oid}", f"mute_{oid}")
        self._oid = oid
        category, _ = describe_oid(oid)
        self._attr_translation_key, self._attr_translation_placeholders = hub.naming(
            oid, "mute"
        )
        self._attr_entity_registry_enabled_default = (
            category in ENABLED_BY_DEFAULT and hub.channel_used(oid)
        )
        self._attr_extra_state_attributes = {"oid": oid}

    @property
    def is_on(self) -> bool | None:
        """Return True when muted."""
        return cast(bool | None, self._value)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Mute."""
        await self.hub.async_call(self.hub.client.set_mute, self._oid, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Unmute."""
        await self.hub.async_call(self.hub.client.set_mute, self._oid, False)


class ExtronGroupMuteSwitch(ExtronDMPEntity, SwitchEntity):
    """Mute group master."""

    _attr_translation_key = "group_mute"
    _attr_entity_registry_enabled_default = False

    def __init__(self, hub: ExtronDMPHub, group: int) -> None:
        """Initialize."""
        super().__init__(hub, f"GRP{group}", f"group_{group}")
        self._group = group
        self._attr_translation_placeholders = {"group": str(group)}

    @property
    def is_on(self) -> bool | None:
        """Return True when the group is muted."""
        value = self._value
        return None if value is None else value != 0

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Mute the group."""
        await self.hub.async_call(self.hub.client.set_group, self._group, 1)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Unmute the group."""
        await self.hub.async_call(self.hub.client.set_group, self._group, 0)


class ExtronPairMuteSwitch(ExtronDMPEntity, SwitchEntity):
    """Mute of a stereo pair (on = both muted)."""

    def __init__(self, hub: ExtronDMPHub, pair: StereoPair) -> None:
        """Initialize."""
        left, right = pair.oids
        super().__init__(
            hub, [f"M{left}", f"M{right}"], f"pair_{pair.unique_suffix}_mute"
        )
        self._oids = pair.oids
        self._attr_translation_key = f"{pair.kind}_pair_mute"
        self._attr_translation_placeholders = {"name": pair.name}

    @property
    def is_on(self) -> bool | None:
        """Return True when both sides are muted."""
        values = self._values()
        return None if None in values else all(values)

    @property
    def extra_state_attributes(self) -> dict[str, bool]:
        """Flag a pair where only one side is muted."""
        values = self._values()
        return {"partially_muted": any(values) and not all(values)}

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Mute both sides."""
        await self.hub.async_set_linked_mute(self._oids, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Unmute both sides."""
        await self.hub.async_set_linked_mute(self._oids, False)
