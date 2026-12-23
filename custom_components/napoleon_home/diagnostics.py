"""Diagnostics support for napoleon_home."""

from __future__ import annotations

from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from homeassistant.const import CONF_USERNAME
from homeassistant.helpers.redact import async_redact_data

from .const import CONF_ACCESS_TOKEN, CONF_BT_MAC, CONF_DEVICES, CONF_LOCAL_KEY, CONF_REFRESH_TOKEN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .data import NapoleonHomeConfigEntry

TO_REDACT: set[str] = {CONF_ACCESS_TOKEN, CONF_BT_MAC, CONF_LOCAL_KEY, CONF_REFRESH_TOKEN, CONF_USERNAME}


async def async_get_config_entry_diagnostics(
    _hass: HomeAssistant,
    entry: NapoleonHomeConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    # Grills are numbered because entry data and runtime data are keyed by serial number.
    grills: dict[str, Any] = {}
    for number, coordinator in enumerate(entry.runtime_data.values(), start=1):
        grills[f"grill_{number}"] = {
            "device": async_redact_data(coordinator.device_data, TO_REDACT),
            "coordinator": {
                "connected": coordinator.connected,
                "authenticated": coordinator.authenticated,
                "last_update_success": coordinator.last_update_success,
                "update_interval": str(coordinator.update_interval),
                "last_exception": str(coordinator.last_exception) if coordinator.last_exception else None,
            },
            "grill_state": asdict(coordinator.data) if coordinator.data else None,
        }

    return {
        "entry": {
            "data": async_redact_data(
                {key: value for key, value in entry.data.items() if key != CONF_DEVICES}, TO_REDACT
            ),
            "options": dict(entry.options),
        },
        "grills": grills,
    }
