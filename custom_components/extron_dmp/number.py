"""Gain controls for Extron DMP."""

from typing import cast

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    BOX_SUFFIX,
    ENABLED_BY_DEFAULT,
    GAIN_RANGES,
    GROUP_GAIN_RANGE,
    describe_oid,
)
from .entity import ExtronDMPEntity
from .hub import ExtronDMPConfigEntry, ExtronDMPHub
from .pairing import StereoPair

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ExtronDMPConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up gain numbers."""
    hub = entry.runtime_data
    if hub.number_mode == "both":  # slider + separate dB entry field
        variants = [(NumberMode.SLIDER, False), (NumberMode.BOX, True)]
    else:
        variants = [(NumberMode(hub.number_mode), False)]
    groups = [g for g, gtype in hub.discovery.groups.items() if gtype == "gain"]
    entities: list[NumberEntity] = []
    for mode, entry_field in variants:
        entities += [
            ExtronGainNumber(hub, oid, mode, entry_field) for oid in hub.discovery.gains
        ]
        entities += [ExtronGroupNumber(hub, g, mode, entry_field) for g in groups]
        entities += [
            ExtronPairGainNumber(hub, pair, mode, entry_field) for pair in hub.pairs
        ]
    async_add_entities(entities)


class ExtronGainNumber(ExtronDMPEntity, NumberEntity):
    """Gain/attenuation of one DSP block or mix-point."""

    _attr_native_step = 0.1
    _attr_native_unit_of_measurement = "dB"

    def __init__(
        self, hub: ExtronDMPHub, oid: int, mode: NumberMode, entry_field: bool = False
    ) -> None:
        """Initialize (entry_field: the separate dB entry next to the slider)."""
        suffix = BOX_SUFFIX if entry_field else ""
        super().__init__(hub, f"G{oid}", f"gain_{oid}{suffix}")
        self._oid = oid
        category, _ = describe_oid(oid)
        key, self._attr_translation_placeholders = hub.naming(oid, "gain")
        self._attr_translation_key = f"{key}{suffix}"
        self._attr_native_min_value, self._attr_native_max_value = GAIN_RANGES[category]
        self._attr_entity_registry_enabled_default = (
            category in ENABLED_BY_DEFAULT and hub.channel_used(oid)
        )
        self._attr_mode = mode
        self._attr_extra_state_attributes = {"oid": oid}

    @property
    def native_value(self) -> float | None:
        """Return the gain in dB."""
        return cast(float | None, self._value)

    async def async_set_native_value(self, value: float) -> None:
        """Set the gain."""
        await self.hub.async_call(self.hub.client.set_gain, self._oid, value)


class ExtronGroupNumber(ExtronDMPEntity, NumberEntity):
    """Gain group master."""

    _attr_native_step = 0.1
    _attr_native_unit_of_measurement = "dB"
    _attr_entity_registry_enabled_default = False

    def __init__(
        self, hub: ExtronDMPHub, group: int, mode: NumberMode, entry_field: bool = False
    ) -> None:
        """Initialize (entry_field: the separate dB entry next to the slider)."""
        suffix = BOX_SUFFIX if entry_field else ""
        super().__init__(hub, f"GRP{group}", f"group_{group}{suffix}")
        self._group = group
        self._attr_translation_key = f"group_gain{suffix}"
        self._attr_translation_placeholders = {"group": str(group)}
        self._attr_native_min_value, self._attr_native_max_value = GROUP_GAIN_RANGE
        self._attr_mode = mode

    @property
    def native_value(self) -> float | None:
        """Return the group level in dB."""
        value = self._value
        return None if value is None else value / 10

    async def async_set_native_value(self, value: float) -> None:
        """Set the group level."""
        await self.hub.async_call(
            self.hub.client.set_group, self._group, round(value * 10)
        )


class ExtronPairGainNumber(ExtronDMPEntity, NumberEntity):
    """Stereo-linked gain of a left/right pair; keeps the balance between them."""

    _attr_native_step = 0.1
    _attr_native_unit_of_measurement = "dB"

    def __init__(
        self, hub: ExtronDMPHub, pair: StereoPair, mode: NumberMode, entry_field: bool
    ) -> None:
        """Initialize (entry_field: the separate dB entry next to the slider)."""
        suffix = BOX_SUFFIX if entry_field else ""
        left, right = pair.oids
        super().__init__(
            hub, [f"G{left}", f"G{right}"], f"pair_{pair.unique_suffix}_gain{suffix}"
        )
        self._oids = pair.oids
        self._attr_translation_key = f"{pair.kind}_pair_gain{suffix}"
        self._attr_translation_placeholders = {"name": pair.name}
        category, _ = describe_oid(left)
        self._attr_native_min_value, self._attr_native_max_value = GAIN_RANGES[category]
        self._attr_mode = mode

    @property
    def native_value(self) -> float | None:
        """Return the average of left and right."""
        # only asked while available, i.e. when both values are known
        left, right = cast(list[float], self._values())
        return round((left + right) / 2, 1)

    @property
    def extra_state_attributes(self) -> dict[str, float | None]:
        """Balance: right minus left, in dB."""
        left, right = self._values()
        balance = None if left is None or right is None else round(right - left, 1)
        return {"balance": balance}

    async def async_set_native_value(self, value: float) -> None:
        """Move left and right together."""
        await self.hub.async_set_linked_gain(self._oids, value)
