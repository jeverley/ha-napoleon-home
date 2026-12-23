"""
Shared fixtures.

``setup_grill`` starts with the grill connected and logged in, for tests about
entities. ``radio`` and ``account`` replace only the Bluetooth connection and the
Napoleon account, for tests about discovery, setup and connecting.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from bleak.exc import BleakDBusError, BleakError
from bleak_retry_connector import BleakNotFoundError
from habluetooth import BluetoothServiceInfoBleak, get_manager
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.napoleon_home.bluetooth import NapoleonHomeBLESession
from custom_components.napoleon_home.const import (
    AYLA_REGIONS,
    CONF_BT_MAC,
    CONF_DEVICES,
    CONF_LOCAL_KEY,
    CONF_MODEL,
    CONF_OEM_MODEL,
    DOMAIN,
)

DSN = "AC000W000000001"
MAC = "AA:BB:CC:DD:EE:FF"


class FakeGrill:
    """Stands in for the Bleak client and answers property writes."""

    def __init__(self) -> None:
        """Start connected, accepting every write."""
        self.is_connected = True
        self.writes: list[dict[str, Any]] = []
        self.reply: Callable[[dict[str, Any]], list[dict[str, Any]]] = self.accept
        self.session = NapoleonHomeBLESession(MAC)
        self.session._client = self  # noqa: SLF001

    @staticmethod
    def accept(msg: dict[str, Any]) -> list[dict[str, Any]]:
        """Accept a write."""
        return [{"o": "opr", "i": msg["i"], "p": {"n": msg["p"]["n"]}}]

    def push(self, msg: dict[str, Any]) -> None:
        """Send a message from the grill."""
        self.session._on_bleak_notification(None, bytearray(json.dumps(msg).encode()))  # noqa: SLF001

    async def write_gatt_char(self, _uuid: str, chunk: bytes, *, response: bool) -> None:
        """Record a write and send whatever the grill replies."""
        assert response
        msg = json.loads(chunk)
        if msg["o"] != "Opr":
            return
        self.writes.append(msg)
        for reply in self.reply(msg):
            self.push(reply)

    async def disconnect(self) -> None:
        """Disconnect."""
        self.is_connected = False

    def written(self, name: str) -> list[Any]:
        """Return every value written to a property."""
        return [msg["p"]["v"] for msg in self.writes if msg["p"]["n"] == name]


class RadioGrill:
    """
    A grill at the far end of a Bluetooth connection.

    Does its own message splitting and key check instead of borrowing the
    integration's, so a mistake there is not repeated here.
    """

    MTU = 60

    def __init__(self) -> None:
        """Start switched on, registered in the app and not connected."""
        self.address = MAC
        self.key = "local-key"
        self.registered = True
        self.bonded_elsewhere = False
        self.silent = False
        self.connect_error: Exception | None = None
        self.connections = 0
        self.link: RadioLink | None = None
        self.accepted: list[bool] = []
        self.received: list[dict[str, Any]] = []
        self.refused = {"DTYPE"}
        self.neighbours: list[RadioGrill] = []
        self.pairing: asyncio.Event | None = None
        self.notify_error: Exception | None = None
        self.through_proxy = False
        self.old_pairing = False
        self.refuse_at = "notify"
        self.can_forget = True
        self.forgotten = 0
        self.must_be_found_again = False
        self.lost = False
        self.drop_on: str | None = None
        self.characteristics = {
            "00002a00": "Prestige-1F2",
            "00000003": "thermometer-mqtt-eu",
            "00000001": DSN,
            "00000006": "Grill",
        }
        self.properties: dict[str, Any] = {
            "TUNIT": 0,
            "BSMODE": 0,
            "PRB_STAT": 0b1111,
            "BT_LVL": 80,
            "PRB_TMP_ONE": 71.0,
            "version": "v6.0.11",
        }

    def advertise(self, *, rssi: int = -60, name: str | None = "Prestige-1F2") -> None:
        """Broadcast an advertisement through Home Assistant's own Bluetooth manager."""
        self.lost = False
        uuids = ["0000fe28-0000-1000-8000-00805f9b34fb"]
        get_manager().scanner_adv_received(
            BluetoothServiceInfoBleak(
                name=name or self.address,
                address=self.address,
                rssi=rssi,
                manufacturer_data={},
                service_data={},
                service_uuids=uuids,
                source="local",
                device=BLEDevice(self.address, name, {}),
                advertisement=AdvertisementData(name, {}, {}, uuids, None, rssi, ()),
                connectable=True,
                time=time.monotonic(),
                tx_power=None,
            )
        )

    async def connect(self, client_class: Any, device: Any, name: str, **kwargs: Any) -> RadioLink:
        """Stand in for ``establish_connection``."""
        for neighbour in self.neighbours:
            if device.address == neighbour.address:
                return await neighbour.connect(client_class, device, name, **kwargs)
        self.connections += 1
        if self.lost:
            raise BleakNotFoundError(self.address)
        if self.connect_error is not None:
            raise self.connect_error
        self.link = RadioLink(self, kwargs.get("disconnected_callback"))
        return self.link

    def answer(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Return the grill's reply to a message."""
        payload = msg.get("p", {})
        match msg["o"]:
            case "Oac" if not self.registered:
                return {"o": "oac", "i": msg["i"], "s": 6}
            case "Oac" if payload["t"] == 1:
                self.nonce = b"nonce-%d" % self.connections
                challenge = base64.b64encode(self.nonce).decode()
                return {"o": "oac", "i": msg["i"], "p": {"t": 1, "c": challenge}}
            case "Oac":
                digest = hmac.new(self.key.encode(), b"response" + self.nonce, hashlib.sha256).digest()
                accepted = payload["r"] == base64.b64encode(digest).decode()
                self.accepted.append(accepted)
                return {"o": "oac", "i": msg["i"], "p": {"t": 2}} | ({} if accepted else {"s": 4})
            case "Gpr" if payload["n"] in self.refused:
                return {"o": "gpr", "i": msg["i"], "s": 5, "p": {"n": payload["n"]}}
            case "Gpr":
                name = payload["n"]
                empty = "" if name.startswith("TRGT") or name in ("GS_TNK_NAME", "REGN", "CNTRY") else 0
                return {"o": "gpr", "i": msg["i"], "p": {"n": name, "v": self.properties.get(name, empty)}}
            case "Opr":
                self.properties[payload["n"]] = payload["v"]
                return {"o": "opr", "i": msg["i"], "p": {"n": payload["n"]}}
        return None


class RadioLink:
    """One Bluetooth connection to a ``RadioGrill``, standing in for the Bleak client."""

    def __init__(self, grill: RadioGrill, on_disconnect: Callable[[Any], None] | None) -> None:
        """Connect."""
        self.is_connected = True
        self.mtu_size = grill.MTU
        self._grill = grill
        self._on_disconnect = on_disconnect
        self._notify: Callable[[Any, bytearray], None] | None = None
        self._parts = b""
        if not grill.through_proxy:
            self._acquire_mtu = self._agree_mtu

    async def _agree_mtu(self) -> None:
        """Agree the message size, which only BlueZ has to be asked to do."""

    async def read_gatt_char(self, uuid: str) -> bytes:
        """Read a characteristic."""
        return self._grill.characteristics[uuid[:8]].encode()

    async def pair(self) -> None:
        """Pair, unless the grill belongs to another device."""
        if self._grill.pairing is not None:
            await self._grill.pairing.wait()
        if self._grill.bonded_elsewhere:
            if self._grill.through_proxy:
                raise BleakError("Pairing failed due to error: 82")
            raise BleakDBusError("org.bluez.Error.AuthenticationFailed", [])

    def _refuse(self) -> None:
        """Refuse a pairing the grill no longer knows, which ``pair`` does not notice."""
        raise BleakDBusError("org.bluez.Error.Failed", ["ATT error: 0x05"])

    async def unpair(self) -> None:
        """Forget the pairing. BlueZ then has to find the grill again as well."""
        if not self._grill.can_forget:
            raise NotImplementedError
        self._grill.forgotten += 1
        self._grill.old_pairing = False
        self._grill.lost = self._grill.must_be_found_again
        self.drop()

    async def start_notify(self, _uuid: str, notify: Callable[[Any, bytearray], None]) -> None:
        """Start receiving messages from the grill."""
        if self._grill.notify_error is not None:
            raise self._grill.notify_error
        if self._grill.old_pairing and self._grill.refuse_at == "notify":
            self._refuse()
        if self._grill.bonded_elsewhere:
            # What an ESPHome proxy raises, with the code from the grill attached.
            cause = Exception("Bluetooth GATT Error")
            cause.error = SimpleNamespace(error=5)
            raise BleakError(str(cause)) from cause
        self._notify = notify

    async def write_gatt_char(self, _uuid: str, chunk: bytes, *, response: bool) -> None:
        """Take part of a message, and reply once it is complete."""
        if self._grill.old_pairing:
            self._refuse()
        assert response
        assert len(chunk) <= self.mtu_size - 3
        if chunk.startswith(b"{"):
            self._parts = chunk
        else:
            position = int(chunk[:4], 16)
            assert position & 0x7FFF == len(self._parts if position & 0x7FFF else b"")
            self._parts = (self._parts if position & 0x7FFF else b"") + chunk[4:]
            if not position & 0x8000:
                return
        msg = json.loads(self._parts)
        self._grill.received.append(msg)
        if self._grill.drop_on is not None and msg.get("p", {}).get("n") == self._grill.drop_on:
            self.drop()
            raise BleakError("Not connected")
        reply = None if self._grill.silent else self._grill.answer(msg)
        if reply is not None:
            asyncio.get_running_loop().call_soon(self.send, reply)

    def send(self, msg: dict[str, Any]) -> None:
        """Send a message, split up when it is too long."""
        if not self.is_connected or self._notify is None:
            return
        raw = json.dumps(msg).encode()
        if len(raw) <= self.mtu_size - 3:
            self._notify(None, bytearray(raw))
            return
        size = self.mtu_size - 7
        for start in range(0, len(raw), size):
            last = 0x8000 if start + size >= len(raw) else 0
            self._notify(None, bytearray(b"%04x" % (start | last) + raw[start : start + size]))

    async def disconnect(self) -> None:
        """Disconnect."""
        self.drop()

    def drop(self) -> None:
        """Lose the connection."""
        if self.is_connected:
            self.is_connected = False
            if self._on_disconnect is not None:
                self._on_disconnect(self)


class FakeAccount:
    """A Napoleon account, answering the requests the integration makes to it."""

    def __init__(self, mocker: AiohttpClientMocker) -> None:
        """Start with one grill and a password that works."""
        self._mocker = mocker
        self.grills = {DSN: ("Grill", "thermometer-mqtt-eu", "local-key", 2)}
        self.password_status = 200
        self.key_errors: dict[str, int] = {}
        self.address = MAC
        self.error: Exception | None = None
        self.refresh()

    def refresh(self) -> None:
        """Apply changes made to the attributes."""
        region = AYLA_REGIONS["eu"]
        devices = f"https://{region.device_host}/apiv1"
        self._mocker.clear_requests()
        self._mocker.post(
            f"https://{region.user_host}/users/sign_in.json",
            status=self.password_status,
            exc=self.error,
            json={"access_token": "access", "refresh_token": "refresh", "expires_in": 3600},
        )
        self._mocker.get(
            f"{devices}/devices.json",
            json=[
                {
                    "device": {
                        "dsn": dsn,
                        "friendly_name": name,
                        "oem_model": model,
                        "mac": self.address.replace(":", ""),
                    }
                }
                for dsn, (name, model, _key, _dtype) in self.grills.items()
            ],
        )
        for dsn, (_name, _model, key, dtype) in self.grills.items():
            self._mocker.get(
                f"{devices}/devices/{dsn}/connection_config.json",
                json={"local_key": key, "local_key_id": 7},
                status=self.key_errors.get(dsn, 200),
            )
            self._mocker.get(
                f"{devices}/dsns/{dsn}/properties.json", json=[{"property": {"name": "DTYPE", "value": dtype}}]
            )


@pytest.fixture(autouse=True)
def _integration(enable_custom_integrations: None) -> None:
    """Let Home Assistant load the integration from this repository."""


@pytest.fixture
def grill() -> FakeGrill:
    """Return a connected fake grill."""
    return FakeGrill()


@pytest.fixture
def setup_grill(hass, grill):
    """Return a function that sets up the integration with the fake grill connected."""

    async def _setup(**device: Any) -> SimpleNamespace:
        for component in ("bluetooth", "bluetooth_adapters"):
            hass.config.components.add(component)
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=1,
            minor_version=2,
            data={
                "region": "eu",
                "username": "user@example.com",
                CONF_DEVICES: {
                    DSN: {
                        CONF_BT_MAC: MAC,
                        CONF_LOCAL_KEY: "key",
                        CONF_MODEL: "prestige",
                        CONF_OEM_MODEL: "thermometer-mqtt-eu",
                        "name": "Grill",
                        **device,
                    }
                },
            },
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        coordinator = connect(entry)
        await hass.async_block_till_done()
        return SimpleNamespace(entry=entry, coordinator=coordinator)

    def connect(entry: MockConfigEntry) -> Any:
        coordinator = entry.runtime_data[DSN]
        for opcode, handler in (
            ("gpr", coordinator._handle_gpr),  # noqa: SLF001
            ("Odp", coordinator._handle_odp),  # noqa: SLF001
            ("opr", coordinator._handle_opr),  # noqa: SLF001
        ):
            grill.session.register_handler(opcode, handler)
        coordinator._session = grill.session  # noqa: SLF001
        coordinator._authenticated = True  # noqa: SLF001
        coordinator.data.probe_stat = 0b1111
        coordinator.async_set_updated_data(coordinator.data)
        return coordinator

    with patch(
        "custom_components.napoleon_home.coordinator.listeners.async_register_callback",
        return_value=lambda: None,
    ):
        yield _setup


@pytest.fixture
def radio(enable_bluetooth: None):
    """Return a grill reached through Home Assistant's own Bluetooth component."""
    grill = RadioGrill()
    with patch("custom_components.napoleon_home.bluetooth.session.establish_connection", grill.connect):
        yield grill


@pytest.fixture
def account(aioclient_mock: AiohttpClientMocker) -> FakeAccount:
    """Return a Napoleon account."""
    return FakeAccount(aioclient_mock)


@pytest.fixture
def add_entry(hass) -> Callable[..., MockConfigEntry]:
    """Return a function that stores a configured grill without loading it."""

    def _add(**device: Any) -> MockConfigEntry:
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=1,
            minor_version=2,
            title="Napoleon Home (user@example.com)",
            unique_id="user@example.com_eu",
            data={
                "region": "eu",
                "username": "user@example.com",
                CONF_DEVICES: {
                    DSN: {
                        CONF_BT_MAC: MAC,
                        CONF_LOCAL_KEY: "local-key",
                        CONF_MODEL: "prestige",
                        CONF_OEM_MODEL: "thermometer-mqtt-eu",
                        "name": "Grill",
                        **device,
                    }
                },
            },
        )
        entry.add_to_hass(hass)
        return entry

    return _add
