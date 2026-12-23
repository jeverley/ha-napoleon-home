"""Finds which nearby Bluetooth device is a given grill, shared by setup and the options menu."""

from __future__ import annotations

from typing import TYPE_CHECKING

from bleak.exc import BleakError
from bleak_retry_connector import BleakNotFoundError

from custom_components.napoleon_home.bluetooth import (
    NapoleonHomeAlreadyBondedError,
    NapoleonHomeBLESession,
    NapoleonHomeNotProvisionedError,
)
from custom_components.napoleon_home.const import CONF_BT_MAC, CONF_DEVICES, DOMAIN, LOGGER
from custom_components.napoleon_home.device_profiles import DEVICE_BLE_NAME_PREFIXES
from homeassistant.components.bluetooth import async_ble_device_from_address, async_discovered_service_info
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError

if TYPE_CHECKING:
    from collections.abc import Collection

    from homeassistant.core import HomeAssistant


class NapoleonHomeMacAddressRequiredError(HomeAssistantError):
    """Raised when the flow cannot resolve a grill BLE MAC address."""


class NapoleonHomeBLEConnectionError(HomeAssistantError):
    """Raised when BLE authentication fails due to a connection error (e.g. timeout)."""


def mac_variant_candidates(mac: str) -> list[str]:
    """Return ordered MAC candidates including small last-byte offset variants."""
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(value: str) -> None:
        normalised = value.strip().upper()
        if not normalised or normalised in seen:
            return
        seen.add(normalised)
        candidates.append(normalised)

    _add(mac)

    parts = mac.strip().upper().split(":")
    if len(parts) != 6:
        return candidates

    try:
        values = [int(part, 16) for part in parts]
    except ValueError:
        return candidates

    # Ayla metadata can report a sibling interface MAC (for example Wi-Fi)
    # that differs by a small last-byte offset from BLE.
    original = values[5]
    for delta in (1, 2, 3, -1, -2, -3):
        values[5] = (original + delta) % 256
        _add(":".join(f"{value:02X}" for value in values))

    return candidates


def _nearby_candidates(hass: HomeAssistant, mac: str, device_name: str) -> list[str]:
    """
    Return the addresses worth trying, most likely first.

    Leaves out grills that are already set up, because connecting to one would
    interrupt the connection Home Assistant has to it.
    """
    configured = {
        device.get(CONF_BT_MAC, "").upper()
        for entry in hass.config_entries.async_entries(DOMAIN)
        for device in entry.data.get(CONF_DEVICES, {}).values()
    }
    target_name = device_name.strip().casefold()
    same_name: list[str] = []
    prestige_like: list[str] = []
    for service_info in async_discovered_service_info(hass, connectable=True):
        name = (service_info.name or "").strip()
        if target_name and name.casefold() == target_name:
            same_name.append(service_info.address.upper())
        elif name.startswith(DEVICE_BLE_NAME_PREFIXES):
            prestige_like.append(service_info.address.upper())
    return [
        address
        for address in dict.fromkeys([*mac_variant_candidates(mac), *same_name, *prestige_like])
        if address not in configured and async_ble_device_from_address(hass, address, connectable=True) is not None
    ]


async def _async_authenticate(
    hass: HomeAssistant, address: str, local_key: str, *, forget_refused_pairing: bool
) -> None:
    """Log in to a grill, pairing again once if it refuses a saved pairing."""
    ble_device = async_ble_device_from_address(hass, address, connectable=True)
    if ble_device is None:
        raise BleakNotFoundError(address)
    session = NapoleonHomeBLESession(address, forget_refused_pairing=forget_refused_pairing)
    try:
        async with session:
            await session.connect(ble_device)
            await session.authenticate(local_key)
    except NapoleonHomeAlreadyBondedError as refused:
        if not session.pairing_forgotten:
            raise
        try:
            await _async_authenticate(hass, address, local_key, forget_refused_pairing=False)
        except BleakError, TimeoutError:
            # The adapter may not have found the grill again yet, so the refusal is
            # still the most useful thing to report.
            raise refused from None


async def async_find_grill(
    hass: HomeAssistant, mac: str, device_name: str, local_key: str, *, own: Collection[str]
) -> str:
    """
    Return the address of the nearby grill that accepts a local key.

    Args:
        hass: The Home Assistant instance.
        mac: The address the grill is expected to have.
        device_name: The grill's name in the Napoleon account.
        local_key: The grill's local key.
        own: Addresses known to belong to the grill. Any other candidate may be
            a neighbour's, so its state says nothing about this grill.

    Raises:
        NapoleonHomeMacAddressRequiredError: No candidate is nearby.
        NapoleonHomeAlreadyBondedError: The grill is paired with another device.
        NapoleonHomeNotProvisionedError: The grill is not registered in the app.
        NapoleonHomeBLEConnectionError: A connection failed and no grill accepted the key.
        ConfigEntryAuthFailed: Every candidate rejected the key.

    """
    candidates = _nearby_candidates(hass, mac, device_name)
    if not candidates:
        msg = f"Napoleon Home {mac}: grill not discoverable, ensure it is powered on"
        raise NapoleonHomeMacAddressRequiredError(msg)

    rejected: ConfigEntryAuthFailed | None = None
    failed = False
    for candidate in candidates:
        try:
            await _async_authenticate(hass, candidate, local_key, forget_refused_pairing=candidate in own)
        except (NapoleonHomeAlreadyBondedError, NapoleonHomeNotProvisionedError) as err:
            if candidate in own:
                raise
            LOGGER.debug("Napoleon Home %s: skipping another grill: %s", candidate, err)
        except ConfigEntryAuthFailed as err:
            LOGGER.debug("Napoleon Home %s: key rejected, trying next candidate", candidate)
            rejected = err
        except Exception as err:  # noqa: BLE001
            LOGGER.debug("Napoleon Home %s: connection failed, trying next candidate: %s", candidate, err)
            failed = True
        else:
            return candidate

    if rejected is not None and not failed:
        raise rejected
    msg = f"Napoleon Home {mac}: BLE connection failed during authentication"
    raise NapoleonHomeBLEConnectionError(msg)
