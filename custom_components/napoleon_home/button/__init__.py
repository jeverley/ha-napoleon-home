"""Button platform for napoleon_home."""

from __future__ import annotations

from typing import TYPE_CHECKING

from custom_components.napoleon_home.const import PARALLEL_UPDATES as PARALLEL_UPDATES

from .clear_target import NapoleonHomeClearTargetButton, build_entity_descriptions as build_clear_target_descriptions
from .power_off import ENTITY_DESCRIPTIONS, NapoleonHomePowerOffButton

if TYPE_CHECKING:
    from custom_components.napoleon_home.data import NapoleonHomeConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NapoleonHomeConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the button platform."""
    for coordinator in entry.runtime_data.values():
        async_add_entities(
            (
                NapoleonHomePowerOffButton(
                    coordinator=coordinator,
                    entity_description=entity_description,
                )
                for entity_description in ENTITY_DESCRIPTIONS
            ),
        )
        async_add_entities(
            (
                NapoleonHomeClearTargetButton(
                    coordinator=coordinator,
                    entity_description=entity_description,
                )
                for entity_description in build_clear_target_descriptions(coordinator.profile)
            ),
        )
