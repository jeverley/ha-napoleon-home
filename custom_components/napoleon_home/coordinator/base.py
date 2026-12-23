"""
Core BLE coordinator for napoleon_home.

This module manages the persistent Bluetooth LE connection to the Napoleon Prestige
grill. BLE connection lifecycle logic lives in ``listeners.py`` (mixed in via
``NapoleonHomeBLEMixin``). This module handles coordinator setup, data polling,
and clean shutdown.

For more information on coordinators:
https://developers.home-assistant.io/docs/integration_fetching_data#coordinated-single-api-poll-for-data-for-all-entities
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from custom_components.napoleon_home.config_flow_handler.schemas import CONF_POLL_INTERVAL
from custom_components.napoleon_home.const import (
    CONF_BT_MAC,
    CONF_DEVICES,
    CONF_DTYPE,
    CONF_FUEL_TYPE,
    CONF_LOCAL_KEY,
    CONF_MODEL,
    DOMAIN,
    LOGGER,
    POLL_INTERVAL_S,
)
from custom_components.napoleon_home.coordinator.listeners import NapoleonHomeBLEMixin
from custom_components.napoleon_home.data import NapoleonHomeGrillState
from custom_components.napoleon_home.device_profiles import PRESTIGE_PROFILE, FuelType, GasModel, get_profile_by_key
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

if TYPE_CHECKING:
    from custom_components.napoleon_home.data import NapoleonHomeConfigEntry
    from custom_components.napoleon_home.device_profiles import DeviceProfile


class NapoleonHomeDataUpdateCoordinator(DataUpdateCoordinator[NapoleonHomeGrillState], NapoleonHomeBLEMixin):
    """
    BLE coordinator for the Napoleon Prestige grill.

    Inherits BLE connection lifecycle from ``NapoleonHomeBLEMixin`` (listeners.py)
    and HA coordinator machinery from ``DataUpdateCoordinator``.

    Responsibilities of this class:
        - Coordinator setup and initial state (``_async_setup``).
        - Periodic property polling when authenticated (``_async_update_data``).
        - Clean shutdown of BLE state and coordinator resources (``async_shutdown``).

    For more information on the BLE protocol:
    See _handover/CLAUDE.md — Protocol section.

    Attributes:
        config_entry: The hub config entry for this integration instance.

    """

    config_entry: NapoleonHomeConfigEntry

    def __init__(
        self,
        hass: Any,
        config_entry: NapoleonHomeConfigEntry,
        dsn: str,
    ) -> None:
        """
        Initialise the coordinator.

        Args:
            hass: The Home Assistant instance.
            config_entry: The hub config entry (provides poll interval from options
                and the background task helper).
            dsn: The device DSN used as the key in ``entry.data[CONF_DEVICES]``.

        """
        self._poll_interval: int = config_entry.options.get(CONF_POLL_INTERVAL, POLL_INTERVAL_S)
        self._dsn = dsn
        device_data = config_entry.data[CONF_DEVICES][dsn]
        mac = device_data[CONF_BT_MAC]
        # Detection happens once at config-flow time and is trusted thereafter;
        # the coordinator does not re-run detection heuristics. Missing CONF_MODEL
        # (pre-migration entries) defaults to Prestige — the only model that could
        # have been configured before this field existed.
        self._profile: DeviceProfile = get_profile_by_key(device_data.get(CONF_MODEL, PRESTIGE_PROFILE.key))
        super().__init__(
            hass,
            LOGGER,
            name=f"{DOMAIN}_{dsn}",
            update_interval=None,
        )
        self.config_entry = config_entry
        self._device_mac = mac
        self._init_ble(mac, device_data[CONF_LOCAL_KEY])

    @property
    def device_data(self) -> dict[str, Any]:
        """Return the device dict from entry.data for this coordinator's grill."""
        return self.config_entry.data[CONF_DEVICES][self._dsn]

    @property
    def dsn(self) -> str:
        """Return the DSN for this grill."""
        return self._dsn

    @property
    def profile(self) -> DeviceProfile:
        """Return the DeviceProfile resolved for this grill at config-flow time."""
        return self._profile

    @property
    def fuel_type(self) -> FuelType | None:
        """Return the fuel type, preferring the user's choice over DTYPE.

        Some grills refuse to report DTYPE over Bluetooth, so it may only be
        known from the cloud or from the user.
        """
        if override := self.device_data.get(CONF_FUEL_TYPE):
            return FuelType(override)
        gas_model = self._gas_model(self.data.dtype)
        return gas_model.fuel_type if gas_model else None

    @property
    def has_gas_tank(self) -> bool:
        """Return whether to offer tank entities.

        An unknown fuel type counts as propane, so nobody loses entities just
        because their grill won't report it.
        """
        return self.profile.capabilities.has_gas_tank and self.fuel_type is not FuelType.NATURAL_GAS

    def _gas_model(self, dtype: int | None) -> GasModel | None:
        """Return what a DTYPE value means on this model, or None if unknown."""
        return None if dtype is None else self.profile.gas_models.get(dtype)

    def _store_reported_dtype(self) -> None:
        """
        Remember a DTYPE the grill reported itself.

        Tank entities are decided when the entry loads, before the grill connects.
        Saving a new value also reloads the entry, so they are decided again.
        """
        dtype = self.data.dtype
        if self._gas_model(dtype) is None or dtype == self.device_data.get(CONF_DTYPE):
            return
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={
                **self.config_entry.data,
                CONF_DEVICES: {
                    **self.config_entry.data[CONF_DEVICES],
                    self._dsn: {**self.device_data, CONF_DTYPE: dtype},
                },
            },
        )

    @property
    def model_name(self) -> str:
        """Return the model name, with the grill size when DTYPE is known."""
        gas_model = self._gas_model(self.device_data.get(CONF_DTYPE))
        return f"{self.profile.display_name} {gas_model.size}" if gas_model else self.profile.display_name

    @property
    def mac(self) -> str:
        """Return the BLE MAC address (lower-case) for this grill."""
        return self._device_mac

    async def _async_setup(self) -> None:
        """
        Set up the coordinator before the first data refresh.

        Initialises an empty grill state, then registers the BLE advertisement
        callback to connect when the grill powers on or is already advertising.

        This method is called automatically by Home Assistant during
        ``async_config_entry_first_refresh``.
        """
        self.data = NapoleonHomeGrillState(dtype=self.device_data.get(CONF_DTYPE))
        self._register_bt_callback()
        LOGGER.debug("Coordinator setup complete for Napoleon Home %s", self._device_mac)

    async def _async_update_data(self) -> NapoleonHomeGrillState:
        """
        Poll all Ayla properties via ``Gpr`` if the session is authenticated.

        When the grill is offline or authentication has not yet completed, the
        method returns the existing state without raising an error. Temperatures
        and state-change events are also propagated immediately via
        ``async_update_listeners`` from the notification callback, so entities
        update as soon as the grill pushes a value rather than waiting for this
        cycle.

        Returns:
            The current ``NapoleonHomeGrillState`` snapshot.

        Raises:
            UpdateFailed: If a BLE write error occurs during polling.

        """
        if not self.authenticated:
            return self.data
        try:
            await self._poll_properties()
        except Exception as exception:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_failed",
            ) from exception
        return self.data

    async def async_shutdown(self) -> None:
        """
        Shut down the coordinator cleanly.

        Tears down BLE state (cancels advertisement callback, disconnects client)
        then delegates to the DataUpdateCoordinator base class.
        """
        await self._shutdown_ble()
        await super().async_shutdown()
