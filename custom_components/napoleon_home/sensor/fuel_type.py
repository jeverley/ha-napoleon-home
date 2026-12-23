"""Fuel type sensor for napoleon_home."""

from __future__ import annotations

from typing import TYPE_CHECKING

from custom_components.napoleon_home.device_profiles import FuelType
from custom_components.napoleon_home.entity import NapoleonHomeEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription
from homeassistant.const import EntityCategory

if TYPE_CHECKING:
    from custom_components.napoleon_home.coordinator import NapoleonHomeDataUpdateCoordinator
    from custom_components.napoleon_home.device_profiles import DeviceProfile

_OPTIONS: list[str] = [fuel_type.value for fuel_type in FuelType]


def build_entity_descriptions(profile: DeviceProfile) -> tuple[SensorEntityDescription, ...]:
    """Build the fuel type sensor description, or none for models with no fuel-type concept."""
    if not profile.capabilities.has_gas_tank:
        return ()
    return (
        SensorEntityDescription(
            key="fuel_type",
            translation_key="fuel_type",
            device_class=SensorDeviceClass.ENUM,
            options=_OPTIONS,
            entity_category=EntityCategory.DIAGNOSTIC,
            icon="mdi:gas-cylinder",
        ),
    )


class NapoleonHomeFuelTypeSensor(SensorEntity, NapoleonHomeEntity):
    """Sensor reporting whether the grill is factory-set for propane or natural gas.

    Comes from the user's choice in the options, or else from DTYPE as reported by
    the grill or the cloud.
    """

    def __init__(
        self,
        coordinator: NapoleonHomeDataUpdateCoordinator,
        entity_description: SensorEntityDescription,
    ) -> None:
        """Initialise the fuel type sensor."""
        super().__init__(coordinator, entity_description)

    @property
    def available(self) -> bool:
        """Stay available while the grill is off, as the fuel type doesn't change."""
        return super().available or self.coordinator.fuel_type is not None

    @property
    def native_value(self) -> str | None:
        """Return the fuel type, or None if it is not known."""
        return self.coordinator.fuel_type
