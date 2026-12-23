"""BLE session errors for napoleon_home."""

from __future__ import annotations

from homeassistant.exceptions import HomeAssistantError


class NapoleonHomeNotProvisionedError(HomeAssistantError):
    """Raised when the grill has not been provisioned via the Napoleon app (s:6)."""


class NapoleonHomeAlreadyBondedError(HomeAssistantError):
    """Raised when the grill refuses writes with ATT 0x05 — bonded to another device."""


class NapoleonHomeWriteRejectedError(HomeAssistantError):
    """Raised when the grill answers a property write with an error status."""

    def __init__(self, status: int | None) -> None:
        """Store the Ayla status code the grill returned."""
        super().__init__(f"grill refused the write (s:{status})")
        self.status = status


class NapoleonHomeDisconnectedError(HomeAssistantError):
    """Raised when the grill disconnects before it answers a property write."""
