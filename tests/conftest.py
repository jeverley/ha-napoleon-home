"""Shared fixtures: a fake grill that speaks the Bluetooth protocol."""

from __future__ import annotations

from collections.abc import Callable
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.napoleon_home.bluetooth import NapoleonHomeBLESession
from custom_components.napoleon_home.const import (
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
