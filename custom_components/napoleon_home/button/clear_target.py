"""Clear temperature target buttons for napoleon_home."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from custom_components.napoleon_home.entity import NapoleonHomeEntity
from homeassistant.components.button import ButtonEntity, ButtonEntityDescription

if TYPE_CHECKING:
    from custom_components.napoleon_home.coordinator import NapoleonHomeDataUpdateCoordinator
    from custom_components.napoleon_home.device_profiles import DeviceProfile, ProbeChannel


@dataclass(frozen=True, kw_only=True)
class NapoleonHomeClearTargetButtonEntityDescription(ButtonEntityDescription):
    """Entity description for a clear target button.

    Attributes:
        channel: The probe channel whose target this button clears.

    """

    channel: ProbeChannel


def build_entity_descriptions(profile: DeviceProfile) -> tuple[NapoleonHomeClearTargetButtonEntityDescription, ...]:
    """Build one clear target button description per settable probe channel on ``profile``."""
    return tuple(
        NapoleonHomeClearTargetButtonEntityDescription(
            key="clear_grill_target" if probe.is_grill_channel else f"clear_probe_{probe.id}_target",
            translation_key="clear_grill_target" if probe.is_grill_channel else f"clear_probe_{probe.id}_target",
            icon="mdi:target-off",
            channel=probe,
        )
        for probe in profile.probes
        if probe.target is not None
    )


class NapoleonHomeClearTargetButton(ButtonEntity, NapoleonHomeEntity):
    """Button that clears one probe's temperature target."""

    entity_description: NapoleonHomeClearTargetButtonEntityDescription

    def __init__(
        self,
        coordinator: NapoleonHomeDataUpdateCoordinator,
        entity_description: NapoleonHomeClearTargetButtonEntityDescription,
    ) -> None:
        """Initialise the clear target button."""
        super().__init__(coordinator, entity_description)

    async def async_press(self) -> None:
        """Clear the target without affecting the rest of the grill."""
        await self.coordinator.async_set_target(self.entity_description.channel, None)
