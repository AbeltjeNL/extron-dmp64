"""Media players: one per listening zone (stereo pair or single output)."""

from homeassistant.components.media_player import (
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import GAIN_RANGES, VOLUME_FLOOR_DB, VOLUME_STEP, describe_oid
from .entity import ExtronDMPEntity
from .hub import ExtronDMPConfigEntry, ExtronDMPHub

PARALLEL_UPDATES = 1


def db_to_volume(db: float) -> float:
    """Map dB (VOLUME_FLOOR_DB..0) linearly to 0..1."""
    return round(min(1.0, max(0.0, (db - VOLUME_FLOOR_DB) / -VOLUME_FLOOR_DB)), 3)


def volume_to_db(volume: float, floor: float) -> float:
    """Map 0..1 to dB; 0 means the bottom of the output range (silent)."""
    if volume <= 0:
        return floor
    return round(VOLUME_FLOOR_DB + volume * -VOLUME_FLOOR_DB, 1)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ExtronDMPConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up one media player per output zone."""
    hub = entry.runtime_data
    if hub.media_players:
        async_add_entities(
            ExtronZoneMediaPlayer(hub, zone_id, name, oids)
            for zone_id, name, oids in hub.output_zones()
        )


class ExtronZoneMediaPlayer(ExtronDMPEntity, MediaPlayerEntity):
    """Volume and mute of an output zone, for volume cards and voice control."""

    _attr_device_class = MediaPlayerDeviceClass.SPEAKER
    _attr_supported_features = (
        MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.VOLUME_MUTE
        | MediaPlayerEntityFeature.VOLUME_STEP
    )
    _attr_volume_step = VOLUME_STEP
    _attr_state = MediaPlayerState.ON

    def __init__(
        self,
        hub: ExtronDMPHub,
        zone_id: str,
        name: str | None,
        oids: tuple[int, ...],
    ) -> None:
        """Initialize."""
        keys = [f"G{oid}" for oid in oids]
        self._mutes = tuple(oid for oid in oids if oid in hub.discovery.mutes)
        if not self._mutes:  # nothing to mute on this unit
            self._attr_supported_features &= ~MediaPlayerEntityFeature.VOLUME_MUTE
        keys += [f"M{oid}" for oid in self._mutes]
        super().__init__(hub, keys, zone_id)
        self._oids = oids
        if name:
            self._attr_translation_key = "zone_named"
            self._attr_translation_placeholders = {"name": name}
        else:
            self._attr_translation_key = "zone"
            self._attr_translation_placeholders = {"channel": zone_id.split("_")[1]}
        self._floor = GAIN_RANGES[describe_oid(oids[0])[0]][0]

    @property
    def _gains(self) -> list[float]:
        values = self.hub.client.values
        return [values[f"G{oid}"] for oid in self._oids if f"G{oid}" in values]

    @property
    def volume_level(self) -> float | None:
        """Average level of the zone as 0..1."""
        gains = self._gains
        return db_to_volume(sum(gains) / len(gains)) if gains else None

    @property
    def is_volume_muted(self) -> bool | None:
        """True when every output of the zone is muted."""
        if not self._mutes:
            return None
        values = self.hub.client.values
        return all(values.get(f"M{oid}", False) for oid in self._mutes)

    @property
    def extra_state_attributes(self) -> dict[str, float | None]:
        """The real level in dB next to the 0..1 volume."""
        gains = self._gains
        return {"level_db": round(sum(gains) / len(gains), 1) if gains else None}

    async def async_set_volume_level(self, volume: float) -> None:
        """Set the zone level (keeps the balance of a stereo pair)."""
        await self.hub.async_set_linked_gain(
            self._oids, volume_to_db(volume, self._floor)
        )

    async def async_mute_volume(self, mute: bool) -> None:
        """Mute or unmute the zone."""
        await self.hub.async_set_linked_mute(self._mutes, mute)
