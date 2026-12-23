"""Clear temperature target buttons for napoleon_home."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from custom_components.napoleon_home.const import PROBE_DISCONNECTED, PROP_TGT_TEMPS, PROP_TYPE_STRING
from custom_components.napoleon_home.entity import NapoleonHomeEntity
from homeassistant.components.button import ButtonEntity, ButtonEntityDescription

if TYPE_CHECKING:
    from custom_components.napoleon_home.coordinator import NapoleonHomeDataUpdateCoordinator


@dataclass(frozen=True, kw_only=True)
class ClearTargetDescription(ButtonEntityDescription):
    """Description for an individual target cancellation button."""

    probe: int


ENTITY_DESCRIPTIONS = tuple(
    ClearTargetDescription(
        key="clear_grill_target" if probe == 4 else f"clear_probe_{probe}_target",
        translation_key="clear_grill_target" if probe == 4 else f"clear_probe_{probe}_target",
        icon="mdi:target-off",
        probe=probe,
    )
    for probe in range(1, 5)
)


class NapoleonHomeClearTargetButton(ButtonEntity, NapoleonHomeEntity):
    """Cancel an individual temperature target."""

    entity_description: ClearTargetDescription

    def __init__(
        self,
        coordinator: NapoleonHomeDataUpdateCoordinator,
        entity_description: ClearTargetDescription,
    ) -> None:
        """Initialise the target cancellation button."""
        super().__init__(coordinator, entity_description)

    @property
    def available(self) -> bool:
        """Return whether the grill is authenticated."""
        return self.coordinator.authenticated

    async def async_press(self) -> None:
        """Clear the selected target without powering off the grill."""
        prop = PROP_TGT_TEMPS[self.entity_description.probe - 1]
        await self.coordinator.async_set_property(
            prop, PROP_TYPE_STRING, json.dumps({"ptr": [int(PROBE_DISCONNECTED)]})
        )
