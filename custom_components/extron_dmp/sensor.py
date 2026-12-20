"""Sensors for Extron DMP."""

from collections.abc import Callable
from typing import Any, cast

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    EntityCategory,
    UnitOfElectricPotential,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .client import SUPPLY_RAILS
from .entity import ExtronDMPEntity
from .hub import ExtronDMPConfigEntry, ExtronDMPHub

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ExtronDMPConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up sensors."""
    hub = entry.runtime_data
    info = hub.client.info
    entities: list[SensorEntity] = [
        ExtronInfoSensor(hub, "firmware", lambda: info.firmware),
        ExtronInfoSensor(hub, "part_number", lambda: info.part_number),
        ExtronInfoSensor(hub, "model", lambda: info.model),
    ]
    if hub.discovery.status:
        entities.append(ExtronTemperatureSensor(hub))
        entities += [ExtronSupplySensor(hub, key) for key, _, _ in SUPPLY_RAILS]
    if hub.meters_enabled:  # the cache may list meters from an earlier start
        entities += [ExtronMeterSensor(hub, oid) for oid in hub.discovery.meters]
    async_add_entities(entities)


class ExtronInfoSensor(ExtronDMPEntity, SensorEntity):
    """Static device information."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, hub: ExtronDMPHub, key: str, getter: Callable[[], str | None]
    ) -> None:
        """Initialize."""
        super().__init__(hub, None, key)
        self._attr_translation_key = key
        self._getter = getter

    @property
    def native_value(self) -> str | None:
        """Return the value."""
        return self._getter()


class ExtronTemperatureSensor(ExtronDMPEntity, SensorEntity):
    """Internal temperature."""

    _attr_translation_key = "temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub: ExtronDMPHub) -> None:
        """Initialize."""
        super().__init__(hub, "temperature", "temperature")

    @property
    def native_value(self) -> float | None:
        """Return the temperature."""
        return cast(float | None, self._value)


class ExtronSupplySensor(ExtronDMPEntity, SensorEntity):
    """Power supply rail voltage."""

    _attr_device_class = SensorDeviceClass.VOLTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfElectricPotential.VOLT
    _attr_suggested_display_precision = 2
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub: ExtronDMPHub, key: str) -> None:
        """Initialize."""
        super().__init__(hub, key, key)
        self._attr_translation_key = key

    @property
    def native_value(self) -> float | None:
        """Return the voltage."""
        return cast(float | None, self._value)


class ExtronMeterSensor(ExtronDMPEntity, SensorEntity):
    """Signal level meter (experimental, raw value from the unit)."""

    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, hub: ExtronDMPHub, oid: int) -> None:
        """Initialize."""
        super().__init__(hub, f"V{oid}", f"meter_{oid}")
        self._attr_translation_key, self._attr_translation_placeholders = hub.naming(
            oid, "meter"
        )
        self._oid = oid
        self._attr_entity_registry_enabled_default = hub.channel_used(oid)

    @property
    def native_value(self) -> int | None:
        """Return the meter value (last field of the reply)."""
        value = cast(tuple[int, int] | None, self._value)
        return None if value is None else value[1]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose both raw fields so changes can be spotted."""
        value = cast(tuple[int, int] | None, self._value)
        return {
            "oid": self._oid,
            "raw_first_field": None if value is None else value[0],
            "raw_last_field": None if value is None else value[1],
        }
