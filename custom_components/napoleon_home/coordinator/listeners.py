"""
BLE connection lifecycle mixin for napoleon_home.

Separates the BLE connection management, authentication handshake, and GATT
notification handling from the DataUpdateCoordinator polling logic. Mixed into
``NapoleonHomeDataUpdateCoordinator`` in ``base.py``.

Protocol overview:
    - Advertisement callback reconnects the grill whenever it powers on.
    - ``_connect_and_run``: creates a ``NapoleonHomeBLESession``, connects,
      registers data handlers, and calls ``session.authenticate()``.
    - Data handlers ``_handle_gpr`` / ``_handle_odp`` / ``_handle_opr`` /
      ``_handle_ukn`` are registered on the session and called per opcode.
    - All writes go through ``_send_msg`` which delegates to the session.

For more information on the BLE protocol:
See _handover/CLAUDE.md — Protocol section.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakAbortedError,
    BleakConnectionError,
    BleakNotFoundError,
    BleakOutOfConnectionSlotsError,
)

from custom_components.napoleon_home.bluetooth import (
    NapoleonHomeAlreadyBondedError,
    NapoleonHomeBLESession,
    NapoleonHomeDisconnectedError,
    NapoleonHomeNotProvisionedError,
    NapoleonHomeWriteRejectedError,
)
from custom_components.napoleon_home.const import (
    CONF_DEVICES,
    DOMAIN,
    LOGGER,
    MAX_CONNECT_FAILURES,
    POLL_PROPERTY_DELAY_S,
    PROBE_DISCONNECTED,
    PROP_BSMODE,
    PROP_DTYPE,
    PROP_TYPE_BOOL,
    PROP_TYPE_STRING,
    RECONNECT_DELAY_S,
)
from custom_components.napoleon_home.data import format_target
from homeassistant.components.bluetooth import (
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_register_callback,
)
from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later

if TYPE_CHECKING:
    from custom_components.napoleon_home.data import NapoleonHomeConfigEntry, NapoleonHomeGrillState
    from custom_components.napoleon_home.device_profiles import DeviceProfile, ProbeChannel
    from homeassistant.core import HomeAssistant


# The grill is switched off, out of range or busy, which is normal and not a fault.
_UNREACHABLE_ERRORS = (
    BleakAbortedError,
    BleakConnectionError,
    BleakNotFoundError,
    BleakOutOfConnectionSlotsError,
    TimeoutError,
)


def _issue_id(prefix: str, mac: str) -> str:
    return f"{prefix}_{mac.replace(':', '_').lower()}"


class NapoleonHomeBLEMixin:
    """
    BLE connection lifecycle mixin for the Napoleon Prestige grill coordinator.

    Provides advertisement detection, BLE connection with retry, Ayla Local Control
    v2 HMAC authentication (via ``NapoleonHomeBLESession``), and notification routing.

    Requires the host class to provide:
        - ``self.hass`` (HomeAssistant)
        - ``self.config_entry`` (NapoleonHomeConfigEntry)
        - ``self.data`` (NapoleonHomeGrillState)
        - ``self.async_update_listeners()``

    Initialise BLE state by calling ``_init_ble(mac, local_key)`` from ``__init__``.

    """

    if TYPE_CHECKING:
        hass: HomeAssistant
        config_entry: NapoleonHomeConfigEntry
        data: NapoleonHomeGrillState
        update_interval: timedelta | None
        _poll_interval: int
        profile: DeviceProfile

        @property
        def dsn(self) -> str:  # noqa: D102
            ...

        def async_update_listeners(self) -> None:  # noqa: D102
            ...

        def _store_reported_dtype(self) -> None: ...

        async def async_refresh(self) -> None:  # noqa: D102
            ...

    def _init_ble(self, mac: str, local_key: str) -> None:
        """
        Initialise BLE connection state.

        Called from the coordinator ``__init__`` after the DataUpdateCoordinator
        base class is initialised.

        Args:
            mac: Bluetooth MAC address of the grill (e.g. ``"AA:BB:CC:DD:EE:FF"``).
            local_key: Base64-encoded BLE authentication key from the Ayla cloud.

        """
        self._mac = mac
        self._local_key = local_key
        self._session: NapoleonHomeBLESession | None = None
        self._authenticated: bool = False
        self._connecting: bool = False
        self._connect_failures: int = 0
        self._bt_cancel_callback: CALLBACK_TYPE | None = None
        self._retry_cancel: CALLBACK_TYPE | None = None
        self._stopping: bool = False
        self._circuit_open: bool = False
        self._pairing_retried: bool = False
        self._bsmode_desired: int = 1
        self._pushed: set[str] = set()

    # Connection state

    @property
    def connected(self) -> bool:
        """Return True if the BLE session is currently connected."""
        return self._session is not None and self._session.connected

    @property
    def authenticated(self) -> bool:
        """Return True if the grill session is fully authenticated."""
        return self.connected and self._authenticated

    # Advertisement → connection

    def _register_bt_callback(self) -> None:
        """
        Register an advertisement callback to reconnect when the grill powers on.

        Called after every disconnect (clean or error) so the coordinator
        reconnects automatically the next time an advertisement is seen.
        Cancels any existing callback first to ensure at most one is ever active.
        """
        self._cancel_bt_callbacks()
        LOGGER.debug("Napoleon Home %s: waiting for advertisement", self._mac)
        LOGGER.debug("Napoleon Home %s: setup_stage=bt_callback_registered scan_mode=active", self._mac)
        self._bt_cancel_callback = async_register_callback(
            self.hass,
            self._on_advertisement,
            {"address": self._mac, "connectable": True},
            BluetoothScanningMode.ACTIVE,
        )

    def _cancel_bt_callbacks(self) -> None:
        """Stop waiting for an advertisement or a retry."""
        if self._bt_cancel_callback is not None:
            self._bt_cancel_callback()
            self._bt_cancel_callback = None
        if self._retry_cancel is not None:
            self._retry_cancel()
            self._retry_cancel = None

    @callback
    def _schedule_retry(self) -> None:
        """
        Try again shortly after a failed connection.

        Home Assistant drops repeated advertisements, so waiting for one could
        leave a grill that is still switched on disconnected. Registering the
        callback replays the last advertisement while the grill is in range.
        """

        @callback
        def _retry(_now: datetime) -> None:
            self._retry_cancel = None
            self._register_bt_callback()

        self._cancel_bt_callbacks()
        self._retry_cancel = async_call_later(self.hass, RECONNECT_DELAY_S, _retry)

    @callback
    def _on_advertisement(
        self,
        service_info: BluetoothServiceInfoBleak,
        change: BluetoothChange,
    ) -> None:
        """
        Handle a new advertisement from the Napoleon grill.

        Cancels the advertisement callback immediately, then schedules the BLE
        connection task so the event loop is not blocked.

        Args:
            service_info: Bluetooth advertisement data including the BLE device.
            change: The type of advertisement change that fired this callback.

        """
        if self._stopping or self._circuit_open:
            return
        if self._connecting or self.connected:
            LOGGER.debug(
                "Napoleon Home %s: setup_stage=advertisement_ignored state=%s rssi=%s change=%s",
                self._mac,
                "connecting" if self._connecting else "connected",
                service_info.advertisement.rssi,
                change,
            )
            return
        if self._bt_cancel_callback is not None:
            self._bt_cancel_callback()
            self._bt_cancel_callback = None
        LOGGER.debug(
            "Napoleon Home %s: advertisement received (rssi=%s), connecting",
            self._mac,
            service_info.advertisement.rssi,
        )
        self.config_entry.async_create_background_task(
            self.hass,
            self._connect_and_run(service_info.device),
            f"napoleon_home_connect_{self._mac}",
        )

    async def _connect_and_run(self, device: BLEDevice) -> None:
        """
        Establish a BLE session, authenticate, and maintain the connection.

        Creates a ``NapoleonHomeBLESession``, connects, registers the data
        notification handlers, then calls ``session.authenticate()``. Any error
        once the grill has answered increments the failure counter. After
        ``MAX_CONNECT_FAILURES`` consecutive failures the circuit breaker opens
        (``_circuit_open = True``) and auto-reconnect stops. Reload the entry to
        resume.

        Catches ``NapoleonHomeNotProvisionedError`` specially — logs a warning
        and disconnects without incrementing the failure counter, so that an
        unprovisioned grill doesn't trip the circuit breaker while the user
        completes provisioning in the Napoleon app.

        Args:
            device: The ``BLEDevice`` to connect to.

        """
        if self._connecting or self.connected:
            return
        self._connecting = True
        retry = True
        retry_now = False
        session = NapoleonHomeBLESession(self._mac, forget_refused_pairing=not self._pairing_retried)
        try:
            LOGGER.debug(
                "Napoleon Home %s: BLE connect (failure_count=%d/%d)",
                self._mac,
                self._connect_failures,
                MAX_CONNECT_FAILURES,
            )

            try:
                await session.connect(
                    device,
                    on_disconnect=lambda _client: self._on_disconnect(session),
                    ble_device_callback=lambda: (
                        async_ble_device_from_address(self.hass, self._mac, connectable=True) or device
                    ),
                )
            except _UNREACHABLE_ERRORS as err:
                LOGGER.debug("Napoleon Home %s: could not connect: %s", self._mac, err)
                return
            except Exception:
                await session.disconnect()
                raise

            if self._stopping:
                # Shutdown raced the connect; disconnect cleanly without counting a failure.
                with contextlib.suppress(Exception):
                    await session.disconnect()
                return

            # Session is live — make it visible and register data handlers.
            self._session = session
            session.register_handler("gpr", self._handle_gpr)
            session.register_handler("Odp", self._handle_odp)
            session.register_handler("opr", self._handle_opr)
            session.register_handler("ukn", self._handle_ukn)

            await session.authenticate(self._local_key)

            # Auth succeeded — clear any open repair issues.
            self._authenticated = True
            self._connect_failures = 0
            self._pairing_retried = False
            ir.async_delete_issue(self.hass, DOMAIN, _issue_id("already_bonded", self._mac))
            ir.async_delete_issue(self.hass, DOMAIN, _issue_id("not_provisioned", self._mac))
            self.update_interval = timedelta(seconds=self._poll_interval)
            self.config_entry.async_create_background_task(
                self.hass,
                self.async_refresh(),
                f"napoleon_home_initial_poll_{self._mac}",
            )
            # In the background, because a disconnect while this waits for a reply
            # must be free to start reconnecting.
            self.config_entry.async_create_background_task(
                self.hass,
                self._async_apply_bsmode(),
                f"napoleon_home_bsmode_{self._mac}",
            )

        except NapoleonHomeNotProvisionedError:
            LOGGER.warning(
                "Napoleon Home %s: grill not provisioned (s:6) — provision via Napoleon app then confirm the repair",
                self._mac,
            )
            self._circuit_open = True
            device_name = self.config_entry.data.get(CONF_DEVICES, {}).get(self.dsn, {}).get("name", self._mac)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                _issue_id("not_provisioned", self._mac),
                is_fixable=True,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="not_provisioned",
                translation_placeholders={"name": device_name},
                data={"entry_id": self.config_entry.entry_id, "dsn": self.dsn},
            )
            await self._disconnect_session()

        except ConfigEntryAuthFailed:
            LOGGER.warning(
                "Napoleon Home %s: auth failed due to rotated/rejected BLE key; starting reauth",
                self._mac,
            )
            self.config_entry.async_start_reauth(self.hass)
            await self._disconnect_session()
            # The key stays wrong until the user signs in, which reloads the entry.
            # Only a change in what the grill advertises is worth another try.
            retry = False
            if not self._stopping:
                self._register_bt_callback()
            return

        except NapoleonHomeAlreadyBondedError:
            await self._disconnect_session()
            if session.pairing_forgotten:
                # The grill has probably been factory reset. Pair again, but only once.
                self._pairing_retried = True
                retry_now = True
                return
            LOGGER.error(
                "Napoleon Home %s: grill is bonded to another device (ATT 0x05) — "
                "factory reset the grill then confirm the repair in HA",
                self._mac,
            )
            self._circuit_open = True
            device_name = self.config_entry.data.get(CONF_DEVICES, {}).get(self.dsn, {}).get("name", self._mac)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                _issue_id("already_bonded", self._mac),
                is_fixable=True,
                is_persistent=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="already_bonded",
                translation_placeholders={"name": device_name},
                data={"entry_id": self.config_entry.entry_id, "dsn": self.dsn},
            )
            return

        except Exception:  # noqa: BLE001
            self._connect_failures += 1
            if self._connect_failures >= MAX_CONNECT_FAILURES:
                LOGGER.error(
                    "Napoleon Home %s: %d consecutive connection failures — stopping auto-reconnect; "
                    "reload the integration entry to retry",
                    self._mac,
                    self._connect_failures,
                )
                self._circuit_open = True
                await self._disconnect_session()
            else:
                LOGGER.warning(
                    "Napoleon Home %s: connection attempt failed, will retry in %d seconds",
                    self._mac,
                    RECONNECT_DELAY_S,
                )
                await self._disconnect_session()
        finally:
            self._connecting = False
            if retry_now and not self._stopping:
                self._register_bt_callback()
            elif retry and not (self.connected or self._stopping or self._circuit_open):
                self._schedule_retry()

    async def _disconnect_session(self) -> None:
        """Disconnect the active session and reset auth state."""
        session, self._session = self._session, None
        self._authenticated = False
        if session is not None:
            await session.disconnect()

    async def _async_apply_bsmode(self) -> None:
        """Write the desired battery saver mode, logging a failure instead of raising it."""
        try:
            await self.async_set_property(PROP_BSMODE, PROP_TYPE_BOOL, self._bsmode_desired)
        except HomeAssistantError as err:
            LOGGER.warning(
                "Napoleon Home %s: could not set BSMODE=%s: %s",
                self._mac,
                self._bsmode_desired,
                err,
            )

    @callback
    def async_close_circuit(self) -> None:
        """Re-enable BLE reconnection after a circuit-breaker repair is confirmed."""
        self._circuit_open = False
        self._pairing_retried = False
        if not self._stopping and not self.connected and not self._connecting:
            self._register_bt_callback()

    @callback
    def _on_disconnect(self, session: NapoleonHomeBLESession) -> None:
        """
        Handle a BLE disconnection.

        Clears all connection state, updates the entities and re-registers the
        advertisement callback so the coordinator reconnects when the grill powers
        on again. Does not re-register the callback during an intentional shutdown
        (``_stopping``), when the circuit breaker has opened after repeated failures
        (``_circuit_open``) or during a connection attempt, which decides for itself
        whether to try again.

        Args:
            session: The session that lost its connection.

        """
        if self._session is not None and self._session is not session:
            return  # An older connection closed late.
        self._session = None
        self._authenticated = False
        if self.data is not None:
            self.data.clear_readings()
        if self.update_interval is not None:
            # Disconnected from an authenticated session — reset so the next reconnect
            # starts with a clean failure count rather than inheriting stale retries.
            self._connect_failures = 0
        self.update_interval = None
        LOGGER.debug("Disconnected from Napoleon Home %s — waiting for advertisement", self._mac)
        self.async_update_listeners()
        if not (self._stopping or self._circuit_open or self._connecting):
            self._register_bt_callback()

    # GATT notification handlers (registered on the session per-opcode)

    def _handle_gpr(self, msg: dict[str, Any]) -> None:
        """Handle a ``gpr`` polled-property response from the grill."""
        payload: dict[str, Any] = msg.get("p") or {}
        name = payload.get("n")
        value = payload.get("v")
        if name is not None and value is not None:
            LOGGER.debug("Napoleon Home %s: gpr %s=%r", self._mac, name, value)
            self._apply_property(name, value)

    def _handle_odp(self, msg: dict[str, Any]) -> None:
        """Handle an ``Odp`` push notification from the grill."""
        payload: dict[str, Any] = msg.get("p") or {}
        seq: int = msg.get("i", 0)
        name = payload.get("n")
        value = payload.get("v")
        if name is not None and value is not None:
            self.config_entry.async_create_background_task(
                self.hass,
                self._send_msg("odp", {"n": name}, ack_seq=seq),
                f"napoleon_home_odp_ack_{self._mac}",
            )
            if name == PROP_BSMODE and int(value) != self._bsmode_desired:
                LOGGER.debug(
                    "Napoleon Home %s: push %s=%r (seq=%d) mismatches desired=%s; reasserting",
                    self._mac,
                    name,
                    value,
                    seq,
                    self._bsmode_desired,
                )
                self.config_entry.async_create_background_task(
                    self.hass,
                    self._async_apply_bsmode(),
                    f"napoleon_home_bsmode_reassert_{self._mac}",
                )
                return
            LOGGER.debug("Napoleon Home %s: push %s=%r (seq=%d)", self._mac, name, value, seq)
            if value != "":  # Empty target pushes carry no value, so ours still applies.
                self._pushed.add(name)
            self._apply_property(name, value)

    def _apply_property(self, name: str, value: Any) -> None:
        """
        Store a value and update the entities.

        Avoids ``async_set_updated_data``, which restarts the poll timer. A grill
        that pushes often enough would then never be polled for temperatures.
        """
        self.data.update_from_property(name, value)
        if name == PROP_DTYPE:
            self._store_reported_dtype()
        self.async_update_listeners()

    def _handle_opr(self, msg: dict[str, Any]) -> None:
        """Handle an ``opr`` write-ACK from the grill (logged as debug)."""
        payload: dict[str, Any] = msg.get("p") or {}
        LOGGER.debug("Napoleon Home %s: opr ack (n=%s, s=%s)", self._mac, payload.get("n"), msg.get("s"))

    def _handle_ukn(self, msg: dict[str, Any]) -> None:
        """Handle a ``ukn`` rejection — the grill received an invalid command."""
        LOGGER.warning(
            "Napoleon Home %s: ukn — invalid command rejected by grill (s=%s)",
            self._mac,
            msg.get("s"),
        )

    # GATT write helper

    async def _send_msg(
        self,
        opcode: str,
        payload: dict[str, Any] | None = None,
        *,
        ack_seq: int | None = None,
    ) -> None:
        """
        Encode and write a protocol message to the inbox characteristic.

        Delegates to ``NapoleonHomeBLESession.write_msg``. Drops silently if the
        session is not connected.

        Args:
            opcode: The Ayla protocol opcode string (e.g. ``"Oac"``, ``"Gpr"``).
            payload: Optional payload dict to include in the message envelope.
            ack_seq: When set, use this sequence number verbatim (for ``odp`` ACK
                replies that must echo the received message's ``i`` value). When
                None, the session's internal counter is auto-incremented.

        """
        if self._session is None:
            LOGGER.debug(
                "Napoleon Home %s: _send_msg(%s) called while disconnected — dropped",
                self._mac,
                opcode,
            )
            return
        await self._session.write_msg(opcode, payload, ack_seq=ack_seq)

    async def _poll_properties(self) -> None:
        """
        Send a ``Gpr`` poll request for every property in the active DeviceProfile.

        Includes each property's type code (``t``) in the request — some
        properties are rejected by the grill with a "required field missing"
        or "general failure" status if ``t`` is omitted, even though most
        properties tolerate its absence.

        Paces requests with a small delay between each write. Firing writes
        back-to-back with no gap can exhaust the BLE stack's/proxy's buffering
        under weak signal, surfacing as a GATT "Insufficient resources" error
        partway through the cycle (observed in practice at low RSSI) — the
        delay gives the link a moment to drain between writes.

        Called by ``_async_update_data`` on each coordinator refresh cycle.
        """
        for index, spec in enumerate(self.profile.poll_properties):
            if index > 0:
                await asyncio.sleep(POLL_PROPERTY_DELAY_S)
            await self._send_msg("Gpr", {"n": spec.name, "t": spec.type_code})

    async def async_set_property(self, name: str, type_code: int, value: Any, *, may_disconnect: bool = False) -> None:
        """
        Write a property value to the grill via an ``Opr`` command.

        Called by entity platforms (switch, select, number, button) when the user
        changes a setting in Home Assistant.

        Args:
            name: The Ayla property name to set (e.g. ``"TUNIT"``, ``"LCD_OFF"``).
            type_code: The Ayla type code (from ``PROP_TYPE_*`` constants).
            value: The value to set, matching the type indicated by ``type_code``.
            may_disconnect: Treat a disconnect after sending as success, for
                commands that turn the grill off.

        Waits for the grill to accept the write before updating state, so a
        refused change is never shown as if it had worked.

        Raises:
            HomeAssistantError: The grill is not connected, refused the write, or
                did not reply.

        """
        session = self._session
        if session is None or not self.authenticated:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="write_not_connected")
        self._pushed.discard(name)
        try:
            await session.write_property(name, type_code, value)
        except NapoleonHomeWriteRejectedError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_rejected",
                translation_placeholders={"property": name, "status": str(err.status)},
            ) from err
        except NapoleonHomeDisconnectedError as err:
            if may_disconnect:
                return
            # The change may have reached the grill before the connection dropped.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_timeout",
                translation_placeholders={"property": name},
            ) from err
        except TimeoutError as err:
            if may_disconnect and not session.connected:
                return
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_timeout",
                translation_placeholders={"property": name},
            ) from err
        except BleakError as err:
            if may_disconnect and not session.connected:
                return
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_failed",
                translation_placeholders={"property": name},
            ) from err
        # A value the grill pushed while we waited is more reliable than ours.
        if name not in self._pushed:
            self._apply_property(name, value)

    async def async_set_property_by_concept(self, concept: str, value: Any, *, may_disconnect: bool = False) -> None:
        """
        Write a property value identified by its profile concept name.

        Resolves the wire name and type code from the active DeviceProfile, so
        entity code stays model-agnostic even when a different model uses a
        different wire name/type/casing convention for the same concept.

        Args:
            concept: The profile-level concept key (e.g. ``"temperature_unit"``,
                ``"gas_unit"``) — see the active DeviceProfile's ``properties`` map.
            value: The value to set, matching the concept's Ayla type code.
            may_disconnect: Treat a disconnect after sending as success.

        """
        spec = self.profile.properties[concept]
        await self.async_set_property(spec.name, spec.type_code, value, may_disconnect=may_disconnect)

    async def async_set_target(self, channel: ProbeChannel, celsius: float | None) -> None:
        """
        Set a probe's target temperature, or clear it when ``celsius`` is None.

        Prestige models take targets as JSON text, so a plain number is only
        sent to models whose target property is numeric.
        """
        if channel.target is None:
            return
        temperature = PROBE_DISCONNECTED if celsius is None else celsius
        value = format_target(temperature) if channel.target.type_code == PROP_TYPE_STRING else temperature
        await self.async_set_property(channel.target.name, channel.target.type_code, value)

    async def _shutdown_ble(self) -> None:
        """
        Tear down BLE state cleanly.

        Cancels any pending advertisement callback and disconnects the BLE session.
        Sets ``_stopping`` before disconnecting so that ``_on_disconnect`` does not
        re-register the advertisement callback after the entry is unloaded.

        Called from ``NapoleonHomeDataUpdateCoordinator.async_shutdown``.
        """
        LOGGER.debug("Napoleon Home %s: shutting down BLE", self._mac)
        self._stopping = True
        self._cancel_bt_callbacks()
        if self._session is not None:
            await self._session.disconnect()
