"""Target temperature number entities for napoleon_home."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from custom_components.napoleon_home.entity import NapoleonHomeEntity
from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberEntityDescription, NumberMode
from homeassistant.const import UnitOfTemperature

if TYPE_CHECKING:
    from custom_components.napoleon_home.coordinator import NapoleonHomeDataUpdateCoordinator
    from custom_components.napoleon_home.device_profiles import DeviceProfile


@dataclass(frozen=True, kw_only=True)
class NapoleonHomeTargetTempNumberEntityDescription(NumberEntityDescription):
    """Entity description for a Napoleon Home target temperature number.

    Attributes:
        probe_id: Probe channel ID, matching a ``ProbeChannel.id`` on the
            active DeviceProfile.

    """

    probe_id: int = 0


def build_entity_descriptions(profile: DeviceProfile) -> tuple[NapoleonHomeTargetTempNumberEntityDescription, ...]:
    """Build one target-temperature number description per settable probe channel on ``profile``."""
    return tuple(
        NapoleonHomeTargetTempNumberEntityDescription(
            key="grill_target" if probe.is_grill_channel else f"probe_{probe.id}_target",
            translation_key="grill_target" if probe.is_grill_channel else f"probe_{probe.id}_target",
            mode=NumberMode.BOX,
            device_class=NumberDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            native_min_value=40.0,
            native_max_value=380.0,
            native_step=1.0,
            probe_id=probe.id,
        )
        for probe in profile.probes
        if probe.target is not None
    )


class NapoleonHomeTargetTempNumber(NumberEntity, NapoleonHomeEntity):
    """Number entity for setting a target temperature on a Napoleon Home probe.

    The grill takes targets in Celsius whatever unit it displays, so Home
    Assistant converts them to the user's preferred unit.

    """

    entity_description: NapoleonHomeTargetTempNumberEntityDescription

    def __init__(
        self,
        coordinator: NapoleonHomeDataUpdateCoordinator,
        entity_description: NapoleonHomeTargetTempNumberEntityDescription,
    ) -> None:
        """Initialise the target temperature number."""
        super().__init__(coordinator, entity_description)

    @property
    def _channel_always_available(self) -> bool:
        """Return True if this channel has no connected-state bit (e.g. the grill's own probe slot)."""
        channel = next(p for p in self.coordinator.profile.probes if p.id == self.entity_description.probe_id)
        return channel.connected_bit is None

    @property
    def native_value(self) -> float | None:
        """Return the target temperature, or None if no target is set or known."""
        return self.coordinator.data.target_temps.get(self.entity_description.probe_id)

    @property
    def available(self) -> bool:
        """Return availability for probe targets and always-on target channels.

        Removable probe targets are unavailable when physically unplugged.
        Channels with no connected-state bit (e.g. Prestige's probe slot 4)
        remain available whenever BLE is authenticated.

        """
        if self._channel_always_available:
            return self.coordinator.authenticated
        return self.coordinator.authenticated and self.coordinator.data.probe_connected(
            self.entity_description.probe_id
        )

    @property
    def icon(self) -> str:
        """Return icon for probe and always-on target channels."""
        if self._channel_always_available:
            return "mdi:thermometer"
        return "mdi:thermometer-probe" if self.available else "mdi:thermometer-probe-off"

    async def async_set_native_value(self, value: float) -> None:
        """Set the target temperature for this probe on the grill."""
        channel = next(p for p in self.coordinator.profile.probes if p.id == self.entity_description.probe_id)
        await self.coordinator.async_set_target(channel, value)
