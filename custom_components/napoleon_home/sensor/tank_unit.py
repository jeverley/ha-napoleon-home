"""Tank unit sensor for napoleon_home."""

from __future__ import annotations

from typing import TYPE_CHECKING

from custom_components.napoleon_home.entity import NapoleonHomeEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription
from homeassistant.const import EntityCategory

if TYPE_CHECKING:
    from custom_components.napoleon_home.coordinator import NapoleonHomeDataUpdateCoordinator

_OPTIONS: dict[int, str] = {0: "kg", 1: "lbs"}


def build_entity_descriptions() -> tuple[SensorEntityDescription, ...]:
    """Build the tank unit sensor description."""
    return (
        SensorEntityDescription(
            key="tank_unit",
            translation_key="tank_unit",
            device_class=SensorDeviceClass.ENUM,
            options=list(_OPTIONS.values()),
            entity_category=EntityCategory.DIAGNOSTIC,
            icon="mdi:propane-tank",
        ),
    )


class NapoleonHomeTankUnitSensor(SensorEntity, NapoleonHomeEntity):
    """Sensor reporting the tank weight unit chosen on the grill.

    Read-only because the app changes this setting through the cloud, never over
    Bluetooth.
    """

    def __init__(
        self,
        coordinator: NapoleonHomeDataUpdateCoordinator,
        entity_description: SensorEntityDescription,
    ) -> None:
        """Initialise the tank unit sensor."""
        super().__init__(coordinator, entity_description)

    @property
    def native_value(self) -> str | None:
        """Return the unit, or None until the grill reports it."""
        unit = self.coordinator.data.gs_unt
        return _OPTIONS.get(unit) if unit is not None else None
